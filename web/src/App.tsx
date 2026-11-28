import { useCallback, useEffect, useRef, useState } from 'react';
import { Film, LogOut, Smartphone } from 'lucide-react';
import { CinemaView } from './components/CinemaView';
import { CuratorView } from './components/CuratorView';
import { PinGate } from './components/PinGate';
import { api } from './lib/api';
import type { CuratorTab } from './types';

type AppMode = 'cinema' | 'curator';

function getForcedMode(): AppMode | null {
  if (typeof window === 'undefined') return null;
  const forced = new URLSearchParams(window.location.search).get('mode');
  return forced === 'curator' || forced === 'cinema' ? forced : null;
}

function detectInitialMode(): AppMode {
  const forced = getForcedMode();
  if (forced) return forced;
  if (typeof window === 'undefined') return 'cinema';
  return window.innerWidth < 768 ? 'curator' : 'cinema';
}

export default function App() {
  const [authChecked, setAuthChecked] = useState(false);
  const [pinRequired, setPinRequired] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [mode, setMode] = useState<AppMode>(detectInitialMode);
  const [curatorTab, setCuratorTab] = useState<CuratorTab>('remote');
  const manualOverrideRef = useRef<boolean>(getForcedMode() !== null);

  const selectModeManually = useCallback((next: AppMode) => {
    manualOverrideRef.current = true;
    setMode(next);
  }, []);

  const openSourcesTab = useCallback(() => {
    manualOverrideRef.current = true;
    setCuratorTab('sources');
    setMode('curator');
  }, []);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(max-width: 767px)');
    const onChange = (e: MediaQueryListEvent) => {
      if (!manualOverrideRef.current) {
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

  return (
    <div className="min-h-screen bg-[#0F1115] text-[#F3F5F9] flex flex-col">
      {/* Compact Sticky Top Bar (52px -> leaves >85% viewport open on mobile) */}
      <header className="sticky top-0 z-30 h-[52px] bg-[#0F1115]/95 backdrop-blur-md border-b border-white/[0.08]">
        <div className="max-w-7xl h-full mx-auto px-4 sm:px-6 flex items-center justify-between gap-4">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              manualOverrideRef.current = false;
              setMode(window.innerWidth < 768 ? 'curator' : 'cinema');
            }}
            className="text-base font-bold tracking-tight text-white whitespace-nowrap shrink-0"
          >
            Beacon Media
          </a>

          <div
            role="tablist"
            aria-label="Режим интерфейса"
            className="flex items-center gap-1 p-1 rounded-xl bg-[#181C23] border border-white/[0.06]"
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
          <CinemaView onOpenSources={openSourcesTab} />
        )}
      </main>
    </div>
  );
}
