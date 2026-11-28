<template>
  <div class="page" style="max-width: 560px">
    <div class="card">
      <h3>员工登录</h3>
      <p class="muted tiny">所有账号密码均为 <b>123456</b>（虚构环境）</p>
      <div style="display:grid;gap:10px">
        <div>
          <label>账号</label>
          <input v-model="username" style="width:100%" placeholder="如 chef_hot / runner_a / manager" />
        </div>
        <div>
          <label>密码</label>
          <input v-model="password" type="password" style="width:100%" @keyup.enter="login" />
        </div>
        <button class="primary" @click="login">登录</button>
      </div>
      <hr style="border:none;border-top:1px solid var(--line);margin:16px 0" />
      <div class="grid grid-2" style="gap:8px">
        <button v-for="a in quick" :key="a.u" @click="quickFill(a.u)">{{ a.label }}</button>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, store } from '../api/client'

const router = useRouter()
const route = useRoute()
const username = ref('chef_hot')
const password = ref('123456')
const quick = [
  { u: 'chef_hot', label: '热菜工位厨师' },
  { u: 'chef_stm', label: '蒸炖工位厨师' },
  { u: 'chef_cld', label: '冷菜工位厨师' },
  { u: 'runner_a', label: '传菜员 阮传' },
  { u: 'runner_b', label: '传菜员 饶达' },
  { u: 'manager', label: '值班经理' },
]
function quickFill(u) { username.value = u }
async function login() {
  try {
    const r = await api.post('/auth/login', { username: username.value, password: password.value })
    store.setAuth(r.token, r.staff)
    const redirect = route.query.redirect || `/${r.staff.role === 'chef' ? 'kitchen' : r.staff.role}`
    router.push(redirect)
  } catch (e) {
    window.$toast(e.message, 'err')
  }
}
</script>
