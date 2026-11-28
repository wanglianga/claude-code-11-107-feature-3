"""核心领域服务：所有状态流转都在事务内完成，行锁保证并发正确性。"""
import json

from sqlalchemy import select

from ..clock import get_now
from ..models import (
    Dish,
    DisposalTask,
    DiningSession,
    EventLog,
    IdempotencyRecord,
    OrderLine,
    OrderRound,
    Staff,
    WorkItem,
)

# 工作项状态
QUEUED, COOKING, READY, SERVING, SERVED, CANCELLED, DISPOSAL = (
    "queued",
    "cooking",
    "ready",
    "serving",
    "served",
    "cancelled",
    "disposal",
)
ACTIVE_ITEM_STATES = (QUEUED, COOKING, READY, SERVING)


class DomainError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def log_event(db, ts, kind, actor, session_id=None, payload=None):
    db.add(
        EventLog(
            ts=ts,
            kind=kind,
            actor=actor,
            session_id=session_id,
            payload=json.dumps(payload or {}, ensure_ascii=False),
        )
    )


def idem_get(db, key: str, scope: str):
    if not key:
        return None
    rec = db.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.key == key, IdempotencyRecord.scope == scope
        )
    )
    if rec:
        return rec.status_code, json.loads(rec.body)
    return None


def idem_put(db, key: str, scope: str, status_code: int, body: dict, ts: int):
    if not key:
        return
    db.add(
        IdempotencyRecord(
            key=key,
            scope=scope,
            status_code=status_code,
            body=json.dumps(body, ensure_ascii=False),
            created_at=ts,
        )
    )


def lock_dishes(db, codes):
    """按 code 排序加行锁，避免并发预留死锁。"""
    rows = []
    for code in sorted(set(codes)):
        dish = db.scalar(select(Dish).where(Dish.code == code).with_for_update())
        if dish is None:
            raise DomainError(404, f"菜品 {code} 不存在")
        rows.append(dish)
    return rows


def available(dish: Dish) -> int:
    return dish.daily_total - dish.reserved - dish.consumed


# ---------------- 顾客侧 ----------------

def create_session(db, physical_table_no: str, ts: int) -> DiningSession:
    # 先插入取得 SERIAL 主键，再由主键派生稳定桌次号，避免 count() 在并发下重号
    session = DiningSession(
        code="PENDING",
        physical_table_no=physical_table_no,
        status="active",
        next_line_no=1,
        created_at=ts,
    )
    db.add(session)
    db.flush()
    session.code = f"T-{1000 + session.id}"
    log_event(db, ts, "session.created", "customer", session.id,
              {"code": session.code, "physical_table_no": physical_table_no})
    return session


def validate_spec(dish: Dish, spec: dict) -> str:
    options = json.loads(dish.spec_options)
    if set(spec.keys()) != set(options.keys()):
        raise DomainError(422, f"{dish.code} 规格项应为 {sorted(options.keys())}")
    for k, v in spec.items():
        if v not in options[k]:
            raise DomainError(422, f"{dish.code} 的 {k} 必须取自 {options[k]}")
    return "；".join(f"{k}:{v}" for k, v in spec.items())


