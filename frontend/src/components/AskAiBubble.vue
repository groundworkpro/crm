<template>
  <!-- Ask AI (mockup 1B): a bubble on every page that opens a chat with the
       property pricer. On a lead page it uses that lead; elsewhere the rep picks one.
       The pricing itself runs on agentbox (crm/api/ai_pricer.py explains why). -->
  <!-- Draggable (the bubble or the chat header) and minimizable to a small dot;
       where it sits and whether it is minimized are kept per browser. The chat
       opens on whichever side of the bubble has room. -->
  <div
    v-if="enabled"
    class="fixed z-40 flex gap-3"
    :class="[place.below ? 'flex-col-reverse' : 'flex-col', place.left ? 'items-start' : 'items-end']"
    :style="anchor"
  >
    <div
      v-if="open"
      ref="panel"
      class="flex w-[400px] max-w-[calc(100vw-2.5rem)] flex-col overflow-hidden rounded-xl border bg-surface-white shadow-2xl"
      :style="{ height: place.height + 'px' }"
    >
      <div
        class="flex cursor-move touch-none select-none items-center gap-2 border-b px-3 py-2.5"
        :title="__('Drag to move')"
        @pointerdown="startDrag"
      >
        <FeatherIcon name="zap" class="h-4 w-4 text-ink-gray-7" />
        <div class="text-base font-semibold text-ink-gray-9">{{ __('Ask AI') }}</div>
        <span
          class="ml-1 rounded px-1.5 py-0.5 text-xs"
          :class="online ? 'bg-surface-green-2 text-ink-green-7' : 'bg-surface-gray-2 text-ink-gray-6'"
        >
          {{ online ? __('AI online') : __('AI offline') }}
        </span>
        <Button variant="ghost" class="ml-auto" :title="__('New chat')" @click="reset">
          <template #icon><FeatherIcon name="refresh-cw" class="h-3.5 w-3.5" /></template>
        </Button>
        <Button variant="ghost" :title="__('Close')" @click="open = false">
          <template #icon><FeatherIcon name="x" class="h-4 w-4" /></template>
        </Button>
      </div>

      <div class="flex items-center gap-2 border-b bg-surface-gray-1 px-3 py-2 text-sm">
        <template v-if="lead">
          <FeatherIcon name="home" class="h-3.5 w-3.5 shrink-0 text-ink-gray-5" />
          <!-- A seller with more than one house: pick which one to price (the lead or an additional property). -->
          <select
            v-if="lead.houses?.length > 1"
            class="min-w-0 flex-1 truncate rounded border-none bg-transparent py-0 pl-0 pr-6 text-sm text-ink-gray-8 focus:ring-0"
            :value="lead.name"
            :title="__('This seller has {0} houses: pick the one to price', [lead.houses.length])"
            :disabled="busy"
            @change="(e) => pickLead(e.target.value)"
          >
            <option v-for="(h, i) in lead.houses" :key="h.name" :value="h.name">
              {{ h.address || h.name }} · {{ h.kind === 'lead' ? __('lead') : __('property {0}', [i + (lead.houses[0].kind === 'lead' ? 0 : 1)]) }}
            </option>
          </select>
          <span v-else class="truncate text-ink-gray-8" :title="lead.address">{{ lead.address || lead.name }}</span>
          <button class="ml-auto shrink-0 text-ink-gray-5 hover:text-ink-gray-8" @click="clearLead">
            {{ __('Change') }}
          </button>
        </template>
        <div v-else class="relative w-full">
          <TextInput
            v-model="search"
            :placeholder="__('Which house? Type part of the address…')"
            class="w-full"
            @update:modelValue="findLeads"
          />
          <div v-if="matches.length" class="absolute left-0 right-0 top-full z-10 mt-1 rounded-lg border bg-surface-white py-1 shadow-lg">
            <button
              v-for="m in matches"
              :key="m.name"
              class="block w-full truncate px-3 py-1.5 text-left text-sm hover:bg-surface-gray-2"
              @click="pickLead(m.name)"
            >
              {{ m.property_address || m.lead_name || m.name }}
              <span class="text-ink-gray-5">· {{ m.lead_name || (m.name.startsWith('PROP-') ? __('property') : m.name) }}</span>
            </button>
          </div>
        </div>
      </div>

      <div ref="scroller" class="flex-1 space-y-3 overflow-y-auto px-3 py-3">
        <div v-if="loadingHistory && !messages.length" class="flex items-center justify-center gap-2 pt-6 text-sm text-ink-gray-5">
          <LoadingIndicator class="h-4 w-4" />
          {{ __('Loading your last chat…') }}
        </div>
        <div v-else-if="!messages.length && mode.key === 'price'" class="pt-6 text-center text-sm text-ink-gray-5">
          <p v-if="lead">{{ __('Price this house: comps, after-repair value and offers in about a minute.') }}</p>
          <p v-else>{{ __('Pick a lead to price it.') }}</p>
          <Button v-if="lead" class="mt-3" variant="solid" :loading="busy" @click="price">
            {{ __('Price this house') }}
          </Button>
        </div>
        <div v-else-if="!messages.length" class="pt-6 text-center text-sm text-ink-gray-5">
          <p>{{ lead ? mode.intro : __('Pick a lead first.') }}</p>
          <div v-if="lead" class="mt-3 flex flex-col items-center gap-2">
            <Button v-for="q in mode.starters" :key="q" :disabled="busy" @click="run(mode.key, q)">{{ q }}</Button>
          </div>
        </div>

        <template v-for="(m, i) in messages" :key="i">
          <div v-if="m.role === 'user'" class="ml-10 rounded-lg bg-surface-gray-2 px-3 py-2 text-base text-ink-gray-9">
            <div v-if="modeLabel(m.kind)" class="text-xs text-ink-gray-5">{{ modeLabel(m.kind) }}</div>
            {{ m.text }}
          </div>
          <div v-else-if="m.pending" class="flex items-center gap-2 text-sm text-ink-gray-5">
            <LoadingIndicator class="h-4 w-4" />
            {{ m.text }}
          </div>
          <div v-else-if="m.error" class="rounded-lg bg-surface-red-1 px-3 py-2 text-sm text-ink-red-4">{{ m.text }}</div>
          <div v-else-if="m.result" class="rounded-lg border px-3 py-3 text-base text-ink-gray-8">
            <div class="text-xs uppercase tracking-wide text-ink-gray-5">{{ __('After-repair value') }}</div>
            <div class="mt-0.5 flex items-baseline gap-2">
              <span class="text-2xl font-semibold text-ink-gray-9">{{ money(m.result.arv) }}</span>
              <span class="text-sm text-ink-gray-5">{{ money(m.result.arv_low) }} – {{ money(m.result.arv_high) }}</span>
              <span class="ml-auto rounded px-1.5 py-0.5 text-xs" :class="confClass(m.result.confidence)">
                {{ confLabel(m.result.confidence) }}
              </span>
            </div>
            <p v-if="m.result.subject_note" class="mt-2 text-sm text-ink-gray-6">{{ m.result.subject_note }}</p>

            <div v-if="m.result.comps_used?.length" class="mt-3">
              <div class="mb-1 text-xs text-ink-gray-5">{{ __('Comps used') }}</div>
              <div v-for="c in m.result.comps_used" :key="c.address" class="border-t py-1.5 text-sm">
                <div class="flex gap-2">
                  <span class="truncate text-ink-gray-8">{{ c.address }}</span>
                  <span class="ml-auto shrink-0 font-medium text-ink-gray-9">{{ money(c.price) }}</span>
                </div>
                <div class="text-ink-gray-5">{{ c.why }}</div>
              </div>
            </div>

            <div v-if="m.result.offers" class="mt-3 grid grid-cols-2 gap-2 text-sm">
              <div
                v-for="o in offerRows(m.result.offers)"
                :key="o.key"
                class="rounded-md border px-2 py-1.5"
                :class="o.recommended ? 'border-outline-gray-4 bg-surface-gray-1' : ''"
              >
                <div class="text-ink-gray-5">{{ o.label }}<span v-if="o.recommended"> · {{ __('use this') }}</span></div>
                <div class="font-semibold text-ink-gray-9">{{ money(o.value) }}</div>
              </div>
              <div class="col-span-2 text-xs text-ink-gray-5">
                {{ __('Repairs {0} ({1} tier), fee {2}', [money(m.result.offers.repairs), tierLabel(m.result.repair_tier), money(m.result.offers.fee)]) }}
              </div>
            </div>
            <LowConfidenceWhy
              v-if="m.result.confidence === 'low' && m.result.low_why?.length"
              :why="m.result.low_why"
              :subject="m.result.subject"
              :busy="busy"
              @rerun="(facts) => run('price', '', facts)"
            />
            <p v-else-if="m.result.would_change_it" class="mt-2 text-xs text-ink-gray-5">
              {{ __('Would change it:') }} {{ m.result.would_change_it }}
            </p>

            <div class="mt-3 flex flex-wrap gap-2">
              <SaveArvButton
                v-if="lead?.kind !== 'property'"
                :lead="lead?.name"
                :arv="m.result.arv"
                :arv-low="m.result.arv_low"
                :arv-high="m.result.arv_high"
                :offer="m.result.offers?.offer"
              />
              <PricerCompsLink :lead="lead?.name" :job="m.job" />
              <button
                v-if="m.job"
                class="inline-flex h-7 items-center gap-1.5 rounded bg-surface-gray-2 px-2 text-base text-ink-gray-8 hover:bg-surface-gray-3 disabled:opacity-60"
                :disabled="m.commenting || m.commented"
                @click="saveComment(m)"
              >
                <FeatherIcon :name="m.commented ? 'check' : 'message-square'" class="h-3.5 w-3.5" />
                {{ m.commented ? __('Saved as comment') : m.commenting ? __('Saving…') : __('Save as comment') }}
              </button>
              <button
                class="inline-flex h-7 items-center gap-1.5 rounded bg-surface-gray-2 px-2 text-base text-ink-gray-8 hover:bg-surface-gray-3"
                @click="feedbackFor = m.result"
              >
                <FeatherIcon name="thumbs-down" class="h-3.5 w-3.5" />
                {{ __('Disagree?') }}
              </button>
            </div>
          </div>
          <div v-else class="rounded-lg border px-3 py-2 text-base text-ink-gray-8">
            <div class="whitespace-pre-wrap">{{ m.text }}</div>
            <button
              v-if="m.job"
              class="mt-2 inline-flex items-center gap-1 text-sm text-ink-gray-5 hover:text-ink-gray-8 disabled:opacity-60"
              :disabled="m.commenting || m.commented"
              @click="saveComment(m)"
            >
              <FeatherIcon :name="m.commented ? 'check' : 'message-square'" class="h-3 w-3" />
              {{ m.commented ? __('Saved as comment') : m.commenting ? __('Saving…') : __('Save as comment') }}
            </button>
          </div>
        </template>
      </div>

      <!-- One composer box: the text grows with what is typed (up to ~5 lines),
           no resize handle, and the send button sits inside it. -->
      <form class="border-t px-3 py-2.5" @submit.prevent="send">
        <!-- What the AI is for in this chat: pricing (comps, the 13 steps) or the lead modes, which answer
             from the lead's record (fields, notes, texts, calls, tasks) — ai_pricer.MODES. -->
        <div class="mb-2 flex gap-1" role="radiogroup" :aria-label="__('Mode')">
          <button
            v-for="(m, i) in MODES"
            :key="m.key"
            type="button"
            role="radio"
            :aria-checked="mode.key === m.key"
            class="h-7 rounded px-2 text-sm"
            :class="mode.key === m.key ? 'bg-surface-gray-7 text-ink-white' : 'bg-surface-gray-2 text-ink-gray-7 hover:bg-surface-gray-3'"
            :title="`${m.intro} (${ALT}${i + 1})`"
            @click="setMode(m.key)"
          >
            {{ m.label }}
          </button>
        </div>
        <div
          class="flex items-end gap-1 rounded-lg border border-outline-gray-2 bg-surface-white py-1 pl-3 pr-1 focus-within:border-outline-gray-4"
          :class="!lead || busy ? 'opacity-60' : ''"
        >
          <textarea
            ref="input"
            v-model="draft"
            rows="1"
            class="max-h-[120px] min-w-0 flex-1 resize-none border-none bg-transparent px-0 py-1 text-base leading-5 text-ink-gray-9 placeholder:text-ink-gray-4 focus:outline-none focus:ring-0"
            :disabled="!lead || busy"
            :placeholder="lead ? mode.placeholder : __('Pick a lead first')"
            :title="lead ? mode.hint : ''"
            @input="grow"
            @keydown.enter.exact.prevent="send"
          />
          <Button variant="solid" type="submit" :disabled="!lead || busy || !draft.trim()" :title="__('Send')">
            <template #icon><FeatherIcon name="send" class="h-3.5 w-3.5" /></template>
          </Button>
        </div>
      </form>
    </div>

    <button
      v-if="mini"
      ref="bubble"
      class="flex h-9 w-9 cursor-move touch-none select-none items-center justify-center rounded-full bg-surface-gray-7 text-ink-white opacity-70 shadow-lg hover:opacity-100"
      :title="__('Show Ask AI (drag to move) · {0}', [OPEN_KEY])"
      @pointerdown="startDrag"
      @click="!wasDrag() && setMini(false)"
    >
      <FeatherIcon name="zap" class="h-4 w-4" />
    </button>
    <div
      v-else
      ref="bubble"
      class="group flex h-12 cursor-move touch-none select-none items-center rounded-full bg-surface-gray-7 text-base font-medium text-ink-white shadow-xl"
      @pointerdown="startDrag"
    >
      <button
        class="flex h-full items-center gap-2 rounded-l-full pl-4 pr-3 hover:bg-surface-gray-6"
        :title="__('Ask AI (drag to move) · {0}', [OPEN_KEY])"
        @click="!wasDrag() && toggle()"
      >
        <FeatherIcon :name="open ? (place.below ? 'chevron-up' : 'chevron-down') : 'zap'" class="h-4 w-4" />
        {{ __('Ask AI') }}
      </button>
      <button
        class="flex h-full items-center rounded-r-full border-l border-white/20 pl-2 pr-3 hover:bg-surface-gray-6"
        :title="__('Minimize')"
        @click="!wasDrag() && setMini(true)"
      >
        <FeatherIcon name="minus" class="h-4 w-4" />
      </button>
    </div>

    <ArvFeedbackModal
      v-if="feedbackFor"
      :model-value="!!feedbackFor"
      :arv="feedbackFor.arv"
      :lead="lead?.name"
      :address="lead?.address"
      :details="feedbackDetails(feedbackFor)"
      @update:modelValue="(v) => !v && (feedbackFor = null)"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch, nextTick, onBeforeUnmount } from 'vue'
