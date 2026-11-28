import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildCatalogUrl,
  buildCuratorUrl,
  buildSettingsUrl,
  buildTitleUrl,
  parseAppRoute,
  parseCatalogQuery,
} from './router';

test('parses root catalog route with tab, year range, search query, and sort', () => {
  const route = parseAppRoute('/', '?tab=anime&year=2020-2026&q=Re%3AZero&sort=rating');
  assert.equal(route.name, 'catalog');
  if (route.name === 'catalog') {
    assert.equal(route.query.tab, 'ANIME');
    assert.equal(route.query.yearRange, '2020_2026');
    assert.equal(route.query.year, '');
    assert.equal(route.query.q, 'Re:Zero');
    assert.equal(route.query.sort, 'rating');
  }
});

test('round-trips catalog URL state cleanly without default clutter', () => {
  assert.equal(buildCatalogUrl({}), '/');
  const url = buildCatalogUrl({
    tab: 'ANIME',
    yearRange: '2020_2026',
    q: 'Fate/stay night',
    sort: 'popular',
  });
  assert.equal(url, '/?tab=anime&year=2020-2026&q=Fate%2Fstay+night&sort=popular');
  const parsed = parseCatalogQuery(url.slice(1));
  assert.equal(parsed.tab, 'ANIME');
  assert.equal(parsed.yearRange, '2020_2026');
  assert.equal(parsed.q, 'Fate/stay night');
  assert.equal(parsed.sort, 'popular');
});

test('parses exact 4-digit year filter and list status', () => {
  const parsed = parseCatalogQuery('?tab=lists&year=2024&list=completed');
  assert.equal(parsed.tab, 'LISTS');
  assert.equal(parsed.year, '2024');
  assert.equal(parsed.yearRange, 'all');
  assert.equal(parsed.listStatus, 'COMPLETED');
});

test('parses and builds /title/:source/:externalId routes with encoded characters', () => {
  const url = buildTitleUrl({
    title_id: 'ttl_123',
    provider_key: 'tmdb_catalog',
    external_id: 'movie/550',
  });
  assert.equal(url, '/title/tmdb_catalog/movie%2F550');
  const route = parseAppRoute(url);
  assert.deepEqual(route, {
    name: 'title',
    source: 'tmdb_catalog',
    externalId: 'movie/550',
  });
});

test('parses /curator and /settings routes with sub-tabs', () => {
  assert.deepEqual(parseAppRoute('/curator'), { name: 'curator', tab: 'sources' });
  assert.deepEqual(parseAppRoute('/curator', '?tab=remote'), { name: 'curator', tab: 'remote' });
  assert.equal(buildCuratorUrl('sources'), '/curator');
  assert.equal(buildCuratorUrl('tv'), '/curator?tab=tv');

  assert.deepEqual(parseAppRoute('/settings'), { name: 'settings', section: 'devices' });
  assert.deepEqual(parseAppRoute('/settings', '?section=cache'), { name: 'settings', section: 'cache' });
  assert.deepEqual(parseAppRoute('/settings', '?section=content'), { name: 'settings', section: 'content' });
  assert.deepEqual(parseAppRoute('/settings', '?section=network'), { name: 'settings', section: 'network' });
  assert.deepEqual(parseAppRoute('/settings', '?section=torrents'), { name: 'settings', section: 'torrents' });
  assert.equal(buildSettingsUrl('devices'), '/settings');
  assert.equal(buildSettingsUrl('profiles'), '/settings?section=profiles');
  assert.equal(buildSettingsUrl('content'), '/settings?section=content');
  assert.equal(buildSettingsUrl('network'), '/settings?section=network');
  assert.equal(buildSettingsUrl('torrents'), '/settings?section=torrents');
});

test('round-trips language, playableOnly, upcomingOnly, and catalogMode filters in catalog URL', () => {
  const url = buildCatalogUrl({
    tab: 'MOVIE',
    lang: 'eu',
    playableOnly: false,
    upcomingOnly: true,
    catalogMode: 'all',
  });
  assert.equal(url, '/?tab=movie&lang=eu&playable=0&upcoming=1&cmode=all');
  const parsed = parseCatalogQuery(url.slice(1));
  assert.equal(parsed.tab, 'MOVIE');
  assert.equal(parsed.lang, 'eu');
  assert.equal(parsed.playableOnly, false);
  assert.equal(parsed.upcomingOnly, true);
  assert.equal(parsed.catalogMode, 'all');
});