def confirm_order(db, session_id: int, payload: dict, ts: int) -> OrderRound:
    session = db.get(DiningSession, session_id)
    if session is None:
        raise DomainError(404, "桌次不存在")
    if session.status != "active":
        raise DomainError(409, f"桌次 {session.code} 已结束，不能再下单")

    lines_in = payload["lines"]
    dish_map = {d.code: d for d in lock_dishes(db, [l["dish_code"] for l in lines_in])}

    # 汇总同菜需求并校验可售份量
    need = {}
    for l in lines_in:
        need[l["dish_code"]] = need.get(l["dish_code"], 0) + l["qty"]
    for code, qty in need.items():
        if available(dish_map[code]) < qty:
            raise DomainError(
                409,
                f"{dish_map[code].name} 可售不足：需要 {qty}，剩余 {available(dish_map[code])}",
            )

    round_no = db.query(OrderRound).filter_by(session_id=session.id).count() + 1
    rnd = OrderRound(
        session_id=session.id,
        round_no=round_no,
        dispatch_policy=payload["dispatch_policy"],
        status="open",
        created_at=ts,
    )
    db.add(rnd)
    db.flush()

    for l in lines_in:
        dish = dish_map[l["dish_code"]]
        spec_text = validate_spec(dish, l["spec"])
        line_no = session.next_line_no
        session.next_line_no += 1
        line = OrderLine(
            session_id=session.id,
            round_id=rnd.id,
            line_no=line_no,
            dish_code=dish.code,
            dish_name_snapshot=dish.name,
            spec_snapshot=json.dumps(l["spec"], ensure_ascii=False),
            spec_text=spec_text,
            unit_price=dish.price,
            qty=l["qty"],
            original_qty=l["qty"],
            remark=l.get("remark", ""),
            status="active",
            created_at=ts,
        )
        db.add(line)
        db.flush()
        # 预留份量
        dish.reserved += l["qty"]
        for seq in range(1, l["qty"] + 1):
            db.add(
                WorkItem(
                    code=f"WI-S{session.id}L{line_no}-{seq}",
                    line_id=line.id,
                    session_id=session.id,
                    round_id=rnd.id,
                    station=dish.station,
                    seq=seq,
                    status=QUEUED,
                )
            )
        log_event(db, ts, "order.confirmed", "customer", session.id,
                  {"round": round_no, "line_no": line_no, "dish": dish.code, "qty": l["qty"]})
    db.flush()
    _billing_sync(db, session.id, ts)
    return rnd


def _billing_sync(db, session_id: int, ts: int):
    """账单内容变化后联动分账：登记取消份退款并失效过期同意（延迟导入避免循环依赖）。"""
    try:
        from . import billing
        billing.after_bill_mutation(db, session_id, ts)
    except Exception as exc:  # pragma: no cover - 分账联动不应阻断核心下单
        log_event(db, ts, "billing.sync_failed", "system", session_id, {"error": str(exc)})


def cancel_line(db, line_id: int, ts: int) -> OrderLine:
    """未开做退单：全部工作项仍 queued 才允许，释放预留。"""
    line = db.get(OrderLine, line_id)
    if line is None:
        raise DomainError(404, "点单行不存在")
    if line.status != "active":
        raise DomainError(409, f"行 L{line.line_no} 当前状态 {line.status}，不能退单")
    items = db.scalars(
        select(WorkItem).where(WorkItem.line_id == line.id).with_for_update()
    ).all()
    started = [i for i in items if i.status != QUEUED]
    if started:
        raise DomainError(
            409,
            f"行 L{line.line_no} 已有 {len(started)} 份开做/出餐，普通退单被拒绝；"
            "如需撤行请由值班经理走撤行处置流程",
        )
    dish = db.scalar(select(Dish).where(Dish.code == line.dish_code).with_for_update())
    for item in items:
        item.status = CANCELLED
    dish.reserved -= len(items)
    line.status = "cancelled"
    log_event(db, ts, "line.cancelled", "customer", line.session_id,
              {"line_no": line.line_no, "released": len(items)})
    _release_held(db, line.round_id)
    _maybe_end_round(db, line.round_id, ts)
    _billing_sync(db, line.session_id, ts)
    return line


def reduce_line(db, line_id: int, new_qty: int, ts: int) -> OrderLine:
    """改单减份：只能减掉仍 queued 的尾部份；撞到开做则整体拒绝。"""
    line = db.get(OrderLine, line_id)
    if line is None:
        raise DomainError(404, "点单行不存在")
    if line.status != "active":
        raise DomainError(409, f"行 L{line.line_no} 非活动状态，不能改单")
    if new_qty >= line.qty:
        raise DomainError(422, "减份后的数量必须小于当前份数")
    remove = line.qty - new_qty
    items = db.scalars(
        select(WorkItem)
        .where(WorkItem.line_id == line.id)
        .order_by(WorkItem.seq.desc())
        .with_for_update()
    ).all()
    tail = items[:remove]
    if any(i.status != QUEUED for i in tail):
        raise DomainError(409, f"行 L{line.line_no} 尾部 {remove} 份中已有开做，改单被拒绝且未改动任何数据")
    dish = db.scalar(select(Dish).where(Dish.code == line.dish_code).with_for_update())
    for item in tail:
        item.status = CANCELLED
    dish.reserved -= remove
    line.qty = new_qty
    log_event(db, ts, "line.reduced", "customer", line.session_id,
              {"line_no": line.line_no, "removed": remove})
    _release_held(db, line.round_id)
    if new_qty == 0:
        line.status = "cancelled"
        _maybe_end_round(db, line.round_id, ts)
    _billing_sync(db, line.session_id, ts)
    return line


