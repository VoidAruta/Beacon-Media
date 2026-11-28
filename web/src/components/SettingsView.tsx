import { FormEvent, useCallback, useEffect, useState } from 'react';
import {
  Cast,
  Check,
  FolderSearch,
  GitMerge,
  Globe,
  HardDrive,
  Laptop,
  Loader2,
  Magnet,
  Pencil,
  Plus,
  RefreshCw,
  Save,
  Shield,
  Smartphone,
  Star,
  Trash2,
  Tv,
  Users,
} from 'lucide-react';
import { api, formatShortDate } from '../lib/api';
import type { SettingsSection } from '../lib/router';
import type {
  CachedEpisodeRecord,
  CacheSettingsInfo,
  ContentFilterSettings,
  DeduplicateResult,
  DeviceInfo,
  LanguageOption,
  MediaSourceInfo,
  PairedDeviceType,
  ProxyMode,
  ProxyProfile,
  ProxyTestResult,
  TorrServerTestResult,
  WebProfileInfo,
} from '../types';

interface SettingsViewProps {
  activeSection: SettingsSection;
  onSectionChange: (section: SettingsSection) => void;
  profiles: WebProfileInfo[];
  activeProfileId: string;
  onSelectProfile: (profileId: string) => void;
  onProfilesChanged: () => Promise<void>;
}

