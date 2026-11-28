"""分账在线端到端冒烟：覆盖题面主线（A 已付 → 加菜仅 B 认领 → 只 B 重确认）、
支付丢响应查询、退款 unknown 独立跟踪、净收守恒与关桌双重守卫。
目标地址取环境变量 BASE（默认 http://127.0.0.1:8000）。"""
import os
import sys
import httpx

BASE = os.getenv("BASE", "http://127.0.0.1:8000")
c = httpx.Client(base_url=BASE, timeout=10)
SPEC = {"配料": "红豆"}


def check(name, cond, detail=""):
    print(("  ✅" if cond else "  ❌"), name, detail)
    if not cond:
        check.failed += 1
check.failed = 0


def login(u):
    r = c.post("/api/auth/login", json={"username": u, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


print("== 1. 开桌、点 3 份豆花（每份 1500 分=15 元），三人逐行认领各一份 ==")
s = c.post("/api/sessions", json={"physical_table_no": "BILL-1"}).json()
sid = s["id"]
rnd = c.post(f"/api/sessions/{sid}/confirm", json={
    "dispatch_policy": "immediate",
    "lines": [{"dish_code": "DH06", "spec": SPEC, "qty": 3}],
}).json()
line1 = rnd["lines"][0]
toks = {}
for n in ["A", "B", "C"]:
    d = c.post(f"/api/sessions/{sid}/billing/diners", json={"name": n}).json()
    toks[n] = d["token"]
claims = [{"line_id": line1["id"], "portion_seq": i, "diner_token": toks[n]}
          for i, n in enumerate(["A", "B", "C"], start=1)]
r = c.post(f"/api/sessions/{sid}/billing/plans", json={"method": "claim", "claims": claims})
assert r.status_code == 200, r.text
for n in toks.values():
    assert c.post(f"/api/sessions/{sid}/billing/confirm",
                  json={"diner_token": n}).status_code == 200

print("== 2. A 成功支付 1500，已收归属固定 ==")
r = c.post(f"/api/sessions/{sid}/billing/pay", json={
    "diner_token": toks["A"], "mode": "success", "request_no": "E2E-A-1"})
check("A 支付成功 1500", r.status_code == 200 and r.json()["status"] == "succeeded")

print("== 3. 加一道豆花仅 B 认领 → 新方案 20/30/20 元（分），只 B 重确认 ==")
rnd2 = c.post(f"/api/sessions/{sid}/confirm", json={
    "dispatch_policy": "immediate",
    "lines": [{"dish_code": "DH06", "spec": SPEC, "qty": 1}],
}).json()
line2 = rnd2["lines"][0]
b = c.get(f"/api/sessions/{sid}/billing").json()
check("加菜后旧方案 superseded", b["plan"]["status"] == "superseded")
claims2 = claims + [{"line_id": line2["id"], "portion_seq": 1, "diner_token": toks["B"]}]
r = c.post(f"/api/sessions/{sid}/billing/plans", json={"method": "claim", "claims": claims2})
assert r.status_code == 200, r.text
amap = {x["diner_name"]: x["amount_cents"] for x in r.json()["shares"]}
check("新应付 A/B/C = 1500/3000/1500", amap == {"A": 1500, "B": 3000, "C": 1500}, str(amap))
b = c.get(f"/api/sessions/{sid}/billing").json()
rows = {x["name"]: x for x in b["settlement"]["rows"]}
check("A、C 确认结转有效，B 失效待重确认",
      rows["A"]["confirmation_valid"] and rows["C"]["confirmation_valid"]
      and not rows["B"]["confirmation_valid"])
check("A 已收 1500 不挪人、未双扣", rows["A"]["paid_cents"] == 1500
      and len(rows["A"]["payments"]) == 1)
r = c.post(f"/api/sessions/{sid}/billing/pay", json={
    "diner_token": toks["B"], "mode": "success", "request_no": "E2E-B-BAD"})
check("B 未重确认不能付", r.status_code == 409)
c.post(f"/api/sessions/{sid}/billing/confirm", json={"diner_token": toks["B"]})

print("== 4. B 支付丢响应 → pending；禁止重发，凭原请求号查实，不双扣 ==")
r = c.post(f"/api/sessions/{sid}/billing/pay", json={
    "diner_token": toks["B"], "mode": "lost", "request_no": "E2E-B-LOST"})
check("丢响应指令 pending", r.json()["status"] == "pending")
r = c.post(f"/api/sessions/{sid}/billing/pay", json={
    "diner_token": toks["B"], "mode": "success", "request_no": "E2E-B-NEW"})
check("结果未知禁止重发(409)", r.status_code == 409)
r = c.post(f"/api/sessions/{sid}/billing/pay/query", json={
    "diner_token": toks["B"], "request_no": "E2E-B-LOST"})
check("原请求号查实成功(lost)", r.status_code == 200 and r.json()["status"] == "lost")
# C 凭结转确认直接付
r = c.post(f"/api/sessions/{sid}/billing/pay", json={
    "diner_token": toks["C"], "mode": "success", "request_no": "E2E-C-1"})
check("C 无需重确认即支付成功", r.json()["status"] == "succeeded")
b = c.get(f"/api/sessions/{sid}/billing").json()
check("全桌净收 6000（A1500+B3000+C1500）", b["settlement"]["paid_cents"] == 6000)
check("全员结清", b["settlement"]["all_settled"] is True)

print("== 5. 钱已结清但菜未送齐 → 关桌被厨房轮次守卫拒绝 ==")
mgr = login("manager")
r = c.post(f"/api/sessions/{sid}/close", headers=mgr)
check("未出餐不能关桌(409)", r.status_code == 409 and "轮次" in r.json()["detail"])

print("== 6. 退掉 B 多认的那一份（未开做）→ 退款归属 B，unknown 不计入已退，阻断关桌 ==")
r = c.post(f"/api/lines/{line2['id']}/cancel")
check("未开做退单成功", r.status_code == 200)
b = c.get(f"/api/sessions/{sid}/billing").json()
check("退款登记 unknown 且不计入已退",
      len(b["refunds"]) == 1 and b["refunds"][0]["status"] == "unknown"
      and b["settlement"]["refund_succeeded_cents"] == 0
      and b["refunds"][0]["diner_name"] == "B")
rf_no = b["refunds"][0]["request_no"]

print("== 7. 针对新账单（L1 三份）重走认领：A/B/C 各 1500，全部重确认 ==")
r = c.post(f"/api/sessions/{sid}/billing/plans",
           json={"method": "claim", "claims": claims})
assert r.status_code == 200, r.text
for n in toks.values():
    c.post(f"/api/sessions/{sid}/billing/confirm", json={"diner_token": n})

print("== 8. L1 三份全部出餐到桌（退款那份已取消不入厨房），轮次结束 ==")
detail = c.get(f"/api/sessions/{sid}").json()
wids = [i["id"] for r0 in detail["rounds"] for l in r0["lines"] for i in l["items"]
        if i["status"] not in ("cancelled", "disposal", "served")]
chef = login("chef_cld")
c.post("/api/kitchen/start", json={"item_ids": wids}, headers=chef)
c.post("/api/clock/advance", json={"seconds": 120})
runner = login("runner_a")
c.post("/api/runner/handover", json={"item_ids": wids}, headers=runner)
c.post("/api/runner/serve", json={"item_ids": wids}, headers=runner)

print("== 9. 退款查实后净收守恒；轮次结束+分账结清+无未知退款 → 关桌 ==")
r = c.post(f"/api/sessions/{sid}/billing/refunds/query", json={"request_no": rf_no})
check("退款查实 succeeded", r.status_code == 200 and r.json()["status"] == "succeeded")
b = c.get(f"/api/sessions/{sid}/billing").json()
check("账单 4500，退款 1500 已退，净收 = 6000-1500 = 4500",
      b["total_cents"] == 4500
      and b["settlement"]["refund_succeeded_cents"] == 1500
      and b["settlement"]["net_cents"] == 4500)
r = c.post(f"/api/sessions/{sid}/close", headers=mgr)
check("轮次结束+分账结清+无未知退款 → 关桌成功",
      r.status_code == 200 and r.json()["status"] == "ended", r.text[:120])

print()
print("RESULT:", "ALL PASS" if check.failed == 0 else f"{check.failed} FAILED")
sys.exit(1 if check.failed else 0)
