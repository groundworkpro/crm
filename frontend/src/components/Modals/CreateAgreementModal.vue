<template>
  <Dialog v-model="show" :options="{ title: __('Create Agreement') }">
    <template #body-content>
      <!-- Form -->
      <div v-if="!result" class="flex flex-col gap-4 text-base">
        <!-- A seller with more than one house (CRM Properties linked to the
             lead) picks which one the agreement is for. -->
        <FormControl
          v-if="houses.length > 1"
          type="select"
          :label="__('Which property?')"
          v-model="property"
          :options="houses"
        />
        <div v-else-if="propertyAddress" class="flex flex-col gap-0.5">
          <div class="text-xs text-ink-gray-5">{{ __('Property') }}</div>
          <div class="text-ink-gray-8">{{ propertyAddress }}</div>
        </div>
        <div v-if="property !== 'lead'" class="-mt-2 text-sm text-ink-gray-5">
          {{
            __(
              'Address, county and parcel ID come from this property (county and parcel ID from its latest tax pull).',
            )
          }}
        </div>

        <FormControl
          type="select"
          :label="__('Agreement type')"
          v-model="template"
          :options="[
            { label: __('Standard (no novation)'), value: 'standard' },
            { label: __('Standard, one page (Dennis, Dec 2026)'), value: 'standard_dec2026' },
            { label: __('Standard, no assignment (we resell after closing)'), value: 'resale' },
            { label: __('Novation (+ Attorney-in-Fact page)'), value: 'novation' },
            { label: __('SubTo (buyer takes over the existing mortgage)'), value: 'subto' },
            { label: __('SubTo Hybrid (existing loan + seller financing)'), value: 'subto_hybrid' },
            { label: __('Amendment (price / closing date / other)'), value: 'amendment' },
            { label: __('Amendment (write your own wording)'), value: 'amendment_custom' },
            { label: __('Cancellation / release of earnest money'), value: 'cancellation' },
            { label: __('Unilateral termination (no earnest money)'), value: 'termination' },
          ]"
        />

        <!-- Custom Amendment (Dennis, 2026-12-10): the rep writes what the
             amendment says; it fills the agreement's one free-text box. -->
        <div v-if="isCustomAmendment" class="flex flex-col gap-1">
          <FormControl
            type="textarea"
            :label="__('What the amendment says')"
            v-model="amendmentText"
            :rows="5"
            :placeholder="__('Buyer and Seller hereby mutually agree to…')"
          />
          <div class="text-xs text-ink-gray-5">
            {{ __('You can still edit it on the signing page before you sign.') }}
          </div>
        </div>

        <!-- Seller names start as the owners on the latest tax pull (Dennis,
             2026-12-08), else the lead's name; the rep can edit them. -->
        <div class="flex flex-col gap-1">
          <FormControl
            type="text"
            :label="isTermination ? __('Property owner') : __('Seller 1 full legal name')"
            v-model="seller1Name"
            :placeholder="sellersLoading ? __('Loading…') : __('John Q. Seller')"
          />
          <div v-if="sellerSourceNote" class="text-xs text-ink-gray-5">
            {{ sellerSourceNote }}
          </div>
        </div>

        <!-- If the lead has no email on file, ask for one
             (optional — DocuSeal doesn't require it). -->
        <FormControl
          v-if="!isTermination && !leadHasEmail"
          type="email"
          :label="__('Seller 1 email (optional)')"
          v-model="seller1Email"
          :placeholder="__('name@example.com')"
        />

        <FormControl
          v-if="!isTermination"
          type="select"
          :label="__('How many sellers?')"
          v-model="sellerCount"
          :options="[
            { label: __('One seller'), value: '1' },
            { label: __('Two sellers'), value: '2' },
          ]"
        />

        <!-- Seller 2: prefilled from the tax record's second owner. -->
        <div
          v-if="!isTermination && sellerCount === '2'"
          class="flex flex-col gap-3 rounded-md bg-surface-gray-2 px-3 py-3"
        >
          <div class="text-xs text-ink-gray-5">
            {{ __('Second seller (e.g. spouse / co-owner)') }}
          </div>
          <FormControl
            type="text"
            :label="__('Full legal name')"
            v-model="seller2Name"
            :placeholder="__('Mary Q. Seller')"
          />
          <FormControl
            type="email"
            :label="__('Email (optional)')"
            v-model="seller2Email"
            :placeholder="__('name@example.com')"
          />
        </div>

        <div class="text-sm text-ink-gray-5">
          {{
            isTermination
              ? __(
                  'Owner and property details are pre-filled from this lead and stay editable. Only the company representative signs. No email is sent.',
                )
              : __(
                  'Buyer fields are pre-filled from this lead and stay editable. No email is sent — you get a link to review, complete and sign.',
                )
          }}
        </div>

        <ErrorMessage :message="error" />
      </div>

      <!-- Success -->
      <div v-else class="flex flex-col gap-4 text-base">
        <div
          class="flex items-start gap-2.5 rounded-md bg-surface-green-2 px-3 py-2.5 text-ink-green-3"
        >
          <FeatherIcon name="check-circle" class="mt-0.5 size-4 shrink-0" />
          <div class="text-ink-gray-8">
            {{ __('Draft created') }} — {{ result.template }}
          </div>
        </div>

        <div class="flex flex-col gap-1.5">
          <div class="text-xs text-ink-gray-5">
            {{
              isTermination
                ? __('Company representative link (review & sign)')
                : __('Buyer link (review, edit & sign)')
            }}
          </div>
          <div class="flex items-center gap-2">
            <div
              class="flex-1 truncate rounded-md bg-surface-gray-2 px-2.5 py-2 text-sm text-ink-gray-7"
            >
              {{ result.buyer_link }}
            </div>
            <Button :icon="copied ? 'check' : 'copy'" @click="copy(result.buyer_link)" />
            <Button
              :label="__('Open')"
              variant="solid"
              @click="openLink(result.buyer_link)"
            />
          </div>
        </div>

        <div v-if="result.seller_links?.length" class="flex flex-col gap-1.5">
          <div class="text-xs text-ink-gray-5">
            {{ __('Seller links (send when ready)') }}
          </div>
          <div
            v-for="sl in result.seller_links"
            :key="sl.link"
            class="flex items-center gap-2"
          >
            <div class="w-24 shrink-0 truncate text-sm text-ink-gray-7">
              {{ sl.name }}
            </div>
            <div
              class="flex-1 truncate rounded-md bg-surface-gray-2 px-2.5 py-2 text-xs text-ink-gray-6"
            >
              {{ sl.link }}
            </div>
            <Button icon="copy" @click="copy(sl.link)" />
          </div>
        </div>

        <!-- One tap to grab every link as a labeled block for an email/text. -->
        <Button
          class="w-full"
          :label="__('Copy all links')"
          :icon="allCopied ? 'check' : 'copy'"
          @click="copyAll"
        />
      </div>
    </template>

    <template #actions>
      <Button
        v-if="!result"
        class="w-full"
        variant="solid"
        :label="__('Create Draft')"
        :loading="loading"
        @click="createDraft"
      />
      <Button v-else class="w-full" :label="__('Done')" @click="show = false" />
    </template>
  </Dialog>
