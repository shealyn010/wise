// Called only by an explicit user click. Existing sites are never added again.
export async function openBrowserSite(domain, get, post) {
  const { sites } = await get('/api/browser/sites');
  const site = sites.find(s => s.domain === domain || domain.endsWith('.' + s.domain)) || await post('/api/browser/sites', { domain });
  const result = await post(`/api/browser/sites/${site.id}/window`);
  site.extension = !!result?.extension;
  return site;
}
