"""分账 / 确认 / 付款 / 退款场景测试。

覆盖题面关键约束：
- 整数分合成账单；平分余分按稳定参与者编号派发（60.01 → 30.01/30.00）；
- 平分、逐行认领、确认后换分法都能办理；同一份不能双认、金额未分完不能成案/结清；
- 确认绑定完整依赖指纹，仅受影响者重确认；金额偶然相同也不沿用旧同意；
- 模拟支付成功/拒绝/丢响应；结果未知只能凭原请求号查询，不重复扣款；
- 部分付款、付款撞撤销、并发认领；取消未做菜退款独立跟踪，unknown 不算已退；
- 账单付清与厨房出餐解耦，关桌须同时满足轮次结束与分账结清。
"""
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import app
from app.services.billing import split_even
from tests.conftest import confirm_round, make_session, advance

SPEC = {
    "DH06": {"配料": "红豆"},
    "BG05": {"甜度": "三分糖"},
    "JD02": {"蘸料": "姜醋", "份量": "标准份"},
}


# ---------------- 测试夹具辅助 ----------------

def open_table_with_lines(client, lines, policy="immediate"):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": code, "spec": SPEC[code], "qty": qty} for code, qty in lines
    ], policy=policy)
    return s, rnd


def add_diners(client, session_id, names):
    tokens = {}
    for n in names:
        r = client.post(f"/api/sessions/{session_id}/billing/diners", json={"name": n})
        assert r.status_code == 200, r.text
        tokens[n] = r.json()["token"]
    return tokens


def board(client, session_id):
    return client.get(f"/api/sessions/{session_id}/billing").json()


def make_split_plan(client, session_id):
    r = client.post(f"/api/sessions/{session_id}/billing/plans", json={"method": "split"})
    assert r.status_code == 200, r.text
    return r.json()


def make_claim_plan(client, session_id, claims):
    r = client.post(f"/api/sessions/{session_id}/billing/plans",
                    json={"method": "claim", "claims": claims})
    return r


def confirm_all(client, session_id, tokens):
    for tok in tokens.values():
        r = client.post(f"/api/sessions/{session_id}/billing/confirm",
                        json={"diner_token": tok})
        assert r.status_code == 200, r.text


def confirm_one(client, session_id, token):
    return client.post(f"/api/sessions/{session_id}/billing/confirm",
                       json={"diner_token": token})


def pay(client, session_id, token, mode, request_no, amount=None):
    body = {"diner_token": token, "mode": mode, "request_no": request_no}
    if amount is not None:
        body["amount_cents"] = amount
    return client.post(f"/api/sessions/{session_id}/billing/pay", json=body)


def query_pay(client, session_id, token, request_no):
    return client.post(f"/api/sessions/{session_id}/billing/pay/query",
                       json={"diner_token": token, "request_no": request_no})


def settlement_row(b, name):
    return next(r for r in b["settlement"]["rows"] if r["name"] == name)


# ---------------- 1. 余分按稳定编号派发 ----------------

def test_split_even_remainder_uses_stable_seq():
    # 纯函数：60.01 元 = 6001 分，两人平分 → 30.01 / 30.00
    assert split_even(6001, [1, 2]) == {1: 3001, 2: 3000}
    # 2600 分三人平分，余 2 分按 seq 先后给前两人
    assert split_even(2600, [1, 2, 3]) == {1: 867, 2: 867, 3: 866}
    assert sum(split_even(2600, [1, 2, 3]).values()) == 2600


def test_api_split_remainder_and_conservation(client):
    # JD02 一份 2600 分，三人平分 → 867/867/866，全桌守恒
    s, _ = open_table_with_lines(client, [("JD02", 1)])
    tokens = add_diners(client, s["id"], ["甲", "乙", "丙"])
    plan = make_split_plan(client, s["id"])
    amounts = sorted(sh["amount_cents"] for sh in plan["shares"])
    assert amounts == [866, 867, 867]
    assert sum(sh["amount_cents"] for sh in plan["shares"]) == plan["total_cents"] == 2600
    # 编号小者拿余分
    by_seq = {sh["diner_seq"]: sh["amount_cents"] for sh in plan["shares"]}
    assert by_seq[1] == 867 and by_seq[3] == 866


# ---------------- 2. 平分与逐行认领都能办理 ----------------