import { useRoute } from 'vue-router'
import { Button, FeatherIcon, LoadingIndicator, TextInput, call, toast, getCachedResource } from 'frappe-ui'
import SaveArvButton from '@/components/SaveArvButton.vue'
import PricerCompsLink from '@/components/PricerCompsLink.vue'
import LowConfidenceWhy from '@/components/LowConfidenceWhy.vue'
import ArvFeedbackModal from '@/components/Modals/ArvFeedbackModal.vue'
import { useKeyboardShortcuts } from '@/composables/useKeyboardShortcuts'

const route = useRoute()
const enabled = ref(false)
const online = ref(false)
const open = ref(false)
const lead = ref(null)
const search = ref('')
const matches = ref([])
const messages = ref([])
const draft = ref('')
const busy = ref(false)
const feedbackFor = ref(null)
const loadingHistory = ref(false)
const scroller = ref(null)
const input = ref(null)
// The modes (Lance, 2026-12-08: "more modes than just pricing"). Pricing questions go as `ask`; the rest as their own
// kind, answered by the worker from the lead's record (crm/api/ai_pricer.py MODES, _lead_brief).
const MODES = [
  { key: 'price', label: __('Pricing'), placeholder: __('Ask about this house…'), hint: __('e.g. what if it needs a full rehab?'),
    intro: __('Comps, after-repair value and offers.') },
  { key: 'lead', label: __('Lead'), placeholder: __('Ask about this lead…'), hint: __('e.g. what did the seller say about timing?'),
    intro: __('Where this lead stands, from its notes, texts, calls and tasks.'),
    starters: [__('Where does this lead stand, and what should I do next?'), __('What is the seller\'s motivation and timeline?')] },
  { key: 'write', label: __('Write'), placeholder: __('What should it say?'), hint: __('e.g. follow-up text after no answer'),
    intro: __('Draft a text or email to the seller from what we know.'),
    starters: [__('Draft a follow-up text to the seller'), __('Draft an email with our offer')] },
  { key: 'call', label: __('Call prep'), placeholder: __('What do you want to cover?'), hint: __('e.g. how do I bring up price?'),
    intro: __('Get ready for the next call: what we know, what to ask, how to handle pushback.'),
    starters: [__('Prep me for my next call with this seller'), __('How should I handle it if they say the offer is too low?')] },
]
const MODE_KEY = 'crm-ask-ai-mode'
const mode = ref(MODES.find((m) => m.key === localStorage.getItem(MODE_KEY)) || MODES[0])
function setMode(key) {
  mode.value = MODES.find((m) => m.key === key) || MODES[0]
  localStorage.setItem(MODE_KEY, mode.value.key)
}