def withdraw_line(db, line_id: int, staff: Staff, ts: int) -> dict:
    """经理撤行：未开做的释放预留；已开做的生成处置事项，耗用不退回。"""
    line = db.get(OrderLine, line_id)
    if line is None:
        raise DomainError(404, "点单行不存在")
    if line.status not in ("active",):
        raise DomainError(409, f"行 L{line.line_no} 已终结，不能撤行")
    items = db.scalars(
        select(WorkItem).where(WorkItem.line_id == line.id).with_for_update()
    ).all()
    dish = db.scalar(select(Dish).where(Dish.code == line.dish_code).with_for_update())
    released, disposed = 0, 0
    for item in items:
        if item.status == QUEUED:
            item.status = CANCELLED
            dish.reserved -= 1
            released += 1
        elif item.status in (COOKING, READY, SERVING):
            item.status = DISPOSAL
            db.add(DisposalTask(
                work_item_id=item.id,
                session_id=line.session_id,
                reason="line_cancelled",
                status="open",
                created_at=ts,
                note=f"经理 {staff.name} 撤行 L{line.line_no}",
            ))
            disposed += 1
        # 已 served 的不可撤；已 disposal/cancelled 跳过
    served_n = sum(1 for i in items if i.status == SERVED)
    if served_n:
        _refresh_line_status(db, line.round_id)
    else:
        line.status = "cancelled"
    log_event(db, ts, "line.withdrawn", staff.username, line.session_id,
              {"line_no": line.line_no, "released": released, "disposed": disposed})
    _release_held(db, line.round_id)
    _maybe_end_round(db, line.round_id, ts)
    _billing_sync(db, line.session_id, ts)
    return {"released": released, "disposed": disposed}


# ---------------- 厨房侧 ----------------

def _lock_item(db, item_id: int) -> WorkItem:
    item = db.scalar(select(WorkItem).where(WorkItem.id == item_id).with_for_update())
    if item is None:
        raise DomainError(404, f"工作项 {item_id} 不存在")
    return item


def start_items(db, item_ids: list[int], staff: Staff, ts: int) -> dict:
    if staff.role != "chef":
        raise DomainError(403, "仅厨师可开做")
    started, skipped = [], []
    for item_id in item_ids:
        item = _lock_item(db, item_id)
        if item.station != staff.station:
            raise DomainError(403, f"厨师 {staff.name} 属 {staff.station} 工位，不能操作 {item.station} 工位的 {item.code}")
        if item.status == COOKING:
            skipped.append({"code": item.code, "reason": "已在制作中，重复回执不产生新工作项"})
            continue
        if item.status != QUEUED:
            raise DomainError(409, f"{item.code} 状态为 {item.status}，不能开做")
        dish = db.scalar(select(Dish).where(Dish.code == db.get(OrderLine, item.line_id).dish_code).with_for_update())
        # 预留转实际耗用
        dish.reserved -= 1
        dish.consumed += 1
        item.status = COOKING
        item.started_by = staff.id
        item.started_at = ts
        item.cook_due_at = ts + dish.cook_seconds
        started.append({"code": item.code, "due_at": item.cook_due_at})
        log_event(db, ts, "item.started", staff.username, item.session_id,
                  {"code": item.code, "station": item.station})
    return {"started": started, "skipped": skipped}


