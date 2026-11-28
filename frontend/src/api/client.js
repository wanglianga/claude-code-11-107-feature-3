import { reactive } from 'vue'

const TOKEN_KEY = 'dining_token'
const STAFF_KEY = 'dining_staff'

export const store = reactive({
  token: localStorage.getItem(TOKEN_KEY) || '',
  staff: JSON.parse(localStorage.getItem(STAFF_KEY) || 'null'),

  setAuth(token, staff) {
    this.token = token
    this.staff = staff
    localStorage.setItem(TOKEN_KEY, token)
    localStorage.setItem(STAFF_KEY, JSON.stringify(staff))
  },
  logout() {
    this.token = ''
    this.staff = null
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(STAFF_KEY)
  },
})

async function request(method, path, body, idemKey) {
  const headers = { 'Content-Type': 'application/json' }
  if (store.token) headers['Authorization'] = `Bearer ${store.token}`
  if (idemKey) headers['Idempotency-Key'] = idemKey
  const resp = await fetch(`/api${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  })
  const data = await resp.json().catch(() => ({}))
  if (!resp.ok) {
    const err = new Error(data.detail || `请求失败 ${resp.status}`)
    err.status = resp.status
    err.data = data
    throw err
  }
  return data
}

export const api = {
  get: (p) => request('GET', p),
  post: (p, b, k) => request('POST', p, b, k),
  patch: (p, b) => request('PATCH', p, b),
}

export function uuidKey() {
  return `${Date.now()}-${Math.random().toString(16).slice(2, 10)}`
}