</template>

<script setup>
import {
  call,
  Dialog,
  Button,
  FormControl,
  ErrorMessage,
  FeatherIcon,
  toast,
} from 'frappe-ui'
import { ref, computed, watch } from 'vue'

const props = defineProps({
  referenceDoc: { type: Object, default: () => ({}) },
  options: { type: Object, default: () => ({ afterCreate: () => {} }) },
  // Optional CRM Buyer to link the agreement to (set when creating from a
  // buyer page, so it shows on that buyer's Agreements card).
  buyer: { type: String, default: '' },
})

const show = defineModel({ type: Boolean })

const template = ref('standard')
const sellerCount = ref('1')
const seller1Email = ref('')
const seller1Name = ref('')
// Where the prefilled names came from: 'tax' | 'lead' | '' (not loaded).
const sellerSource = ref('')
const taxOwnerNames = ref([])
const sellersLoading = ref(false)
const seller2Name = ref('')
const seller2Email = ref('')
const amendmentText = ref('')
const loading = ref(false)
const error = ref(null)
const result = ref(null)
// 'lead' = the lead's own house; otherwise a linked CRM Property name.
const property = ref('lead')
const linkedProperties = ref([])
const copied = ref(false)
const allCopied = ref(false)

const propertyAddress = computed(() => props.referenceDoc?.property_address || '')

function fullAddress(p) {
  const street = (p.property_address || '').trim()
  const low = street.toLowerCase()
  const rest = [p.property_city, p.property_state, p.property_zip]
    .map((x) => (x || '').trim())
    .filter((x) => x && !low.includes(x.toLowerCase()))
  return [street, ...rest].filter(Boolean).join(', ')
}

// The lead's own house first (value 'lead'), then each linked CRM Property.
const houses = computed(() => {
  if (!linkedProperties.value.length) return []
  return [
    { label: propertyAddress.value || __('This lead’s property'), value: 'lead' },
    ...linkedProperties.value.map((p) => ({
      label: fullAddress(p) || p.name,
      value: p.name,
    })),
  ]
})

