<template>
  <div>
    <nav class="topbar">
      <span class="brand">🍜 堂食协作平台</span>
      <router-link to="/customer">顾客确认页</router-link>
      <router-link to="/billing">分账收银台</router-link>
      <router-link to="/kitchen">厨房屏</router-link>
      <router-link to="/runner">传菜屏</router-link>
      <router-link to="/manager">管理台（模拟器）</router-link>
      <span class="spacer"></span>
      <span class="clock-badge">模拟时钟 <b>{{ fmt(clock) }}</b></span>
      <template v-if="store.staff">
        <span class="tiny">{{ store.staff.name }} · {{ roleText(store.staff) }}</span>
        <button class="ghost" style="color:#fff" @click="logout">退出</button>
      </template>
      <router-link v-else to="/login">员工登录</router-link>
    </nav>
    <router-view @tick="loadClock" />
    <div class="toast">
      <div v-for="t in toasts" :key="t.id" class="t" :class="t.kind">{{ t.msg }}</div>
    </div>
  </div>
</template>

<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, store } from './api/client'

const router = useRouter()
const clock = ref(0)
const toasts = ref([])
let timer = null

async function loadClock() {
  try {
    const r = await api.get('/clock')
    clock.value = r.now
  } catch { /* 忽略轮询错误 */ }
}
function fmt(sec) {
  const m = Math.floor(sec / 60), s = sec % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}
function roleText(staff) {
  if (staff.role === 'chef') return `厨师·${staff.station}工位`
  if (staff.role === 'runner') return '传菜员'
  return '值班经理'
}
function logout() {
  store.logout()
  router.push('/login')
}

onMounted(() => {
  loadClock()
  timer = setInterval(loadClock, 3000)
})
onUnmounted(() => clearInterval(timer))

window.$toast = function (msg, kind = 'ok') {
  const id = Date.now() + Math.random()
  toasts.value.push({ id, msg, kind })
  setTimeout(() => {
    toasts.value = toasts.value.filter((t) => t.id !== id)
  }, 4200)
}
</script>