def test_split_and_claim_both_processable(client):
    # 三行：BG05(1800)、DH06(1500)、BG05(1800)，总额 5100
    s, rnd = open_table_with_lines(client, [("BG05", 1), ("DH06", 1), ("BG05", 1)])
    tokens = add_diners(client, s["id"], ["A", "B"])
    # 平分：各 2550
    split = make_split_plan(client, s["id"])
    assert sorted(sh["amount_cents"] for sh in split["shares"]) == [2550, 2550]

    # 逐行认领：A 认两道 BG05（3600），B 认 DH06（1500）
    bg_lines = [l for l in rnd["lines"] if l["dish_code"] == "BG05"]
    dh_line = next(l for l in rnd["lines"] if l["dish_code"] == "DH06")
    claims = [
        {"line_id": bg_lines[0]["id"], "portion_seq": 1, "diner_token": tokens["A"]},
        {"line_id": bg_lines[1]["id"], "portion_seq": 1, "diner_token": tokens["A"]},
        {"line_id": dh_line["id"], "portion_seq": 1, "diner_token": tokens["B"]},
    ]
    r = make_claim_plan(client, s["id"], claims)
    assert r.status_code == 200, r.text
    claim = r.json()
    amap = {sh["diner_name"]: sh["amount_cents"] for sh in claim["shares"]}
    assert amap == {"A": 3600, "B": 1500}
    assert sum(amap.values()) == 5100 == claim["total_cents"]


# ---------------- 3. 完整份、防双认、金额未分完不能成案 ----------------

def test_claim_complete_portions_no_double_and_must_cover_all(client):
    s, rnd = open_table_with_lines(client, [("DH06", 2)])
    tokens = add_diners(client, s["id"], ["A", "B"])
    line = rnd["lines"][0]
    # 同一份双认 → 409
    r = make_claim_plan(client, s["id"], [
        {"line_id": line["id"], "portion_seq": 1, "diner_token": tokens["A"]},
        {"line_id": line["id"], "portion_seq": 1, "diner_token": tokens["B"]},
    ])
    assert r.status_code == 409 and "重复认领" in r.json()["detail"]
    # 只认一份（金额未分完）→ 409
    r = make_claim_plan(client, s["id"], [
        {"line_id": line["id"], "portion_seq": 1, "diner_token": tokens["A"]},
    ])
    assert r.status_code == 409 and "金额未分完" in r.json()["detail"]
    # 份序号越界（完整份之外）→ 422
    r = make_claim_plan(client, s["id"], [
        {"line_id": line["id"], "portion_seq": 1, "diner_token": tokens["A"]},
        {"line_id": line["id"], "portion_seq": 3, "diner_token": tokens["B"]},
    ])
    assert r.status_code == 422
    # 合法：各认一份
    r = make_claim_plan(client, s["id"], [
        {"line_id": line["id"], "portion_seq": 1, "diner_token": tokens["A"]},
        {"line_id": line["id"], "portion_seq": 2, "diner_token": tokens["B"]},
    ])
    assert r.status_code == 200
    amap = {sh["diner_name"]: sh["amount_cents"] for sh in r.json()["shares"]}
    assert amap == {"A": 1500, "B": 1500}


# ---------------- 4. 题面主线：A 已付，加菜仅 B 认领，只让 B 重确认 ----------------

