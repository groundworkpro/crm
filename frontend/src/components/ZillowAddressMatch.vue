<template>
  <!-- One address-warning surface. Parcel standardisation and Zillow's lookup
       verdict live together so a rep never has to reconcile competing banners. -->
  <div
    v-if="pendingSuggestion"
    class="mb-2 flex flex-col gap-2 rounded-md border border-outline-amber-2 bg-surface-amber-1 px-3 py-2 text-xs text-ink-amber-3"
  >
    <div>
      <span class="font-medium">{{ __('Possible address correction:') }}</span>
      {{ suggestionAddress }}
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <Button
        :label="accepting ? __('Saving…') : __('Use this address')"
        variant="solid"
        :disabled="accepting || dismissing"
        @click="acceptSuggestion"
      />
      <Button
        :label="dismissing ? __('Saving…') : __('Keep current address')"
        variant="subtle"
        :disabled="accepting || dismissing"
        @click="dismissSuggestion"
      />
    </div>
  </div>
  <!-- Zillow has no (right) house but Redfin does: the facts come from Redfin,
       so this is a note, not a request to re-confirm a good address
       (112 Highland Ave, Syracuse, 2026-11-05). -->
  <div
    v-if="coveredByRedfin"
    class="rounded-md border border-outline-gray-2 bg-surface-gray-1 px-3 py-2 text-xs text-ink-gray-7"
  >
    <template v-if="rejected">
      <span class="font-medium">{{ __('Zillow matched a different house.') }}</span>
      {{ rejectedDetail }}
      {{ __('Ignored — using Redfin’s details.') }}
    </template>
    <template v-else>
      <span class="font-medium">{{ __('Not on Zillow.') }}</span>
      {{ __('Using Redfin’s details for this house.') }}
    </template>
  </div>
  <div
    v-else-if="unavailable && !visible"
    class="rounded-md border border-outline-gray-2 bg-surface-gray-1 px-3 py-2 text-xs text-ink-gray-7"
  >
    <span class="font-medium">{{ __('Zillow isn’t answering right now.') }}</span>
    {{ unavailableDetail }}
  </div>
  <div
    v-else-if="visible"
    class="flex flex-col gap-2 rounded-md border border-outline-amber-2 bg-surface-amber-1 px-3 py-2 text-xs text-ink-amber-3"
  >
    <div v-if="rejected">
      <span class="font-medium">{{ __('Zillow matched a different house.') }}</span>
      {{ rejectedDetail }}
      {{ __('Ignored. Ask the seller to confirm the address.') }}
    </div>
    <div v-else>
      <span class="font-medium">{{ __('Zillow doesn’t recognize this address.') }}</span>
      {{ __('Ask the seller to confirm it.') }}
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <input
        v-model="draft"
        type="text"
        class="min-w-0 flex-1 rounded border border-outline-amber-2 bg-surface-white px-2 py-1 text-xs text-ink-gray-8"
        :placeholder="__('Street, city, state ZIP')"
        @keydown.enter.prevent="save"
      />
      <Button
        :label="saving ? __('Saving…') : __('Save address')"
        variant="subtle"
        :disabled="!canSave || saving"
        @click="save"
      />
      <Button
        v-if="dirty"
        :label="rerunning ? __('Rerunning…') : __('Rerun comps')"
        variant="solid"
        :disabled="rerunning || saving"
        @click="rerun"
      />
    </div>
  </div>
</template>

<script setup>
/**
 * Shown when Zillow could not resolve the lead's address — the 310 Asbury
 * case. The setter asks the seller, types the correction, and only then
 * spends another lookup. Auto-refetching on every keystroke would re-bill
 * a miss that is still a miss.
 */
import { Button, call, toast } from 'frappe-ui'
import { subjectDoctype } from '@/utils/comps'
import { computed, ref, watch } from 'vue'

const props = defineProps({
  lead: { type: String, required: true },
  address: { type: String, default: '' },
  match: { type: Object, default: null },
  addressResolution: { type: Object, default: null },
})
const emit = defineEmits(['saved', 'reran', 'addressResolved'])

const draft = ref(props.address || '')
const savedAddress = ref(props.address || '')
const savedSinceFetch = ref(false)
const saving = ref(false)
const rerunning = ref(false)
const accepting = ref(false)
const dismissing = ref(false)
const suggestionHandled = ref(false)

const suggestionAddress = computed(() => props.addressResolution?.suggested_address || '')
const pendingSuggestion = computed(
  () => !suggestionHandled.value && props.addressResolution?.suggestion_state === 'pending' && !!suggestionAddress.value,
)