// Keyboard: Cmd/Ctrl+J opens Ask AI with the cursor in the box (again: closes it); Alt/Option+1–4 picks the mode
// while it is open; Esc closes it from inside. All work while typing and over a modal (the lead modal).
const MAC = /Mac|iP(hone|ad)/.test(navigator.platform)
const OPEN_KEY = MAC ? '⌘J' : 'Ctrl+J'
const ALT = MAC ? '⌥' : 'Alt+'
const panel = ref(null)
function openByKey() {
  if (open.value) return (open.value = false)
  if (mini.value) setMini(false)
  toggle()
  nextTick(() => input.value?.focus())
}
useKeyboardShortcuts({
  active: () => enabled.value,
  ignoreTyping: false,
  skipWhenDialogOpen: false,
  shortcuts: [
    { match: (e) => (e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'j', action: openByKey },
    {
      // e.code, not e.key: on a Mac Option+1 types "¡".
      match: (e) => open.value && e.altKey && !e.metaKey && !e.ctrlKey && /^Digit[1-9]$/.test(e.code) && +e.code.slice(5) <= MODES.length,
      action: (e) => {
        setMode(MODES[+e.code.slice(5) - 1].key)
        nextTick(() => input.value?.focus())
      },
    },
    {
      match: (e) => open.value && e.key === 'Escape' && panel.value?.contains(document.activeElement),
      action: () => (open.value = false),
      stopPropagation: true,
    },
  ],
})
const modeLabel = (kind) => (kind && kind !== 'price' && kind !== 'ask' && MODES.find((m) => m.key === kind)?.label) || ''
// Groups this conversation's rows in the server-side transcript (CRM AI Chat Message).
const newChatId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, '0')).join('')
let chatId = newChatId()

