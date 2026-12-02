export type ContentKind = 'MOVIE' | 'SERIES' | 'ANIME' | 'DONGHUA' | 'DORAMA';
export type WebListStatus = 'NONE' | 'WATCHING' | 'PLANNED' | 'COMPLETED' | 'ON_HOLD' | 'DROPPED';
export type CuratorTab = 'remote' | 'profile' | 'tv' | 'sources';
export type CatalogMode = 'playable_only' | 'smart' | 'all';

export interface AuthStatus {
  pin_required: boolean;
  authenticated: boolean;
}

export interface AudioTrack {
  /** Stable identifier of the aggregated audio group (HTTP + torrent variants merged). */
  audio_id?: string;
  studio_key?: string;
  studio_name: string;
  audio_label: string;
  audio_type: 'DUB' | 'SUB' | 'ORIGINAL';
  lang?: string;
  /** Transports that actually provide this voiceover in the current episode. */
  transports?: Array<'http' | 'torrent'>;
  /** Resolution heights (px) available for this voiceover, descending. */
  qualities?: number[];
  /** Variant that should be resolved when the user picks this voiceover. */
  best_variant_id?: string;
}

export interface TitleCard {
  title_id: string;
  source_id?: string;
  provider_key?: string;
  external_id?: string;
  source?: 'local' | 'remote';
  type: 'MOVIE' | 'SERIES';
  content_kind: ContentKind;
  title: string;
  original_title?: string | null;
  romaji_title?: string | null;
  year: number;
  release_date?: string | null;
  original_language?: string | null;
  duration_minutes: number;
  seasons_count: number;
  country_label: string;
  genres_label: string;
  rating: number;
  short_tagline: string;
  series_status: string;
  air_day_of_week?: number | null;
  next_episode_at?: string | null;
  poster_url?: string | null;
  backdrop_url?: string | null;
  playable_status?: 'unknown' | 'verified' | 'unavailable';
  is_upcoming?: boolean;
  watch_state: string;
  web_list_status: WebListStatus;
  current_episode_id?: string | null;
  new_episode_id?: string | null;
  episodes_count: number;
  position_sec?: number;
  duration_sec?: number;
  progress_percent?: number;
  season_number?: number | null;
  episode_number?: number | null;
  episode_title?: string | null;
  latest_episode_id?: string;
  latest_season?: number;
  latest_episode?: number;
  latest_episode_title?: string;
  latest_episode_air_date?: string | null;
  is_unseen_new?: boolean;
  is_cached?: boolean;
  cached_episodes_count?: number;
  is_materialized?: boolean;
  sources?: Array<{
    source_id: string;
    provider_key: string;
    source_name: string;
    external_id: string;
  }>;
  available_voiceovers?: string[];
  release_badge?: string | null;
}

export interface SubtitleTrack {
  id: string;
  label: string;
  lang: string;
  url: string;
  format: 'vtt' | 'srt';
}

export interface EpisodeItem {
  episode_id: string;
  season_number: number;
  episode_number: number;
  title: string;
  subtitle?: string | null;
  duration_sec: number;
  intro_start_sec?: number | null;
  intro_end_sec?: number | null;
  credits_start_sec?: number | null;
  air_date?: string | null;
  position_sec: number;
  is_completed: boolean;
  available_audio: AudioTrack[];
  cache_status?: 'NONE' | 'QUEUED' | 'DOWNLOADING' | 'READY' | 'ERROR';
  cache_progress_percent?: number;
  cache_size_bytes?: number;
  cache_error?: string | null;
}

export interface TitleMatchInfo {
  source?: string | null;
  label?: string | null;
  confidence?: number | null;
  aniliberty_alias?: string | null;
  rezka_url?: string | null;
  imdb_id?: string | null;
  tmdb_id?: number | null;
  shikimori_id?: string | null;
  mal_id?: string | null;
}

export interface TitlePlaybackPref {
  studio_name?: string | null;
  audio_type: 'DUB' | 'SUB' | 'ORIGINAL';
  max_height: number;
  preferred_transport?: 'torrent' | 'http' | null;
  preferred_source_id?: string | null;
  preferred_info_hash?: string | null;
  prefer_transcode?: boolean;
  updated_at?: string | null;
}