def complete_items(db, item_ids: list[int], staff: Staff | None, ts: int,
                   actor: str = "chef") -> dict:
    """做好确认：必须已到制作耗时。staff=None 表示模拟器系统动作。"""
    ready_codes = []
    for item_id in item_ids:
        item = _lock_item(db, item_id)
        if staff is not None:
            if staff.role != "chef" or item.station != staff.station:
                raise DomainError(403, f"无权在 {item.station} 工位确认 {item.code} 做好")
        if item.status == READY:
            ready_codes.append(item.code)
            continue
        if item.status != COOKING:
            raise DomainError(409, f"{item.code} 状态为 {item.status}，不能确认做好")
        if ts < item.cook_due_at:
            raise DomainError(409, f"{item.code} 尚未到做好时刻（还需 {item.cook_due_at - ts} 秒）")
        line = db.get(OrderLine, item.line_id)
        dish = db.scalar(select(Dish).where(Dish.code == line.dish_code).with_for_update())
        item.status = READY
        item.ready_at = ts
        item.ready_deadline = ts + dish.max_wait_seconds
        ready_codes.append(item.code)
        log_event(db, ts, "item.ready", actor, item.session_id,
                  {"code": item.code, "deadline": item.ready_deadline})
    # 齐套/分次放行
    round_ids = {db.get(WorkItem, iid).round_id for iid in item_ids}
    for rid in round_ids:
        _release_held(db, rid)
    return {"ready": ready_codes}


def auto_complete_due(db, ts: int) -> dict:
    """模拟器：把所有到时的制作中工作项一次做好。"""
    due = db.scalars(
        select(WorkItem).where(WorkItem.status == COOKING, WorkItem.cook_due_at <= ts)
    ).all()
    if not due:
        return {"ready": []}
    return complete_items(db, [i.id for i in due], None, ts, actor="simulator")


def _release_held(db, round_id: int):
    """齐套策略：本轮已无 queued/cooking 时，放行全部暂存成品（一次交接）。"""
    rnd = db.get(OrderRound, round_id)
    if rnd.dispatch_policy != "batch":
        return
    pending = db.scalar(
        select(WorkItem.id).where(
            WorkItem.round_id == round_id,
            WorkItem.status.in_([QUEUED, COOKING]),
        ).limit(1)
    )
    if pending is not None:
        held = db.scalars(
            select(WorkItem).where(WorkItem.round_id == round_id, WorkItem.status == READY)
        ).all()
        for h in held:
            h.held = True
        return
    held = db.scalars(
        select(WorkItem).where(WorkItem.round_id == round_id, WorkItem.status == READY)
    ).all()
    for h in held:
        h.held = False


def sweep_timeouts(db, ts: int) -> list[int]:
    """时钟推进后：超过菜单等待时长的成品强制转处置。"""
    expired = db.scalars(
        select(WorkItem).where(
            WorkItem.status == READY,
            WorkItem.ready_deadline <= ts,
        ).with_for_update(skip_locked=True)
    ).all()
    out = []
    for item in expired:
        item.status = DISPOSAL
        db.add(DisposalTask(
            work_item_id=item.id,
            session_id=item.session_id,
            reason="wait_exceeded",
            status="open",
            created_at=ts,
            note=f"{item.code} 超过等待时限（截止 {item.ready_deadline}）",
        ))
        out.append(item.id)
        log_event(db, ts, "item.timeout_disposal", "system", item.session_id,
                  {"code": item.code, "deadline": item.ready_deadline})
    for rid in {i.round_id for i in expired}:
        _release_held(db, rid)
        _maybe_end_round(db, rid, ts)
    return out


# ---------------- 传菜侧 ----------------

def handover(db, item_ids: list[int], staff: Staff, ts: int) -> dict:
    if staff.role != "runner":
        raise DomainError(403, "仅传菜员可接手成品")
    taken, rejected = [], []
    for item_id in item_ids:
        item = _lock_item(db, item_id)
        session = db.get(DiningSession, item.session_id)
        if session.status != "active":
            raise DomainError(409, f"旧桌次 {session.code} 已结束，拒绝晚到的接手回执（{item.code}）")
        if item.status == SERVING and item.handed_by == staff.id:
            rejected.append({"code": item.code, "reason": "你已接手过该份，幂等回执不重复计数"})
            continue
        if item.status != READY:
            raise DomainError(409, f"{item.code} 状态为 {item.status}，不能接手；可能已被他人接手")
        if item.held:
            raise DomainError(409, f"{item.code} 仍在齐套暂存中，暂不能接手")
        item.status = SERVING
        item.handed_by = staff.id
        item.handed_at = ts
        taken.append(item.code)
        log_event(db, ts, "item.handed", staff.username, item.session_id, {"code": item.code})
    return {"taken": taken, "rejected": rejected}


