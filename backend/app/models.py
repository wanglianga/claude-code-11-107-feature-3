from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase

from .config import settings


class Base(DeclarativeBase):
    pass


class SimClock(Base):
    __tablename__ = "sim_clock"
    id = Column(Integer, primary_key=True)
    now = Column(Integer, nullable=False, default=0)  # 模拟秒，自模拟纪元起


class Dish(Base):
    """虚构菜单。可售份数 = daily_total - reserved - consumed。"""

    __tablename__ = "menu_dishes"

    code = Column(String(16), primary_key=True)
    name = Column(String(64), nullable=False)
    station = Column(String(16), nullable=False)  # HOT/STM/CLD/STD
    cook_seconds = Column(Integer, nullable=False)
    max_wait_seconds = Column(Integer, nullable=False)  # 做好后允许等待，超出转处置
    daily_total = Column(Integer, nullable=False)
    reserved = Column(Integer, nullable=False, default=0)
    consumed = Column(Integer, nullable=False, default=0)
    price = Column(Integer, nullable=False)
    spec_options = Column(Text, nullable=False)  # JSON: {"辣度": [...], "份量": [...]}


class Staff(Base):
    __tablename__ = "staff"

    id = Column(Integer, primary_key=True)
    username = Column(String(32), unique=True, nullable=False)
    password = Column(String(64), nullable=False)
    name = Column(String(32), nullable=False)
    role = Column(String(16), nullable=False)  # chef / runner / manager
    station = Column(String(16), nullable=True)  # 厨师所属工位


class DiningSession(Base):
    """桌次：标识一次实际用餐，不复用永久桌号。"""

    __tablename__ = "dining_sessions"

    id = Column(Integer, primary_key=True)
    # 先插入取得主键再回填（T-1000+id），故建表允许 NULL；业务上回填后始终非空且唯一
    code = Column(String(16), unique=True, nullable=True)  # 稳定桌次号，如 T-1001
    physical_table_no = Column(String(16), nullable=False)  # 物理桌号仅作记录
    status = Column(String(16), nullable=False, default="active")  # active/ended
    next_line_no = Column(Integer, nullable=False, default=1)
    created_at = Column(Integer, nullable=False)
    ended_at = Column(Integer, nullable=True)


