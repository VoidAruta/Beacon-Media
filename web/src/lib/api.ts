import type {
  AuthFailureRecord,
  AuthStatus,
  CacheDirCheckResult,
  CachedEpisodeRecord,
  CacheScanResult,
  CacheSettingsInfo,
  CinemaCalendarData,
  CinemaCatalogData,
  CinemaHomeData,
  ContentFilterSettings,
  DeduplicateResult,
  DeviceInfo,
  DiagnosticRecord,
  MatchCandidatesResponse,
  MatchOverridePayload,
  MediaSourceInfo,
  MetadataSyncResult,
  PairedDeviceType,
  ProfileHistoryData,
  ProviderSearchStatus,
  ProviderTypeMeta,
  ProxyMode,
  ProxyProfile,
  ProxyTestResult,
  ResolvedPlayback,
  SourceProviderKey,
  SourceRole,
  SourcesExportBundle,
  SourcesImportResult,
  SourceSyncResult,
  SourceTestResult,
  SourceTestSearchResult,
  StremioValidateResult,
  SystemMetrics,
  TitleDetail,
  TitlePlaybackPref,
  TitleStreamsInfo,
  TorrentResolveResult,
  TorrentSearchResult,
  TorrServerSettings,
  TorrServerTestResult,
  TvCategoryInfo,
  TvChannelInfo,
  TvPlaylistInfo,
  WebListStatus,
  WebProfileInfo,
} from '../types';

export class ApiClientError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

const ACTIVE_PROFILE_STORAGE_KEY = 'beacon_active_profile_id';
const REMUX_SESSION_STORAGE_KEY = 'beacon_remux_session_id';
let activeProfileIdState: string | null = null;
let remuxSessionIdState: string | null = null;

export function getRemuxSessionId(): string {
  if (remuxSessionIdState) return remuxSessionIdState;
  if (typeof window !== 'undefined') {
    try {
      const existing = window.sessionStorage.getItem(REMUX_SESSION_STORAGE_KEY);
      if (existing && /^[a-zA-Z0-9_-]{6,64}$/.test(existing)) {
        remuxSessionIdState = existing;
        return existing;
      }
    } catch {
      // ignore storage restrictions
    }
  }
  const randomPart =
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID().replace(/-/g, '').slice(0, 16)
      : `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  remuxSessionIdState = `web_${randomPart}`;
  if (typeof window !== 'undefined') {
    try {
      window.sessionStorage.setItem(REMUX_SESSION_STORAGE_KEY, remuxSessionIdState);
    } catch {
      // ignore storage restrictions
    }
  }
  return remuxSessionIdState;
}

export function appendRemuxSessionId(url: string, sessionId?: string): string {
  if (!url || !/\/torrents\/remux(?:[/?#]|$)/.test(url)) return url;
  const sid = (sessionId || getRemuxSessionId()).replace(/[^a-zA-Z0-9_-]/g, '').slice(0, 64);
  if (!sid) return url;
  if (/[?&]session_id=/.test(url)) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}session_id=${encodeURIComponent(sid)}`;
}

export function getActiveProfileId(): string | null {
  if (activeProfileIdState) return activeProfileIdState;
  if (typeof window !== 'undefined') {
    try {
      const saved = window.localStorage.getItem(ACTIVE_PROFILE_STORAGE_KEY);
      if (saved && saved.trim()) {
        activeProfileIdState = saved.trim();
        return activeProfileIdState;
      }
    } catch {
      // ignore storage errors
    }
  }
  return null;
}

