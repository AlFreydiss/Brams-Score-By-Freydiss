// Tests de l'outil ?tool=cagnotte-admin (api/bot-tools.js) avec un faux Supabase.
// Placé hors de api/ : tout fichier de api/ deviendrait une fonction Vercel.
import { test, beforeEach } from 'node:test'
import assert from 'node:assert/strict'

process.env.SUPABASE_ANON_KEY = 'anon-test'
process.env.SUPABASE_SERVICE_ROLE_KEY = 'service-test'
const { default: handler } = await import('../api/bot-tools.js')

const discord = (id) => [{ provider: 'discord', identity_data: { provider_id: id } }]
const USERS = {
  admin: { id: 'u-admin', identities: discord('1094070545248694342') },                 // Al Freydiss
  staff: { id: 'u-staff', identities: discord('1095386277169340426') },                 // Mowgli : staff, pas admin
  member: { id: 'u-member', identities: discord('42') },
  // user_metadata est modifiable par l'utilisateur : ne doit JAMAIS donner le staff.
  spoof: { id: 'u-spoof', user_metadata: { provider_id: '1094070545248694342' }, identities: [{ provider: 'email', identity_data: {} }] },
  emailAdmin: { id: 'a7cf1a55-97bf-4648-9297-7af6e6d02720', identities: [{ provider: 'email', identity_data: {} }] },
}

let donors, calls
const reply = (status, body) => ({ ok: status < 300, status, json: async () => body, text: async () => (body === undefined ? '' : JSON.stringify(body)) })

beforeEach(() => {
  calls = []
  donors = [
    { id: 1, name: 'Nour', amount: 10, message: null, created_at: '2026-06-09T15:20:00Z', stripe_session: null },
    { id: 4, name: 'Lamar', amount: 1, message: 'gg', created_at: '2026-06-09T15:21:00Z', stripe_session: 'cs_live_x' },
  ]
  globalThis.fetch = async (url, opts = {}) => {
    const u = String(url), method = opts.method || 'GET'
    calls.push({ u, method, auth: opts.headers?.Authorization, body: opts.body })
    if (u.endsWith('/auth/v1/user')) {
      const user = USERS[String(opts.headers?.Authorization || '').replace('Bearer ', '')]
      return user ? reply(200, user) : reply(401, { msg: 'invalid' })
    }
    if (u.includes('/rest/v1/cagnotte?id=eq.1&select=')) return reply(200, [{ goal: 300, title: 'Cagnotte Brams', subtitle: 'Soutiens' }])
    if (u.includes('/rest/v1/donors?select=')) return reply(200, donors)
    if (u.endsWith('/rest/v1/donors?id=gt.0') && method === 'DELETE') { const gone = donors; donors = []; return reply(200, gone) }
    const one = u.match(/\/rest\/v1\/donors\?id=eq\.(\d+)$/)
    if (one && method === 'DELETE') {
      const gone = donors.filter(d => d.id === Number(one[1])); donors = donors.filter(d => d.id !== Number(one[1]))
      return reply(200, gone)
    }
    if (u.endsWith('/rest/v1/donors') && method === 'POST') {
      const [row] = JSON.parse(opts.body); donors = [{ id: 99, created_at: '2026-12-18T02:00:00Z', stripe_session: null, ...row }, ...donors]
      return reply(201)
    }
    if (u.endsWith('/rest/v1/cagnotte?id=eq.1') && method === 'PATCH') return reply(200, [{ id: 1, ...JSON.parse(opts.body) }])
    return reply(404, { error: 'route de test absente' })
  }
})

async function call(method, token, body) {
  const res = {
    statusCode: 200, headers: {}, body: undefined,
    setHeader(k, v) { this.headers[k] = v },
    status(c) { this.statusCode = c; return this },
    json(b) { this.body = b; return this },
    end() { return this },
  }
  await handler({ method, query: { tool: 'cagnotte-admin' }, headers: token ? { authorization: `Bearer ${token}` } : {}, body }, res)
  return res
}

