import assert from 'node:assert/strict'
import test from 'node:test'
import { compConditionSummary as summarize } from './compCondition.js'

test('missing and non-string descriptions are unknown', () => {
  for (const text of [null, undefined, '', '  ', {}]) {
    assert.match(summarize(text).text, /Condition unknown/)
    assert.deepEqual(summarize(text).quotes, [])
  }
})
test('scans past the old 600 character excerpt and preserves exact evidence', () => {
  const description = 'Great location. '.repeat(60) + 'Kitchen renovated in 2024. New roof in 2023.'
  const result = summarize(description)
  assert.match(result.text, /discusses updates/)
  assert.deepEqual(result.quotes.map(q => q.text), ['Kitchen renovated in 2024.', 'New roof in 2023.'])
  for (const quote of result.quotes) assert.ok(description.includes(quote.text))
})
test('mixed evidence is not collapsed into a renovated grade', () => {
  const result = summarize('New kitchen cabinets! Sold as-is; basement needs repairs.')
  assert.match(result.text, /both update-related and repair/)
  assert.equal(result.quotes.length, 2)
})
test('keeps negation and dates, without asserting renovation happened', () => {
  const result = summarize('Kitchen has not been updated since 1980.')
  assert.equal(result.quotes[0].text, 'Kitchen has not been updated since 1980.')
  assert.match(result.text, /not verified/)
})
test('no condition clues is unknown, not dated', () => {
  assert.match(summarize('Close to schools and shopping. Large yard.').text, /Condition unknown/)
})
test('sentences matching several topics are not quoted twice', () => {
  const result = summarize('Renovated kitchen, new roof, sold as-is.')
  assert.equal(result.quotes.length, 1)
  assert.match(result.text, /both/)
})
test('needs updating is flagged for review', () => {
  assert.match(summarize('This home needs updating.').text, /repair \/ as-is/)
})
test('decimal numbers stay with their context', () => {
  const result = summarize('Roof is 2.5 years old. Great location.')
  assert.equal(result.quotes[0].text, 'Roof is 2.5 years old.')
})
test('newlines and unterminated final sentences are retained', () => {
  const result = summarize('Beautiful lot\nOriginal windows\nNew kitchen')
  assert.deepEqual(result.quotes.map(q => q.text), ['New kitchen', 'Original windows'])
})