// ---- Position, drag and minimize (kept in localStorage, per browser) ----
const POS_KEY = 'crm-ask-ai-pos'
const MINI_KEY = 'crm-ask-ai-mini'
const EDGE = 8
const bubble = ref(null)
const mini = ref(localStorage.getItem(MINI_KEY) === '1')
const pos = reactive({ right: 20, bottom: 20 })
try {
  const p = JSON.parse(localStorage.getItem(POS_KEY) || 'null')
  if (p && Number.isFinite(p.right) && Number.isFinite(p.bottom)) Object.assign(pos, p)
} catch {}
const view = reactive({ w: window.innerWidth, h: window.innerHeight })

// Which side of the bubble the chat opens on, and how tall it can be there.
const bubbleW = ref(132)
const place = computed(() => {
  const bh = mini.value ? 36 : 48
  const above = view.h - pos.bottom - bh - 12 - EDGE
  const below = pos.bottom - 12 - EDGE
  const want = Math.min(640, view.h - 112)
  const isBelow = above < want && below > above
  return {
    below: isBelow,
    left: view.w - pos.right < 400 + EDGE,
    height: Math.max(260, Math.min(want, isBelow ? below : above)),
  }
})

// Pin the corner nearest the bubble, so the chat grows away from it and the
// bubble itself never moves when the chat opens.
const anchor = computed(() => {
  const bh = mini.value ? 36 : 48
  return {
    ...(place.value.below ? { top: view.h - pos.bottom - bh + 'px' } : { bottom: pos.bottom + 'px' }),
    ...(place.value.left ? { left: view.w - pos.right - bubbleW.value + 'px' } : { right: pos.right + 'px' }),
  }
})

