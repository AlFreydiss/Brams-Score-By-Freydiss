// Cagnotte en direct, partagée par tous les affichages (accueil, /soutenir, panel staff) :
// recharge toutes les `intervalMs` tant que l'onglet est visible, au retour de focus
// et dès qu'une modif staff est faite (même onglet ou autre onglet, cf. cagnotteSync).
// Si une lecture échoue, on GARDE les dernières données (jamais de faux « 0 € »).
import { useCallback, useEffect, useRef, useState } from 'react'
import { fetchCagnotte, fetchCagnotteAdmin } from '../lib/supabase.js'
import { onCagnotteChanged } from '../lib/cagnotteSync.js'

export function useCagnotteLive({ withAvatars = false, admin = false, intervalMs = 12000 } = {}) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const alive = useRef(true)

  const reload = useCallback(async () => {
    if (admin) {
      const r = await fetchCagnotteAdmin()
      if (!alive.current) return null
      if (r?.data) { setData(r.data); setError(null) } else if (r?.error) setError(r.error)
      return r?.data || null
    }
    const d = await fetchCagnotte({ withAvatars })
    if (alive.current && d) setData(d)
    return d
  }, [admin, withAvatars])

  useEffect(() => {
    alive.current = true
    reload()
    const tick = () => { if (!document.hidden) reload() }
    const id = setInterval(tick, intervalMs)
    window.addEventListener('focus', tick)
    document.addEventListener('visibilitychange', tick)
    const off = onCagnotteChanged(() => reload())
    return () => {
      alive.current = false
      clearInterval(id)
      window.removeEventListener('focus', tick)
      document.removeEventListener('visibilitychange', tick)
      off()
    }
  }, [reload, intervalMs])

  return { data, error, reload, setData }
}
