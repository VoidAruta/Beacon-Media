import { useCallback, useEffect, useRef, useState } from 'react';
import { Film, LogOut, Smartphone } from 'lucide-react';
import { CinemaView } from './components/CinemaView';
import { CuratorView } from './components/CuratorView';
import { PinGate } from './components/PinGate';
import { TitleDetailPage, type TitleRouteTarget } from './components/TitleDetailPage';
import { VideoPlayerModal } from './components/VideoPlayerModal';
import { api } from './lib/api';
import type { CuratorTab, SystemMetrics, TitleCard } from './types';

type AppMode = 'cinema' | 'curator';

function getForcedMode(): AppMode | null {
  if (typeof window === 'undefined') return null;
  const forced = new URLSearchParams(window.location.search).get('mode');
  return forced === 'curator' || forced === 'cinema' ? forced : null;
}

function parseTitleRouteFromPath(pathname: string): TitleRouteTarget | null {
  const m2 = pathname.match(/^\/title\/([^/]+)\/(.+)$/);
  if (m2) {
    return {
      source: decodeURIComponent(m2[1]),
      externalId: decodeURIComponent(m2[2]),
    };
  }
  const m1 = pathname.match(/^\/title\/([^/]+)$/);
  if (m1) {
    return { titleId: decodeURIComponent(m1[1]) };
  }
  return null;
}

function detectInitialMode(): AppMode {
  if (typeof window !== 'undefined' && parseTitleRouteFromPath(window.location.pathname)) {
    return 'cinema';
  }
  const forced = getForcedMode();
  if (forced) return forced;
  if (typeof window === 'undefined') return 'cinema';
  return window.innerWidth < 768 ? 'curator' : 'cinema';
}

function buildTitlePath(card: TitleCard): string {
  const src = card.provider_key || card.source_id || 'local';
  const ext = card.external_id || card.title_id;
  return `/title/${encodeURIComponent(src)}/${encodeURIComponent(ext)}`;
}

