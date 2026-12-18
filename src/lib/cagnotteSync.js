// Synchronisation de la cagnotte entre composants (même onglet) et entre onglets
// (BroadcastChannel) : après une modif staff, tous les affichages se rechargent.
const EVENT = 'cagnotte:changed'
let channel

function getChannel() {
  if (channel !== undefined) return channel
  channel = null
  try {
    if (typeof BroadcastChannel !== 'undefined') channel = new BroadcastChannel('brams-cagnotte')
  } catch { channel = null }
  return channel
}

export function notifyCagnotteChanged() {
  if (typeof window === 'undefined') return
  window.dispatchEvent(new Event(EVENT))
  try { getChannel()?.postMessage('changed') } catch { /* onglet fermé */ }
}

export function onCagnotteChanged(callback) {
  if (typeof window === 'undefined') return () => {}
  const handler = () => callback()
  window.addEventListener(EVENT, handler)
  const ch = getChannel()
  ch?.addEventListener('message', handler)
  return () => {
    window.removeEventListener(EVENT, handler)
    ch?.removeEventListener('message', handler)
  }
}
