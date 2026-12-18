export function zillowUrl(address) {
  const slug = String(address || '')
    .replace(/[^A-Za-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
  return slug ? `https://www.zillow.com/homes/${slug}_rb/` : ''
}

// Only observed listing URLs qualify as direct links. Old caches and an older
// Redfin service legitimately lack them; never invent a listing ID from an address.
export function providerLink(provider, address, listingUrl) {
  const host = { Redfin: 'www.redfin.com', Realtor: 'www.realtor.com' }[provider]
  if (!host) return null
  try {
    const url = new URL(listingUrl || '', `https://${host}`)
    const listingPath = provider === 'Redfin'
      ? /\/home\/\d+\/?$/.test(url.pathname)
      : url.pathname.startsWith('/realestateandhomes-detail/')
    if (listingUrl && listingPath && ['http:', 'https:'].includes(url.protocol) &&
        [host, host.slice(4)].includes(url.hostname) && !url.username && !url.password) {
      url.protocol = 'https:'
      return { label: provider, href: url.href }
    }
  } catch { /* Invalid provider URL falls back to an explicitly named Google search. */ }
  const query = String(address || '').trim()
  return query ? {
    label: `Google ${provider}`,
    href: `https://www.google.com/search?q=${encodeURIComponent(`site:${host.slice(4)} ${query}`)}`,
  } : null
}

export function propertySearchAddress(property) {
  let address = String(property?.address || '').trim()
  if (!address) return ''
  const words = (value) => ` ${value.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()} `
  for (const part of [property?.city, property?.state, property?.zip]) {
    const value = String(part || '').trim()
    if (value && !words(address).includes(words(value))) address += `, ${value}`
  }
  return address
}

// Lead street/locality are separate fields, though older imports can contain
// the entire address in property_address. Reuse the duplicate-safe formatter.
export function leadSearchAddress(lead) {
  return propertySearchAddress({
    address: lead?.property_address,
    city: lead?.property_city,
    state: lead?.property_state,
    zip: lead?.property_zip,
  })
}

// Mirrors crm.api.address_resolve.address_incomplete: a street with no city
// and no ZIP anywhere (a Facebook form answer like "1204 3rd st"). The seller
// confirms it; a map match on a bare street is a guess.
// The lead's house on Zillow, searched by the FULL address as the comps page
// does. A bare street ("308 W Main St") lands Zillow on some other town's
// 308 W Main St (Exe, 2026-12-18, CRM-LEAD-2026-02347). Not the stamped
// zillow_zpid: a wrong-house match the comps page rejects keeps its stamp.
export function leadZillowUrl(lead) {
  return zillowUrl(leadSearchAddress(lead))
}

export function addressIncomplete(lead) {
  const street = String(lead?.property_address || '').trim()
  if (!/^\d+[A-Za-z]?\s+\S/.test(street)) return false
  if (String(lead?.property_city || '').trim() || String(lead?.property_zip || '').trim()) return false
  return !street.includes(',') && !/\b\d{5}(?:-\d{4})?\s*$/.test(street)
}

export function mapsUrl(address) {
  return address
    ? `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(address)}`
    : ''
}
