// Extractive, not a condition grade: marketing text (and negated phrases) is
// evidence to review, never proof of renovation or condition at the sale date.
const TOPICS = [
  { key: 'repairs', label: 'Repair / as-is wording', pattern: /\b(as[- ]is|tlc|needs?\s+(?:work|repair\w*|updat\w*|renovat\w*)|fixer|handyman|investor special|rehab|gutted|fire damage|water damage|foundation|disrepair|cash only)\b/i },
  { key: 'updates', label: 'Update-related wording', pattern: /\b(renovat\w*|remodel\w*|updat\w*|upgrad\w*|moderniz\w*|new\s+(?:kitchen|bath\w*|cabinet\w*|counter\w*|floor\w*|appliance\w*)|move[- ]in ready|turn[- ]?key)\b/i },
  { key: 'systems', label: 'Maintenance / system wording', pattern: /\b(roof|furnace|hvac|boiler|electrical|plumbing|water heater|windows|well[- ]maintained|original|dated)\b/i },
]

export function compConditionSummary(description) {
  const text = typeof description === 'string' ? description.trim() : ''
  if (!text) return { text: 'Condition unknown — no listing description available.', quotes: [] }
  // Scan the entire description, not just its first 600 characters. Preserve
  // whole sentences, including negation and dates; quotes are literal excerpts.
  const segmenter = new Intl.Segmenter('en', { granularity: 'sentence' })
  const sentences = text.split(/\r?\n/).flatMap(line =>
    [...segmenter.segment(line)].map(part => part.segment),
  )
  const quotes = []
  const topics = new Set()
  const seen = new Set()
  for (const topic of TOPICS) {
    const matches = sentences.map(s => s.trim()).filter(s => topic.pattern.test(s))
    if (!matches.length) continue
    topics.add(topic.key)
    // One representative sentence per topic; do not repeat the same sentence.
    const quote = matches.find(s => !seen.has(s))
    if (quote) {
      seen.add(quote)
      quotes.push({ topic: topic.label, text: quote })
    }
  }
  const summary = topics.has('repairs') && topics.has('updates')
    ? 'Listing contains both update-related and repair / as-is wording. Verify the scope of work.'
    : topics.has('repairs')
      ? 'Listing contains repair / as-is wording. Verify the scope of work.'
      : topics.has('updates')
        ? 'Listing discusses updates. Renovation level is not verified.'
        : topics.has('systems')
          ? 'Listing mentions maintenance, systems or older features. Overall condition is not verified.'
          : 'Condition unknown — no specific condition clues found in the description.'
  return { text: summary, quotes }
}
