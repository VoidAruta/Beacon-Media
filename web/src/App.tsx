import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Check,
  ChevronDown,
  Film,
  LogOut,
  Server,
  Settings,
  Sparkles,
  Tv,
  User,
} from 'lucide-react';
import { AnimeHubView } from './components/AnimeHubView';
import { CinemaView } from './components/CinemaView';
import { CuratorView } from './components/CuratorView';
import { PinGate } from './components/PinGate';
import { SettingsView } from './components/SettingsView';
import { TitleDetailPage, type TitleRouteTarget } from './components/TitleDetailPage';
import { VideoPlayerModal } from './components/VideoPlayerModal';
import { api, getActiveProfileId, setActiveProfileId } from './lib/api';
import {
  buildAnimeUrl,
  buildCatalogUrl,
  buildCuratorUrl,
  buildSettingsUrl,
  buildTitleUrl,
  defaultCatalogQuery,
  parseAppRoute,
  type AppRoute,
  type CatalogQueryState,
  type SettingsSection,
} from './lib/router';
import type {
  CatalogMode,
  CuratorTab,
  SystemMetrics,
  TitleCard,
  TorrentCandidate,
  TorrentResolveResult,
  WebProfileInfo,
} from './types';

function readInitialRoute(): AppRoute {
  if (typeof window === 'undefined') {
    return { name: 'catalog', query: defaultCatalogQuery() };
  }
  return parseAppRoute(window.location.pathname, window.location.search);
}