def test_paid_a_unchanged_c_b_only_b_reconfirms(client):
    # 初始：DH06 x3（一行 3 份，每份 1500），三人逐行认领各一份
    s, rnd = open_table_with_lines(client, [("DH06", 3)])
    tokens = add_diners(client, s["id"], ["A", "B", "C"])
    line = rnd["lines"][0]
    base_claims = [
        {"line_id": line["id"], "portion_seq": 1, "diner_token": tokens["A"]},
        {"line_id": line["id"], "portion_seq": 2, "diner_token": tokens["B"]},
        {"line_id": line["id"], "portion_seq": 3, "diner_token": tokens["C"]},
    ]
    make_claim_plan(client, s["id"], base_claims)
    confirm_all(client, s["id"], tokens)
    # A 成功支付 1500
    r = pay(client, s["id"], tokens["A"], "success", "REQ-A-1")
    assert r.status_code == 200 and r.json()["status"] == "succeeded"

    # 加一道 DH06（新一轮一行一份），仅 B 认领
    rnd2 = confirm_round(client, s["id"], [
        {"dish_code": "DH06", "spec": SPEC["DH06"], "qty": 1}])
    new_line = rnd2["lines"][0]
    b2 = board(client, s["id"])
    assert b2["plan"]["status"] == "superseded"  # 账单变更，旧方案失效

    # 新方案：A=L1p1(1500)，B=L1p2+L2p1(3000)，C=L1p3(1500)
    new_claims = base_claims + [
        {"line_id": new_line["id"], "portion_seq": 1, "diner_token": tokens["B"]},
    ]
    r = make_claim_plan(client, s["id"], new_claims)
    assert r.status_code == 200, r.text
    plan2 = r.json()
    amap = {sh["diner_name"]: sh["amount_cents"] for sh in plan2["shares"]}
    assert amap == {"A": 1500, "B": 3000, "C": 1500}
    # A、C 依赖不变 → 确认结转，方案直接生效；B 依赖变化 → 须重确认
    assert plan2["status"] == "active"
    b = board(client, s["id"])
    assert settlement_row(b, "A")["confirmation_valid"] is True
    assert settlement_row(b, "C")["confirmation_valid"] is True
    assert settlement_row(b, "B")["confirmation_valid"] is False

    # C 无需重确认即可支付 1500
    r = pay(client, s["id"], tokens["C"], "success", "REQ-C-1")
    assert r.status_code == 200 and r.json()["status"] == "succeeded"
    # B 未重确认直接付 → 409（旧 1500 同意不能扣 3000；此时 B 在新方案尚无有效确认）
    r = pay(client, s["id"], tokens["B"], "success", "REQ-B-BAD")
    assert r.status_code == 409
    # B 重确认后付 3000
    assert confirm_one(client, s["id"], tokens["B"]).status_code == 200
    r = pay(client, s["id"], tokens["B"], "success", "REQ-B-1")
    assert r.status_code == 200 and r.json()["amount_cents"] == 3000

    # A 的已收款不随重分担挪人，且没有被二次扣款
    b = board(client, s["id"])
    row_a = settlement_row(b, "A")
    assert row_a["paid_cents"] == 1500 and row_a["settled"] is True
    assert len(row_a["payments"]) == 1
    # 全桌净收 = 1500 + 3000 + 1500 = 6000
    assert b["settlement"]["paid_cents"] == 6000
    assert b["settlement"]["all_settled"] is True


# ---------------- 5. 金额偶然相同、依赖不同也必须重确认 ----------------

def test_same_amount_different_dependency_requires_reconfirm(client):
    # 两道同价菜（各 1500），B 先认 L1，换新方案改认 L2，金额仍是 1500
    s, rnd = open_table_with_lines(client, [("DH06", 1), ("DH06", 1)])
    tokens = add_diners(client, s["id"], ["B", "C"])
    l1, l2 = rnd["lines"][0], rnd["lines"][1]
    make_claim_plan(client, s["id"], [
        {"line_id": l1["id"], "portion_seq": 1, "diner_token": tokens["B"]},
        {"line_id": l2["id"], "portion_seq": 1, "diner_token": tokens["C"]},
    ])
    confirm_all(client, s["id"], tokens)
    # 换分法：B 改认 L2、C 改认 L1，两人金额都仍是 1500
    r = make_claim_plan(client, s["id"], [
        {"line_id": l1["id"], "portion_seq": 1, "diner_token": tokens["C"]},
        {"line_id": l2["id"], "portion_seq": 1, "diner_token": tokens["B"]},
    ])
    assert r.status_code == 200
    b = board(client, s["id"])
    # 归属行变了 → 两人依赖指纹都变，确认均失效；金额相同也不足以沿用
    assert settlement_row(b, "B")["confirmation_valid"] is False
    assert settlement_row(b, "C")["confirmation_valid"] is False
    assert pay(client, s["id"], tokens["B"], "success", "REQ-X").status_code == 409


# ---------------- 6. 支付成功 / 拒绝 / 丢响应 ----------------

