import { test } from 'node:test'
import assert from 'node:assert/strict'

process.env.SUPABASE_ANON_KEY = 'anon-test'
process.env.STRIPE_SECRET_KEY = 'stripe-test'
const { default: handler } = await import('../api/bot-tools.js')
const since = Date.parse('2026-12-18T02:00:00Z') / 1000
const admin = '1094070545248694342'
const charge = { created: since, paid: true, currency: 'eur', amount: 1000 }
const tx = { id: 'txn_1', type: 'charge', created: since, currency: 'eur', net: 960, status: 'pending' }

async function load({ transactions = [], charges = [], user = admin, failPage = false } = {}) {
  const calls = []
  globalThis.fetch = async (url, opts) => {
    const { pathname, searchParams: params } = new URL(url)
    if (pathname === '/auth/v1/user') {
      return Response.json({ identities: [{ provider: 'discord', identity_data: { provider_id: user } }] })
    }
    calls.push(pathname)
    assert.equal(opts.method, 'GET')
    assert.equal(params.get('created[gte]'), String(since))
    const inPeriod = row => row.created >= since
    if (pathname === '/v1/charges') return Response.json({ data: charges.filter(inPeriod) })
    assert.equal(pathname, '/v1/balance_transactions')
    assert.equal(params.get('currency'), 'eur')
    const rows = transactions.filter(inPeriod)
    const cursor = params.get('starting_after')
    if (cursor && failPage) return Response.json({ error: { message: 'Page indisponible' } }, { status: 503 })
    const start = cursor ? rows.findIndex(row => row.id === cursor) + 1 : 0
    if (cursor) assert.ok(start > 0)
    const end = start + Number(params.get('limit'))
    return Response.json({ data: rows.slice(start, end), has_more: end < rows.length })
  }
  const res = {
    setHeader() {},
    status(code) { this.code = code; return this },
    json(body) { this.body = body },
  }
  await handler({ method: 'GET', query: { tool: 'stripe-revenue' }, headers: { authorization: 'Bearer test' } }, res)
  return { ...res, calls }
}

test('ouverture du suivi et disponibilité ultérieure du paiement précédent', async () => {
  for (const status of ['pending', 'available']) {
    const { code, body } = await load({
      transactions: [{ ...tx, created: since - 1, status }],
      charges: [{ ...charge, created: since - 1 }],
    })
    assert.equal(code, 200)
    assert.deepEqual([body.since, body.available, body.pending, body.recentTotal, body.recentCount, body.recent],
      [since, 960, 0, 0, 0, []])
  }
})

test('nouveau paiement à la borne, puis disponibilité du net sans double compte', async () => {
  for (const status of ['pending', 'available']) {
    const { body } = await load({ transactions: [{ ...tx, status }], charges: [charge] })
    assert.deepEqual([body.available, body.pending], status === 'pending' ? [960, 960] : [1920, 0])
    assert.deepEqual([body.recentTotal, body.recentCount, body.recent.length], [1000, 1, 1])
  }
})

test('remboursements, tentatives échouées et virements', async () => {
  const { body } = await load({
    transactions: ['charge', 'refund', 'payout', 'payout_failure', 'payout'].map((type, i) =>
      ({ ...tx, type, status: 'available', net: [960, -200, -500, 500, -1000][i] })),
    charges: [{ ...charge, created: since + 1, amount_refunded: 200 }, { ...charge, paid: false },
      { ...charge, refunded: true, amount_refunded: 1000 }, { ...charge, currency: 'usd' }],
  })
  assert.deepEqual([body.available, body.pending, body.paidOut], [1720, 0, 1000])
  assert.deepEqual([body.recentTotal, body.recentCount], [800, 1])
  assert.equal(body.recent.find(c => c.refunded).amount, 1000)
})

test('le cumul utilise toutes les pages ou signale une erreur', async () => {
  const transactions = Array.from({ length: 101 }, (_, i) => ({ ...tx, id: 'txn_' + i, net: 1 }))
  const { body, calls } = await load({ transactions })
  assert.equal(body.pending, 101)
  assert.equal(calls.length, 3)
  assert.equal((await load({ transactions, failPage: true })).code, 502)
})

test('un membre ne peut pas lire le suivi', async () => {
  const { code, calls } = await load({ user: '42' })
  assert.equal(code, 403)
  assert.deepEqual(calls, [])
})
