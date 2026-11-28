import json

from sqlalchemy import select

from .models import (
    Dish,
    DisposalTask,
    DiningSession,
    OrderLine,
    OrderRound,
    Staff,
    WorkItem,
)
from .services.domain import ACTIVE_ITEM_STATES, available


def staff_out(s: Staff) -> dict:
    return {
        "id": s.id,
        "username": s.username,
        "name": s.name,
        "role": s.role,
        "station": s.station,
    }


def dish_out(d: Dish) -> dict:
    return {
        "code": d.code,
        "name": d.name,
        "station": d.station,
        "cook_seconds": d.cook_seconds,
        "max_wait_seconds": d.max_wait_seconds,
        "daily_total": d.daily_total,
        "reserved": d.reserved,
        "consumed": d.consumed,
        "available": available(d),
        "price": d.price,
        "spec_options": json.loads(d.spec_options),
    }


def item_out(db, i: WorkItem) -> dict:
    line = db.get(OrderLine, i.line_id)
    dish = db.get(Dish, line.dish_code)
    started_by = db.get(Staff, i.started_by) if i.started_by else None
    handed_by = db.get(Staff, i.handed_by) if i.handed_by else None
    served_by = db.get(Staff, i.served_by) if i.served_by else None
    return {
        "id": i.id,
        "code": i.code,
        "line_no": line.line_no,
        "line_id": i.line_id,
        "seq": i.seq,
        "station": i.station,
        "dish_code": line.dish_code,
        "dish_name": line.dish_name_snapshot,
        "spec_text": line.spec_text,
        "cook_seconds": dish.cook_seconds,
        "max_wait_seconds": dish.max_wait_seconds,
        "status": i.status,
        "held": i.held,
        "started_at": i.started_at,
        "cook_due_at": i.cook_due_at,
        "ready_at": i.ready_at,
        "ready_deadline": i.ready_deadline,
        "handed_at": i.handed_at,
        "served_at": i.served_at,
        "started_by": started_by.name if started_by else None,
        "handed_by": handed_by.name if handed_by else None,
        "served_by": served_by.name if served_by else None,
    }


def line_out(db, line: OrderLine) -> dict:
    items = db.scalars(
        select(WorkItem).where(WorkItem.line_id == line.id).order_by(WorkItem.seq)
    ).all()
    served = sum(1 for i in items if i.status == "served")
    in_progress = sum(1 for i in items if i.status in ACTIVE_ITEM_STATES)
    return {
        "id": line.id,
        "line_no": line.line_no,
        "round_id": line.round_id,
        "dish_code": line.dish_code,
        "dish_name": line.dish_name_snapshot,
        "spec": json.loads(line.spec_snapshot),
        "spec_text": line.spec_text,
        "unit_price": line.unit_price,
        "qty": line.qty,
        "original_qty": line.original_qty,
        "remark": line.remark,
        "status": line.status,
        "served_qty": served,
        "in_progress_qty": in_progress,
        "items": [item_out(db, i) for i in items],
    }


def round_out(db, rnd: OrderRound) -> dict:
    lines = db.scalars(
        select(OrderLine).where(OrderLine.round_id == rnd.id).order_by(OrderLine.line_no)
    ).all()
    return {
        "id": rnd.id,
        "round_no": rnd.round_no,
        "dispatch_policy": rnd.dispatch_policy,
        "status": rnd.status,
        "created_at": rnd.created_at,
        "ended_at": rnd.ended_at,
        "lines": [line_out(db, l) for l in lines],
    }


def session_out(db, s: DiningSession, now: int) -> dict:
    rounds = db.scalars(
        select(OrderRound)
        .where(OrderRound.session_id == s.id)
        .order_by(OrderRound.round_no)
    ).all()
    items = db.scalars(
        select(WorkItem).where(WorkItem.session_id == s.id)
    ).all()
    # 顾客尚未收到：仍在流程中的份 + 转处置（永远收不到）的份
    not_received = [
        item_out(db, i)
        for i in items
        if i.status in ACTIVE_ITEM_STATES or i.status == "disposal"
    ]
    return {
        "id": s.id,
        "code": s.code,
        "physical_table_no": s.physical_table_no,
        "status": s.status,
        "created_at": s.created_at,
        "ended_at": s.ended_at,
        "sim_now": now,
        "rounds": [round_out(db, r) for r in rounds],
        "not_received_count": len(not_received),
        "not_received": not_received,
    }


def disposal_out(db, t: DisposalTask) -> dict:
    item = db.get(WorkItem, t.work_item_id)
    line = db.get(OrderLine, item.line_id)
    confirmer = db.get(Staff, t.confirmed_by) if t.confirmed_by else None
    return {
        "id": t.id,
        "work_item_code": item.code,
        "line_no": line.line_no,
        "session_code": db.get(DiningSession, t.session_id).code,
        "reason": t.reason,
        "status": t.status,
        "created_at": t.created_at,
        "confirmed_at": t.confirmed_at,
        "confirmed_by": confirmer.name if confirmer else None,
        "note": t.note,
    }