def test_payment_modes_and_requery_no_double_charge(client):
    s, _ = open_table_with_lines(client, [("DH06", 1)])
    tokens = add_diners(client, s["id"], ["P"])
    make_split_plan(client, s["id"])
    confirm_all(client, s["id"], tokens)
    tok = tokens["P"]

    # 拒绝：不计入已付，可换新请求号再付
    r = pay(client, s["id"], tok, "reject", "REQ-REJ")
    assert r.status_code == 200 and r.json()["status"] == "failed"
    b = board(client, s["id"])
    assert settlement_row(b, "P")["paid_cents"] == 0

    # 丢响应：指令结果未知
    r = pay(client, s["id"], tok, "lost", "REQ-LOST")
    assert r.status_code == 200 and r.json()["status"] == "pending"
    # 结果未知时禁止直接重发，必须查原请求
    r = pay(client, s["id"], tok, "success", "REQ-NEW")
    assert r.status_code == 409 and "原请求号查询" in r.json()["detail"]
    # 凭原请求号查到真实成功 → 落账为 lost（视同成功），不二次扣款
    r = query_pay(client, s["id"], tok, "REQ-LOST")
    assert r.status_code == 200 and r.json()["status"] == "lost"
    b = board(client, s["id"])
    row = settlement_row(b, "P")
    assert row["paid_cents"] == 1500 and row["settled"] is True
    # 网关侧同一 request_no 只有一笔
    from app.database import SessionLocal
    from app.models import GatewayTxn
    d = SessionLocal()
    assert d.query(GatewayTxn).filter(GatewayTxn.request_no == "REQ-LOST").count() == 1
    d.close()
    # 回执重传同一请求号：幂等返回同一指令，不新增
    r = pay(client, s["id"], tok, "success", "REQ-LOST")
    assert r.status_code == 200 and r.json()["status"] == "lost"
    d = SessionLocal()
    assert d.query(GatewayTxn).filter(GatewayTxn.request_no == "REQ-LOST").count() == 1
    d.close()


# ---------------- 7. 撤销确认不能另收一次 ----------------

def test_revoke_guard_and_no_recharge(client):
    s, _ = open_table_with_lines(client, [("DH06", 2)])
    tokens = add_diners(client, s["id"], ["X", "Y"])
    make_split_plan(client, s["id"])
    confirm_all(client, s["id"], tokens)
    # 有结果未知付款时不能撤销
    pay(client, s["id"], tokens["X"], "lost", "REQ-LOST-X")
    r = client.post(f"/api/sessions/{s['id']}/billing/revoke",
                    json={"diner_token": tokens["X"]})
    assert r.status_code == 409 and "结果未知" in r.json()["detail"]
    query_pay(client, s["id"], tokens["X"], "REQ-LOST-X")  # 查实成功
    # 已成功付款后不能撤销
    r = client.post(f"/api/sessions/{s['id']}/billing/revoke",
                    json={"diner_token": tokens["X"]})
    assert r.status_code == 409
    # 未付款的 Y 可以撤销，撤销后不能付款，重确认后恢复
    r = client.post(f"/api/sessions/{s['id']}/billing/revoke",
                    json={"diner_token": tokens["Y"]})
    assert r.status_code == 200
    assert pay(client, s["id"], tokens["Y"], "success", "REQ-Y-BAD").status_code == 409
    assert confirm_one(client, s["id"], tokens["Y"]).status_code == 200
    assert pay(client, s["id"], tokens["Y"], "success", "REQ-Y-1").status_code == 200


# ---------------- 8. 部分付款后再加菜 ----------------

def test_partial_payment_then_bill_grows(client):
    s, _ = open_table_with_lines(client, [("DH06", 1)])
    tokens = add_diners(client, s["id"], ["M"])
    make_split_plan(client, s["id"])
    confirm_all(client, s["id"], tokens)
    # 先部分支付 500 / 1500
    r = pay(client, s["id"], tokens["M"], "success", "REQ-P1", amount=500)
    assert r.status_code == 200
    b = board(client, s["id"])
    assert settlement_row(b, "M")["paid_cents"] == 500
    assert settlement_row(b, "M")["remaining_cents"] == 1000
    assert settlement_row(b, "M")["settled"] is False
    # 超额支付被拒
    r = pay(client, s["id"], tokens["M"], "success", "REQ-OVER", amount=2000)
    assert r.status_code == 409
    # 再加一道菜 → 方案失效，已付 500 归属不变
    confirm_round(client, s["id"], [{"dish_code": "DH06", "spec": SPEC["DH06"], "qty": 1}])
    b = board(client, s["id"])
    assert b["plan"]["status"] == "superseded"
    make_split_plan(client, s["id"])
    confirm_one(client, s["id"], tokens["M"])
    b = board(client, s["id"])
    # 新应付 3000 的平分（一人）=3000，已付 500 仍挂在 M 名下
    row = settlement_row(b, "M")
    assert row["amount_cents"] == 3000 and row["paid_cents"] == 500
    assert row["remaining_cents"] == 2500