async function loadLinkedProperties() {
  linkedProperties.value = []
  const lead = props.referenceDoc?.name
  // Buyer (dispo) agreements are about the lead's house; no second-house pick.
  if (!lead || props.buyer) return
  try {
    const res = await call('crm.api.properties.list_properties', { lead })
    if (props.referenceDoc?.name !== lead) return
    linkedProperties.value = res?.properties || []
  } catch (e) {
    linkedProperties.value = []
  }
}
const sellerSourceNote = computed(() => {
  if (sellerSource.value === 'tax') {
    const extra = taxOwnerNames.value.length > 2
      ? ' ' + __('The record lists {0} owners; only two fit the agreement.', [taxOwnerNames.value.length])
      : ''
    return __('From the tax record. Edit if needed.') + extra
  }
  if (sellerSource.value === 'lead')
    return __('No tax record pulled for this property, so this is the lead’s name.')
  return ''
})

// Prefill the seller names from the newest tax pull of the chosen house.
let sellersReq = 0
async function loadSellers() {
  const lead = props.referenceDoc?.name
  if (!lead) return
  const req = ++sellersReq
  sellersLoading.value = true
  try {
    const res = await call('crm.api.agreement.get_agreement_sellers', {
      lead,
      property: property.value !== 'lead' ? property.value : undefined,
    })
    if (req !== sellersReq) return
    const names = res?.names || []
    sellerSource.value = res?.source || ''
    taxOwnerNames.value = res?.source === 'tax' ? names : []
    seller1Name.value = names[0] || props.referenceDoc?.lead_name || ''
    sellerCount.value = names.length > 1 ? '2' : '1'
    seller2Name.value = names[1] || ''
  } catch (e) {
    if (req !== sellersReq) return
    sellerSource.value = ''
    taxOwnerNames.value = []
    seller1Name.value = props.referenceDoc?.lead_name || ''
  } finally {
    if (req === sellersReq) sellersLoading.value = false
  }
}

watch(property, () => {
  if (show.value) loadSellers()
})

const leadHasEmail = computed(() => !!props.referenceDoc?.email)
const isTermination = computed(() => template.value === 'termination')
const isCustomAmendment = computed(() => template.value === 'amendment_custom')

// Reset to a clean form each time the modal opens.
watch(show, (open) => {
  if (!open) return
  error.value = null
  result.value = null
  copied.value = false
  allCopied.value = false
  template.value = 'standard'
  sellerCount.value = '1'
  seller1Email.value = ''
  seller1Name.value = ''
  seller2Name.value = ''
  seller2Email.value = ''
  amendmentText.value = ''
  sellerSource.value = ''
  taxOwnerNames.value = []
  property.value = 'lead'
  loadLinkedProperties()
  loadSellers()
}, { immediate: true })

function copy(text) {
  navigator.clipboard?.writeText(text)
  copied.value = true
  toast.success(__('Link copied'))
}

function openLink(url) {
  window.open(url, '_blank', 'noopener,noreferrer')
}

// A labeled, paste-ready block of every link for an email/text.
function copyAll() {
  const r = result.value
  if (!r) return
  const primaryRole = isTermination.value ? 'Company representative' : 'Buyer'
  const lines = [`${primaryRole} (review & sign): ${r.buyer_link}`]
  for (const sl of r.seller_links || []) {
    lines.push(`${sl.name} (sign): ${sl.link}`)
  }
  navigator.clipboard?.writeText(lines.join('\n'))
  allCopied.value = true
  toast.success(__('All links copied'))
}

async function createDraft() {
  const lead = props.referenceDoc?.name
  if (!lead || loading.value) return
  if (!seller1Name.value.trim()) {
    error.value = isTermination.value
      ? __('Enter the property owner’s name.')
      : __('Enter the seller’s name.')
    return
  }
  if (!isTermination.value && sellerCount.value === '2' && !seller2Name.value) {
    error.value = __('Enter the second seller’s name.')
    return
  }
  loading.value = true
  error.value = null
  try {
    result.value = await call('crm.api.agreement.create_docuseal_agreement', {
      lead,
      template: template.value,
      two_sellers: sellerCount.value,
      seller1_name: seller1Name.value.trim(),
      seller1_email: seller1Email.value,
      seller2_name: seller2Name.value,
      seller2_email: seller2Email.value,
      buyer: props.buyer || undefined,
      property: property.value !== 'lead' ? property.value : undefined,
      amendment_text: isCustomAmendment.value ? amendmentText.value.trim() || undefined : undefined,
    })
    toast.success(__('Agreement draft created'))
    props.options.afterCreate?.()
  } catch (e) {
    error.value = e.messages?.[0] || e.message || __('Failed to create draft')
  } finally {
    loading.value = false
  }
}
</script>
