# 堂食点单、出餐协作与同桌分账平台

围绕**同一次用餐（桌次）**协作的多屏系统：顾客确认页、**分账收银台**、厨房屏、传菜屏，外加一个可推进模拟时钟的厨房模拟器/管理台。
技术栈：**Vue 3 + Vite（前端） · FastAPI + SQLAlchemy 2（后端） · PostgreSQL 18（数据）**。所有菜单、员工、时间规则均为虚构资料。

---

## 1. 它解决了什么问题

服务员确认菜单只是开始，厨房“做完”不等于顾客“收到”。本系统把一次用餐拆成可核对的份级流程：

- **桌次 ≠ 永久桌号**：每次开桌生成独立桌次号 `T-1001…`，物理桌号仅作记录，不复用。
- **顾客确认才产生厨房工作项**：未确认的购物车对厨房不可见；确认后每个点单行按份生成稳定编号的工作项 `WI-S{桌次}L{行号}-{序号}`。
- **点单行稳定快照**：保留桌次内稳定行号（撤单后不复用）、菜名/规格 JSON 快照、份数、备注、单价快照。
- **份量两段式**：下单**预留** `reserved`，开做转**实际耗用** `consumed`；只有**未开做**的退单能把预留加回可售，已耗用永不回库。
- **三段确认**：做好（厨师）→ 待传 → 接手/到桌（传菜员），各自独立确认。
- **开做后撤行**：未开做的份释放预留；已开做的份生成**处置事项**，耗用数不加回可售。
- **工位与人**：厨师只能操作本工位工作项；换人、刷新、回执重传都不产生新工作项（状态去重 + 幂等键）。
- **传菜责任到份**：传菜员只确认自己实际接手、送达的份；一份到了不能关闭两份的工作；非接手人不能替确认。
- **出餐批次由实现者组织**：
  - `batch` 齐套：本轮全部做好才一次放行交接，少跑一轮但快菜多等；
  - `immediate` 分次：快菜做好立即放行，送得快但多跑一轮；
  - 成品超过菜单的“做好后允许等待秒数”，在时钟推进时**强制转处置**。
- **轮次结束条件**：该轮所有工作项已送达，或取消/处置事项全部确认完，本轮才结束；结账关桌另议，须所有轮次结束。

### 虚构菜单（时间单位＝模拟秒）

| 代码 | 菜名 | 工位 | 制作 | 做好后可等 | 日总量 |
| --- | --- | --- | --- | --- | --- |
| XH01 | 星焰小炒皇 | HOT 热菜 | 480（8 分钟） | 600 | 3 |
| JD02 | 翡翠水晶饺 | STM 蒸炖 | 120（2 分钟） | 600 | 5 |
| TL03 | 铁板黑椒牛柳 | HOT 热菜 | 420 | 480 | 2 |
| SH04 | 山泉老火汤 | STM 蒸炖 | 600 | 900 | 4 |
| BG05 | 冰霜鲜果杯 | CLD 冷菜 | 60 | 300 | 6 |
| DH06 | 招牌手作豆花 | CLD 冷菜 | 90 | 240 | 4 |

题面情形（同轮两道菜在独立工位各做 8 分钟、2 分钟，快菜可等 10 分钟，顾客 15 分钟＝900 秒前送齐）：
- 齐套路径：第 2 分钟快菜好→暂存，第 8 分钟慢菜好→一次交接两份，480 秒送齐；
- 分次路径：第 2 分钟先送快菜，第 8 分钟再送慢菜，同样 480 秒送齐。两条路径都有自动化测试。

### 同桌分账、本人确认与付款（整数分，无未说明税费优惠）

一桌客人分别付款、中途加菜/改认领时，收银员要说清每人究竟欠多少。分账收银台把「分担草稿 → 本人确认 → 付款 → 调整」做成可核对的闭环：