export default function App() {
  const [authChecked, setAuthChecked] = useState(false);
  const [pinRequired, setPinRequired] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);

  // URL-backed route state (/, /title/:source/:externalId, /curator, /settings)
  const [route, setRoute] = useState<AppRoute>(readInitialRoute);
  const [catalogQuery, setCatalogQuery] = useState<CatalogQueryState>(() =>
    readInitialRoute().name === 'catalog'
      ? (readInitialRoute() as Extract<AppRoute, { name: 'catalog' }>).query
      : defaultCatalogQuery(),
  );

  // Server-side profiles & cross-device sync
  const [profiles, setProfiles] = useState<WebProfileInfo[]>([]);
  const [profilesLoaded, setProfilesLoaded] = useState(false);
  const [activeProfileId, setActiveProfileState] = useState<string>(
    () => getActiveProfileId() || 'prof_main_web',
  );
  const [needsProfilePick, setNeedsProfilePick] = useState(false);
  const [profileMenuOpen, setProfileMenuOpen] = useState(false);
  const profileMenuRef = useRef<HTMLDivElement | null>(null);
  const [optimisticTitleCard, setOptimisticTitleCard] = useState<TitleCard | null>(null);

  // Global VOD & TorrServer player state
  const [vodPlay, setVodPlay] = useState<{
    titleId: string;
    episodeId: string;
    studioName?: string;
    audioType?: 'DUB' | 'SUB' | 'ORIGINAL';
  } | null>(null);
  const [torrentPlay, setTorrentPlay] = useState<{
    resolved: TorrentResolveResult;
    titleId: string;
    displayTitle: string;
    displaySubtitle: string;
    candidate: TorrentCandidate;
    season?: number;
    episode?: number;
    episodeId?: string;
    resumePositionSec?: number;
  } | null>(null);
  const [cinemaRefreshToken, setCinemaRefreshToken] = useState(0);
  const [metrics, setMetrics] = useState<SystemMetrics | null>(null);
  // Set when the player actually persisted progress; consumed once on player close
  // so the hidden CinemaView is NOT reloaded every 10s during playback.
  const vodProgressDirtyRef = useRef(false);
  const vodCloseCheckRef = useRef<number | null>(null);

  const activeProfile = profiles.find((p) => p.profile_id === activeProfileId) || profiles[0] || null;

  const handleCatalogModeChange = useCallback(
    (nextMode: CatalogMode) => {
      setProfiles((prev) =>
        prev.map((p) => (p.profile_id === activeProfileId ? { ...p, catalog_mode: nextMode } : p)),
      );
      void api
        .updateProfile(activeProfileId, { catalog_mode: nextMode })
        .catch(() => {});
    },
    [activeProfileId],
  );

  const savedCatalogScrollRef = useRef<number>(0);
  const savedCatalogUrlRef = useRef<string>('/');
  const navigatedInternallyRef = useRef<boolean>(false);

  const pushRoute = useCallback((nextUrl: string, nextRoute: AppRoute, historyState?: unknown) => {
    if (typeof window !== 'undefined') {
      const curr = `${window.location.pathname}${window.location.search}`;
      if (curr !== nextUrl) {
        window.history.pushState(historyState ?? {}, '', nextUrl);
      }
      navigatedInternallyRef.current = true;
    }
    setRoute(nextRoute);
    if (nextRoute.name === 'catalog') {
      setCatalogQuery(nextRoute.query);
    }
  }, []);

  const navigateToCatalog = useCallback(() => {
    const targetUrl = savedCatalogUrlRef.current || '/';
    const parsed = parseAppRoute(
      targetUrl.split('?')[0] || '/',
      targetUrl.includes('?') ? `?${targetUrl.split('?')[1]}` : '',
    );
    pushRoute(targetUrl, parsed);
    window.requestAnimationFrame(() => {
      window.scrollTo({ top: savedCatalogScrollRef.current, behavior: 'auto' });
    });
  }, [pushRoute]);

  const openTitlePage = useCallback(
    (card: TitleCard) => {
      if (
        typeof window !== 'undefined' &&
        (window.location.pathname === '/' || window.location.pathname === '/anime')
      ) {
        savedCatalogScrollRef.current = window.scrollY;
        savedCatalogUrlRef.current = `${window.location.pathname}${window.location.search}`;
      }
      setOptimisticTitleCard(card);
      const nextUrl = buildTitleUrl(card);
      pushRoute(
        nextUrl,
        {
          name: 'title',
          titleId: card.title_id,
          source: card.provider_key || card.source_id || 'local',
          externalId: card.external_id || card.title_id,
        },
        { titleId: card.title_id, initialCard: card },
      );
    },
    [pushRoute],
  );

  const handleBackFromTitle = useCallback(() => {
    if (navigatedInternallyRef.current && typeof window !== 'undefined' && window.history.length > 1) {
      window.history.back();
      return;
    }
    navigateToCatalog();
  }, [navigateToCatalog]);

  const openCurator = useCallback(
    (tab: CuratorTab = 'sources') => {
      if (typeof window !== 'undefined' && window.location.pathname === '/') {
        savedCatalogScrollRef.current = window.scrollY;
        savedCatalogUrlRef.current = `${window.location.pathname}${window.location.search}`;
      }
      pushRoute(buildCuratorUrl(tab), { name: 'curator', tab });
    },
    [pushRoute],
  );

  const openSettings = useCallback(
    (section: SettingsSection = 'devices') => {
      if (typeof window !== 'undefined' && window.location.pathname === '/') {
        savedCatalogScrollRef.current = window.scrollY;
        savedCatalogUrlRef.current = `${window.location.pathname}${window.location.search}`;
      }
      pushRoute(buildSettingsUrl(section), { name: 'settings', section });
    },
    [pushRoute],
  );

  const openAnimeHub = useCallback(() => {
    if (typeof window !== 'undefined' && window.location.pathname === '/') {
      savedCatalogScrollRef.current = window.scrollY;
      savedCatalogUrlRef.current = `${window.location.pathname}${window.location.search}`;
    }
    pushRoute(buildAnimeUrl(), { name: 'anime' });
    if (typeof window !== 'undefined') {
      window.requestAnimationFrame(() => {
        window.scrollTo({ top: 0, behavior: 'auto' });
      });
    }
  }, [pushRoute]);

  const openCatalogWithQuery = useCallback(
    (partialQuery: Partial<CatalogQueryState>) => {
      const nextQuery: CatalogQueryState = { ...defaultCatalogQuery(), ...partialQuery };
      const nextUrl = buildCatalogUrl(nextQuery);
      savedCatalogUrlRef.current = nextUrl;
      savedCatalogScrollRef.current = 0;
      pushRoute(nextUrl, { name: 'catalog', query: nextQuery });
      if (typeof window !== 'undefined') {
        window.requestAnimationFrame(() => {
          window.scrollTo({ top: 0, behavior: 'auto' });
        });
      }
    },
    [pushRoute],
  );

  // Sync browser Back/Forward with route state
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onPopState = (ev: PopStateEvent) => {
      const parsed = parseAppRoute(window.location.pathname, window.location.search);
      if (parsed.name === 'title') {
        const stateTitleId =
          ev.state && typeof ev.state.titleId === 'string' ? ev.state.titleId : undefined;
        const stateCard =
          ev.state && ev.state.initialCard && typeof ev.state.initialCard === 'object'
            ? (ev.state.initialCard as TitleCard)
            : null;
        setOptimisticTitleCard(stateCard);
        setRoute(stateTitleId ? { ...parsed, titleId: stateTitleId } : parsed);
      } else {
        setOptimisticTitleCard(null);
        setRoute(parsed);
        if (parsed.name === 'catalog') {
          setCatalogQuery(parsed.query);
          window.requestAnimationFrame(() => {
            window.scrollTo({ top: savedCatalogScrollRef.current, behavior: 'auto' });
          });
        }
      }
    };
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);

  // Close profile switcher popover on outside click
  useEffect(() => {
    if (!profileMenuOpen) return;
    const onClick = (ev: MouseEvent) => {
      if (profileMenuRef.current && !profileMenuRef.current.contains(ev.target as Node)) {
        setProfileMenuOpen(false);
      }
    };
    window.addEventListener('mousedown', onClick);
    return () => window.removeEventListener('mousedown', onClick);
  }, [profileMenuOpen]);

  const checkAuth = useCallback(async () => {
    try {
      const status = await api.getAuthStatus();
      setPinRequired(status.pin_required);
      setAuthenticated(status.authenticated);
    } catch {
      setPinRequired(false);
      setAuthenticated(true);
    } finally {
      setAuthChecked(true);
    }
  }, []);

  useEffect(() => {
    void checkAuth();
  }, [checkAuth]);

  const loadProfiles = useCallback(async () => {
    try {
      const res = await api.getProfiles();
      const list = res.profiles || [];
      setProfiles(list);

      const stored = getActiveProfileId();
      const autostart =
        typeof window !== 'undefined' &&
        new URLSearchParams(window.location.search).get('autostart') === '1';

      if (stored && list.some((p) => p.profile_id === stored)) {
        setActiveProfileId(stored);
        setActiveProfileState(stored);
        setNeedsProfilePick(false);
      } else if (list.length > 0) {
        const defaultProf = list.find((p) => p.ui_mode === 'web_full') || list[0];
        setActiveProfileId(defaultProf.profile_id);
        setActiveProfileState(defaultProf.profile_id);
        setNeedsProfilePick(!autostart && list.length > 1 && !stored);
      }
    } catch {
      // keep default profile fallback
    } finally {
      setProfilesLoaded(true);
    }
  }, []);

  useEffect(() => {
    if (!authChecked || (pinRequired && !authenticated)) return;
    void loadProfiles();
  }, [authChecked, pinRequired, authenticated, loadProfiles]);

  const handleSelectProfile = useCallback((profileId: string) => {
    setActiveProfileId(profileId);
    setActiveProfileState(profileId);
    setNeedsProfilePick(false);
    setProfileMenuOpen(false);
    setCinemaRefreshToken((n) => n + 1);
  }, []);

  // Refresh the (hidden) catalog exactly once, after the player is closed,
  // and only when playback progress was actually written during the session.
  const bumpCinemaRefreshIfDirty = useCallback(() => {
    if (!vodProgressDirtyRef.current) return false;
    vodProgressDirtyRef.current = false;
    setCinemaRefreshToken((n) => n + 1);
    return true;
  }, []);

  const handleVodClose = useCallback(() => {
    setVodPlay(null);
    if (bumpCinemaRefreshIfDirty()) return;
    // The player persists the final position right before closing; catch that in-flight write.
    if (vodCloseCheckRef.current !== null) window.clearTimeout(vodCloseCheckRef.current);
    vodCloseCheckRef.current = window.setTimeout(() => {
      vodCloseCheckRef.current = null;
      bumpCinemaRefreshIfDirty();
    }, 1500);
  }, [bumpCinemaRefreshIfDirty]);

  const handleVodOpen = useCallback(
    (opts: {
      titleId: string;
      episodeId: string;
      studioName?: string;
      audioType?: 'DUB' | 'SUB' | 'ORIGINAL';
    }) => {
      // A fresh session cancels a pending post-close refresh from the previous one.
      if (vodCloseCheckRef.current !== null) {
        window.clearTimeout(vodCloseCheckRef.current);
        vodCloseCheckRef.current = null;
      }
      vodProgressDirtyRef.current = false;
      setVodPlay(opts);
    },
    [],
  );

  useEffect(
    () => () => {
      if (vodCloseCheckRef.current !== null) window.clearTimeout(vodCloseCheckRef.current);
    },
    [],
  );

  // Live telemetry polling (SQLite size, ARM64 RAM budget, Harvester status)
  useEffect(() => {
    if (!authChecked || (pinRequired && !authenticated)) return;
    let active = true;
    const fetchMetrics = () => {
      api
        .getSystemMetrics()
        .then((m) => {
          if (active) setMetrics(m);
        })
        .catch(() => {
          // non-blocking telemetry
        });
    };
    fetchMetrics();
    const id = window.setInterval(fetchMetrics, 15000);
    return () => {
      active = false;
      window.clearInterval(id);
    };
  }, [authChecked, pinRequired, authenticated]);

  if (!authChecked) {
    return (
      <div className="min-h-screen bg-[#0F1115] text-slate-400 flex items-center justify-center text-sm">
        Загрузка Beacon Media...
      </div>
    );
  }

  if (pinRequired && !authenticated) {
    return <PinGate onAuthenticated={() => setAuthenticated(true)} />;
  }

  // First-launch Profile Picker on a new device (PC / Mobile / TV)
  if (profilesLoaded && needsProfilePick && profiles.length > 1) {
    return (
      <div className="min-h-screen bg-[#0F1115] text-[#F3F5F9] flex flex-col items-center justify-center p-6">
        <div className="w-full max-w-2xl space-y-8 text-center">
          <div className="space-y-2">
            <div className="text-sm font-semibold tracking-wider uppercase text-[#E8A838]">
              Beacon Media
            </div>
            <h1 className="text-2xl sm:text-3xl font-bold text-white tracking-tight">
              Кто сегодня смотрит?
            </h1>
            <p className="text-sm text-slate-400">
              Закладки, история просмотра, прогресс серий и любимая озвучка синхронизируются между всеми вашими устройствами.
            </p>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {profiles.map((prof) => (
              <button
                key={prof.profile_id}
                type="button"
                onClick={() => handleSelectProfile(prof.profile_id)}
                className="group p-5 rounded-2xl bg-[#181C23] border border-white/[0.08] hover:border-[#E8A838]/70 hover:bg-[#1E232D] text-left transition-all flex items-center gap-4 cursor-pointer"
              >
                <div className="w-12 h-12 rounded-xl bg-[#E8A838]/15 border border-[#E8A838]/30 flex items-center justify-center text-[#F2B84B] shrink-0">
                  {prof.ui_mode === 'senior_tv' ? (
                    <Tv className="w-5 h-5" aria-hidden="true" />
                  ) : (
                    <User className="w-5 h-5" aria-hidden="true" />
                  )}
                </div>
                <div className="min-w-0">
                  <div className="text-base font-semibold text-white group-hover:text-[#F2B84B] transition-colors truncate">
                    {prof.display_name}
                  </div>
                  <div className="text-xs text-slate-400 mt-0.5 truncate">
                    {prof.ui_mode === 'senior_tv' ? 'Упрощённый ТВ-профиль' : 'Полный кинотеатр'}
                  </div>
                </div>
              </button>
            ))}
          </div>
        </div>
      </div>
    );
  }

  const harvesterRunning = Boolean(metrics?.harvester?.running && !metrics?.harvester?.paused);
  const titleTarget: TitleRouteTarget | null =
    route.name === 'title'
      ? {
          titleId: route.titleId,
          source: route.source,
          externalId: route.externalId,
          initialCard:
            optimisticTitleCard &&
            ((route.titleId && optimisticTitleCard.title_id === route.titleId) ||
              (route.externalId &&
                (optimisticTitleCard.external_id === route.externalId ||
                  optimisticTitleCard.title_id === route.externalId)))
              ? optimisticTitleCard
              : undefined,
        }
      : null;

  return (
    <div className="min-h-screen bg-[#0F1115] text-[#F3F5F9] flex flex-col">
      {/* Compact Sticky Top Bar */}
      <header className="sticky top-0 z-30 h-[52px] bg-[#0F1115]/95 backdrop-blur-md border-b border-white/[0.08]">
        <div className="max-w-7xl h-full mx-auto px-2.5 sm:px-6 flex items-center justify-between gap-1.5 sm:gap-3 overflow-x-clip">
          {/* Left: Brand + compact system metrics */}
          <div className="flex items-center gap-3 min-w-0 shrink">
            <a
              href="/"
              onClick={(e) => {
                e.preventDefault();
                savedCatalogUrlRef.current = '/';
                savedCatalogScrollRef.current = 0;
                pushRoute('/', { name: 'catalog', query: defaultCatalogQuery() });
              }}
              className="text-sm sm:text-base font-bold tracking-tight text-white whitespace-nowrap shrink-0"
            >
              <span className="sm:hidden">Beacon</span>
              <span className="hidden sm:inline">Beacon Media</span>
            </a>

            {metrics && (
              <button
                type="button"
                onClick={() => openCurator('sources')}
                title="Открыть телеметрию и источники"
                className="hidden xl:flex items-center gap-2 text-[11px] font-mono tabular-nums text-slate-400 hover:text-slate-200 transition-colors truncate cursor-pointer"
              >
                <span className="text-slate-300">
                  {metrics.titles_count.toLocaleString('ru-RU')} карт.
                </span>
                <span aria-hidden="true">·</span>
                <span>БД {metrics.db_size_mb} МБ</span>
                <span aria-hidden="true">·</span>
                <span>
                  RAM {metrics.rss_mb}/{metrics.ram_limit_mb} МБ
                </span>
                <span aria-hidden="true">·</span>
                <span className={harvesterRunning ? 'text-emerald-400' : 'text-slate-500'}>
                  {harvesterRunning
                    ? `Сбор ${metrics.harvester.current_year || ''}`
                    : metrics.harvester.paused
                    ? 'Пауза'
                    : 'Готов'}
                </span>
              </button>
            )}
          </div>

          {/* Center: True URL-routed top navigation (horizontally scrollable on ultra-narrow viewports) */}
          <nav
            aria-label="Основная навигация"
            className="flex items-center gap-0.5 sm:gap-1 p-1 rounded-xl bg-[#181C23] border border-white/[0.06] min-w-0 overflow-x-auto no-scrollbar"
          >
            <a
              href="/"
              onClick={(e) => {
                e.preventDefault();
                if (savedCatalogUrlRef.current.startsWith('/anime')) {
                  savedCatalogUrlRef.current = '/';
                  savedCatalogScrollRef.current = 0;
                }
                navigateToCatalog();
              }}
              className={`h-8 px-2 sm:px-3 rounded-lg text-xs font-medium flex items-center gap-1 sm:gap-1.5 whitespace-nowrap shrink-0 transition-colors ${
                route.name === 'catalog' ||
                (route.name === 'title' && !savedCatalogUrlRef.current.startsWith('/anime'))
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              <Film className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              <span>Кино</span>
            </a>

            <a
              href="/anime"
              onClick={(e) => {
                e.preventDefault();
                openAnimeHub();
              }}
              className={`h-8 px-2 sm:px-3 rounded-lg text-xs font-medium flex items-center gap-1 sm:gap-1.5 whitespace-nowrap shrink-0 transition-colors ${
                route.name === 'anime' ||
                (route.name === 'title' && savedCatalogUrlRef.current.startsWith('/anime'))
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              <Sparkles className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              <span>Аниме</span>
            </a>

            <a
              href="/curator"
              onClick={(e) => {
                e.preventDefault();
                openCurator('sources');
              }}
              className={`h-8 px-2 sm:px-3 rounded-lg text-xs font-medium flex items-center gap-1 sm:gap-1.5 whitespace-nowrap shrink-0 transition-colors ${
                route.name === 'curator'
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              <Server className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              <span>Источники</span>
            </a>

            <a
              href="/settings"
              onClick={(e) => {
                e.preventDefault();
                openSettings('devices');
              }}
              aria-label="Настройки"
              className={`h-8 px-2 sm:px-3 rounded-lg text-xs font-medium flex items-center gap-1 sm:gap-1.5 whitespace-nowrap shrink-0 transition-colors ${
                route.name === 'settings'
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              <Settings className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              <span className="hidden sm:inline">Настройки</span>
            </a>
          </nav>

          {/* Right: Compact Profile Switcher + Logout */}
          <div className="flex items-center gap-1.5 sm:gap-2 shrink-0">
            <div ref={profileMenuRef} className="relative">
              <button
                type="button"
                onClick={() => setProfileMenuOpen((o) => !o)}
                aria-label="Переключить профиль"
                className="h-9 px-2 sm:px-3 rounded-xl bg-[#181C23] hover:bg-white/[0.08] border border-white/[0.08] text-xs font-medium text-slate-100 inline-flex items-center gap-1 sm:gap-1.5 whitespace-nowrap cursor-pointer transition-colors"
              >
                <User className="w-3.5 h-3.5 text-[#E8A838] shrink-0" aria-hidden="true" />
                <span className="max-w-[56px] sm:max-w-[130px] truncate">
                  {activeProfile?.display_name || 'Профиль'}
                </span>
                <ChevronDown className="w-3.5 h-3.5 text-slate-400 shrink-0 hidden sm:block" aria-hidden="true" />
              </button>

              {profileMenuOpen && (
                <div className="absolute right-0 top-11 w-60 p-2 rounded-2xl bg-[#181C23] border border-white/12 shadow-2xl space-y-1 z-40">
                  <div className="px-2.5 py-1 text-[11px] font-medium text-slate-400">
                    Активный профиль (синхр.)
                  </div>
                  {profiles.map((prof) => {
                    const selected = prof.profile_id === activeProfileId;
                    return (
                      <button
                        key={prof.profile_id}
                        type="button"
                        onClick={() => handleSelectProfile(prof.profile_id)}
                        className={`w-full px-2.5 py-2 rounded-xl text-left flex items-center justify-between gap-2 text-xs cursor-pointer transition-colors ${
                          selected
                            ? 'bg-[#E8A838]/15 text-[#F2B84B] font-semibold'
                            : 'text-slate-200 hover:bg-white/[0.07]'
                        }`}
                      >
                        <span className="truncate">{prof.display_name}</span>
                        {selected && <Check className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />}
                      </button>
                    );
                  })}
                  <div className="pt-1 mt-1 border-t border-white/[0.08]">
                    <button
                      type="button"
                      onClick={() => {
                        setProfileMenuOpen(false);
                        openSettings('profiles');
                      }}
                      className="w-full px-2.5 py-2 rounded-xl text-left text-xs text-slate-300 hover:text-white hover:bg-white/[0.07] cursor-pointer"
                    >
                      Управление профилями...
                    </button>
                  </div>
                </div>
              )}
            </div>

            {pinRequired && (
              <button
                type="button"
                onClick={async () => {
                  await api.logout();
                  setAuthenticated(false);
                }}
                aria-label="Выйти из режима куратора"
                className="h-9 px-2 sm:px-2.5 rounded-xl text-xs font-medium text-slate-300 hover:text-white hover:bg-white/[0.06] flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
              >
                <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
                <span className="hidden md:inline">Выйти</span>
              </button>
            )}
          </div>
        </div>
      </header>

      <main className="flex-1">
        {route.name === 'curator' ? (
          <CuratorView
            activeTab={route.tab}
            onTabChange={(nextTab) => {
              pushRoute(buildCuratorUrl(nextTab), { name: 'curator', tab: nextTab });
            }}
          />
        ) : route.name === 'settings' ? (
          <SettingsView
            activeSection={route.section}
            onSectionChange={(nextSec) => {
              pushRoute(buildSettingsUrl(nextSec), { name: 'settings', section: nextSec });
            }}
            profiles={profiles}
            activeProfileId={activeProfileId}
            onSelectProfile={handleSelectProfile}
            onProfilesChanged={loadProfiles}
          />
        ) : route.name === 'anime' ? (
          <AnimeHubView
            profileId={activeProfileId}
            catalogMode={activeProfile?.catalog_mode}
            onOpenTitle={openTitlePage}
            onOpenCatalogQuery={openCatalogWithQuery}
            onOpenSources={() => openCurator('sources')}
            refreshToken={cinemaRefreshToken}
          />
        ) : (
          <>
            {/* Keep CinemaView mounted on /title/* to preserve filters and scroll position */}
            <div className={titleTarget ? 'hidden' : ''}>
              <CinemaView
                profileId={activeProfileId}
                catalogMode={activeProfile?.catalog_mode}
                onCatalogModeChange={handleCatalogModeChange}
                initialQuery={catalogQuery}
                isActive={route.name === 'catalog'}
                onOpenSources={() => openCurator('sources')}
                onOpenTitle={openTitlePage}
                refreshToken={cinemaRefreshToken}
              />
            </div>

            {titleTarget && (
              <TitleDetailPage
                target={titleTarget}
                profileId={activeProfileId}
                onBack={handleBackFromTitle}
                onOpenRelated={openTitlePage}
                onListChanged={() => setCinemaRefreshToken((n) => n + 1)}
                onPlayEpisode={(opts) => handleVodOpen(opts)}
                onPlayTorrent={(opts) => setTorrentPlay(opts)}
              />
            )}
          </>
        )}
      </main>

      {/* Global VOD Player Modal */}
      {vodPlay && (
        <VideoPlayerModal
          mode="vod"
          titleId={vodPlay.titleId}
          episodeId={vodPlay.episodeId}
          initialStudio={vodPlay.studioName}
          initialAudioType={vodPlay.audioType}
          profileId={activeProfileId}
          onClose={handleVodClose}
          onProgressSaved={() => {
            // Never bump the refresh token here: the hidden catalog would reload every 10s.
            vodProgressDirtyRef.current = true;
          }}
        />
      )}

      {/* Global TorrServer Torrent Player Modal */}
      {torrentPlay && (
        <VideoPlayerModal
          mode="torrent"
          titleId={torrentPlay.titleId}
          episodeId={torrentPlay.episodeId}
          torrentData={torrentPlay}
          profileId={activeProfileId}
          onClose={() => setTorrentPlay(null)}
        />
      )}
    </div>
  );
}
