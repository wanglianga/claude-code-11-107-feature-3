import threading
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from app.database import SessionLocal
from app.models import DiningSession, Dish, WorkItem
from tests.conftest import confirm_round, dish, h, make_session, advance

SPEC = {
    "XH01": {"辣度": "微辣", "份量": "标准份"},
    "JD02": {"蘸料": "姜醋", "份量": "标准份"},
    "TL03": {"熟度": "七分熟", "辣度": "不辣"},
    "SH04": {"咸淡": "标准"},
    "BG05": {"甜度": "三分糖"},
    "DH06": {"配料": "红豆"},
}


def line_of(rnd, code):
    return next(l for l in rnd["lines"] if l["dish_code"] == code)


def item_ids(line, status=None):
    return [i["id"] for i in line["items"] if status is None or i["status"] == status]


# ---------------- 预留 / 耗用 / 快照 ----------------

def test_reservation_consumption_and_snapshot(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "JD02", "spec": SPEC["JD02"], "qty": 2, "remark": "孩子分餐"},
    ])
    line = rnd["lines"][0]
    d = dish(client, "JD02")
    assert d["reserved"] == 2 and d["consumed"] == 0 and d["available"] == d["daily_total"] - 2
    # 稳定编号与快照
    assert line["line_no"] == 1
    assert line["dish_name"] == "翡翠水晶饺" and line["spec_text"] == "蘸料:姜醋；份量:标准份"
    assert len(line["items"]) == 2
    assert [i["code"] for i in line["items"]] == [
        f"WI-S{s['id']}L1-1", f"WI-S{s['id']}L1-2"]

    # 开做一份：预留转耗用
    r = client.post("/api/kitchen/start", json={"item_ids": [line["items"][0]["id"]]},
                    headers=h(tokens["chef_stm"], "k-start-1"))
    assert r.status_code == 200
    d = dish(client, "JD02")
    assert d["reserved"] == 1 and d["consumed"] == 1 and d["available"] == d["daily_total"] - 2

    # 未开做的那份退单：只释放预留，耗用不动
    r = client.post(f"/api/lines/{line['id']}/cancel", headers=h(tokens["manager"], "c1"))
    # 顾客退单不需要鉴权头；但该行已有一份开做，应被拒绝
    assert r.status_code == 409


def test_cancel_queued_releases_only_reservation(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "BG05", "spec": SPEC["BG05"], "qty": 3},
    ])
    line = rnd["lines"][0]
    before = dish(client, "BG05")
    r = client.post(f"/api/lines/{line['id']}/cancel")
    assert r.status_code == 200
    after = dish(client, "BG05")
    assert after["reserved"] == before["reserved"] - 3
    assert after["consumed"] == before["consumed"] == 0
    assert after["available"] == after["daily_total"]


# ---------------- 场景一：8 分钟 / 2 分钟，齐套 vs 分次 ----------------

def _order_two_dishes(client, policy):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "XH01", "spec": SPEC["XH01"], "qty": 1},  # HOT 480s
        {"dish_code": "JD02", "spec": SPEC["JD02"], "qty": 1},  # STM 120s
    ], policy=policy)
    return s, rnd


def test_batch_policy_waits_and_releases_together(client, tokens):
    s, rnd = _order_two_dishes(client, "batch")
    hot, stm = line_of(rnd, "XH01"), line_of(rnd, "JD02")
    hot_id, stm_id = hot["items"][0]["id"], stm["items"][0]["id"]

    # t=0 两个独立工位同时开做（各自的厨师）
    client.post("/api/kitchen/start", json={"item_ids": [hot_id]},
                headers=h(tokens["chef_hot"]))
    client.post("/api/kitchen/start", json={"item_ids": [stm_id]},
                headers=h(tokens["chef_stm"]))

    # 第 2 分钟：快菜到时自动做好，但齐套暂存，传菜屏看不到
    advance(client, 120)
    board = client.get("/api/runner/board", headers=h(tokens["runner_a"])).json()
    assert board["ready_to_take"] == []
    detail = client.get(f"/api/sessions/{s['id']}").json()
    jd = next(i for i in detail["not_received"] if i["dish_code"] == "JD02")
    assert jd["status"] == "ready" and jd["held"] is True

    # 第 8 分钟：慢菜做好，齐套放行，一次交接两份
    advance(client, 360)
    board = client.get("/api/runner/board", headers=h(tokens["runner_a"])).json()
    codes = sorted(i["code"] for i in board["ready_to_take"])
    assert codes == sorted([hot["items"][0]["code"], stm["items"][0]["code"]])
    r = client.post("/api/runner/handover",
                    json={"item_ids": [hot_id, stm_id]},
                    headers=h(tokens["runner_a"], "hand-batch"))
    assert r.status_code == 200 and len(r.json()["taken"]) == 2
    r = client.post("/api/runner/serve",
                    json={"item_ids": [hot_id, stm_id]},
                    headers=h(tokens["runner_a"], "serve-batch"))
    assert r.status_code == 200 and len(r.json()["served"]) == 2

    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"
    assert detail["not_received_count"] == 0
    ev = client.get("/api/events", params={"session_id": s["id"]}).json()
    kinds = [e["kind"] for e in ev]
    assert kinds.count("item.ready") == 2
    # 两份均在第 8 分钟（480s）送达，早于 15 分钟（900s）时限
    assert all(e["ts"] <= 480 for e in ev if e["kind"] == "item.served")