export interface TitleDetail extends TitleCard {
  source_name?: string | null;
  short_description: string;
  cast_text: string;
  user_rating?: string | null;
  tags: Array<{ type: string; code: string }>;
  external_ids?: Record<string, unknown>;
  match_info?: TitleMatchInfo;
  related_titles?: TitleCard[];
  available_studios: AudioTrack[];
  preferred_studio?: { studio_name: string; audio_type: 'DUB' | 'SUB' | 'ORIGINAL' } | null;
  title_pref?: TitlePlaybackPref | null;
  seasons: Array<{
    season_number: number;
    episodes: EpisodeItem[];
  }>;
}

export interface TitleStreamsInfo {
  title_id: string;
  playable_status: 'unknown' | 'verified' | 'unavailable';
  available_studios: AudioTrack[];
  preferred_studio?: string | null;
  title_pref?: TitlePlaybackPref | null;
  match_info?: TitleMatchInfo;
  episodes_audio: Record<string, AudioTrack[]>;
}

export interface MatchCandidate {
  source: 'aniliberty' | 'hdrezka';
  external_key: string;
  title: string;
  original_title?: string | null;
  year?: number | null;
  release_type?: string | null;
  episodes_count?: number | null;
  score: number;
  confidence: number;
  reasons: string[];
  poster_url?: string | null;
}

export interface MatchCandidatesResponse {
  title_id: string;
  title: string;
  year: number;
  content_kind: string;
  current_match: TitleMatchInfo;
  candidates: MatchCandidate[];
}

export interface MatchOverridePayload {
  source: 'aniliberty' | 'hdrezka' | 'reset';
  external_key?: string | null;
  label?: string | null;
}

export interface CinemaHomeData {
  profile_id: string;
  catalog_mode?: CatalogMode;
  spotlight: TitleCard | null;
  ready_releases?: TitleCard[];
  new_episodes: TitleCard[];
  continue_watching: TitleCard[];
  list_counts: Record<Exclude<WebListStatus, 'NONE'>, number>;
  worlds: Array<{
    kind: ContentKind;
    title: string;
    items: TitleCard[];
  }>;
}

export interface ProviderSearchStatus {
  source_id: string;
  provider_key: string;
  name: string;
  status: 'ok' | 'timeout' | 'error';
  count: number;
}

export interface CinemaCatalogData {
  profile_id: string;
  source?: 'hybrid' | 'local' | 'remote';
  page?: number;
  limit?: number;
  has_more?: boolean;
  total: number;
  items: TitleCard[];
  available_years: number[];
  available_tags: string[];
  provider_statuses?: ProviderSearchStatus[];
}

export interface CinemaCalendarData {
  profile_id: string;
  kinds?: string[];
  days: Array<{
    day_of_week: number;
    label: string;
    items: TitleCard[];
  }>;
  unscheduled: TitleCard[];
  new_episodes: TitleCard[];
}

export interface QualityVariantItem {
  variant_id?: string;
  label: string;
  quality: string;
  resolution_height: number;
  height?: number;
  studio_key?: string;
  studio_name?: string;
  audio_id?: string;
  audio_type?: 'DUB' | 'SUB' | 'ORIGINAL';
  video_codecs?: string[];
  container?: string;
  transport?: 'http' | 'torrent';
  info_hash?: string | null;
  magnet?: string | null;
  link?: string;
  file_idx?: number | null;
  seeders: number;
  size_label?: string;
  audio_label?: string;
  source_name?: string;
  source_id?: string;
  title?: string;
  season?: number | null;
  episode?: number | null;
  is_active?: boolean;
}

export interface PlaybackTorrentMeta {
  info_hash: string;
  selected_file_id: number;
  files: TorrServerFile[];
  ffmpeg_available: boolean;
  is_mkv: boolean;
  external_links?: Record<string, string>;
  /** Extended TorrServer payload (used by the unified player for instant stream switching). */
  selected_file?: TorrServerFile | null;
  remux_active?: boolean;
  remux_url?: string | null;
  proxy_stream_url?: string | null;
  stream_url?: string | null;
  audio_codecs?: string[];
  video_codecs?: string[];
  seeders?: number;
  size_label?: string;
  raw_title?: string;
}

