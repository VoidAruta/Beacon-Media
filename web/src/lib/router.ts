import type { CatalogMode, CuratorTab, TitleCard, WebListStatus } from '../types';

export type CinemaSection =
  | 'HOME'
  | 'MOVIE'
  | 'SERIES'
  | 'ANIME'
  | 'DONGHUA'
  | 'DORAMA'
  | 'TV'
  | 'CALENDAR'
  | 'LISTS';

export type YearRangePreset = 'all' | '2020_2026' | '2010_2019' | 'before_2010';
export type CatalogSort = 'new' | 'popular' | 'rating';
export type SettingsSection = 'devices' | 'profiles' | 'content' | 'network' | 'torrents' | 'cache';

export interface CatalogQueryState {
  tab: CinemaSection;
  yearRange: YearRangePreset;
  year: string;
  q: string;
  sort: CatalogSort;
  listStatus: Exclude<WebListStatus, 'NONE'>;
  lang?: string;
  playableOnly?: boolean;
  upcomingOnly?: boolean;
  catalogMode?: CatalogMode;
}

export type AppRoute =
  | { name: 'catalog'; query: CatalogQueryState }
  | { name: 'anime' }
  | { name: 'title'; source?: string; externalId?: string; titleId?: string }
  | { name: 'curator'; tab: CuratorTab }
  | { name: 'settings'; section: SettingsSection };

const TAB_TO_SLUG: Record<CinemaSection, string> = {
  HOME: 'home',
  MOVIE: 'movie',
  SERIES: 'series',
  ANIME: 'anime',
  DONGHUA: 'donghua',
  DORAMA: 'dorama',
  TV: 'tv',
  CALENDAR: 'calendar',
  LISTS: 'lists',
};

const SLUG_TO_TAB: Record<string, CinemaSection> = {
  home: 'HOME',
  movie: 'MOVIE',
  movies: 'MOVIE',
  series: 'SERIES',
  anime: 'ANIME',
  donghua: 'DONGHUA',
  dorama: 'DORAMA',
  tv: 'TV',
  calendar: 'CALENDAR',
  lists: 'LISTS',
};

const YEAR_RANGE_TO_QUERY: Record<YearRangePreset, string> = {
  all: '',
  '2020_2026': '2020-2026',
  '2010_2019': '2010-2019',
  before_2010: 'before-2010',
};

const VALID_LIST_TABS = new Set<Exclude<WebListStatus, 'NONE'>>([
  'WATCHING',
  'PLANNED',
  'COMPLETED',
  'ON_HOLD',
  'DROPPED',
]);

const VALID_CURATOR_TABS = new Set<CuratorTab>(['remote', 'profile', 'tv', 'sources']);
const VALID_SETTINGS_SECTIONS = new Set<SettingsSection>([
  'devices',
  'profiles',
  'content',
  'network',
  'torrents',
  'cache',
]);

export function defaultCatalogQuery(): CatalogQueryState {
  return {
    tab: 'HOME',
    yearRange: 'all',
    year: '',
    q: '',
    sort: 'new',
    listStatus: 'WATCHING',
    lang: '',
    playableOnly: true,
    upcomingOnly: false,
    catalogMode: undefined,
  };
}

export function parseCatalogQuery(search: string): CatalogQueryState {
  const sp = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
  const rawTab = (sp.get('tab') || '').trim().toLowerCase();
  const tab: CinemaSection = SLUG_TO_TAB[rawTab] || 'HOME';

  const rawYear = (sp.get('year') || '').trim();
  let yearRange: YearRangePreset = 'all';
  let year = '';
  if (rawYear === '2020-2026' || rawYear === '2020_2026') {
    yearRange = '2020_2026';
  } else if (rawYear === '2010-2019' || rawYear === '2010_2019') {
    yearRange = '2010_2019';
  } else if (rawYear === 'before-2010' || rawYear === 'before_2010') {
    yearRange = 'before_2010';
  } else if (/^\d{4}$/.test(rawYear)) {
    year = rawYear;
  }

  const rawSort = (sp.get('sort') || '').trim().toLowerCase();
  const sort: CatalogSort =
    rawSort === 'popular' || rawSort === 'rating' || rawSort === 'new' ? rawSort : 'new';

  const rawList = (sp.get('list') || '').trim().toUpperCase() as Exclude<WebListStatus, 'NONE'>;
  const listStatus: Exclude<WebListStatus, 'NONE'> = VALID_LIST_TABS.has(rawList)
    ? rawList
    : 'WATCHING';

  const q = sp.get('q') || '';
  const lang = (sp.get('lang') || '').trim().toLowerCase();
  const rawPlayable = sp.get('playable');
  const playableOnly = rawPlayable === '0' || rawPlayable === 'false' ? false : true;
  const rawUpcoming = sp.get('upcoming');
  const upcomingOnly = rawUpcoming === '1' || rawUpcoming === 'true';
  const rawCmode = (sp.get('cmode') || '').trim().toLowerCase();
  const catalogMode: CatalogMode | undefined =
    rawCmode === 'playable_only' || rawCmode === 'smart' || rawCmode === 'all'
      ? (rawCmode as CatalogMode)
      : undefined;

  return { tab, yearRange, year, q, sort, listStatus, lang, playableOnly, upcomingOnly, catalogMode };
}

