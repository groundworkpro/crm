import assert from 'node:assert/strict'
import { pushRecent, MAX_RECENT } from '../src/composables/openLeads.js'

let list = []
for (let i = 0; i < 12; i++) list = pushRecent(list, `L${i}`, i)
assert.equal(list.length, MAX_RECENT)
assert.equal(list[0].name, 'L11')
list = pushRecent(list, 'L5', 99)
assert.deepEqual(list.slice(0, 2).map((r) => r.name), ['L5', 'L11'])
assert.equal(list.filter((r) => r.name === 'L5').length, 1)
assert.equal(pushRecent(list, '', 1), list)
assert.deepEqual(pushRecent([null, { at: 1 }], 'A', 2), [{ name: 'A', at: 2 }])
console.log('open-leads ok')