export type WebCompatWarning = 'dolby_vision_p5' | 'hi10p' | 'hevc' | null;

export interface StreamVariantNode {
  variant_id: string;
  transport: 'http' | 'torrent';
  source_id: string;
  source_name: string;
  provider_key: string;
  tracker?: string;
  quality: string;
  resolution_height: number;
  source_type?: string;
  video_codec?: string;
  bit_depth?: number;
  hdr_formats?: string[];
  hdr?: string[];
  video_codecs?: string[];
  audio_mode?: string;
  is_hi10p?: boolean;
  is_dv_p5?: boolean;
  browser_compatible?: boolean;
  needs_audio_remux?: boolean;
  web_compat_warning?: WebCompatWarning;
  container?: string;
  seeders: number;
  size_bytes?: number;
  size_label?: string;
  info_hash?: string | null;
  file_idx?: number | null;
  raw_title?: string;
  is_active?: boolean;
  is_lazy?: boolean;
  score?: number;
}

export interface QualityTierNode {
  height: number;
  quality_label: string;
  is_selected: boolean;
  best_variant_id: string;
  releases: StreamVariantNode[];
}

export interface AudioGroupNode {
  audio_id: string;
  studio_key: string;
  studio_name: string;
  audio_label: string;
  audio_type: 'DUB' | 'SUB' | 'ORIGINAL';
  audio_mode?: string;
  language?: string;
  is_selected: boolean;
  best_variant_id: string;
  transports: Array<'http' | 'torrent'>;
  max_height: number;
  qualities: QualityTierNode[];
}

export interface PlaybackOptionsSourceStat {
  source_id: string;
  source_name: string;
  provider_key: string;
  status: string;
  count: number;
  latency_ms: number;
  error?: string;
}

export interface PlaybackOptionsTree {
  strategy: 'torrent_first' | 'hybrid' | 'direct_first';
  torrents_enabled: boolean;
  torrents_searched: boolean;
  can_search_torrents: boolean;
  selected_variant_id: string;
  selected_audio_id: string;
  selected_studio_key: string;
  selected_transport: 'http' | 'torrent';
  selected_resolution: number;
  total_variants: number;
  transports_summary: {
    torrent: {
      count: number;
      best_variant_id: string | null;
      max_height: number;
      max_seeders: number;
    };
    http: {
      count: number;
      best_variant_id: string | null;
      max_height: number;
    };
  };
  voiceovers: AudioGroupNode[];
  source_stats?: Record<string, PlaybackOptionsSourceStat>;
}

export type PlaybackVoiceoverNode = AudioGroupNode;
export type PlaybackQualityNode = QualityTierNode;
export type PlaybackReleaseNode = StreamVariantNode;

export interface ResolvedPlayback {
  stream_id: string;
  title_id: string;
  episode_id: string;
  display_title: string;
  display_subtitle: string;
  stream_url: string;
  fallback_url?: string | null;
  format: string;
  resolution_height: number;
  audio_label: string;
  selected_studio: string;
  selected_audio_type: 'DUB' | 'SUB' | 'ORIGINAL';
  selected_variant_id?: string;
  selected_studio_key?: string;
  transport?: 'http' | 'torrent';
  remux_url?: string | null;
  torrent_meta?: PlaybackTorrentMeta | null;
  playback_options?: PlaybackOptionsTree | null;
  active_torrent_files?: TorrentFileNode[] | null;
  available_audio: AudioTrack[];
  subtitles?: SubtitleTrack[];
  prefer_anime_original_no_subs?: boolean;
  disable_subtitles_default?: boolean;
  is_cached?: boolean;
  duration_sec: number;
  resume_position_sec: number;
  intro_start_sec?: number | null;
  intro_end_sec?: number | null;
  credits_start_sec?: number | null;
  quality_variants?: QualityVariantItem[];
  alternative_streams?: QualityVariantItem[];
  next_episode?: {
    episode_id: string;
    season_number: number;
    episode_number: number;
    title: string;
  } | null;
  prev_episode?: {
    episode_id: string;
    season_number: number;
    episode_number: number;
    title: string;
  } | null;
  expires_at: string;
}