watch(
  () => [props.addressResolution?.suggestion_key, props.addressResolution?.suggestion_state],
  () => { suggestionHandled.value = false },
)

watch(
  () => props.address,
  (v) => {
    if (!saving.value && !savedSinceFetch.value) {
      draft.value = v || ''
      savedAddress.value = v || ''
    }
  },
)

// Punctuation is not a different address: the Today list passes
// "…, NY 14075" while Zillow's queried address is "…, NY, 14075", which made
// a matched lead read as "dirty" and show the amber "doesn't recognize" banner
// (CRM-LEAD-2026-02281, 2026-12-10).
function norm(s) {
  return String(s || '')
    .replace(/[,.#]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase()
}

const queried = computed(() => props.match?.queried_address || '')
// Zillow gave no answer at all (subscription lapsed, quota floor, outage). Not a
// verdict on the address — saying "doesn't recognize this address" here sent a
// rep asking the seller to re-confirm a perfectly good one (2026-09-16).
const unavailable = computed(() => props.match?.unavailable || '')
const unavailableDetail = computed(() => {
  const why = unavailable.value
  if (why === 'not_subscribed') {
    return __('The RapidAPI subscription is inactive — the address was not checked and Zillow sales/listings are missing. Our own comp index and BatchData still load.')
  }
  if (why === 'quota') {
    return __('The shared Zillow quota is at its floor — the address was not checked and Zillow sales/listings are missing until it renews.')
  }
  return __('The address was not checked and Zillow sales/listings are missing. Our own comp index and BatchData still load; try again in a few minutes.')
})
const miss = computed(() => Boolean(props.match?.tried && !props.match?.matched))
// Zillow's hit was another house (comps._zillow_wrong_house): {address, distance_mi}.
const rejected = computed(() => props.match?.rejected || null)
const rejectedDetail = computed(() => {
  const r = rejected.value
  if (!r) return ''
  const where = r.address ? `${r.address}, ` : ''
  return __('({0}{1} mi away)', [where, r.distance_mi])
})
const dirty = computed(() => {
  if (savedSinceFetch.value) return true
  const now = norm(savedAddress.value)
  const was = norm(queried.value)
  return Boolean(now && was && now !== was)
})
const visible = computed(() => miss.value || dirty.value)
const coveredByRedfin = computed(
  () => miss.value && !dirty.value && Boolean(props.match?.redfin_matched),
)
const canSave = computed(() => {
  const next = norm(draft.value)
  return Boolean(next) && next !== norm(savedAddress.value)
})

async function save() {
  if (!canSave.value || !props.lead) return
  saving.value = true
  try {
    await call('frappe.client.set_value', {
      doctype: subjectDoctype(props.lead),
      name: props.lead,
      fieldname: 'property_address',
      value: draft.value.trim(),
    })
    savedAddress.value = draft.value.trim()
    savedSinceFetch.value = true
    emit('saved', savedAddress.value)
    toast.success(__('Address saved — rerun comps to look it up again.'))
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not save the address'))
  } finally {
    saving.value = false
  }
}

async function acceptSuggestion() {
  if (!props.lead || !pendingSuggestion.value) return
  accepting.value = true
  try {
    const res = await call('crm.api.address_resolve.accept_address_suggestion', {
      subject: props.lead,
    })
    suggestionHandled.value = true
    if (res?.address) emit('saved', res.address)
    emit('addressResolved', res || {})
    toast.success(__('Address updated and parcel location rechecked.'))
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not update the address'))
  } finally {
    accepting.value = false
  }
}

async function dismissSuggestion() {
  if (!props.lead || !pendingSuggestion.value) return
  dismissing.value = true
  try {
    const res = await call('crm.api.address_resolve.dismiss_address_suggestion', {
      subject: props.lead,
    })
    suggestionHandled.value = true
    emit('addressResolved', res || {})
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not save the address decision'))
  } finally {
    dismissing.value = false
  }
}

async function rerun() {
  if (!props.lead) return
  rerunning.value = true
  try {
    const res = await call('crm.api.zillow.refresh_lead_facts', { lead: props.lead })
    savedSinceFetch.value = false
    emit('reran', res || {})
    if (res?.matched) toast.success(__('Zillow found this address.'))
    else if (res?.unavailable) toast.warning(__('Zillow isn’t answering right now — the address was not checked.'))
    else toast.warning(__('Zillow still doesn’t recognize this address.'))
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not rerun comps'))
  } finally {
    rerunning.value = false
  }
}
</script>