def test_immediate_policy_delivers_fast_dish_at_minute_2(client, tokens):
    s, rnd = _order_two_dishes(client, "immediate")
    hot, stm = line_of(rnd, "XH01"), line_of(rnd, "JD02")
    hot_id, stm_id = hot["items"][0]["id"], stm["items"][0]["id"]

    # t=0 两个独立工位同时开做
    client.post("/api/kitchen/start", json={"item_ids": [hot_id]},
                headers=h(tokens["chef_hot"]))
    client.post("/api/kitchen/start", json={"item_ids": [stm_id]},
                headers=h(tokens["chef_stm"]))

    advance(client, 120)  # 快菜第 2 分钟做好，立即放行
    board = client.get("/api/runner/board", headers=h(tokens["runner_a"])).json()
    assert [i["code"] for i in board["ready_to_take"]] == [stm["items"][0]["code"]]
    client.post("/api/runner/handover", json={"item_ids": [stm_id]},
                headers=h(tokens["runner_a"], "h1"))
    r1 = client.post("/api/runner/serve", json={"item_ids": [stm_id]},
                     headers=h(tokens["runner_a"], "s1"))
    assert r1.status_code == 200
    served_ts = client.get(f"/api/sessions/{s['id']}").json()["sim_now"]
    assert served_ts == 120  # 第 2 分钟先送一轮

    advance(client, 360)  # 第 8 分钟慢菜好
    client.post("/api/runner/handover", json={"item_ids": [hot_id]},
                headers=h(tokens["runner_a"], "h2"))
    client.post("/api/runner/serve", json={"item_ids": [hot_id]},
                headers=h(tokens["runner_a"], "s2"))
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"
    assert detail["sim_now"] == 480 < 900  # 15 分钟内送齐


# ---------------- 场景二：两人争最后一份（真实并发） ----------------

def test_two_sessions_compete_for_last_two_portions(client):
    from fastapi.testclient import TestClient
    from app.main import app

    def attempt(table_no):
        with TestClient(app) as c:
            r = c.post("/api/sessions", json={"physical_table_no": table_no})
            sid = r.json()["id"]
            rr = c.post(f"/api/sessions/{sid}/confirm", json={
                "dispatch_policy": "batch",
                "lines": [{"dish_code": "TL03", "spec": SPEC["TL03"], "qty": 2}],
            })
            return rr.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["B1", "B2"]))
    assert sorted(results) == [200, 409]  # 恰好一个桌次抢到
    d = dish(client, "TL03")
    assert d["reserved"] == 2 and d["available"] == 0
    db = SessionLocal()
    assert db.query(WorkItem).filter(WorkItem.station == "HOT",
                                     WorkItem.line_id.isnot(None)).count() >= 2
    db.close()


def test_two_runners_compete_for_same_portion(client, tokens):
    from fastapi.testclient import TestClient
    from app.main import app

    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "DH06", "spec": SPEC["DH06"], "qty": 1},
    ], policy="immediate")
    wid = rnd["lines"][0]["items"][0]["id"]
    client.post("/api/kitchen/start", json={"item_ids": [wid]},
                headers=h(tokens["chef_cld"]))
    advance(client, 90)

    def grab(token):
        with TestClient(app) as c:
            return c.post("/api/runner/handover", json={"item_ids": [wid]},
                          headers={"Authorization": f"Bearer {token}"}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(grab, [tokens["runner_a"], tokens["runner_b"]]))
    assert sorted(codes) == [200, 409]  # 一份只能被一个传菜员接手
    board = client.get("/api/runner/board", headers=h(tokens["runner_a"])).json()
    mine = [i["id"] for i in board["my_serving"]]
    board_b = client.get("/api/runner/board", headers=h(tokens["runner_b"])).json()
    assert (wid in mine) != (wid in [i["id"] for i in board_b["my_serving"]])