- **整数分合成账单**：行价快照 × 当前**计费份**（在途或已到桌的工作项；未开做取消、转处置的份不计费），全程以「分」记账，不引入任何未说明的税费或优惠。
- **稳定参与者编号**：每位顾客加入即得桌次内固定 `seq`。平分有余分时按 seq 先后逐分配派——60.01 元（6001 分）两人平分 → 编号小者 **30.01**、另一人 **30.00**。
- **两种分法都是顾客能力**：`split` 整桌平分；`claim` 逐行按**完整份**认领（同一方案内同一份有唯一约束，不能双认；金额未分完不能成案）。三道各 20 元的菜，两人可平分各 30，也可 A 认两道付 40、B 认一道付 20。
- **确认绑定完整依赖（采用「精准重确认」模型）**：本人确认绑定「个人金额 + 行/份归属 + 分账规则 + 本人同意」的依赖指纹。换分法或加菜后生成新版本，依赖**不变者的确认自动结转**、可直接付款；依赖变化者才需重确认。金额偶然相同也不足以沿用旧同意——B 的旧 20 元同意绝不能用来扣新 30 元。
  - 典型情形：三人原各付 20，A 已成功支付、B/C 已确认未付；加一道 10 元且仅 B 认领后，应付变 20/30/20。**只有 B 暂停重确认，C 凭不变依赖仍可付 20**，提交时由指纹证明依赖不变且全桌守恒；两路最终净收都是 70。
- **模拟支付网关三态**：`success` 成功、`reject` 拒绝、`lost` 受理成功但响应丢失。每笔有唯一**原请求号**：结果未知（pending）时只能凭原请求号查询，**禁止重发、绝不二次扣款**；撤销确认不会另收一次，差额待事实查清。**已收款的归属人不随重新分担挪人**。
- **部分付款**：同一份额可多次部分支付，累计付清即结清；超额支付被拒。
- **取消未做菜的退款独立跟踪**：已收款桌次退掉未开做的份会生成退款单，初始 `unknown`（结果未知，**不算已退**），须凭原请求号查实后才计入已退、下调净收。
- **账单付清 ≠ 菜已送齐**：厨房仍按真实到桌份量推进。关桌结账同时受两道守卫——所有厨房轮次结束，且分账全桌结清、无结果未知的付款/退款。

---

## 2. 目录结构

```
107/
├── docker-compose.yml          # 一键启动 db + backend + frontend
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── pytest.ini
│   ├── app/
│   │   ├── main.py             # FastAPI 路由
│   │   ├── models.py           # SQLAlchemy 模型（含分账 8 张表、行锁/唯一约束）
│   │   ├── services/domain.py  # 核心状态机、预留耗用、齐套、超时处置、幂等、关桌结清守卫
│   │   ├── services/billing.py # 分账/指纹依赖/余分分配/确认结转/模拟支付网关/退款跟踪
│   │   ├── clock.py seed.py security.py serializers.py schemas.py ...
│   └── tests/
│       ├── conftest.py
│       ├── test_scenarios.py   # 14 个厨房场景测试（五类冲突 + 两条出餐路径）
│       ├── test_billing.py     # 14 个分账场景测试（余分/认领/重确认/支付三态/退款/并发/双守卫）
│       ├── e2e_smoke.py        # 厨房在线端到端冒烟
│       └── e2e_billing.py      # 分账在线端到端冒烟（题面 20/30/20 主线）
└── frontend/
    ├── Dockerfile nginx.conf
    └── src/views/              # 顾客/分账/厨房/传菜/管理/登录 六个视图
```

---

## 3. 一键启动（Docker Compose）

```bash
cd /workspace/107-feature-3
docker compose up --build
```

- 前端（顾客确认页 / 分账收银台 / 厨房 / 传菜 / 管理多屏）：http://localhost:8080
- 后端 API：http://localhost:8000
- 后端启动时自动建表并写入虚构菜单与员工种子，无需手动迁移。

> 当前隔离容器未安装 Docker 守护进程，故 Compose 配置作为交付物提供；下方第 4 节给出在预装运行时上的等价本地启动方式，且已实际验证。

