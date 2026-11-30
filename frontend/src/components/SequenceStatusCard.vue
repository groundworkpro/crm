<template>
  <!-- Which sequences this lead is in, with Resume / Move on / Stop right here.
       The only other place is the sequence's Enrollments table, which a rep
       can't find one lead in (Manuel Lago, 2026-11-03). Hidden when the lead
       was never enrolled and there is nothing to offer. A Follow Up lead that
       went quiet can be moved into Follow-Up Nudges from here (Exe, 2026-11-26),
       now or from a later date, and a Stopped sequence can be resumed where it
       left off (Dennis, 2026-11-30). Only sequences that run in the lead's
       current status get buttons (Exe, 2026-11-30); the rest are listed small. -->
  <div v-if="rows.length || offer" class="border-t px-5 py-4">
    <div class="flex items-center gap-2 text-base font-medium text-ink-gray-8">
      <FeatherIcon name="repeat" class="size-4 text-ink-gray-7" />
      {{ __('Sequences') }}
    </div>

    <div v-for="r in live" :key="r.name" class="mt-3">
      <div class="flex items-center justify-between gap-2">
        <router-link
          :to="{ name: 'Sequence', params: { sequenceId: r.sequence } }"
          class="truncate text-sm font-medium text-ink-gray-8 hover:underline"
        >
          {{ r.sequence }}
        </router-link>
        <Badge variant="subtle" :theme="theme(r.status)" :label="__(r.status)" />
      </div>
      <div class="mt-0.5 text-xs leading-relaxed text-ink-gray-5">
        {{ progressLabel(r) }}
        <template v-if="r.status === 'Active' && r.next_run"> · {{ __('next') }} {{ when(r.next_run) }}</template>
      </div>
      <p
        v-if="r.status === 'Paused'"
        class="mt-1.5 rounded-md bg-surface-amber-1 px-2.5 py-1.5 text-xs leading-relaxed text-ink-amber-3"
        :title="r.last_log"
      >
        {{ __('Paused') }}{{ r.reason ? ` — ${r.reason}` : '' }}.
        {{ __('It stays paused until someone resumes or moves it.') }}
      </p>
      <div v-if="r.actions.length" class="mt-2 flex flex-wrap gap-1.5">
        <Button
          v-for="a in r.actions"
          :key="a"
          size="sm"
          :variant="a === r.actions[0] ? 'solid' : 'subtle'"
          :label="actionLabel(a, r)"
          :loading="busy === r.name + a"
          :disabled="!!busy"
          @click="act(r, a)"
        />
      </div>
    </div>

    <div v-if="offer" class="mt-3">
      <p class="text-xs leading-relaxed text-ink-gray-5">
        {{ __('Went quiet? Long-term texts that pick the conversation back up, until they reply.') }}
      </p>
      <p v-if="offer.lead_status === 'Future Follow Up' && !offer.open_tasks" class="mt-1 text-xs leading-relaxed text-ink-gray-5">
        {{ __('Future Follow Up: pick the date for the first text.') }}
      </p>
      <p v-if="offer.open_tasks" class="mt-1 text-xs leading-relaxed text-ink-gray-5">
        {{ __('This lead has {0} open task(s). Start later to keep them and begin the texts after.', [offer.open_tasks]) }}
      </p>
      <div class="mt-2 flex flex-wrap items-center gap-1.5">
        <Button
          size="sm"
          :variant="laterFirst ? 'subtle' : 'solid'"
          :label="__('Move to {0}', [offer.sequence])"
          :loading="busy === 'nudges'"
          :disabled="!!busy"
          @click="startNudges()"
        />
        <Button
          v-if="!laterOpen"
          size="sm"
          :variant="laterFirst ? 'solid' : 'subtle'"
          :label="__('Start later…')"
          :disabled="!!busy"
          @click="laterOpen = true"
        />
      </div>
      <div v-if="laterOpen" class="mt-2 flex flex-wrap items-center gap-1.5">
        <span class="text-xs text-ink-gray-5">{{ __('First text on') }}</span>
        <FormControl v-model="startOn" type="date" size="sm" class="w-36" :min="tomorrow" />
        <Button
          size="sm"
          variant="solid"
          :label="__('Start on {0}', [dayLabel(startOn)])"
          :loading="busy === 'nudges-later'"
          :disabled="!!busy || !startOn || startOn < tomorrow"
          @click="startNudges(startOn)"
        />
      </div>
    </div>

    <div v-if="past.length" class="mt-3 flex flex-col gap-1">
      <div
        v-for="r in past"
        :key="r.name"
        class="flex items-center justify-between gap-2 text-xs text-ink-gray-5"
        :title="r.fits === false ? __('Runs for leads in {0}', [r.runs_in.join(', ')]) : r.last_log"
      >
        <span class="truncate">{{ r.sequence }} · {{ progressLabel(r) }}</span>
        <span class="flex shrink-0 items-center gap-1.5">
          {{ __(r.status) }}
          <Button
            v-if="r.actions.includes('resume')"
            size="sm"
            variant="subtle"
            :label="__('Resume')"
            :loading="busy === r.name + 'resume'"
            :disabled="!!busy"
            @click="act(r, 'resume')"
          />
        </span>
      </div>
    </div>
  </div>