# ---------------- 场景三：改单撞上开做 ----------------

def test_reduce_line_collides_with_started_portion(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "SH04", "spec": SPEC["SH04"], "qty": 2},
    ])
    line = rnd["lines"][0]
    ids = [i["id"] for i in line["items"]]
    before = dish(client, "SH04")

    # 两份都开做后减一份：拒绝且数据不变（开做后预留已转耗用）
    r = client.post("/api/kitchen/start", json={"item_ids": ids},
                    headers=h(tokens["chef_stm"]))
    assert r.status_code == 200
    started = dish(client, "SH04")
    assert started["reserved"] == 0 and started["consumed"] == 2
    r = client.patch(f"/api/lines/{line['id']}", json={"qty": 1})
    assert r.status_code == 409 and "开做" in r.json()["detail"]
    after = dish(client, "SH04")
    assert after["reserved"] == 0 and after["consumed"] == 2

    # 未开做时减份成功：尾部份取消并释放预留
    s2 = make_session(client, "C2")
    rnd2 = confirm_round(client, s2["id"], [
        {"dish_code": "BG05", "spec": SPEC["BG05"], "qty": 3},
    ])
    line2 = rnd2["lines"][0]
    r = client.patch(f"/api/lines/{line2['id']}", json={"qty": 2})
    assert r.status_code == 200 and r.json()["qty"] == 2
    db = SessionLocal()
    wi = db.scalars(select(WorkItem).where(WorkItem.line_id == line2["id"])).all()
    assert sorted(i.status for i in wi) == ["cancelled", "queued", "queued"]
    db.close()


def test_withdraw_after_started_creates_disposal_no_restock(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "BG05", "spec": SPEC["BG05"], "qty": 2},
    ])
    line = rnd["lines"][0]
    ids = [i["id"] for i in line["items"]]
    client.post("/api/kitchen/start", json={"item_ids": [ids[0]]},
                headers=h(tokens["chef_cld"]))  # 一份开做（耗用），一份仍 queued
    avail_before = dish(client, "BG05")

    r = client.post(f"/api/lines/{line['id']}/withdraw", headers=h(tokens["manager"]))
    assert r.status_code == 200
    assert r.json() == {"released": 1, "disposed": 1}
    d = dish(client, "BG05")
    assert d["reserved"] == avail_before["reserved"] - 1   # queued 那份释放预留
    assert d["consumed"] == avail_before["consumed"]       # 耗用数不退回可售
    assert d["available"] == d["daily_total"] - d["reserved"] - d["consumed"]

    tasks = client.get("/api/disposals", headers=h(tokens["manager"])).json()
    open_tasks = [t for t in tasks if t["reason"] == "line_cancelled" and t["status"] == "open"]
    assert len(open_tasks) == 1
    # 处置未确认前轮次不能结束
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "open"
    r = client.post(f"/api/disposals/{open_tasks[0]['id']}/confirm",
                    json={"note": "改单撤下，员工餐处理"}, headers=h(tokens["manager"]))
    assert r.status_code == 200
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"


# ---------------- 场景四：两份只到一份 ----------------

def test_runner_cannot_close_two_with_one_portion(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "JD02", "spec": SPEC["JD02"], "qty": 2},
    ], policy="immediate")
    line = rnd["lines"][0]
    ids = [i["id"] for i in line["items"]]
    client.post("/api/kitchen/start", json={"item_ids": ids},
                headers=h(tokens["chef_stm"]))
    advance(client, 120)
    # 只接手第一份
    r = client.post("/api/runner/handover", json={"item_ids": [ids[0]]},
                    headers=h(tokens["runner_a"], "hh"))
    assert r.status_code == 200
    # 试图把两份一起确认到桌：第二份还没接手，整笔拒绝且无副作用
    r = client.post("/api/runner/serve", json={"item_ids": ids},
                    headers=h(tokens["runner_a"], "sv-bad"))
    assert r.status_code == 409
    detail = client.get(f"/api/sessions/{s['id']}").json()
    line_now = detail["rounds"][0]["lines"][0]
    assert line_now["served_qty"] == 0 and line_now["in_progress_qty"] == 2

    # 另一位传菜员不能替别人确认送达
    r = client.post("/api/runner/serve", json={"item_ids": [ids[0]]},
                    headers=h(tokens["runner_b"]))
    assert r.status_code == 403

    # 接手人逐份确认：第一份到桌
    r = client.post("/api/runner/serve", json={"item_ids": [ids[0]]},
                    headers=h(tokens["runner_a"], "sv-1"))
    assert r.status_code == 200 and r.json()["served"] == [line["items"][0]["code"]]
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["lines"][0]["served_qty"] == 1
    assert detail["not_received_count"] == 1  # 顾客仍有一份没收到

    # 第二份接手后送达，轮次才结束
    client.post("/api/runner/handover", json={"item_ids": [ids[1]]},
                headers=h(tokens["runner_b"], "hh2"))
    r = client.post("/api/runner/serve", json={"item_ids": [ids[1]]},
                    headers=h(tokens["runner_b"], "sv-2"))
    assert r.status_code == 200
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"


