// src/components/staff/CagnotteTab.jsx
// Panel staff → Cagnotte : objectif et textes, dons (ajout / retrait), remise à zéro.
// Même source que le site (useCagnotteLive) : chaque modif apparaît partout en direct
// (accueil, /soutenir, autres onglets ouverts).
import { useState } from 'react'
import { useCagnotteLive } from '../../hooks/useCagnotteLive.js'
import { addDonor, deleteDonor, updateCagnotte, resetCagnotte } from '../../lib/supabase.js'
import { progressPct } from '../../lib/cagnotteRules.js'

const C = {
  card: '#0F1014', cardHi: '#13141A', border: 'rgba(255,255,255,0.05)', borderHi: 'rgba(191,164,106,0.26)',
  gold: '#BFA46A', goldSoft: 'rgba(191,164,106,0.10)',
  pos: '#6fae8b', posSoft: 'rgba(111,174,139,0.10)',
  neg: '#c98b86', negSoft: 'rgba(201,139,134,0.07)',
  text: '#E7E5DE', sub: '#9A9AA6', muted: '#6C6C78', dim: '#43434F',
}
const CINZEL = "'Cinzel', serif"
const euro = (n) => (Number(n) || 0).toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' €'
const dateFr = (iso) => new Date(iso).toLocaleString('fr-FR', { day: '2-digit', month: '2-digit', year: '2-digit', hour: '2-digit', minute: '2-digit' })

function downloadJson(filename, payload) {
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(link.href), 4000)
}

const card = (extra) => ({ background: C.card, border: `1px solid ${C.border}`, borderRadius: 14, padding: 20, ...extra })
const input = (extra) => ({ boxSizing: 'border-box', minWidth: 0, padding: '9px 12px', borderRadius: 9, border: `1px solid ${C.border}`, background: C.cardHi, color: C.text, fontSize: 13, fontFamily: 'inherit', outline: 'none', ...extra })
const button = (bg, bd, col, extra) => ({ padding: '9px 16px', borderRadius: 9, fontSize: 12.5, fontWeight: 700, cursor: 'pointer', background: bg, border: `1px solid ${bd}`, color: col, fontFamily: 'inherit', whiteSpace: 'nowrap', ...extra })
const label = { fontSize: 10.5, color: C.muted, textTransform: 'uppercase', letterSpacing: '.08em', marginBottom: 7 }

function Kpi({ title, value, sub, subColor }) {
  return (
    <div style={card({ padding: '16px 18px', minWidth: 0 })}>
      <div style={label}>{title}</div>
      <div style={{ fontFamily: CINZEL, fontSize: 24, fontWeight: 700, color: C.text, lineHeight: 1.1, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{value}</div>
      {sub && <div style={{ fontSize: 11.5, color: subColor || C.muted, marginTop: 8 }}>{sub}</div>}
    </div>
  )
}

function Title({ children, right }) {
  return <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, marginBottom: 14 }}><span style={{ fontSize: 14, fontWeight: 700, color: C.text }}>{children}</span>{right}</div>
}

function Live() {
  return <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 10.5, fontWeight: 700, color: C.pos, letterSpacing: '.04em' }}><span style={{ width: 6, height: 6, borderRadius: '50%', background: C.pos, animation: 'pulse 1.8s ease-in-out infinite' }} />LIVE · synchronisé avec le site</span>
}

