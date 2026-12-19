/** Local, canonical presentation registry. Does not select or configure adapters. */
const providers: Record<string, { label: string; asset: string }> = {
  hubspot: { label: 'HubSpot', asset: 'hubspot' },
  salesforce: { label: 'Salesforce', asset: 'salesforce' },
  zoho: { label: 'Zoho', asset: 'zoho' },
  pipedrive: { label: 'Pipedrive', asset: 'pipedrive' },
  googlesheets: { label: 'Google Sheets', asset: 'googlesheets' },
  excel: { label: 'Microsoft Excel', asset: 'microsoftexcel' },
  plivo: { label: 'Plivo', asset: 'plivo' },
  whatsapp: { label: 'WhatsApp', asset: 'whatsapp' },
  googlecalendar: { label: 'Google Calendar', asset: 'googlecalendar' },
  google: { label: 'Google', asset: 'google' },
};
export function providerKey(name: string) {
  const key = name.toLowerCase().replace(/[^a-z0-9]/g, '');
  return ({ microsoftexcel: 'excel', sheets: 'googlesheets', zohocrm: 'zoho', customrestapi: 'customapi' } as Record<string, string>)[key] ?? key;
}
export function providerPresentation(name: string) {
  const key = providerKey(name);
  const brand = providers[key];
  return { key, label: brand?.label ?? ({ csv: 'CSV file', customapi: 'Custom REST API', crm: 'CRM', calendar: 'Calendar', telephony: 'Telephony', mock: 'Mock adapter', llm: 'Language model', tts: 'Voice synthesis', stt: 'Speech recognition' } as Record<string, string>)[key] ?? name.replace(/[_-]/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase()), src: brand ? `/brands/${brand.asset}.svg` : null };
}