export default function App() {
  const [authChecked, setAuthChecked] = useState(false);
  const [pinRequired, setPinRequired] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [mode, setMode] = useState<AppMode>(detectInitialMode);
  const [curatorTab, setCuratorTab] = useState<CuratorTab>('remote');
  const [titleRoute, setTitleRoute] = useState<TitleRouteTarget | null>(() =>
    typeof window !== 'undefined' ? parseTitleRouteFromPath(window.location.pathname) : null,
  );
  const [vodPlay, setVodPlay] = useState<{
    titleId: string;
    episodeId: string;
    studioName?: string;
    audioType?: 'DUB' | 'SUB' | 'ORIGINAL';
  } | null>(null);
  const [cinemaRefreshToken, setCinemaRefreshToken] = useState(0);
  const [metrics, setMetrics] = useState<SystemMetrics | null>(null);

  const manualOverrideRef = useRef<boolean>(getForcedMode() !== null);
  const savedCatalogScrollRef = useRef<number>(0);
  const navigatedInternallyRef = useRef<boolean>(false);

  const navigateToCatalog = useCallback(() => {
    setTitleRoute(null);
    if (typeof window !== 'undefined' && window.location.pathname.startsWith('/title/')) {
      window.history.pushState({}, '', '/');
    }
    window.requestAnimationFrame(() => {
      window.scrollTo({ top: savedCatalogScrollRef.current, behavior: 'auto' });
    });
  }, []);

  const openTitlePage = useCallback((card: TitleCard) => {
    if (typeof window !== 'undefined') {
      if (!window.location.pathname.startsWith('/title/')) {
        savedCatalogScrollRef.current = window.scrollY;
      }
      const nextUrl = buildTitlePath(card);
      window.history.pushState({ titleId: card.title_id }, '', nextUrl);
      navigatedInternallyRef.current = true;
    }
    setMode('cinema');
    setTitleRoute({
      titleId: card.title_id,
      source: card.provider_key || card.source_id || 'local',
      externalId: card.external_id || card.title_id,
    });
  }, []);

  const handleBackFromTitle = useCallback(() => {
    if (navigatedInternallyRef.current && typeof window !== 'undefined' && window.history.length > 1) {
      window.history.back();
      return;
    }
    navigateToCatalog();
  }, [navigateToCatalog]);

  const selectModeManually = useCallback(
    (next: AppMode) => {
      manualOverrideRef.current = true;
      if (titleRoute) {
        setTitleRoute(null);
        if (typeof window !== 'undefined' && window.location.pathname.startsWith('/title/')) {
          window.history.pushState({}, '', '/');
        }
      }
      setMode(next);
    },
    [titleRoute],
  );

  const openSourcesTab = useCallback(() => {
    manualOverrideRef.current = true;
    setTitleRoute(null);
    if (typeof window !== 'undefined' && window.location.pathname.startsWith('/title/')) {
      window.history.pushState({}, '', '/');
    }
    setCuratorTab('sources');
    setMode('curator');
  }, []);

  // Browser Back/Forward synchronization for /title/:source/:externalId
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onPopState = (ev: PopStateEvent) => {
      const parsed = parseTitleRouteFromPath(window.location.pathname);
      if (parsed) {
        const stateTitleId =
          ev.state && typeof ev.state.titleId === 'string' ? ev.state.titleId : undefined;
        setMode('cinema');
        setTitleRoute(stateTitleId ? { ...parsed, titleId: stateTitleId } : parsed);
      } else {
        setTitleRoute(null);
        window.requestAnimationFrame(() => {
          window.scrollTo({ top: savedCatalogScrollRef.current, behavior: 'auto' });
        });
      }
    };
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(max-width: 767px)');
    const onChange = (e: MediaQueryListEvent) => {
      if (!manualOverrideRef.current && !parseTitleRouteFromPath(window.location.pathname)) {
        setMode(e.matches ? 'curator' : 'cinema');
      }
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);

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

  const harvesterRunning = Boolean(metrics?.harvester?.running && !metrics?.harvester?.paused);

  return (
    <div className="min-h-screen bg-[#0F1115] text-[#F3F5F9] flex flex-col">
      {/* Compact Sticky Top Bar */}
      <header className="sticky top-0 z-30 h-[52px] bg-[#0F1115]/95 backdrop-blur-md border-b border-white/[0.08]">
        <div className="max-w-7xl h-full mx-auto px-4 sm:px-6 flex items-center justify-between gap-4">
          <div className="flex items-center gap-4 min-w-0">
            <a
              href="/"
              onClick={(e) => {
                e.preventDefault();
                manualOverrideRef.current = false;
                setTitleRoute(null);
                if (typeof window !== 'undefined' && window.location.pathname !== '/') {
                  window.history.pushState({}, '', '/');
                }
                setMode(window.innerWidth < 768 ? 'curator' : 'cinema');
              }}
              className="text-base font-bold tracking-tight text-white whitespace-nowrap shrink-0"
            >
              Beacon Media
            </a>

            {metrics && (
              <button
                type="button"
                onClick={openSourcesTab}
                title="Открыть телеметрию и источники"
                className="hidden xl:flex items-center gap-2 text-[11px] font-mono tabular-nums text-slate-400 hover:text-slate-200 transition-colors truncate cursor-pointer"
              >
                <span className="text-slate-300">{metrics.titles_count.toLocaleString('ru-RU')} карт.</span>
                <span aria-hidden="true">·</span>
                <span>
                  БД {metrics.db_size_mb} МБ
                </span>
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

          <div
            role="tablist"
            aria-label="Режим интерфейса"
            className="flex items-center gap-1 p-1 rounded-xl bg-[#181C23] border border-white/[0.06] shrink-0"
          >
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'cinema'}
              onClick={() => selectModeManually('cinema')}
              className={`h-8 px-3 rounded-lg text-xs font-medium flex items-center gap-1.5 whitespace-nowrap transition-colors cursor-pointer ${
                mode === 'cinema'
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              <Film className="w-3.5 h-3.5" aria-hidden="true" />
              <span>Кинотеатр</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'curator'}
              onClick={() => selectModeManually('curator')}
              className={`h-8 px-3 rounded-lg text-xs font-medium flex items-center gap-1.5 whitespace-nowrap transition-colors cursor-pointer ${
                mode === 'curator'
                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                  : 'text-slate-300 hover:text-white'
              }`}
            >
              <Smartphone className="w-3.5 h-3.5" aria-hidden="true" />
              <span>Пульт ТВ</span>
            </button>
          </div>

          {pinRequired ? (
            <button
              type="button"
              onClick={async () => {
                await api.logout();
                setAuthenticated(false);
              }}
              aria-label="Выйти из режима куратора"
              className="h-9 px-3 rounded-lg text-xs font-medium text-slate-300 hover:text-white hover:bg-white/[0.06] flex items-center gap-1.5 whitespace-nowrap shrink-0 cursor-pointer"
            >
              <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
              <span className="hidden sm:inline">Выйти</span>
            </button>
          ) : (
            <div className="w-10 shrink-0 hidden sm:block" aria-hidden="true" />
          )}
        </div>
      </header>

      <main className="flex-1">
        {mode === 'curator' ? (
          <CuratorView activeTab={curatorTab} onTabChange={setCuratorTab} />
        ) : (
          <>
            {/* Keep CinemaView mounted to preserve active tab, search query, filters, and scroll position */}
            <div className={titleRoute ? 'hidden' : ''}>
              <CinemaView
                onOpenSources={openSourcesTab}
                onOpenTitle={openTitlePage}
                refreshToken={cinemaRefreshToken}
              />
            </div>

            {titleRoute && (
              <TitleDetailPage
                target={titleRoute}
                onBack={handleBackFromTitle}
                onOpenRelated={openTitlePage}
                onListChanged={() => setCinemaRefreshToken((n) => n + 1)}
                onPlayEpisode={(opts) => setVodPlay(opts)}
              />
            )}
          </>
        )}
      </main>

      {/* Global VOD Player Modal (launched from TitleDetailPage) */}
      {vodPlay && (
        <VideoPlayerModal
          mode="vod"
          titleId={vodPlay.titleId}
          episodeId={vodPlay.episodeId}
          initialStudio={vodPlay.studioName}
          initialAudioType={vodPlay.audioType}
          onClose={() => setVodPlay(null)}
          onProgressSaved={() => setCinemaRefreshToken((n) => n + 1)}
        />
      )}
    </div>
  );
}