</template>

<script setup>
import { Badge, Button, FeatherIcon, FormControl, call, dayjs, toast } from 'frappe-ui'
import { computed, ref, watch } from 'vue'
import { formatDate } from '@/utils'

const props = defineProps({
  lead: { type: String, required: true },
})

const rows = ref([])
const offer = ref(null)
const busy = ref('')
const laterOpen = ref(false)
// a Future Follow Up lead or one with open tasks: the texts should wait
const laterFirst = computed(() => !!offer.value && (offer.value.open_tasks > 0 || offer.value.lead_status === 'Future Follow Up'))
const startOn = ref('')
const tomorrow = dayjs().add(1, 'day').format('YYYY-MM-DD')

// a sequence that doesn't run in the lead's current status is history here
const isLive = (r) => ['Active', 'Paused'].includes(r.status) && r.fits !== false
const live = computed(() => rows.value.filter(isLive))
const past = computed(() => rows.value.filter((r) => !isLive(r)))

async function load() {
  try {
    rows.value = (await call('crm.api.sequence_lead.for_lead', { lead: props.lead })) || []
  } catch (e) {
    rows.value = []
  }
  await loadOffer()
}

async function loadOffer() {
  try {
    offer.value = (await call('crm.api.sequence_lead.nudge_offer', { lead: props.lead })) || null
  } catch (e) {
    offer.value = null
  }
  laterOpen.value = false
  startOn.value = offer.value?.suggested_start || ''
}

function dayLabel(d) {
  return d ? dayjs(d).format('MMM D') : ''
}

async function startNudges(later) {
  const o = offer.value
  let msg
  if (later) {
    msg = __('Start {0} for this lead with the first text on {1}? Then weekly for a month, then monthly, until they reply. Open tasks stay as they are.', [o.sequence, dayLabel(later)])
  } else {
    msg = __('Start {0} for this lead? They get an automatic text every week for a month, then monthly, until they reply. It comes off the Today board.', [o.sequence])
    if (o.open_tasks) {
      msg += ' ' + __('The {0} open task(s) on this lead will be canceled.', [o.open_tasks])
    }
  }
  if (!window.confirm(msg)) return
  busy.value = later ? 'nudges-later' : 'nudges'
  try {
    const args = { lead: props.lead }
    if (later) args.start_on = later
    rows.value = await call('crm.api.sequence_lead.start_nudges', args)
    await loadOffer()
    toast.success(later ? __('{0} starts {1}', [o.sequence, dayLabel(later)]) : __('Moved to {0}', [o.sequence]))
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not start the sequence'))
  } finally {
    busy.value = ''
  }
}
watch(() => props.lead, load, { immediate: true })

function theme(status) {
  return { Active: 'green', Paused: 'orange', Completed: 'blue', Stopped: 'gray' }[status] || 'gray'
}

function progressLabel(r) {
  if (!r.total) return ''
  return __('Step {0} of {1} done', [r.done, r.total])
}

function when(d) {
  return formatDate(d, 'MMM D, h:mm a')
}

function actionLabel(a, r) {
  return {
    move_next: __('Move to {0}', [r.then_enroll]),
    resume: __('Resume'),
    pause: __('Pause'),
    stop: __('Stop'),
  }[a]
}

async function act(r, a) {
  if (a === 'stop' && !window.confirm(__('Stop {0} for this lead? You can resume it later from this card.', [r.sequence]))) return
  busy.value = r.name + a
  try {
    rows.value = await call('crm.api.sequence_lead.set_state', { enrollment: r.name, action: a })
    await loadOffer()
    toast.success(
      a === 'move_next' ? __('Moved to {0}', [r.then_enroll]) : a === 'resume' ? __('{0} resumed', [r.sequence]) : __('Sequence updated'),
    )
  } catch (e) {
    toast.error(e.messages?.[0] || __('Could not update the sequence'))
  } finally {
    busy.value = ''
  }
}
</script>
