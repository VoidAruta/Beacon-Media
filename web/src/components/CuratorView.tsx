import { FormEvent, useCallback, useEffect, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  Database,
  Download,
  FolderSearch,
  HardDrive,
  History,
  Pin,
  Play,
  Plus,
  Radio,
  RefreshCw,
  RotateCcw,
  Search,
  Server,
  Settings,
  Sparkles,
  Trash2,
  Tv,
  Upload,
} from 'lucide-react';
import { api, formatDuration, formatShortDate, KIND_LABELS } from '../lib/api';
import type {
  AuthFailureRecord,
  CacheDirCheckResult,
  CachedEpisodeRecord,
  CacheSettingsInfo,
  CuratorTab,
  DeviceInfo,
  DiagnosticRecord,
  MediaSourceInfo,
  MetadataSyncResult,
  ProfileHistoryData,
  ProxyMode,
  ProxyProfile,
  SourceCategory,
  SourceProviderKey,
  SourceRole,
  SourcesImportResult,
  SourceTestResult,
  SourceTestSearchResult,
  StremioValidateResult,
  SystemMetrics,
  TitleCard,
  TvCategoryInfo,
  TvChannelInfo,
  TvPlaylistInfo,
  WebProfileInfo,
} from '../types';
import { MarkWatchedModal } from './MarkWatchedModal';
import { PosterImage } from './PosterImage';

const ROLE_OPTIONS: Array<{ key: SourceRole; label: string }> = [
  { key: 'metadata', label: 'Метаданные' },
  { key: 'catalog', label: 'Каталог' },
  { key: 'streams', label: 'Видеопотоки' },
  { key: 'schedule', label: 'Расписание' },
  { key: 'playlists', label: 'Плейлисты' },
];

const WIZARD_CATEGORIES: Array<{ key: SourceCategory; label: string; subtitle: string }> = [
  { key: 'metadata', label: 'Метаданные и каталоги', subtitle: 'TMDB, Shikimori, AniList, TVmaze, Kinopoisk' },
  { key: 'video', label: 'Онлайн-видео', subtitle: 'AniLiberty, HDRezka, Stremio, Lampac' },
  { key: 'playlist', label: 'Плейлисты / Своё', subtitle: 'M3U8, Xtream Codes, HTTP JSON/RSS' },
  { key: 'torrents', label: 'Торренты', subtitle: 'Torznab (Jackett/Prowlarr), JacRed, Nyaa RSS' },
];

interface SourcePreset {
  id: string;
  category: SourceCategory;
  label: string;
  hint: string;
  provider_key: SourceProviderKey;
  name: string;
  base_url: string;
  roles: SourceRole[];
  aniliberty_url?: string;
  rezka_url?: string;
  endpoint?: string;
  playlist_mode?: 'm3u' | 'xtream';
  http_format?: 'json' | 'rss';
  nyaa_category?: string;
  catalog_priority: number;
  stream_priority: number;
}

const SOURCE_PRESETS: SourcePreset[] = [
  {
    id: 'tmdb',
    category: 'metadata',
    label: 'TMDB',
    hint: 'Каталог фильмов, сериалов и дорам',
    provider_key: 'tmdb_catalog',
    name: 'TMDB Каталог',
    base_url: 'https://api.themoviedb.org/3',
    roles: ['metadata', 'catalog'],
    catalog_priority: 10,
    stream_priority: 999,
  },
  {
    id: 'shikimori',
    category: 'metadata',
    label: 'Shikimori',
    hint: 'Каталог аниме и календарь онгоингов',
    provider_key: 'shikimori_catalog',
    name: 'Shikimori Каталог',
    base_url: 'https://shikimori.io/api',
    roles: ['metadata', 'catalog', 'schedule'],
    catalog_priority: 15,
    stream_priority: 999,
  },
  {
    id: 'anilist',
    category: 'metadata',
    label: 'AniList + Ani.zip',
    hint: 'GraphQL без ключа + кросс-ID (MAL/IMDb/TMDB/TVDB) и названия серий',
    provider_key: 'anilist_catalog',
    name: 'AniList + Ani.zip',
    base_url: 'https://graphql.anilist.co',
    roles: ['metadata', 'catalog', 'schedule'],
    catalog_priority: 18,
    stream_priority: 999,
  },
  {
    id: 'tvmaze',
    category: 'metadata',
    label: 'TVmaze',
    hint: 'Бесплатный REST-каталог сериалов, график серий и IMDb ID',
    provider_key: 'tvmaze_catalog',
    name: 'TVmaze (Сериалы)',
    base_url: 'https://api.tvmaze.com',
    roles: ['metadata', 'catalog', 'schedule'],
    catalog_priority: 22,
    stream_priority: 999,
  },
  {
    id: 'kinopoisk',
    category: 'metadata',
    label: 'Kinopoisk API',
    hint: 'Русскоязычные метаданные (X-API-KEY, лимит 500/сутки)',
    provider_key: 'kinopoisk_catalog',
    name: 'Kinopoisk Unofficial',
    base_url: 'https://kinopoiskapiunofficial.tech/api/v2.2',
    roles: ['metadata', 'catalog'],
    catalog_priority: 12,
    stream_priority: 999,
  },
  {
    id: 'aniliberty',
    category: 'video',
    label: 'AniLiberty',
    hint: 'Прямые потоки аниме (API v1)',
    provider_key: 'online_extractors',
    name: 'AniLiberty (аниме)',
    base_url: 'https://aniliberty.top/api/v1',
    roles: ['catalog', 'streams'],
    aniliberty_url: 'https://aniliberty.top/api/v1',
    rezka_url: '',
    catalog_priority: 20,
    stream_priority: 15,
  },
  {
    id: 'hdrezka',
    category: 'video',
    label: 'HDRezka Mirror',
    hint: 'Фильмы, сериалы и дорамы через зеркало',
    provider_key: 'online_extractors',
    name: 'HDRezka Зеркало',
    base_url: 'https://aniliberty.top/api/v1',
    roles: ['catalog', 'streams'],
    aniliberty_url: 'https://aniliberty.top/api/v1',
    rezka_url: 'https://hdrezka.ag',
    catalog_priority: 25,
    stream_priority: 20,
  },
  {
    id: 'stremio',
    category: 'video',
    label: 'Stremio HTTP-аддон',
    hint: 'Подключение по manifest.json',
    provider_key: 'stremio_addon',
    name: '',
    base_url: '',
    roles: ['catalog', 'streams'],
    catalog_priority: 30,
    stream_priority: 25,
  },
  {
    id: 'lampac',
    category: 'video',
    label: 'Lampac Bridge',
    hint: 'Локальный сервер Lampac NextGen',
    provider_key: 'lampac_bridge',
    name: 'Домашний Lampac',
    base_url: 'http://192.168.100.10:9118',
    roles: ['catalog', 'streams'],
    endpoint: '/lite/rezka',
    catalog_priority: 40,
    stream_priority: 35,
  },
  {
    id: 'playlist_m3u',
    category: 'playlist',
    label: 'M3U / M3U8 Плейлист',
    hint: 'VOD-фильмы, сериалы (SxxExx) и каналы из M3U8',
    provider_key: 'playlist_provider',
    name: 'Мой M3U8 каталог',
    base_url: '',
    roles: ['playlists', 'catalog', 'streams'],
    playlist_mode: 'm3u',
    catalog_priority: 45,
    stream_priority: 30,
  },
  {
    id: 'playlist_xtream',
    category: 'playlist',
    label: 'Xtream Codes API',
    hint: 'Подключение VOD и сериалов по хосту, логину и паролю',
    provider_key: 'playlist_provider',
    name: 'Xtream VOD',
    base_url: '',
    roles: ['playlists', 'catalog', 'streams'],
    playlist_mode: 'xtream',
    catalog_priority: 45,
    stream_priority: 30,
  },
  {
    id: 'custom_http',
    category: 'playlist',
    label: 'Свой HTTP JSON / RSS',
    hint: 'No-Code драйвер: шаблоны URL ({query}, {imdb_id}, {year}) и пути полей',
    provider_key: 'custom_http',
    name: 'Свой API / RSS источник',
    base_url: '',
    roles: ['catalog', 'streams'],
    http_format: 'json',
    catalog_priority: 55,
    stream_priority: 40,
  },
  {
    id: 'torznab',
    category: 'torrents',
    label: 'Torznab (Jackett / Prowlarr)',
    hint: 'XML API индексатора (поиск по IMDb, TMDB, сезону и серии, сидам и размеру)',
    provider_key: 'torznab',
    name: 'Jackett / Prowlarr (Torznab)',
    base_url: 'http://127.0.0.1:9117/api/v2.0/indexers/all/results/torznab/api',
    roles: ['streams', 'catalog'],
    catalog_priority: 70,
    stream_priority: 30,
  },
  {
    id: 'jacred',
    category: 'torrents',
    label: 'JacRed (JSON API)',
    hint: 'Быстрый торрент-агрегатор с поиском по IMDb, Кинопоиск ID и русскими озвучками',
    provider_key: 'jacred',
    name: 'JacRed',
    base_url: 'https://jacred.xyz',
    roles: ['streams', 'catalog'],
    catalog_priority: 65,
    stream_priority: 25,
  },
  {
    id: 'nyaa_rss',
    category: 'torrents',
    label: 'Nyaa RSS (в т.ч. Anime — Raw)',
    hint: 'Торрент RSS для аниме (выберите 1_4 Anime — Raw для оригинала без субтитров)',
    provider_key: 'torrent_rss',
    name: 'Nyaa Anime Raw RSS',
    base_url: 'https://nyaa.si',
    roles: ['streams', 'catalog'],
    nyaa_category: '1_4',
    catalog_priority: 75,
    stream_priority: 35,
  },
];