# ---------------- 场景五：旧桌次晚到 ----------------

def test_late_receipt_for_closed_session_rejected(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "BG05", "spec": SPEC["BG05"], "qty": 1},
    ], policy="immediate")
    wid = rnd["lines"][0]["items"][0]["id"]
    client.post("/api/kitchen/start", json={"item_ids": [wid]},
                headers=h(tokens["chef_cld"]))
    advance(client, 60)
    client.post("/api/runner/handover", json={"item_ids": [wid]},
                headers=h(tokens["runner_a"]))
    client.post("/api/runner/serve", json={"item_ids": [wid]},
                headers=h(tokens["runner_a"]))
    client.post(f"/api/sessions/{s['id']}/close", headers=h(tokens["manager"]))

    # 桌次已结束，重传接手/送达回执均被拒绝
    r = client.post("/api/runner/handover", json={"item_ids": [wid]},
                    headers=h(tokens["runner_b"]))
    assert r.status_code == 409
    r = client.post("/api/runner/serve", json={"item_ids": [wid]},
                    headers=h(tokens["runner_a"]))
    assert r.status_code == 200 and r.json()["rejected"][0]["code"] == rnd["lines"][0]["items"][0]["code"]

    # 构造异常态：已结束桌次下挂着未完成项，显式旧桌次守卫也要拦住
    db = SessionLocal()
    db.get(DiningSession, s["id"]).status = "active"
    db.commit()
    ghost = WorkItem(
        code="WI-GHOST-1", line_id=rnd["lines"][0]["id"], session_id=s["id"],
        round_id=rnd["id"], station="CLD", seq=9, status="ready",
        ready_at=1, ready_deadline=9999, held=False,
    )
    db.add(ghost)
    db.commit()
    db.get(DiningSession, s["id"]).status = "ended"
    db.commit()
    gid = ghost.id
    db.close()
    r = client.post("/api/runner/handover", json={"item_ids": [gid]},
                    headers=h(tokens["runner_a"]))
    assert r.status_code == 409 and "旧桌次" in r.json()["detail"]


# ---------------- 场景六：等待超限转处置 ----------------

def test_wait_exceeded_forces_disposal_without_restock(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "DH06", "spec": SPEC["DH06"], "qty": 1},
    ], policy="immediate")
    wid = rnd["lines"][0]["items"][0]["id"]
    client.post("/api/kitchen/start", json={"item_ids": [wid]},
                headers=h(tokens["chef_cld"]))
    before = dish(client, "DH06")
    advance(client, 90)  # 做好，deadline = 90 + 240 = 330
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["not_received"][0]["status"] == "ready"

    advance(client, 241)  # 超过菜单等待时长
    d = dish(client, "DH06")
    assert d["consumed"] == before["consumed"]  # 耗用不变回可售
    tasks = client.get("/api/disposals", headers=h(tokens["manager"])).json()
    t = next(t for t in tasks if t["reason"] == "wait_exceeded")
    assert t["status"] == "open" and t["work_item_code"] == rnd["lines"][0]["items"][0]["code"]

    # 处置未确认，轮次不结束；确认后结束
    assert client.get(f"/api/sessions/{s['id']}").json()["rounds"][0]["status"] == "open"
    client.post(f"/api/disposals/{t['id']}/confirm", json={"note": "超时报废"},
                headers=h(tokens["manager"]))
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"
    assert detail["not_received_count"] == 1  # 这份菜顾客永远没收到


# ---------------- 工位限制 / 换人 / 刷新幂等 ----------------