export function setActiveProfileId(profileId: string | null): void {
  activeProfileIdState = profileId && profileId.trim() ? profileId.trim() : null;
  if (typeof window !== 'undefined') {
    try {
      if (activeProfileIdState) {
        window.localStorage.setItem(ACTIVE_PROFILE_STORAGE_KEY, activeProfileIdState);
      } else {
        window.localStorage.removeItem(ACTIVE_PROFILE_STORAGE_KEY);
      }
    } catch {
      // ignore storage errors
    }
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers || {});
  headers.set('X-Requested-With', 'XMLHttpRequest');
  const currentPid = getActiveProfileId();
  if (currentPid && !headers.has('X-Profile-Id')) {
    headers.set('X-Profile-Id', currentPid);
  }
  if (init?.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const resp = await fetch(url, {
    ...init,
    credentials: 'same-origin',
    headers,
  });

  if (!resp.ok) {
    let code = 'HTTP_ERROR';
    let msg = `Ошибка сервера (${resp.status})`;
    try {
      const errBody = await resp.json();
      if (errBody?.error) {
        code = errBody.error.code || code;
        msg = errBody.error.message || msg;
      }
    } catch {
      // ignore parse failure
    }
    throw new ApiClientError(resp.status, code, msg);
  }
  return resp.json() as Promise<T>;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (!seconds || seconds < 0 || !Number.isFinite(seconds)) return '0:00';
  const total = Math.floor(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }
  return `${m}:${String(s).padStart(2, '0')}`;
}

export function formatShortDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('ru-RU', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export const LIST_STATUS_LABELS: Record<WebListStatus, string> = {
  NONE: 'Не в списке',
  WATCHING: 'Смотрю',
  PLANNED: 'В планах',
  COMPLETED: 'Просмотрено',
  ON_HOLD: 'Отложено',
  DROPPED: 'Брошено',
};

export const KIND_LABELS: Record<string, string> = {
  ALL: 'Все миры',
  MOVIE: 'Фильмы',
  SERIES: 'Сериалы',
  ANIME: 'Аниме',
  DONGHUA: 'Донхуа',
  DORAMA: 'Дорамы',
};

export function getProxiedPosterUrl(
  src: string | null | undefined,
  size: 'w342' | 'w500' | 'w780' | 'original' = 'w342',
): string | null {
  if (!src) return null;
  const trimmed = src.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith('/api/web/v1/media/poster')) return trimmed;
  if (!/^https?:\/\//i.test(trimmed)) return trimmed;
  const sp = new URLSearchParams({ url: trimmed, size });
  return `/api/web/v1/media/poster?${sp.toString()}`;
}

export const api = {
  // Auth
  getAuthStatus: () => requestJson<AuthStatus>('/api/web/v1/auth/status'),
  loginWithPin: (pin: string) =>
    requestJson<AuthStatus>('/api/web/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ pin }),
    }),
  logout: () =>
    requestJson<AuthStatus>('/api/web/v1/auth/logout', { method: 'POST' }),

  // Curator & Devices
  getDevices: (opts?: { castOnly?: boolean }) => {
    const qs = opts?.castOnly ? '?cast_only=true' : '';
    return requestJson<{ devices: DeviceInfo[]; auth_failures?: AuthFailureRecord[] }>(
      `/api/web/v1/devices${qs}`,
    );
  },
  createDevice: (body: {
    name: string;
    device_type?: PairedDeviceType;
    endpoint_or_client_id?: string;
    profile_id?: string;
    allow_cast?: boolean;
  }) =>
    requestJson<DeviceInfo>('/api/web/v1/devices', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  patchDevice: (
    deviceId: string,
    body: {
      device_name?: string;
      profile_id?: string;
      allow_cast?: boolean;
      device_type?: PairedDeviceType;
      endpoint_or_client_id?: string;
    },
  ) =>
    requestJson<{
      device_id: string;
      device_name: string;
      device_type: PairedDeviceType;
      endpoint_or_client_id: string;
      allow_cast: boolean;
      profile_id: string;
      profile_name: string;
    }>(`/api/web/v1/devices/${encodeURIComponent(deviceId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  deleteDevice: (deviceId: string) =>
    requestJson<{ deleted: boolean; device_id: string }>(
      `/api/web/v1/devices/${encodeURIComponent(deviceId)}`,
      { method: 'DELETE' },
    ),
  remotePlay: (
    deviceId: string,
    body: { title_id: string; episode_id?: string; position_sec?: number; force_interrupt?: boolean },
  ) =>
    requestJson<{ command_id: string; delivered: boolean; status: string; episode_id: string }>(
      `/api/web/v1/devices/${encodeURIComponent(deviceId)}/remote-play`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
  pinToTop: (deviceId: string, body: { title_id: string; badge_text?: string; ttl_hours?: number }) =>
    requestJson<{ pin_id: string; command_id: string; delivered: boolean }>(
      `/api/web/v1/devices/${encodeURIComponent(deviceId)}/pin`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
  syncDevice: (deviceId: string, scopes?: string[]) =>
    requestJson<{ command_id: string; delivered: boolean; scopes: string[] }>(
      `/api/web/v1/devices/${encodeURIComponent(deviceId)}/sync`,
      { method: 'POST', body: JSON.stringify(scopes ? { scopes } : {}) },
    ),

  getProfiles: () => requestJson<{ profiles: WebProfileInfo[] }>('/api/web/v1/profiles'),
  createProfile: (body: { display_name: string; ui_mode: 'senior_tv' | 'web_full' }) =>
    requestJson<{ profile_id: string; display_name: string; ui_mode: string; allowed_kinds: string[] }>(
      '/api/web/v1/profiles',
      { method: 'POST', body: JSON.stringify(body) },
    ),
  updateProfile: (
    profileId: string,
    body: {
      display_name?: string;
      ui_mode?: 'senior_tv' | 'web_full';
      allowed_kinds?: string[];
      content_filters_summary?: string;
      preferred_languages?: string[];
      require_ru_en_metadata?: boolean;
      prefer_anime_original_no_subs?: boolean;
      catalog_mode?: 'playable_only' | 'smart' | 'all';
    },
  ) =>
    requestJson<{
      profile_id: string;
      display_name: string;
      ui_mode: string;
      allowed_kinds: string[];
      preferred_languages?: string[];
      require_ru_en_metadata?: boolean;
      prefer_anime_original_no_subs?: boolean;
      catalog_mode?: 'playable_only' | 'smart' | 'all';
      content_filters_summary: string;
      updated_at: string;
    }>(`/api/web/v1/profiles/${encodeURIComponent(profileId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  getContentFilterSettings: () =>
    requestJson<ContentFilterSettings>('/api/web/v1/settings/content-filter'),
  updateContentFilterSettings: (body: {
    allowed_languages: string[];
    excluded_languages: string[];
    min_vote_count: number;
    min_popularity: number;
    require_ru_en_metadata: boolean;
  }) =>
    requestJson<ContentFilterSettings>('/api/web/v1/settings/content-filter', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  deleteProfile: (profileId: string) =>
    requestJson<{ deleted: boolean; profile_id: string; reassigned_to_profile_id: string }>(
      `/api/web/v1/profiles/${encodeURIComponent(profileId)}`,
      { method: 'DELETE' },
    ),
  getTitlePref: (profileId: string, titleId: string) =>
    requestJson<TitlePlaybackPref & { profile_id: string; title_id: string }>(
      `/api/web/v1/profiles/${encodeURIComponent(profileId)}/title-prefs/${encodeURIComponent(titleId)}`,
    ),
  saveTitlePref: (
    profileId: string,
    titleId: string,
    body: {
      studio_name?: string | null;
      audio_type?: 'DUB' | 'SUB' | 'ORIGINAL';
      max_height?: number;
      preferred_transport?: 'torrent' | 'http' | null;
      preferred_source_id?: string | null;
      preferred_info_hash?: string | null;
      prefer_transcode?: boolean;
    },
  ) =>
    requestJson<TitlePlaybackPref & { profile_id: string; title_id: string }>(
      `/api/web/v1/profiles/${encodeURIComponent(profileId)}/title-prefs/${encodeURIComponent(titleId)}`,
      { method: 'PUT', body: JSON.stringify(body) },
    ),
  getProfileHistory: (profileId: string) =>
    requestJson<ProfileHistoryData>(`/api/web/v1/profiles/${encodeURIComponent(profileId)}/history`),
  markWatched: (
    profileId: string,
    body: {
      title_id: string;
      mark_full_title?: boolean;
      up_to_season?: number | null;
      up_to_episode?: number | null;
      rating?: 'LIKED' | 'NEUTRAL' | 'DISLIKED' | null;
    },
  ) =>
    requestJson<{ watch_state: string; marked_episodes_count: number; tv_notified: boolean }>(
      `/api/web/v1/profiles/${encodeURIComponent(profileId)}/mark-watched`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
  resetOnboarding: (profileId: string) =>
    requestJson<{ onboarding_completed: boolean }>(
      `/api/web/v1/profiles/${encodeURIComponent(profileId)}/onboarding/reset`,
      { method: 'POST' },
    ),

  getDiagnostics: (deviceId?: string) => {
    const qs = deviceId ? `?device_id=${encodeURIComponent(deviceId)}` : '';
    return requestJson<{ items: DiagnosticRecord[] }>(`/api/web/v1/diagnostics${qs}`);
  },
  getSystemMetrics: () => requestJson<SystemMetrics>('/api/web/v1/system/metrics'),
  getSources: () =>
    requestJson<{ sources: MediaSourceInfo[]; provider_types?: Record<string, ProviderTypeMeta> }>(
      '/api/web/v1/sources',
    ),
  createSource: (body: {
    provider_key: SourceProviderKey;
    name: string;
    base_url?: string | null;
    rezka_url?: string | null;
    fallback_urls?: string[];
    rezka_fallback_urls?: string[];
    priority?: number;
    catalog_priority?: number;
    stream_priority?: number;
    enabled?: boolean;
    content_kinds?: string[];
    roles?: SourceRole[];
    config?: Record<string, unknown>;
    proxy_mode?: ProxyMode;
    proxy_profile_id?: string | null;
    proxy_media?: boolean;
  }) =>
    requestJson<MediaSourceInfo>('/api/web/v1/sources', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  patchSource: (
    sourceId: string,
    body: Partial<{
      name: string;
      enabled: boolean;
      priority: number;
      catalog_priority: number;
      stream_priority: number;
      cookies_status: 'OK' | 'EXPIRED' | 'MISSING';
      base_url: string;
      rezka_url: string;
      fallback_urls: string[];
      rezka_fallback_urls: string[];
      content_kinds: string[];
      roles: SourceRole[];
      config: Record<string, unknown>;
      proxy_mode: ProxyMode;
      proxy_profile_id: string | null;
      proxy_media: boolean;
    }>,
  ) =>
    requestJson<MediaSourceInfo>(`/api/web/v1/sources/${encodeURIComponent(sourceId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  exportSourcesConfig: (includeProxies = true) =>
    requestJson<SourcesExportBundle>(
      `/api/web/v1/sources/export?include_proxies=${includeProxies ? 'true' : 'false'}`,
    ),
  importSourcesConfig: (body: {
    sources: Array<Record<string, unknown>>;
    mode?: 'merge' | 'skip_existing';
  }) =>
    requestJson<SourcesImportResult>('/api/web/v1/sources/import', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  deduplicateCatalog: (dryRun = false) =>
    requestJson<DeduplicateResult>('/api/web/v1/catalog/deduplicate', {
      method: 'POST',
      body: JSON.stringify({ dry_run: dryRun }),
    }),

  // Network & Proxy Profiles (Split-Routing)
  getProxies: async () => {
    const res = await requestJson<{ proxies?: ProxyProfile[]; items?: ProxyProfile[] }>(
      '/api/web/v1/network/proxies',
    );
    return { proxies: res.proxies ?? res.items ?? [] };
  },
  createProxy: async (body: { name: string; proxy_url: string; is_default?: boolean }) => {
    const res = await requestJson<ProxyProfile | { proxy: ProxyProfile }>(
      '/api/web/v1/network/proxies',
      {
        method: 'POST',
        body: JSON.stringify(body),
      },
    );
    return 'proxy' in res ? res.proxy : res;
  },
  updateProxy: async (
    proxyId: string,
    body: Partial<{ name: string; proxy_url: string; is_default: boolean }>,
  ) => {
    const res = await requestJson<ProxyProfile | { proxy: ProxyProfile }>(
      `/api/web/v1/network/proxies/${encodeURIComponent(proxyId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(body),
      },
    );
    return 'proxy' in res ? res.proxy : res;
  },
  deleteProxy: (proxyId: string) =>
    requestJson<{ deleted: boolean; id: string }>(
      `/api/web/v1/network/proxies/${encodeURIComponent(proxyId)}`,
      { method: 'DELETE' },
    ),
  testProxy: (body: { proxy_id?: string; proxy_url?: string }) =>
    requestJson<ProxyTestResult>('/api/web/v1/network/proxies/test', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  deleteSource: (sourceId: string) =>
    requestJson<{ deleted: boolean; source_id: string }>(
      `/api/web/v1/sources/${encodeURIComponent(sourceId)}`,
      { method: 'DELETE' },
    ),
  testSource: (sourceId: string) =>
    requestJson<SourceTestResult>(
      `/api/web/v1/sources/${encodeURIComponent(sourceId)}/test`,
      { method: 'POST' },
    ),
  validateStremioManifest: (manifestUrl: string) =>
    requestJson<StremioValidateResult>('/api/web/v1/sources/stremio/validate', {
      method: 'POST',
      body: JSON.stringify({ manifest_url: manifestUrl }),
    }),
  testSourceSearch: (sourceId: string, query: string, kind?: string) =>
    requestJson<SourceTestSearchResult>(
      `/api/web/v1/sources/${encodeURIComponent(sourceId)}/test-search`,
      {
        method: 'POST',
        body: JSON.stringify({ query, kind: kind || undefined }),
      },
    ),
  syncSourceCatalog: (sourceId: string) =>
    requestJson<SourceSyncResult>(
      `/api/web/v1/sources/${encodeURIComponent(sourceId)}/sync`,
      { method: 'POST', body: '{}' },
    ),
  syncMetadataCatalog: (body: {
    catalog: 'all' | 'tmdb' | 'shikimori';
    query?: string;
    limit?: number;
    cache_images?: boolean;
  }) =>
    requestJson<MetadataSyncResult>('/api/web/v1/sources/metadata/sync', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  // Manual title release matching ("Не тот тайтл?")
  getTitleMatchCandidates: (titleId: string) =>
    requestJson<MatchCandidatesResponse>(
      `/api/web/v1/titles/${encodeURIComponent(titleId)}/match-candidates`,
    ),
  overrideTitleMatch: (titleId: string, payload: MatchOverridePayload) =>
    requestJson<{ ok: boolean; title_id: string; external_ids: Record<string, unknown> }>(
      `/api/web/v1/titles/${encodeURIComponent(titleId)}/match-override`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),

  getTvPlaylists: () => requestJson<{ playlists: TvPlaylistInfo[] }>('/api/web/v1/tv/playlists'),
  createTvPlaylistJson: (body: { name: string; source_url?: string; m3u_text?: string; epg_url?: string }) =>
    requestJson<{ playlist_id: string; channels_imported: number; epg_updated: number }>(
      '/api/web/v1/tv/playlists',
      { method: 'POST', body: JSON.stringify(body) },
    ),
  createTvPlaylistFile: (formData: FormData) =>
    requestJson<{ playlist_id: string; channels_imported: number; epg_updated: number }>(
      '/api/web/v1/tv/playlists',
      { method: 'POST', body: formData },
    ),
  syncTvPlaylist: (playlistId: string, body?: { epg_url?: string; epg_xml?: string }) =>
    requestJson<{ channels_imported: number; epg_updated: number }>(
      `/api/web/v1/tv/playlists/${encodeURIComponent(playlistId)}/sync`,
      { method: 'POST', body: JSON.stringify(body || {}) },
    ),
  deleteTvPlaylist: (playlistId: string) =>
    requestJson<{ deleted: boolean }>(`/api/web/v1/tv/playlists/${encodeURIComponent(playlistId)}`, {
      method: 'DELETE',
    }),
  getTvChannels: () =>
    requestJson<{ categories: TvCategoryInfo[]; channels: TvChannelInfo[] }>('/api/web/v1/tv/channels'),
  patchTvChannel: (
    channelId: string,
    body: Partial<{ enabled: boolean; category_id: string; fallback_url_upstream: string }>,
  ) =>
    requestJson<TvChannelInfo>(`/api/web/v1/tv/channels/${encodeURIComponent(channelId)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),

  // PC Cinema (uses X-Profile-Id header automatically; explicit profileId optional)
  getCinemaHome: (profileId?: string, catalogMode?: 'playable_only' | 'smart' | 'all') => {
    const sp = new URLSearchParams();
    if (profileId) sp.set('profile_id', profileId);
    if (catalogMode) sp.set('catalog_mode', catalogMode);
    const qs = sp.toString();
    return requestJson<CinemaHomeData>(`/api/web/v1/cinema/home${qs ? `?${qs}` : ''}`);
  },
  refreshNewEpisodes: () =>
    requestJson<{ new_episodes_added: number; profiles_notified: number }>(
      '/api/web/v1/cinema/new-episodes/refresh',
      { method: 'POST' },
    ),
  searchCinema: (
    params: {
      q: string;
      kind?: string;
      limit?: number;
      profile_id?: string;
      source?: 'hybrid' | 'local' | 'remote';
      lang?: string;
      playable_only?: boolean;
      upcoming_only?: boolean;
      catalog_mode?: 'playable_only' | 'smart' | 'all';
    },
    opts?: { signal?: AbortSignal },
  ) => {
    const sp = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && String(v).trim() !== '') {
        sp.set(k, String(v));
      }
    });
    return requestJson<{
      profile_id: string;
      query: string;
      source?: 'hybrid' | 'local' | 'remote';
      total: number;
      local_count?: number;
      providers_queried: number;
      provider_statuses: ProviderSearchStatus[];
      items: CinemaCatalogData['items'];
    }>(`/api/web/v1/cinema/search?${sp.toString()}`, { signal: opts?.signal });
  },
  getCinemaCatalog: (
    params: {
      profile_id?: string;
      kind?: string;
      status?: string;
      year?: string | number;
      year_from?: number;
      year_to?: number;
      tag?: string;
      list_status?: string;
      q?: string;
      sort?: string;
      source?: 'hybrid' | 'local' | 'remote';
      lang?: string;
      playable_only?: boolean;
      upcoming_only?: boolean;
      catalog_mode?: 'playable_only' | 'smart' | 'all';
      page?: number;
      limit?: number;
    },
    opts?: { signal?: AbortSignal },
  ) => {
    const sp = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && String(v).trim() !== '') {
        sp.set(k, String(v));
      }
    });
    return requestJson<CinemaCatalogData>(`/api/web/v1/cinema/catalog?${sp.toString()}`, {
      signal: opts?.signal,
    });
  },
  probePlayableTitles: (titleIds: string[]) =>
    requestJson<{ queued: number; statuses: Record<string, 'unknown' | 'verified' | 'unavailable'> }>(
      '/api/web/v1/cinema/playable-probe',
      {
        method: 'POST',
        body: JSON.stringify({ title_ids: titleIds }),
      },
    ),
  getCinemaTitle: (titleId: string, profileId?: string) => {
    const qs = profileId ? `?profile_id=${encodeURIComponent(profileId)}` : '';
    return requestJson<TitleDetail>(`/api/web/v1/cinema/titles/${encodeURIComponent(titleId)}${qs}`);
  },
  getCinemaTitleByRef: (source: string, externalId: string, profileId?: string) => {
    const qs = profileId ? `?profile_id=${encodeURIComponent(profileId)}` : '';
    return requestJson<TitleDetail>(
      `/api/web/v1/cinema/titles/by-ref/${encodeURIComponent(source)}/${encodeURIComponent(externalId)}${qs}`,
    );
  },
  getCinemaTitleStreams: (titleId: string, profileId?: string) => {
    const qs = profileId ? `?profile_id=${encodeURIComponent(profileId)}` : '';
    return requestJson<TitleStreamsInfo>(
      `/api/web/v1/cinema/titles/${encodeURIComponent(titleId)}/streams${qs}`,
    );
  },
  getTitleTorrents: (
    titleId: string,
    params?: { season?: number; episode?: number; q?: string; raw_only?: boolean; limit?: number },
  ) => {
    const sp = new URLSearchParams();
    if (params?.season != null) sp.set('season', String(params.season));
    if (params?.episode != null) sp.set('episode', String(params.episode));
    if (params?.q) sp.set('q', params.q);
    if (params?.raw_only) sp.set('raw_only', 'true');
    if (params?.limit) sp.set('limit', String(params.limit));
    const qs = sp.toString();
    return requestJson<TorrentSearchResult>(
      `/api/web/v1/cinema/titles/${encodeURIComponent(titleId)}/torrents${qs ? `?${qs}` : ''}`,
    );
  },
  resolveTorrentPlayback: (body: {
    link: string;
    title_id?: string;
    title?: string;
    poster?: string;
    season?: number;
    episode?: number;
    file_idx?: number;
    selected_file_id?: number;
  }) =>
    requestJson<TorrentResolveResult>('/api/web/v1/torrents/resolve', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getTorrServerSettings: () =>
    requestJson<TorrServerSettings>('/api/web/v1/torrents/settings'),
  updateTorrServerSettings: (body: {
    enabled?: boolean;
    url: string;
    username?: string;
    password?: string;
    max_torrents?: number;
    auto_cleanup?: boolean;
    prefer_remux_for_mkv?: boolean;
  }) =>
    requestJson<TorrServerSettings>('/api/web/v1/torrents/settings', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  testTorrServer: (body?: { url?: string; username?: string; password?: string }) =>
    requestJson<TorrServerTestResult>('/api/web/v1/torrents/torrserver/test', {
      method: 'POST',
      body: JSON.stringify(body || {}),
    }),
  getCinemaCalendar: (profileId?: string, kinds?: string[]) => {
    const sp = new URLSearchParams();
    if (profileId) sp.set('profile_id', profileId);
    if (kinds && kinds.length > 0) sp.set('kinds', kinds.join(','));
    const qs = sp.toString();
    return requestJson<CinemaCalendarData>(`/api/web/v1/cinema/calendar${qs ? `?${qs}` : ''}`);
  },
  updateTitleList: (titleId: string, listStatus: WebListStatus, profileId?: string) =>
    requestJson<{ web_list_status: WebListStatus }>(
      `/api/web/v1/cinema/titles/${encodeURIComponent(titleId)}/list`,
      {
        method: 'PATCH',
        body: JSON.stringify({ list_status: listStatus, ...(profileId ? { profile_id: profileId } : {}) }),
      },
    ),
  resolveCinemaPlayback: (body: {
    title_id: string;
    episode_id: string;
    studio_name?: string;
    studio_key?: string;
    variant_id?: string;
    preferred_variant_id?: string;
    audio_type?: 'DUB' | 'SUB' | 'ORIGINAL';
    preferred_transport?: 'torrent' | 'http';
    include_torrents?: boolean;
    max_height?: number;
    prefer_remux?: boolean;
    prefer_transcode?: boolean;
    force_refresh?: boolean;
    profile_id?: string;
  }) => {
    const { preferred_variant_id, ...rest } = body;
    const payload = {
      ...rest,
      variant_id: rest.variant_id ?? preferred_variant_id,
    };
    return requestJson<ResolvedPlayback>('/api/web/v1/cinema/playback/resolve', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },
  saveCinemaProgress: (body: {
    title_id: string;
    episode_id: string;
    position_sec: number;
    duration_sec: number;
    is_completed?: boolean;
    profile_id?: string;
  }) =>
    requestJson<{ saved: boolean; is_completed: boolean }>('/api/web/v1/cinema/progress', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  // Offline Episode Cache & SD-card Settings
  getCacheSettings: () => requestJson<CacheSettingsInfo>('/api/web/v1/cache/settings'),
  updateCacheSettings: (body: {
    media_cache_dir?: string;
    min_free_gb?: number;
    auto_cleanup_24h?: boolean;
  }) =>
    requestJson<CacheSettingsInfo>('/api/web/v1/cache/settings', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  checkCacheDir: (media_cache_dir: string) =>
    requestJson<CacheDirCheckResult>('/api/web/v1/cache/settings/check', {
      method: 'POST',
      body: JSON.stringify({ media_cache_dir }),
    }),
  scanCacheDir: () =>
    requestJson<CacheScanResult>('/api/web/v1/cache/scan', {
      method: 'POST',
    }),
  getCacheStatus: (titleId?: string) => {
    const qs = titleId ? `?title_id=${encodeURIComponent(titleId)}` : '';
    return requestJson<{ items: CachedEpisodeRecord[] }>(`/api/web/v1/cache/status${qs}`);
  },
  queueEpisodeCache: (body: {
    title_id: string;
    episode_id: string;
    voiceover?: string;
    profile_id?: string;
  }) =>
    requestJson<{ queued: boolean; item: CachedEpisodeRecord }>('/api/web/v1/cache/episodes', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  queueSeasonCache: (body: {
    title_id: string;
    season_number: number;
    voiceover?: string;
    profile_id?: string;
  }) =>
    requestJson<{ queued_count: number; items: CachedEpisodeRecord[] }>('/api/web/v1/cache/season', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  deleteCachedEpisode: (episodeId: string) =>
    requestJson<{ deleted: boolean; episode_id: string }>(
      `/api/web/v1/cache/episodes/${encodeURIComponent(episodeId)}`,
      { method: 'DELETE' },
    ),
};