---

## 4. 本地开发启动（使用容器预装运行时，已验证）

### 4.1 准备数据库

```bash
PGPASSWORD=ccdev psql -h 127.0.0.1 -U ccdev -d postgres \
  -c "CREATE DATABASE dining_platform OWNER ccdev;"
```

### 4.2 后端

```bash
cd /workspace/107-feature-3/backend
/opt/python-3.12/bin/python3 -m venv .venv
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
# 首次启动自动建表 + 种子；API 文档见 http://127.0.0.1:8000/docs
```

### 4.3 前端

```bash
cd /workspace/107-feature-3/frontend
npm install --cache ./.npm-cache      # 若 ~/.npm 缓存有权限问题，指定项目内缓存
npm run dev                            # http://127.0.0.1:5173 ，/api 自动代理到 8000
```

---

## 5. 测试账号（密码统一 `123456`，虚构）

| 账号 | 姓名 | 角色 | 工位/权限 |
| --- | --- | --- | --- |
| `chef_hot` / `chef_hot2` | 贺灶 / 侯焱 | 厨师 | HOT 热菜（同工位两人，用于验证换人不重复开工） |
| `chef_stm` | 沈蒸 | 厨师 | STM 蒸炖 |
| `chef_cld` | 梁凉 | 厨师 | CLD 冷菜 |
| `runner_a` / `runner_b` | 阮传 / 饶达 | 传菜员 | 全工位接手/送达（两人用于争同一份） |
| `manager` | 管掌柜 | 值班经理 | 撤行、处置确认、关桌 |

顾客页无需登录；员工接口凭登录令牌访问，路由按角色拦截。

---

## 6. 手动验证方式（建议路径）

1. 顾客页开桌次（如物理桌 `A1`）→ 加菜选规格/备注 → 选“齐套”或“分次”→ **确认下单**，观察菜单可售份数立即减少（预留）。
2. 分别用 `chef_hot`、`chef_stm` 登录厨房屏，对本工位工作项点**开做**（预留转耗用）；用 `chef_cld` 尝试操作热菜项，应被 403 拒绝。
3. 管理台点“+2 分钟”推进时钟：快菜自动做好；齐套策略下显示“齐套暂存”，传菜屏看不到；分次策略下传菜屏立即可接手。
4. 再推进到第 8 分钟：齐套策略两份同时放行。传菜员登录传菜屏，逐份**接手**→**确认到桌**。
5. 用两个浏览器分别登录 `runner_a`/`runner_b` 抢同一份：只有一人接手成功；非接手人确认到桌返回 403。
6. 让一份成品停留超过其“做好后可等秒数”（如豆花 240 秒）再推进时钟：自动出现 `wait_exceeded` 处置事项，经理确认后轮次方可结束。
7. 切到**分账收银台**（无需登录），按下面「分账验证路径」完成分担、确认与付款。
8. 全部轮次结束且分账全桌结清、无结果未知的付款/退款后，经理在管理台**关桌结账**；只满足其一（钱清菜没齐，或菜齐钱没清）都会被 409 拒绝。对已关桌桌次重传接手/送达回执，应被拒绝或幂等忽略。

### 分账验证路径（分账收银台 `/billing`）

1. 选择桌次 → 在「① 参与者」加入 A、B、C（编号固定）。
2. 「② 分担草稿」点**生成平分草稿**，观察余分按编号派发；或为每个完整份选认领主后点**生成逐行认领草稿**（漏认会提示“金额未分完”，同份双认会 409）。
3. 「③ 本人确认」逐人点**确认**；尝试在确认前付款，应被 409。
4. 模拟网关分别选**成功 / 拒绝 / 成功后丢响应**发起付款：拒绝不计已付；丢响应显示 pending，此时重发被 409，只能点**查原请求**，查实后落账且网关只有一笔（不双扣）。
5. 复现题面主线：三人逐行认领各一份并确认，A 先成功支付 → 回顾客页加一道菜 → 收银台看到旧方案 `superseded` → 新方案把新菜仅分给 B，可见 **A、C 确认仍有效、只有 B 待重确认**，C 可直接付、B 重确认后才能付，A 的已收款不挪人。
6. 已收款后退掉一道**未开做**的菜：「④ 退款」出现 `unknown` 退款单（不计入已退、阻断关桌），点**凭原请求查实**后才计入已退、净收下调。