export interface LiveDeviceState {
  state: string;
  title_id?: string | null;
  title_name?: string | null;
  episode_id?: string | null;
  season_number?: number | null;
  episode_number?: number | null;
  position_sec?: number | null;
  duration_sec?: number | null;
  external_app_package?: string | null;
  updated_at?: string | null;
}

export interface DeviceCommandRecord {
  command_id: string;
  command_type: string;
  status: string;
  ack_reason?: string | null;
  issued_at: string;
  acked_at?: string | null;
}

export type PairedDeviceType = 'ANDROID_TV' | 'WEB_BROWSER' | 'MOBILE' | 'OTHER';

export interface DeviceInfo {
  device_id: string;
  device_name: string;
  device_type?: PairedDeviceType;
  endpoint_or_client_id?: string;
  allow_cast?: boolean;
  profile_id: string;
  profile_name: string;
  ui_mode: string;
  client_version?: string | null;
  ws_connected: boolean;
  live_state?: LiveDeviceState | null;
  last_seen_at: string;
  recent_commands: DeviceCommandRecord[];
}

export interface AuthFailureRecord {
  ts: string;
  client_ip: string;
  path: string;
  code: string;
  device_id?: string | null;
  has_token: boolean;
  profile_id?: string | null;
  client_version?: string | null;
}

export interface WebProfileInfo {
  profile_id: string;
  display_name: string;
  ui_mode: string;
  allowed_kinds: string[];
  preferred_languages?: string[];
  require_ru_en_metadata?: boolean;
  prefer_anime_original_no_subs?: boolean;
  catalog_mode?: CatalogMode;
  onboarding_completed: boolean;
  profile_confidence: number;
  content_filters_summary: string;
  home_version: number;
  active_pin?: {
    pin_id: string;
    title_id: string;
    badge_text: string;
    expires_at: string;
    title: string;
  } | null;
  updated_at: string;
}

export interface LanguageOption {
  code: string;
  label: string;
}

export interface ContentFilterSettings {
  allowed_languages: string[];
  excluded_languages: string[];
  min_vote_count: number;
  min_popularity: number;
  require_ru_en_metadata: boolean;
  available_languages?: LanguageOption[];
}

export interface ProfileHistoryData {
  profile_id: string;
  display_name: string;
  onboarding_completed: boolean;
  profile_confidence: number;
  content_filters_summary: string;
  stop_filters: string[];
  items: Array<{
    title_id: string;
    watch_state: string;
    web_list_status: string;
    user_rating?: string | null;
    current_episode_id?: string | null;
    completed_at?: string | null;
    last_watched_at?: string | null;
    updated_at: string;
    title: string;
    type: string;
    content_kind: ContentKind;
    year: number;
    seasons_count: number;
    poster_url?: string | null;
    genres_label: string;
  }>;
}

export interface DiagnosticRecord {
  id: number;
  device_id: string;
  profile_id: string;
  event_type: 'PLAYBACK_ERROR' | 'PLAYBACK_RECOVERY';
  title_id?: string | null;
  title_name?: string | null;
  episode_id?: string | null;
  reason_or_code?: string | null;
  http_status?: number | null;
  attempt?: number | null;
  resolution_height?: number | null;
  created_at: string;
}

export type SourceProviderKey =
  | 'online_extractors'
  | 'stremio_addon'
  | 'lampac_bridge'
  | 'tmdb_catalog'
  | 'shikimori_catalog'
  | 'anilist_catalog'
  | 'tvmaze_catalog'
  | 'kinopoisk_catalog'
  | 'playlist_provider'
  | 'custom_http'
  | 'torznab'
  | 'jacred'
  | 'torrent_rss';

export type SourceRole = 'metadata' | 'catalog' | 'streams' | 'schedule' | 'playlists';
export type SourceCategory = 'metadata' | 'video' | 'playlist' | 'torrents';

export interface TorrServerSettings {
  enabled: boolean;
  url: string;
  username: string;
  password: string;
  has_password: boolean;
  max_torrents: number;
  auto_cleanup: boolean;
  prefer_remux_for_mkv: boolean;
  ffmpeg_available: boolean;
}