function clampPos() {
  const el = bubble.value
  const w = el?.offsetWidth || 120
  if (el) bubbleW.value = w
  const h = el?.offsetHeight || 48
  pos.right = Math.min(Math.max(pos.right, EDGE), Math.max(EDGE, view.w - w - EDGE))
  pos.bottom = Math.min(Math.max(pos.bottom, EDGE), Math.max(EDGE, view.h - h - EDGE))
}

let drag = null
let dragged = false
// A click that ends a drag must not also open/minimize.
const wasDrag = () => {
  const d = dragged
  dragged = false
  return d
}
function startDrag(e) {
  if (e.button !== 0) return
  if (!bubble.value?.contains(e.target) && e.target.closest('button')) return // header's own buttons
  drag = { x: e.clientX, y: e.clientY, right: pos.right, bottom: pos.bottom, moved: false }
  dragged = false
  window.addEventListener('pointermove', onDrag)
  window.addEventListener('pointerup', endDrag)
  window.addEventListener('pointercancel', endDrag)
}
function onDrag(e) {
  if (!drag) return
  const dx = e.clientX - drag.x
  const dy = e.clientY - drag.y
  if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 5) return
  drag.moved = true
  pos.right = drag.right - dx
  pos.bottom = drag.bottom - dy
  clampPos()
}
function endDrag() {
  window.removeEventListener('pointermove', onDrag)
  window.removeEventListener('pointerup', endDrag)
  window.removeEventListener('pointercancel', endDrag)
  if (drag?.moved) {
    dragged = true
    setTimeout(() => (dragged = false), 0) // only the click from this same pointerup is swallowed
    localStorage.setItem(POS_KEY, JSON.stringify({ right: Math.round(pos.right), bottom: Math.round(pos.bottom) }))
  }
  drag = null
}
function onResize() {
  view.w = window.innerWidth
  view.h = window.innerHeight
  clampPos()
}
window.addEventListener('resize', onResize)
watch(bubble, (el) => el && clampPos())
onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  endDrag()
})