# ---------------- 9. 取消未做菜退款：unknown 不算已退 ----------------

def test_refund_unknown_not_counted_until_queried(client):
    # 两行各一份：A 行出餐到桌、B 行未开做退单 → B 行触发独立退款
    s, rnd = open_table_with_lines(client, [("DH06", 1), ("DH06", 1)], policy="immediate")
    tokens = add_diners(client, s["id"], ["R"])
    line_a, line_b = rnd["lines"][0], rnd["lines"][1]
    make_split_plan(client, s["id"])  # 总额 3000，R 独担
    confirm_all(client, s["id"], tokens)
    pay(client, s["id"], tokens["R"], "success", "REQ-R-1")  # 付清 3000

    # A 行走完出餐
    chef = client.post("/api/auth/login", json={"username": "chef_cld", "password": "123456"})
    ch = {"Authorization": f"Bearer {chef.json()['token']}"}
    client.post("/api/kitchen/start", json={"item_ids": [line_a["items"][0]["id"]]}, headers=ch)
    advance(client, 90)
    runner = client.post("/api/auth/login", json={"username": "runner_a", "password": "123456"})
    rh = {"Authorization": f"Bearer {runner.json()['token']}"}
    client.post("/api/runner/handover", json={"item_ids": [line_a["items"][0]["id"]]}, headers=rh)
    client.post("/api/runner/serve", json={"item_ids": [line_a["items"][0]["id"]]}, headers=rh)
    # B 行未开做退单 → 登记一份 unknown 退款
    r = client.post(f"/api/lines/{line_b['id']}/cancel")
    assert r.status_code == 200
    b = board(client, s["id"])
    assert len(b["refunds"]) == 1
    rf0 = b["refunds"][0]
    assert rf0["status"] == "unknown"
    assert b["settlement"]["refund_unknown_cents"] == 1500
    assert b["settlement"]["refund_succeeded_cents"] == 0

    # 账单下调到 1500，重走分担（R 已付 3000，覆盖新应付 1500），轮次已结束
    make_split_plan(client, s["id"])
    confirm_one(client, s["id"], tokens["R"])
    mgr = client.post("/api/auth/login", json={"username": "manager", "password": "123456"})
    hh = {"Authorization": f"Bearer {mgr.json()['token']}"}
    # 未知退款不算已退，关桌被拦
    r = client.post(f"/api/sessions/{s['id']}/close", headers=hh)
    assert r.status_code == 409 and "退款" in r.json()["detail"]
    # 查询确认退款 → 计入已退，净收下降
    rr = client.post(f"/api/sessions/{s['id']}/billing/refunds/query",
                     json={"request_no": rf0["request_no"]})
    assert rr.status_code == 200 and rr.json()["status"] == "succeeded"
    b = board(client, s["id"])
    assert b["settlement"]["refund_succeeded_cents"] == 1500
    assert b["settlement"]["net_cents"] == 3000 - 1500
    # 此时轮次结束 + 分账结清 + 无未知退款 → 可关桌
    r = client.post(f"/api/sessions/{s['id']}/close", headers=hh)
    assert r.status_code == 200 and r.json()["status"] == "ended"


# ---------------- 10. 并发认领：行锁串行化，末版守恒且无双认 ----------------

def test_concurrent_claim_plans_serialize(client):
    s, rnd = open_table_with_lines(client, [("DH06", 2)])
    # 先建两个参与者
    add_diners(client, s["id"], ["A", "B"])
    b0 = board(client, s["id"])
    tok_a = next(d["token"] for d in b0["diners"] if d["name"] == "A")
    tok_b = next(d["token"] for d in b0["diners"] if d["name"] == "B")
    line = rnd["lines"][0]

    def attempt(which):
        with TestClient(app) as c:
            claims = [
                {"line_id": line["id"], "portion_seq": 1,
                 "diner_token": tok_a if which == 0 else tok_b},
                {"line_id": line["id"], "portion_seq": 2, "diner_token": tok_b},
            ]
            return c.post(f"/api/sessions/{s['id']}/billing/plans",
                          json={"method": "claim", "claims": claims}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(attempt, [0, 1]))
    # 行锁串行化：两笔都成功（后笔取代前笔），不出现 500
    assert codes == [200, 200]
    b = board(client, s["id"])
    plan = b["plan"]
    # 最终方案内部：每份唯一认领主，份额合计守恒
    owners = {(c["line_id"], c["portion_seq"]): c["diner_name"] for c in plan["claims"]}
    assert len(owners) == 2
    assert sum(sh["amount_cents"] for sh in plan["shares"]) == plan["total_cents"]