test('sans connexion → 401, membre → 403, user_metadata falsifié → 403', async () => {
  assert.equal((await call('GET')).statusCode, 401)
  assert.equal((await call('GET', 'inconnu')).statusCode, 401)
  assert.equal((await call('GET', 'member')).statusCode, 403)
  assert.equal((await call('GET', 'spoof')).statusCode, 403)
})

test('staff : lecture complète, origine Stripe, total exact, pas de remise à zéro', async () => {
  const r = await call('GET', 'staff')
  assert.equal(r.statusCode, 200)
  assert.equal(r.headers['Cache-Control'], 'no-store')
  assert.equal(r.body.total, 11)
  assert.equal(r.body.count, 2)
  assert.equal(r.body.goal, 300)
  assert.equal(r.body.canReset, false)
  assert.deepEqual(r.body.donors.map(d => d.stripe), [false, true])
  assert.ok(r.body.donors.every(d => !('stripe_session' in d)))
  const refus = await call('POST', 'staff', { action: 'reset' })
  assert.equal(refus.statusCode, 403)
  assert.equal(donors.length, 2)
})

test('écritures : clé service côté Supabase, jeton membre seulement pour /auth', async () => {
  await call('POST', 'staff', { action: 'add', name: 'Hakuji', amount: '52,5' })
  const rest = calls.filter(c => c.u.includes('/rest/v1/'))
  assert.ok(rest.length > 0)
  assert.ok(rest.every(c => c.auth === 'Bearer service-test'))
  const auth = calls.filter(c => c.u.endsWith('/auth/v1/user'))
  assert.ok(auth.every(c => c.auth === 'Bearer staff'))
})

test('ajout, retrait et réglages validés', async () => {
  assert.equal((await call('POST', 'staff', { action: 'add', name: '', amount: 5 })).statusCode, 400)
  assert.equal((await call('POST', 'staff', { action: 'add', name: 'X', amount: 0 })).statusCode, 400)
  const added = await call('POST', 'staff', { action: 'add', name: ' Hakuji ', amount: '52,5', message: '' })
  assert.equal(added.statusCode, 200)
  assert.equal(added.body.total, 63.5)
  assert.deepEqual(JSON.parse(calls.find(c => c.method === 'POST' && c.u.endsWith('/rest/v1/donors')).body), [{ name: 'Hakuji', amount: 52.5, message: null }])

  const removed = await call('POST', 'staff', { action: 'delete', id: 4 })
  assert.equal(removed.statusCode, 200)
  assert.equal(removed.body.count, 2)
  assert.equal((await call('POST', 'staff', { action: 'delete', id: 4 })).statusCode, 404)
  assert.equal((await call('POST', 'staff', { action: 'delete', id: 'abc' })).statusCode, 400)

  const cfg = await call('POST', 'staff', { action: 'config', goal: '500', title: ' Cagnotte ' })
  assert.equal(cfg.statusCode, 200)
  assert.deepEqual(JSON.parse(calls.find(c => c.method === 'PATCH').body), { goal: 500, title: 'Cagnotte' })
  assert.equal((await call('POST', 'staff', { action: 'config', goal: -1 })).statusCode, 400)
  assert.equal((await call('POST', 'staff', { action: 'inconnue' })).statusCode, 400)
  assert.equal((await call('PUT', 'staff')).statusCode, 405)
})

test('admin : remise à zéro → plus aucun don, dons retirés renvoyés', async () => {
  const r = await call('POST', 'admin', { action: 'reset' })
  assert.equal(r.statusCode, 200)
  assert.equal(r.body.total, 0)
  assert.equal(r.body.count, 0)
  assert.deepEqual(r.body.removedSummary, { total: 11, count: 2 })
  assert.equal(r.body.removed.length, 2)
  assert.ok(calls.some(c => c.method === 'DELETE' && c.u.endsWith('/rest/v1/donors?id=gt.0')))
})

test('compte e-mail de secours de Freydiss : staff et remise à zéro autorisés', async () => {
  const r = await call('GET', 'emailAdmin')
  assert.equal(r.statusCode, 200)
  assert.equal(r.body.canReset, true)
})