class OrderRound(Base):
    """一轮：顾客一次确认生成一轮。"""

    __tablename__ = "order_rounds"
    __table_args__ = (UniqueConstraint("session_id", "round_no"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_no = Column(Integer, nullable=False)
    dispatch_policy = Column(String(16), nullable=False, default="batch")  # batch/immediate
    status = Column(String(16), nullable=False, default="open")  # open/ended
    created_at = Column(Integer, nullable=False)
    ended_at = Column(Integer, nullable=True)


class OrderLine(Base):
    """点单行：稳定行号 + 菜品/规格快照。"""

    __tablename__ = "order_lines"
    __table_args__ = (UniqueConstraint("session_id", "line_no"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    line_no = Column(Integer, nullable=False)  # 桌次内稳定编号，撤单后不复用
    dish_code = Column(String(16), nullable=False)
    dish_name_snapshot = Column(String(64), nullable=False)
    spec_snapshot = Column(Text, nullable=False)  # JSON 快照
    spec_text = Column(String(128), nullable=False)
    unit_price = Column(Integer, nullable=False)
    qty = Column(Integer, nullable=False)  # 当前有效份数（改单减少后更新）
    original_qty = Column(Integer, nullable=False)
    remark = Column(String(256), nullable=False, default="")
    status = Column(String(24), nullable=False, default="draft")
    # draft / active / fully_served / cancelled
    created_at = Column(Integer, nullable=False)


class WorkItem(Base):
    """厨房工作项，一份一行；仅顾客确认后生成。"""

    __tablename__ = "work_items"

    id = Column(Integer, primary_key=True)
    code = Column(String(24), unique=True, nullable=False)  # 稳定编号 WI-{line_no}-{seq}
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    station = Column(String(16), nullable=False)
    seq = Column(Integer, nullable=False)  # 该行内第几份
    # queued 待开做 / cooking 制作中 / ready 做好待传 / serving 传菜员已接手
    # / served 到桌 / cancelled 未开做退单释放 / disposal 转处置
    status = Column(String(16), nullable=False, default="queued")
    held = Column(Boolean, nullable=False, default=False)  # 齐套策略下暂存
    started_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    started_at = Column(Integer, nullable=True)
    cook_due_at = Column(Integer, nullable=True)  # 应做好时刻
    ready_at = Column(Integer, nullable=True)
    ready_deadline = Column(Integer, nullable=True)  # ready_at + max_wait
    handed_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    handed_at = Column(Integer, nullable=True)
    served_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    served_at = Column(Integer, nullable=True)


class DisposalTask(Base):
    """处置事项：开做后撤单 / 等待超限。耗用数不退回可售。"""

    __tablename__ = "disposal_tasks"

    id = Column(Integer, primary_key=True)
    work_item_id = Column(Integer, ForeignKey("work_items.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    reason = Column(String(32), nullable=False)  # line_cancelled / wait_exceeded
    status = Column(String(16), nullable=False, default="open")  # open/confirmed
    created_at = Column(Integer, nullable=False)
    confirmed_at = Column(Integer, nullable=True)
    confirmed_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    note = Column(String(256), nullable=False, default="")


class EventLog(Base):
    __tablename__ = "event_log"

    id = Column(Integer, primary_key=True)
    ts = Column(Integer, nullable=False)
    session_id = Column(Integer, nullable=True)
    kind = Column(String(48), nullable=False)
    actor = Column(String(64), nullable=False, default="system")
    payload = Column(Text, nullable=False, default="{}")


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (PrimaryKeyConstraint("key", "scope"),)

    key = Column(String(96), nullable=False)
    scope = Column(String(64), nullable=False)  # staff id 或 customer:session:x
    status_code = Column(Integer, nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(Integer, nullable=False)


# ================= 分账 / 付款 / 退款（整数分记账） =================

class Diner(Base):
    """同桌稳定参与者：编号 seq 自加入起固定，平分余分按 seq 先后派发。"""

    __tablename__ = "billing_diners"
    __table_args__ = (UniqueConstraint("session_id", "seq"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    seq = Column(Integer, nullable=False)  # 稳定参与者编号（1 起），不随退席复用
    name = Column(String(32), nullable=False)
    token = Column(String(64), unique=True, nullable=False)  # 本人操作凭证（虚构，无密码体系）
    left_at = Column(Integer, nullable=True)  # 退席时刻；非空表示已退出，不再参与新方案
    created_at = Column(Integer, nullable=False)


class SplitPlan(Base):
    """分账方案版本：每次换分法生成新版本，旧版本只读留痕。"""

    __tablename__ = "billing_plans"
    __table_args__ = (UniqueConstraint("session_id", "version"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    version = Column(Integer, nullable=False)
    method = Column(String(16), nullable=False)  # split 平分 / claim 逐行认领
    # 方案覆盖的账单指纹（参与行 id+有效份+行价 的规范串），用于依赖比对
    bill_fingerprint = Column(Text, nullable=False)
    total_cents = Column(Integer, nullable=False)  # 该版本账单总额（整数分）
    status = Column(String(16), nullable=False, default="draft")  # draft / active / superseded
    created_at = Column(Integer, nullable=False)


class PlanShare(Base):
    """方案下每个参与者的应付份额。amount_cents 之和必须等于方案总额（全桌守恒）。"""

    __tablename__ = "billing_shares"
    __table_args__ = (UniqueConstraint("plan_id", "diner_id"),)

    id = Column(Integer, primary_key=True)
    plan_id = Column(Integer, ForeignKey("billing_plans.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    diner_id = Column(Integer, ForeignKey("billing_diners.id"), nullable=False)
    amount_cents = Column(Integer, nullable=False)
    # 该份额所依赖的账单指纹；本人确认绑定此指纹，指纹不变则确认可持续沿用
    dependency_fingerprint = Column(Text, nullable=False)


class PlanClaim(Base):
    """逐行认领：按完整份认领。同一方案内 (行, 份序号) 只能被一人认领（防双认）；
    不同方案版本可重新认领同一份。跨请求并发由会话行锁串行化，末版生效。"""

    __tablename__ = "billing_claims"
    __table_args__ = (UniqueConstraint("plan_id", "line_id", "portion_seq"),)

    id = Column(Integer, primary_key=True)
    plan_id = Column(Integer, ForeignKey("billing_plans.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    portion_seq = Column(Integer, nullable=False)  # 该行内第几份（1 起，完整份）
    diner_id = Column(Integer, ForeignKey("billing_diners.id"), nullable=False)
    unit_price = Column(Integer, nullable=False)  # 认领时行价快照（分）
    created_at = Column(Integer, nullable=False)


class Confirmation(Base):
    """本人确认：绑定参与者、方案份额与其依赖指纹；依赖不变则换版本后仍有效。"""

    __tablename__ = "billing_confirmations"
    __table_args__ = (UniqueConstraint("plan_id", "diner_id"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    plan_id = Column(Integer, ForeignKey("billing_plans.id"), nullable=False)
    diner_id = Column(Integer, ForeignKey("billing_diners.id"), nullable=False)
    amount_cents = Column(Integer, nullable=False)  # 确认时本人应付（分）
    dependency_fingerprint = Column(Text, nullable=False)  # 同意所绑定的完整依赖
    status = Column(String(16), nullable=False, default="active")  # active / revoked
    # user 本人主动撤销（必须手动重确认）/ superseded 换版本时系统失效（指纹相同可结转到新版本）
    revoke_reason = Column(String(16), nullable=True)
    created_at = Column(Integer, nullable=False)
    revoked_at = Column(Integer, nullable=True)


class Payment(Base):
    """付款指令：一笔对应一个 diner 的一个方案份额；结果未知只能凭原请求号查询。"""

    __tablename__ = "billing_payments"

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    diner_id = Column(Integer, ForeignKey("billing_diners.id"), nullable=False)
    plan_id = Column(Integer, ForeignKey("billing_plans.id"), nullable=False)
    request_no = Column(String(64), unique=True, nullable=False)  # 原请求号，查询/重传唯一凭证
    amount_cents = Column(Integer, nullable=False)
    # pending 指令已发结果未知 / succeeded 成功 / failed 被拒 / lost 成功但响应丢失（经查询确认成功）
    status = Column(String(16), nullable=False, default="pending")
    gateway_txn = Column(String(64), nullable=True)  # 网关侧交易号
    idem_key = Column(String(96), nullable=True)  # 发起时的幂等键
    created_at = Column(Integer, nullable=False)
    settled_at = Column(Integer, nullable=True)


class Refund(Base):
    """取消未做菜的退款：独立跟踪。unknown 不算已退，只有 succeeded 才冲减净收。"""

    __tablename__ = "billing_refunds"

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    diner_id = Column(Integer, ForeignKey("billing_diners.id"), nullable=True)  # 退席/重分担后可为空
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    portion_seq = Column(Integer, nullable=False)
    amount_cents = Column(Integer, nullable=False)
    request_no = Column(String(64), unique=True, nullable=False)
    # unknown 退款指令结果未知（不计入已退）/ succeeded 确认已退 / failed 被拒
    status = Column(String(16), nullable=False, default="unknown")
    gateway_txn = Column(String(64), nullable=True)
    reason = Column(String(32), nullable=False, default="line_cancelled")
    created_at = Column(Integer, nullable=False)
    settled_at = Column(Integer, nullable=True)


class GatewayTxn(Base):
    """模拟支付网关账本：按 request_no 唯一，真实决定成功/拒绝/丢响应，供原请求查询。"""

    __tablename__ = "billing_gateway_txns"

    id = Column(Integer, primary_key=True)
    request_no = Column(String(64), unique=True, nullable=False)
    kind = Column(String(16), nullable=False)  # pay / refund
    amount_cents = Column(Integer, nullable=False)
    # succeeded 网关真实成功 / rejected 网关拒绝 / accepted_lost 已受理成功但响应丢失
    outcome = Column(String(16), nullable=False)
    gateway_txn = Column(String(64), nullable=False)
    created_at = Column(Integer, nullable=False)


def build_engine():
    return create_engine(
        settings.database_url,
        pool_size=10,
        max_overflow=20,
        connect_args={"options": "-c statement_timeout=5000"},
    )


engine = build_engine()
