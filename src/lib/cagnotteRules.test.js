import { test } from 'node:test'
import assert from 'node:assert/strict'
import { parseEuros, normalizeDonorInput, normalizeConfigPatch, summarizeDonors, progressPct, CAGNOTTE_LIMITS } from './cagnotteRules.js'

test('parseEuros : virgule, point, espaces, arrondi au centime', () => {
  assert.equal(parseEuros('12,5'), 12.5)
  assert.equal(parseEuros(' 1 000,256 '), 1000.26)
  assert.equal(parseEuros(20.01), 20.01)
  assert.ok(Number.isNaN(parseEuros('abc')))
  assert.ok(Number.isNaN(parseEuros(undefined)))
})

test('normalizeDonorInput : nom requis, montant > 0, message optionnel', () => {
  assert.deepEqual(normalizeDonorInput({ name: '  Nour ', amount: '10', message: '  ' }),
    { value: { name: 'Nour', amount: 10, message: null } })
  assert.equal(normalizeDonorInput({ name: '', amount: 5 }).error, 'Nom requis.')
  assert.equal(normalizeDonorInput({ name: 'A', amount: 0 }).error, 'Montant invalide.')
  assert.equal(normalizeDonorInput({ name: 'A', amount: -3 }).error, 'Montant invalide.')
  assert.equal(normalizeDonorInput({ name: 'A', amount: CAGNOTTE_LIMITS.maxAmount + 1 }).error, 'Montant invalide.')
  const long = normalizeDonorInput({ name: 'x'.repeat(80), amount: 1, message: 'y'.repeat(500) }).value
  assert.equal(long.name.length, CAGNOTTE_LIMITS.name)
  assert.equal(long.message.length, CAGNOTTE_LIMITS.message)
})

test('normalizeConfigPatch : seuls les champs fournis, objectif valide, titre non vide', () => {
  assert.deepEqual(normalizeConfigPatch({ goal: '300' }), { value: { goal: 300 } })
  assert.deepEqual(normalizeConfigPatch({ title: ' Cagnotte ', subtitle: ' Merci ' }),
    { value: { title: 'Cagnotte', subtitle: 'Merci' } })
  assert.deepEqual(normalizeConfigPatch({ goal: '', subtitle: '' }), { value: { subtitle: '' } })
  assert.equal(normalizeConfigPatch({ goal: 0 }).error, 'Objectif invalide.')
  assert.equal(normalizeConfigPatch({ title: '   ' }).error, 'Titre requis.')
  assert.equal(normalizeConfigPatch({}).error, 'Rien à modifier.')
})

test('summarizeDonors : total exact au centime et nombre de dons', () => {
  const donors = [{ amount: 10 }, { amount: 1 }, { amount: 20.01 }, { amount: 50 }, { amount: 102 }, { amount: 52 }, { amount: 22 }, { amount: 6 }]
  assert.deepEqual(summarizeDonors(donors), { total: 263.01, count: 8 })
  assert.deepEqual(summarizeDonors([{ amount: 0.1 }, { amount: 0.2 }]), { total: 0.3, count: 2 })
  assert.deepEqual(summarizeDonors([]), { total: 0, count: 0 })
  assert.deepEqual(summarizeDonors(null), { total: 0, count: 0 })
})

test('progressPct : borné à 100, 0 sans objectif', () => {
  assert.equal(progressPct(263.01, 300), 88)
  assert.equal(progressPct(0, 300), 0)
  assert.equal(progressPct(450, 300), 100)
  assert.equal(progressPct(10, 0), 0)
})
