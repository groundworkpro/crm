import { ref, watch, onBeforeUnmount } from 'vue'

// Which lead the rep has on screen (a lead modal over any page) and which leads they
// opened lately, so Ask AI can open over a lead modal on that lead and tell the model
// "open now" vs "looked at earlier" (Lance, 2026-12-08). Recent is kept per browser.
const KEY = 'crm-recent-leads'
export const MAX_RECENT = 8

export function pushRecent(list, name, now = Date.now()) {
  if (!name) return list
  return [{ name, at: now }, ...(list || []).filter((r) => r?.name && r.name !== name)].slice(0, MAX_RECENT)
}

function load() {
  try {
    const v = JSON.parse(globalThis.localStorage?.getItem(KEY) || '[]')
    return Array.isArray(v) ? v : []
  } catch {
    return []
  }
}

// Open lead modals, newest last (a modal can open over another).
export const modalLeads = ref([])
export const recentLeads = ref(load())

export function noteOpened(name) {
  recentLeads.value = pushRecent(recentLeads.value, name)
  try {
    globalThis.localStorage?.setItem(KEY, JSON.stringify(recentLeads.value))
  } catch {
    // Storage full or blocked: recent stays in memory only.
  }
}

// Call from a lead modal's setup: `source` returns the lead name while the modal shows it, else ''.
export function trackLeadModal(source) {
  let mine = ''
  const release = () => {
    if (mine) modalLeads.value = modalLeads.value.filter((n) => n !== mine)
    mine = ''
  }
  watch(
    source,
    (name) => {
      if (name === mine) return
      release()
      if (!name) return
      mine = name
      modalLeads.value = [...modalLeads.value, name]
      noteOpened(name)
    },
    { immediate: true },
  )
  onBeforeUnmount(release)
}