function setMini(v) {
  mini.value = v
  if (v) open.value = false
  localStorage.setItem(MINI_KEY, v ? '1' : '0')
  nextTick(clampPos)
}

function grow() {
  const el = input.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 120) + 'px'
}

call('crm.api.ai_pricer.status')
  .then((r) => {
    enabled.value = !!r?.enabled
    online.value = !!r?.online
  })
  .catch(() => {})

const money = (n) => (n || n === 0 ? '$' + Math.round(n).toLocaleString('en-US') : '—')
const TIER_LABELS = { clean: 'clean-up', paint_carpet: 'paint & carpet', kitchen_baths: 'kitchen & baths', full_rehab: 'full rehab', studs: 'down to studs' }
const tierLabel = (t) => __(TIER_LABELS[t] || TIER_LABELS.kitchen_baths)
const confLabel = (c) => ({ high: __('High confidence'), med: __('Medium confidence'), low: __('Low confidence') })[c] || c
const confClass = (c) =>
  c === 'high' ? 'bg-surface-green-2 text-ink-green-7' : c === 'low' ? 'bg-surface-amber-2 text-ink-amber-7' : 'bg-surface-gray-2 text-ink-gray-7'
const offerRows = (o) => [
  { key: 'classic', label: __('Classic 70%'), value: o.classic, recommended: o.recommend === 'classic' },
  { key: 'two_x', label: __('2× repairs'), value: o.two_x, recommended: o.recommend === 'two_x' },
]
const feedbackDetails = (r) =>
  [
    `AI range ${money(r.arv_low)}–${money(r.arv_high)}, ${r.confidence} confidence`,
    ...(r.comps_used || []).map((c) => `Comp: ${c.address} ${money(c.price)} — ${c.why}`),
    r.offers ? `Repairs ${money(r.offers.repairs)}, fee ${money(r.offers.fee)}, classic ${money(r.offers.classic)}, 2x ${money(r.offers.two_x)}` : '',
  ]
    .filter(Boolean)
    .join('\n')

async function pickLead(name) {
  matches.value = []
  search.value = ''
  if (lead.value?.name === name) return
  messages.value = []
  chatId = newChatId()
  try {
    lead.value = await call('crm.api.ai_pricer.lead_info', { lead: name })
  } catch {
    lead.value = null
    return
  }
  await loadHistory(name)
}