### 自动化验证（已实际执行）

```bash
cd /workspace/107-feature-3/backend
# 场景测试：自动创建并使用独立库 dining_test
.venv/bin/python -m pytest tests/ -v
# 在线端到端冒烟：先起一个指向独立库 dining_e2e 的实例（端口 8001），再运行
DATABASE_URL=postgresql+psycopg://ccdev:ccdev@127.0.0.1:5432/dining_e2e \
  .venv/bin/uvicorn app.main:app --port 8001 &
BASE=http://127.0.0.1:8001 .venv/bin/python tests/e2e_smoke.py
BASE=http://127.0.0.1:8001 .venv/bin/python tests/e2e_billing.py
```

本工作区实际执行结论：

- `pytest tests/` → **28 passed**（厨房 14 + 分账 14），连续多轮稳定通过；
- `tests/e2e_smoke.py` 对独立实例 → **ALL PASS**；
- `tests/e2e_billing.py` 对独立实例 → **ALL PASS**（覆盖 A 已付→加菜仅 B 认领→只 B 重确认、丢响应查询不双扣、退款 unknown 与净收守恒、关桌双守卫）；
- 前端 `npm run build` → 构建成功，Vite 对全部 6 个视图模块转译返回 200；并经 Vite 代理跑通一次完整分账 HTTP 链路。

### 五类必现冲突与对应测试

| 冲突 | 测试 | 核对点 |
| --- | --- | --- |
| 两人争最后一份 | `test_two_sessions_compete_for_last_two_portions`（真实双线程）、`test_two_runners_compete_for_same_portion` | 行锁下恰好一桌抢齐 2 份、另一桌 409；一份只被一个传菜员接手 |
| 改单撞上开做 | `test_reduce_line_collides_with_started_portion`、`test_withdraw_after_started_creates_disposal_no_restock` | 减份整体拒绝且数据不变；撤行则已开做份转处置、耗用不回库 |
| 两份只到一份 | `test_runner_cannot_close_two_with_one_portion` | 整笔 409 无副作用、非接手人 403、逐份确认、未收份数准确 |
| 旧桌次晚到 | `test_late_receipt_for_closed_session_rejected` | 关桌后接手 409、送达幂等忽略、构造幽灵项仍被旧桌次守卫拦截 |
| 等待超限 | `test_wait_exceeded_forces_disposal_without_restock` | 超时强制转处置、耗用不变、确认处置后轮次才结束、顾客未收 +1 |

另有 `test_batch_policy_waits_and_releases_together` / `test_immediate_policy_delivers_fast_dish_at_minute_2`
覆盖第 8 分钟齐套一次送、与第 2/8 分钟分次送两条过程，并断言 480 秒 < 900 秒送齐；
`test_batch_held_released_when_last_pending_item_withdrawn` 回归验证：齐套暂存的快菜在慢菜被撤行后必须放行，不产生死锁。

### 分账必现场景与对应测试（`test_billing.py`）