function parseMirrorList(raw: string): string[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function formatMirrorList(value: unknown): string {
  if (!Array.isArray(value)) return '';
  return value.map((item) => String(item || '').trim()).filter(Boolean).join(', ');
}

function describeAuthFailure(f: AuthFailureRecord): string {
  if (f.code === 'UNAUTHORIZED') {
    return 'Нет заголовков X-Device-Id / X-Device-Token (привязка в приложении ещё не выполнена)';
  }
  if (f.code === 'INVALID_DEVICE_TOKEN' || f.code === 'WS_INVALID_TOKEN') {
    return 'Токен устройства не найден или устарел (привяжите устройство заново в Настройках куратора)';
  }
  if (f.code === 'INVALID_PAIRING_PIN') {
    return 'Неверный PIN-код привязки (PAIRING_PIN)';
  }
  if (f.code === 'PROFILE_NOT_FOUND' || f.code === 'WS_UNKNOWN_PROFILE') {
    return `Профиль «${f.profile_id || '?'}» не найден`;
  }
  return `Ошибка заголовков (${f.code})`;
}

export function CuratorView({
  activeTab,
  onTabChange,
}: {
  activeTab?: CuratorTab;
  onTabChange?: (next: CuratorTab) => void;
} = {}) {
  const [internalTab, setInternalTab] = useState<CuratorTab>(activeTab || 'remote');
  const tab = activeTab ?? internalTab;
  const setTab = useCallback(
    (next: CuratorTab) => {
      setInternalTab(next);
      onTabChange?.(next);
    },
    [onTabChange],
  );
  const [devices, setDevices] = useState<DeviceInfo[]>([]);
  const [authFailures, setAuthFailures] = useState<AuthFailureRecord[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState<string>('');
  const [profiles, setProfiles] = useState<WebProfileInfo[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState<string>('prof_grandma_01');
  const [history, setHistory] = useState<ProfileHistoryData | null>(null);

  // Device settings & profile creation
  const [managingDevice, setManagingDevice] = useState(false);
  const [editDeviceName, setEditDeviceName] = useState('');
  const [editDeviceProfileId, setEditDeviceProfileId] = useState('');
  const [confirmDeleteDevice, setConfirmDeleteDevice] = useState(false);
  const [creatingProfile, setCreatingProfile] = useState(false);
  const [newProfileName, setNewProfileName] = useState('');
  const [newProfileMode, setNewProfileMode] = useState<'senior_tv' | 'web_full'>('senior_tv');

  const [query, setQuery] = useState('');
  const [searchResults, setSearchResults] = useState<TitleCard[]>([]);
  const [loadingCatalog, setLoadingCatalog] = useState(true);

  const [playlists, setPlaylists] = useState<TvPlaylistInfo[]>([]);
  const [channels, setChannels] = useState<TvChannelInfo[]>([]);
  const [tvCategories, setTvCategories] = useState<TvCategoryInfo[]>([]);
  const [sources, setSources] = useState<MediaSourceInfo[]>([]);
  const [diagnostics, setDiagnostics] = useState<DiagnosticRecord[]>([]);
  const [diagDeviceFilter, setDiagDeviceFilter] = useState<string>('');

  // Sources & metadata sync UI state
  const [addingSource, setAddingSource] = useState(false);
  const [wizardCategory, setWizardCategory] = useState<SourceCategory>('metadata');
  const [activePresetId, setActivePresetId] = useState<string>('anilist');
  const [newSrcType, setNewSrcType] = useState<SourceProviderKey>('anilist_catalog');
  const [newSrcName, setNewSrcName] = useState('');
  const [newSrcBaseUrl, setNewSrcBaseUrl] = useState('');
  const [newSrcRoles, setNewSrcRoles] = useState<SourceRole[]>(['metadata', 'catalog']);
  const [newSrcCatalogPriority, setNewSrcCatalogPriority] = useState<number>(30);
  const [newSrcStreamPriority, setNewSrcStreamPriority] = useState<number>(25);
  const [newSrcAniLibertyUrl, setNewSrcAniLibertyUrl] = useState('https://aniliberty.top/api/v1');
  const [newSrcRezkaUrl, setNewSrcRezkaUrl] = useState('');
  const [newSrcFallbackUrls, setNewSrcFallbackUrls] = useState('');
  const [newSrcRezkaFallbackUrls, setNewSrcRezkaFallbackUrls] = useState('');
  const [newSrcEndpoint, setNewSrcEndpoint] = useState('/lite/rezka');
  const [newSrcToken, setNewSrcToken] = useState('');
  const [newSrcProxyMode, setNewSrcProxyMode] = useState<ProxyMode>('direct');
  const [newSrcProxyProfileId, setNewSrcProxyProfileId] = useState<string>('');
  const [newSrcProxyMedia, setNewSrcProxyMedia] = useState<boolean>(false);
  // Playlist (M3U / Xtream) wizard fields
  const [newPlMode, setNewPlMode] = useState<'m3u' | 'xtream'>('m3u');
  const [newPlUrl, setNewPlUrl] = useState('');
  const [newPlText, setNewPlText] = useState('');
  const [newXtreamUrl, setNewXtreamUrl] = useState('');
  const [newXtreamUser, setNewXtreamUser] = useState('');
  const [newXtreamPass, setNewXtreamPass] = useState('');
  // Generic HTTP JSON/RSS wizard fields
  const [newHttpFormat, setNewHttpFormat] = useState<'json' | 'rss'>('json');
  const [newHttpCatalogTpl, setNewHttpCatalogTpl] = useState('');
  const [newHttpSearchTpl, setNewHttpSearchTpl] = useState('');
  const [newHttpStreamTpl, setNewHttpStreamTpl] = useState('');
  const [newHttpItemsPath, setNewHttpItemsPath] = useState('items');
  const [newHttpHeadersJson, setNewHttpHeadersJson] = useState('');
  const [newHttpTitleField, setNewHttpTitleField] = useState('title');
  const [newHttpPosterField, setNewHttpPosterField] = useState('poster');
  const [newHttpStreamField, setNewHttpStreamField] = useState('stream_url');
  const [newHttpYearField, setNewHttpYearField] = useState('year');
  const [newHttpImdbField, setNewHttpImdbField] = useState('imdb_id');
  const [newHttpDefaultKind, setNewHttpDefaultKind] = useState('MOVIE');
  const [newTorrentCats, setNewTorrentCats] = useState('');
  const [newNyaaCategory, setNewNyaaCategory] = useState('1_4');
  const [submittingSrc, setSubmittingSrc] = useState(false);

  // Sources Export / Import JSON UI state
  const [exportingSources, setExportingSources] = useState(false);
  const [importingOpen, setImportingOpen] = useState(false);
  const [importJsonText, setImportJsonText] = useState('');
  const [importMode, setImportMode] = useState<'merge' | 'skip_existing'>('merge');
  const [importingBusy, setImportingBusy] = useState(false);
  const [importResult, setImportResult] = useState<SourcesImportResult | null>(null);

  const [validatingManifest, setValidatingManifest] = useState(false);
  const [manifestValidation, setManifestValidation] = useState<StremioValidateResult | null>(null);
  const [editManifestValidation, setEditManifestValidation] = useState<StremioValidateResult | null>(null);

  const [editingSourceId, setEditingSourceId] = useState<string | null>(null);
  const [editSrcName, setEditSrcName] = useState('');
  const [editSrcBaseUrl, setEditSrcBaseUrl] = useState('');
  const [editSrcRoles, setEditSrcRoles] = useState<SourceRole[]>([]);
  const [editSrcToken, setEditSrcToken] = useState('');
  const [editSrcEndpoint, setEditSrcEndpoint] = useState('');
  const [editSrcAniUrl, setEditSrcAniUrl] = useState('');
  const [editSrcRezkaUrl, setEditSrcRezkaUrl] = useState('');
  const [editSrcFallbackUrls, setEditSrcFallbackUrls] = useState('');
  const [editSrcRezkaFallbackUrls, setEditSrcRezkaFallbackUrls] = useState('');
  const [editSrcCatalogPriority, setEditSrcCatalogPriority] = useState<number>(30);
  const [editSrcStreamPriority, setEditSrcStreamPriority] = useState<number>(30);
  const [editSrcProxyMode, setEditSrcProxyMode] = useState<ProxyMode>('direct');
  const [editSrcProxyProfileId, setEditSrcProxyProfileId] = useState<string>('');
  const [editSrcProxyMedia, setEditSrcProxyMedia] = useState<boolean>(false);
  const [editHttpSearchTpl, setEditHttpSearchTpl] = useState('');
  const [editHttpCatalogTpl, setEditHttpCatalogTpl] = useState('');
  const [editHttpItemsPath, setEditHttpItemsPath] = useState('');
  const [editPlUrl, setEditPlUrl] = useState('');
  const [proxyProfiles, setProxyProfiles] = useState<ProxyProfile[]>([]);

  const [testingSourceId, setTestingSourceId] = useState<string | null>(null);
  const [syncingSourceId, setSyncingSourceId] = useState<string | null>(null);
  const [sourceTestResults, setSourceTestResults] = useState<Record<string, SourceTestResult>>({});

  // Inline test search per source
  const [searchOpenSourceId, setSearchOpenSourceId] = useState<string | null>(null);
  const [sourceSearchQueries, setSourceSearchQueries] = useState<Record<string, string>>({});
  const [sourceSearchLoadingId, setSourceSearchLoadingId] = useState<string | null>(null);
  const [sourceSearchResults, setSourceSearchResults] = useState<Record<string, SourceTestSearchResult>>({});

  // Live system telemetry for ARM64 / SQLite / Harvester
  const [metrics, setMetrics] = useState<SystemMetrics | null>(null);
  const [loadingMetrics, setLoadingMetrics] = useState(false);

  const [syncCatalogKind, setSyncCatalogKind] = useState<'all' | 'tmdb' | 'shikimori'>('all');
  const [syncQuery, setSyncQuery] = useState('');
  const [syncingMeta, setSyncingMeta] = useState(false);
  const [syncMetaReport, setSyncMetaReport] = useState<MetadataSyncResult | null>(null);

  // Playlist creation form state
  const [plName, setPlName] = useState('');
  const [plMode, setPlMode] = useState<'url' | 'text' | 'file'>('text');
  const [plUrl, setPlUrl] = useState('');
  const [plText, setPlText] = useState('');
  const [plEpgUrl, setPlEpgUrl] = useState('');
  const [plFile, setPlFile] = useState<File | null>(null);
  const [submittingPl, setSubmittingPl] = useState(false);

  // Channel fallback inline editor
  const [editingFallbackId, setEditingFallbackId] = useState<string | null>(null);
  const [editingFallbackVal, setEditingFallbackVal] = useState('');

  // Offline cache settings & queue state
  const [cacheSettings, setCacheSettings] = useState<CacheSettingsInfo | null>(null);
  const [cacheDirInput, setCacheDirInput] = useState('');
  const [cacheMinFreeGb, setCacheMinFreeGb] = useState('1.5');
  const [cacheAutoCleanup24h, setCacheAutoCleanup24h] = useState(true);
  const [cacheCheckResult, setCacheCheckResult] = useState<CacheDirCheckResult | null>(null);
  const [cacheQueue, setCacheQueue] = useState<CachedEpisodeRecord[]>([]);
  const [savingCacheCfg, setSavingCacheCfg] = useState(false);
  const [scanningCache, setScanningCache] = useState(false);

  // Mark-watched modal & reset confirm
  const [markTarget, setMarkTarget] = useState<TitleCard | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);
  const [bannerMsg, setBannerMsg] = useState<string | null>(null);

  const notify = useCallback((text: string) => {
    setBannerMsg(text);
    window.setTimeout(() => {
      setBannerMsg((prev) => (prev === text ? null : prev));
    }, 3500);
  }, []);

  const loadDevicesAndProfiles = useCallback(async () => {
    try {
      const [devRes, profRes] = await Promise.all([api.getDevices(), api.getProfiles()]);
      setDevices(devRes.devices);
      setAuthFailures(devRes.auth_failures || []);
      setProfiles(profRes.profiles);
      setSelectedDeviceId((prev) =>
        prev && devRes.devices.some((d) => d.device_id === prev)
          ? prev
          : devRes.devices[0]?.device_id || '',
      );
      setSelectedProfileId((prev) =>
        prev && profRes.profiles.some((p) => p.profile_id === prev)
          ? prev
          : profRes.profiles[0]?.profile_id || 'prof_grandma_01',
      );
    } catch {
      // handled gracefully
    }
  }, []);

  useEffect(() => {
    void loadDevicesAndProfiles();
  }, [loadDevicesAndProfiles]);

  // Live SSE updates from TV WebSocket events
  useEffect(() => {
    if (typeof EventSource === 'undefined') return;
    const es = new EventSource('/api/web/v1/events/stream', { withCredentials: true });
    const onUpdate = () => {
      void loadDevicesAndProfiles();
    };
    const onAck = (e: MessageEvent) => {
      try {
        const parsed = JSON.parse(e.data);
        const st = parsed?.data?.status;
        if (st) {
          notify(`ТВ ответил на команду: ${st}`);
        }
      } catch {
        // ignore
      }
      void loadDevicesAndProfiles();
    };
    es.addEventListener('device_status', onUpdate);
    es.addEventListener('device_state', onUpdate);
    es.addEventListener('device_registered', onUpdate);
    es.addEventListener('auth_failure', onUpdate);
    es.addEventListener('command_sent', onUpdate);
    es.addEventListener('command_ack', onAck);
    return () => {
      es.close();
    };
  }, [loadDevicesAndProfiles, notify]);

  // Search catalog for Remote tab
  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      setLoadingCatalog(true);
      api
        .getCinemaCatalog({ q: query, kind: 'ALL', limit: 24, profile_id: selectedProfileId })
        .then((res) => {
          if (active) setSearchResults(res.items);
        })
        .finally(() => {
          if (active) setLoadingCatalog(false);
        });
    }, 150);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [query, selectedProfileId]);

  const loadTabData = useCallback(async () => {
    if (tab === 'profile' && selectedProfileId) {
      const h = await api.getProfileHistory(selectedProfileId);
      setHistory(h);
    } else if (tab === 'tv') {
      const [pls, chs] = await Promise.all([api.getTvPlaylists(), api.getTvChannels()]);
      setPlaylists(pls.playlists);
      setChannels(chs.channels);
      setTvCategories(chs.categories);
    } else if (tab === 'sources') {
      const [srcs, diags, cSettings, cStatus, sysMetrics, proxyRes] = await Promise.all([
        api.getSources(),
        api.getDiagnostics(diagDeviceFilter || undefined),
        api.getCacheSettings().catch(() => null),
        api.getCacheStatus().catch(() => ({ items: [] })),
        api.getSystemMetrics().catch(() => null),
        api.getProxies().catch(() => ({ proxies: [] })),
      ]);
      setSources(srcs.sources);
      setDiagnostics(diags.items);
      setProxyProfiles(proxyRes.proxies || []);
      if (sysMetrics) setMetrics(sysMetrics);
      if (cSettings) {
        setCacheSettings(cSettings);
        setCacheDirInput(cSettings.media_cache_dir);
        setCacheMinFreeGb(String(cSettings.min_free_gb));
        setCacheAutoCleanup24h(cSettings.auto_cleanup_24h);
      }
      setCacheQueue(cStatus.items || []);
    }
  }, [tab, selectedProfileId, diagDeviceFilter]);

  useEffect(() => {
    void loadTabData();
  }, [loadTabData]);

  // Poll live telemetry every 15s while Sources tab is active
  useEffect(() => {
    if (tab !== 'sources') return;
    const timer = window.setInterval(() => {
      api
        .getSystemMetrics()
        .then((res) => setMetrics(res))
        .catch(() => {
          // silent
        });
    }, 15000);
    return () => window.clearInterval(timer);
  }, [tab]);

  const activeDevice = devices.find((d) => d.device_id === selectedDeviceId) || devices[0] || null;
  const activeProfile =
    profiles.find((p) => p.profile_id === (activeDevice?.profile_id || selectedProfileId)) ||
    profiles[0] ||
    null;

  useEffect(() => {
    if (activeDevice) {
      setSelectedProfileId(activeDevice.profile_id);
      setEditDeviceName(activeDevice.device_name);
      setEditDeviceProfileId(activeDevice.profile_id);
      setConfirmDeleteDevice(false);
    }
  }, [activeDevice?.device_id, activeDevice?.profile_id, activeDevice?.device_name]);

  async function handleSaveDeviceSettings(e: FormEvent) {
    e.preventDefault();
    if (!activeDevice) return;
    try {
      const res = await api.patchDevice(activeDevice.device_id, {
        device_name: editDeviceName.trim() || activeDevice.device_name,
        profile_id: editDeviceProfileId || activeDevice.profile_id,
      });
      setManagingDevice(false);
      notify(`Настройки «${res.device_name}» сохранены (профиль: ${res.profile_name})`);
      void loadDevicesAndProfiles();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось обновить устройство');
    }
  }

  async function handleDeleteActiveDevice() {
    if (!activeDevice) return;
    try {
      await api.deleteDevice(activeDevice.device_id);
      setManagingDevice(false);
      setConfirmDeleteDevice(false);
      notify(`Устройство «${activeDevice.device_name}» отвязано`);
      void loadDevicesAndProfiles();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось удалить устройство');
    }
  }

  async function handleCreateProfile(e: FormEvent) {
    e.preventDefault();
    if (!newProfileName.trim()) {
      notify('Введите название профиля');
      return;
    }
    try {
      const created = await api.createProfile({
        display_name: newProfileName.trim(),
        ui_mode: newProfileMode,
      });
      setNewProfileName('');
      setCreatingProfile(false);
      setSelectedProfileId(created.profile_id);
      notify(`Профиль «${created.display_name}» создан`);
      void loadDevicesAndProfiles();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось создать профиль');
    }
  }

  async function handleRemotePlay(item: TitleCard) {
    if (!activeDevice) {
      notify('Нет привязанного телевизора. Подключите ТВ-приложение к серверу.');
      return;
    }
    try {
      const res = await api.remotePlay(activeDevice.device_id, {
        title_id: item.title_id,
        force_interrupt: true,
      });
      notify(
        res.delivered
          ? `Запущено на «${activeDevice.device_name}»: ${item.title}`
          : `ТВ сейчас офлайн — команда сохранена со статусом ${res.status}`,
      );
      void loadDevicesAndProfiles();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка запуска на ТВ');
    }
  }

  async function handlePinToTop(item: TitleCard) {
    if (!activeDevice) {
      notify('Нет привязанного телевизора для закрепления.');
      return;
    }
    try {
      const res = await api.pinToTop(activeDevice.device_id, {
        title_id: item.title_id,
        badge_text: 'Совет от семьи',
        ttl_hours: 24,
      });
      notify(
        res.delivered
          ? `Закреплено первым на ТВ: ${item.title}`
          : `Закреплено в профиле (появится при включении ТВ): ${item.title}`,
      );
      void loadDevicesAndProfiles();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка закрепления');
    }
  }

  async function handleSyncNow() {
    if (!activeDevice) {
      notify('Нет привязанного телевизора.');
      return;
    }
    try {
      const res = await api.syncDevice(activeDevice.device_id);
      notify(
        res.delivered
          ? `Экран «${activeDevice.device_name}» обновлён`
          : 'Сигнал обновления поставлен в очередь',
      );
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка синхронизации');
    }
  }

  async function handleResetOnboarding() {
    if (!selectedProfileId) return;
    try {
      await api.resetOnboarding(selectedProfileId);
      setConfirmReset(false);
      notify('Опросник сброшен — ТВ предложит пройти его заново');
      void loadDevicesAndProfiles();
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось сбросить опросник');
    }
  }

  async function handleAddPlaylist(e: FormEvent) {
    e.preventDefault();
    if (!plName.trim()) {
      notify('Введите название плейлиста');
      return;
    }
    setSubmittingPl(true);
    try {
      let res: { channels_imported: number; epg_updated: number };
      if (plMode === 'file' && plFile) {
        const fd = new FormData();
        fd.append('name', plName.trim());
        if (plEpgUrl.trim()) fd.append('epg_url', plEpgUrl.trim());
        fd.append('file', plFile);
        res = await api.createTvPlaylistFile(fd);
      } else if (plMode === 'url') {
        res = await api.createTvPlaylistJson({
          name: plName.trim(),
          source_url: plUrl.trim(),
          epg_url: plEpgUrl.trim() || undefined,
        });
      } else {
        res = await api.createTvPlaylistJson({
          name: plName.trim(),
          m3u_text: plText,
          epg_url: plEpgUrl.trim() || undefined,
        });
      }
      setPlName('');
      setPlUrl('');
      setPlText('');
      setPlEpgUrl('');
      setPlFile(null);
      notify(`Плейлист импортирован: каналов — ${res.channels_imported}`);
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось импортировать плейлист');
    } finally {
      setSubmittingPl(false);
    }
  }

  function applySourcePreset(preset: SourcePreset) {
    setWizardCategory(preset.category);
    setActivePresetId(preset.id);
    setNewSrcType(preset.provider_key);
    setNewSrcName(preset.name);
    setNewSrcBaseUrl(preset.base_url);
    setNewSrcRoles(preset.roles);
    setNewSrcCatalogPriority(preset.catalog_priority);
    setNewSrcStreamPriority(preset.stream_priority);
    setNewSrcAniLibertyUrl(preset.aniliberty_url ?? 'https://aniliberty.top/api/v1');
    setNewSrcRezkaUrl(preset.rezka_url ?? '');
    setNewSrcFallbackUrls('');
    setNewSrcRezkaFallbackUrls('');
    setNewSrcEndpoint(preset.endpoint ?? '/lite/rezka');
    setNewSrcToken('');
    setNewSrcProxyMode('direct');
    setNewSrcProxyProfileId('');
    setNewSrcProxyMedia(false);
    if (preset.playlist_mode) setNewPlMode(preset.playlist_mode);
    setNewPlUrl('');
    setNewPlText('');
    setNewXtreamUrl('');
    setNewXtreamUser('');
    setNewXtreamPass('');
    if (preset.http_format) setNewHttpFormat(preset.http_format);
    if (preset.nyaa_category) setNewNyaaCategory(preset.nyaa_category);
    setNewTorrentCats('');
    setNewHttpCatalogTpl('');
    setNewHttpSearchTpl('');
    setNewHttpStreamTpl('');
    setNewHttpItemsPath('items');
    setNewHttpHeadersJson('');
    setManifestValidation(null);
  }

  function toggleRole(list: SourceRole[], role: SourceRole): SourceRole[] {
    if (list.includes(role)) {
      return list.length > 1 ? list.filter((r) => r !== role) : list;
    }
    return [...list, role];
  }

  async function handleExportSourcesJson() {
    setExportingSources(true);
    try {
      const bundle = await api.exportSourcesConfig(true);
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `beacon-sources-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      notify(`Экспортировано источников: ${bundle.sources.length} (секреты скрыты)`);
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка экспорта конфигурации');
    } finally {
      setExportingSources(false);
    }
  }

  async function handleImportSourcesJson(e: FormEvent) {
    e.preventDefault();
    const raw = importJsonText.trim();
    if (!raw) {
      notify('Вставьте JSON или выберите файл конфигурации');
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      notify('Некорректный JSON-формат');
      return;
    }
    const sourcesList = Array.isArray(parsed)
      ? parsed
      : typeof parsed === 'object' && parsed !== null && Array.isArray((parsed as { sources?: unknown }).sources)
      ? (parsed as { sources: Array<Record<string, unknown>> }).sources
      : null;
    if (!sourcesList || sourcesList.length === 0) {
      notify('В JSON не найден массив sources');
      return;
    }
    setImportingBusy(true);
    setImportResult(null);
    try {
      const res = await api.importSourcesConfig({
        sources: sourcesList as Array<Record<string, unknown>>,
        mode: importMode,
      });
      setImportResult(res);
      notify(
        `Импорт завершён: создано ${res.created}, обновлено ${res.updated}, пропущено ${res.skipped}`,
      );
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка импорта конфигурации');
    } finally {
      setImportingBusy(false);
    }
  }

  async function handleValidateStremio(url: string, target: 'new' | 'edit') {
    const clean = url.trim();
    if (!clean) return;
    setValidatingManifest(true);
    try {
      const res = await api.validateStremioManifest(clean);
      if (target === 'new') {
        setManifestValidation(res);
        if (res.ok && res.name && !newSrcName.trim()) {
          setNewSrcName(res.name);
        }
      } else {
        setEditManifestValidation(res);
        if (res.ok && res.name && !editSrcName.trim()) {
          setEditSrcName(res.name);
        }
      }
      notify(res.message);
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Не удалось проверить manifest.json';
      const failed: StremioValidateResult = {
        ok: false,
        manifest_url: clean,
        message: msg,
      };
      if (target === 'new') setManifestValidation(failed);
      else setEditManifestValidation(failed);
      notify(msg);
    } finally {
      setValidatingManifest(false);
    }
  }

  async function handleCreateSource(e: FormEvent) {
    e.preventDefault();
    if (!newSrcName.trim()) {
      notify('Введите название источника');
      return;
    }
    setSubmittingSrc(true);
    try {
      const config: Record<string, unknown> = {};
      let baseUrlToSave: string | null = newSrcBaseUrl.trim() || null;
      const fallbackUrls = parseMirrorList(newSrcFallbackUrls);
      const rezkaFallbackUrls = parseMirrorList(newSrcRezkaFallbackUrls);

      if (fallbackUrls.length > 0) {
        config.fallback_urls = fallbackUrls;
      }

      if (newSrcType === 'online_extractors') {
        const aniUrl = newSrcAniLibertyUrl.trim() || 'https://aniliberty.top/api/v1';
        config.aniliberty_url = aniUrl;
        config.rezka_url = newSrcRezkaUrl.trim();
        config.fallback_urls = fallbackUrls;
        config.rezka_fallback_urls = rezkaFallbackUrls;
        config.enable_aniliberty = true;
        config.enable_anime_dl_core = true;
        config.enable_rezka = true;
        baseUrlToSave = aniUrl;
      } else if (newSrcType === 'lampac_bridge') {
        config.endpoint = newSrcEndpoint.trim() || '/lite/rezka';
        if (newSrcToken.trim()) config.token = newSrcToken.trim();
      } else if (newSrcType === 'stremio_addon' && newSrcBaseUrl.trim()) {
        config.manifest_url = newSrcBaseUrl.trim();
      } else if ((newSrcType === 'tmdb_catalog' || newSrcType === 'kinopoisk_catalog') && newSrcToken.trim()) {
        config.api_key = newSrcToken.trim();
      } else if (newSrcType === 'torznab') {
        if (newSrcToken.trim()) config.api_key = newSrcToken.trim();
        if (newTorrentCats.trim()) config.categories = newTorrentCats.trim();
      } else if (newSrcType === 'jacred') {
        if (newSrcToken.trim()) config.api_key = newSrcToken.trim();
      } else if (newSrcType === 'torrent_rss') {
        config.nyaa_category = newNyaaCategory || '1_0';
      } else if (newSrcType === 'playlist_provider') {
        config.mode = newPlMode;
        if (newPlMode === 'xtream') {
          config.xtream_url = newXtreamUrl.trim();
          config.xtream_username = newXtreamUser.trim();
          config.xtream_password = newXtreamPass.trim();
          baseUrlToSave = newXtreamUrl.trim() || null;
        } else {
          if (newPlUrl.trim()) {
            config.playlist_url = newPlUrl.trim();
            baseUrlToSave = newPlUrl.trim();
          }
          if (newPlText.trim()) {
            config.m3u_text = newPlText;
          }
        }
      } else if (newSrcType === 'custom_http') {
        config.format = newHttpFormat;
        if (newHttpCatalogTpl.trim()) config.catalog_url_template = newHttpCatalogTpl.trim();
        if (newHttpSearchTpl.trim()) config.search_url_template = newHttpSearchTpl.trim();
        if (newHttpStreamTpl.trim()) config.stream_url_template = newHttpStreamTpl.trim();
        if (newHttpItemsPath.trim()) config.items_path = newHttpItemsPath.trim();
        config.default_kind = newHttpDefaultKind;
        config.field_map = {
          title: newHttpTitleField.trim() || 'title',
          poster: newHttpPosterField.trim() || 'poster',
          stream_url: newHttpStreamField.trim() || 'stream_url',
          year: newHttpYearField.trim() || 'year',
          imdb_id: newHttpImdbField.trim() || 'imdb_id',
        };
        if (newHttpHeadersJson.trim()) {
          try {
            const parsedHeaders = JSON.parse(newHttpHeadersJson);
            if (parsedHeaders && typeof parsedHeaders === 'object' && !Array.isArray(parsedHeaders)) {
              config.headers = parsedHeaders;
            }
          } catch {
            notify('Поле «Заголовки HTTP» должно быть валидным JSON-объектом');
            setSubmittingSrc(false);
            return;
          }
        }
      }

      const catPrio = Math.max(1, Math.min(999, Number(newSrcCatalogPriority) || 30));
      const strPrio = Math.max(1, Math.min(999, Number(newSrcStreamPriority) || 30));

      const created = await api.createSource({
        provider_key: newSrcType,
        name: newSrcName.trim(),
        base_url: baseUrlToSave,
        rezka_url: newSrcType === 'online_extractors' ? newSrcRezkaUrl.trim() || null : undefined,
        fallback_urls: fallbackUrls.length > 0 ? fallbackUrls : undefined,
        rezka_fallback_urls: newSrcType === 'online_extractors' ? rezkaFallbackUrls : undefined,
        priority: Math.min(catPrio, strPrio),
        catalog_priority: catPrio,
        stream_priority: strPrio,
        roles: newSrcRoles,
        enabled: true,
        proxy_mode: newSrcProxyMode,
        proxy_profile_id: newSrcProxyProfileId || null,
        proxy_media: newSrcProxyMedia,
        config,
      });
      setAddingSource(false);
      setNewSrcName('');
      setNewSrcBaseUrl('');
      setNewSrcRezkaUrl('');
      setNewSrcFallbackUrls('');
      setNewSrcRezkaFallbackUrls('');
      setNewSrcToken('');
      setManifestValidation(null);
      notify(
        `Источник «${created.name}» добавлен (каталог ${created.catalog_priority ?? created.priority}, потоки ${created.stream_priority ?? created.priority})`,
      );
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось добавить источник');
    } finally {
      setSubmittingSrc(false);
    }
  }

  async function handleSaveSourceEdit(src: MediaSourceInfo) {
    try {
      const nextCfg: Record<string, unknown> = { ...(src.config || {}) };
      let nextBaseUrl = editSrcBaseUrl.trim();
      const fallbackUrls = parseMirrorList(editSrcFallbackUrls);
      const rezkaFallbackUrls = parseMirrorList(editSrcRezkaFallbackUrls);

      nextCfg.fallback_urls = fallbackUrls;

      if (src.provider_key === 'lampac_bridge' && editSrcEndpoint.trim()) {
        nextCfg.endpoint = editSrcEndpoint.trim();
      }
      if (src.provider_key === 'online_extractors') {
        const aniUrl = editSrcAniUrl.trim() || 'https://aniliberty.top/api/v1';
        nextCfg.aniliberty_url = aniUrl;
        nextCfg.rezka_url = editSrcRezkaUrl.trim();
        nextCfg.fallback_urls = fallbackUrls;
        nextCfg.rezka_fallback_urls = rezkaFallbackUrls;
        delete nextCfg.rezka_mirror;
        nextBaseUrl = aniUrl;
      }
      if (src.provider_key === 'stremio_addon' && editSrcBaseUrl.trim()) {
        nextCfg.manifest_url = editSrcBaseUrl.trim();
      }
      if (
        (src.provider_key === 'tmdb_catalog' ||
          src.provider_key === 'kinopoisk_catalog' ||
          src.provider_key === 'torznab' ||
          src.provider_key === 'jacred') &&
        editSrcToken.trim()
      ) {
        nextCfg.api_key = editSrcToken.trim();
      }
      if (src.provider_key === 'playlist_provider' && editPlUrl.trim()) {
        if (String(nextCfg.mode || '') === 'xtream') {
          nextCfg.xtream_url = editPlUrl.trim();
        } else {
          nextCfg.playlist_url = editPlUrl.trim();
        }
        nextBaseUrl = editPlUrl.trim();
      }
      if (src.provider_key === 'custom_http') {
        nextCfg.catalog_url_template = editHttpCatalogTpl.trim();
        nextCfg.search_url_template = editHttpSearchTpl.trim();
        if (editHttpItemsPath.trim()) nextCfg.items_path = editHttpItemsPath.trim();
      }

      const catPrio = Math.max(1, Math.min(999, Number(editSrcCatalogPriority) || src.catalog_priority || src.priority));
      const strPrio = Math.max(1, Math.min(999, Number(editSrcStreamPriority) || src.stream_priority || src.priority));

      await api.patchSource(src.source_id, {
        name: editSrcName.trim() || src.name,
        base_url: nextBaseUrl,
        catalog_priority: catPrio,
        stream_priority: strPrio,
        roles: editSrcRoles.length > 0 ? editSrcRoles : undefined,
        rezka_url: src.provider_key === 'online_extractors' ? editSrcRezkaUrl.trim() : undefined,
        fallback_urls: fallbackUrls,
        rezka_fallback_urls: src.provider_key === 'online_extractors' ? rezkaFallbackUrls : undefined,
        proxy_mode: editSrcProxyMode,
        proxy_profile_id: editSrcProxyProfileId,
        proxy_media: editSrcProxyMedia,
        config: nextCfg,
      });
      setEditingSourceId(null);
      setEditManifestValidation(null);
      notify(`Источник «${editSrcName.trim() || src.name}» обновлён`);
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось сохранить источник');
    }
  }

  async function handleTestSource(src: MediaSourceInfo) {
    setTestingSourceId(src.source_id);
    try {
      const res = await api.testSource(src.source_id);
      setSourceTestResults((prev) => ({ ...prev, [src.source_id]: res }));
      const pingSuffix = res.ping_ms != null ? ` (${res.ping_ms} мс)` : '';
      notify(`${src.name}: ${res.message}${pingSuffix}`);
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка проверки соединения');
    } finally {
      setTestingSourceId(null);
    }
  }

  async function handleSourceTestSearch(src: MediaSourceInfo, e: FormEvent) {
    e.preventDefault();
    const q = (sourceSearchQueries[src.source_id] || '').trim();
    if (!q) {
      notify('Введите запрос для тестового поиска');
      return;
    }
    setSourceSearchLoadingId(src.source_id);
    try {
      const res = await api.testSourceSearch(src.source_id, q);
      setSourceSearchResults((prev) => ({ ...prev, [src.source_id]: res }));
      if (!res.ok) {
        notify(res.message || `Тестовый поиск в «${src.name}» не дал результатов`);
      }
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка тестового поиска');
    } finally {
      setSourceSearchLoadingId(null);
    }
  }

  async function handleSyncSourceCatalog(src: MediaSourceInfo) {
    setSyncingSourceId(src.source_id);
    try {
      const res = await api.syncSourceCatalog(src.source_id);
      const errNote = res.errors.length > 0 ? ` (ошибки: ${res.errors.join('; ')})` : '';
      notify(`«${src.name}»: загружено/обновлено карточек — ${res.synced}${errNote}`);
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Не удалось обновить каталог источника');
    } finally {
      setSyncingSourceId(null);
    }
  }

  async function handleSyncMetadata(e: FormEvent) {
    e.preventDefault();
    setSyncingMeta(true);
    try {
      const res = await api.syncMetadataCatalog({
        catalog: syncCatalogKind,
        query: syncQuery.trim() || undefined,
        limit: 10,
      });
      setSyncMetaReport(res);
      notify(`Синхронизировано: TMDB — ${res.tmdb_synced}, Shikimori — ${res.shikimori_synced}`);
      void loadTabData();
    } catch (err) {
      notify(err instanceof Error ? err.message : 'Ошибка синхронизации каталогов');
    } finally {
      setSyncingMeta(false);
    }
  }

  const livePos = activeDevice?.live_state?.position_sec ?? 0;
  const liveDur = activeDevice?.live_state?.duration_sec ?? 0;
  const livePct = liveDur > 0 ? Math.min(100, Math.round((livePos / liveDur) * 100)) : 0;

  return (
    <div className="max-w-5xl mx-auto px-4 pt-4 pb-24 md:pb-10 space-y-5">
      {/* Live Feedback Banner */}
      {bannerMsg && (
        <div
          role="status"
          className="px-4 py-3 rounded-xl bg-[#181C23] border border-[#E8A838]/40 text-sm text-slate-100 flex items-center justify-between gap-3"
        >
          <span>{bannerMsg}</span>
          <button
            type="button"
            onClick={() => setBannerMsg(null)}
            className="text-xs text-slate-400 hover:text-white cursor-pointer shrink-0"
          >
            Скрыть
          </button>
        </div>
      )}

      {/* Active TV Status Card */}
      <section
        aria-label="Активный телевизор"
        className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-4 sm:p-5 space-y-4"
      >
        {devices.length > 0 && (
          <div className="flex items-center gap-2 overflow-x-auto no-scrollbar pb-1" role="tablist" aria-label="Привязанные телевизоры">
            {devices.map((d) => {
              const selected = activeDevice?.device_id === d.device_id;
              return (
                <button
                  key={d.device_id}
                  type="button"
                  role="tab"
                  aria-selected={selected}
                  onClick={() => {
                    setSelectedDeviceId(d.device_id);
                    setManagingDevice(false);
                    setConfirmDeleteDevice(false);
                  }}
                  className={`h-9 px-3 rounded-xl text-xs font-medium inline-flex items-center gap-2 whitespace-nowrap shrink-0 border transition-colors cursor-pointer ${
                    selected
                      ? 'bg-[#E8A838]/15 border-[#E8A838]/60 text-white'
                      : 'bg-[#0F1115] border-white/[0.08] text-slate-300 hover:border-white/20'
                  }`}
                >
                  <span
                    className={`w-2 h-2 rounded-full shrink-0 ${
                      d.ws_connected ? 'bg-emerald-500' : 'bg-slate-500'
                    }`}
                    aria-hidden="true"
                  />
                  <span>{d.device_name}</span>
                  <span className="text-[11px] text-slate-400">· {d.profile_name}</span>
                </button>
              );
            })}
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3 min-w-0">
            <div className="w-11 h-11 rounded-xl bg-[#0F1115] border border-white/[0.08] flex items-center justify-center shrink-0">
              <Tv className="w-5 h-5 text-[#E8A838]" aria-hidden="true" />
            </div>
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h2 className="text-base font-semibold text-white truncate">
                  {activeDevice ? activeDevice.device_name : 'Телевизор не подключён'}
                </h2>
              </div>
              <div className="flex items-center gap-2 text-xs text-slate-400 mt-0.5 flex-wrap">
                {activeDevice ? (
                  <>
                    <span className="inline-flex items-center gap-1.5">
                      <span
                        className={`w-2 h-2 rounded-full ${
                          activeDevice.ws_connected ? 'bg-emerald-500' : 'bg-slate-500'
                        }`}
                        aria-hidden="true"
                      />
                      <span className={activeDevice.ws_connected ? 'text-emerald-400' : 'text-slate-400'}>
                        {activeDevice.ws_connected ? 'Онлайн' : 'Офлайн'}
                      </span>
                    </span>
                    <span aria-hidden="true">·</span>
                    <span>Профиль: {activeDevice.profile_name}</span>
                    {devices.length > 1 && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span className="font-mono text-[11px] text-slate-500">
                          Всего ТВ: {devices.length}
                        </span>
                      </>
                    )}
                  </>
                ) : (
                  <span>Выполните привязку в приложении Android TV</span>
                )}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2 shrink-0 flex-wrap">
            {activeDevice && (
              <button
                type="button"
                onClick={() => {
                  setManagingDevice((prev) => !prev);
                  setConfirmDeleteDevice(false);
                }}
                aria-label="Настроить устройство"
                className="h-11 px-3 rounded-xl bg-white/[0.06] hover:bg-white/10 text-xs font-medium text-slate-200 flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
              >
                <Settings className="w-4 h-4" aria-hidden="true" />
                <span className="hidden sm:inline">Настроить</span>
              </button>
            )}
            <button
              type="button"
              onClick={handleSyncNow}
              disabled={!activeDevice}
              className="h-11 px-3.5 rounded-xl bg-white/[0.06] hover:bg-white/10 disabled:opacity-40 text-xs font-medium text-white flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
            >
              <RefreshCw className="w-4 h-4" aria-hidden="true" />
              <span>Обновить экран</span>
            </button>
            <button
              type="button"
              onClick={() => setTab('sources')}
              className="h-11 px-3.5 rounded-xl bg-white/[0.06] hover:bg-white/10 text-xs font-medium text-slate-200 flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
            >
              <AlertTriangle className="w-4 h-4 text-amber-400" aria-hidden="true" />
              <span>Логи ошибок</span>
            </button>
          </div>
        </div>

        {/* Device Edit / Unlink Panel */}
        {activeDevice && managingDevice && (
          <form
            onSubmit={handleSaveDeviceSettings}
            className="p-3.5 rounded-xl bg-[#0F1115] border border-white/10 space-y-3"
          >
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Название телевизора</label>
                <input
                  type="text"
                  value={editDeviceName}
                  onChange={(e) => setEditDeviceName(e.target.value)}
                  className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                />
              </div>
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Профиль на этом ТВ</label>
                <select
                  value={editDeviceProfileId}
                  onChange={(e) => setEditDeviceProfileId(e.target.value)}
                  className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                >
                  {profiles.map((p) => (
                    <option key={p.profile_id} value={p.profile_id}>
                      {p.display_name} ({p.ui_mode === 'senior_tv' ? 'ТВ' : 'ПК'})
                    </option>
                  ))}
                </select>
              </div>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button
                  type="submit"
                  className="h-9 px-3.5 rounded-lg bg-[#E8A838] text-[#0F1115] text-xs font-semibold cursor-pointer"
                >
                  Сохранить
                </button>
                <button
                  type="button"
                  onClick={() => setManagingDevice(false)}
                  className="h-9 px-3 rounded-lg bg-white/[0.06] text-xs text-slate-300 cursor-pointer"
                >
                  Отмена
                </button>
              </div>
              {!confirmDeleteDevice ? (
                <button
                  type="button"
                  onClick={() => setConfirmDeleteDevice(true)}
                  className="h-9 px-3 rounded-lg bg-red-500/15 hover:bg-red-500/25 text-xs text-red-300 inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Отвязать</span>
                </button>
              ) : (
                <button
                  type="button"
                  onClick={handleDeleteActiveDevice}
                  className="h-9 px-3 rounded-lg bg-red-500 text-white text-xs font-semibold cursor-pointer"
                >
                  Подтвердить удаление
                </button>
              )}
            </div>
          </form>
        )}

        {/* Pairing Help & Unpaired Auth Failure Diagnostics */}
        {(!activeDevice || authFailures.length > 0) && (
          <div className="p-3.5 rounded-xl bg-[#0F1115] border border-amber-500/25 space-y-2 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-amber-300">
                {!activeDevice
                  ? 'Как подключить ТВ или телефон (тестово)'
                  : 'Обнаружены непривязанные попытки входа'}
              </span>
              {typeof window !== 'undefined' && (
                <code className="px-2 py-0.5 rounded bg-white/[0.06] font-mono text-[11px] text-slate-200">
                  {window.location.origin}
                </code>
              )}
            </div>
            <p className="text-slate-400">
              В приложении откройте <strong className="text-slate-200">Настройки куратора</strong>, укажите адрес сервера{' '}
              <span className="font-mono text-slate-300">
                {typeof window !== 'undefined' ? window.location.origin : 'http://<ip>:8085'}
              </span>
              , выберите профиль и нажмите <strong className="text-slate-200">«Привязать устройство»</strong> (при переходе со старого сервера нужно привязать заново для получения нового токена).
            </p>
            {authFailures.slice(0, 3).map((f, idx) => (
              <div
                key={`${f.ts}-${idx}`}
                className="pt-2 border-t border-white/[0.06] flex flex-wrap items-center justify-between gap-2 text-[11px]"
              >
                <span className="text-amber-200">
                  IP {f.client_ip} → <code className="font-mono">{f.path}</code>: {describeAuthFailure(f)}
                </span>
                <span className="font-mono text-slate-500">{formatShortDate(f.ts)}</span>
              </div>
            ))}
          </div>
        )}

        {/* Live Playback Info */}
        {activeDevice && (
          <div className="pt-3 border-t border-white/[0.06]">
            {activeDevice.live_state?.state === 'NOW_PLAYING' ||
            activeDevice.live_state?.state === 'PAUSED' ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-3 text-xs">
                  <span className="text-slate-200 font-medium truncate">
                    {activeDevice.live_state.state === 'PAUSED' ? 'На паузе: ' : 'Сейчас смотрит: '}
                    {activeDevice.live_state.title_name || activeDevice.live_state.title_id || 'Воспроизведение'}
                    {activeDevice.live_state.season_number
                      ? ` · С${activeDevice.live_state.season_number}Э${activeDevice.live_state.episode_number}`
                      : ''}
                  </span>
                  <span className="font-mono tabular-nums text-slate-400 shrink-0">
                    {formatDuration(livePos)} / {formatDuration(liveDur)}
                  </span>
                </div>
                <div className="h-1.5 w-full bg-white/10 rounded-full overflow-hidden">
                  <div className="h-full bg-[#E8A838]" style={{ width: `${livePct}%` }} />
                </div>
              </div>
            ) : activeDevice.live_state?.state === 'EXTERNAL_APP' ? (
              <p className="text-xs text-slate-300">
                Открыто внешнее приложение:{' '}
                <span className="font-mono text-slate-200">
                  {activeDevice.live_state.external_app_package || 'Android TV'}
                </span>
              </p>
            ) : (
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-400">
                <span>На главном экране лаунчера</span>
                <span className="font-mono tabular-nums">
                  Был в сети: {formatShortDate(activeDevice.last_seen_at)}
                </span>
              </div>
            )}
          </div>
        )}
      </section>

      {/* Desktop Sub-Nav Tabs (mobile uses fixed bottom bar below) */}
      <nav aria-label="Разделы пульта" className="hidden md:flex items-center gap-2 border-b border-white/[0.08] pb-3">
        {(
          [
            { id: 'remote', label: 'Пульт и поиск', icon: Play },
            { id: 'profile', label: 'История и профиль', icon: History },
            { id: 'tv', label: 'ТВ-каналы (M3U)', icon: Radio },
            { id: 'sources', label: 'Источники и логи', icon: Server },
          ] as const
        ).map(({ id, label, icon: Icon }) => {
          const active = tab === id;
          return (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`h-10 px-4 rounded-xl text-sm font-medium flex items-center gap-2 transition-colors whitespace-nowrap cursor-pointer ${
                active
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:bg-white/[0.06]'
              }`}
            >
              <Icon className="w-4 h-4" aria-hidden="true" />
              <span>{label}</span>
            </button>
          );
        })}
      </nav>

      {/* TAB 1: REMOTE SEARCH & QUICK ACTIONS */}
      {tab === 'remote' && (
        <section className="space-y-4">
          <div className="relative">
            <Search
              className="w-4 h-4 text-slate-400 absolute left-4 top-1/2 -translate-y-1/2 pointer-events-none"
              aria-hidden="true"
            />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Найти фильм, сериал или дораму для ТВ..."
              aria-label="Поиск по каталогу для запуска на ТВ"
              className="w-full h-12 pl-11 pr-4 rounded-xl bg-[#181C23] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
            />
          </div>

          {loadingCatalog ? (
            <div className="py-10 text-center text-sm text-slate-400">Поиск по базе...</div>
          ) : searchResults.length === 0 ? (
            <div className="py-10 px-4 bg-[#181C23] border border-white/[0.08] rounded-2xl text-center space-y-3">
              <p className="text-sm text-slate-300">
                {query.trim()
                  ? `Ничего не найдено по запросу «${query}».`
                  : 'Раздел пока пуст — добавьте источник или воспользуйтесь поиском'}
              </p>
              {!query.trim() && (
                <button
                  type="button"
                  onClick={() => setTab('sources')}
                  className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <Server className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Источники и логи</span>
                </button>
              )}
            </div>
          ) : (
            <div className="space-y-3">
              {searchResults.map((item) => (
                <article
                  key={item.title_id}
                  className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-3.5 flex flex-col sm:flex-row gap-4"
                >
                  <div className="flex gap-3.5 flex-1 min-w-0">
                    <PosterImage
                      src={item.poster_url}
                      alt={item.title}
                      className="w-16 h-24 rounded-xl shrink-0"
                    />
                    <div className="min-w-0 flex-1">
                      <h3 className="text-sm sm:text-base font-semibold text-white truncate">
                        {item.title}
                      </h3>
                      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs text-slate-400 mt-1">
                        <span>{KIND_LABELS[item.content_kind] || item.content_kind}</span>
                        <span aria-hidden="true">·</span>
                        <span className="tabular-nums">{item.year}</span>
                        <span aria-hidden="true">·</span>
                        <span className="font-mono tabular-nums text-[#F2B84B]">
                          ★ {item.rating.toFixed(1)}
                        </span>
                      </div>
                      <p className="text-xs text-slate-400 mt-1.5 line-clamp-2">
                        {item.short_tagline || item.genres_label}
                      </p>
                    </div>
                  </div>

                  <div className="grid grid-cols-3 sm:flex sm:flex-col sm:w-48 gap-2 shrink-0">
                    <button
                      type="button"
                      onClick={() => handleRemotePlay(item)}
                      className="min-h-[44px] sm:min-h-[38px] px-2.5 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] font-semibold text-xs flex items-center justify-center gap-1.5 cursor-pointer"
                    >
                      <Play className="w-3.5 h-3.5 fill-current shrink-0" aria-hidden="true" />
                      <span className="truncate">На ТВ</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => handlePinToTop(item)}
                      className="min-h-[44px] sm:min-h-[38px] px-2.5 rounded-xl bg-white/[0.06] hover:bg-white/10 text-slate-100 font-medium text-xs flex items-center justify-center gap-1.5 cursor-pointer"
                    >
                      <Pin className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                      <span className="truncate">Закрепить</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => setMarkTarget(item)}
                      className="min-h-[44px] sm:min-h-[38px] px-2.5 rounded-xl bg-white/[0.06] hover:bg-white/10 text-slate-200 font-medium text-xs flex items-center justify-center gap-1.5 cursor-pointer"
                    >
                      <CheckCircle2 className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                      <span className="truncate">Смотрели</span>
                    </button>
                  </div>
                </article>
              ))}
            </div>
          )}
        </section>
      )}

      {/* TAB 2: PROFILE & WATCH HISTORY */}
      {tab === 'profile' && (
        <section className="space-y-4">
          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-4 sm:p-5 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <label htmlFor="profile-select" className="block text-xs text-slate-400 mb-1">
                  Профиль просмотра
                </label>
                <select
                  id="profile-select"
                  value={selectedProfileId}
                  onChange={(e) => setSelectedProfileId(e.target.value)}
                  className="h-11 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                >
                  {profiles.map((p) => (
                    <option key={p.profile_id} value={p.profile_id}>
                      {p.display_name} ({p.ui_mode === 'senior_tv' ? 'ТВ' : 'ПК'})
                    </option>
                  ))}
                </select>
              </div>

              <div className="flex items-center gap-2 flex-wrap">
                <button
                  type="button"
                  onClick={() => setCreatingProfile((prev) => !prev)}
                  className="h-11 px-3.5 rounded-xl bg-white/[0.06] hover:bg-white/10 text-xs font-medium text-white flex items-center gap-1.5 cursor-pointer"
                >
                  <Plus className="w-4 h-4" aria-hidden="true" />
                  <span>Новый профиль</span>
                </button>

                {!confirmReset ? (
                  <button
                    type="button"
                    onClick={() => setConfirmReset(true)}
                    className="h-11 px-4 rounded-xl bg-white/[0.06] hover:bg-white/10 text-xs font-medium text-slate-200 flex items-center gap-2 cursor-pointer"
                  >
                    <RotateCcw className="w-4 h-4" aria-hidden="true" />
                    <span>Сбросить опросник</span>
                  </button>
                ) : (
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={handleResetOnboarding}
                      className="h-11 px-4 rounded-xl bg-red-500/20 border border-red-500/40 text-xs font-semibold text-red-200 cursor-pointer"
                    >
                      Подтвердить сброс
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmReset(false)}
                      className="h-11 px-3 rounded-xl bg-white/[0.06] text-xs text-slate-300 cursor-pointer"
                    >
                      Отмена
                    </button>
                  </div>
                )}
              </div>
            </div>

            {creatingProfile && (
              <form
                onSubmit={handleCreateProfile}
                className="p-3.5 rounded-xl bg-[#0F1115] border border-white/10 flex flex-wrap items-end gap-3"
              >
                <div className="flex-1 min-w-[180px]">
                  <label className="block text-[11px] text-slate-400 mb-1">Название профиля (напр. Спальня ТВ)</label>
                  <input
                    type="text"
                    value={newProfileName}
                    onChange={(e) => setNewProfileName(e.target.value)}
                    placeholder="ТВ в спальне"
                    className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                  />
                </div>
                <div>
                  <label className="block text-[11px] text-slate-400 mb-1">Режим</label>
                  <select
                    value={newProfileMode}
                    onChange={(e) => setNewProfileMode(e.target.value as 'senior_tv' | 'web_full')}
                    className="h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                  >
                    <option value="senior_tv">ТВ (спокойный профиль)</option>
                    <option value="web_full">Полный (с аниме и дорамами)</option>
                  </select>
                </div>
                <button
                  type="submit"
                  className="h-10 px-4 rounded-lg bg-[#E8A838] text-[#0F1115] text-xs font-semibold cursor-pointer"
                >
                  Создать
                </button>
              </form>
            )}

            {history && (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 pt-3 border-t border-white/[0.06] text-sm">
                <div>
                  <span className="block text-xs text-slate-400">Опросник вкусов</span>
                  <span className="font-medium text-white">
                    {history.onboarding_completed ? 'Пройден' : 'Ожидает прохождения'}
                  </span>
                </div>
                <div>
                  <span className="block text-xs text-slate-400">Уверенность рекомендаций</span>
                  <span className="font-mono tabular-nums font-medium text-[#F2B84B]">
                    {Math.round(history.profile_confidence * 100)}%
                  </span>
                </div>
                <div>
                  <span className="block text-xs text-slate-400">Стоп-фильтры</span>
                  <span className="text-slate-200 text-xs">
                    {history.content_filters_summary ||
                      (history.stop_filters.length ? history.stop_filters.join(', ') : 'Не заданы')}
                  </span>
                </div>
              </div>
            )}

            {activeProfile?.active_pin && (
              <div className="pt-3 border-t border-white/[0.06] text-xs text-slate-300">
                Активный совет на первом месте ТВ:{' '}
                <span className="font-semibold text-[#F2B84B]">{activeProfile.active_pin.title}</span>{' '}
                · до {formatShortDate(activeProfile.active_pin.expires_at)}
              </div>
            )}
          </div>

          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl overflow-hidden">
            <div className="px-4 py-3 border-b border-white/[0.06] text-sm font-semibold text-white">
              История просмотров и отметок
            </div>
            {!history || history.items.length === 0 ? (
              <div className="p-6 text-center text-sm text-slate-400">
                История пока пуста. Отметьте знакомые фильмы во вкладке «Пульт», чтобы улучшить рекомендации.
              </div>
            ) : (
              <div className="divide-y divide-white/[0.06]">
                {history.items.map((h) => (
                  <div key={h.title_id} className="px-4 py-3 flex items-center justify-between gap-3">
                    <div className="flex items-center gap-3 min-w-0">
                      <PosterImage src={h.poster_url} alt={h.title} className="w-10 h-14 rounded-lg shrink-0" />
                      <div className="min-w-0">
                        <div className="text-sm font-medium text-white truncate">{h.title}</div>
                        <div className="text-xs text-slate-400 mt-0.5">
                          {h.year} · {h.watch_state}
                          {h.user_rating ? ` · Оценка: ${h.user_rating}` : ''}
                        </div>
                      </div>
                    </div>
                    <span className="text-xs font-mono tabular-nums text-slate-500 shrink-0">
                      {formatShortDate(h.updated_at)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </section>
      )}

      {/* TAB 3: IPTV PLAYLISTS & CHANNELS */}
      {tab === 'tv' && (
        <section className="space-y-5">
          {/* Add M3U Form */}
          <form
            onSubmit={handleAddPlaylist}
            className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-4 sm:p-5 space-y-4"
          >
            <h3 className="text-sm font-semibold text-white">Добавить IPTV-плейлист (M3U / XMLTV)</h3>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <input
                type="text"
                value={plName}
                onChange={(e) => setPlName(e.target.value)}
                placeholder="Название плейлиста (например, Домашнее ТВ)"
                aria-label="Название плейлиста"
                className="h-11 px-3.5 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
              />
              <input
                type="url"
                value={plEpgUrl}
                onChange={(e) => setPlEpgUrl(e.target.value)}
                placeholder="URL телепрограммы XMLTV (.xml / .xml.gz) — опционально"
                aria-label="URL телепрограммы XMLTV"
                className="h-11 px-3.5 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
              />
            </div>

            <div className="flex items-center gap-1.5 p-1 bg-[#0F1115] rounded-xl w-fit">
              {(
                [
                  { id: 'text', label: 'Вставить текст' },
                  { id: 'url', label: 'По ссылке URL' },
                  { id: 'file', label: 'Файл .m3u' },
                ] as const
              ).map((m) => (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => setPlMode(m.id)}
                  className={`h-9 px-3 rounded-lg text-xs font-medium cursor-pointer ${
                    plMode === m.id ? 'bg-[#181C23] text-white' : 'text-slate-400 hover:text-slate-200'
                  }`}
                >
                  {m.label}
                </button>
              ))}
            </div>

            {plMode === 'url' && (
              <input
                type="url"
                value={plUrl}
                onChange={(e) => setPlUrl(e.target.value)}
                placeholder="https://example.com/playlist.m3u8"
                aria-label="URL M3U плейлиста"
                className="w-full h-11 px-3.5 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
              />
            )}

            {plMode === 'text' && (
              <textarea
                rows={4}
                value={plText}
                onChange={(e) => setPlText(e.target.value)}
                placeholder={'#EXTM3U\n#EXTINF:-1 group-title="Кино",Кино ТВ\nhttps://example.com/live.m3u8'}
                aria-label="Содержимое M3U плейлиста"
                className="w-full p-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs font-mono text-slate-200 placeholder:text-slate-600 focus:outline-none focus:border-[#E8A838]"
              />
            )}

            {plMode === 'file' && (
              <label className="flex items-center gap-3 h-12 px-4 rounded-xl bg-[#0F1115] border border-dashed border-white/20 text-xs text-slate-300 cursor-pointer">
                <Upload className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                <span>{plFile ? plFile.name : 'Выберите файл .m3u или .m3u8'}</span>
                <input
                  type="file"
                  accept=".m3u,.m3u8,text/plain"
                  onChange={(e) => setPlFile(e.target.files?.[0] || null)}
                  className="sr-only"
                />
              </label>
            )}

            <button
              type="submit"
              disabled={submittingPl}
              className="h-11 px-5 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] font-semibold text-sm cursor-pointer"
            >
              {submittingPl ? 'Импорт...' : 'Импортировать плейлист'}
            </button>
          </form>

          {/* Existing Playlists */}
          {playlists.length > 0 && (
            <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl divide-y divide-white/[0.06]">
              {playlists.map((pl) => (
                <div key={pl.playlist_id} className="p-4 flex flex-wrap items-center justify-between gap-3">
                  <div className="min-w-0">
                    <div className="text-sm font-medium text-white">{pl.name}</div>
                    <div className="text-xs text-slate-400 mt-0.5">
                      {pl.source_type} · Каналов: {pl.channels_count} · Обновлён:{' '}
                      {formatShortDate(pl.last_sync_at)}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={async () => {
                        try {
                          const r = await api.syncTvPlaylist(pl.playlist_id);
                          notify(`Плейлист обновлён: каналов ${r.channels_imported}, EPG ${r.epg_updated}`);
                          void loadTabData();
                        } catch (err) {
                          notify(err instanceof Error ? err.message : 'Ошибка обновления плейлиста');
                        }
                      }}
                      className="h-10 px-3 rounded-xl bg-white/[0.06] hover:bg-white/10 text-xs text-white flex items-center gap-1.5 cursor-pointer"
                    >
                      <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>Обновить</span>
                    </button>
                    <button
                      type="button"
                      aria-label={`Удалить плейлист ${pl.name}`}
                      onClick={async () => {
                        await api.deleteTvPlaylist(pl.playlist_id);
                        notify(`Плейлист «${pl.name}» удалён`);
                        void loadTabData();
                      }}
                      className="w-10 h-10 rounded-xl bg-white/[0.06] hover:bg-red-500/20 text-slate-300 hover:text-red-300 flex items-center justify-center cursor-pointer"
                    >
                      <Trash2 className="w-4 h-4" />
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Channels Management */}
          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl overflow-hidden">
            <div className="px-4 py-3 border-b border-white/[0.06] text-sm font-semibold text-white">
              Каналы ({channels.length})
            </div>
            <div className="divide-y divide-white/[0.06]">
              {channels.map((ch) => (
                <div key={ch.channel_id} className="p-3.5 space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center gap-3 min-w-0">
                      <span className="font-mono tabular-nums text-xs text-slate-400 w-7">
                        {ch.number}
                      </span>
                      <div className="min-w-0">
                        <div className="text-sm font-medium text-white truncate">{ch.name}</div>
                        <div className="text-xs text-slate-400 truncate">
                          {ch.current_program || 'Без телепрограммы'}
                        </div>
                      </div>
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      <select
                        aria-label={`Категория для ${ch.name}`}
                        value={ch.category_id}
                        onChange={async (e) => {
                          await api.patchTvChannel(ch.channel_id, { category_id: e.target.value });
                          void loadTabData();
                        }}
                        className="h-9 px-2.5 rounded-lg bg-[#0F1115] border border-white/10 text-xs text-slate-200"
                      >
                        {tvCategories.map((cat) => (
                          <option key={cat.category_id} value={cat.category_id}>
                            {cat.label}
                          </option>
                        ))}
                      </select>

                      <button
                        type="button"
                        onClick={() => {
                          setEditingFallbackId(
                            editingFallbackId === ch.channel_id ? null : ch.channel_id,
                          );
                          setEditingFallbackVal(ch.fallback_url_upstream || '');
                        }}
                        className="h-9 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-300 cursor-pointer"
                      >
                        Резерв
                      </button>

                      <button
                        type="button"
                        onClick={async () => {
                          await api.patchTvChannel(ch.channel_id, { enabled: !ch.enabled });
                          void loadTabData();
                        }}
                        className={`h-9 px-3 rounded-lg text-xs font-medium cursor-pointer ${
                          ch.enabled
                            ? 'bg-emerald-500/15 text-emerald-300'
                            : 'bg-white/[0.05] text-slate-500'
                        }`}
                      >
                        {ch.enabled ? 'Вкл' : 'Выкл'}
                      </button>
                    </div>
                  </div>

                  {editingFallbackId === ch.channel_id && (
                    <div className="flex items-center gap-2 pl-10">
                      <input
                        type="url"
                        value={editingFallbackVal}
                        onChange={(e) => setEditingFallbackVal(e.target.value)}
                        placeholder="Резервный URL потока (https://...)"
                        className="flex-1 h-9 px-3 rounded-lg bg-[#0F1115] border border-white/10 text-xs text-white"
                      />
                      <button
                        type="button"
                        onClick={async () => {
                          try {
                            await api.patchTvChannel(ch.channel_id, {
                              fallback_url_upstream: editingFallbackVal,
                            });
                            setEditingFallbackId(null);
                            notify('Резервный поток сохранён');
                            void loadTabData();
                          } catch (err) {
                            notify(err instanceof Error ? err.message : 'Некорректный URL');
                          }
                        }}
                        className="h-9 px-3 rounded-lg bg-[#E8A838] text-[#0F1115] text-xs font-semibold cursor-pointer"
                      >
                        Ок
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>
          </div>
        </section>
      )}

      {/* TAB 4: SOURCES & DIAGNOSTICS LOGS */}
      {tab === 'sources' && (
        <section className="space-y-5">
          {/* Live Telemetry Card: Hybrid 3-Tier Library, ARM64 RAM & Harvester */}
          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-4 sm:p-5 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-white flex items-center gap-2">
                  <Activity className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                  <span>Телеметрия библиотеки и сервера (ARM64)</span>
                </h3>
                <p className="text-xs text-slate-400 mt-0.5">
                  Трёхуровневый каталог (RAM LRU + SQLite FTS5 + Live Fallback) и фоновый харвестер
                </p>
              </div>
              <button
                type="button"
                disabled={loadingMetrics}
                onClick={async () => {
                  setLoadingMetrics(true);
                  try {
                    const res = await api.getSystemMetrics();
                    setMetrics(res);
                  } catch {
                    notify('Не удалось обновить телеметрию');
                  } finally {
                    setLoadingMetrics(false);
                  }
                }}
                className="h-8 px-3 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
              >
                <RefreshCw
                  className={`w-3.5 h-3.5 ${loadingMetrics ? 'animate-spin' : ''}`}
                  aria-hidden="true"
                />
                <span>Обновить</span>
              </button>
            </div>

            {metrics ? (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                {/* SQLite & Catalog Size */}
                <div className="p-3.5 rounded-xl bg-[#0F1115] border border-white/[0.06] space-y-2">
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-slate-400 inline-flex items-center gap-1.5">
                      <Database className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                      <span>SQLite FTS5</span>
                    </span>
                    <span className="font-mono tabular-nums text-white font-semibold">
                      {metrics.titles_count.toLocaleString('ru-RU')} карточек
                    </span>
                  </div>
                  <div className="h-1.5 rounded-full bg-white/[0.08] overflow-hidden">
                    <div
                      className={`h-full transition-all ${
                        metrics.db_usage_percent >= 90
                          ? 'bg-red-500'
                          : metrics.db_usage_percent >= 75
                          ? 'bg-amber-400'
                          : 'bg-[#E8A838]'
                      }`}
                      style={{ width: `${Math.min(100, Math.max(2, metrics.db_usage_percent))}%` }}
                    />
                  </div>
                  <div className="flex items-center justify-between text-[11px] font-mono tabular-nums text-slate-400">
                    <span>
                      {metrics.db_size_mb} / {metrics.max_db_size_mb} МБ ({metrics.db_usage_percent}%)
                    </span>
                    <span>{metrics.episodes_count.toLocaleString('ru-RU')} сер.</span>
                  </div>
                </div>

                {/* Process RSS / RAM Limit */}
                <div className="p-3.5 rounded-xl bg-[#0F1115] border border-white/[0.06] space-y-2">
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-slate-400 inline-flex items-center gap-1.5">
                      <Cpu className="w-3.5 h-3.5 text-sky-400" aria-hidden="true" />
                      <span>Память (RSS)</span>
                    </span>
                    <span className="font-mono tabular-nums text-white font-semibold">
                      {metrics.rss_mb} / {metrics.ram_limit_mb} МБ
                    </span>
                  </div>
                  <div className="h-1.5 rounded-full bg-white/[0.08] overflow-hidden">
                    <div
                      className={`h-full transition-all ${
                        metrics.ram_usage_percent >= 85
                          ? 'bg-red-500'
                          : metrics.ram_usage_percent >= 65
                          ? 'bg-amber-400'
                          : 'bg-sky-400'
                      }`}
                      style={{ width: `${Math.min(100, Math.max(2, metrics.ram_usage_percent))}%` }}
                    />
                  </div>
                  <div className="flex items-center justify-between text-[11px] font-mono tabular-nums text-slate-400">
                    <span>Пик: {metrics.peak_rss_mb} МБ</span>
                    <span>
                      LRU: {metrics.ram_cache.entries}/{metrics.ram_cache.max_entries}
                      {metrics.ram_cache.hits !== undefined ? ` · hits ${metrics.ram_cache.hits}` : ''}
                    </span>
                  </div>
                </div>

                {/* Smart Background Harvester */}
                <div className="p-3.5 rounded-xl bg-[#0F1115] border border-white/[0.06] space-y-1.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-slate-400 inline-flex items-center gap-1.5">
                      <Sparkles className="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
                      <span>Харвестер</span>
                    </span>
                    <span
                      className={`font-mono text-[11px] font-medium ${
                        metrics.harvester.paused
                          ? 'text-amber-300'
                          : metrics.harvester.running
                          ? 'text-emerald-400'
                          : 'text-slate-400'
                      }`}
                    >
                      {metrics.harvester.paused
                        ? 'Пауза'
                        : metrics.harvester.running
                        ? 'Активен'
                        : metrics.harvester.state || 'Ожидание'}
                    </span>
                  </div>
                  <div className="text-[11px] text-slate-300 font-mono tabular-nums">
                    Волна: {metrics.harvester.current_wave || '—'}
                    {metrics.harvester.current_year ? ` · год ${metrics.harvester.current_year}` : ''}
                  </div>
                  <div className="text-[11px] text-slate-400 truncate">
                    {metrics.harvester.pause_reason
                      ? `Причина паузы: ${metrics.harvester.pause_reason}`
                      : `Собрано: ${metrics.harvester.total_harvested ?? 0} · Стрим: ${
                          metrics.streaming_active ? 'да' : 'нет'
                        }`}
                  </div>
                </div>
              </div>
            ) : (
              <div className="text-xs text-slate-400">Загрузка метрик сервера...</div>
            )}
          </div>

          {/* Metadata Catalog Sync (TMDB / Shikimori) */}
          <form
            onSubmit={handleSyncMetadata}
            className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-4 sm:p-5 space-y-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-white">
                  Синхронизация каталогов (TMDB / Shikimori)
                </h3>
                <p className="text-xs text-slate-400 mt-0.5">
                  Пополнение базы фильмов, сериалов и календаря онгоингов без нагрузки на сервер видеопотоками
                </p>
              </div>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <select
                aria-label="Каталог метаданных"
                value={syncCatalogKind}
                onChange={(e) =>
                  setSyncCatalogKind(e.target.value as 'all' | 'tmdb' | 'shikimori')
                }
                className="h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs text-white"
              >
                <option value="all">Все (TMDB + Shikimori)</option>
                <option value="tmdb">Только TMDB API</option>
                <option value="shikimori">Только Shikimori API</option>
              </select>
              <input
                type="text"
                value={syncQuery}
                onChange={(e) => setSyncQuery(e.target.value)}
                placeholder="Поиск тайтла (пусто = популярные и онгоинги)"
                aria-label="Запрос поиска для синхронизации"
                className="h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs text-white placeholder:text-slate-500"
              />
              <button
                type="submit"
                disabled={syncingMeta}
                className="h-10 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold flex items-center justify-center gap-1.5 cursor-pointer"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${syncingMeta ? 'animate-spin' : ''}`} aria-hidden="true" />
                <span>{syncingMeta ? 'Загрузка...' : 'Синхронизировать'}</span>
              </button>
            </div>
            {syncMetaReport && (
              <div className="text-xs text-slate-300 flex flex-wrap items-center gap-2 pt-1">
                <span className="text-emerald-400">
                  Обновлено: TMDB ({syncMetaReport.tmdb_synced}), Shikimori ({syncMetaReport.shikimori_synced})
                </span>
                {syncMetaReport.errors.length > 0 && (
                  <span className="text-amber-300">· {syncMetaReport.errors.join(' | ')}</span>
                )}
              </div>
            )}
          </form>

          {/* Offline Cache & SD Card Settings */}
          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl p-4 sm:p-5 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-white flex items-center gap-2">
                  <HardDrive className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                  <span>Оффлайн-кэш серий и накопитель (SD / диск)</span>
                </h3>
                <p className="text-xs text-slate-400 mt-0.5">
                  Ручное скачивание по 1 серии (атомарный .part) и автоматическая очистка через 24 часа после просмотра (85%)
                </p>
              </div>
              {cacheSettings && (
                <div className="text-xs font-mono text-slate-300">
                  Свободно: <span className="text-white font-semibold">{cacheSettings.disk_free_gb} ГБ</span>
                </div>
              )}
            </div>

            <div className="grid grid-cols-1 md:grid-cols-3 gap-3 items-end">
              <div className="md:col-span-2 space-y-1">
                <label className="block text-[11px] text-slate-400">Путь к папке кэша (media_cache_dir)</label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    value={cacheDirInput}
                    onChange={(e) => setCacheDirInput(e.target.value)}
                    placeholder="/mnt/sdcard/beacon_cache"
                    className="flex-1 h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs font-mono text-white"
                  />
                  <button
                    type="button"
                    onClick={async () => {
                      const res = await api.checkCacheDir(cacheDirInput);
                      setCacheCheckResult(res);
                      notify(
                        res.ok
                          ? `Папка доступна для записи (${res.free_gb} ГБ свободно)`
                          : res.error || 'Папка недоступна',
                      );
                    }}
                    className="h-10 px-3 rounded-xl bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 whitespace-nowrap cursor-pointer"
                  >
                    Проверить права
                  </button>
                </div>
              </div>

              <div className="space-y-1">
                <label className="block text-[11px] text-slate-400">Минимальный резерв (ГБ)</label>
                <input
                  type="number"
                  min={0.1}
                  max={500}
                  step={0.1}
                  value={cacheMinFreeGb}
                  onChange={(e) => setCacheMinFreeGb(e.target.value)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs font-mono text-white"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <label className="flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={cacheAutoCleanup24h}
                  onChange={(e) => setCacheAutoCleanup24h(e.target.checked)}
                  className="accent-[#E8A838]"
                />
                <span>Автоочистка: удалять серию через 24 часа после просмотра (85%)</span>
              </label>

              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={scanningCache}
                  onClick={async () => {
                    setScanningCache(true);
                    try {
                      const scan = await api.scanCacheDir();
                      notify(
                        `Скан завершён: файлов ${scan.scanned_files}, привязано ${scan.adopted}, готово ${scan.ready_count}`,
                      );
                      void loadTabData();
                    } catch (err) {
                      notify(err instanceof Error ? err.message : 'Ошибка сканирования папки');
                    } finally {
                      setScanningCache(false);
                    }
                  }}
                  className="h-9 px-3.5 rounded-xl bg-white/[0.06] hover:bg-white/12 text-xs font-medium text-white inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <FolderSearch className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                  <span>{scanningCache ? 'Сканирование...' : 'Пересканировать папку кэша'}</span>
                </button>

                <button
                  type="button"
                  disabled={savingCacheCfg}
                  onClick={async () => {
                    setSavingCacheCfg(true);
                    try {
                      const saved = await api.updateCacheSettings({
                        media_cache_dir: cacheDirInput,
                        min_free_gb: Number(cacheMinFreeGb) || 1.5,
                        auto_cleanup_24h: cacheAutoCleanup24h,
                      });
                      setCacheSettings(saved);
                      setCacheCheckResult(null);
                      notify('Настройки кэша сохранены');
                    } catch (err) {
                      notify(err instanceof Error ? err.message : 'Ошибка сохранения настроек кэша');
                    } finally {
                      setSavingCacheCfg(false);
                    }
                  }}
                  className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold cursor-pointer"
                >
                  {savingCacheCfg ? 'Сохранение...' : 'Сохранить'}
                </button>
              </div>
            </div>

            {cacheCheckResult && (
              <div
                className={`text-xs px-3 py-2 rounded-lg border ${
                  cacheCheckResult.ok
                    ? 'bg-emerald-500/10 border-emerald-500/20 text-emerald-300'
                    : 'bg-red-500/10 border-red-500/20 text-red-300'
                }`}
              >
                {cacheCheckResult.ok
                  ? `Доступ на запись подтверждён (${cacheCheckResult.path} · свободно ${cacheCheckResult.free_gb} ГБ)`
                  : cacheCheckResult.error}
              </div>
            )}

            {cacheQueue.length > 0 && (
              <div className="pt-2 border-t border-white/[0.06] space-y-1.5">
                <div className="text-[11px] font-medium text-slate-400">
                  Локальный кэш и очередь скачивания ({cacheQueue.length})
                </div>
                <div className="max-h-40 overflow-y-auto divide-y divide-white/[0.05] rounded-xl bg-[#0F1115] border border-white/[0.06]">
                  {cacheQueue.map((item) => (
                    <div
                      key={item.cache_id}
                      className="px-3 py-2 flex items-center justify-between gap-2 text-xs"
                    >
                      <div className="min-w-0">
                        <span className="text-white font-medium truncate">
                          {item.title_name || item.title_id} · С{item.season_number}Е{item.episode_number}
                        </span>
                        <span className="ml-2 font-mono text-[11px] text-slate-400">
                          {item.status === 'READY'
                            ? `Готово (${Math.round(item.size_bytes / (1024 * 1024))} МБ)`
                            : item.status === 'DOWNLOADING'
                            ? `Загрузка ${item.progress_percent || 0}%`
                            : item.status === 'QUEUED'
                            ? 'В очереди'
                            : `Ошибка: ${item.error_message || 'сбой'}`}
                        </span>
                      </div>
                      <button
                        type="button"
                        onClick={async () => {
                          await api.deleteCachedEpisode(item.episode_id);
                          void loadTabData();
                        }}
                        aria-label={`Удалить кэш ${item.file_name}`}
                        className="p-1.5 rounded-lg hover:bg-red-500/20 text-slate-400 hover:text-red-300 cursor-pointer"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>

          {/* Video & Metadata Sources */}
          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl overflow-hidden">
            <div className="px-4 py-3 border-b border-white/[0.06] flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-white">Источники контента и потоков</h3>
                <p className="text-[11px] text-slate-400">
                  Мастер подключения без правки кода, роли, зеркала, прокси и экспорт/импорт конфигурации
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={exportingSources}
                  onClick={() => void handleExportSourcesJson()}
                  className="h-9 px-3 rounded-xl bg-white/[0.06] hover:bg-white/10 disabled:opacity-50 text-xs font-medium text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <Download className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                  <span>{exportingSources ? 'Экспорт...' : 'Экспорт JSON'}</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setImportingOpen((prev) => !prev);
                    setImportResult(null);
                  }}
                  className={`h-9 px-3 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer ${
                    importingOpen
                      ? 'bg-[#E8A838]/20 text-[#F2B84B]'
                      : 'bg-white/[0.06] hover:bg-white/10 text-slate-200'
                  }`}
                >
                  <Upload className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                  <span>Импорт JSON</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setAddingSource((prev) => {
                      const next = !prev;
                      if (next) {
                        const first = SOURCE_PRESETS.find((p) => p.category === 'metadata') || SOURCE_PRESETS[0];
                        applySourcePreset(first);
                      }
                      return next;
                    });
                  }}
                  className="h-9 px-3 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <Plus className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Добавить источник</span>
                </button>
              </div>
            </div>

            {/* JSON Import Panel */}
            {importingOpen && (
              <form
                onSubmit={handleImportSourcesJson}
                className="p-4 bg-[#0F1115]/80 border-b border-white/[0.08] space-y-3"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="text-xs font-semibold text-white">
                      Импорт конфигурации источников (JSON)
                    </div>
                    <div className="text-[11px] text-slate-400">
                      Загрузите файл экспорта или вставьте JSON. Замаскированные секреты существующих источников сохраняются.
                    </div>
                  </div>
                  <label className="h-8 px-3 rounded-lg bg-white/[0.08] hover:bg-white/15 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer">
                    <Upload className="w-3.5 h-3.5" />
                    <span>Выбрать файл .json</span>
                    <input
                      type="file"
                      accept=".json,application/json"
                      className="hidden"
                      onChange={async (e) => {
                        const file = e.target.files?.[0];
                        if (!file) return;
                        const text = await file.text();
                        setImportJsonText(text);
                      }}
                    />
                  </label>
                </div>

                <textarea
                  rows={5}
                  value={importJsonText}
                  onChange={(e) => setImportJsonText(e.target.value)}
                  placeholder='{"schema_version": 2, "sources": [...]}'
                  className="w-full p-3 rounded-xl bg-[#181C23] border border-white/10 text-xs font-mono text-white placeholder:text-slate-500"
                />

                <div className="flex flex-wrap items-center justify-between gap-3">
                  <select
                    value={importMode}
                    onChange={(e) => setImportMode(e.target.value as 'merge' | 'skip_existing')}
                    className="h-9 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                  >
                    <option value="merge">Обновлять существующие и добавлять новые</option>
                    <option value="skip_existing">Только добавлять новые (пропускать существующие)</option>
                  </select>
                  <div className="flex items-center gap-2">
                    <button
                      type="submit"
                      disabled={importingBusy || !importJsonText.trim()}
                      className="h-9 px-4 rounded-lg bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold cursor-pointer"
                    >
                      {importingBusy ? 'Импорт...' : 'Импортировать'}
                    </button>
                    <button
                      type="button"
                      onClick={() => setImportingOpen(false)}
                      className="h-9 px-3 rounded-lg bg-white/[0.06] text-xs text-slate-300 cursor-pointer"
                    >
                      Закрыть
                    </button>
                  </div>
                </div>

                {importResult && (
                  <div className="p-3 rounded-xl bg-[#181C23] border border-white/10 text-xs space-y-1">
                    <div className="text-emerald-300 tabular-nums">
                      Создано: {importResult.created} · Обновлено: {importResult.updated} · Пропущено:{' '}
                      {importResult.skipped}
                    </div>
                    {importResult.errors.length > 0 && (
                      <div className="text-amber-300 space-y-0.5">
                        {importResult.errors.map((err, i) => (
                          <div key={i}>• {err}</div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </form>
            )}

            {/* Tabbed No-Code Add Source Wizard */}
            {addingSource && (
              <form
                onSubmit={handleCreateSource}
                className="p-4 bg-[#0F1115]/70 border-b border-white/[0.08] space-y-4"
              >
                {/* 3 Role Category Tabs */}
                <div className="flex flex-wrap gap-1.5 p-1 rounded-xl bg-[#181C23] border border-white/[0.08]">
                  {WIZARD_CATEGORIES.map((cat) => {
                    const isActive = wizardCategory === cat.key;
                    return (
                      <button
                        key={cat.key}
                        type="button"
                        onClick={() => {
                          setWizardCategory(cat.key);
                          const firstInCat = SOURCE_PRESETS.find((p) => p.category === cat.key);
                          if (firstInCat) applySourcePreset(firstInCat);
                        }}
                        className={`flex-1 min-w-[160px] px-3 py-2 rounded-lg text-left transition cursor-pointer ${
                          isActive
                            ? 'bg-[#E8A838] text-[#0F1115]'
                            : 'text-slate-300 hover:bg-white/[0.05] hover:text-white'
                        }`}
                      >
                        <div className="text-xs font-semibold">{cat.label}</div>
                        <div className={`text-[10px] ${isActive ? 'text-[#0F1115]/80' : 'text-slate-500'}`}>
                          {cat.subtitle}
                        </div>
                      </button>
                    );
                  })}
                </div>

                {/* Presets inside Selected Category */}
                <div className="space-y-1.5">
                  <div className="text-[11px] font-medium text-slate-400">
                    Выберите драйвер / шаблон
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {SOURCE_PRESETS.filter((p) => p.category === wizardCategory).map((preset) => {
                      const isActive = activePresetId === preset.id;
                      return (
                        <button
                          key={preset.id}
                          type="button"
                          onClick={() => applySourcePreset(preset)}
                          title={preset.hint}
                          className={`h-8 px-3 rounded-lg text-xs font-medium transition cursor-pointer border ${
                            isActive
                              ? 'bg-[#E8A838]/20 border-[#E8A838]/60 text-[#F2B84B]'
                              : 'bg-[#181C23] border-white/10 text-slate-300 hover:border-white/25 hover:text-white'
                          }`}
                        >
                          {preset.label}
                        </button>
                      );
                    })}
                  </div>
                  {SOURCE_PRESETS.find((p) => p.id === activePresetId)?.hint && (
                    <div className="text-[11px] text-slate-400">
                      {SOURCE_PRESETS.find((p) => p.id === activePresetId)?.hint}
                    </div>
                  )}
                </div>

                {/* Common Row: Provider Type, Name, Separate Priorities */}
                <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
                  <div>
                    <label className="block text-[11px] text-slate-400 mb-1">Драйвер</label>
                    <select
                      value={newSrcType}
                      onChange={(e) => {
                        setNewSrcType(e.target.value as SourceProviderKey);
                        setManifestValidation(null);
                      }}
                      className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                    >
                      <option value="tmdb_catalog">TMDB Каталог</option>
                      <option value="shikimori_catalog">Shikimori Каталог</option>
                      <option value="anilist_catalog">AniList + Ani.zip (GraphQL)</option>
                      <option value="tvmaze_catalog">TVmaze (Сериалы и график)</option>
                      <option value="kinopoisk_catalog">Kinopoisk Unofficial API</option>
                      <option value="online_extractors">Онлайн-экстракторы (AniLiberty / HDRezka)</option>
                      <option value="stremio_addon">Stremio HTTP-аддон (manifest.json)</option>
                      <option value="lampac_bridge">Lampac NextGen Bridge</option>
                      <option value="playlist_provider">M3U8 / Xtream Codes Плейлист</option>
                      <option value="custom_http">Свой HTTP JSON / RSS (No-Code)</option>
                      <option value="torznab">Torznab (Jackett / Prowlarr)</option>
                      <option value="jacred">JacRed (Торрент-агрегатор)</option>
                      <option value="torrent_rss">Torrent RSS / Nyaa RSS</option>
                    </select>
                  </div>
                  <div>
                    <label className="block text-[11px] text-slate-400 mb-1">Название</label>
                    <input
                      type="text"
                      value={newSrcName}
                      onChange={(e) => setNewSrcName(e.target.value)}
                      placeholder={
                        newSrcType === 'stremio_addon'
                          ? 'Автозаполнится из manifest.json'
                          : 'Название источника'
                      }
                      className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                    />
                  </div>
                  <div>
                    <label className="block text-[11px] text-slate-400 mb-1">
                      Приоритет каталога (1 = первый)
                    </label>
                    <input
                      type="number"
                      min={1}
                      max={999}
                      value={newSrcCatalogPriority}
                      onChange={(e) => setNewSrcCatalogPriority(Number(e.target.value) || 30)}
                      className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono tabular-nums text-white"
                    />
                  </div>
                  <div>
                    <label className="block text-[11px] text-slate-400 mb-1">
                      Приоритет потоков (1 = первый)
                    </label>
                    <input
                      type="number"
                      min={1}
                      max={999}
                      value={newSrcStreamPriority}
                      onChange={(e) => setNewSrcStreamPriority(Number(e.target.value) || 30)}
                      className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono tabular-nums text-white"
                    />
                  </div>
                </div>

                {/* Provider-Specific Clean Forms */}
                {newSrcType === 'online_extractors' && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        AniLiberty API v1 (аниме)
                      </label>
                      <input
                        type="url"
                        value={newSrcAniLibertyUrl}
                        onChange={(e) => setNewSrcAniLibertyUrl(e.target.value)}
                        placeholder="https://aniliberty.top/api/v1"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        Зеркало HDRezka (фильмы, сериалы, дорамы)
                      </label>
                      <input
                        type="url"
                        value={newSrcRezkaUrl}
                        onChange={(e) => setNewSrcRezkaUrl(e.target.value)}
                        placeholder="https://hdrezka.ag"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        Резервные зеркала AniLiberty (через запятую)
                      </label>
                      <input
                        type="text"
                        value={newSrcFallbackUrls}
                        onChange={(e) => setNewSrcFallbackUrls(e.target.value)}
                        placeholder="https://anilibria.top/api/v1"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        Резервные зеркала HDRezka (через запятую)
                      </label>
                      <input
                        type="text"
                        value={newSrcRezkaFallbackUrls}
                        onChange={(e) => setNewSrcRezkaFallbackUrls(e.target.value)}
                        placeholder="https://rezka.ag, https://hdrezka.co"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                  </div>
                )}

                {newSrcType === 'stremio_addon' && (
                  <div className="space-y-2.5">
                    <label className="block text-[11px] text-slate-400">
                      URL manifest.json (автовалидация перед сохранением)
                    </label>
                    <div className="flex flex-col sm:flex-row gap-2">
                      <input
                        type="url"
                        value={newSrcBaseUrl}
                        onChange={(e) => {
                          setNewSrcBaseUrl(e.target.value);
                          setManifestValidation(null);
                        }}
                        onBlur={() => {
                          if (newSrcBaseUrl.trim().includes('manifest.json') && !manifestValidation) {
                            void handleValidateStremio(newSrcBaseUrl, 'new');
                          }
                        }}
                        placeholder="https://addon.example.com/manifest.json"
                        className="flex-1 h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                      <button
                        type="button"
                        disabled={validatingManifest || !newSrcBaseUrl.trim()}
                        onClick={() => handleValidateStremio(newSrcBaseUrl, 'new')}
                        className="h-10 px-3.5 rounded-lg bg-white/[0.08] hover:bg-white/15 disabled:opacity-40 text-xs text-white whitespace-nowrap cursor-pointer"
                      >
                        {validatingManifest ? 'Проверка...' : 'Проверить manifest.json'}
                      </button>
                    </div>
                    {manifestValidation && (
                      <div
                        className={`p-3 rounded-xl border text-xs space-y-1 ${
                          !manifestValidation.ok
                            ? 'bg-red-500/10 border-red-500/30 text-red-300'
                            : manifestValidation.is_torrent_only_suspect || !manifestValidation.has_stream
                            ? 'bg-amber-500/10 border-amber-500/30 text-amber-200'
                            : 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
                        }`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2 font-medium">
                          <span>{manifestValidation.message}</span>
                          {manifestValidation.ping_ms != null && (
                            <span className="font-mono tabular-nums text-[11px]">
                              {manifestValidation.ping_ms} мс
                            </span>
                          )}
                        </div>
                        {manifestValidation.ok && (
                          <div className="text-[11px] opacity-85">
                            Ресурсы: {(manifestValidation.resources || []).join(', ') || '—'} · Типы:{' '}
                            {(manifestValidation.types || []).join(', ') || '—'}
                          </div>
                        )}
                        {manifestValidation.warning && (
                          <div className="text-[11px] text-amber-300 flex items-center gap-1.5 pt-0.5">
                            <AlertTriangle className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                            <span>{manifestValidation.warning}</span>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {newSrcType === 'lampac_bridge' && (
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        Адрес сервера Lampac
                      </label>
                      <input
                        type="url"
                        value={newSrcBaseUrl}
                        onChange={(e) => setNewSrcBaseUrl(e.target.value)}
                        placeholder="http://192.168.100.10:9118"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">Эндпоинт</label>
                      <input
                        type="text"
                        value={newSrcEndpoint}
                        onChange={(e) => setNewSrcEndpoint(e.target.value)}
                        placeholder="/lite/rezka"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">Token (опц.)</label>
                      <input
                        type="password"
                        value={newSrcToken}
                        onChange={(e) => setNewSrcToken(e.target.value)}
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                  </div>
                )}

                {(newSrcType === 'tmdb_catalog' ||
                  newSrcType === 'shikimori_catalog' ||
                  newSrcType === 'anilist_catalog' ||
                  newSrcType === 'tvmaze_catalog' ||
                  newSrcType === 'kinopoisk_catalog') && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        Base URL API
                      </label>
                      <input
                        type="url"
                        value={newSrcBaseUrl}
                        onChange={(e) => setNewSrcBaseUrl(e.target.value)}
                        placeholder={
                          newSrcType === 'tmdb_catalog'
                            ? 'https://api.themoviedb.org/3'
                            : newSrcType === 'shikimori_catalog'
                            ? 'https://shikimori.io/api'
                            : newSrcType === 'anilist_catalog'
                            ? 'https://graphql.anilist.co'
                            : newSrcType === 'tvmaze_catalog'
                            ? 'https://api.tvmaze.com'
                            : 'https://kinopoiskapiunofficial.tech/api/v2.2'
                        }
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    {(newSrcType === 'tmdb_catalog' || newSrcType === 'kinopoisk_catalog') && (
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">
                          {newSrcType === 'kinopoisk_catalog'
                            ? 'X-API-KEY (Kinopoisk Unofficial, лимит 500/сутки)'
                            : 'TMDB API Key (опц., если не задан в .env)'}
                        </label>
                        <input
                          type="password"
                          value={newSrcToken}
                          onChange={(e) => setNewSrcToken(e.target.value)}
                          placeholder={
                            newSrcType === 'kinopoisk_catalog'
                              ? 'Вставьте ключ с kinopoiskapiunofficial.tech'
                              : 'Используется системный TMDB_API_KEY'
                          }
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                        />
                      </div>
                    )}
                    {newSrcType === 'anilist_catalog' && (
                      <div className="flex items-end pb-2 text-[11px] text-emerald-300">
                        Работает без API-ключа · автоматический кросс-маппинг через api.ani.zip (MAL/IMDb/TMDB/TVDB)
                      </div>
                    )}
                    {newSrcType === 'tvmaze_catalog' && (
                      <div className="flex items-end pb-2 text-[11px] text-emerald-300">
                        Бесплатный REST API без ключа · серии, даты выхода и IMDb ID
                      </div>
                    )}
                  </div>
                )}

                {newSrcType === 'playlist_provider' && (
                  <div className="space-y-3">
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => setNewPlMode('m3u')}
                        className={`h-8 px-3 rounded-lg text-xs font-medium cursor-pointer border ${
                          newPlMode === 'm3u'
                            ? 'bg-[#E8A838]/20 border-[#E8A838]/60 text-[#F2B84B]'
                            : 'bg-[#181C23] border-white/10 text-slate-300'
                        }`}
                      >
                        M3U / M3U8 URL или текст
                      </button>
                      <button
                        type="button"
                        onClick={() => setNewPlMode('xtream')}
                        className={`h-8 px-3 rounded-lg text-xs font-medium cursor-pointer border ${
                          newPlMode === 'xtream'
                            ? 'bg-[#E8A838]/20 border-[#E8A838]/60 text-[#F2B84B]'
                            : 'bg-[#181C23] border-white/10 text-slate-300'
                        }`}
                      >
                        Xtream Codes API
                      </button>
                    </div>

                    {newPlMode === 'm3u' ? (
                      <div className="space-y-2.5">
                        <div>
                          <label className="block text-[11px] text-slate-400 mb-1">
                            Ссылка на плейлист M3U / M3U8
                          </label>
                          <input
                            type="url"
                            value={newPlUrl}
                            onChange={(e) => setNewPlUrl(e.target.value)}
                            placeholder="https://example.com/vod-playlist.m3u8"
                            className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                          />
                        </div>
                        <div>
                          <label className="block text-[11px] text-slate-400 mb-1">
                            Или вставьте содержимое #EXTM3U напрямую (опц.)
                          </label>
                          <textarea
                            rows={3}
                            value={newPlText}
                            onChange={(e) => setNewPlText(e.target.value)}
                            placeholder={'#EXTM3U\n#EXTINF:-1 group-title="Movies",Inception (2010)\nhttps://cdn.example.com/inception.m3u8'}
                            className="w-full p-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white placeholder:text-slate-500"
                          />
                        </div>
                      </div>
                    ) : (
                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                        <div>
                          <label className="block text-[11px] text-slate-400 mb-1">
                            URL сервера Xtream
                          </label>
                          <input
                            type="url"
                            value={newXtreamUrl}
                            onChange={(e) => setNewXtreamUrl(e.target.value)}
                            placeholder="http://xtream.example.com:8080"
                            className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                          />
                        </div>
                        <div>
                          <label className="block text-[11px] text-slate-400 mb-1">Логин</label>
                          <input
                            type="text"
                            value={newXtreamUser}
                            onChange={(e) => setNewXtreamUser(e.target.value)}
                            className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                          />
                        </div>
                        <div>
                          <label className="block text-[11px] text-slate-400 mb-1">Пароль</label>
                          <input
                            type="password"
                            value={newXtreamPass}
                            onChange={(e) => setNewXtreamPass(e.target.value)}
                            className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                          />
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {newSrcType === 'custom_http' && (
                  <div className="space-y-3">
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">Формат ответа</label>
                        <select
                          value={newHttpFormat}
                          onChange={(e) => setNewHttpFormat(e.target.value as 'json' | 'rss')}
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                        >
                          <option value="json">JSON API (JSONPath)</option>
                          <option value="rss">RSS / Atom XML</option>
                        </select>
                      </div>
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">
                          Путь к списку ({newHttpFormat === 'json' ? 'напр. data.items' : 'напр. channel/item'})
                        </label>
                        <input
                          type="text"
                          value={newHttpItemsPath}
                          onChange={(e) => setNewHttpItemsPath(e.target.value)}
                          placeholder={newHttpFormat === 'json' ? 'data.items' : 'item'}
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">Тип контента по умолчанию</label>
                        <select
                          value={newHttpDefaultKind}
                          onChange={(e) => setNewHttpDefaultKind(e.target.value)}
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                        >
                          <option value="MOVIE">Фильмы</option>
                          <option value="SERIES">Сериалы</option>
                          <option value="ANIME">Аниме</option>
                          <option value="DORAMA">Дорамы</option>
                        </select>
                      </div>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">
                          URL-шаблон каталога (поддерживает {'{page}'})
                        </label>
                        <input
                          type="text"
                          value={newHttpCatalogTpl}
                          onChange={(e) => setNewHttpCatalogTpl(e.target.value)}
                          placeholder="https://api.example.com/catalog?page={page}"
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">
                          URL-шаблон поиска ({'{query}'}, {'{imdb_id}'}, {'{year}'})
                        </label>
                        <input
                          type="text"
                          value={newHttpSearchTpl}
                          onChange={(e) => setNewHttpSearchTpl(e.target.value)}
                          placeholder="https://api.example.com/search?q={query}&imdb={imdb_id}"
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                    </div>

                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">
                          URL-шаблон потока (опц.: {'{imdb_id}'}, {'{season}'}, {'{episode}'})
                        </label>
                        <input
                          type="text"
                          value={newHttpStreamTpl}
                          onChange={(e) => setNewHttpStreamTpl(e.target.value)}
                          placeholder="https://api.example.com/stream?imdb={imdb_id}&s={season}&e={episode}"
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[11px] text-slate-400 mb-1">
                          HTTP-заголовки JSON (опц.)
                        </label>
                        <input
                          type="text"
                          value={newHttpHeadersJson}
                          onChange={(e) => setNewHttpHeadersJson(e.target.value)}
                          placeholder='{"X-API-KEY": "..."}'
                          className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                    </div>

                    <div className="grid grid-cols-2 sm:grid-cols-5 gap-2">
                      <div>
                        <label className="block text-[10px] text-slate-400 mb-1">Поле title</label>
                        <input
                          type="text"
                          value={newHttpTitleField}
                          onChange={(e) => setNewHttpTitleField(e.target.value)}
                          className="w-full h-8 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[10px] text-slate-400 mb-1">Поле poster</label>
                        <input
                          type="text"
                          value={newHttpPosterField}
                          onChange={(e) => setNewHttpPosterField(e.target.value)}
                          className="w-full h-8 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[10px] text-slate-400 mb-1">Поле stream_url</label>
                        <input
                          type="text"
                          value={newHttpStreamField}
                          onChange={(e) => setNewHttpStreamField(e.target.value)}
                          className="w-full h-8 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[10px] text-slate-400 mb-1">Поле year</label>
                        <input
                          type="text"
                          value={newHttpYearField}
                          onChange={(e) => setNewHttpYearField(e.target.value)}
                          className="w-full h-8 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                      <div>
                        <label className="block text-[10px] text-slate-400 mb-1">Поле imdb_id</label>
                        <input
                          type="text"
                          value={newHttpImdbField}
                          onChange={(e) => setNewHttpImdbField(e.target.value)}
                          className="w-full h-8 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                        />
                      </div>
                    </div>
                  </div>
                )}

                {newSrcType === 'torznab' && (
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        URL Torznab API (Jackett / Prowlarr)
                      </label>
                      <input
                        type="url"
                        value={newSrcBaseUrl}
                        onChange={(e) => setNewSrcBaseUrl(e.target.value)}
                        placeholder="http://127.0.0.1:9117/api/v2.0/indexers/all/results/torznab/api"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white font-mono"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">API-ключ Torznab</label>
                      <input
                        type="password"
                        value={newSrcToken}
                        onChange={(e) => setNewSrcToken(e.target.value)}
                        placeholder="Ключ Jackett / Prowlarr"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        Категории Torznab (опц., напр. 2000,5000,5070)
                      </label>
                      <input
                        type="text"
                        value={newTorrentCats}
                        onChange={(e) => setNewTorrentCats(e.target.value)}
                        placeholder="2000,5000,5070"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white font-mono"
                      />
                    </div>
                  </div>
                )}

                {newSrcType === 'jacred' && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">URL JacRed / зеркала</label>
                      <input
                        type="url"
                        value={newSrcBaseUrl}
                        onChange={(e) => setNewSrcBaseUrl(e.target.value)}
                        placeholder="https://jacred.xyz"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white font-mono"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">API Key (опционально)</label>
                      <input
                        type="password"
                        value={newSrcToken}
                        onChange={(e) => setNewSrcToken(e.target.value)}
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      />
                    </div>
                  </div>
                )}

                {newSrcType === 'torrent_rss' && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">
                        URL Nyaa / зеркала или RSS-ленты
                      </label>
                      <input
                        type="text"
                        value={newSrcBaseUrl}
                        onChange={(e) => setNewSrcBaseUrl(e.target.value)}
                        placeholder="https://nyaa.si или https://feed.example.com/rss?q={query}"
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white font-mono"
                      />
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">Категория Nyaa</label>
                      <select
                        value={newNyaaCategory}
                        onChange={(e) => setNewNyaaCategory(e.target.value)}
                        className="w-full h-10 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      >
                        <option value="1_4">Anime — Raw (японский оригинал без субтитров)</option>
                        <option value="1_0">Anime — Все категории</option>
                        <option value="1_2">Anime — English-translated</option>
                        <option value="1_3">Anime — Non-English-translated</option>
                        <option value="4_4">Live Action — Raw</option>
                        <option value="0_0">Все категории</option>
                      </select>
                    </div>
                  </div>
                )}

                {/* Common Fallback Mirrors (for non-online_extractors where it isn't already shown above) */}
                {newSrcType !== 'online_extractors' && (
                  <div>
                    <label className="block text-[11px] text-slate-400 mb-1">
                      Резервные зеркала / fallback_urls (через запятую, опц.)
                    </label>
                    <input
                      type="text"
                      value={newSrcFallbackUrls}
                      onChange={(e) => setNewSrcFallbackUrls(e.target.value)}
                      placeholder="https://mirror1.example.com, https://mirror2.example.com"
                      className="w-full h-9 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                    />
                  </div>
                )}

                {/* Roles & Proxy Split-Routing */}
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 pt-2 border-t border-white/[0.06]">
                  <div>
                    <div className="text-[11px] text-slate-400 mb-1.5">Роли источника</div>
                    <div className="flex flex-wrap gap-2">
                      {ROLE_OPTIONS.map((roleOpt) => {
                        const checked = newSrcRoles.includes(roleOpt.key);
                        return (
                          <label
                            key={roleOpt.key}
                            className={`h-8 px-2.5 rounded-lg border text-xs inline-flex items-center gap-1.5 cursor-pointer select-none ${
                              checked
                                ? 'bg-[#E8A838]/15 border-[#E8A838]/50 text-[#F2B84B]'
                                : 'bg-[#181C23] border-white/10 text-slate-300'
                            }`}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() => setNewSrcRoles((prev) => toggleRole(prev, roleOpt.key))}
                              className="accent-[#E8A838]"
                            />
                            <span>{roleOpt.label}</span>
                          </label>
                        );
                      })}
                    </div>
                  </div>

                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">Прокси</label>
                      <select
                        value={newSrcProxyMode}
                        onChange={(e) => setNewSrcProxyMode(e.target.value as ProxyMode)}
                        className="w-full h-9 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                      >
                        <option value="direct">Напрямую</option>
                        <option value="proxy">Через прокси</option>
                        <option value="auto_fallback">Авто-фоллбэк</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-[11px] text-slate-400 mb-1">Профиль</label>
                      <select
                        disabled={newSrcProxyMode === 'direct'}
                        value={newSrcProxyProfileId}
                        onChange={(e) => setNewSrcProxyProfileId(e.target.value)}
                        className="w-full h-9 px-2 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white disabled:opacity-45"
                      >
                        <option value="">По умолчанию</option>
                        {proxyProfiles.map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="flex items-end pb-1.5">
                      <label className="inline-flex items-center gap-1.5 text-xs text-slate-200 cursor-pointer">
                        <input
                          type="checkbox"
                          disabled={newSrcProxyMode === 'direct'}
                          checked={newSrcProxyMedia}
                          onChange={(e) => setNewSrcProxyMedia(e.target.checked)}
                          className="accent-[#E8A838] disabled:opacity-40"
                        />
                        <span>+ видео</span>
                      </label>
                    </div>
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="submit"
                    disabled={submittingSrc}
                    className="h-9 px-4 rounded-lg bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold cursor-pointer"
                  >
                    {submittingSrc ? 'Сохранение...' : 'Сохранить источник'}
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setAddingSource(false);
                      setManifestValidation(null);
                    }}
                    className="h-9 px-3 rounded-lg bg-white/[0.06] text-xs text-slate-300 cursor-pointer"
                  >
                    Отмена
                  </button>
                </div>
              </form>
            )}

            <div className="divide-y divide-white/[0.06]">
              {sources
                .filter((src) => !(src.provider_key === 'seed_demo' && !src.enabled))
                .map((src) => {
                  const testRes = sourceTestResults[src.source_id];
                  const isEditing = editingSourceId === src.source_id;
                  const isSearchOpen = searchOpenSourceId === src.source_id;
                  const searchRes = sourceSearchResults[src.source_id];
                  const catPrio = src.catalog_priority ?? src.priority;
                  const strPrio = src.stream_priority ?? src.priority;
                  const fallbackCount =
                    (Array.isArray(src.config?.fallback_urls) ? src.config.fallback_urls.length : 0) +
                    (Array.isArray(src.config?.rezka_fallback_urls)
                      ? src.config.rezka_fallback_urls.length
                      : 0);

                  return (
                    <div key={src.source_id} className="p-4 space-y-3">
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0 flex-1">
                          <div className="text-sm font-medium text-white flex flex-wrap items-center gap-2">
                            <span>{src.name}</span>
                            <span className="px-2 py-0.5 rounded bg-white/[0.06] font-mono text-[10px] text-slate-300">
                              {src.provider_key}
                            </span>
                            {src.is_metadata_only && (
                              <span className="px-2 py-0.5 rounded bg-sky-500/15 text-sky-300 text-[10px]">
                                Метаданные
                              </span>
                            )}
                            {src.roles && src.roles.length > 0 && (
                              <span className="px-2 py-0.5 rounded bg-white/[0.05] text-slate-300 text-[10px]">
                                {src.roles
                                  .map((r) => ROLE_OPTIONS.find((o) => o.key === r)?.label || r)
                                  .join(' · ')}
                              </span>
                            )}
                            {src.proxy_mode && src.proxy_mode !== 'direct' && (
                              <span className="px-2 py-0.5 rounded bg-violet-500/15 text-violet-300 text-[10px]">
                                {src.proxy_mode === 'proxy' ? 'Прокси' : 'Авто-фоллбэк'}
                                {src.proxy_media ? ' + видео' : ''}
                              </span>
                            )}
                            {testRes?.ping_ms != null && (
                              <span
                                className={`font-mono tabular-nums text-[11px] ${
                                  testRes.ok ? 'text-emerald-400' : 'text-red-400'
                                }`}
                              >
                                {testRes.ping_ms} мс
                              </span>
                            )}
                          </div>
                          <div className="text-xs text-slate-400 mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5">
                            <span className="tabular-nums">Тайтлов: {src.titles_count}</span>
                            <span aria-hidden="true">·</span>
                            <span className="tabular-nums">
                              Каталог: #{catPrio} / Потоки: #{strPrio}
                            </span>
                            <span aria-hidden="true">·</span>
                            <span
                              className={
                                src.cookies_status === 'OK'
                                  ? 'text-emerald-400'
                                  : src.cookies_status === 'EXPIRED'
                                  ? 'text-red-400'
                                  : 'text-amber-400'
                              }
                            >
                              Cookies: {src.cookies_status}
                            </span>
                            {src.base_url && (
                              <>
                                <span aria-hidden="true">·</span>
                                <span className="font-mono text-[11px] text-slate-400 truncate max-w-[260px]">
                                  {src.base_url}
                                </span>
                              </>
                            )}
                            {src.provider_key === 'online_extractors' &&
                              Boolean(src.config?.rezka_url || src.config?.rezka_mirror) && (
                                <>
                                  <span aria-hidden="true">·</span>
                                  <span className="font-mono text-[11px] text-[#F2B84B] truncate max-w-[240px]">
                                    HDRezka: {String(src.config?.rezka_url || src.config?.rezka_mirror)}
                                  </span>
                                </>
                              )}
                            {fallbackCount > 0 && (
                              <>
                                <span aria-hidden="true">·</span>
                                <span className="text-[11px] text-slate-300 tabular-nums">
                                  Резервных зеркал: {fallbackCount}
                                </span>
                              </>
                            )}
                          </div>

                          {testRes && (
                            <div className="mt-1.5 space-y-1">
                              <div
                                className={`text-xs ${
                                  testRes.ok ? 'text-emerald-400' : 'text-red-400'
                                }`}
                              >
                                {testRes.ok ? '✓ ' : '✗ '}
                                {testRes.message}
                              </div>
                              {testRes.extractors && Object.keys(testRes.extractors).length > 0 && (
                                <div className="flex flex-wrap gap-2 text-[11px] font-mono tabular-nums">
                                  {Object.entries(testRes.extractors).map(([key, item]) => (
                                    <span
                                      key={key}
                                      className={`px-2 py-0.5 rounded bg-[#0F1115] border ${
                                        item.ok
                                          ? 'border-emerald-500/25 text-emerald-300'
                                          : 'border-white/10 text-slate-400'
                                      }`}
                                    >
                                      {key}: {item.status}
                                      {item.ping_ms != null ? ` (${item.ping_ms} мс)` : ''}
                                    </span>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}

                          {!testRes && src.last_error && (
                            <div className="text-xs text-amber-300 mt-1">
                              Последняя ошибка: {src.last_error}
                            </div>
                          )}
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          {src.provider_key !== 'seed_demo' && (
                            <button
                              type="button"
                              onClick={() => handleSyncSourceCatalog(src)}
                              disabled={syncingSourceId === src.source_id}
                              className="h-9 px-3 rounded-lg bg-[#E8A838]/15 hover:bg-[#E8A838]/25 border border-[#E8A838]/40 text-xs font-medium text-[#F2B84B] inline-flex items-center gap-1.5 cursor-pointer"
                            >
                              <RefreshCw
                                className={`w-3.5 h-3.5 ${
                                  syncingSourceId === src.source_id ? 'animate-spin' : ''
                                }`}
                                aria-hidden="true"
                              />
                              <span>
                                {syncingSourceId === src.source_id
                                  ? 'Обновление...'
                                  : 'Обновить каталог'}
                              </span>
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => handleTestSource(src)}
                            disabled={testingSourceId === src.source_id}
                            className="h-9 px-3 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 cursor-pointer"
                          >
                            {testingSourceId === src.source_id ? 'Проверка...' : 'Проверить связь'}
                          </button>
                          {src.provider_key !== 'seed_demo' && (
                            <button
                              type="button"
                              onClick={() =>
                                setSearchOpenSourceId((prev) =>
                                  prev === src.source_id ? null : src.source_id,
                                )
                              }
                              className={`h-9 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 cursor-pointer ${
                                isSearchOpen
                                  ? 'bg-[#E8A838]/20 text-[#F2B84B]'
                                  : 'bg-white/[0.06] hover:bg-white/10 text-slate-200'
                              }`}
                            >
                              <Search className="w-3.5 h-3.5" aria-hidden="true" />
                              <span>Тестовый поиск</span>
                            </button>
                          )}
                          {src.source_id !== 'src_seed_demo' && (
                            <button
                              type="button"
                              onClick={() => {
                                if (isEditing) {
                                  setEditingSourceId(null);
                                  setEditManifestValidation(null);
                                } else {
                                  setEditingSourceId(src.source_id);
                                  setEditManifestValidation(null);
                                  setEditSrcName(src.name);
                                  setEditSrcBaseUrl(src.base_url || '');
                                  setEditSrcRoles(src.roles && src.roles.length > 0 ? src.roles : ['catalog']);
                                  setEditSrcToken('');
                                  setEditSrcEndpoint(String(src.config?.endpoint || '/lite/rezka'));
                                  setEditSrcAniUrl(
                                    String(
                                      src.config?.aniliberty_url ||
                                        src.base_url ||
                                        'https://aniliberty.top/api/v1',
                                    ),
                                  );
                                  setEditSrcRezkaUrl(
                                    String(src.config?.rezka_url || src.config?.rezka_mirror || ''),
                                  );
                                  setEditSrcFallbackUrls(formatMirrorList(src.config?.fallback_urls));
                                  setEditSrcRezkaFallbackUrls(
                                    formatMirrorList(src.config?.rezka_fallback_urls),
                                  );
                                  setEditHttpCatalogTpl(String(src.config?.catalog_url_template || ''));
                                  setEditHttpSearchTpl(String(src.config?.search_url_template || ''));
                                  setEditHttpItemsPath(String(src.config?.items_path || 'items'));
                                  setEditPlUrl(
                                    String(src.config?.playlist_url || src.config?.xtream_url || src.base_url || ''),
                                  );
                                  setEditSrcCatalogPriority(catPrio);
                                  setEditSrcStreamPriority(strPrio);
                                  setEditSrcProxyMode(src.proxy_mode || 'direct');
                                  setEditSrcProxyProfileId(src.proxy_profile_id || '');
                                  setEditSrcProxyMedia(Boolean(src.proxy_media));
                                }
                              }}
                              aria-label={`Настроить ${src.name}`}
                              className="h-9 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 cursor-pointer"
                            >
                              <Settings className="w-3.5 h-3.5" aria-hidden="true" />
                            </button>
                          )}

                          {/* Quick inline catalog / stream priorities */}
                          <div className="flex items-center gap-1">
                            <input
                              type="number"
                              min={1}
                              max={999}
                              title="Приоритет каталога (1 = первый)"
                              aria-label={`Приоритет каталога ${src.name}`}
                              defaultValue={catPrio}
                              key={`cat-${src.source_id}-${catPrio}`}
                              onBlur={async (e) => {
                                const val = Number(e.target.value);
                                if (val >= 1 && val !== catPrio) {
                                  await api.patchSource(src.source_id, { catalog_priority: val });
                                  void loadTabData();
                                }
                              }}
                              className="w-14 h-9 px-2 rounded-lg bg-[#0F1115] border border-white/10 text-xs font-mono tabular-nums text-white"
                            />
                            <input
                              type="number"
                              min={1}
                              max={999}
                              title="Приоритет потоков (1 = первый)"
                              aria-label={`Приоритет потоков ${src.name}`}
                              defaultValue={strPrio}
                              key={`str-${src.source_id}-${strPrio}`}
                              onBlur={async (e) => {
                                const val = Number(e.target.value);
                                if (val >= 1 && val !== strPrio) {
                                  await api.patchSource(src.source_id, { stream_priority: val });
                                  void loadTabData();
                                }
                              }}
                              className="w-14 h-9 px-2 rounded-lg bg-[#0F1115] border border-white/10 text-xs font-mono tabular-nums text-[#F2B84B]"
                            />
                          </div>

                          <button
                            type="button"
                            onClick={async () => {
                              await api.patchSource(src.source_id, { enabled: !src.enabled });
                              void loadTabData();
                            }}
                            className={`h-9 px-3 rounded-lg text-xs font-medium cursor-pointer ${
                              src.enabled
                                ? 'bg-emerald-500/15 text-emerald-300'
                                : 'bg-white/[0.06] text-slate-400'
                            }`}
                          >
                            {src.enabled ? 'Включён' : 'Отключён'}
                          </button>
                          {src.source_id !== 'src_seed_demo' && src.titles_count === 0 && (
                            <button
                              type="button"
                              aria-label={`Удалить ${src.name}`}
                              onClick={async () => {
                                try {
                                  await api.deleteSource(src.source_id);
                                  notify(`Источник «${src.name}» удалён`);
                                  void loadTabData();
                                } catch (err) {
                                  notify(
                                    err instanceof Error
                                      ? err.message
                                      : 'Не удалось удалить источник',
                                  );
                                }
                              }}
                              className="w-9 h-9 rounded-lg bg-white/[0.06] hover:bg-red-500/20 text-slate-300 hover:text-red-300 flex items-center justify-center cursor-pointer"
                            >
                              <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                            </button>
                          )}
                        </div>
                      </div>

                      {/* Inline Test Search Panel */}
                      {isSearchOpen && (
                        <div className="p-3 rounded-xl bg-[#0F1115] border border-white/[0.08] space-y-2.5">
                          <form
                            onSubmit={(e) => handleSourceTestSearch(src, e)}
                            className="flex flex-col sm:flex-row gap-2"
                          >
                            <input
                              type="text"
                              value={sourceSearchQueries[src.source_id] || ''}
                              onChange={(e) =>
                                setSourceSearchQueries((prev) => ({
                                  ...prev,
                                  [src.source_id]: e.target.value,
                                }))
                              }
                              placeholder={`Тестовый запрос для «${src.name}» (напр. Фрирен, Дюна, Наруто)`}
                              className="flex-1 h-9 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white placeholder:text-slate-500"
                            />
                            <button
                              type="submit"
                              disabled={sourceSearchLoadingId === src.source_id}
                              className="h-9 px-4 rounded-lg bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold whitespace-nowrap cursor-pointer"
                            >
                              {sourceSearchLoadingId === src.source_id ? 'Поиск...' : 'Найти'}
                            </button>
                          </form>

                          {searchRes && (
                            <div className="space-y-1.5">
                              <div className="flex items-center justify-between text-[11px] text-slate-400 font-mono tabular-nums">
                                <span className={searchRes.ok ? 'text-emerald-400' : 'text-amber-300'}>
                                  {searchRes.ok
                                    ? `Найдено: ${searchRes.count}`
                                    : searchRes.message || 'Нет совпадений'}
                                </span>
                                <span>{searchRes.ping_ms} мс</span>
                              </div>
                              {searchRes.items.length > 0 && (
                                <div className="max-h-48 overflow-y-auto divide-y divide-white/[0.05] rounded-lg bg-[#181C23] border border-white/[0.06]">
                                  {searchRes.items.slice(0, 8).map((item) => (
                                    <div
                                      key={item.title_id}
                                      className="px-3 py-2 flex items-center justify-between gap-2 text-xs"
                                    >
                                      <div className="min-w-0">
                                        <div className="text-white font-medium truncate">
                                          {item.title}
                                        </div>
                                        <div className="text-[11px] text-slate-400">
                                          {item.year > 0 ? item.year : '—'} ·{' '}
                                          {KIND_LABELS[item.content_kind as keyof typeof KIND_LABELS] ||
                                            item.content_kind}
                                          {item.episodes_count > 0
                                            ? ` · ${item.episodes_count} сер.`
                                            : ''}
                                        </div>
                                      </div>
                                      {item.rating > 0 && (
                                        <span className="font-mono tabular-nums text-[11px] text-[#E8A838] shrink-0">
                                          ★ {item.rating.toFixed(1)}
                                        </span>
                                      )}
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                      )}

                      {/* Inline Edit Panel */}
                      {isEditing && (
                        <div className="p-3.5 rounded-xl bg-[#0F1115] border border-white/10 space-y-3">
                          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                            <div>
                              <label className="block text-[11px] text-slate-400 mb-1">Название</label>
                              <input
                                type="text"
                                value={editSrcName}
                                onChange={(e) => setEditSrcName(e.target.value)}
                                className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                              />
                            </div>
                            <div>
                              <label className="block text-[11px] text-slate-400 mb-1">
                                Приоритет каталога
                              </label>
                              <input
                                type="number"
                                min={1}
                                max={999}
                                value={editSrcCatalogPriority}
                                onChange={(e) => setEditSrcCatalogPriority(Number(e.target.value) || 30)}
                                className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono tabular-nums text-white"
                              />
                            </div>
                            <div>
                              <label className="block text-[11px] text-slate-400 mb-1">
                                Приоритет потоков
                              </label>
                              <input
                                type="number"
                                min={1}
                                max={999}
                                value={editSrcStreamPriority}
                                onChange={(e) => setEditSrcStreamPriority(Number(e.target.value) || 30)}
                                className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono tabular-nums text-white"
                              />
                            </div>
                          </div>

                          {src.provider_key === 'online_extractors' ? (
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  AniLiberty API (аниме)
                                </label>
                                <input
                                  type="url"
                                  value={editSrcAniUrl}
                                  onChange={(e) => setEditSrcAniUrl(e.target.value)}
                                  placeholder="https://aniliberty.top/api/v1"
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  Зеркало HDRezka (rezka_url)
                                </label>
                                <input
                                  type="url"
                                  value={editSrcRezkaUrl}
                                  onChange={(e) => setEditSrcRezkaUrl(e.target.value)}
                                  placeholder="https://hdrezka.ag"
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  Резервные зеркала AniLiberty (через запятую)
                                </label>
                                <input
                                  type="text"
                                  value={editSrcFallbackUrls}
                                  onChange={(e) => setEditSrcFallbackUrls(e.target.value)}
                                  placeholder="https://anilibria.top/api/v1"
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  Резервные зеркала HDRezka (через запятую)
                                </label>
                                <input
                                  type="text"
                                  value={editSrcRezkaFallbackUrls}
                                  onChange={(e) => setEditSrcRezkaFallbackUrls(e.target.value)}
                                  placeholder="https://rezka.ag, https://hdrezka.co"
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                            </div>
                          ) : src.provider_key === 'stremio_addon' ? (
                            <div className="space-y-2">
                              <label className="block text-[11px] text-slate-400">
                                URL manifest.json
                              </label>
                              <div className="flex flex-col sm:flex-row gap-2">
                                <input
                                  type="url"
                                  value={editSrcBaseUrl}
                                  onChange={(e) => {
                                    setEditSrcBaseUrl(e.target.value);
                                    setEditManifestValidation(null);
                                  }}
                                  className="flex-1 h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                                <button
                                  type="button"
                                  disabled={validatingManifest || !editSrcBaseUrl.trim()}
                                  onClick={() => handleValidateStremio(editSrcBaseUrl, 'edit')}
                                  className="h-9 px-3 rounded-lg bg-white/[0.08] hover:bg-white/15 text-xs text-white whitespace-nowrap cursor-pointer"
                                >
                                  {validatingManifest ? 'Проверка...' : 'Проверить manifest.json'}
                                </button>
                              </div>
                              {editManifestValidation && (
                                <div
                                  className={`p-2.5 rounded-lg border text-xs ${
                                    !editManifestValidation.ok
                                      ? 'bg-red-500/10 border-red-500/30 text-red-300'
                                      : editManifestValidation.warning
                                      ? 'bg-amber-500/10 border-amber-500/30 text-amber-200'
                                      : 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
                                  }`}
                                >
                                  <div>{editManifestValidation.message}</div>
                                  {editManifestValidation.warning && (
                                    <div className="text-[11px] text-amber-300 mt-0.5">
                                      {editManifestValidation.warning}
                                    </div>
                                  )}
                                </div>
                              )}
                            </div>
                          ) : src.provider_key === 'playlist_provider' ? (
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  URL плейлиста / Xtream сервера
                                </label>
                                <input
                                  type="url"
                                  value={editPlUrl}
                                  onChange={(e) => setEditPlUrl(e.target.value)}
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  Резервные зеркала (через запятую)
                                </label>
                                <input
                                  type="text"
                                  value={editSrcFallbackUrls}
                                  onChange={(e) => setEditSrcFallbackUrls(e.target.value)}
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                            </div>
                          ) : src.provider_key === 'custom_http' ? (
                            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  URL-шаблон каталога
                                </label>
                                <input
                                  type="text"
                                  value={editHttpCatalogTpl}
                                  onChange={(e) => setEditHttpCatalogTpl(e.target.value)}
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                                />
                              </div>
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  URL-шаблон поиска
                                </label>
                                <input
                                  type="text"
                                  value={editHttpSearchTpl}
                                  onChange={(e) => setEditHttpSearchTpl(e.target.value)}
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                                />
                              </div>
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  Путь к элементам (items_path)
                                </label>
                                <input
                                  type="text"
                                  value={editHttpItemsPath}
                                  onChange={(e) => setEditHttpItemsPath(e.target.value)}
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-white"
                                />
                              </div>
                            </div>
                          ) : (
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                              <div>
                                <label className="block text-[11px] text-slate-400 mb-1">
                                  Зеркало / Base URL
                                </label>
                                <input
                                  type="url"
                                  value={editSrcBaseUrl}
                                  onChange={(e) => setEditSrcBaseUrl(e.target.value)}
                                  className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                />
                              </div>
                              {src.provider_key === 'lampac_bridge' ? (
                                <div>
                                  <label className="block text-[11px] text-slate-400 mb-1">
                                    Эндпоинт Lampac
                                  </label>
                                  <input
                                    type="text"
                                    value={editSrcEndpoint}
                                    onChange={(e) => setEditSrcEndpoint(e.target.value)}
                                    className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                  />
                                </div>
                              ) : src.provider_key === 'tmdb_catalog' ||
                                src.provider_key === 'kinopoisk_catalog' ||
                                src.provider_key === 'torznab' ||
                                src.provider_key === 'jacred' ? (
                                <div>
                                  <label className="block text-[11px] text-slate-400 mb-1">
                                    Новый API-ключ (оставьте пустым, чтобы не менять)
                                  </label>
                                  <input
                                    type="password"
                                    value={editSrcToken}
                                    onChange={(e) => setEditSrcToken(e.target.value)}
                                    placeholder="••••••••"
                                    className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                  />
                                </div>
                              ) : (
                                <div>
                                  <label className="block text-[11px] text-slate-400 mb-1">
                                    Резервные зеркала (через запятую)
                                  </label>
                                  <input
                                    type="text"
                                    value={editSrcFallbackUrls}
                                    onChange={(e) => setEditSrcFallbackUrls(e.target.value)}
                                    className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                                  />
                                </div>
                              )}
                            </div>
                          )}

                          {/* Roles in inline editor */}
                          <div className="flex flex-wrap items-center gap-2 pt-1 border-t border-white/[0.06]">
                            <span className="text-[11px] text-slate-400">Роли:</span>
                            {ROLE_OPTIONS.map((roleOpt) => {
                              const checked = editSrcRoles.includes(roleOpt.key);
                              return (
                                <label
                                  key={roleOpt.key}
                                  className={`h-7 px-2 rounded-lg border text-[11px] inline-flex items-center gap-1 cursor-pointer select-none ${
                                    checked
                                      ? 'bg-[#E8A838]/15 border-[#E8A838]/50 text-[#F2B84B]'
                                      : 'bg-[#181C23] border-white/10 text-slate-300'
                                  }`}
                                >
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() =>
                                      setEditSrcRoles((prev) => toggleRole(prev, roleOpt.key))
                                    }
                                    className="accent-[#E8A838]"
                                  />
                                  <span>{roleOpt.label}</span>
                                </label>
                              );
                            })}
                          </div>

                          {/* Split-routing proxy settings for this source */}
                          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5 pt-1 border-t border-white/[0.06]">
                            <div>
                              <label className="block text-[11px] text-slate-400 mb-1">
                                Маршрутизация (Прокси)
                              </label>
                              <select
                                value={editSrcProxyMode}
                                onChange={(e) => setEditSrcProxyMode(e.target.value as ProxyMode)}
                                className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white"
                              >
                                <option value="direct">Напрямую (Direct)</option>
                                <option value="proxy">Через прокси</option>
                                <option value="auto_fallback">Авто-фоллбэк</option>
                              </select>
                            </div>
                            <div>
                              <label className="block text-[11px] text-slate-400 mb-1">
                                Профиль прокси
                              </label>
                              <select
                                disabled={editSrcProxyMode === 'direct'}
                                value={editSrcProxyProfileId}
                                onChange={(e) => setEditSrcProxyProfileId(e.target.value)}
                                className="w-full h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white disabled:opacity-45"
                              >
                                <option value="">По умолчанию</option>
                                {proxyProfiles.map((p) => (
                                  <option key={p.id} value={p.id}>
                                    {p.name}
                                  </option>
                                ))}
                              </select>
                            </div>
                            <div className="flex items-end pb-1.5">
                              <label className="inline-flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                                <input
                                  type="checkbox"
                                  disabled={editSrcProxyMode === 'direct'}
                                  checked={editSrcProxyMedia}
                                  onChange={(e) => setEditSrcProxyMedia(e.target.checked)}
                                  className="accent-[#E8A838] w-4 h-4 disabled:opacity-40"
                                />
                                <span>Проксировать видеопоток</span>
                              </label>
                            </div>
                          </div>

                          <div className="flex items-center gap-2">
                            <button
                              type="button"
                              onClick={() => handleSaveSourceEdit(src)}
                              className="h-9 px-3.5 rounded-lg bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold cursor-pointer"
                            >
                              Сохранить
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setEditingSourceId(null);
                                setEditManifestValidation(null);
                              }}
                              className="h-9 px-3 rounded-lg bg-white/[0.06] text-xs text-slate-300 cursor-pointer"
                            >
                              Отмена
                            </button>
                          </div>
                        </div>
                      )}
                    </div>
                  );
                })}
            </div>
          </div>

          <div className="bg-[#181C23] border border-white/[0.08] rounded-2xl overflow-hidden">
            <div className="px-4 py-3 border-b border-white/[0.06] flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-sm font-semibold text-white">Журнал воспроизведения ТВ</h3>
              <select
                aria-label="Фильтр журнала по устройству"
                value={diagDeviceFilter}
                onChange={(e) => setDiagDeviceFilter(e.target.value)}
                className="h-9 px-2.5 rounded-lg bg-[#0F1115] border border-white/10 text-xs text-slate-200"
              >
                <option value="">Все устройства</option>
                {devices.map((d) => (
                  <option key={d.device_id} value={d.device_id}>
                    {d.device_name}
                  </option>
                ))}
              </select>
            </div>
            {diagnostics.length === 0 ? (
              <div className="p-6 text-center text-sm text-slate-400">
                Ошибок воспроизведения и восстановлений потока не зафиксировано.
              </div>
            ) : (
              <div className="divide-y divide-white/[0.06]">
                {diagnostics.map((d) => (
                  <div key={d.id} className="p-3.5 flex items-start justify-between gap-3 text-xs">
                    <div className="min-w-0">
                      <div className="font-medium text-white flex items-center gap-2">
                        <span
                          className={
                            d.event_type === 'PLAYBACK_ERROR' ? 'text-red-400' : 'text-amber-400'
                          }
                        >
                          {d.event_type === 'PLAYBACK_ERROR' ? 'Ошибка' : 'Восстановление'}
                        </span>
                        <span aria-hidden="true">·</span>
                        <span className="truncate">{d.title_name || d.title_id || 'Поток'}</span>
                      </div>
                      <div className="text-slate-400 mt-1 font-mono">
                        {d.device_id} · {d.reason_or_code || '—'}
                        {d.http_status ? ` · HTTP ${d.http_status}` : ''}
                        {d.resolution_height ? ` · ${d.resolution_height}p` : ''}
                      </div>
                    </div>
                    <span className="font-mono tabular-nums text-slate-500 shrink-0">
                      {formatShortDate(d.created_at)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </section>
      )}

      {/* Mobile Fixed Bottom Thumb Navigation (<= 60px -> strictly under 15% mobile sticky cap) */}
      <nav
        aria-label="Нижняя навигация пульта"
        className="md:hidden fixed bottom-0 left-0 right-0 z-30 bg-[#0F1115]/95 backdrop-blur-md border-t border-white/[0.08] grid grid-cols-4 h-[60px]"
      >
        {(
          [
            { id: 'remote', label: 'Пульт', icon: Play },
            { id: 'profile', label: 'Профиль', icon: History },
            { id: 'tv', label: 'ТВ', icon: Radio },
            { id: 'sources', label: 'Источники', icon: Server },
          ] as const
        ).map(({ id, label, icon: Icon }) => {
          const active = tab === id;
          return (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`flex flex-col items-center justify-center gap-0.5 min-h-[44px] cursor-pointer ${
                active ? 'text-[#E8A838]' : 'text-slate-400'
              }`}
            >
              <Icon className="w-5 h-5" aria-hidden="true" />
              <span className="text-[11px] font-medium leading-none">{label}</span>
            </button>
          );
        })}
      </nav>

      {/* Mark Watched Modal */}
      {markTarget && (
        <MarkWatchedModal
          title={markTarget}
          profileId={activeDevice?.profile_id || selectedProfileId}
          profileName={activeProfile?.display_name || 'ТВ'}
          onClose={() => setMarkTarget(null)}
          onSaved={(msg) => {
            notify(msg);
            void loadTabData();
          }}
        />
      )}
    </div>
  );
}