// Reopening the bubble on a lead brings back the rep's last chat there (stored
// server-side in CRM AI Chat Message), and resumes a reply still in flight.
async function loadHistory(name) {
  loadingHistory.value = true
  try {
    const h = await call('crm.api.ai_pricer.chat_history', { lead: name })
    if (lead.value?.name !== name || messages.value.length || !h?.chat) return
    chatId = h.chat
    // A price click is stored as "Price this house"; live, it shows no rep bubble.
    messages.value = h.messages.filter((m) => !(m.role === 'user' && m.kind === 'price'))
    if (h.pending) {
      const pendingKind = h.messages.find((m) => m.job === h.pending)?.kind || 'ask'
      busy.value = true
      messages.value.push({ role: 'ai', pending: true, text: __('Thinking…') })
      poll(h.pending, name, pendingKind, messages.value.length - 1)
    }
    scrollDown()
  } catch {
    // No history is fine: the chat just starts empty.
  } finally {
    loadingHistory.value = false
  }
}

function clearLead() {
  lead.value = null
  messages.value = []
}

let searchTimer
function findLeads(q) {
  clearTimeout(searchTimer)
  if (!q || q.trim().length < 3) return (matches.value = [])
  searchTimer = setTimeout(async () => {
    // Leads and additional properties (CRM Property) both: any house can be priced.
    const [leads, props] = await Promise.all([
      call('frappe.client.get_list', {
        doctype: 'CRM Lead',
        filters: [['property_address', 'like', `%${q.trim()}%`]],
        fields: ['name', 'lead_name', 'property_address'],
        order_by: 'modified desc',
        limit_page_length: 6,
      }).catch(() => []),
      call('crm.api.properties.search_properties', { q: q.trim() }).catch(() => []),
    ])
    matches.value = [...leads, ...(props || []).slice(0, 4)]
  }, 250)
}

// Follow the lead or property page the rep is on; leave a picked house alone elsewhere.
const routeHouse = () => route.params.leadId || route.params.propertyId
watch(routeHouse, (id) => id && open.value && pickLead(id))

function toggle() {
  open.value = !open.value
  if (open.value && routeHouse()) pickLead(routeHouse())
  call('crm.api.ai_pricer.status').then((r) => (online.value = !!r?.online)).catch(() => {})
}

function reset() {
  messages.value = []
  chatId = newChatId()
}

function scrollDown() {
  nextTick(() => scroller.value && (scroller.value.scrollTop = scroller.value.scrollHeight))
}

// The model sees the conversation as text; a price card becomes one summary line.
function history() {
  return messages.value
    .filter((m) => !m.pending && !m.error)
    .map((m) =>
      m.result
        ? { role: 'ai', text: `Priced it: ARV ${money(m.result.arv)} (${money(m.result.arv_low)}–${money(m.result.arv_high)}), ${m.result.confidence} confidence, repair tier ${m.result.repair_tier}, offer ${money(m.result.offers?.offer)}. Comps: ${(m.result.comps_used || []).map((c) => `${c.address} ${money(c.price)}`).join('; ')}` }
        : { role: m.role, text: m.text },
    )
}

async function run(kind, question = '', facts = null) {
  const forLead = lead.value?.name
  busy.value = true
  const waiting = {
    role: 'ai',
    pending: true,
    text: kind === 'price' ? __('Pulling comps and pricing… about a minute') : __('Thinking…'),
  }
  const hist = history()
  if (question) messages.value.push({ role: 'user', kind, text: question })
  if (facts) messages.value.push({ role: 'user', text: __('Re-price with: {0}', [factsText(facts)]) })
  messages.value.push(waiting)
  scrollDown()
  const idx = messages.value.length - 1
  try {
    const { job } = await call('crm.api.ai_pricer.ask', {
      lead: forLead,
      kind,
      question,
      history: JSON.stringify(hist),
      chat: chatId,
      ...(facts ? { facts: JSON.stringify(facts) } : {}),
    })
    await poll(job, forLead, kind, idx, question)
  } catch (e) {
    settleAt(forLead, idx, { role: 'ai', error: true, text: e?.messages?.[0] || e?.message || __('Could not reach the pricer.') })
  }
}

function settleAt(forLead, idx, m) {
  if (lead.value?.name === forLead) messages.value.splice(idx, 1, m)
  busy.value = false
  scrollDown()
}