export interface TorrServerTestResult {
  ok: boolean;
  ping_ms: number | null;
  version?: string | null;
  message: string;
}

export interface TorrentCandidate {
  title: string;
  source_id: string;
  source_name: string;
  provider_key: string;
  magnet?: string | null;
  info_hash?: string | null;
  torrent_url?: string | null;
  file_idx?: number | null;
  size_bytes: number;
  size_label: string;
  seeders: number;
  peers: number;
  quality: string;
  resolution_height: number;
  source_type?: string;
  video_codec?: string;
  bit_depth?: number;
  hdr_formats?: string[];
  audio_mode?: string;
  audio_studio_key?: string;
  audio_studio_name?: string;
  is_hi10p?: boolean;
  is_dv_p5?: boolean;
  audio_tags: string[];
  is_raw_original: boolean;
  season?: number | null;
  episode?: number | null;
  published_at?: string | null;
  tracker?: string | null;
  category?: string | null;
  link: string;
}

export interface TorrentSearchResult {
  title_id: string;
  query: string;
  total: number;
  torrserver_configured: boolean;
  ffmpeg_available: boolean;
  sources: Array<{ source: string; count: number; error?: string | null }>;
  items: TorrentCandidate[];
}

export interface TorrServerFile {
  id: number;
  path: string;
  name: string;
  length: number;
  size_label: string;
  is_video: boolean;
  season?: number | null;
  episode?: number | null;
  matched_episode_id?: string | null;
  matched_confidence?: number | null;
}

export type TorrentFileNode = TorrServerFile;

export interface TorrentResolveResult {
  ok: boolean;
  info_hash: string;
  selected_file_id: number;
  selected_file: TorrServerFile | null;
  files: TorrServerFile[];
  stream_url: string;
  torrserver_url: string;
  proxy_stream_url: string;
  remux_url?: string | null;
  ffmpeg_available: boolean;
  is_mkv: boolean;
  duration_sec?: number;
  external_links: {
    http: string;
    vlc: string;
    intent: string;
  };
}

export interface MediaSourceInfo {
  source_id: string;
  name: string;
  provider_key: string;
  base_url?: string | null;
  content_kinds: string[];
  roles?: SourceRole[];
  config?: Record<string, unknown>;
  enabled: boolean;
  priority: number;
  catalog_priority?: number;
  stream_priority?: number;
  cookies_status: 'OK' | 'EXPIRED' | 'MISSING';
  last_sync_at?: string | null;
  last_error?: string | null;
  titles_count: number;
  is_metadata_only?: boolean;
  capabilities?: Record<string, unknown>;
  proxy_mode?: ProxyMode;
  proxy_profile_id?: string | null;
  proxy_media?: boolean;
}

export type ProxyMode = 'direct' | 'proxy' | 'auto_fallback';

export interface ProxyProfile {
  id: string;
  name: string;
  proxy_url: string;
  is_default: boolean;
  created_at: string;
}

export interface ProxyTestResult {
  ok: boolean;
  latency_ms: number | null;
  exit_ip: string | null;
  error?: string | null;
}

export interface ProviderTypeMeta {
  label: string;
  description: string;
  category?: SourceCategory;
  default_roles?: SourceRole[];
  default_kinds: string[];
  requires_base_url: boolean;
}

export interface DeduplicateResult {
  ok?: boolean;
  dry_run: boolean;
  scanned_titles: number;
  duplicate_groups: number;
  merged_titles: number;
  relinked_episodes: number;
  samples?: Array<{
    canonical_title_id: string;
    canonical_title: string;
    duplicate_title_id: string;
    duplicate_title: string;
    reason: string;
  }>;
}

export interface SourcesExportBundle {
  schema_version: number;
  exported_at: string;
  secrets_masked: boolean;
  sources: Array<Record<string, unknown>>;
  proxy_profiles?: Array<{
    id: string;
    name: string;
    proxy_url_masked: string;
    enabled: boolean;
    is_default: boolean;
  }>;
}

export interface SourcesImportResult {
  ok: boolean;
  created: number;
  updated: number;
  skipped: number;
  imported_source_ids: string[];
  errors: string[];
}