def test_station_restriction_and_idempotent_reposts(client, tokens):
    s = make_session(client)
    rnd = confirm_round(client, s["id"], [
        {"dish_code": "XH01", "spec": SPEC["XH01"], "qty": 1},
    ])
    wid = rnd["lines"][0]["items"][0]["id"]

    # 冷菜工位厨师不能碰热菜工位工作项
    r = client.post("/api/kitchen/start", json={"item_ids": [wid]},
                    headers=h(tokens["chef_cld"]))
    assert r.status_code == 403 and "工位" in r.json()["detail"]

    # 同工位换人：A 开做，B 重发回执不产生新工作项
    r1 = client.post("/api/kitchen/start", json={"item_ids": [wid]},
                     headers=h(tokens["chef_hot"], "same-key"))
    r2 = client.post("/api/kitchen/start", json={"item_ids": [wid]},
                     headers=h(tokens["chef_hot2"], "same-key"))
    assert r1.status_code == 200 and r2.status_code == 200
    db = SessionLocal()
    assert db.query(WorkItem).filter(WorkItem.line_id == rnd["lines"][0]["id"]).count() == 1
    db.close()

    # 刷新页面（不带幂等键）重复提交：服务端按状态去重
    r3 = client.post("/api/kitchen/start", json={"item_ids": [wid]},
                     headers=h(tokens["chef_hot"]))
    assert r3.status_code == 200 and r3.json()["skipped"][0]["code"] == rnd["lines"][0]["items"][0]["code"]

    # 传菜员不能调厨房接口，顾客不能调员工接口
    r = client.post("/api/kitchen/start", json={"item_ids": [wid]},
                    headers=h(tokens["runner_a"]))
    assert r.status_code == 403
    r = client.get("/api/kitchen/board", headers=h(tokens["runner_a"]))
    assert r.status_code == 403


def test_line_numbers_are_stable_and_not_reused(client, tokens):
    s = make_session(client)
    r1 = confirm_round(client, s["id"], [
        {"dish_code": "BG05", "spec": SPEC["BG05"], "qty": 1},
    ])
    assert r1["lines"][0]["line_no"] == 1
    client.post(f"/api/lines/{r1['lines'][0]['id']}/cancel")
    r2 = confirm_round(client, s["id"], [
        {"dish_code": "DH06", "spec": SPEC["DH06"], "qty": 1},
    ])
    assert r2["lines"][0]["line_no"] == 2  # 行号不复用


def test_batch_held_released_when_last_pending_item_withdrawn(client, tokens):
    """齐套死锁回归：快菜已暂存，慢菜被撤行后，暂存成品必须放行，不能永远卡住。"""
    s, rnd = _order_two_dishes(client, "batch")
    hot, stm = line_of(rnd, "XH01"), line_of(rnd, "JD02")
    hot_id, stm_id = hot["items"][0]["id"], stm["items"][0]["id"]
    client.post("/api/kitchen/start", json={"item_ids": [hot_id]},
                headers=h(tokens["chef_hot"]))
    client.post("/api/kitchen/start", json={"item_ids": [stm_id]},
                headers=h(tokens["chef_stm"]))
    advance(client, 120)  # 快菜做好进入齐套暂存
    assert client.get("/api/runner/board", headers=h(tokens["runner_a"])).json()["ready_to_take"] == []

    # 慢菜撤行（已开做 → 处置），不应让暂存的快菜永久不可接手
    r = client.post(f"/api/lines/{hot['id']}/withdraw", headers=h(tokens["manager"]))
    assert r.status_code == 200 and r.json()["disposed"] == 1
    board = client.get("/api/runner/board", headers=h(tokens["runner_a"])).json()
    assert [i["code"] for i in board["ready_to_take"]] == [stm["items"][0]["code"]]
    detail = client.get(f"/api/sessions/{s['id']}").json()
    jd = next(i for i in detail["not_received"] if i["dish_code"] == "JD02")
    assert jd["held"] is False

    # 快菜送达后，处置事项确认完，轮次结束
    client.post("/api/runner/handover", json={"item_ids": [stm_id]},
                headers=h(tokens["runner_a"], "hh"))
    client.post("/api/runner/serve", json={"item_ids": [stm_id]},
                headers=h(tokens["runner_a"], "sv"))
    tasks = client.get("/api/disposals", headers=h(tokens["manager"])).json()
    t = next(t for t in tasks if t["reason"] == "line_cancelled" and t["status"] == "open")
    client.post(f"/api/disposals/{t['id']}/confirm", json={"note": "撤行处理"},
                headers=h(tokens["manager"]))
    detail = client.get(f"/api/sessions/{s['id']}").json()
    assert detail["rounds"][0]["status"] == "ended"
