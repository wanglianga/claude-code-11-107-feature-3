"""针对在线服务的端到端冒烟：模拟三屏协作的齐套出餐主流程。
目标地址取环境变量 BASE（默认 http://127.0.0.1:8000）。"""
import os
import sys
import httpx

BASE = os.getenv("BASE", "http://127.0.0.1:8000")
c = httpx.Client(base_url=BASE, timeout=10)


def check(name, cond, detail=""):
    print(("  ✅" if cond else "  ❌"), name, detail)
    if not cond:
        check.failed += 1
check.failed = 0


def login(u):
    r = c.post("/api/auth/login", json={"username": u, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


print("== 1. 开桌次与确认点单（XH01 热菜8分钟 + JD02 蒸饺2分钟，齐套策略） ==")
s = c.post("/api/sessions", json={"physical_table_no": "E2E-1"}).json()
print("  桌次:", s["code"], "物理桌仅记录:", s["physical_table_no"])
r = c.post(f"/api/sessions/{s['id']}/confirm", json={
    "dispatch_policy": "batch",
    "lines": [
        {"dish_code": "XH01", "spec": {"辣度": "微辣", "份量": "标准份"}, "qty": 1, "remark": "不要香菜"},
        {"dish_code": "JD02", "spec": {"蘸料": "姜醋", "份量": "标准份"}, "qty": 1},
    ],
})
assert r.status_code == 200, r.text
rnd = r.json()
hot_line, stm_line = rnd["lines"]
hot_id, stm_id = hot_line["items"][0]["id"], stm_line["items"][0]["id"]
check("行号稳定且带快照", hot_line["line_no"] == 1 and "不要香菜" in str(hot_line))
dish = {d["code"]: d for d in c.get("/api/dishes").json()}
check("确认即预留", dish["XH01"]["reserved"] >= 1 and dish["JD02"]["reserved"] >= 1)

print("== 2. 两工位厨师 t=0 开做，预留转耗用 ==")
hh, hs = login("chef_hot"), login("chef_stm")
c.post("/api/kitchen/start", json={"item_ids": [hot_id]}, headers=hh)
c.post("/api/kitchen/start", json={"item_ids": [stm_id]}, headers=hs)
dish = {d["code"]: d for d in c.get("/api/dishes").json()}
check("热菜预留转耗用", dish["XH01"]["consumed"] >= 1 and dish["XH01"]["reserved"] >= 0)

print("== 3. 第2分钟快菜做好但齐套暂存，传菜屏看不到 ==")
c.post("/api/clock/advance", json={"seconds": 120})
ra = login("runner_a")
board = c.get("/api/runner/board", headers=ra).json()
check("快菜暂存不可接手", board["ready_to_take"] == [])
detail = c.get(f"/api/sessions/{s['id']}").json()
jd = next(i for i in detail["not_received"] if i["dish_code"] == "JD02")
check("前台显示齐套暂存", jd["held"] is True and jd["status"] == "ready")

print("== 4. 工位限制：冷菜厨师不能操作热菜工作项 ==")
hc = login("chef_cld")
r = c.post("/api/kitchen/start", json={"item_ids": [hot_id]}, headers=hc)
check("跨工位被拒(403)", r.status_code == 403)

print("== 5. 第8分钟慢菜做好，齐套放行，一次交接两份并到桌 ==")
c.post("/api/clock/advance", json={"seconds": 360})
board = c.get("/api/runner/board", headers=ra).json()
check("两份同时可接手", len(board["ready_to_take"]) == 2)
c.post("/api/runner/handover", json={"item_ids": [hot_id, stm_id]}, headers=ra)
r = c.post("/api/runner/serve", json={"item_ids": [hot_id, stm_id]}, headers=ra)
check("两份确认到桌", r.status_code == 200 and len(r.json()["served"]) == 2)
detail = c.get(f"/api/sessions/{s['id']}").json()
check("本轮结束且顾客无未收", detail["rounds"][0]["status"] == "ended"
      and detail["not_received_count"] == 0, f"sim_now={detail['sim_now']}")

print("== 6. 分账结清（新增能力：整数分账单 + 本人确认 + 模拟支付）后关桌 ==")
bill = c.get(f"/api/sessions/{s['id']}/billing").json()
total = bill["total_cents"]  # XH01 4800 + JD02 2600 = 7400 分
diner = c.post(f"/api/sessions/{s['id']}/billing/diners", json={"name": "顾客甲"}).json()
r = c.post(f"/api/sessions/{s['id']}/billing/plans", json={"method": "split"})
check("平分方案守恒", r.status_code == 200
      and sum(x["amount_cents"] for x in r.json()["shares"]) == total)
c.post(f"/api/sessions/{s['id']}/billing/confirm", json={"diner_token": diner["token"]})
r = c.post(f"/api/sessions/{s['id']}/billing/pay", json={
    "diner_token": diner["token"], "mode": "success", "request_no": "SMOKE-PAY-1"})
check("模拟支付成功", r.status_code == 200 and r.json()["status"] == "succeeded")
mgr = login("manager")
r = c.post(f"/api/sessions/{s['id']}/close", headers=mgr)
check("全部轮次结束且分账结清后可关桌",
      r.status_code == 200 and r.json()["status"] == "ended", r.text[:120])

print("== 7. 旧桌次晚到回执被拒 ==")
r = c.post("/api/runner/handover", json={"item_ids": [hot_id]}, headers=login("runner_b"))
check("旧桌次接手拒绝(409)", r.status_code == 409)

print()
print("RESULT:", "ALL PASS" if check.failed == 0 else f"{check.failed} FAILED")
sys.exit(1 if check.failed else 0)
