import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { computed, reactive } from 'vue'

// Exercise the calculator's actual reactive source/role math without a backend.
const source = readFileSync(new URL('../src/components/CompOfferCalc.vue', import.meta.url), 'utf8')
const math = source.slice(source.indexOf('const LIVE_STATES ='), source.indexOf('const suggestedArv ='))
const props = { comps: [
  { name: 'sold', listing_state: 'sold', price: 100000, square_footage: 1000 },
  { name: 'pending', listing_state: 'pending', price: 200000, square_footage: 1000 },
  { name: 'listed', listing_state: 'for_sale', price: 300000, square_footage: 1000 },
  { name: 'auction', listing_state: 'auction', price: 400000, square_footage: 1000 },
] }
const kind = reactive({ value: 'cash' })
const books = reactive({ cash: { arvFrom: 'all', s: [{ arv: 0 }, { arv: 0 }] } })
const tableComps = computed(() => props.comps)
const calc = new Function('computed', 'reactive', 'props', 'kind', 'books', 'tableComps', 'sqft',
  'compState', 'compKey', 'compRoleDefault', '__', 'lastSoft',
  `${math}\nreturn { groups, arvSource, useArvFrom, roleStats, roleEdits }`,
)(computed, reactive, props, kind, books, tableComps, { value: 1000 },
  c => c.listing_state, c => c.name, () => 'both', s => s, {})

assert.equal(calc.groups.value.all.arv, 250000)
assert.equal(calc.groups.value.sold.arv, 100000)
assert.equal(calc.groups.value.sold_pending.arv, 150000)
assert.equal(calc.groups.value.pending.arv, 200000)
assert.equal(calc.groups.value.live.arv, 300000)
for (const [key, expected] of [['sold_pending', 150000], ['pending', 200000], ['all', 250000]]) {
  calc.useArvFrom(key)
  assert.equal(calc.arvSource.value, key)
  assert.deepEqual(books.cash.s.map(c => c.arv), [expected, expected])
  assert.equal(calc.roleStats.value.arv.arv, expected)
  assert.equal(calc.roleStats.value.asis.arv, expected)
}
// Condition-role overrides remain authoritative; no accidental as-is/ARV mixing.
calc.roleEdits.pending = 'asis'
assert.equal(calc.groups.value.sold_pending.arv, 100000)
assert.equal(calc.groups.value.pending.n, 0)
calc.useArvFrom('sold_pending')
assert.equal(calc.roleStats.value.arv.arv, 100000)
assert.equal(calc.roleStats.value.asis.arv, 150000)
calc.useArvFrom('pending')
assert.equal(calc.arvSource.value, 'all')
calc.roleEdits.pending = 'both'
assert.equal(calc.arvSource.value, 'pending')
assert.equal(calc.groups.value.pending.arv, 200000)
console.log('Comp value sources: pending, sold + pending, all, both columns, role overrides and fallback passed')