# ---------------- 11. 付款撞上撤销：不双扣、不出现负状态 ----------------

def test_payment_collides_with_revoke(client):
    s, _ = open_table_with_lines(client, [("DH06", 1)])
    tokens = add_diners(client, s["id"], ["Z"])
    make_split_plan(client, s["id"])
    confirm_all(client, s["id"], tokens)
    errors = []

    def do_pay():
        try:
            with TestClient(app) as c:
                c.post(f"/api/sessions/{s['id']}/billing/pay", json={
                    "diner_token": tokens["Z"], "mode": "success", "request_no": "REQ-CONC"})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def do_revoke():
        try:
            with TestClient(app) as c:
                c.post(f"/api/sessions/{s['id']}/billing/revoke",
                       json={"diner_token": tokens["Z"]})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    t1, t2 = threading.Thread(target=do_pay), threading.Thread(target=do_revoke)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert not errors
    b = board(client, s["id"])
    row = settlement_row(b, "Z")
    # 二者互斥：要么已付 1500（撤销被拒），要么未付（撤销成功）。绝不会既撤销又扣款
    assert row["paid_cents"] in (0, 1500)
    if row["paid_cents"] == 1500:
        assert row["confirmed"] is True
    # 网关最多一笔
    from app.database import SessionLocal
    from app.models import GatewayTxn
    d = SessionLocal()
    assert d.query(GatewayTxn).filter(GatewayTxn.request_no == "REQ-CONC").count() <= 1
    d.close()


# ---------------- 12. 账单付清 ≠ 菜已送齐；关桌双重守卫 ----------------

def test_billing_settled_but_food_not_served_blocks_close(client):
    # 一道需现做的菜，分账付清但不出餐 → 轮次未结束，关桌被拒
    s, rnd = open_table_with_lines(client, [("DH06", 1)], policy="immediate")
    tokens = add_diners(client, s["id"], ["G"])
    make_split_plan(client, s["id"])
    confirm_all(client, s["id"], tokens)
    pay(client, s["id"], tokens["G"], "success", "REQ-G")
    b = board(client, s["id"])
    assert b["settlement"]["all_settled"] is True  # 钱已结清
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "open"  # 菜没送齐
    mgr = client.post("/api/auth/login", json={"username": "manager", "password": "123456"})
    hh = {"Authorization": f"Bearer {mgr.json()['token']}"}
    r = client.post(f"/api/sessions/{s['id']}/close", headers=hh)
    assert r.status_code == 409 and "轮次" in r.json()["detail"]


def test_food_served_but_unpaid_blocks_close(client):
    # 菜已送齐（轮次结束）但分账未结清 → 关桌被分账守卫拒绝
    s, rnd = open_table_with_lines(client, [("BG05", 1)], policy="immediate")
    tokens = add_diners(client, s["id"], ["U"])
    wid = rnd["lines"][0]["items"][0]["id"]
    chef = client.post("/api/auth/login", json={"username": "chef_cld", "password": "123456"})
    client.post("/api/kitchen/start", json={"item_ids": [wid]},
                headers={"Authorization": f"Bearer {chef.json()['token']}"})
    advance(client, 60)
    runner = client.post("/api/auth/login", json={"username": "runner_a", "password": "123456"})
    rh = {"Authorization": f"Bearer {runner.json()['token']}"}
    client.post("/api/runner/handover", json={"item_ids": [wid]}, headers=rh)
    client.post("/api/runner/serve", json={"item_ids": [wid]}, headers=rh)
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"  # 菜送齐
    mgr = client.post("/api/auth/login", json={"username": "manager", "password": "123456"})
    hh = {"Authorization": f"Bearer {mgr.json()['token']}"}
    r = client.post(f"/api/sessions/{s['id']}/close", headers=hh)
    assert r.status_code == 409  # 未分账付清
    # 走完分账后可关桌
    make_split_plan(client, s["id"])
    confirm_all(client, s["id"], tokens)
    pay(client, s["id"], tokens["U"], "success", "REQ-U2")
    r = client.post(f"/api/sessions/{s['id']}/close", headers=hh)
    assert r.status_code == 200 and r.json()["status"] == "ended"