def serve(db, item_ids: list[int], staff: Staff, ts: int) -> dict:
    if staff.role != "runner":
        raise DomainError(403, "仅传菜员可确认到桌")
    served, rejected = [], []
    for item_id in item_ids:
        item = _lock_item(db, item_id)
        if item.status == SERVED:
            rejected.append({"code": item.code, "reason": "该份已到桌，重复回执不产生新记录"})
            continue
        if item.status != SERVING:
            raise DomainError(409, f"{item.code} 状态为 {item.status}，不能确认到桌")
        if item.handed_by != staff.id:
            other = db.get(Staff, item.handed_by)
            raise DomainError(403, f"{item.code} 由 {other.name} 接手，只有接手人可确认送达")
        item.status = SERVED
        item.served_by = staff.id
        item.served_at = ts
        served.append(item.code)
        log_event(db, ts, "item.served", staff.username, item.session_id, {"code": item.code})
    round_ids = set()
    for iid in item_ids:
        round_ids.add(db.get(WorkItem, iid).round_id)
    for rid in round_ids:
        _refresh_line_status(db, rid)
        _maybe_end_round(db, rid, ts)
    return {"served": served, "rejected": rejected}


# ---------------- 处置与轮次终结 ----------------

def confirm_disposal(db, task_id: int, staff: Staff, ts: int, note: str) -> DisposalTask:
    if staff.role != "manager":
        raise DomainError(403, "仅值班经理可确认处置")
    task = db.get(DisposalTask, task_id)
    if task is None:
        raise DomainError(404, "处置事项不存在")
    if task.status == "confirmed":
        raise DomainError(409, "处置事项已确认，重复提交不产生新事项")
    task.status = "confirmed"
    task.confirmed_at = ts
    task.confirmed_by = staff.id
    if note:
        task.note = (task.note + " | " + note)[:256]
    log_event(db, ts, "disposal.confirmed", staff.username, task.session_id,
              {"task_id": task.id, "work_item_id": task.work_item_id})
    item = db.get(WorkItem, task.work_item_id)
    _maybe_end_round(db, item.round_id, ts)
    return task


def _refresh_line_status(db, round_id: int):
    lines = db.scalars(select(OrderLine).where(OrderLine.round_id == round_id)).all()
    for line in lines:
        if line.status != "active":
            continue
        items = db.scalars(select(WorkItem).where(WorkItem.line_id == line.id)).all()
        active = [i for i in items if i.status in ACTIVE_ITEM_STATES]
        served_n = sum(1 for i in items if i.status == SERVED)
        if not active:
            line.status = "fully_served" if served_n else "cancelled"


def _maybe_end_round(db, round_id: int, ts: int):
    rnd = db.get(OrderRound, round_id)
    if rnd is None or rnd.status == "ended":
        return
    items = db.scalars(select(WorkItem).where(WorkItem.round_id == round_id)).all()
    if any(i.status in ACTIVE_ITEM_STATES for i in items):
        return
    # 所有处置事项必须确认完
    open_tasks = db.scalars(
        select(DisposalTask).join(WorkItem, DisposalTask.work_item_id == WorkItem.id)
        .where(WorkItem.round_id == round_id, DisposalTask.status == "open")
    ).all()
    if open_tasks:
        return
    rnd.status = "ended"
    rnd.ended_at = ts
    _refresh_line_status(db, round_id)
    log_event(db, ts, "round.ended", "system", rnd.session_id, {"round": rnd.round_no})


def end_session(db, session_id: int, ts: int) -> DiningSession:
    session = db.get(DiningSession, session_id)
    if session is None:
        raise DomainError(404, "桌次不存在")
    rounds = db.scalars(select(OrderRound).where(OrderRound.session_id == session_id)).all()
    if not rounds:
        raise DomainError(409, "该桌次还没有任何点单轮次")
    if any(r.status != "ended" for r in rounds):
        raise DomainError(409, "仍有轮次未结束（存在未送达或未确认处置的菜），不能结账关桌")
    # 分账结清守卫：金额分完、本人确认、全部付清、无结果未知的付款/退款
    from . import billing
    billing.assert_settled_before_close(db, session_id)
    session.status = "ended"
    session.ended_at = ts
    log_event(db, ts, "session.ended", "manager", session.id, {"code": session.code})
    return session
