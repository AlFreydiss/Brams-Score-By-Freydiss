// Règles communes de la cagnotte, partagées par l'API (api/bot-tools.js) et le site :
// validation des saisies staff et calcul du total. Module pur, sans import.

export const CAGNOTTE_LIMITS = {
  name: 40,
  message: 200,
  title: 60,
  subtitle: 160,
  maxAmount: 100000,
  maxGoal: 1000000,
}

// « 12,5 », « 12.50 », 12.5 → 12.5 (arrondi au centime) ; NaN si illisible.
export function parseEuros(value) {
  const n = typeof value === 'number'
    ? value
    : parseFloat(String(value ?? '').replace(/\s/g, '').replace(',', '.'))
  return Number.isFinite(n) ? Math.round(n * 100) / 100 : NaN
}

export function normalizeDonorInput(input = {}) {
  const name = String(input.name ?? '').trim().slice(0, CAGNOTTE_LIMITS.name)
  const amount = parseEuros(input.amount)
  const message = String(input.message ?? '').trim().slice(0, CAGNOTTE_LIMITS.message)
  if (!name) return { error: 'Nom requis.' }
  if (!(amount > 0) || amount > CAGNOTTE_LIMITS.maxAmount) return { error: 'Montant invalide.' }
  return { value: { name, amount, message: message || null } }
}

export function normalizeConfigPatch(input = {}) {
  const patch = {}
  if (input.goal !== undefined && input.goal !== '') {
    const goal = parseEuros(input.goal)
    if (!(goal > 0) || goal > CAGNOTTE_LIMITS.maxGoal) return { error: 'Objectif invalide.' }
    patch.goal = goal
  }
  if (input.title !== undefined) {
    const title = String(input.title ?? '').trim().slice(0, CAGNOTTE_LIMITS.title)
    if (!title) return { error: 'Titre requis.' }
    patch.title = title
  }
  if (input.subtitle !== undefined) {
    patch.subtitle = String(input.subtitle ?? '').trim().slice(0, CAGNOTTE_LIMITS.subtitle)
  }
  if (!Object.keys(patch).length) return { error: 'Rien à modifier.' }
  return { value: patch }
}

// Total au centime près (évite 0.1 + 0.2 = 0.30000000000000004).
export function summarizeDonors(donors) {
  const list = Array.isArray(donors) ? donors : []
  const cents = list.reduce((sum, d) => sum + Math.round((Number(d?.amount) || 0) * 100), 0)
  return { total: cents / 100, count: list.length }
}

export function progressPct(total, goal) {
  return goal > 0 ? Math.min(100, Math.round((total / goal) * 100)) : 0
}
