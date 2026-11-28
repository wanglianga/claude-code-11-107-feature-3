<template>
  <div class="page">
    <!-- 桌次选择与账单总览 -->
    <div class="card">
      <h3>🧾 分账收银台 · 整数分记账（行价 × 份数，无未说明税费优惠）</h3>
      <div class="row">
        <select style="min-width:280px" @change="pickSession($event.target.value)">
          <option value="">— 选择桌次 —</option>
          <option v-for="s in sessions" :key="s.id" :value="s.id" :selected="session && session.id === s.id">
            {{ s.code }}（物理桌 {{ s.physical_table_no }} · {{ s.status === 'active' ? '用餐中' : '已结束' }}）
          </option>
        </select>
        <button class="ghost" @click="loadAll">刷新</button>
      </div>
      <div v-if="board" class="kv" style="margin-top:12px">
        <span class="k">账单总额</span><b class="mono">¥{{ fmt(board.total_cents) }}</b>
        <span class="k">已收 / 净收</span>
        <span class="mono">¥{{ fmt(board.settlement.paid_cents) }} / ¥{{ fmt(board.settlement.net_cents) }}</span>
        <span class="k">未知退款 / 已退</span>
        <span class="mono">¥{{ fmt(board.settlement.refund_unknown_cents) }} / ¥{{ fmt(board.settlement.refund_succeeded_cents) }}</span>
        <span class="k">当前方案</span>
        <span>
          <span class="badge" :class="planBadge">{{ planText }}</span>
          <span class="tiny muted" v-if="board.plan">（v{{ board.plan.version }} · {{ board.plan.method === 'split' ? '平分' : '逐行认领' }}）</span>
        </span>
        <span class="k">是否结清</span>
        <span><span class="badge" :class="board.settlement.all_settled ? 'b-served' : 'b-cooking'">
          {{ board.settlement.all_settled ? '全桌已结清' : '未结清' }}</span></span>
      </div>
      <p class="tiny muted" style="margin:10px 0 0">
        账单指纹：<span class="mono">{{ shortFp }}</span>
        ｜提示：<b>账单付清不代表菜已送齐</b>，关桌须同时满足「厨房轮次全部结束」与「分账全部结清且无结果未知的付款/退款」。
      </p>
    </div>

    <template v-if="board">
      <div class="grid grid-2" style="margin-top:16px">
        <!-- 参与者 -->
        <div class="card">
          <h3>① 参与者（稳定编号，平分余分按编号先后派发）</h3>
          <div class="row">
            <input v-model="newDiner" placeholder="姓名，如 A / 小张" style="flex:1"
                   @keyup.enter="addDiner" />
            <button class="primary" @click="addDiner">加入本桌</button>
          </div>
          <table style="margin-top:10px">
            <thead><tr><th>#</th><th>姓名</th><th>应付</th><th>确认</th><th>已付/剩余</th><th>状态</th></tr></thead>
            <tbody>
              <tr v-for="r in board.settlement.rows" :key="r.diner_id">
                <td class="mono">{{ r.seq }}</td>
                <td><b>{{ r.name }}</b><br /><span class="tiny muted mono">{{ tokenOf(r.diner_id).slice(0, 10) }}…</span></td>
                <td class="mono">{{ r.amount_cents == null ? '—' : '¥' + fmt(r.amount_cents) }}</td>
                <td>
                  <span v-if="r.confirmed && r.confirmation_valid" class="badge b-served">有效</span>
                  <span v-else-if="r.confirmed" class="badge b-cooking">待重确认</span>
                  <span v-else class="badge b-cancelled">未确认</span>
                </td>
                <td class="mono tiny">¥{{ fmt(r.paid_cents) }} / {{ r.remaining_cents == null ? '—' : '¥' + fmt(r.remaining_cents) }}</td>
                <td><span class="badge" :class="r.settled ? 'b-served' : 'b-cooking'">
                  {{ r.settled ? '结清' : '待付' }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- 分担草稿 -->
        <div class="card">
          <h3>② 分担草稿 / 换分法（顾客能力）</h3>
          <div class="row">
            <button class="primary" :disabled="!board.diners.length" @click="createSplit">生成平分草稿</button>
            <span class="tiny muted">余分（如 60.01 两人）按编号 1、2… 各加 1 分</span>
          </div>
          <p class="tiny muted" style="margin:10px 0 6px">逐行认领：为每个完整份选择认领主，覆盖全部份才能成案（同一份不能双认）。</p>
          <table>
            <thead><tr><th>行/份</th><th>菜</th><th>单价</th><th>认领主</th></tr></thead>
            <tbody>
              <tr v-for="p in portionRows" :key="p.line_id + '-' + p.portion_seq">
                <td class="mono">L{{ p.line_no }}-{{ p.portion_seq }}</td>
                <td class="tiny">{{ p.dish_name }}</td>
                <td class="mono tiny">¥{{ fmt(p.unit_price) }}</td>
                <td>
                  <select v-model="claimSel[p.key]">
                    <option value="">—</option>
                    <option v-for="d in board.diners" :key="d.id" :value="d.id">{{ d.name }}</option>
                  </select>
                </td>
              </tr>
            </tbody>
          </table>
          <button class="primary" style="margin-top:10px" :disabled="!board.diners.length"
                  @click="createClaim">生成逐行认领草稿</button>
        </div>
      </div>

      <!-- 本人确认与付款 -->
      <div class="card" style="margin-top:16px">
        <h3>③ 本人确认 · 付款（模拟网关：成功 / 拒绝 / 成功后丢响应）</h3>
        <p class="tiny muted">
          确认绑定「个人金额+归属+规则+本人同意」完整依赖；换分法或加菜后仅依赖变化者需重确认。
          结果未知只能<b>凭原请求号查询</b>，不能重发，系统绝不二次扣款。
        </p>
        <table>
          <thead>
            <tr><th>参与者</th><th>确认操作</th><th>模拟结果</th><th>部分金额(可选)</th><th>原请求号</th><th>付款 / 查询</th></tr>
          </thead>
          <tbody>
            <tr v-for="d in board.diners" :key="d.id">
              <td><b>{{ d.name }}</b></td>
              <td>
                <button class="green tiny" @click="confirmDiner(d)">确认</button>
                <button class="ghost tiny" @click="revokeDiner(d)">撤销</button>
              </td>
              <td>
                <select v-model="payMode[d.id]">
                  <option value="success">成功</option>
                  <option value="reject">拒绝</option>
                  <option value="lost">成功后丢响应</option>
                </select>
              </td>
              <td><input v-model="payAmount[d.id]" type="number" min="1" placeholder="整额"
                         style="width:110px" class="tiny" /></td>
              <td><input v-model="reqNo[d.id]" style="width:170px" class="mono tiny" /></td>
              <td>
                <button class="blue tiny" @click="pay(d)">发起付款</button>
                <button class="ghost tiny" @click="queryPay(d)">查原请求</button>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-if="pendingPayments.length" class="item-card" style="margin-top:10px;background:var(--red-soft);border-color:#fecaca">
          <b class="tiny">结果未知（pending）指令——只能查原请求，禁止重发：</b>
          <div v-for="p in pendingPayments" :key="p.request_no" class="tiny mono" style="margin-top:4px">
            {{ p.request_no }}｜¥{{ fmt(p.amount_cents) }}
          </div>
        </div>
      </div>

      <!-- 退款跟踪 -->
      <div class="card" style="margin-top:16px">
        <h3>④ 取消未做菜的退款（独立跟踪，unknown 不算已退）</h3>
        <table>
          <thead><tr><th>原请求号</th><th>行/份</th><th>归属</th><th>金额</th><th>状态</th><th></th></tr></thead>
          <tbody>
            <tr v-for="rf in board.refunds" :key="rf.id">
              <td class="mono tiny">{{ rf.request_no }}</td>
              <td class="mono">L{{ rf.line_no }}-{{ rf.portion_seq }}</td>
              <td>{{ rf.diner_name || '桌级（平分无逐份归属）' }}</td>
              <td class="mono">¥{{ fmt(rf.amount_cents) }}</td>
              <td><span class="badge" :class="rf.status === 'succeeded' ? 'b-served' : 'b-disposal'">
                {{ rf.status === 'succeeded' ? '已退' : rf.status === 'unknown' ? '结果未知' : '被拒' }}</span></td>
              <td><button v-if="rf.status === 'unknown'" class="blue tiny"
                          @click="queryRefund(rf)">凭原请求查实</button></td>
            </tr>
            <tr v-if="!board.refunds.length"><td colspan="6" class="muted tiny">暂无退款（仅已收款桌次取消未开做菜时产生）</td></tr>
          </tbody>
        </table>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { api, uuidKey } from '../api/client'

const sessions = ref([])
const session = ref(null)
const board = ref(null)
const newDiner = ref('')
const claimSel = reactive({})   // key `${lineId}:${seq}` -> dinerId
const payMode = reactive({})
const payAmount = reactive({})
const reqNo = reactive({})
let timer = null

const fmt = (cents) => (cents == null ? '—' : (cents / 100).toFixed(2))
const shortFp = computed(() => board.value ? board.value.bill_fingerprint.slice(0, 32) + '…' : '—')
const planText = computed(() => {
  if (!board.value || !board.value.plan) return '无方案'
  return { draft: '草稿待确认', active: '生效中', superseded: '已失效待重分担' }[board.value.plan.status]
})
const planBadge = computed(() => {
  const s = board.value?.plan?.status
  return s === 'active' ? 'b-served' : s === 'draft' ? 'b-cooking' : 'b-disposal'
})

const portionRows = computed(() => {
  if (!board.value) return []
  const rows = []
  for (const line of board.value.bill_lines) {
    for (const p of line.portions) {
      rows.push({
        key: `${line.line_id}:${p.portion_seq}`,
        line_id: line.line_id, line_no: line.line_no, portion_seq: p.portion_seq,
        dish_name: line.dish_name, unit_price: line.unit_price, claimant: p.claimant,
      })
    }
  }
  return rows
})

const pendingPayments = computed(() => {
  if (!board.value) return []
  return board.value.settlement.rows.flatMap((r) =>
    r.payments.filter((p) => p.status === 'pending'))
})

function tokenOf(dinerId) {
  const d = board.value?.diners.find((x) => x.id === dinerId)
  return d ? d.token : ''
}
function ensureReqNo(dinerId) {
  if (!reqNo[dinerId]) reqNo[dinerId] = `PAY-${dinerId}-${uuidKey().slice(0, 8)}`
  return reqNo[dinerId]
}

async function loadSessions() {
  sessions.value = await api.get('/sessions')
}
async function loadBoard() {
  if (!session.value) return
  board.value = await api.get(`/sessions/${session.value.id}/billing`)
  for (const d of board.value.diners) {
    if (!payMode[d.id]) payMode[d.id] = 'success'
  }
}
async function loadAll() {
  await loadSessions()
  await loadBoard()
}
function pickSession(id) {
  if (!id) { session.value = null; board.value = null; return }
  session.value = sessions.value.find((s) => s.id === Number(id))
  loadBoard()
}

async function addDiner() {
  if (!newDiner.value.trim() || !session.value) return
  try {
    await api.post(`/sessions/${session.value.id}/billing/diners`,
                   { name: newDiner.value.trim() }, uuidKey())
    newDiner.value = ''
    window.$toast('参与者已加入，编号固定')
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}

async function createSplit() {
  try {
    const r = await api.post(`/api/sessions/${session.value.id}/billing/plans`,
                             { method: 'split' }, uuidKey())
    window.$toast(`平分草稿 v${r.version} 已生成（守恒 ¥${fmt(r.total_cents)}）`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}

async function createClaim() {
  const claims = []
  for (const p of portionRows.value) {
    const dinerId = claimSel[p.key]
    if (!dinerId) { window.$toast(`L${p.line_no}-${p.portion_seq} 还未选择认领主`, 'err'); return }
    const diner = board.value.diners.find((x) => x.id === Number(dinerId))
    claims.push({ line_id: p.line_id, portion_seq: p.portion_seq, diner_token: diner.token })
  }
  try {
    const r = await api.post(`/api/sessions/${session.value.id}/billing/plans`,
                             { method: 'claim', claims }, uuidKey())
    window.$toast(`逐行认领草稿 v${r.version} 已生成，全桌守恒`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}

async function confirmDiner(d) {
  try {
    await api.post(`/api/sessions/${session.value.id}/billing/confirm`, { diner_token: d.token })
    window.$toast(`${d.name} 已确认本人份额`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function revokeDiner(d) {
  if (!confirm(`撤销 ${d.name} 的本人确认？已成功/结果未知付款时将被拒绝。`)) return
  try {
    await api.post(`/api/sessions/${session.value.id}/billing/revoke`, { diner_token: d.token })
    window.$toast(`${d.name} 已撤销确认`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}

async function pay(d) {
  const body = {
    diner_token: d.token, mode: payMode[d.id] || 'success',
    request_no: ensureReqNo(d.id),
  }
  if (payAmount[d.id]) body.amount_cents = Number(payAmount[d.id])
  try {
    const r = await api.post(`/api/sessions/${session.value.id}/billing/pay`, body, uuidKey())
    window.$toast(`${d.name} 付款指令：${r.status}${r.status === 'pending' ? '（结果未知，请查原请求）' : ''}`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function queryPay(d) {
  const no = ensureReqNo(d.id)
  try {
    const r = await api.post(`/api/sessions/${session.value.id}/billing/pay/query`,
                             { diner_token: d.token, request_no: no })
    window.$toast(`原请求 ${no} 查实：${r.status}`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function queryRefund(rf) {
  try {
    const r = await api.post(`/api/sessions/${session.value.id}/billing/refunds/query`,
                             { request_no: rf.request_no })
    window.$toast(`退款 ${rf.request_no} 查实：${r.status}`)
    await loadBoard()
  } catch (e) { window.$toast(e.message, 'err') }
}

onMounted(async () => {
  await loadAll()
  timer = setInterval(loadBoard, 4000)
})
onUnmounted(() => clearInterval(timer))
</script>