const DEVICE_TYPE_LABELS: Record<PairedDeviceType, string> = {
  ANDROID_TV: 'Android TV',
  WEB_BROWSER: 'Браузер / ПК',
  MOBILE: 'Телефон / планшет',
  OTHER: 'Другое устройство',
};

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 Б';
  const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
  let val = bytes;
  let i = 0;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i += 1;
  }
  return `${val.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

export function SettingsView({
  activeSection,
  onSectionChange,
  profiles,
  activeProfileId,
  onSelectProfile,
  onProfilesChanged,
}: SettingsViewProps) {
  const [banner, setBanner] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  // Devices state
  const [devices, setDevices] = useState<DeviceInfo[]>([]);
  const [devicesLoading, setDevicesLoading] = useState(false);
  const [newDevName, setNewDevName] = useState('');
  const [newDevType, setNewDevType] = useState<PairedDeviceType>('ANDROID_TV');
  const [newDevEndpoint, setNewDevEndpoint] = useState('');
  const [newDevProfileId, setNewDevProfileId] = useState<string>('');
  const [newDevAllowCast, setNewDevAllowCast] = useState(true);
  const [savingDev, setSavingDev] = useState(false);
  const [editingDevId, setEditingDevId] = useState<string | null>(null);
  const [editingDevName, setEditingDevName] = useState('');

  // Profiles state
  const [newProfileName, setNewProfileName] = useState('');
  const [newProfileMode, setNewProfileMode] = useState<'web_full' | 'senior_tv'>('web_full');
  const [savingProfile, setSavingProfile] = useState(false);
  const [editingProfileId, setEditingProfileId] = useState<string | null>(null);
  const [editingProfileName, setEditingProfileName] = useState('');

  // Offline Cache state
  const [cacheSettings, setCacheSettings] = useState<CacheSettingsInfo | null>(null);
  const [cacheItems, setCacheItems] = useState<CachedEpisodeRecord[]>([]);
  const [cacheDirInput, setCacheDirInput] = useState('');
  const [minFreeGbInput, setMinFreeGbInput] = useState('5');
  const [autoCleanup24h, setAutoCleanup24h] = useState(true);
  const [cacheBusy, setCacheBusy] = useState(false);
  const [dedupBusy, setDedupBusy] = useState(false);
  const [dedupResult, setDedupResult] = useState<DeduplicateResult | null>(null);

  // Languages & Content Filter state (global harvester + per-profile)
  const [contentFilter, setContentFilter] = useState<ContentFilterSettings | null>(null);
  const [allowedLangs, setAllowedLangs] = useState<string[]>(['ru', 'en', 'ja', 'ko', 'fr', 'de', 'es', 'it']);
  const [excludedLangs, setExcludedLangs] = useState<string[]>(['ar', 'hi', 'ta', 'te', 'fa', 'ur', 'bn']);
  const [minVoteCountInput, setMinVoteCountInput] = useState('20');
  const [minPopularityInput, setMinPopularityInput] = useState('5');
  const [globalRequireRuEn, setGlobalRequireRuEn] = useState(true);
  const [langOptions, setLangOptions] = useState<LanguageOption[]>([
    { code: 'ru', label: 'Русский' },
    { code: 'en', label: 'Английский' },
    { code: 'ja', label: 'Японский' },
    { code: 'ko', label: 'Корейский' },
    { code: 'zh', label: 'Китайский' },
    { code: 'fr', label: 'Французский' },
    { code: 'de', label: 'Немецкий' },
    { code: 'es', label: 'Испанский' },
    { code: 'it', label: 'Итальянский' },
    { code: 'tr', label: 'Турецкий' },
    { code: 'ar', label: 'Арабский' },
    { code: 'hi', label: 'Хинди' },
  ]);
  const [profileLangs, setProfileLangs] = useState<string[]>(['ru', 'en', 'ja', 'ko', 'fr', 'de', 'es', 'it']);
  const [profileRequireRuEn, setProfileRequireRuEn] = useState(true);
  const [profileAnimeOriginalNoSubs, setProfileAnimeOriginalNoSubs] = useState(false);
  const [savingContentFilter, setSavingContentFilter] = useState(false);
  const [savingProfilePrefs, setSavingProfilePrefs] = useState(false);

  // Network & Proxy Profiles (Split-Routing) state
  const [proxies, setProxies] = useState<ProxyProfile[]>([]);
  const [networkSources, setNetworkSources] = useState<MediaSourceInfo[]>([]);
  const [networkLoading, setNetworkLoading] = useState(false);
  const [newProxyName, setNewProxyName] = useState('');
  const [newProxyUrl, setNewProxyUrl] = useState('');
  const [newProxyDefault, setNewProxyDefault] = useState(false);
  const [savingProxy, setSavingProxy] = useState(false);
  const [testingProxyId, setTestingProxyId] = useState<string | null>(null);
  const [proxyTestResults, setProxyTestResults] = useState<Record<string, ProxyTestResult>>({});
  const [draftTestResult, setDraftTestResult] = useState<ProxyTestResult | null>(null);
  const [savingSourceRouteId, setSavingSourceRouteId] = useState<string | null>(null);

  // Torrent Engine (TorrServer) state
  const [tsEnabled, setTsEnabled] = useState(false);
  const [tsUrl, setTsUrl] = useState('');
  const [tsUsername, setTsUsername] = useState('');
  const [tsPassword, setTsPassword] = useState('');
  const [tsMaxTorrents, setTsMaxTorrents] = useState('10');
  const [tsAutoCleanup, setTsAutoCleanup] = useState(true);
  const [tsPreferRemux, setTsPreferRemux] = useState(false);
  const [tsFfmpegAvailable, setTsFfmpegAvailable] = useState(false);
  const [tsSaving, setTsSaving] = useState(false);
  const [tsTesting, setTsTesting] = useState(false);
  const [tsTestRes, setTsTestRes] = useState<TorrServerTestResult | null>(null);

  const notify = useCallback((kind: 'ok' | 'err', text: string) => {
    setBanner({ kind, text });
  }, []);

  const loadDevices = useCallback(async () => {
    setDevicesLoading(true);
    try {
      const res = await api.getDevices();
      setDevices(res.devices || []);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось загрузить устройства');
    } finally {
      setDevicesLoading(false);
    }
  }, [notify]);

  const loadCache = useCallback(async () => {
    try {
      const [settingsRes, statusRes] = await Promise.all([
        api.getCacheSettings(),
        api.getCacheStatus(),
      ]);
      setCacheSettings(settingsRes);
      setCacheDirInput(settingsRes.media_cache_dir || '');
      setMinFreeGbInput(String(settingsRes.min_free_gb ?? 5));
      setAutoCleanup24h(Boolean(settingsRes.auto_cleanup_24h));
      setCacheItems(statusRes.items || []);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось загрузить настройки кэша');
    }
  }, [notify]);

  const loadContentFilter = useCallback(async () => {
    try {
      const cfg = await api.getContentFilterSettings();
      setContentFilter(cfg);
      setAllowedLangs(cfg.allowed_languages || ['ru', 'en', 'ja', 'ko', 'fr', 'de', 'es', 'it']);
      setExcludedLangs(cfg.excluded_languages || []);
      setMinVoteCountInput(String(cfg.min_vote_count ?? 20));
      setMinPopularityInput(String(cfg.min_popularity ?? 5));
      setGlobalRequireRuEn(Boolean(cfg.require_ru_en_metadata ?? true));
      if (cfg.available_languages && cfg.available_languages.length > 0) {
        setLangOptions(cfg.available_languages);
      }
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось загрузить фильтры контента');
    }
  }, [notify]);

  useEffect(() => {
    const activeProf = profiles.find((p) => p.profile_id === activeProfileId);
    if (activeProf) {
      setProfileLangs(
        activeProf.preferred_languages && activeProf.preferred_languages.length > 0
          ? activeProf.preferred_languages
          : ['ru', 'en', 'ja', 'ko', 'fr', 'de', 'es', 'it'],
      );
      setProfileRequireRuEn(activeProf.require_ru_en_metadata ?? true);
      setProfileAnimeOriginalNoSubs(Boolean(activeProf.prefer_anime_original_no_subs));
    }
  }, [profiles, activeProfileId]);

  useEffect(() => {
    if (!newDevProfileId && profiles.length > 0) {
      const tvProf = profiles.find((p) => p.ui_mode === 'senior_tv') || profiles[0];
      setNewDevProfileId(tvProf.profile_id);
    }
  }, [profiles, newDevProfileId]);

  const loadNetwork = useCallback(async () => {
    setNetworkLoading(true);
    try {
      const [proxyRes, srcRes] = await Promise.all([api.getProxies(), api.getSources()]);
      setProxies(proxyRes.proxies || []);
      setNetworkSources((srcRes.sources || []).filter((s) => s.provider_key !== 'seed_demo'));
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось загрузить настройки сети и прокси');
    } finally {
      setNetworkLoading(false);
    }
  }, [notify]);

  const loadTorrServer = useCallback(async () => {
    try {
      const cfg = await api.getTorrServerSettings();
      setTsEnabled(Boolean(cfg.enabled));
      setTsUrl(cfg.url || '');
      setTsUsername(cfg.username || '');
      setTsPassword(cfg.password || '');
      setTsMaxTorrents(String(cfg.max_torrents ?? 10));
      setTsAutoCleanup(Boolean(cfg.auto_cleanup));
      setTsPreferRemux(Boolean(cfg.prefer_remux_for_mkv));
      setTsFfmpegAvailable(Boolean(cfg.ffmpeg_available));
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось загрузить настройки TorrServer');
    }
  }, [notify]);

  useEffect(() => {
    if (activeSection === 'devices') {
      void loadDevices();
    } else if (activeSection === 'cache') {
      void loadCache();
    } else if (activeSection === 'content') {
      void loadContentFilter();
    } else if (activeSection === 'network') {
      void loadNetwork();
    } else if (activeSection === 'torrents') {
      void loadTorrServer();
    }
  }, [activeSection, loadDevices, loadCache, loadContentFilter, loadNetwork, loadTorrServer]);

  async function handleCreateDevice(e: FormEvent) {
    e.preventDefault();
    if (!newDevName.trim()) return;
    setSavingDev(true);
    setBanner(null);
    try {
      await api.createDevice({
        name: newDevName.trim(),
        device_type: newDevType,
        endpoint_or_client_id: newDevEndpoint.trim() || undefined,
        profile_id: newDevProfileId || undefined,
        allow_cast: newDevAllowCast,
      });
      setNewDevName('');
      setNewDevEndpoint('');
      await loadDevices();
      notify('ok', 'Устройство добавлено и сохранено в базе');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось добавить устройство');
    } finally {
      setSavingDev(false);
    }
  }

  async function handleToggleAllowCast(dev: DeviceInfo) {
    const nextVal = !(dev.allow_cast ?? true);
    try {
      await api.patchDevice(dev.device_id, { allow_cast: nextVal });
      setDevices((prev) =>
        prev.map((d) => (d.device_id === dev.device_id ? { ...d, allow_cast: nextVal } : d)),
      );
      notify(
        'ok',
        nextVal
          ? `Передача видео на «${dev.device_name}» включена`
          : `Передача видео на «${dev.device_name}» отключена`,
      );
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось обновить устройство');
    }
  }

  async function handleChangeDeviceProfile(dev: DeviceInfo, profileId: string) {
    try {
      const updated = await api.patchDevice(dev.device_id, { profile_id: profileId });
      setDevices((prev) =>
        prev.map((d) =>
          d.device_id === dev.device_id
            ? { ...d, profile_id: updated.profile_id, profile_name: updated.profile_name }
            : d,
        ),
      );
      notify('ok', `Устройство «${dev.device_name}» привязано к профилю «${updated.profile_name}»`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось сменить профиль устройства');
    }
  }

  async function handleSaveDeviceName(devId: string) {
    const cleaned = editingDevName.trim();
    if (!cleaned) return;
    try {
      const updated = await api.patchDevice(devId, { device_name: cleaned });
      setDevices((prev) =>
        prev.map((d) => (d.device_id === devId ? { ...d, device_name: updated.device_name } : d)),
      );
      setEditingDevId(null);
      notify('ok', 'Название устройства обновлено');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось переименовать устройство');
    }
  }

  async function handleDeleteDevice(dev: DeviceInfo) {
    try {
      await api.deleteDevice(dev.device_id);
      setDevices((prev) => prev.filter((d) => d.device_id !== dev.device_id));
      notify('ok', `Устройство «${dev.device_name}» удалено`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось удалить устройство');
    }
  }

  async function handleCreateProfile(e: FormEvent) {
    e.preventDefault();
    if (!newProfileName.trim()) return;
    setSavingProfile(true);
    setBanner(null);
    try {
      const created = await api.createProfile({
        display_name: newProfileName.trim(),
        ui_mode: newProfileMode,
      });
      setNewProfileName('');
      await onProfilesChanged();
      notify('ok', `Профиль «${created.display_name}» создан`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось создать профиль');
    } finally {
      setSavingProfile(false);
    }
  }

  async function handleRenameProfile(profileId: string) {
    const cleaned = editingProfileName.trim();
    if (!cleaned) return;
    try {
      await api.updateProfile(profileId, { display_name: cleaned });
      setEditingProfileId(null);
      await onProfilesChanged();
      notify('ok', 'Имя профиля обновлено');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось переименовать профиль');
    }
  }

  async function handleChangeProfileMode(profileId: string, uiMode: 'web_full' | 'senior_tv') {
    try {
      await api.updateProfile(profileId, { ui_mode: uiMode });
      await onProfilesChanged();
      notify('ok', 'Режим профиля обновлён');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось изменить режим профиля');
    }
  }

  async function handleDeleteProfile(prof: WebProfileInfo) {
    try {
      const res = await api.deleteProfile(prof.profile_id);
      if (prof.profile_id === activeProfileId) {
        onSelectProfile(res.reassigned_to_profile_id);
      }
      await onProfilesChanged();
      notify('ok', `Профиль «${prof.display_name}» удалён`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось удалить профиль');
    }
  }

  async function handleSaveCacheSettings(e: FormEvent) {
    e.preventDefault();
    setCacheBusy(true);
    setBanner(null);
    try {
      const res = await api.updateCacheSettings({
        media_cache_dir: cacheDirInput.trim() || undefined,
        min_free_gb: Math.max(1, Number(minFreeGbInput) || 5),
        auto_cleanup_24h: autoCleanup24h,
      });
      setCacheSettings(res);
      notify('ok', 'Настройки офлайн-кэша сохранены');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось сохранить настройки кэша');
    } finally {
      setCacheBusy(false);
    }
  }

  async function handleCheckCacheDir() {
    if (!cacheDirInput.trim()) return;
    setCacheBusy(true);
    try {
      const res = await api.checkCacheDir(cacheDirInput.trim());
      notify(
        res.ok && res.writable ? 'ok' : 'err',
        res.ok && res.writable
          ? `Папка доступна для записи · свободно ${res.free_gb.toFixed(1)} ГБ`
          : res.error || 'Папка недоступна для записи',
      );
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Ошибка проверки папки');
    } finally {
      setCacheBusy(false);
    }
  }

  async function handleScanCacheDir() {
    setCacheBusy(true);
    try {
      const res = await api.scanCacheDir();
      await loadCache();
      notify(
        'ok',
        `Сканирование завершено: найдено файлов ${res.scanned_files}, готовых серий ${res.ready_count}`,
      );
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Ошибка сканирования кэша');
    } finally {
      setCacheBusy(false);
    }
  }

  async function handleDeduplicateCatalog(dryRun: boolean) {
    setDedupBusy(true);
    setBanner(null);
    try {
      const res = await api.deduplicateCatalog(dryRun);
      setDedupResult(res);
      if (dryRun) {
        notify(
          'ok',
          res.duplicate_groups > 0
            ? `Найдено групп дублей: ${res.duplicate_groups} (карточек к склейке: ${res.merged_titles})`
            : `Проверено карточек: ${res.scanned_titles} — дубликатов не найдено`,
        );
      } else {
        notify(
          'ok',
          res.merged_titles > 0
            ? `Склеено дубликатов: ${res.merged_titles}, перепривязано серий: ${res.relinked_episodes}`
            : `Проверено карточек: ${res.scanned_titles} — база уже чиста`,
        );
      }
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Ошибка дедупликации каталога');
    } finally {
      setDedupBusy(false);
    }
  }

  function toggleLangInList(list: string[], code: string): string[] {
    return list.includes(code) ? list.filter((c) => c !== code) : [...list, code];
  }

  async function handleSaveGlobalContentFilter(e: FormEvent) {
    e.preventDefault();
    if (allowedLangs.length === 0) {
      notify('err', 'Выберите хотя бы один разрешённый язык для загрузки');
      return;
    }
    setSavingContentFilter(true);
    setBanner(null);
    try {
      const saved = await api.updateContentFilterSettings({
        allowed_languages: allowedLangs,
        excluded_languages: excludedLangs.filter((c) => !allowedLangs.includes(c)),
        min_vote_count: Math.max(0, Number(minVoteCountInput) || 0),
        min_popularity: Math.max(0, Number(minPopularityInput) || 0),
        require_ru_en_metadata: globalRequireRuEn,
      });
      setContentFilter(saved);
      setAllowedLangs(saved.allowed_languages);
      setExcludedLangs(saved.excluded_languages);
      notify('ok', 'Глобальные правила загрузки и языков сохранены');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось сохранить правила фильтрации');
    } finally {
      setSavingContentFilter(false);
    }
  }

  async function handleSaveProfileContentPrefs(e: FormEvent) {
    e.preventDefault();
    if (profileLangs.length === 0) {
      notify('err', 'Выберите хотя бы один язык отображения для профиля');
      return;
    }
    setSavingProfilePrefs(true);
    setBanner(null);
    try {
      await api.updateProfile(activeProfileId, {
        preferred_languages: profileLangs,
        require_ru_en_metadata: profileRequireRuEn,
        prefer_anime_original_no_subs: profileAnimeOriginalNoSubs,
      });
      await onProfilesChanged();
      notify('ok', 'Настройки языков и аниме для профиля сохранены');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось обновить настройки профиля');
    } finally {
      setSavingProfilePrefs(false);
    }
  }

  async function handleCreateProxy(e: FormEvent) {
    e.preventDefault();
    if (!newProxyName.trim() || !newProxyUrl.trim()) return;
    setSavingProxy(true);
    setBanner(null);
    try {
      const created = await api.createProxy({
        name: newProxyName.trim(),
        proxy_url: newProxyUrl.trim(),
        is_default: newProxyDefault,
      });
      setNewProxyName('');
      setNewProxyUrl('');
      setNewProxyDefault(false);
      setDraftTestResult(null);
      await loadNetwork();
      notify('ok', `Профиль прокси «${created.name}» добавлен`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось создать профиль прокси');
    } finally {
      setSavingProxy(false);
    }
  }

  async function handleTestDraftProxy() {
    if (!newProxyUrl.trim()) return;
    setTestingProxyId('__draft__');
    setDraftTestResult(null);
    try {
      const res = await api.testProxy({ proxy_url: newProxyUrl.trim() });
      setDraftTestResult(res);
      notify(
        res.ok ? 'ok' : 'err',
        res.ok
          ? `Прокси доступен · ${res.latency_ms ?? 0} мс · выходной IP: ${res.exit_ip || '—'}`
          : res.error || 'Прокси недоступен',
      );
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Ошибка проверки прокси');
    } finally {
      setTestingProxyId(null);
    }
  }

  async function handleTestSavedProxy(proxy: ProxyProfile) {
    setTestingProxyId(proxy.id);
    try {
      const res = await api.testProxy({ proxy_id: proxy.id });
      setProxyTestResults((prev) => ({ ...prev, [proxy.id]: res }));
      notify(
        res.ok ? 'ok' : 'err',
        res.ok
          ? `«${proxy.name}»: ${res.latency_ms ?? 0} мс · IP ${res.exit_ip || '—'}`
          : `«${proxy.name}»: ${res.error || 'ошибка соединения'}`,
      );
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Ошибка проверки прокси');
    } finally {
      setTestingProxyId(null);
    }
  }

  async function handleSetDefaultProxy(proxy: ProxyProfile) {
    try {
      await api.updateProxy(proxy.id, { is_default: true });
      await loadNetwork();
      notify('ok', `«${proxy.name}» выбран как прокси по умолчанию`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось обновить профиль прокси');
    }
  }

  async function handleDeleteProxy(proxy: ProxyProfile) {
    try {
      await api.deleteProxy(proxy.id);
      await loadNetwork();
      notify('ok', `Профиль прокси «${proxy.name}» удалён`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось удалить профиль прокси');
    }
  }

  async function handleUpdateSourceProxyRoute(
    src: MediaSourceInfo,
    patch: { proxy_mode?: ProxyMode; proxy_profile_id?: string | null; proxy_media?: boolean },
  ) {
    setSavingSourceRouteId(src.source_id);
    try {
      const updated = await api.patchSource(src.source_id, {
        ...patch,
        proxy_profile_id:
          patch.proxy_profile_id === null ? '' : patch.proxy_profile_id,
      });
      setNetworkSources((prev) =>
        prev.map((item) => (item.source_id === src.source_id ? updated : item)),
      );
      notify('ok', `Маршрутизация для «${src.name}» обновлена`);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось обновить маршрутизацию источника');
    } finally {
      setSavingSourceRouteId(null);
    }
  }

  async function handleSaveTorrServer(e: FormEvent) {
    e.preventDefault();
    setTsSaving(true);
    setBanner(null);
    try {
      const saved = await api.updateTorrServerSettings({
        enabled: tsEnabled || Boolean(tsUrl.trim()),
        url: tsUrl.trim(),
        username: tsUsername.trim(),
        password: tsPassword,
        max_torrents: Math.max(1, Math.min(200, Number(tsMaxTorrents) || 10)),
        auto_cleanup: tsAutoCleanup,
        prefer_remux_for_mkv: tsPreferRemux,
      });
      setTsEnabled(saved.enabled);
      setTsUrl(saved.url);
      setTsPassword(saved.password);
      setTsFfmpegAvailable(Boolean(saved.ffmpeg_available));
      notify('ok', 'Настройки TorrServer сохранены');
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Не удалось сохранить настройки TorrServer');
    } finally {
      setTsSaving(false);
    }
  }

  async function handleTestTorrServer() {
    setTsTesting(true);
    setTsTestRes(null);
    try {
      const res = await api.testTorrServer({
        url: tsUrl.trim() || undefined,
        username: tsUsername.trim() || undefined,
        password: tsPassword || undefined,
      });
      setTsTestRes(res);
      notify(res.ok ? 'ok' : 'err', res.message);
    } catch (err) {
      notify('err', err instanceof Error ? err.message : 'Ошибка проверки TorrServer');
    } finally {
      setTsTesting(false);
    }
  }

  function renderDeviceIcon(type?: PairedDeviceType) {
    if (type === 'MOBILE') return <Smartphone className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />;
    if (type === 'WEB_BROWSER') return <Laptop className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />;
    return <Tv className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />;
  }

  return (
    <div className="max-w-6xl mx-auto px-4 sm:px-6 py-6 space-y-6">
      {/* Header & Section Tabs */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-white/[0.08] pb-4">
        <div>
          <h1 className="text-xl font-bold text-white tracking-tight">Настройки</h1>
          <p className="text-xs text-slate-400 mt-0.5">
            Устройства для передачи видео, серверные профили синхронизации и офлайн-кэш
          </p>
        </div>

        <div className="flex items-center gap-1 p-1 rounded-xl bg-[#181C23] border border-white/[0.08] self-start sm:self-auto overflow-x-auto max-w-full no-scrollbar">
          <button
            type="button"
            onClick={() => onSectionChange('devices')}
            className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
              activeSection === 'devices'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'text-slate-300 hover:text-white'
            }`}
          >
            <Tv className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Устройства и ТВ</span>
          </button>
          <button
            type="button"
            onClick={() => onSectionChange('profiles')}
            className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
              activeSection === 'profiles'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'text-slate-300 hover:text-white'
            }`}
          >
            <Users className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Профили</span>
          </button>
          <button
            type="button"
            onClick={() => onSectionChange('content')}
            className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
              activeSection === 'content'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'text-slate-300 hover:text-white'
            }`}
          >
            <Globe className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Языки и контент</span>
          </button>
          <button
            type="button"
            onClick={() => onSectionChange('network')}
            className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
              activeSection === 'network'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'text-slate-300 hover:text-white'
            }`}
          >
            <Shield className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Сеть и Прокси</span>
          </button>
          <button
            type="button"
            onClick={() => onSectionChange('torrents')}
            className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
              activeSection === 'torrents'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'text-slate-300 hover:text-white'
            }`}
          >
            <Magnet className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Торрент-движок</span>
          </button>
          <button
            type="button"
            onClick={() => onSectionChange('cache')}
            className={`h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
              activeSection === 'cache'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'text-slate-300 hover:text-white'
            }`}
          >
            <HardDrive className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Кэш и база</span>
          </button>
        </div>
      </div>

      {banner && (
        <div
          className={`px-4 py-2.5 rounded-xl border text-xs flex items-center justify-between gap-3 ${
            banner.kind === 'ok'
              ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-200'
              : 'bg-red-500/10 border-red-500/30 text-red-200'
          }`}
        >
          <span>{banner.text}</span>
          <button
            type="button"
            onClick={() => setBanner(null)}
            className="text-[11px] opacity-75 hover:opacity-100 cursor-pointer"
          >
            Скрыть
          </button>
        </div>
      )}

      {/* TAB 1: Устройства и ТВ */}
      {activeSection === 'devices' && (
        <div className="space-y-6">
          <form
            onSubmit={handleCreateDevice}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div className="flex items-center justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-white">Добавить телевизор или устройство</h2>
                <p className="text-xs text-slate-400 mt-0.5">
                  Только устройства с включённым флагом «Передача видео (Cast)» будут показаны в меню ⚙ плеера.
                </p>
              </div>
              <button
                type="button"
                onClick={() => void loadDevices()}
                className="h-8 px-3 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${devicesLoading ? 'animate-spin' : ''}`} />
                <span>Обновить</span>
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Название устройства</label>
                <input
                  type="text"
                  required
                  value={newDevName}
                  onChange={(e) => setNewDevName(e.target.value)}
                  placeholder="Например: ТВ в гостиной"
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                />
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Тип устройства</label>
                <select
                  value={newDevType}
                  onChange={(e) => setNewDevType(e.target.value as PairedDeviceType)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                >
                  <option value="ANDROID_TV">Android TV</option>
                  <option value="WEB_BROWSER">Браузер / ПК</option>
                  <option value="MOBILE">Телефон / планшет</option>
                  <option value="OTHER">Другое</option>
                </select>
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  ID клиента или адрес (опц.)
                </label>
                <input
                  type="text"
                  value={newDevEndpoint}
                  onChange={(e) => setNewDevEndpoint(e.target.value)}
                  placeholder="dev_tv_living или IP"
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                />
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Профиль на устройстве</label>
                <select
                  value={newDevProfileId}
                  onChange={(e) => setNewDevProfileId(e.target.value)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                >
                  {profiles.map((p) => (
                    <option key={p.profile_id} value={p.profile_id}>
                      {p.display_name}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <label className="inline-flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={newDevAllowCast}
                  onChange={(e) => setNewDevAllowCast(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4"
                />
                <span>Разрешить передачу видео на это устройство (allow_cast)</span>
              </label>

              <button
                type="submit"
                disabled={savingDev || !newDevName.trim()}
                className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
              >
                <Plus className="w-3.5 h-3.5" />
                <span>{savingDev ? 'Сохранение...' : 'Добавить устройство'}</span>
              </button>
            </div>
          </form>

          {/* Devices List */}
          <div className="space-y-3">
            <h2 className="text-sm font-semibold text-slate-300">
              Зарегистрированные устройства ({devices.length})
            </h2>

            {devicesLoading && devices.length === 0 ? (
              <div className="py-10 text-center text-sm text-slate-400 flex items-center justify-center gap-2">
                <Loader2 className="w-4 h-4 animate-spin text-[#E8A838]" />
                <span>Загрузка списка устройств...</span>
              </div>
            ) : devices.length === 0 ? (
              <div className="py-10 px-6 rounded-2xl bg-[#181C23] border border-white/[0.08] text-center text-sm text-slate-400">
                Нет зарегистрированных устройств. Добавьте телевизор выше или подключите Android TV клиент.
              </div>
            ) : (
              <div className="space-y-2.5">
                {devices.map((dev) => {
                  const allowCast = dev.allow_cast ?? true;
                  const isEditing = editingDevId === dev.device_id;
                  return (
                    <div
                      key={dev.device_id}
                      className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-4 flex flex-col lg:flex-row lg:items-center justify-between gap-4"
                    >
                      <div className="min-w-0 flex items-start gap-3">
                        <div className="w-9 h-9 rounded-xl bg-[#0F1115] border border-white/[0.08] flex items-center justify-center shrink-0">
                          {renderDeviceIcon(dev.device_type)}
                        </div>
                        <div className="min-w-0 space-y-1">
                          {isEditing ? (
                            <div className="flex items-center gap-1.5">
                              <input
                                type="text"
                                value={editingDevName}
                                onChange={(e) => setEditingDevName(e.target.value)}
                                className="h-8 px-2.5 rounded-lg bg-[#0F1115] border border-[#E8A838]/60 text-sm text-white focus:outline-none"
                              />
                              <button
                                type="button"
                                onClick={() => void handleSaveDeviceName(dev.device_id)}
                                className="h-8 px-2.5 rounded-lg bg-[#E8A838] text-[#0F1115] text-xs font-semibold cursor-pointer"
                              >
                                <Check className="w-3.5 h-3.5" />
                              </button>
                            </div>
                          ) : (
                            <div className="flex items-center gap-2">
                              <span className="text-sm font-semibold text-white truncate">
                                {dev.device_name}
                              </span>
                              <button
                                type="button"
                                onClick={() => {
                                  setEditingDevId(dev.device_id);
                                  setEditingDevName(dev.device_name);
                                }}
                                aria-label="Переименовать устройство"
                                className="text-slate-500 hover:text-slate-200 cursor-pointer"
                              >
                                <Pencil className="w-3.5 h-3.5" />
                              </button>
                            </div>
                          )}

                          <div className="flex flex-wrap items-center gap-x-2 text-xs text-slate-400">
                            <span>{DEVICE_TYPE_LABELS[dev.device_type || 'ANDROID_TV']}</span>
                            <span aria-hidden="true">·</span>
                            <span className={dev.ws_connected ? 'text-emerald-400' : 'text-slate-500'}>
                              {dev.ws_connected ? 'Онлайн (WS)' : 'Офлайн'}
                            </span>
                            <span aria-hidden="true">·</span>
                            <span className="font-mono text-[11px] text-slate-500">
                              {dev.endpoint_or_client_id || dev.device_id}
                            </span>
                            <span aria-hidden="true">·</span>
                            <span className="tabular-nums">{formatShortDate(dev.last_seen_at)}</span>
                          </div>
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-2.5 shrink-0">
                        <select
                          aria-label={`Профиль устройства ${dev.device_name}`}
                          value={dev.profile_id}
                          onChange={(e) => void handleChangeDeviceProfile(dev, e.target.value)}
                          className="h-9 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs text-white"
                        >
                          {profiles.map((p) => (
                            <option key={p.profile_id} value={p.profile_id}>
                              {p.display_name}
                            </option>
                          ))}
                        </select>

                        <button
                          type="button"
                          onClick={() => void handleToggleAllowCast(dev)}
                          className={`h-9 px-3 rounded-xl border text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
                            allowCast
                              ? 'bg-emerald-500/15 border-emerald-500/35 text-emerald-300'
                              : 'bg-[#0F1115] border-white/10 text-slate-400 hover:text-white'
                          }`}
                        >
                          <Cast className="w-3.5 h-3.5" aria-hidden="true" />
                          <span>{allowCast ? 'Cast разрешён' : 'Cast выключен'}</span>
                        </button>

                        <button
                          type="button"
                          onClick={async () => {
                            try {
                              const res = await api.syncDevice(dev.device_id);
                              notify(
                                'ok',
                                res.delivered
                                  ? `Команда синхронизации доставлена на «${dev.device_name}»`
                                  : `Команда синхронизации поставлена в очередь для «${dev.device_name}»`,
                              );
                            } catch (err) {
                              notify('err', err instanceof Error ? err.message : 'Ошибка синхронизации');
                            }
                          }}
                          title="Синхронизировать устройство"
                          className="h-9 px-2.5 rounded-xl bg-white/[0.06] hover:bg-white/12 text-slate-200 cursor-pointer"
                        >
                          <RefreshCw className="w-3.5 h-3.5" />
                        </button>

                        <button
                          type="button"
                          onClick={() => void handleDeleteDevice(dev)}
                          title="Удалить устройство"
                          className="h-9 px-2.5 rounded-xl bg-white/[0.06] hover:bg-red-500/20 text-slate-400 hover:text-red-300 cursor-pointer"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      )}

      {/* TAB 2: Профили */}
      {activeSection === 'profiles' && (
        <div className="space-y-6">
          <form
            onSubmit={handleCreateProfile}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div>
              <h2 className="text-sm font-semibold text-white">Создать серверный профиль</h2>
              <p className="text-xs text-slate-400 mt-0.5">
                История просмотра, прогресс серий, закладки и выбранная озвучка синхронизируются между ПК, телефоном и ТВ в рамках выбранного профиля.
              </p>
            </div>

            <div className="flex flex-col sm:flex-row gap-3">
              <input
                type="text"
                required
                value={newProfileName}
                onChange={(e) => setNewProfileName(e.target.value)}
                placeholder="Имя профиля (например: Артём, Мама, Гостиная)"
                className="flex-1 h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
              />
              <select
                value={newProfileMode}
                onChange={(e) => setNewProfileMode(e.target.value as 'web_full' | 'senior_tv')}
                className="h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white"
              >
                <option value="web_full">Полный кинотеатр (все миры)</option>
                <option value="senior_tv">Упрощённый ТВ (фильмы и сериалы)</option>
              </select>
              <button
                type="submit"
                disabled={savingProfile || !newProfileName.trim()}
                className="h-10 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center justify-center gap-1.5 whitespace-nowrap cursor-pointer"
              >
                <Plus className="w-4 h-4" />
                <span>{savingProfile ? 'Создание...' : 'Создать профиль'}</span>
              </button>
            </div>
          </form>

          <div className="space-y-2.5">
            {profiles.map((prof) => {
              const isActive = prof.profile_id === activeProfileId;
              const isEditing = editingProfileId === prof.profile_id;
              return (
                <div
                  key={prof.profile_id}
                  className={`rounded-2xl bg-[#181C23] border p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-4 ${
                    isActive ? 'border-[#E8A838]/60' : 'border-white/[0.08]'
                  }`}
                >
                  <div className="min-w-0 space-y-1">
                    {isEditing ? (
                      <div className="flex items-center gap-1.5">
                        <input
                          type="text"
                          value={editingProfileName}
                          onChange={(e) => setEditingProfileName(e.target.value)}
                          className="h-8 px-2.5 rounded-lg bg-[#0F1115] border border-[#E8A838]/60 text-sm text-white focus:outline-none"
                        />
                        <button
                          type="button"
                          onClick={() => void handleRenameProfile(prof.profile_id)}
                          className="h-8 px-2.5 rounded-lg bg-[#E8A838] text-[#0F1115] text-xs font-semibold cursor-pointer"
                        >
                          <Check className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    ) : (
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-semibold text-white">{prof.display_name}</span>
                        {isActive && (
                          <span className="text-[11px] font-medium text-[#F2B84B]">· Активен</span>
                        )}
                        <button
                          type="button"
                          onClick={() => {
                            setEditingProfileId(prof.profile_id);
                            setEditingProfileName(prof.display_name);
                          }}
                          aria-label="Переименовать профиль"
                          className="text-slate-500 hover:text-slate-200 cursor-pointer"
                        >
                          <Pencil className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    )}
                    <div className="text-xs text-slate-400">
                      {prof.ui_mode === 'senior_tv' ? 'Упрощённый ТВ' : 'Полный кинотеатр'} ·{' '}
                      {prof.content_filters_summary || prof.allowed_kinds.join(', ')}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    <select
                      aria-label={`Режим профиля ${prof.display_name}`}
                      value={prof.ui_mode}
                      onChange={(e) =>
                        void handleChangeProfileMode(
                          prof.profile_id,
                          e.target.value as 'web_full' | 'senior_tv',
                        )
                      }
                      className="h-9 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-xs text-white"
                    >
                      <option value="web_full">Полный кинотеатр</option>
                      <option value="senior_tv">Упрощённый ТВ</option>
                    </select>

                    {!isActive && (
                      <button
                        type="button"
                        onClick={() => {
                          onSelectProfile(prof.profile_id);
                          notify('ok', `Переключено на профиль «${prof.display_name}»`);
                        }}
                        className="h-9 px-3 rounded-xl bg-white/[0.08] hover:bg-white/15 text-xs font-medium text-white cursor-pointer"
                      >
                        Выбрать
                      </button>
                    )}

                    <button
                      type="button"
                      disabled={profiles.length <= 1}
                      onClick={() => void handleDeleteProfile(prof)}
                      title={
                        profiles.length <= 1
                          ? 'Нельзя удалить единственный профиль'
                          : 'Удалить профиль'
                      }
                      className="h-9 px-2.5 rounded-xl bg-white/[0.06] hover:bg-red-500/20 disabled:opacity-35 text-slate-400 hover:text-red-300 cursor-pointer"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* TAB 3: Языки и фильтрация контента */}
      {activeSection === 'content' && (
        <div className="space-y-6">
          {/* Per-profile preferences (display languages + anime original Japanese without subtitles) */}
          <form
            onSubmit={handleSaveProfileContentPrefs}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div>
              <h2 className="text-sm font-semibold text-white">
                Предпочтения активного профиля
              </h2>
              <p className="text-xs text-slate-400 mt-0.5">
                Управляет языками показа на витрине и режимом воспроизведения аниме для выбранного профиля.
              </p>
            </div>

            <div className="space-y-2">
              <div className="text-xs font-medium text-slate-300">Языки контента на витрине</div>
              <div className="flex flex-wrap gap-2">
                {langOptions.map((opt) => {
                  const selected = profileLangs.includes(opt.code);
                  return (
                    <button
                      key={`prof-${opt.code}`}
                      type="button"
                      onClick={() => setProfileLangs((prev) => toggleLangInList(prev, opt.code))}
                      className={`h-8 px-3 rounded-lg border text-xs font-medium cursor-pointer transition-colors ${
                        selected
                          ? 'bg-[#E8A838]/20 border-[#E8A838]/60 text-[#F2B84B]'
                          : 'bg-[#0F1115] border-white/10 text-slate-400 hover:text-white'
                      }`}
                    >
                      {opt.label} ({opt.code})
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="space-y-2.5 pt-1">
              <label className="flex items-start gap-2.5 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={profileRequireRuEn}
                  onChange={(e) => setProfileRequireRuEn(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4 mt-0.5 shrink-0"
                />
                <span>
                  Показывать только тайтлы с русским или английским названием и описанием (скрывать нелокализованный контент)
                </span>
              </label>

              <label className="flex items-start gap-2.5 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={profileAnimeOriginalNoSubs}
                  onChange={(e) => setProfileAnimeOriginalNoSubs(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4 mt-0.5 shrink-0"
                />
                <span>
                  <strong className="font-semibold text-white">
                    Предпочитать оригинал (Японский) без субтитров для аниме
                  </strong>
                  <span className="block text-slate-400 mt-0.5">
                    При запуске аниме плеер будет автоматически выбирать оригинальную японскую аудиодорожку и отключать субтитры по умолчанию (с мягким откатом на русскую озвучку, если оригинал недоступен).
                  </span>
                </span>
              </label>
            </div>

            <div className="flex justify-end pt-1">
              <button
                type="submit"
                disabled={savingProfilePrefs}
                className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
              >
                <Save className="w-3.5 h-3.5" />
                <span>{savingProfilePrefs ? 'Сохранение...' : 'Сохранить для профиля'}</span>
              </button>
            </div>
          </form>

          {/* Global Harvester ingestion rules */}
          <form
            onSubmit={handleSaveGlobalContentFilter}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div className="flex items-center justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-white">
                  Глобальные правила загрузки каталога (Harvester / TMDB)
                </h2>
                <p className="text-xs text-slate-400 mt-0.5">
                  Фильтрует новые карточки до записи в SQLite, чтобы база не засорялась невостребованными региональными релизами.
                </p>
              </div>
              {contentFilter && (
                <span className="text-[11px] font-mono text-slate-400 hidden sm:inline">
                  Голосов ≥ {contentFilter.min_vote_count}
                </span>
              )}
            </div>

            <div className="space-y-2">
              <div className="text-xs font-medium text-slate-300">Разрешённые языки оригинала</div>
              <div className="flex flex-wrap gap-2">
                {langOptions.map((opt) => {
                  const selected = allowedLangs.includes(opt.code);
                  return (
                    <button
                      key={`allow-${opt.code}`}
                      type="button"
                      onClick={() => {
                        setAllowedLangs((prev) => toggleLangInList(prev, opt.code));
                        setExcludedLangs((prev) => prev.filter((c) => c !== opt.code));
                      }}
                      className={`h-8 px-3 rounded-lg border text-xs font-medium cursor-pointer transition-colors ${
                        selected
                          ? 'bg-emerald-500/15 border-emerald-500/40 text-emerald-300'
                          : 'bg-[#0F1115] border-white/10 text-slate-400 hover:text-white'
                      }`}
                    >
                      {opt.label} ({opt.code})
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="space-y-2">
              <div className="text-xs font-medium text-slate-300">Исключённые языки</div>
              <div className="flex flex-wrap gap-2">
                {langOptions.map((opt) => {
                  const excluded = excludedLangs.includes(opt.code);
                  return (
                    <button
                      key={`excl-${opt.code}`}
                      type="button"
                      onClick={() => {
                        setExcludedLangs((prev) => toggleLangInList(prev, opt.code));
                        setAllowedLangs((prev) => prev.filter((c) => c !== opt.code));
                      }}
                      className={`h-8 px-3 rounded-lg border text-xs font-medium cursor-pointer transition-colors ${
                        excluded
                          ? 'bg-red-500/15 border-red-500/40 text-red-300'
                          : 'bg-[#0F1115] border-white/10 text-slate-400 hover:text-white'
                      }`}
                    >
                      {opt.label} ({opt.code})
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  Минимум оценок TMDB (vote_count)
                </label>
                <input
                  type="number"
                  min={0}
                  max={50000}
                  value={minVoteCountInput}
                  onChange={(e) => setMinVoteCountInput(e.target.value)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono tabular-nums focus:outline-none focus:border-[#E8A838]"
                />
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  Минимальная популярность (popularity)
                </label>
                <input
                  type="number"
                  min={0}
                  max={10000}
                  step="0.5"
                  value={minPopularityInput}
                  onChange={(e) => setMinPopularityInput(e.target.value)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono tabular-nums focus:outline-none focus:border-[#E8A838]"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <label className="inline-flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={globalRequireRuEn}
                  onChange={(e) => setGlobalRequireRuEn(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4"
                />
                <span>Требовать русские или английские метаданные при загрузке</span>
              </label>

              <button
                type="submit"
                disabled={savingContentFilter}
                className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
              >
                <Save className="w-3.5 h-3.5" />
                <span>{savingContentFilter ? 'Сохранение...' : 'Сохранить правила'}</span>
              </button>
            </div>
          </form>
        </div>
      )}

      {/* TAB 4: Сеть и Прокси (Split-Routing) */}
      {activeSection === 'network' && (
        <div className="space-y-6">
          <form
            onSubmit={handleCreateProxy}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-white">Добавить профиль прокси</h2>
                <p className="text-xs text-slate-400 mt-0.5">
                  Поддерживаются протоколы <span className="font-mono text-slate-300">socks5://</span>,{' '}
                  <span className="font-mono text-slate-300">socks5h://</span> и{' '}
                  <span className="font-mono text-slate-300">http(s)://</span>. Выборочная маршрутизация работает без глобального VPN.
                </p>
              </div>
              <button
                type="button"
                onClick={() => void loadNetwork()}
                className="h-8 px-3 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${networkLoading ? 'animate-spin' : ''}`} />
                <span>Обновить</span>
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label className="block text-[11px] text-slate-400 mb-1">Название профиля</label>
                <input
                  type="text"
                  required
                  value={newProxyName}
                  onChange={(e) => setNewProxyName(e.target.value)}
                  placeholder="Например: Xray Local / VPS NL"
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                />
              </div>

              <div className="sm:col-span-2">
                <label className="block text-[11px] text-slate-400 mb-1">Адрес прокси (URL)</label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    required
                    value={newProxyUrl}
                    onChange={(e) => {
                      setNewProxyUrl(e.target.value);
                      setDraftTestResult(null);
                    }}
                    placeholder="socks5://127.0.0.1:10808 или http://user:pass@host:port"
                    className="flex-1 h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                  />
                  <button
                    type="button"
                    disabled={testingProxyId === '__draft__' || !newProxyUrl.trim()}
                    onClick={() => void handleTestDraftProxy()}
                    className="h-10 px-3.5 rounded-xl bg-white/[0.08] hover:bg-white/15 disabled:opacity-45 text-xs text-slate-100 whitespace-nowrap cursor-pointer"
                  >
                    {testingProxyId === '__draft__' ? 'Проверка...' : 'Проверить'}
                  </button>
                </div>
              </div>
            </div>

            {draftTestResult && (
              <div
                className={`px-3.5 py-2 rounded-xl border text-xs font-mono ${
                  draftTestResult.ok
                    ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
                    : 'bg-red-500/10 border-red-500/30 text-red-300'
                }`}
              >
                {draftTestResult.ok
                  ? `OK · задержка ${draftTestResult.latency_ms ?? 0} мс · выходной IP: ${draftTestResult.exit_ip || '—'}`
                  : draftTestResult.error || 'Не удалось подключиться через прокси'}
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <label className="inline-flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={newProxyDefault}
                  onChange={(e) => setNewProxyDefault(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4"
                />
                <span>Использовать по умолчанию для режимов «Прокси» и «Авто-фоллбэк»</span>
              </label>

              <button
                type="submit"
                disabled={savingProxy || !newProxyName.trim() || !newProxyUrl.trim()}
                className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
              >
                <Plus className="w-3.5 h-3.5" />
                <span>{savingProxy ? 'Сохранение...' : 'Добавить прокси'}</span>
              </button>
            </div>
          </form>

          {/* Saved Proxy Profiles */}
          <div className="space-y-2.5">
            <h2 className="text-sm font-semibold text-slate-300">
              Сохранённые профили прокси ({proxies.length})
            </h2>
            {proxies.length === 0 ? (
              <div className="py-8 px-6 rounded-2xl bg-[#181C23] border border-white/[0.08] text-center text-sm text-slate-400">
                Профили прокси не настроены — все источники работают напрямую (Direct).
              </div>
            ) : (
              <div className="space-y-2">
                {proxies.map((proxy) => {
                  const res = proxyTestResults[proxy.id];
                  return (
                    <div
                      key={proxy.id}
                      className={`rounded-2xl bg-[#181C23] border p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 ${
                        proxy.is_default ? 'border-[#E8A838]/55' : 'border-white/[0.08]'
                      }`}
                    >
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-sm font-semibold text-white">{proxy.name}</span>
                          {proxy.is_default && (
                            <span className="px-2 py-0.5 rounded bg-[#E8A838]/15 text-[#F2B84B] text-[10px] font-semibold">
                              По умолчанию
                            </span>
                          )}
                          {res && (
                            <span
                              className={`text-[11px] font-mono tabular-nums ${
                                res.ok ? 'text-emerald-400' : 'text-red-400'
                              }`}
                            >
                              {res.ok
                                ? `${res.latency_ms ?? 0} мс · IP ${res.exit_ip || '—'}`
                                : res.error || 'Ошибка'}
                            </span>
                          )}
                        </div>
                        <div className="text-xs font-mono text-slate-400 truncate">
                          {proxy.proxy_url}
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-2 shrink-0">
                        <button
                          type="button"
                          disabled={testingProxyId === proxy.id}
                          onClick={() => void handleTestSavedProxy(proxy)}
                          className="h-9 px-3 rounded-xl bg-white/[0.07] hover:bg-white/12 text-xs text-slate-100 cursor-pointer"
                        >
                          {testingProxyId === proxy.id ? 'Проверка...' : 'Проверить'}
                        </button>
                        {!proxy.is_default && (
                          <button
                            type="button"
                            onClick={() => void handleSetDefaultProxy(proxy)}
                            className="h-9 px-3 rounded-xl bg-white/[0.06] hover:bg-[#E8A838]/20 text-xs text-slate-200 hover:text-[#F2B84B] inline-flex items-center gap-1 cursor-pointer"
                          >
                            <Star className="w-3.5 h-3.5" aria-hidden="true" />
                            <span>По умолчанию</span>
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => void handleDeleteProxy(proxy)}
                          title="Удалить профиль прокси"
                          className="h-9 px-2.5 rounded-xl bg-white/[0.06] hover:bg-red-500/20 text-slate-400 hover:text-red-300 cursor-pointer"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Per-Source Split-Routing Table */}
          <div className="rounded-2xl bg-[#181C23] border border-white/[0.08] overflow-hidden">
            <div className="px-5 py-4 border-b border-white/[0.08]">
              <h2 className="text-sm font-semibold text-white">
                Выборочная маршрутизация по источникам (Split-Routing)
              </h2>
              <p className="text-xs text-slate-400 mt-0.5">
                API и метаданные можно направлять через прокси или авто-фоллбэк, а тяжёлые видеопотоки оставлять напрямую (Direct), чтобы экономить трафик.
              </p>
            </div>
            <div className="divide-y divide-white/[0.06]">
              {networkSources.map((src) => {
                const mode: ProxyMode = src.proxy_mode || 'direct';
                const busy = savingSourceRouteId === src.source_id;
                return (
                  <div
                    key={src.source_id}
                    className="p-4 flex flex-col lg:flex-row lg:items-center justify-between gap-3"
                  >
                    <div className="min-w-0">
                      <div className="text-sm font-medium text-white flex items-center gap-2">
                        <span className="truncate">{src.name}</span>
                        <span className="px-2 py-0.5 rounded bg-white/[0.06] font-mono text-[10px] text-slate-400">
                          {src.provider_key}
                        </span>
                      </div>
                      <div className="text-[11px] text-slate-400 mt-0.5 truncate">
                        {src.base_url || 'Системный провайдер'}
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-2.5 shrink-0">
                      <select
                        aria-label={`Режим прокси для ${src.name}`}
                        disabled={busy}
                        value={mode}
                        onChange={(e) =>
                          void handleUpdateSourceProxyRoute(src, {
                            proxy_mode: e.target.value as ProxyMode,
                          })
                        }
                        className="h-9 px-2.5 rounded-xl bg-[#0F1115] border border-white/10 text-xs text-white"
                      >
                        <option value="direct">Напрямую (Direct)</option>
                        <option value="proxy">Через прокси</option>
                        <option value="auto_fallback">Авто-фоллбэк</option>
                      </select>

                      <select
                        aria-label={`Профиль прокси для ${src.name}`}
                        disabled={busy || mode === 'direct'}
                        value={src.proxy_profile_id || ''}
                        onChange={(e) =>
                          void handleUpdateSourceProxyRoute(src, {
                            proxy_profile_id: e.target.value || null,
                          })
                        }
                        className="h-9 px-2.5 rounded-xl bg-[#0F1115] border border-white/10 text-xs text-white disabled:opacity-45"
                      >
                        <option value="">По умолчанию</option>
                        {proxies.map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                      </select>

                      <label className="inline-flex items-center gap-1.5 text-xs text-slate-300 cursor-pointer select-none">
                        <input
                          type="checkbox"
                          disabled={busy || mode === 'direct'}
                          checked={Boolean(src.proxy_media)}
                          onChange={(e) =>
                            void handleUpdateSourceProxyRoute(src, {
                              proxy_media: e.target.checked,
                            })
                          }
                          className="accent-[#E8A838] w-4 h-4 disabled:opacity-40"
                        />
                        <span>Проксировать видео</span>
                      </label>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}

      {/* TAB 5: Торрент-движок (TorrServer) */}
      {activeSection === 'torrents' && (
        <div className="space-y-6">
          <form
            onSubmit={handleSaveTorrServer}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-white flex items-center gap-2">
                  <Magnet className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                  <span>Движок стриминга TorrServer</span>
                </h2>
                <p className="text-xs text-slate-400 mt-0.5">
                  Мгновенный стриминг торрент-раздач из Torznab, JacRed, Nyaa RSS и Stremio infoHash без предварительного скачивания.
                </p>
              </div>
              <span
                className={`px-2.5 py-1 rounded-lg text-[11px] font-mono ${
                  tsFfmpegAvailable
                    ? 'bg-emerald-500/15 text-emerald-300'
                    : 'bg-white/[0.06] text-slate-400'
                }`}
              >
                {tsFfmpegAvailable ? 'FFmpeg: найден (ремукс AC3/DTS → AAC)' : 'FFmpeg: не установлен'}
              </span>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="sm:col-span-2">
                <label className="block text-[11px] text-slate-400 mb-1">
                  Адрес TorrServer (`torrserver_url`)
                </label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    value={tsUrl}
                    onChange={(e) => {
                      setTsUrl(e.target.value);
                      setTsTestRes(null);
                    }}
                    placeholder="http://127.0.0.1:8090 или http://192.168.1.50:8090"
                    className="flex-1 h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                  />
                  <button
                    type="button"
                    disabled={tsTesting || !tsUrl.trim()}
                    onClick={() => void handleTestTorrServer()}
                    className="h-10 px-3.5 rounded-xl bg-white/[0.08] hover:bg-white/15 disabled:opacity-45 text-xs text-slate-100 whitespace-nowrap cursor-pointer"
                  >
                    {tsTesting ? 'Проверка /echo...' : 'Проверить /echo'}
                  </button>
                </div>
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  Логин Basic Auth (опционально)
                </label>
                <input
                  type="text"
                  value={tsUsername}
                  onChange={(e) => setTsUsername(e.target.value)}
                  placeholder="admin"
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                />
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  Пароль Basic Auth (опционально)
                </label>
                <input
                  type="password"
                  value={tsPassword}
                  onChange={(e) => setTsPassword(e.target.value)}
                  placeholder="••••••••"
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
                />
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  Лимит хранения торрентов (автоудаление старых)
                </label>
                <input
                  type="number"
                  min={1}
                  max={200}
                  value={tsMaxTorrents}
                  onChange={(e) => setTsMaxTorrents(e.target.value)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono tabular-nums focus:outline-none focus:border-[#E8A838]"
                />
              </div>
            </div>

            {tsTestRes && (
              <div
                className={`px-3.5 py-2 rounded-xl border text-xs font-mono ${
                  tsTestRes.ok
                    ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
                    : 'bg-red-500/10 border-red-500/30 text-red-300'
                }`}
              >
                {tsTestRes.message}
              </div>
            )}

            <div className="space-y-2 pt-1">
              <label className="flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={tsAutoCleanup}
                  onChange={(e) => setTsAutoCleanup(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4"
                />
                <span>Автоматически удалять самые старые торренты при превышении лимита</span>
              </label>

              <label className="flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  disabled={!tsFfmpegAvailable}
                  checked={tsPreferRemux}
                  onChange={(e) => setTsPreferRemux(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4 disabled:opacity-45"
                />
                <span>
                  Автоматически включать аудио-ремукс (`ffmpeg -c:v copy -c:a aac`) для `.mkv` в браузере
                </span>
              </label>
            </div>

            <div className="flex justify-end pt-1">
              <button
                type="submit"
                disabled={tsSaving}
                className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
              >
                <Save className="w-3.5 h-3.5" />
                <span>{tsSaving ? 'Сохранение...' : 'Сохранить настройки TorrServer'}</span>
              </button>
            </div>
          </form>
        </div>
      )}

      {/* TAB 6: Офлайн-кэш */}
      {activeSection === 'cache' && (
        <div className="space-y-6">
          <form
            onSubmit={handleSaveCacheSettings}
            className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-4"
          >
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-white">Хранилище офлайн-кэша</h2>
                {cacheSettings && (
                  <p className="text-xs text-slate-400 mt-0.5 tabular-nums">
                    Свободно на диске: {cacheSettings.disk_free_gb.toFixed(1)} ГБ ·{' '}
                    {cacheSettings.dir_writable ? 'Доступно для записи' : cacheSettings.dir_error || 'Нет записи'}
                  </p>
                )}
              </div>
              <button
                type="button"
                disabled={cacheBusy}
                onClick={() => void handleScanCacheDir()}
                className="h-8 px-3 rounded-lg bg-white/[0.06] hover:bg-white/12 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
              >
                <FolderSearch className="w-3.5 h-3.5 text-[#E8A838]" />
                <span>Сканировать диск</span>
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div className="sm:col-span-2">
                <label className="block text-[11px] text-slate-400 mb-1">
                  Путь к папке кэша (SD-карта / SSD)
                </label>
                <div className="flex gap-2">
                  <input
                    type="text"
                    value={cacheDirInput}
                    onChange={(e) => setCacheDirInput(e.target.value)}
                    placeholder="/mnt/sdcard/beacon_cache"
                    className="flex-1 h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono focus:outline-none focus:border-[#E8A838]"
                  />
                  <button
                    type="button"
                    disabled={cacheBusy}
                    onClick={() => void handleCheckCacheDir()}
                    className="h-10 px-3 rounded-xl bg-white/[0.08] hover:bg-white/15 text-xs text-slate-200 whitespace-nowrap cursor-pointer"
                  >
                    Проверить
                  </button>
                </div>
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1">
                  Минимальный резерв места (ГБ)
                </label>
                <input
                  type="number"
                  min={1}
                  max={500}
                  value={minFreeGbInput}
                  onChange={(e) => setMinFreeGbInput(e.target.value)}
                  className="w-full h-10 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white font-mono tabular-nums focus:outline-none focus:border-[#E8A838]"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <label className="inline-flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  checked={autoCleanup24h}
                  onChange={(e) => setAutoCleanup24h(e.target.checked)}
                  className="accent-[#E8A838] w-4 h-4"
                />
                <span>Автоматически удалять просмотренные серии через 24 часа</span>
              </label>

              <button
                type="submit"
                disabled={cacheBusy}
                className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
              >
                <Save className="w-3.5 h-3.5" />
                <span>Сохранить настройки</span>
              </button>
            </div>
          </form>

          {/* Database Deduplication & Entity Resolution */}
          <div className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-5 space-y-3.5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 className="text-sm font-semibold text-white flex items-center gap-2">
                  <GitMerge className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                  <span>Дедупликация каталога (Entity Resolution)</span>
                </h2>
                <p className="text-xs text-slate-400 mt-0.5">
                  Находит и объединяет дубли карточек по IMDb, MAL/AniList, TMDB, Kinopoisk и названию+году. История просмотра, списки и серии сохраняются на канонической карточке.
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2 shrink-0">
                <button
                  type="button"
                  disabled={dedupBusy}
                  onClick={() => void handleDeduplicateCatalog(true)}
                  className="h-9 px-3 rounded-xl bg-white/[0.06] hover:bg-white/12 disabled:opacity-50 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
                >
                  {dedupBusy ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <FolderSearch className="w-3.5 h-3.5 text-[#E8A838]" />
                  )}
                  <span>Проверить базу</span>
                </button>
                <button
                  type="button"
                  disabled={dedupBusy}
                  onClick={() => void handleDeduplicateCatalog(false)}
                  className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <GitMerge className="w-3.5 h-3.5" />
                  <span>{dedupBusy ? 'Склейка...' : 'Найти и склеить дубли в базе'}</span>
                </button>
              </div>
            </div>

            {dedupResult && (
              <div className="rounded-xl bg-[#0F1115] border border-white/[0.08] p-3.5 space-y-2">
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs tabular-nums">
                  <span className="text-slate-300">
                    Проверено карточек: <strong className="text-white">{dedupResult.scanned_titles}</strong>
                  </span>
                  <span className="text-slate-300">
                    Групп дублей: <strong className="text-[#E8A838]">{dedupResult.duplicate_groups}</strong>
                  </span>
                  <span className="text-slate-300">
                    {dedupResult.dry_run ? 'К склейке' : 'Склеено'}:{' '}
                    <strong className="text-emerald-400">{dedupResult.merged_titles}</strong>
                  </span>
                  {!dedupResult.dry_run && (
                    <span className="text-slate-300">
                      Серий перепривязано:{' '}
                      <strong className="text-white">{dedupResult.relinked_episodes}</strong>
                    </span>
                  )}
                </div>
                {dedupResult.samples && dedupResult.samples.length > 0 && (
                  <div className="space-y-1 pt-1 border-t border-white/[0.06] max-h-36 overflow-y-auto">
                    {dedupResult.samples.slice(0, 8).map((s, idx) => (
                      <div key={`${s.duplicate_title_id}-${idx}`} className="text-[11px] text-slate-400">
                        <span className="text-slate-200">{s.duplicate_title}</span> →{' '}
                        <span className="text-[#F2B84B]">{s.canonical_title}</span>{' '}
                        <span className="font-mono text-[10px] text-slate-500">({s.reason})</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="space-y-2.5">
            <h2 className="text-sm font-semibold text-slate-300">
              Кэшированные серии ({cacheItems.length})
            </h2>
            {cacheItems.length === 0 ? (
              <div className="py-10 px-6 rounded-2xl bg-[#181C23] border border-white/[0.08] text-center text-sm text-slate-400">
                Офлайн-кэш пуст. Вы можете скачать отдельные серии или сезон на странице тайтла.
              </div>
            ) : (
              <div className="space-y-2">
                {cacheItems.map((item) => (
                  <div
                    key={item.cache_id}
                    className="rounded-xl bg-[#181C23] border border-white/[0.08] px-4 py-3 flex items-center justify-between gap-3"
                  >
                    <div className="min-w-0">
                      <div className="text-sm font-medium text-white truncate">
                        {item.title_name || item.title_id} · С{item.season_number}·Э{item.episode_number}
                      </div>
                      <div className="text-xs text-slate-400 tabular-nums">
                        {item.status} · {formatBytes(item.size_bytes)}
                        {item.voiceover ? ` · ${item.voiceover}` : ''}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={async () => {
                        try {
                          await api.deleteCachedEpisode(item.episode_id);
                          setCacheItems((prev) => prev.filter((x) => x.episode_id !== item.episode_id));
                        } catch (err) {
                          notify('err', err instanceof Error ? err.message : 'Не удалось удалить файл');
                        }
                      }}
                      className="h-8 px-2.5 rounded-lg bg-white/[0.06] hover:bg-red-500/20 text-slate-300 hover:text-red-300 text-xs inline-flex items-center gap-1 cursor-pointer"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                      <span>Удалить</span>
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