export interface ExtractorStatusItem {
  ok: boolean;
  ping_ms?: number | null;
  status: string;
  mirror?: string | null;
  installed?: boolean;
}

export interface SourceTestResult {
  ok: boolean;
  source_id: string;
  provider_key: string;
  ping_ms?: number | null;
  message: string;
  capabilities?: Record<string, boolean>;
  extractors?: Record<string, ExtractorStatusItem>;
}

export interface StremioValidateResult {
  ok: boolean;
  manifest_url: string;
  ping_ms?: number | null;
  name?: string;
  version?: string;
  types?: string[];
  resources?: string[];
  has_stream?: boolean;
  has_catalog?: boolean;
  warning?: string | null;
  is_torrent_only_suspect?: boolean;
  message: string;
}

export interface SourceTestSearchResult {
  ok: boolean;
  source_id: string;
  provider_key?: string;
  ping_ms: number;
  count: number;
  message?: string;
  items: Array<{
    title_id: string;
    title: string;
    original_title?: string | null;
    year: number;
    content_kind: string;
    type: string;
    rating: number;
    poster_url?: string | null;
    episodes_count: number;
  }>;
}

export interface SystemMetrics {
  titles_count: number;
  episodes_count: number;
  db_size_mb: number;
  max_db_size_mb: number;
  db_usage_percent: number;
  rss_mb: number;
  peak_rss_mb: number;
  ram_limit_mb: number;
  ram_usage_percent: number;
  ram_cache: {
    entries: number;
    max_entries: number;
    hits?: number;
    misses?: number;
  };
  harvester: {
    running?: boolean;
    paused?: boolean;
    pause_reason?: string | null;
    state?: string;
    current_wave?: string | null;
    current_year?: number | null;
    total_harvested?: number;
    realtime_queue_len?: number;
    prefetch_queue_len?: number;
  };
  streaming_active: boolean;
  offline_cache_active: boolean;
  ts: string;
}

export interface MetadataSyncResult {
  tmdb_synced: number;
  shikimori_synced: number;
  errors: string[];
}

export interface SourceSyncResult {
  source_id: string;
  provider_key: string;
  synced: number;
  by_kind?: Record<string, number>;
  errors: string[];
  skipped?: boolean;
}

export interface TvPlaylistInfo {
  playlist_id: string;
  name: string;
  source_type: 'URL' | 'UPLOAD';
  source_url?: string | null;
  epg_url?: string | null;
  enabled: boolean;
  sync_interval_min: number;
  last_sync_at?: string | null;
  last_error?: string | null;
  channels_count: number;
}

export interface TvCategoryInfo {
  category_id: string;
  label: string;
  sort_order: number;
}

export interface TvChannelInfo {
  channel_id: string;
  playlist_id?: string | null;
  number: number;
  name: string;
  tvg_id?: string | null;
  category_id: string;
  category_label: string;
  logo_url?: string | null;
  stream_url: string;
  stream_url_upstream: string;
  fallback_url_upstream?: string | null;
  current_program?: string | null;
  enabled: boolean;
}

export interface CacheSettingsInfo {
  media_cache_dir: string;
  min_free_bytes: number;
  min_free_gb: number;
  auto_cleanup_24h: boolean;
  dir_writable: boolean;
  dir_error?: string | null;
  disk_free_bytes: number;
  disk_total_bytes: number;
  disk_free_gb: number;
}

export interface CacheDirCheckResult {
  ok: boolean;
  writable: boolean;
  path: string;
  error?: string | null;
  free_bytes: number;
  total_bytes: number;
  free_gb: number;
}

export interface CachedEpisodeRecord {
  cache_id: string;
  title_id: string;
  title_name?: string | null;
  episode_id: string;
  season_number: number;
  episode_number: number;
  voiceover?: string | null;
  file_path: string;
  file_name: string;
  size_bytes: number;
  total_bytes: number;
  progress_percent?: number;
  status: 'QUEUED' | 'DOWNLOADING' | 'READY' | 'ERROR';
  error_message?: string | null;
  watched_at?: string | null;
}

export interface CacheScanResult {
  scanned_files: number;
  adopted: number;
  pruned_missing: number;
  ready_count: number;
}
