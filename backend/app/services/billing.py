"""分账 / 确认 / 付款 / 退款领域服务。

设计要点（对应题面约束）：

- 全部金额以**整数分**记账；行价 × 有效份数合成账单，不引入任何未说明的税费或优惠。
- 参与者有桌次内稳定编号 ``seq``；平分出现余分时，按 seq 先后把余分逐分派发
  （60.01 元两人平分 → seq 小者 30.01、其余 30.00）。
- 认领按**完整份**进行，``(line_id, portion_seq)`` 唯一约束保证同一份不能双认；
  方案各份额之和必须等于账单总额，**金额未分完不能进入确认/结清**。
- 本人确认绑定「个人金额 + 归属 + 规则 + 本人同意」的完整依赖指纹。换分法或账单修订后，
  仅依赖指纹发生变化的参与者需要重新确认；指纹不变（金额/归属/规则都没变）者确认持续有效。
  因此 B 的旧 20 元同意绝不能用来扣新 30 元；即便金额偶然相同，依赖不同也必须重确认。
- 付款走模拟网关，覆盖成功 / 拒绝 / 成功后丢响应。指令结果未知时只能凭**原请求号**查询，
  撤销确认不会另收一次；已收金额的归属人不随重新分担而改变。
- 取消未做菜带来的退款**单独跟踪**，结果未知（unknown）不计入已退。
"""
import hashlib
import json
import secrets

from sqlalchemy import select

from ..models import (
    Confirmation,
    Diner,
    DiningSession,
    GatewayTxn,
    OrderLine,
    Payment,
    PlanClaim,
    PlanShare,
    Refund,
    SplitPlan,
    WorkItem,
)
from .domain import ACTIVE_ITEM_STATES, DomainError, log_event

# 计费份状态：在途（queued/cooking/ready/serving）与已到桌（served）。
# cancelled（未开做取消）与 disposal（转处置）不计费——前者触发退款，后者为门店损耗。
BILLABLE_ITEM_STATES = set(ACTIVE_ITEM_STATES) | {"served"}

# 方案 / 确认 / 付款 / 退款状态
PLAN_DRAFT, PLAN_ACTIVE, PLAN_SUPERSEDED = "draft", "active", "superseded"
CONFIRM_ACTIVE, CONFIRM_REVOKED = "active", "revoked"
# 撤销原因：本人主动撤销 / 换版本时系统失效
REVOKE_USER, REVOKE_SUPERSEDED = "user", "superseded"
PAY_PENDING, PAY_SUCCESS, PAY_FAILED, PAY_LOST = "pending", "succeeded", "failed", "lost"
REFUND_UNKNOWN, REFUND_SUCCESS, REFUND_FAILED = "unknown", "succeeded", "failed"
# 网关真实结果
GW_SUCCESS, GW_REJECTED, GW_LOST = "succeeded", "rejected", "accepted_lost"

METHOD_SPLIT, METHOD_CLAIM = "split", "claim"


# ---------------- 账单与指纹 ----------------

def billable_qty(db, line: OrderLine) -> int:
    """该行当前计费份数：工作项处于在途或已到桌状态的份数。

    以工作项真实状态为唯一事实，撤行未回写 line.qty 也不会多算；
    cancelled / disposal 的份不计费。
    """
    items = db.scalars(select(WorkItem).where(WorkItem.line_id == line.id)).all()
    return sum(1 for i in items if i.status in BILLABLE_ITEM_STATES)


def billable_lines(db, session_id: int) -> list[tuple[OrderLine, int]]:
    """返回 (行, 计费份数) 列表；计费份数为 0 的行（整行取消/处置）跳过。"""
    lines = db.scalars(
        select(OrderLine)
        .where(OrderLine.session_id == session_id,
               OrderLine.status.in_(["active", "fully_served"]))
        .order_by(OrderLine.line_no)
    ).all()
    out = []
    for line in lines:
        q = billable_qty(db, line)
        if q > 0:
            out.append((line, q))
    return out


def bill_lines(db, session_id: int) -> list[OrderLine]:
    """兼容序列化：当前计入账单的行（至少还有一份计费）。"""
    return [line for line, _ in billable_lines(db, session_id)]


def line_fingerprint(line: OrderLine, billable: int) -> str:
    """单行依赖：稳定行号 + 菜码 + 行价快照 + 当前计费份数。"""
    return f"L{line.line_no}:{line.dish_code}:{line.unit_price}x{billable}"


def bill_fingerprint(db, session_id: int) -> str:
    return "|".join(line_fingerprint(l, q) for l, q in billable_lines(db, session_id))


