<template>
  <div class="page">
    <div class="card spread">
      <div>
        <h3 style="margin:0">🔥 厨房屏 · {{ stationText(station) }}工位</h3>
        <span class="tiny muted">厨师 {{ store.staff?.name }}｜只能操作本工位工作项；换人、刷新或回执重传不会产生新工作项</span>
      </div>
      <div class="row">
        <span class="clock-badge">当前 <b>{{ fmt(board.now) }}</b></span>
        <button @click="load">刷新</button>
      </div>
    </div>

    <div class="grid grid-3" style="margin-top:16px">
      <div class="card">
        <h3>待开做 <span class="pill-count">{{ groups.queued.length }}</span></h3>
        <div class="grid" style="gap:10px">
          <div v-for="i in groups.queued" :key="i.id" class="item-card">
            <div class="spread"><span class="code">{{ i.code }}</span><span class="badge b-queued">待开做</span></div>
            <div class="kv" style="margin-top:6px">
              <span class="k">菜品</span><span>{{ i.dish_name }}</span>
              <span class="k">规格</span><span>{{ i.spec_text }}</span>
              <span class="k">桌次行</span><span class="mono">L{{ i.line_no }}-{{ i.seq }}</span>
              <span class="k">耗时</span><span class="mono">{{ i.cook_seconds }} 秒</span>
            </div>
            <button class="primary" style="width:100%;margin-top:8px" @click="start([i.id])">开做（预留转耗用）</button>
          </div>
          <p v-if="!groups.queued.length" class="muted tiny">暂无待开做</p>
        </div>
      </div>

      <div class="card">
        <h3>制作中 <span class="pill-count">{{ groups.cooking.length }}</span></h3>
        <div class="grid" style="gap:10px">
          <div v-for="i in groups.cooking" :key="i.id" class="item-card">
            <div class="spread"><span class="code">{{ i.code }}</span><span class="badge b-cooking">制作中</span></div>
            <div class="kv" style="margin-top:6px">
              <span class="k">菜品</span><span>{{ i.dish_name }}</span>
              <span class="k">应做好</span>
              <span class="mono" :style="board.now >= i.cook_due_at ? 'color:var(--green);font-weight:700' : ''">
                {{ fmt(i.cook_due_at) }}（{{ remain(i) }}）
              </span>
              <span class="k">开做人</span><span>{{ i.started_by }}</span>
            </div>
            <button class="green" style="width:100%;margin-top:8px" :disabled="board.now < i.cook_due_at"
                    @click="complete([i.id])">
              {{ board.now >= i.cook_due_at ? '确认做好' : `未到做好时刻` }}
            </button>
          </div>
          <p v-if="!groups.cooking.length" class="muted tiny">暂无制作中</p>
        </div>
      </div>

      <div class="card">
        <h3>做好待传 <span class="pill-count">{{ groups.ready.length }}</span></h3>
        <div class="grid" style="gap:10px">
          <div v-for="i in groups.ready" :key="i.id" class="item-card">
            <div class="spread">
              <span class="code">{{ i.code }}</span>
              <span class="badge" :class="i.held ? 'b-held' : 'b-ready'">{{ i.held ? '齐套暂存中' : '待传' }}</span>
            </div>
            <div class="kv" style="margin-top:6px">
              <span class="k">菜品</span><span>{{ i.dish_name }}</span>
              <span class="k">做好于</span><span class="mono">{{ fmt(i.ready_at) }}</span>
              <span class="k">等待截止</span>
              <span class="mono" :style="board.now > i.ready_deadline ? 'color:var(--red);font-weight:700' : ''">
                {{ fmt(i.ready_deadline) }}（超 {{ Math.max(0, board.now - i.ready_deadline) }}s 转处置）
              </span>
            </div>
            <p v-if="i.held" class="tiny" style="color:#a16207">齐套策略：等同桌本轮全部做好再放行交接</p>
          </div>
          <p v-if="!groups.ready.length" class="muted tiny">暂无成品</p>
        </div>
      </div>
    </div>

    <div class="card" style="margin-top:16px">
      <h3>本工位其他状态（已接手/到桌/处置/取消）</h3>
      <table>
        <thead><tr><th>编号</th><th>菜品</th><th>规格</th><th>状态</th><th>责任人轨迹</th></tr></thead>
        <tbody>
          <tr v-for="i in groups.other" :key="i.id">
            <td class="mono">{{ i.code }}</td><td>{{ i.dish_name }}</td><td class="tiny">{{ i.spec_text }}</td>
            <td><span class="badge" :class="'b-' + i.status">{{ itemText(i) }}</span></td>
            <td class="tiny">
              <span v-if="i.handed_by">接手 {{ i.handed_by }} {{ fmt(i.handed_at) }}</span>
              <span v-if="i.served_by">｜送达 {{ i.served_by }} {{ fmt(i.served_at) }}</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { api, store, uuidKey } from '../api/client'

const board = reactive({ now: 0, items: [] })
const station = ref('')
let timer = null
const stationMap = { HOT: '热菜', STM: '蒸炖', CLD: '冷菜', STD: '标配' }
const stationText = (s) => stationMap[s] || s
const fmt = (sec) => `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`
const itemText = (i) => ({
  queued: '待开做', cooking: '制作中', ready: i.held ? '齐套暂存' : '待传',
  serving: '传菜中', served: '已到桌', cancelled: '已取消', disposal: '转处置',
}[i.status])
const remain = (i) => {
  const r = i.cook_due_at - board.now
  return r <= 0 ? '已到时' : `剩 ${r}s`
}

const groups = computed(() => ({
  queued: board.items.filter((i) => i.status === 'queued'),
  cooking: board.items.filter((i) => i.status === 'cooking'),
  ready: board.items.filter((i) => i.status === 'ready'),
  other: board.items.filter((i) => ['serving', 'served', 'disposal', 'cancelled'].includes(i.status)),
}))

async function load() {
  try {
    const r = await api.get('/kitchen/board')
    board.now = r.now
    board.items = r.items
    station.value = r.station
  } catch (e) { window.$toast(e.message, 'err') }
}
async function start(ids) {
  try {
    const r = await api.post('/kitchen/start', { item_ids: ids }, uuidKey())
    if (r.skipped.length) window.$toast(r.skipped[0].reason)
    else window.$toast(`已开做 ${r.started.length} 份，预留已转实际耗用`)
    load()
  } catch (e) { window.$toast(e.message, 'err') }
}
async function complete(ids) {
  try {
    const r = await api.post('/kitchen/complete', { item_ids: ids }, uuidKey())
    window.$toast(`确认做好 ${r.ready.length} 份`)
    load()
  } catch (e) { window.$toast(e.message, 'err') }
}

onMounted(() => { load(); timer = setInterval(load, 3000) })
onUnmounted(() => clearInterval(timer))
</script>