export function buildCatalogUrl(state: Partial<CatalogQueryState>): string {
  const merged: CatalogQueryState = { ...defaultCatalogQuery(), ...state };
  const sp = new URLSearchParams();

  if (merged.tab !== 'HOME') {
    sp.set('tab', TAB_TO_SLUG[merged.tab]);
  }
  if (merged.year && /^\d{4}$/.test(merged.year)) {
    sp.set('year', merged.year);
  } else if (merged.yearRange !== 'all') {
    sp.set('year', YEAR_RANGE_TO_QUERY[merged.yearRange]);
  }
  if (merged.q.trim()) {
    sp.set('q', merged.q.trim());
  }
  if (merged.sort !== 'new') {
    sp.set('sort', merged.sort);
  }
  if (merged.tab === 'LISTS' && merged.listStatus !== 'WATCHING') {
    sp.set('list', merged.listStatus.toLowerCase());
  }
  if (merged.lang && merged.lang.trim()) {
    sp.set('lang', merged.lang.trim().toLowerCase());
  }
  if (merged.playableOnly === false) {
    sp.set('playable', '0');
  }
  if (merged.upcomingOnly) {
    sp.set('upcoming', '1');
  }
  if (merged.catalogMode) {
    sp.set('cmode', merged.catalogMode);
  }

  const qs = sp.toString();
  return qs ? `/?${qs}` : '/';
}

export function buildTitleUrl(card: Pick<TitleCard, 'title_id' | 'provider_key' | 'source_id' | 'external_id'>): string {
  const src = card.provider_key || card.source_id || 'local';
  const ext = card.external_id || card.title_id;
  return `/title/${encodeURIComponent(src)}/${encodeURIComponent(ext)}`;
}

export function buildAnimeUrl(): string {
  return '/anime';
}

export function buildCuratorUrl(tab: CuratorTab = 'sources'): string {
  if (tab === 'sources') return '/curator';
  return `/curator?tab=${encodeURIComponent(tab)}`;
}

export function buildSettingsUrl(section: SettingsSection = 'devices'): string {
  if (section === 'devices') return '/settings';
  return `/settings?section=${encodeURIComponent(section)}`;
}

export function parseAppRoute(pathname: string, search = ''): AppRoute {
  const cleanPath = (pathname || '/').replace(/\/+$/, '') || '/';
  const sp = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);

  const m2 = cleanPath.match(/^\/title\/([^/]+)\/(.+)$/);
  if (m2) {
    return {
      name: 'title',
      source: decodeURIComponent(m2[1]),
      externalId: decodeURIComponent(m2[2]),
    };
  }

  const m1 = cleanPath.match(/^\/title\/([^/]+)$/);
  if (m1) {
    return {
      name: 'title',
      titleId: decodeURIComponent(m1[1]),
    };
  }

  if (cleanPath === '/anime' || cleanPath.startsWith('/anime/')) {
    return { name: 'anime' };
  }

  if (cleanPath === '/curator' || cleanPath.startsWith('/curator/')) {
    const rawTab = (sp.get('tab') || '').trim().toLowerCase() as CuratorTab;
    const tab: CuratorTab = VALID_CURATOR_TABS.has(rawTab) ? rawTab : 'sources';
    return { name: 'curator', tab };
  }

  if (cleanPath === '/settings' || cleanPath.startsWith('/settings/')) {
    const rawSec = (sp.get('section') || '').trim().toLowerCase() as SettingsSection;
    const section: SettingsSection = VALID_SETTINGS_SECTIONS.has(rawSec) ? rawSec : 'devices';
    return { name: 'settings', section };
  }

  // Backward compatibility for ?mode=curator
  if (sp.get('mode') === 'curator') {
    const rawTab = (sp.get('tab') || '').trim().toLowerCase() as CuratorTab;
    const tab: CuratorTab = VALID_CURATOR_TABS.has(rawTab) ? rawTab : 'remote';
    return { name: 'curator', tab };
  }

  return {
    name: 'catalog',
    query: parseCatalogQuery(search),
  };
}