# ---------------- 分账 / 付款 / 退款 ----------------

def diner_out(d) -> dict:
    return {
        "id": d.id,
        "seq": d.seq,
        "name": d.name,
        "token": d.token,  # 虚构系统：顾客页凭此 token 做本人操作
        "left": d.left_at is not None,
    }


def plan_out(db, plan) -> dict:
    from .models import PlanClaim, PlanShare, Diner
    shares = db.scalars(select(PlanShare).where(PlanShare.plan_id == plan.id)).all()
    claims = db.scalars(select(PlanClaim).where(PlanClaim.plan_id == plan.id)).all()
    share_list = []
    for s in shares:
        d = db.get(Diner, s.diner_id)
        share_list.append({
            "diner_id": s.diner_id,
            "diner_seq": d.seq,
            "diner_name": d.name,
            "amount_cents": s.amount_cents,
        })
    claim_list = []
    for c in claims:
        d = db.get(Diner, c.diner_id)
        line = db.get(OrderLine, c.line_id)
        claim_list.append({
            "line_id": c.line_id,
            "line_no": line.line_no,
            "portion_seq": c.portion_seq,
            "diner_id": c.diner_id,
            "diner_name": d.name,
            "unit_price": c.unit_price,
        })
    return {
        "id": plan.id,
        "version": plan.version,
        "method": plan.method,
        "status": plan.status,
        "total_cents": plan.total_cents,
        "bill_fingerprint": plan.bill_fingerprint,
        "shares": sorted(share_list, key=lambda x: x["diner_seq"]),
        "claims": claim_list,
    }


def refund_out(db, r) -> dict:
    from .models import Diner
    diner = db.get(Diner, r.diner_id) if r.diner_id else None
    line = db.get(OrderLine, r.line_id)
    return {
        "id": r.id,
        "request_no": r.request_no,
        "line_no": line.line_no,
        "portion_seq": r.portion_seq,
        "amount_cents": r.amount_cents,
        "status": r.status,  # unknown 不算已退 / succeeded / failed
        "gateway_txn": r.gateway_txn,
        "diner_name": diner.name if diner else None,
        "reason": r.reason,
        "created_at": r.created_at,
        "settled_at": r.settled_at,
    }


def billing_board(db, session) -> dict:
    """分账收银台聚合视图：账单行 + 参与者 + 最新方案 + 每人结清状态 + 退款。"""
    from .models import Diner as DinerModel, PlanClaim, Refund, SplitPlan
    from .services import billing

    lines = billing.billable_lines(db, session.id)
    bill = []
    for line, billable_qty in lines:
        seqs = billing.billable_portion_seqs(db, line)
        portions = [{"portion_seq": seq, "line_id": line.id, "line_no": line.line_no}
                    for seq in seqs]
        bill.append({
            "line_id": line.id,
            "line_no": line.line_no,
            "dish_code": line.dish_code,
            "dish_name": line.dish_name_snapshot,
            "spec_text": line.spec_text,
            "unit_price": line.unit_price,
            "qty": billable_qty,
            "original_qty": line.original_qty,
            "line_total": line.unit_price * billable_qty,
            "portions": portions,
        })

    diners = db.scalars(select(DinerModel).where(
        DinerModel.session_id == session.id).order_by(DinerModel.seq)).all()
    plan = db.scalar(select(SplitPlan).where(
        SplitPlan.session_id == session.id).order_by(SplitPlan.version.desc()).limit(1))
    # 给每行份附上当前方案的认领主
    claimant_map = {}
    if plan is not None:
        for c in db.scalars(select(PlanClaim).where(PlanClaim.plan_id == plan.id)).all():
            claimant_map[(c.line_id, c.portion_seq)] = db.get(DinerModel, c.diner_id).name
    for b in bill:
        for p in b["portions"]:
            p["claimant"] = claimant_map.get((p["line_id"], p["portion_seq"]))

    refunds = db.scalars(select(Refund).where(
        Refund.session_id == session.id).order_by(Refund.id)).all()
    settlement = billing.settlement_view(db, session.id)
    return {
        "session_id": session.id,
        "session_code": session.code,
        "session_status": session.status,
        "total_cents": billing.bill_total(db, session.id),
        "bill_fingerprint": billing.bill_fingerprint(db, session.id),
        "bill_lines": bill,
        "diners": [diner_out(d) for d in diners],
        "plan": plan_out(db, plan) if plan else None,
        "settlement": settlement,
        "refunds": [refund_out(db, r) for r in refunds],
    }
