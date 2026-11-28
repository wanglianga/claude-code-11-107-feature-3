<template>
  <div class="page">
    <div class="grid grid-2">
      <!-- 左：桌次与菜单 -->
      <div>
        <div class="card">
          <h3>① 开桌（每次用餐生成独立桌次号）</h3>
          <div class="row">
            <div style="flex:1">
              <label>物理桌号（仅记录，不作为桌次标识）</label>
              <input v-model="tableNo" style="width:100%" placeholder="如 A12" />
            </div>
            <button class="primary" @click="openSession">开新桌次</button>
          </div>
          <div v-if="session" style="margin-top:10px" class="kv">
            <span class="k">桌次号</span><b>{{ session.code }}</b>
            <span class="k">物理桌号</span><span>{{ session.physical_table_no }}</span>
            <span class="k">状态</span>
            <span><span class="badge" :class="session.status === 'active' ? 'b-cooking' : 'b-cancelled'">
              {{ session.status === 'active' ? '用餐中' : '已结束' }}</span></span>
          </div>
          <div style="margin-top:10px">
            <label>或切换到历史桌次</label>
            <select style="width:100%" @change="pickSession($event.target.value)">
              <option value="">— 选择桌次 —</option>
              <option v-for="s in sessions" :key="s.id" :value="s.id">
                {{ s.code }}（物理桌 {{ s.physical_table_no }} · {{ s.status }}）
              </option>
            </select>
          </div>
        </div>

        <div class="card" style="margin-top:16px">
          <h3>② 虚构菜单与可售份量</h3>
          <div class="grid" style="gap:10px">
            <div v-for="d in dishes" :key="d.code" class="menu-dish" :class="{ soldout: d.available <= 0 }">
              <div class="spread">
                <b>{{ d.name }} <span class="muted tiny">{{ d.code }} · {{ stationText(d.station) }}</span></b>
                <span class="mono">¥{{ (d.price / 100).toFixed(2) }}</span>
              </div>
              <div class="tiny muted">制作 {{ d.cook_seconds }} 秒｜做好后可等 {{ d.max_wait_seconds }} 秒｜
                可售 <b :style="d.available ? 'color:var(--green)' : 'color:var(--red)'">{{ d.available }}</b>
                / 共 {{ d.daily_total }}（预留 {{ d.reserved }}｜已耗 {{ d.consumed }}）
              </div>
              <div class="spec-box">
                <div v-for="(opts, key) in d.spec_options" :key="key" class="row" style="margin-bottom:6px">
                  <span class="tiny" style="width:48px">{{ key }}</span>
                  <label v-for="o in opts" :key="o" class="tiny" style="margin:0;display:flex;align-items:center;gap:3px">
                    <input type="radio" :name="d.code + key" :value="o" v-model="specDraft[d.code][key]" />
                    {{ o }}
                  </label>
                </div>
              </div>
              <div class="spread">
                <div class="qty-ctl">
                  <button @click="bump(d.code, -1)">−</button>
                  <span class="mono" style="width:24px;text-align:center">{{ cart[d.code]?.qty || 0 }}</span>
                  <button @click="bump(d.code, 1)" :disabled="d.available <= 0">＋</button>
                </div>
                <input v-model="remarks[d.code]" placeholder="备注（可选）" style="width:55%" />
                <button @click="addLine(d)" :disabled="!canAdd(d)">加入本轮</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 右：购物车、确认与进度 -->
      <div>
        <div class="card">
          <h3>③ 本轮点单与顾客确认</h3>
          <p class="tiny muted">只有点“确认下单”后才生成厨房工作项；未确认前厨房屏看不到。</p>
          <div class="row">
            <label style="margin:0">出餐组织</label>
            <select v-model="policy">
              <option value="batch">齐套出餐（本轮全部做好再一次交接，少跑一轮）</option>
              <option value="immediate">分次出餐（快菜做好立即送，多跑一轮）</option>
            </select>
          </div>
          <table style="margin-top:10px">
            <thead><tr><th>菜/规格</th><th>份数</th><th>备注</th><th></th></tr></thead>
            <tbody>
              <tr v-for="(l, idx) in cartLines" :key="idx">
                <td><b>{{ l.dish_name }}</b><br /><span class="tiny muted">{{ l.spec_text }}</span></td>
                <td class="mono">{{ l.qty }}</td>
                <td class="tiny">{{ l.remark || '—' }}</td>
                <td><button class="ghost" @click="cartLines.splice(idx, 1)">移除</button></td>
              </tr>
              <tr v-if="!cartLines.length"><td colspan="4" class="muted">尚未加菜</td></tr>
            </tbody>
          </table>
          <div class="row" style="margin-top:12px">
            <button class="primary" :disabled="!canConfirm" @click="confirm">确认下单（生成厨房工作项）</button>
            <span class="tiny muted">确认即按份预留可售份量</span>
          </div>
        </div>

        <div class="card" style="margin-top:16px" v-if="session">
          <h3>④ 本桌进度 <span class="pill-count" v-if="session.not_received_count">{{ session.not_received_count }}</span></h3>
          <p class="tiny muted">顾客尚未收到 {{ session.not_received_count }} 份（含转处置的份）。全部送达或处置确认完，本轮才结束。</p>
          <div v-for="r in session.rounds" :key="r.id" class="item-card" style="margin-bottom:10px">
            <div class="spread">
              <b>第 {{ r.round_no }} 轮</b>
              <span class="badge" :class="r.status === 'ended' ? 'b-served' : 'b-cooking'">
                {{ r.status === 'ended' ? '本轮结束' : '进行中' }}
              </span>
              <span class="tiny muted">{{ r.dispatch_policy === 'batch' ? '齐套' : '分次' }}</span>
            </div>
            <table style="margin-top:8px">
              <thead><tr><th>行号</th><th>菜（快照）</th><th>份</th><th>状态</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="l in r.lines" :key="l.id">
                  <td class="mono">L{{ l.line_no }}</td>
                  <td>{{ l.dish_name }}<br /><span class="tiny muted">{{ l.spec_text }}</span>
                    <span v-if="l.remark" class="tiny">｜备注:{{ l.remark }}</span></td>
                  <td class="mono">{{ l.served_qty }}/{{ l.qty }}<span class="tiny muted">（原{{ l.original_qty }}）</span></td>
                  <td><span class="badge" :class="lineBadge(l)">{{ lineText(l) }}</span></td>
                  <td>
                    <button v-if="l.status === 'active'" class="ghost tiny" @click="tryCancel(l)">退单</button>
                    <button v-if="l.status === 'active'" class="ghost tiny" @click="tryReduce(l)">减份</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="session.not_received_count" class="item-card" style="background:var(--red-soft);border-color:#fecaca">
            <b class="tiny">尚未收到的份：</b>
            <div v-for="i in session.not_received" :key="i.id" class="tiny" style="margin-top:4px">
              <span class="mono">{{ i.code }}</span> {{ i.dish_name }}（{{ i.spec_text }}）
              <span class="badge" :class="i.status === 'disposal' ? 'b-disposal' : 'b-' + i.status">
                {{ itemText(i) }}
              </span>
              <span v-if="i.handed_by">接手:{{ i.handed_by }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { api, uuidKey } from '../api/client'

const dishes = ref([])
const sessions = ref([])
const session = ref(null)
const tableNo = ref('A1')
const policy = ref('batch')
const cart = reactive({})
const remarks = reactive({})
const specDraft = reactive({})
const cartLines = ref([])

const stationMap = { HOT: '热菜', STM: '蒸炖', CLD: '冷菜', STD: '标配' }
const stationText = (s) => stationMap[s] || s
const itemText = (i) => ({
  queued: '待开做', cooking: '制作中', ready: i.held ? '齐套暂存' : '待传',
  serving: '传菜中', served: '已到桌', cancelled: '已取消', disposal: '转处置',
}[i.status])
const lineText = (l) => ({
  active: `进行中（已到${l.served_qty}份）`, fully_served: '全部到桌', cancelled: '已取消', draft: '草稿',
}[l.status])
const lineBadge = (l) => l.status === 'fully_served' ? 'b-served' : l.status === 'cancelled' ? 'b-cancelled' : 'b-cooking'

const canConfirm = computed(() => cartLines.value.length > 0 && session.value?.status === 'active')
function canAdd(d) {
  const cur = cart[d.code]
  return d.available > 0 && specDraft[d.code] && Object.keys(specDraft[d.code]).length === Object.keys(d.spec_options).length
}

async function loadDishes() {
  dishes.value = await api.get('/dishes')
  for (const d of dishes.value) {
    if (!specDraft[d.code]) {
      specDraft[d.code] = Object.fromEntries(
        Object.entries(d.spec_options).map(([k, v]) => [k, v[0]]),
      )
    }
    if (!cart[d.code]) cart[d.code] = { qty: 0 }
  }
}
async function loadSessions() {
  sessions.value = await api.get('/sessions')
  if (session.value) await refreshSession(session.value.id)
}
async function refreshSession(id) {
  session.value = await api.get(`/sessions/${id}`)
}
function pickSession(id) { if (id) refreshSession(Number(id)) }

async function openSession() {
  try {
    const s = await api.post('/sessions', { physical_table_no: tableNo.value })
    session.value = s
    cartLines.value = []
    window.$toast(`已开桌次 ${s.code}`)
    loadSessions()
  } catch (e) { window.$toast(e.message, 'err') }
}

function bump(code, delta) {
  const d = dishes.value.find((x) => x.code === code)
  if (!cart[code]) {
    cart[code] = { qty: 0 }
    specDraft[code] = Object.fromEntries(Object.entries(d.spec_options).map(([k, v]) => [k, v[0]]))
  }
  cart[code].qty = Math.max(0, Math.min(d.available, cart[code].qty + delta))
}
function addLine(d) {
  const spec = { ...specDraft[d.code] }
  const specText = Object.entries(spec).map(([k, v]) => `${k}:${v}`).join('；')
  cartLines.value.push({
    dish_code: d.code, dish_name: d.name, spec, spec_text,
    qty: cart[d.code].qty, remark: remarks[d.code] || '',
  })
  cart[d.code].qty = 0
  remarks[d.code] = ''
}

async function confirm() {
  try {
    const r = await api.post(
      `/sessions/${session.value.id}/confirm`,
      { dispatch_policy: policy.value, lines: cartLines.value },
      uuidKey(),
    )
    window.$toast(`第 ${r.round_no} 轮已确认，生成 ${r.lines.reduce((n, l) => n + l.qty, 0)} 个厨房工作项`)
    cartLines.value = []
    await Promise.all([loadDishes(), refreshSession(session.value.id), loadSessions()])
  } catch (e) { window.$toast(e.message, 'err') }
}

async function tryCancel(l) {
  if (!confirm(`确认退掉 L${l.line_no} 整行？仅当所有份都未开做时可退并释放预留。`)) return
  try {
    await api.post(`/lines/${l.id}/cancel`, {}, uuidKey())
    window.$toast('退单成功，预留份量已释放')
    await Promise.all([loadDishes(), refreshSession(session.value.id)])
  } catch (e) { window.$toast(e.message, 'err') }
}
async function tryReduce(l) {
  const q = Number(prompt(`L${l.line_no} 当前 ${l.qty} 份，改为多少份？（只能减且未开做的尾份）`, l.qty - 1))
  if (!q || q >= l.qty) return
  try {
    await api.patch(`/lines/${l.id}`, { qty: q })
    window.$toast('减份成功')
    await Promise.all([loadDishes(), refreshSession(session.value.id)])
  } catch (e) { window.$toast(e.message, 'err') }
}

onMounted(async () => {
  await loadDishes()
  await loadSessions()
  setInterval(() => { if (session.value) refreshSession(session.value.id); loadDishes() }, 4000)
})
</script>