// Wait for a job's reply and put it in place of the "thinking" row at idx.
async function poll(job, forLead, kind, idx, question = '') {
  try {
    const started = Date.now()
    while (Date.now() - started < 5 * 60 * 1000) {
      await new Promise((r) => setTimeout(r, 2500))
      if (lead.value?.name !== forLead) return (busy.value = false)
      const r = await call('crm.api.ai_pricer.get_job', { job })
      if (r.status === 'done') {
        settleAt(forLead, idx, r.answer ? { role: 'ai', result: { subject: r.subject, ...r.answer }, job } : { role: 'ai', text: r.text, job })
        if (kind === 'ask' && (r.actions || []).length) await applyActions(r.actions, forLead, question)
        return
      }
      if (r.status === 'error') return settleAt(forLead, idx, { role: 'ai', error: true, text: r.error })
      if (r.status === 'running' && kind === 'price' && messages.value[idx]) messages.value[idx].text = __('Pulling comps and pricing… {0}s', [Math.round((Date.now() - started) / 1000)])
    }
    settleAt(forLead, idx, { role: 'ai', error: true, text: __('The pricer took too long. Try again.') })
  } catch (e) {
    settleAt(forLead, idx, { role: 'ai', error: true, text: e?.messages?.[0] || e?.message || __('Could not reach the pricer.') })
  }
}

const price = () => run('price')

// The chat can take comps out of this lead's 13 steps (or put them back) and change a step for this house;
// those are saved like on the comps page's rail, then the house is re-priced so the card has the new numbers
// (CRM-LEAD-2026-01948: asked to drop two comps across Brookline Blvd, the chat had no tool and made up an ARV).
// A value, repairs figure or comp pick is still only said: the calculator and picks are the rep's.
async function applyActions(actions, forLead, question) {
  let rerun = false
  const say = (text, error) => lead.value?.name === forLead && messages.value.push(error ? { role: 'ai', error, text } : { role: 'user', kind: 'change', text })
  for (const a of actions) {
    try {
      if ((a.do === 'exclude' || a.do === 'include') && a.address) {
        const r = await call('crm.api.ai_pricer.exclude_comp', {
          lead: forLead, address: a.address, why: a.why || question, include: a.do === 'include' ? 1 : 0, chat: chatId,
        })
        for (const t of r.lines || []) say(t)
        rerun = (r.lines || []).length > 0 || rerun
      } else if (a.do === 'step' && Number(a.n)) {
        const f = Object.fromEntries(['tool', 'note', 'size_band', 'max_mi'].filter((k) => k in a).map((k) => [k, a[k]]))
        const r = await call('crm.api.ai_pricer.save_step', { n: Number(a.n), reason: question, reason_type: __('Chat'), lead: forLead, chat: chatId, ...f })
        for (const t of r.lines || []) say(t)
        rerun = (r.lines || []).length > 0 || rerun
      }
    } catch (e) {
      say(e?.messages?.[0] || e?.message || __('Could not apply that change.'), true)
    }
  }
  if (rerun && lead.value?.name === forLead) await run('price')
}
const FACT_WORDS = { type: 'home type', sqft: 'sqft', beds: 'beds', baths: 'baths', year_built: 'built', lot_sqft: 'lot sqft' }
const factsText = (f) => Object.entries(f).map(([k, v]) => `${FACT_WORDS[k] || k} ${String(v).replace('_', ' ')}`).join(', ')

// Post this AI reply on the lead's timeline (the server rebuilds it from the stored reply).
async function saveComment(m) {
  const forLead = lead.value?.name
  if (!forLead || !m.job) return
  m.commenting = true
  try {
    // An additional property's analysis lands on its seller's lead (`on`).
    const r = await call('crm.api.ai_pricer.save_comment', { lead: forLead, job: m.job })
    m.commented = true
    toast.success(r?.on ? __('Saved as a comment on the lead') : __('Saved as a comment on the property'))
    if (r?.on) getCachedResource(['activity', r.on])?.reload()
  } catch (e) {
    toast.error(e?.messages?.[0] || e?.message || __('Could not save the comment.'))
  } finally {
    m.commenting = false
  }
}

function send() {
  const q = draft.value.trim()
  if (!q || !lead.value || busy.value) return
  draft.value = ''
  nextTick(grow)
  run(mode.value.key === 'price' ? 'ask' : mode.value.key, q)
}
</script>