| 场景 | 测试 | 核对点 |
| --- | --- | --- |
| 平分余分按稳定编号 | `test_split_even_remainder_uses_stable_seq`、`test_api_split_remainder_and_conservation` | 6001 分两人→3001/3000；份额合计=账单总额 |
| 平分与逐行认领都可办 | `test_split_and_claim_both_processable` | 三人各 20→平分各 30；A 认两道 40、B 认一道 20 |
| 完整份/防双认/未分完不成案 | `test_claim_complete_portions_no_double_and_must_cover_all` | 双认 409、漏认 409、越界份 422 |
| A 已付加菜仅 B 认领 | `test_paid_a_unchanged_c_b_only_b_reconfirms` | 20/30/20；只 B 重确认，C 直接付，A 已收不挪人、净收 6000 |
| 同额不同依赖 | `test_same_amount_different_dependency_requires_reconfirm` | 金额仍 1500 但归属行变了，确认仍失效、付款 409 |
| 支付三态与查询不双扣 | `test_payment_modes_and_requery_no_double_charge` | 拒绝不计付；丢响应 pending→查原请求落账；网关仅一笔 |
| 撤销不能另收一次 | `test_revoke_guard_and_no_recharge` | 有未知/成功付款禁撤销；撤销后未重确认不能付 |
| 部分付款再加菜 | `test_partial_payment_then_bill_grows` | 部分支付、超额被拒、加菜后已付归属不变 |
| 退款 unknown 不算已退 | `test_refund_unknown_not_counted_until_queried` | unknown 阻断关桌；查实后才计入已退、净收下调 |
| 并发认领/付款撞撤销 | `test_concurrent_claim_plans_serialize`、`test_payment_collides_with_revoke` | 行锁串行化无双认；付款与撤销互斥、不双扣不负数 |
| 付清≠送齐、关桌双守卫 | `test_billing_settled_but_food_not_served_blocks_close`、`test_food_served_but_unpaid_blocks_close` | 钱清菜没齐 / 菜齐钱没清 都 409，两条件齐才关桌 |

---

## 7. 主要 API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | 员工登录发令牌 |
| GET/POST | `/api/clock`、`/api/clock/advance` | 读取/推进模拟时钟（推进时自动做好 + 超时处置） |
| GET | `/api/dishes` | 菜单与实时可售/预留/耗用 |
| POST | `/api/sessions` | 开桌次（生成独立桌次号） |
| POST | `/api/sessions/{id}/confirm` | 顾客确认→预留+生成工作项（支持 `Idempotency-Key`） |
| POST/PATCH | `/api/lines/{id}/cancel`、`/api/lines/{id}` | 未开做退单 / 减份改单 |
| POST | `/api/lines/{id}/withdraw` | 经理撤行（已开做转处置） |
| GET/POST | `/api/kitchen/board`、`/api/kitchen/start`、`/api/kitchen/complete` | 本工位厨房屏与开做/做好 |
| GET/POST | `/api/runner/board`、`/api/runner/handover`、`/api/runner/serve` | 传菜屏与份级接手/送达 |
| GET/POST | `/api/disposals`、`/api/disposals/{id}/confirm` | 处置事项与经理确认 |
| GET | `/api/events` | 全量事件流（审计） |
| POST | `/api/sessions/{id}/close` | 轮次结束 **且分账结清** 后关桌结账 |
| POST | `/api/sessions/{id}/billing/diners` | 加入参与者（返回本人 token，稳定编号） |
| GET | `/api/sessions/{id}/billing` | 分账收银台聚合视图（账单行/方案/每人结清/退款） |
| POST | `/api/sessions/{id}/billing/plans` | 分担草稿/换分法（`split` 平分 或 `claim` 逐行认领） |
| POST | `/api/sessions/{id}/billing/confirm`、`/revoke` | 本人确认 / 撤销（按依赖指纹结转或失效） |
| POST | `/api/sessions/{id}/billing/pay`、`/pay/query` | 模拟付款（成功/拒绝/丢响应，支持部分金额）/ 凭原请求号查询 |
| GET/POST | `/api/sessions/{id}/billing/refunds`、`/refunds/query` | 退款列表 / 凭原请求号查实（unknown 不算已退） |

写操作均接受可选 `Idempotency-Key` 请求头；服务端对工作项状态机再做一次去重，双保险保证重传不产生重复效果。
分账付款另以**原请求号 `request_no`** 作为网关侧幂等键：同号重放/查询永远命中同一笔，从根上杜绝二次扣款。
