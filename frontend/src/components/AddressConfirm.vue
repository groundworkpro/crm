<template>
  <!-- The lead has a street but no city or ZIP (a Facebook form answer such
       as "1204 3rd st"). A map match on that is a guess — the Winston-Salem one
       had no house — so the rep asks the seller and types what they say. -->
  <div
    class="flex flex-col gap-2 whitespace-normal rounded-md border border-outline-amber-2 bg-surface-amber-1 px-3 py-2 text-xs text-ink-amber-3"
  >
    <div>
      <span class="font-medium">{{ __('Address not confirmed.') }}</span>
      {{ __('Ask the seller for the city and ZIP before comping.') }}
    </div>
    <div v-if="!editing" class="flex flex-wrap items-center gap-2">
      <Button
        size="sm"
        variant="subtle"
        :label="__('Enter confirmed address')"
        @click="editing = true"
      />
      <slot name="actions" />
    </div>
    <div v-else class="grid grid-cols-2 gap-2">
      <input
        v-model="form.street"
        class="col-span-2 min-w-0 rounded border border-outline-amber-2 bg-surface-white px-2 py-1 text-xs text-ink-gray-8"
        :placeholder="__('Street')"
      />
      <input
        v-model="form.city"
        class="min-w-0 rounded border border-outline-amber-2 bg-surface-white px-2 py-1 text-xs text-ink-gray-8"
        :placeholder="__('City')"
      />
      <div class="flex min-w-0 gap-2">
        <input
          v-model="form.state"
          maxlength="2"
          class="w-12 min-w-0 rounded border border-outline-amber-2 bg-surface-white px-2 py-1 text-xs uppercase text-ink-gray-8"
          :placeholder="__('ST')"
        />
        <input
          v-model="form.zip"
          inputmode="numeric"
          maxlength="10"
          class="min-w-0 flex-1 rounded border border-outline-amber-2 bg-surface-white px-2 py-1 text-xs text-ink-gray-8"
          :placeholder="__('ZIP')"
          @keydown.enter.prevent="save"
        />
      </div>
      <div class="col-span-2 flex items-center gap-2">
        <Button
          size="sm"
          variant="solid"
          :label="saving ? __('Saving…') : __('Save address')"
          :disabled="!canSave || saving"
          @click="save"
        />
        <Button size="sm" variant="ghost" :label="__('Cancel')" :disabled="saving" @click="editing = false" />
      </div>
    </div>
  </div>
</template>

<script setup>
import { Button, call, toast } from 'frappe-ui'
import { computed, reactive, ref, watch } from 'vue'

const props = defineProps({
  lead: { type: String, required: true },
  street: { type: String, default: '' },
  city: { type: String, default: '' },
  state: { type: String, default: '' },
  zip: { type: String, default: '' },
})
const emit = defineEmits(['saved'])

const editing = ref(false)
const saving = ref(false)
const form = reactive({})
function reset() {
  Object.assign(form, {
    street: props.street || '',
    city: props.city || '',
    state: props.state || '',
    zip: props.zip || '',
  })
}
reset()
watch(() => [props.lead, props.street, props.city, props.state, props.zip], reset)

const canSave = computed(
  () =>
    /^\d+[A-Za-z]?\s+\S/.test(form.street.trim()) &&
    form.city.trim() &&
    /^[A-Za-z]{2}$/.test(form.state.trim()) &&
    /^\d{5}(-\d{4})?$/.test(form.zip.trim()),
)

async function save() {
  if (!canSave.value || saving.value) return
  saving.value = true
  const values = {
    property_address: form.street.trim(),
    property_city: form.city.trim(),
    property_state: form.state.trim().toUpperCase(),
    property_zip: form.zip.trim(),
  }
  try {
    // One save: the address_change hooks drop the old location and relocate.
    await call('frappe.client.set_value', {
      doctype: 'CRM Lead',
      name: props.lead,
      fieldname: values,
    })
    editing.value = false
    emit('saved', values)
    toast.success(__('Address saved.'))
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not save the address'))
  } finally {
    saving.value = false
  }
}
</script>