export default function CagnotteTab() {
  const { data, error, setData } = useCagnotteLive({ admin: true })
  const [notice, setNotice] = useState(null)        // { ok, text }
  const [busy, setBusy] = useState(false)
  const [draft, setDraft] = useState(null)          // réglages en cours d'édition
  const [don, setDon] = useState({ name: '', amount: '', message: '' })
  const [armed, setArmed] = useState(null)          // id du don à confirmer avant retrait
  const [resetStep, setResetStep] = useState(false)

  if (!data) {
    return <div style={card({ padding: 40, textAlign: 'center', color: error ? C.neg : C.muted, fontSize: 13.5 })}>{error || 'Chargement de la cagnotte…'}</div>
  }

  const { title, subtitle, goal, total, count, donors, canReset } = data
  const pct = progressPct(total, goal)
  const stripeCount = donors.filter(d => d.stripe).length
  const cfg = draft || { title, subtitle, goal: String(goal) }
  const cfgChanged = draft && (draft.title !== title || draft.subtitle !== subtitle || Number(String(draft.goal).replace(',', '.')) !== goal)

  const run = async (call, okText) => {
    setBusy(true); setNotice(null)
    const r = await call()
    setBusy(false)
    if (r?.error) { setNotice({ ok: false, text: r.error }); return null }
    if (r?.data) setData(r.data)
    if (okText) setNotice({ ok: true, text: typeof okText === 'function' ? okText(r.data) : okText })
    return r?.data || null
  }

  const saveConfig = async () => {
    const patch = {}
    if (draft.title !== title) patch.title = draft.title
    if (draft.subtitle !== subtitle) patch.subtitle = draft.subtitle
    if (Number(String(draft.goal).replace(',', '.')) !== goal) patch.goal = draft.goal
    if (await run(() => updateCagnotte(patch), 'Réglages enregistrés, visibles sur le site.')) setDraft(null)
  }

  const addManual = async () => {
    if (await run(() => addDonor(don.name, don.amount, don.message), 'Don ajouté à la cagnotte.')) setDon({ name: '', amount: '', message: '' })
  }

  const remove = async (id) => {
    setArmed(null)
    await run(() => deleteDonor(id), 'Don retiré de la cagnotte.')
  }

  const reset = async () => {
    // Sauvegarde téléchargée AVANT la remise à zéro, dans le geste du clic.
    const day = new Date().toISOString().slice(0, 10)
    downloadJson(`cagnotte-avant-remise-a-zero-${day}.json`, { exporte_le: new Date().toISOString(), reglages: { title, subtitle, goal }, total, dons: donors })
    setResetStep(false)
    const after = await run(resetCagnotte, (d) => `Cagnotte remise à zéro : ${d.removedSummary.count} don(s) retiré(s), ${euro(d.removedSummary.total)}. Sauvegarde téléchargée.`)
    if (after && after.removedSummary.count !== count) {
      downloadJson(`cagnotte-dons-retires-${day}.json`, { exporte_le: new Date().toISOString(), dons: after.removed })
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4,1fr)', gap: 14 }}>
        <Kpi title="Collecté" value={euro(total)} sub={`${pct}% de l'objectif`} subColor={pct >= 100 ? C.pos : C.gold} />
        <Kpi title="Objectif" value={euro(goal)} sub={total >= goal ? 'Atteint' : `Reste ${euro(goal - total)}`} />
        <Kpi title="Dons" value={String(count)} sub={`${stripeCount} Stripe · ${count - stripeCount} manuel(s)`} />
        <Kpi title="Affiché sur le site" value={title} sub={subtitle || 'Sans sous-titre'} />
      </div>

      {notice && (
        <div style={{ padding: '11px 14px', borderRadius: 10, fontSize: 13, fontWeight: 600, color: notice.ok ? C.pos : C.neg, background: notice.ok ? C.posSoft : C.negSoft, border: `1px solid ${notice.ok ? C.pos : C.neg}40` }}>{notice.text}</div>
      )}

      <div style={card()}>
        <Title right={<Live />}>Progression</Title>
        <div style={{ height: 12, borderRadius: 99, background: 'rgba(255,255,255,0.06)', overflow: 'hidden' }}>
          <div style={{ width: `${pct}%`, height: '100%', borderRadius: 99, background: `linear-gradient(90deg, ${C.gold}, #f5b50a)`, transition: 'width .6s ease' }} />
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 8, fontSize: 12, color: C.sub }}>
          <span>{euro(total)} collectés</span><span>objectif {euro(goal)}</span>
        </div>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 16, alignItems: 'start' }}>
        <div style={card()}>
          <Title>Réglages de la cagnotte</Title>
          <div style={label}>Titre</div>
          <input value={cfg.title} onChange={e => setDraft({ ...cfg, title: e.target.value })} maxLength={60} style={input({ width: '100%', marginBottom: 12 })} />
          <div style={label}>Sous-titre</div>
          <input value={cfg.subtitle} onChange={e => setDraft({ ...cfg, subtitle: e.target.value })} maxLength={160} style={input({ width: '100%', marginBottom: 12 })} />
          <div style={label}>Objectif (€)</div>
          <div style={{ display: 'flex', gap: 8 }}>
            <input value={cfg.goal} onChange={e => setDraft({ ...cfg, goal: e.target.value })} inputMode="decimal" style={input({ width: 120 })} />
            <button onClick={saveConfig} disabled={busy || !cfgChanged} style={button(C.goldSoft, C.borderHi, C.gold, { opacity: busy || !cfgChanged ? 0.5 : 1 })}>Enregistrer</button>
            {draft && <button onClick={() => setDraft(null)} disabled={busy} style={button('transparent', C.border, C.muted)}>Annuler</button>}
          </div>
        </div>

        <div style={card()}>
          <Title>Ajouter un don manuel</Title>
          <div style={{ fontSize: 12, color: C.muted, marginBottom: 12, lineHeight: 1.5 }}>Pour un don reçu hors du site (espèces, virement…). Les dons Stripe s'ajoutent tout seuls.</div>
          <div style={{ display: 'flex', gap: 8, marginBottom: 8 }}>
            <input value={don.name} onChange={e => setDon({ ...don, name: e.target.value })} placeholder="Nom" maxLength={40} style={input({ flex: 1 })} />
            <input value={don.amount} onChange={e => setDon({ ...don, amount: e.target.value })} placeholder="€" inputMode="decimal" style={input({ width: 80 })} />
          </div>
          <div style={{ display: 'flex', gap: 8 }}>
            <input value={don.message} onChange={e => setDon({ ...don, message: e.target.value })} placeholder="Message (optionnel)" maxLength={200} style={input({ flex: 1 })} onKeyDown={e => e.key === 'Enter' && addManual()} />
            <button onClick={addManual} disabled={busy} style={button(C.goldSoft, C.borderHi, C.gold, { opacity: busy ? 0.5 : 1 })}>+ Ajouter</button>
          </div>
        </div>
      </div>

      <div style={card()}>
        <Title right={<span style={{ fontSize: 12, color: C.muted }}>{count} don(s)</span>}>Dons</Title>
        {!donors.length && <div style={{ padding: '22px 12px', textAlign: 'center', fontSize: 13, color: C.muted, background: C.cardHi, borderRadius: 10 }}>Aucun don pour l'instant : la cagnotte affiche 0 € sur le site.</div>}
        <div style={{ display: 'flex', flexDirection: 'column' }}>
          {donors.map(d => (
            <div key={d.id} style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '10px 0', borderBottom: `1px solid ${C.border}` }}>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <strong style={{ fontSize: 13.5, color: C.text }}>{d.name}</strong>
                  <span style={{ fontSize: 10, fontWeight: 800, letterSpacing: '.06em', borderRadius: 999, padding: '2px 8px', color: d.stripe ? C.pos : C.gold, background: d.stripe ? C.posSoft : C.goldSoft }}>{d.stripe ? 'STRIPE' : 'MANUEL'}</span>
                  <span style={{ fontSize: 11, color: C.dim }}>{dateFr(d.created_at)}</span>
                </div>
                {d.message && <div style={{ fontSize: 12, color: C.sub, marginTop: 3, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{d.message}</div>}
              </div>
              <span style={{ fontSize: 13.5, fontWeight: 700, color: C.text, flexShrink: 0 }}>{euro(d.amount)}</span>
              {armed === d.id ? (
                <span style={{ display: 'flex', gap: 6, flexShrink: 0, alignItems: 'center' }}>
                  {d.stripe && <span style={{ fontSize: 11, color: C.neg }}>Le paiement Stripe ne sera pas remboursé.</span>}
                  <button onClick={() => remove(d.id)} disabled={busy} style={button(C.negSoft, `${C.neg}55`, C.neg, { padding: '6px 12px' })}>Retirer</button>
                  <button onClick={() => setArmed(null)} style={button('transparent', C.border, C.muted, { padding: '6px 12px' })}>Annuler</button>
                </span>
              ) : (
                <button onClick={() => setArmed(d.id)} disabled={busy} title="Retirer ce don" style={button('transparent', C.border, C.muted, { padding: '6px 10px', flexShrink: 0 })}>✕</button>
              )}
            </div>
          ))}
        </div>
      </div>

      <div style={card({ border: `1px solid ${C.neg}30` })}>
        <Title>Remise à zéro</Title>
        <div style={{ fontSize: 12.5, color: C.sub, lineHeight: 1.6, marginBottom: 14 }}>
          Retire tous les dons : la cagnotte repart de 0 € partout sur le site. L'objectif et les textes ne changent pas.
          Une sauvegarde JSON des dons est téléchargée juste avant.
        </div>
        {!canReset ? (
          <div style={{ fontSize: 12.5, color: C.muted }}>Réservé aux admins (Al Freydiss, Brams, Berat).</div>
        ) : !resetStep ? (
          <button onClick={() => setResetStep(true)} disabled={busy || !count} style={button(C.negSoft, `${C.neg}55`, C.neg, { opacity: busy || !count ? 0.5 : 1 })}>{count ? 'Remettre à zéro' : 'Déjà à zéro'}</button>
        ) : (
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span style={{ fontSize: 13, fontWeight: 700, color: C.neg }}>Retirer les {count} don(s), soit {euro(total)} ?</span>
            <button onClick={reset} disabled={busy} style={button(C.neg, C.neg, '#0b0c0e')}>Oui, remettre à zéro</button>
            <button onClick={() => setResetStep(false)} disabled={busy} style={button('transparent', C.border, C.muted)}>Annuler</button>
          </div>
        )}
      </div>
    </div>
  )
}