def bill_total(db, session_id: int) -> int:
    return sum(l.unit_price * q for l, q in billable_lines(db, session_id))


def share_dependency(line_fps: list[str], method: str, diner: Diner) -> str:
    """个人份额的完整依赖指纹：本人参与的行归属 + 分账规则 + 稳定参与者。

    任意一项变化（归属行/份、规则、参与者集合）都会改变指纹，从而要求本人重新确认；
    金额偶然相同但依赖不同，指纹也不同。
    """
    raw = json.dumps(
        {
            "diner_seq": diner.seq,
            "method": method,
            "lines": line_fps,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------- 参与者 ----------------

def add_diner(db, session_id: int, name: str, ts: int) -> Diner:
    session = db.get(DiningSession, session_id)
    if session is None:
        raise DomainError(404, "桌次不存在")
    if session.status != "active":
        raise DomainError(409, f"桌次 {session.code} 已结束，不能再加入参与者")
    name = (name or "").strip()
    if not name:
        raise DomainError(422, "参与者姓名不能为空")
    existing = db.scalars(
        select(Diner).where(Diner.session_id == session_id, Diner.left_at.is_(None))
    ).all()
    if any(d.name == name for d in existing):
        raise DomainError(409, f"本桌已有在场参与者「{name}」")
    seq = (db.scalar(select(Diner.seq).where(Diner.session_id == session_id).order_by(
        Diner.seq.desc()).limit(1)) or 0) + 1
    diner = Diner(
        session_id=session_id,
        seq=seq,
        name=name,
        token=secrets.token_hex(16),
        created_at=ts,
    )
    db.add(diner)
    db.flush()
    log_event(db, ts, "billing.diner_added", "customer", session_id,
              {"diner_id": diner.id, "seq": diner.seq, "name": name})
    return diner


def active_diners(db, session_id: int) -> list[Diner]:
    return db.scalars(
        select(Diner)
        .where(Diner.session_id == session_id, Diner.left_at.is_(None))
        .order_by(Diner.seq)
    ).all()


def require_diner(db, session_id: int, diner_token: str) -> Diner:
    diner = db.scalar(select(Diner).where(Diner.token == diner_token))
    if diner is None or diner.session_id != session_id:
        raise DomainError(401, "参与者凭证无效或不属于该桌次")
    if diner.left_at is not None:
        raise DomainError(409, f"参与者 {diner.name} 已退席")
    return diner


def latest_plan(db, session_id: int) -> SplitPlan | None:
    return db.scalar(
        select(SplitPlan)
        .where(SplitPlan.session_id == session_id)
        .order_by(SplitPlan.version.desc())
        .limit(1)
    )


def active_plan(db, session_id: int) -> SplitPlan | None:
    plan = latest_plan(db, session_id)
    return plan if plan is not None and plan.status == PLAN_ACTIVE else None


# ---------------- 平分（余分按稳定编号派发） ----------------

def split_even(total: int, diner_seqs: list[int]) -> dict[int, int]:
    """把 total 分完整分给若干参与者；余数 r 分按 seq 从小到大各加 1 分。"""
    n = len(diner_seqs)
    base, rem = divmod(total, n)
    amounts = {}
    for idx, seq in enumerate(sorted(diner_seqs)):
        amounts[seq] = base + (1 if idx < rem else 0)
    return amounts


# ---------------- 方案草稿 / 换分法 ----------------

def _lock_session(db, session_id: int) -> DiningSession:
    session = db.scalar(
        select(DiningSession).where(DiningSession.id == session_id).with_for_update()
    )
    if session is None:
        raise DomainError(404, "桌次不存在")
    if session.status != "active":
        raise DomainError(409, f"桌次 {session.code} 已结束，不能调整分账")
    return session


def _new_version(db, session_id: int) -> int:
    return (db.scalar(select(SplitPlan.version).where(
        SplitPlan.session_id == session_id).order_by(SplitPlan.version.desc()).limit(1)) or 0) + 1


def billable_portion_seqs(db, line: OrderLine) -> list[int]:
    """该行可计费份的工作项份序号（= WorkItem.seq），取消/处置的份不在其中。"""
    items = db.scalars(select(WorkItem).where(
        WorkItem.line_id == line.id).order_by(WorkItem.seq)).all()
    return [i.seq for i in items if i.status in BILLABLE_ITEM_STATES]


def _parse_claims(db, session: DiningSession, claims_in: list[dict], ts: int) -> list[dict]:
    """校验逐行认领：行属于本桌且仍计费、份序号为真实计费份、完整份、不双认。"""
    billable = {l.id: (l, q) for l, q in billable_lines(db, session.id)}
    if not billable:
        raise DomainError(409, "当前账单没有可认领的菜，请先下单确认")
    seqs_by_line = {lid: billable_portion_seqs(db, l) for lid, (l, _) in billable.items()}
    parsed = []
    seen = set()
    for c in claims_in:
        entry = billable.get(c["line_id"])
        if entry is None:
            raise DomainError(422, f"行 {c['line_id']} 不存在或已不计入账单，不能认领")
        line = entry[0]
        seq = c["portion_seq"]
        if not isinstance(seq, int) or seq not in seqs_by_line[line.id]:
            raise DomainError(
                422,
                f"L{line.line_no} 可认领份序号为 {seqs_by_line[line.id]}，收到 {seq}",
            )
        key = (line.id, seq)
        if key in seen:
            raise DomainError(409, f"L{line.line_no} 第 {seq} 份在本次提交中被重复认领")
        seen.add(key)
        diner = require_diner(db, session.id, c["diner_token"])
        parsed.append({"line": line, "portion_seq": seq, "diner": diner})
    return parsed


def create_plan(db, session_id: int, method: str, claims_in: list[dict] | None,
                ts: int) -> SplitPlan:
    session = _lock_session(db, session_id)
    diners = active_diners(db, session_id)
    if not diners:
        raise DomainError(409, "本桌还没有参与者，无法分担；请先加入顾客")
    blines = billable_lines(db, session_id)
    if not blines:
        raise DomainError(409, "账单为空，没有可分担的金额")
    fp = bill_fingerprint(db, session_id)
    total = bill_total(db, session_id)
    line_fps_all = [line_fingerprint(l, q) for l, q in blines]
    line_by_id = {l.id: l for l, _ in blines}
    qty_by_id = {l.id: q for l, q in blines}

    # 既有生效方案被新版本取代（draft 历史版本保留留痕）
    prev = latest_plan(db, session_id)
    if prev is not None and prev.status == PLAN_ACTIVE:
        prev.status = PLAN_SUPERSEDED

    plan = SplitPlan(
        session_id=session_id,
        version=_new_version(db, session_id),
        method=method,
        bill_fingerprint=fp,
        total_cents=total,
        status=PLAN_DRAFT,
        created_at=ts,
    )
    db.add(plan)
    db.flush()

    if method == METHOD_SPLIT:
        amt_by_seq = split_even(total, [d.seq for d in diners])
        for d in diners:
            db.add(PlanShare(
                plan_id=plan.id, session_id=session_id, diner_id=d.id,
                amount_cents=amt_by_seq[d.seq],
                dependency_fingerprint=share_dependency(line_fps_all, METHOD_SPLIT, d),
            ))
    elif method == METHOD_CLAIM:
        parsed = _parse_claims(db, session, claims_in or [], ts)
        # 每个参与者认到的行（去重）与其金额
        per_diner_lines: dict[int, set[int]] = {d.id: set() for d in diners}
        per_diner_amount: dict[int, int] = {d.id: 0 for d in diners}
        claimed_portions = 0
        for item in parsed:
            line, seq, diner = item["line"], item["portion_seq"], item["diner"]
            db.add(PlanClaim(
                plan_id=plan.id, session_id=session_id, line_id=line.id,
                portion_seq=seq, diner_id=diner.id, unit_price=line.unit_price,
                created_at=ts,
            ))
            per_diner_lines[diner.id].add(line.id)
            per_diner_amount[diner.id] += line.unit_price
            claimed_portions += 1
        total_portions = sum(qty_by_id.values())
        if claimed_portions != total_portions:
            raise DomainError(
                409,
                f"金额未分完不能成案：账单共 {total_portions} 份，仅认领 {claimed_portions} 份",
            )
        # 守恒：认领金额之和必须等于账单总额
        if sum(per_diner_amount.values()) != total:
            raise DomainError(409, "认领金额合计与账单总额不符，全桌守恒校验失败")
        for d in diners:
            owned_fps = [line_fingerprint(line_by_id[lid], qty_by_id[lid])
                         for lid in sorted(per_diner_lines[d.id])]
            db.add(PlanShare(
                plan_id=plan.id, session_id=session_id, diner_id=d.id,
                amount_cents=per_diner_amount[d.id],
                dependency_fingerprint=share_dependency(owned_fps, METHOD_CLAIM, d),
            ))
    else:
        raise DomainError(422, f"未知分账方式 {method}")

    db.flush()
    _assert_conservation(db, plan)
    _carry_forward_confirmations(db, prev, plan, ts)
    log_event(db, ts, "billing.plan_drafted", "customer", session_id,
              {"plan_id": plan.id, "version": plan.version, "method": method, "total": total})
    return plan


def _carry_forward_confirmations(db, prev: SplitPlan | None, new: SplitPlan, ts: int):
    """换分法/新草稿时结转确认（模型 B）。

    上一版的有效确认按「个人金额 + 归属 + 规则」完整依赖指纹比对：
    - 依赖完全一致 → 在新版本自动结转有效确认，本人无需重确认、可直接付款；
    - 依赖变化（含金额偶然相同但归属/规则不同）→ 旧确认标记 superseded，本人须重新确认；
    - 本人主动撤销的确认不结转；已成功付款者的归属不受影响。
    """
    if prev is None:
        return
    old_confs = db.scalars(select(Confirmation).where(
        Confirmation.plan_id == prev.id,
        Confirmation.status == CONFIRM_ACTIVE,
    )).all()
    for conf in old_confs:
        new_share = db.scalar(select(PlanShare).where(
            PlanShare.plan_id == new.id, PlanShare.diner_id == conf.diner_id))
        carried = (
            new_share is not None
            and new_share.dependency_fingerprint == conf.dependency_fingerprint
            and new_share.amount_cents == conf.amount_cents
        )
        if carried:
            db.add(Confirmation(
                session_id=new.session_id, plan_id=new.id, diner_id=conf.diner_id,
                amount_cents=conf.amount_cents,
                dependency_fingerprint=conf.dependency_fingerprint,
                status=CONFIRM_ACTIVE, created_at=ts,
            ))
            log_event(db, ts, "billing.confirm_carried", "system", new.session_id,
                      {"from_plan": prev.id, "to_plan": new.id,
                       "diner_id": conf.diner_id})
        else:
            # 旧确认因依赖变化而失效（区别于本人主动撤销）
            conf.status = CONFIRM_REVOKED
            conf.revoke_reason = REVOKE_SUPERSEDED
            conf.revoked_at = ts
            log_event(db, ts, "billing.confirm_invalidated", "system", new.session_id,
                      {"plan_id": prev.id, "diner_id": conf.diner_id,
                       "reason": "dependency_changed"})
    # 若新版本已有结转来的确认，方案直接处于生效态
    if db.scalar(select(Confirmation).where(
            Confirmation.plan_id == new.id,
            Confirmation.status == CONFIRM_ACTIVE).limit(1)) is not None:
        new.status = PLAN_ACTIVE


def _assert_conservation(db, plan: SplitPlan):
    shares = db.scalars(select(PlanShare).where(PlanShare.plan_id == plan.id)).all()
    if sum(s.amount_cents for s in shares) != plan.total_cents:
        raise DomainError(409, "全桌守恒校验失败：各参与者应付之和不等于账单总额")


# ---------------- 本人确认 / 撤销 ----------------

def confirm_share(db, session_id: int, diner_token: str, ts: int) -> Confirmation:
    session = _lock_session(db, session_id)
    diner = require_diner(db, session_id, diner_token)
    plan = latest_plan(db, session_id)
    if plan is None:
        raise DomainError(409, "还没有分担草稿，无法确认")
    if plan.status == PLAN_SUPERSEDED:
        raise DomainError(409, "该方案已被新版本取代，请对最新草稿确认")
    share = db.scalar(select(PlanShare).where(
        PlanShare.plan_id == plan.id, PlanShare.diner_id == diner.id).with_for_update())
    if share is None:
        raise DomainError(409, "当前方案没有你的份额")

    # 已有 active 确认且依赖指纹一致：幂等返回，不重复建立同意
    existing = db.scalar(select(Confirmation).where(
        Confirmation.plan_id == plan.id, Confirmation.diner_id == diner.id))
    if existing is not None and existing.status == CONFIRM_ACTIVE \
            and existing.dependency_fingerprint == share.dependency_fingerprint:
        return existing

    if plan.status == PLAN_DRAFT:
        plan.status = PLAN_ACTIVE
    if existing is not None:
        # 同一方案下曾撤销/失效：复活该确认行（(plan_id,diner_id) 唯一），刷新同意内容
        existing.status = CONFIRM_ACTIVE
        existing.revoke_reason = None
        existing.revoked_at = None
        existing.amount_cents = share.amount_cents
        existing.dependency_fingerprint = share.dependency_fingerprint
        existing.created_at = ts
        conf = existing
    else:
        conf = Confirmation(
            session_id=session_id, plan_id=plan.id, diner_id=diner.id,
            amount_cents=share.amount_cents,
            dependency_fingerprint=share.dependency_fingerprint,
            status=CONFIRM_ACTIVE, created_at=ts,
        )
        db.add(conf)
    db.flush()
    log_event(db, ts, "billing.confirmed", diner.name, session_id,
              {"plan_id": plan.id, "version": plan.version, "amount": share.amount_cents})
    return conf


def revoke_confirmation(db, session_id: int, diner_token: str, ts: int) -> dict:
    """撤销本人确认。若该确认对应份额已有成功付款，则拒绝（已收款不能靠撤销抹掉）。"""
    session = _lock_session(db, session_id)
    diner = require_diner(db, session_id, diner_token)
    plan = active_plan(db, session_id)
    if plan is None:
        raise DomainError(409, "当前没有生效中的方案确认可撤销")
    conf = db.scalar(select(Confirmation).where(
        Confirmation.plan_id == plan.id, Confirmation.diner_id == diner.id))
    if conf is None or conf.status != CONFIRM_ACTIVE:
        raise DomainError(409, "你当前没有生效中的确认")
    paid = db.scalars(select(Payment).where(
        Payment.diner_id == diner.id,
        Payment.status.in_([PAY_SUCCESS, PAY_LOST, PAY_PENDING]),
    )).all()
    if paid:
        raise DomainError(409, "你已有付款成功或结果未知的指令，不能撤销确认；款项事实查清前同意保持有效")
    conf.status = CONFIRM_REVOKED
    conf.revoke_reason = REVOKE_USER
    conf.revoked_at = ts
    # 若该方案已无人确认，退回草稿态，等待调整后重新确认
    remain = db.scalar(select(Confirmation).where(
        Confirmation.plan_id == plan.id, Confirmation.status == CONFIRM_ACTIVE).limit(1))
    if remain is None:
        plan.status = PLAN_DRAFT
    log_event(db, ts, "billing.confirm_revoked", diner.name, session_id,
              {"plan_id": plan.id, "version": plan.version})
    return {"revoked": True, "plan_status": plan.status}


def confirmation_valid(db, conf: Confirmation, plan: SplitPlan, diner: Diner) -> bool:
    """确认是否仍可沿用：本人在最新方案中的份额依赖指纹与确认时一致。"""
    share = db.scalar(select(PlanShare).where(
        PlanShare.plan_id == plan.id, PlanShare.diner_id == diner.id))
    if share is None:
        return False
    return conf.dependency_fingerprint == share.dependency_fingerprint \
        and conf.amount_cents == share.amount_cents


# ---------------- 模拟支付网关 ----------------

def gateway_call(db, request_no: str, kind: str, amount: int, mode: str, ts: int) -> GatewayTxn:
    """调用模拟网关。按 request_no 唯一：重传/查询永远命中同一笔，绝不二次扣款。

    mode: success 成功 / reject 拒绝 / lost 受理成功但响应丢失。
    """
    existing = db.scalar(select(GatewayTxn).where(
        GatewayTxn.request_no == request_no).with_for_update())
    if existing is not None:
        return existing
    outcome = {
        "success": GW_SUCCESS,
        "reject": GW_REJECTED,
        "lost": GW_LOST,
    }.get(mode)
    if outcome is None:
        raise DomainError(422, "支付模拟模式必须是 success / reject / lost")
    txn = GatewayTxn(
        request_no=request_no, kind=kind, amount_cents=amount, outcome=outcome,
        gateway_txn=f"GW-{kind.upper()}-{secrets.token_hex(6)}", created_at=ts,
    )
    db.add(txn)
    db.flush()
    return txn


def _diner_paid(db, diner_id: int) -> int:
    """该参与者已确认成功的付款总额（含丢响应后查实的 lost）。"""
    pays = db.scalars(select(Payment).where(
        Payment.diner_id == diner_id,
        Payment.status.in_([PAY_SUCCESS, PAY_LOST]))).all()
    return sum(p.amount_cents for p in pays)


def pay(db, session_id: int, diner_token: str, mode: str, request_no: str,
        ts: int, amount: int | None = None, idem_key: str | None = None) -> Payment:
    session = _lock_session(db, session_id)
    diner = require_diner(db, session_id, diner_token)
    plan = active_plan(db, session_id)
    if plan is None:
        raise DomainError(409, "没有生效中的分账方案，请先完成分担与本人确认")
    share = db.scalar(select(PlanShare).where(
        PlanShare.plan_id == plan.id, PlanShare.diner_id == diner.id).with_for_update())
    if share is None:
        raise DomainError(409, "生效方案中没有你的份额")

    # 必须本人确认且依赖未变（旧同意不能用于新金额，哪怕金额偶然相同）
    conf = db.scalar(select(Confirmation).where(
        Confirmation.plan_id == plan.id, Confirmation.diner_id == diner.id))
    if conf is None or conf.status != CONFIRM_ACTIVE:
        raise DomainError(409, "你尚未确认本人份额，不能付款")
    if not confirmation_valid(db, conf, plan, diner):
        raise DomainError(409, "你的确认依赖已变化，旧同意不能用于当前金额，请重新确认后再付")

    # 同一原请求号：直接返回既有指令（回执重传/查询不重复扣款）
    prior = db.scalar(select(Payment).where(Payment.request_no == request_no).with_for_update())
    if prior is not None:
        return prior

    # 存在结果未知的指令时，必须先凭原请求号查清，不能再发起新指令（避免重复扣款）
    unknown = db.scalars(select(Payment).where(
        Payment.diner_id == diner.id, Payment.status == PAY_PENDING)).all()
    if unknown:
        raise DomainError(
            409,
            "你有结果未知的付款指令，请先用原请求号查询查实，再决定是否补付，禁止直接重发",
        )

    paid = _diner_paid(db, diner.id)
    remaining = share.amount_cents - paid
    if remaining <= 0:
        raise DomainError(409, "你的份额已付清，无需再付；核对请用原请求号查询")
    if amount is None:
        amount = remaining  # 默认一次性付清剩余
    if amount <= 0:
        raise DomainError(422, "付款金额必须为正整数分")
    if amount > remaining:
        raise DomainError(
            409, f"本次最多可付剩余 {remaining} 分（应付 {share.amount_cents}，已付 {paid}）")

    payment = Payment(
        session_id=session_id, diner_id=diner.id, plan_id=plan.id,
        request_no=request_no, amount_cents=amount, status=PAY_PENDING,
        idem_key=idem_key, created_at=ts,
    )
    db.add(payment)
    db.flush()
    txn = gateway_call(db, request_no, "pay", amount, mode, ts)

    if txn.outcome == GW_SUCCESS:
        payment.status = PAY_SUCCESS
        payment.gateway_txn = txn.gateway_txn
        payment.settled_at = ts
    elif txn.outcome == GW_REJECTED:
        payment.status = PAY_FAILED
        payment.gateway_txn = txn.gateway_txn
        payment.settled_at = ts
    else:  # accepted_lost：网关已受理且真实成功，但本次响应丢失，指令保持结果未知
        payment.status = PAY_PENDING
        payment.gateway_txn = None
    log_event(db, ts, "billing.pay_" + payment.status, diner.name, session_id,
              {"request_no": request_no, "amount": amount, "mode": mode,
               "gateway": txn.gateway_txn, "remaining_after": max(0, remaining - amount)})
    return payment


def query_payment(db, session_id: int, diner_token: str, request_no: str, ts: int) -> Payment:
    """结果未知时只能凭原请求号查询；查到丢响应的成功则据实落账，绝不另收一次。"""
    diner = require_diner(db, session_id, diner_token)
    payment = db.scalar(select(Payment).where(
        Payment.request_no == request_no).with_for_update())
    if payment is None or payment.diner_id != diner.id:
        raise DomainError(404, "未找到该原请求号对应的付款指令")
    if payment.status == PAY_PENDING:
        txn = db.scalar(select(GatewayTxn).where(GatewayTxn.request_no == request_no))
        if txn is not None and txn.outcome == GW_LOST:
            payment.status = PAY_LOST
            payment.gateway_txn = txn.gateway_txn
            payment.settled_at = ts
            log_event(db, ts, "billing.pay_recovered", diner.name, session_id,
                      {"request_no": request_no, "gateway": txn.gateway_txn})
        elif txn is not None and txn.outcome == GW_SUCCESS:
            payment.status = PAY_SUCCESS
            payment.gateway_txn = txn.gateway_txn
            payment.settled_at = ts
    return payment


# ---------------- 取消未做菜的退款（独立跟踪） ----------------

def refund_cancelled_portion(db, session_id: int, line: OrderLine, portion_seq: int,
                             diner: Diner | None, ts: int, reason: str = "line_cancelled"):
    """对一份被取消且未开做的菜登记退款。结果未知，不计入已退。"""
    request_no = f"RF-{session_id}-L{line.line_no}-{portion_seq}-{secrets.token_hex(4)}"
    refund = Refund(
        session_id=session_id, diner_id=diner.id if diner else None,
        line_id=line.id, portion_seq=portion_seq, amount_cents=line.unit_price,
        request_no=request_no, status=REFUND_UNKNOWN, reason=reason, created_at=ts,
    )
    db.add(refund)
    db.flush()
    # 模拟退款网关：先挂起为 unknown（结果未知），由收银端据实查询确认
    txn = GatewayTxn(
        request_no=request_no, kind="refund", amount_cents=line.unit_price,
        outcome=GW_LOST, gateway_txn=f"GW-REFUND-{secrets.token_hex(6)}", created_at=ts,
    )
    db.add(txn)
    log_event(db, ts, "billing.refund_opened", "system", session_id,
              {"request_no": request_no, "line_no": line.line_no,
               "portion": portion_seq, "amount": line.unit_price})
    return refund


def query_refund(db, session_id: int, request_no: str, ts: int, staff=None) -> Refund:
    refund = db.scalar(select(Refund).where(
        Refund.request_no == request_no).with_for_update())
    if refund is None or refund.session_id != session_id:
        raise DomainError(404, "未找到该退款请求号")
    if refund.status == REFUND_UNKNOWN:
        txn = db.scalar(select(GatewayTxn).where(GatewayTxn.request_no == request_no))
        # 模拟网关确认退款真实成功
        if txn is not None and txn.outcome in (GW_LOST, GW_SUCCESS):
            refund.status = REFUND_SUCCESS
            refund.gateway_txn = txn.gateway_txn
            refund.settled_at = ts
            log_event(db, ts, "billing.refund_confirmed",
                      staff.username if staff else "system", session_id,
                      {"request_no": request_no, "amount": refund.amount_cents})
    return refund


# ---------------- 重分担后的确认有效性（依赖比对，模型 B） ----------------

def revalidate_after_bill_change(db, session_id: int, ts: int):
    """账单修订（加菜/退菜）后：旧方案指纹与当前账单不符，将方案标记为 superseded。

    不预先撤销任何确认——谁需要重确认，由下一次 create_plan 的结转逻辑按个人依赖指纹
    精准判定（模型 B：依赖不变者结转、可继续付款；依赖变化者重确认）。
    已成功/结果未知的付款始终保留其归属人，已收款不随重新分担挪人。
    """
    plan = latest_plan(db, session_id)
    if plan is None or plan.bill_fingerprint == bill_fingerprint(db, session_id):
        return
    if plan.status != PLAN_SUPERSEDED:
        plan.status = PLAN_SUPERSEDED
        log_event(db, ts, "billing.plan_invalidated", "system", session_id,
                  {"plan_id": plan.id, "reason": "bill_changed"})


# ---------------- 结清与汇总 ----------------

def settlement_view(db, session_id: int) -> dict:
    plan = latest_plan(db, session_id)
    diners = db.scalars(select(Diner).where(
        Diner.session_id == session_id).order_by(Diner.seq)).all()
    total = bill_total(db, session_id)
    rows = []
    paid_total = 0
    for d in diners:
        amount, dep, conf_status, plan_id = None, None, None, None
        if plan is not None:
            share = db.scalar(select(PlanShare).where(
                PlanShare.plan_id == plan.id, PlanShare.diner_id == d.id))
            if share is not None:
                amount = share.amount_cents
                dep = share.dependency_fingerprint
                plan_id = plan.id
        conf = None
        if plan is not None:
            conf = db.scalar(select(Confirmation).where(
                Confirmation.plan_id == plan.id, Confirmation.diner_id == d.id))
        pays = db.scalars(select(Payment).where(Payment.diner_id == d.id)).all()
        success = [p for p in pays if p.status in (PAY_SUCCESS, PAY_LOST)]
        pending = [p for p in pays if p.status == PAY_PENDING]
        paid_amt = sum(p.amount_cents for p in success)
        paid_total += paid_amt
        # 确认是否仍有效（依赖指纹比对）
        conf_valid = False
        if conf is not None and conf.status == CONFIRM_ACTIVE and dep is not None:
            conf_valid = conf.dependency_fingerprint == dep and conf.amount_cents == amount
        if amount is None:
            settled = False
        elif amount == 0:
            settled = conf_valid  # 零金额份额凭有效确认即视为结清
        else:
            settled = paid_amt >= amount  # 支持多次部分付款，累计付清即结清
        rows.append({
            "diner_id": d.id, "seq": d.seq, "name": d.name, "left": d.left_at is not None,
            "amount_cents": amount,
            "confirmed": conf is not None and conf.status == CONFIRM_ACTIVE,
            "confirmation_valid": conf_valid,
            "paid_cents": paid_amt,
            "remaining_cents": None if amount is None else max(0, amount - paid_amt),
            "pending_cents": sum(p.amount_cents for p in pending),
            "settled": settled,
            "payments": [{"request_no": p.request_no, "amount_cents": p.amount_cents,
                          "status": p.status, "gateway_txn": p.gateway_txn} for p in pays],
        })
    refunds = db.scalars(select(Refund).where(Refund.session_id == session_id)
                         ).all()
    refund_success = sum(r.amount_cents for r in refunds if r.status == REFUND_SUCCESS)
    refund_unknown = sum(r.amount_cents for r in refunds if r.status == REFUND_UNKNOWN)
    all_settled = bool(rows) and all(r["settled"] for r in rows) and total > 0 and (
        plan is not None and plan.status == PLAN_ACTIVE)
    return {
        "total_cents": total,
        "paid_cents": paid_total,
        "net_cents": paid_total - refund_success,
        "refund_succeeded_cents": refund_success,
        "refund_unknown_cents": refund_unknown,
        "all_settled": all_settled,
        "plan_version": plan.version if plan else None,
        "plan_status": plan.status if plan else None,
        "rows": rows,
    }


def sync_refunds_for_session(db, session_id: int, ts: int) -> list[Refund]:
    """扫描本桌所有「未开做即取消」的份，对已收款的桌次登记独立退款跟踪。

    - 已取消（queued→cancelled）的份才退；已开做/处置的份不退（耗用不回库，菜钱仍计）。
    - 逐行认领方案下，退款归属到认下该份的参与者；平分方案无逐份归属，记桌级退款（diner 为空）。
    - 同一 (行, 份) 只登记一次；桌次尚无任何成功收款时不产生退款（账单直接下调即可）。
    - 新登记退款一律 unknown（结果未知），不计入已退，须经原请求号查询确认。
    """
    collected = db.scalar(select(Payment).where(
        Payment.session_id == session_id,
        Payment.status.in_([PAY_SUCCESS, PAY_LOST])).limit(1))
    if collected is None:
        return []
    cancelled_items = db.scalars(
        select(WorkItem)
        .join(OrderLine, WorkItem.line_id == OrderLine.id)
        .where(WorkItem.session_id == session_id, WorkItem.status == "cancelled")
        .order_by(WorkItem.id)
    ).all()
    plan = latest_plan(db, session_id)
    created = []
    for item in cancelled_items:
        existed = db.scalar(select(Refund).where(
            Refund.session_id == session_id,
            Refund.line_id == item.line_id,
            Refund.portion_seq == item.seq).limit(1))
        if existed is not None:
            continue
        line = db.get(OrderLine, item.line_id)
        claimant = None
        if plan is not None:
            claim = db.scalar(select(PlanClaim).where(
                PlanClaim.plan_id == plan.id,
                PlanClaim.line_id == item.line_id,
                PlanClaim.portion_seq == item.seq))
            if claim is not None:
                claimant = db.get(Diner, claim.diner_id)
        created.append(refund_cancelled_portion(
            db, session_id, line, item.seq, claimant, ts))
    return created


def after_bill_mutation(db, session_id: int, ts: int) -> dict:
    """下单加菜 / 退菜 / 减份 / 撤行后的统一分账联动：先退款登记，再失效过期同意。"""
    refunds = sync_refunds_for_session(db, session_id, ts)
    revalidate_after_bill_change(db, session_id, ts)
    return {"refunds_opened": len(refunds)}


def assert_settled_before_close(db, session_id: int):
    """关桌结账前：金额必须分完且每位都已结清，结果未知的付款/退款不得视为已结清。"""
    view = settlement_view(db, session_id)
    if view["total_cents"] <= 0:
        raise DomainError(409, "账单金额为零，无需分账结清")
    if view["plan_status"] != PLAN_ACTIVE:
        raise DomainError(409, "分账方案尚未生效，存在未确认的份额，不能结清关桌")
    unsettled = [r["name"] for r in view["rows"] if not r["settled"]]
    if unsettled:
        raise DomainError(409, f"金额未分完/未付清不能结清，待处理参与者：{'、'.join(unsettled)}")
    unknown_pay = db.scalars(select(Payment).where(
        Payment.session_id == session_id, Payment.status == PAY_PENDING)).all()
    if unknown_pay:
        raise DomainError(409, "存在结果未知的付款指令，请凭原请求号查清后再结清")
    unknown_ref = db.scalars(select(Refund).where(
        Refund.session_id == session_id, Refund.status == REFUND_UNKNOWN)).all()
    if unknown_ref:
        raise DomainError(409, "存在结果未知的退款，未知退款不算已退，请查清后再结清")
