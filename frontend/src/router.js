import { createRouter, createWebHistory } from 'vue-router'
import { store } from './api/client'

import LoginView from './views/LoginView.vue'
import CustomerView from './views/CustomerView.vue'
import KitchenView from './views/KitchenView.vue'
import RunnerView from './views/RunnerView.vue'
import ManagerView from './views/ManagerView.vue'
import BillingView from './views/BillingView.vue'

const routes = [
  { path: '/', redirect: '/customer' },
  { path: '/login', component: LoginView },
  { path: '/customer', component: CustomerView },
  { path: '/billing', component: BillingView },
  { path: '/kitchen', component: KitchenView, meta: { role: 'chef' } },
  { path: '/runner', component: RunnerView, meta: { role: 'runner' } },
  { path: '/manager', component: ManagerView, meta: { role: 'manager' } },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.beforeEach((to) => {
  if (to.meta.role) {
    if (!store.staff) return { path: '/login', query: { redirect: to.fullPath } }
    if (store.staff.role !== to.meta.role) {
      return { path: '/login', query: { redirect: to.fullPath } }
    }
  }
  return true
})
