import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Award,
  Calendar,
  ChevronRight,
  Clock,
  Film,
  Flame,
  Play,
  RefreshCw,
  Search,
  Sparkles,
} from 'lucide-react';
import { api, KIND_LABELS } from '../lib/api';
import type { CatalogQueryState } from '../lib/router';
import type { CatalogMode, CinemaCalendarData, TitleCard } from '../types';
import { MediaCard, MediaCardSkeleton } from './MediaCard';
import { PosterImage } from './PosterImage';

interface AnimeHubViewProps {
  profileId: string;
  catalogMode?: CatalogMode;
  onOpenTitle: (card: TitleCard) => void;
  onOpenCatalogQuery: (query: Partial<CatalogQueryState>) => void;
  onOpenSources?: () => void;
  refreshToken?: number;
}

const WEEKDAYS_SHORT: Array<{ dow: number; short: string; full: string }> = [
  { dow: 1, short: 'Пн', full: 'Понедельник' },
  { dow: 2, short: 'Вт', full: 'Вторник' },
  { dow: 3, short: 'Ср', full: 'Среда' },
  { dow: 4, short: 'Чт', full: 'Четверг' },
  { dow: 5, short: 'Пт', full: 'Пятница' },
  { dow: 6, short: 'Сб', full: 'Суббота' },
  { dow: 7, short: 'Вс', full: 'Воскресенье' },
];

function extractAirTimeLabel(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  const hh = parsed.getHours();
  const mm = parsed.getMinutes();
  if (hh === 0 && mm === 0 && !iso.includes('T00:00')) return null;
  return `${String(hh).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
}

function getTodayIsoDate(): string {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, '0');
  const d = String(now.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function mergeUniqueCards(...lists: TitleCard[][]): TitleCard[] {
  const seen = new Set<string>();
  const out: TitleCard[] = [];
  for (const list of lists) {
    for (const item of list) {
      if (!item || seen.has(item.title_id)) continue;
      seen.add(item.title_id);
      out.push(item);
    }
  }
  return out;
}

export function AnimeHubView({
  profileId,
  catalogMode = 'smart',
  onOpenTitle,
  onOpenCatalogQuery,
  onOpenSources,
  refreshToken = 0,
}: AnimeHubViewProps) {
  const todayDow = useMemo(() => {
    const js = new Date().getDay();
    return js === 0 ? 7 : js;
  }, []);

  const [selectedDow, setSelectedDow] = useState<number>(todayDow);
  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<TitleCard[] | null>(null);
  const [searching, setSearching] = useState(false);

  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [calendarData, setCalendarData] = useState<CinemaCalendarData | null>(null);
  const [ongoingShelf, setOngoingShelf] = useState<TitleCard[]>([]);
  const [popularAnime, setPopularAnime] = useState<TitleCard[]>([]);
  const [donghuaShelf, setDonghuaShelf] = useState<TitleCard[]>([]);
  const [topRatedAnime, setTopRatedAnime] = useState<TitleCard[]>([]);
  const [animeMovies, setAnimeMovies] = useState<TitleCard[]>([]);

  const loadHub = useCallback(
    async (isBackground = false) => {
      if (isBackground) setRefreshing(true);
      else setLoading(true);

      const playableOnly = catalogMode !== 'all';
      try {
        const [
          calRes,
          ongoingAnimeRes,
          ongoingDonghuaRes,
          popAnimeRes,
          popDonghuaRes,
          topAnimeRes,
          moviesRes,
        ] = await Promise.allSettled([
          api.getCinemaCalendar(profileId, ['ANIME', 'DONGHUA']),
          api.getCinemaCatalog({
            profile_id: profileId,
            kind: 'ANIME',
            status: 'ONGOING',
            sort: 'popular',
            playable_only: playableOnly,
            catalog_mode: catalogMode,
            source: 'hybrid',
            page: 1,
            limit: 18,
          }),
          api.getCinemaCatalog({
            profile_id: profileId,
            kind: 'DONGHUA',
            status: 'ONGOING',
            sort: 'popular',
            playable_only: playableOnly,
            catalog_mode: catalogMode,
            source: 'hybrid',
            page: 1,
            limit: 12,
          }),
          api.getCinemaCatalog({
            profile_id: profileId,
            kind: 'ANIME',
            sort: 'popular',
            playable_only: playableOnly,
            catalog_mode: catalogMode,
            source: 'hybrid',
            page: 1,
            limit: 12,
          }),
          api.getCinemaCatalog({
            profile_id: profileId,
            kind: 'DONGHUA',
            sort: 'popular',
            playable_only: playableOnly,
            catalog_mode: catalogMode,
            source: 'hybrid',
            page: 1,
            limit: 12,
          }),
          api.getCinemaCatalog({
            profile_id: profileId,
            kind: 'ANIME',
            sort: 'rating',
            playable_only: playableOnly,
            catalog_mode: catalogMode,
            source: 'hybrid',
            page: 1,
            limit: 12,
          }),
          api.getCinemaCatalog({
            profile_id: profileId,
            kind: 'MOVIE',
            lang: 'ja',
            sort: 'popular',
            playable_only: playableOnly,
            catalog_mode: catalogMode,
            source: 'hybrid',
            page: 1,
            limit: 12,
          }),
        ]);

        if (calRes.status === 'fulfilled') setCalendarData(calRes.value);

        const ongoingA = ongoingAnimeRes.status === 'fulfilled' ? ongoingAnimeRes.value.items : [];
        const ongoingD = ongoingDonghuaRes.status === 'fulfilled' ? ongoingDonghuaRes.value.items : [];
        const combinedOngoing = mergeUniqueCards(ongoingA, ongoingD).sort(
          (a, b) => (b.rating || 0) - (a.rating || 0),
        );
        setOngoingShelf(combinedOngoing);

        if (popAnimeRes.status === 'fulfilled') setPopularAnime(popAnimeRes.value.items);
        if (popDonghuaRes.status === 'fulfilled') setDonghuaShelf(popDonghuaRes.value.items);
        if (topAnimeRes.status === 'fulfilled') setTopRatedAnime(topAnimeRes.value.items);
        if (moviesRes.status === 'fulfilled') setAnimeMovies(moviesRes.value.items);
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [profileId, catalogMode],
  );

  useEffect(() => {
    void loadHub(false);
  }, [loadHub, refreshToken]);

  // Debounced search inside Anime & Donghua hub
  useEffect(() => {
    const q = searchQuery.trim();
    if (q.length < 2) {
      setSearchResults(null);
      setSearching(false);
      return;
    }
    const controller = new AbortController();
    setSearching(true);
    const timer = window.setTimeout(async () => {
      try {
        const [aRes, dRes] = await Promise.allSettled([
          api.searchCinema(
            {
              q,
              kind: 'ANIME',
              limit: 24,
              profile_id: profileId,
              source: 'hybrid',
              playable_only: catalogMode !== 'all',
              catalog_mode: catalogMode,
            },
            { signal: controller.signal },
          ),
          api.searchCinema(
            {
              q,
              kind: 'DONGHUA',
              limit: 24,
              profile_id: profileId,
              source: 'hybrid',
              playable_only: catalogMode !== 'all',
              catalog_mode: catalogMode,
            },
            { signal: controller.signal },
          ),
        ]);
        if (controller.signal.aborted) return;
        const aItems = aRes.status === 'fulfilled' ? aRes.value.items : [];
        const dItems = dRes.status === 'fulfilled' ? dRes.value.items : [];
        setSearchResults(mergeUniqueCards(aItems, dItems));
      } catch {
        // ignore abort
      } finally {
        if (!controller.signal.aborted) setSearching(false);
      }
    }, 220);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [searchQuery, profileId, catalogMode]);

  // Build schedule map by day_of_week (1..7) with automatic fallback from ongoingShelf
  const scheduleByDay = useMemo(() => {
    const map: Record<number, TitleCard[]> = {
      1: [],
      2: [],
      3: [],
      4: [],
      5: [],
      6: [],
      7: [],
    };
    if (calendarData?.days) {
      for (const d of calendarData.days) {
        if (d.day_of_week >= 1 && d.day_of_week <= 7) {
          map[d.day_of_week] = [...d.items];
        }
      }
    }
    // Fallback: merge ongoing titles that carry air_day_of_week
    for (const item of ongoingShelf) {
      const dow = item.air_day_of_week;
      if (dow && dow >= 1 && dow <= 7) {
        if (!map[dow].some((x) => x.title_id === item.title_id)) {
          map[dow].push(item);
        }
      }
    }
    // If all days are still empty, populate today's column with top ongoing releases so sidebar is never blank
    const totalScheduled = Object.values(map).reduce((acc, arr) => acc + arr.length, 0);
    if (totalScheduled === 0 && ongoingShelf.length > 0) {
      map[todayDow] = ongoingShelf.slice(0, 8);
    }
    return map;
  }, [calendarData, ongoingShelf, todayDow]);

  // "Вышло сегодня" showcase items
  const airedTodayItems = useMemo(() => {
    const todayStr = getTodayIsoDate();
    const fromNewEpisodes = (calendarData?.new_episodes || []).filter((item) => {
      const airDate = (item.latest_episode_air_date || '').slice(0, 10);
      const nextDate = (item.next_episode_at || '').slice(0, 10);
      return airDate === todayStr || nextDate === todayStr || Boolean(item.is_unseen_new);
    });
    const fromTodaySchedule = scheduleByDay[todayDow] || [];
    const fallbackUnscheduled = calendarData?.unscheduled || [];
    const combined = mergeUniqueCards(
      fromNewEpisodes,
      fromTodaySchedule,
      fallbackUnscheduled.slice(0, 4),
      ongoingShelf.slice(0, 6),
    );
    return combined.slice(0, 8);
  }, [calendarData, scheduleByDay, todayDow, ongoingShelf]);

  const activeDayItems = scheduleByDay[selectedDow] || [];
  const isEmptyAll =
    !loading &&
    airedTodayItems.length === 0 &&
    ongoingShelf.length === 0 &&
    popularAnime.length === 0 &&
    donghuaShelf.length === 0;

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 py-5 space-y-6">
      {/* Top Header & Quick Search */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 border-b border-white/[0.08] pb-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <span className="w-7 h-7 rounded-lg bg-[#E8A838]/15 border border-[#E8A838]/35 flex items-center justify-center text-[#F2B84B]">
              <Sparkles className="w-4 h-4" aria-hidden="true" />
            </span>
            <h1 className="text-xl sm:text-2xl font-bold text-white tracking-tight">
              Аниме и Донхуа
            </h1>
          </div>
          <p className="text-xs text-slate-400">
            Свежие серии онгоингов, японская и китайская анимация, расписание выхода по дням недели
          </p>
        </div>

        <div className="flex items-center gap-2 w-full md:w-auto">
          <div className="relative flex-1 md:w-72">
            <Search
              className="w-4 h-4 text-slate-400 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none"
              aria-hidden="true"
            />
            <input
              type="search"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Поиск аниме или донхуа..."
              aria-label="Поиск аниме и донхуа"
              className="w-full h-10 pl-10 pr-3.5 rounded-xl bg-[#181C23] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
            />
          </div>
          <button
            type="button"
            disabled={refreshing}
            onClick={() => void loadHub(true)}
            title="Обновить витрину и расписание"
            aria-label="Обновить витрину и расписание"
            className="h-10 w-10 rounded-xl bg-[#181C23] hover:bg-white/[0.08] border border-white/10 flex items-center justify-center text-slate-300 hover:text-white shrink-0 cursor-pointer transition-colors"
          >
            <RefreshCw className={`w-4 h-4 ${refreshing ? 'animate-spin text-[#E8A838]' : ''}`} />
          </button>
        </div>
      </div>

      {/* Mobile / Tablet Compact Schedule Strip (visible below lg) */}
      <div className="lg:hidden bg-[#181C23] border border-white/[0.08] rounded-2xl p-3.5 space-y-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-white">
            <Calendar className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
            <span>Расписание выхода</span>
          </div>
          <span className="text-[11px] text-slate-400 tabular-nums">
            {activeDayItems.length} релиз.
          </span>
        </div>
        <div className="flex items-center gap-1 overflow-x-auto no-scrollbar">
          {WEEKDAYS_SHORT.map((d) => {
            const isSelected = selectedDow === d.dow;
            const isToday = d.dow === todayDow;
            const cnt = (scheduleByDay[d.dow] || []).length;
            return (
              <button
                key={d.dow}
                type="button"
                onClick={() => setSelectedDow(d.dow)}
                className={`h-8 px-2.5 rounded-lg text-xs font-medium whitespace-nowrap inline-flex items-center gap-1 cursor-pointer transition-colors ${
                  isSelected
                    ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                    : 'bg-[#0F1115] text-slate-300 hover:text-white'
                }`}
              >
                <span>{isToday ? 'Сегодня' : d.short}</span>
                {cnt > 0 && (
                  <span
                    className={`text-[10px] font-mono tabular-nums px-1 rounded ${
                      isSelected ? 'bg-black/20 text-[#0F1115]' : 'bg-white/10 text-slate-300'
                    }`}
                  >
                    {cnt}
                  </span>
                )}
              </button>
            );
          })}
        </div>
        {activeDayItems.length > 0 && (
          <div className="flex gap-2.5 overflow-x-auto no-scrollbar pb-1">
            {activeDayItems.map((item) => {
              const timeStr = extractAirTimeLabel(item.next_episode_at);
              return (
                <button
                  key={`mob-sched-${item.title_id}`}
                  type="button"
                  onClick={() => onOpenTitle(item)}
                  className="w-56 shrink-0 p-2 rounded-xl bg-[#0F1115] border border-white/[0.06] hover:border-[#E8A838]/50 flex items-center gap-2.5 text-left cursor-pointer"
                >
                  <PosterImage
                    src={item.poster_url}
                    alt={item.title}
                    className="w-10 h-14 rounded-lg shrink-0"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="text-xs font-semibold text-white line-clamp-1">{item.title}</div>
                    <div className="text-[11px] text-slate-400 mt-0.5 truncate">
                      {KIND_LABELS[item.content_kind]}
                      {item.latest_episode ? ` · Серия ${item.latest_episode}` : ''}
                    </div>
                    {timeStr && (
                      <div className="text-[10px] font-mono text-[#F2B84B] mt-0.5">{timeStr}</div>
                    )}
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* Inline Search Results Mode */}
      {searchQuery.trim().length >= 2 ? (
        <section className="space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-white">
              Результаты поиска: «{searchQuery.trim()}»
            </h2>
            <button
              type="button"
              onClick={() => setSearchQuery('')}
              className="text-xs text-slate-400 hover:text-white cursor-pointer"
            >
              Очистить
            </button>
          </div>
          {searching && !searchResults ? (
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-4">
              {Array.from({ length: 6 }).map((_, idx) => (
                <MediaCardSkeleton key={idx} />
              ))}
            </div>
          ) : searchResults && searchResults.length > 0 ? (
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-4">
              {searchResults.map((item) => (
                <MediaCard key={item.title_id} item={item} onSelect={onOpenTitle} />
              ))}
            </div>
          ) : (
            <div className="py-12 px-6 bg-[#181C23] border border-white/[0.08] rounded-2xl text-center text-sm text-slate-400">
              По запросу «{searchQuery.trim()}» среди аниме и донхуа ничего не найдено.
            </div>
          )}
        </section>
      ) : (
        /* Main 2-Column Desktop Layout: Curated Feed (Left) + Sticky Schedule Sidebar (Right) */
        <div className="flex flex-col lg:flex-row gap-7 items-start">
          {/* LEFT / MAIN FEED */}
          <div className="flex-1 min-w-0 w-full space-y-9">
            {isEmptyAll && (
              <div className="py-12 px-6 bg-[#181C23] border border-white/[0.08] rounded-2xl text-center space-y-3">
                <p className="text-base font-medium text-slate-200">
                  Раздел «Аниме и Донхуа» пока пуст
                </p>
                <p className="text-xs text-slate-400">
                  Подключите Shikimori / AniList / AniLiberty в разделе «Источники», чтобы загрузить онгоинги и расписание.
                </p>
                {onOpenSources && (
                  <button
                    type="button"
                    onClick={onOpenSources}
                    className="h-9 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold cursor-pointer"
                  >
                    Открыть источники
                  </button>
                )}
              </div>
            )}

            {/* BLOCK 1: Вышло сегодня */}
            {(loading || airedTodayItems.length > 0) && (
              <section className="rounded-2xl bg-gradient-to-br from-[#1B202B] via-[#171B23] to-[#14171E] border border-[#E8A838]/25 p-4 sm:p-5 space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="w-2 h-2 rounded-full bg-emerald-400 animate-pulse" />
                    <h2 className="text-base sm:text-lg font-bold text-white">Вышло сегодня</h2>
                    <span className="text-xs text-slate-400 hidden sm:inline">
                      · Свежие серии онгоингов
                    </span>
                  </div>
                  <button
                    type="button"
                    onClick={() => onOpenCatalogQuery({ tab: 'ANIME', sort: 'new' })}
                    className="text-xs font-medium text-[#F2B84B] hover:underline inline-flex items-center gap-0.5 cursor-pointer"
                  >
                    <span>Все онгоинги</span>
                    <ChevronRight className="w-3.5 h-3.5" aria-hidden="true" />
                  </button>
                </div>

                {loading ? (
                  <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">
                    {Array.from({ length: 3 }).map((_, i) => (
                      <div
                        key={i}
                        className="h-24 rounded-xl bg-[#0F1115]/70 border border-white/[0.05] animate-pulse"
                      />
                    ))}
                  </div>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3">
                    {airedTodayItems.slice(0, 6).map((item) => {
                      const epBadge =
                        item.latest_episode && item.latest_episode > 0
                          ? item.latest_season && item.latest_season > 1
                            ? `С${item.latest_season} · Серия ${item.latest_episode}`
                            : `Серия ${item.latest_episode}`
                          : item.episodes_count > 0
                          ? `${item.episodes_count} эп.`
                          : 'Новая серия';
                      const airTime = extractAirTimeLabel(item.next_episode_at);

                      return (
                        <button
                          key={`today-${item.title_id}`}
                          type="button"
                          onClick={() => onOpenTitle(item)}
                          className="group p-2.5 rounded-xl bg-[#0F1115]/85 hover:bg-[#0F1115] border border-white/[0.07] hover:border-[#E8A838]/60 flex items-center gap-3 text-left transition-all cursor-pointer"
                        >
                          <div className="relative w-14 h-20 rounded-lg overflow-hidden bg-[#181C23] shrink-0">
                            <PosterImage
                              src={item.poster_url}
                              alt={item.title}
                              className="w-full h-full group-hover:scale-105 transition-transform duration-200"
                            />
                            <div className="absolute inset-0 bg-black/35 opacity-0 group-hover:opacity-100 transition-opacity flex items-center justify-center">
                              <Play className="w-4 h-4 text-[#E8A838] fill-current" />
                            </div>
                          </div>

                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex items-center gap-1.5 flex-wrap">
                              <span className="px-1.5 py-0.5 rounded bg-[#E8A838]/15 border border-[#E8A838]/35 text-[10px] font-semibold text-[#F2B84B]">
                                Сегодня · {epBadge}
                              </span>
                              {airTime && (
                                <span className="text-[10px] font-mono tabular-nums text-slate-400">
                                  {airTime}
                                </span>
                              )}
                            </div>

                            <div className="text-xs sm:text-[13px] font-semibold text-white group-hover:text-[#F2B84B] transition-colors line-clamp-1">
                              {item.title}
                            </div>

                            <div className="text-[11px] text-slate-400 flex items-center gap-1.5 truncate">
                              <span>{KIND_LABELS[item.content_kind]}</span>
                              {item.rating > 0 && (
                                <>
                                  <span aria-hidden="true">·</span>
                                  <span className="font-mono text-[#F2B84B]">
                                    ★ {item.rating.toFixed(1)}
                                  </span>
                                </>
                              )}
                            </div>
                          </div>
                        </button>
                      );
                    })}
                  </div>
                )}
              </section>
            )}

            {/* SHELF 1: Сейчас выходят (Онгоинги) */}
            {(loading || ongoingShelf.length > 0) && (
              <section className="space-y-3.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <Flame className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                    <h2 className="text-base sm:text-lg font-semibold text-white">
                      Сейчас выходят (Онгоинги)
                    </h2>
                  </div>
                  <button
                    type="button"
                    onClick={() => onOpenCatalogQuery({ tab: 'ANIME', sort: 'popular' })}
                    className="text-xs font-medium text-slate-400 hover:text-[#F2B84B] inline-flex items-center gap-0.5 cursor-pointer"
                  >
                    <span>Все</span>
                    <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6 gap-3 sm:gap-4">
                  {loading
                    ? Array.from({ length: 5 }).map((_, i) => <MediaCardSkeleton key={i} />)
                    : ongoingShelf.slice(0, 10).map((item) => (
                        <MediaCard key={`ongoing-${item.title_id}`} item={item} onSelect={onOpenTitle} />
                      ))}
                </div>
              </section>
            )}

            {/* SHELF 2: Популярное аниме */}
            {(loading || popularAnime.length > 0) && (
              <section className="space-y-3.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <Sparkles className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                    <h2 className="text-base sm:text-lg font-semibold text-white">Популярное аниме</h2>
                  </div>
                  <button
                    type="button"
                    onClick={() => onOpenCatalogQuery({ tab: 'ANIME', sort: 'popular' })}
                    className="text-xs font-medium text-slate-400 hover:text-[#F2B84B] inline-flex items-center gap-0.5 cursor-pointer"
                  >
                    <span>Все</span>
                    <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6 gap-3 sm:gap-4">
                  {loading
                    ? Array.from({ length: 5 }).map((_, i) => <MediaCardSkeleton key={i} />)
                    : popularAnime.slice(0, 10).map((item) => (
                        <MediaCard key={`pop-anime-${item.title_id}`} item={item} onSelect={onOpenTitle} />
                      ))}
                </div>
              </section>
            )}

            {/* SHELF 3: Донхуа (Китайская анимация) */}
            {(loading || donghuaShelf.length > 0) && (
              <section className="space-y-3.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <Sparkles className="w-4 h-4 text-indigo-400" aria-hidden="true" />
                    <h2 className="text-base sm:text-lg font-semibold text-white">
                      Донхуа (Китайская анимация)
                    </h2>
                  </div>
                  <button
                    type="button"
                    onClick={() => onOpenCatalogQuery({ tab: 'DONGHUA', sort: 'popular' })}
                    className="text-xs font-medium text-slate-400 hover:text-[#F2B84B] inline-flex items-center gap-0.5 cursor-pointer"
                  >
                    <span>Все</span>
                    <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6 gap-3 sm:gap-4">
                  {loading
                    ? Array.from({ length: 5 }).map((_, i) => <MediaCardSkeleton key={i} />)
                    : donghuaShelf.slice(0, 10).map((item) => (
                        <MediaCard key={`donghua-${item.title_id}`} item={item} onSelect={onOpenTitle} />
                      ))}
                </div>
              </section>
            )}

            {/* SHELF 4: Высокий рейтинг */}
            {(loading || topRatedAnime.length > 0) && (
              <section className="space-y-3.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <Award className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                    <h2 className="text-base sm:text-lg font-semibold text-white">Высокий рейтинг</h2>
                  </div>
                  <button
                    type="button"
                    onClick={() => onOpenCatalogQuery({ tab: 'ANIME', sort: 'rating' })}
                    className="text-xs font-medium text-slate-400 hover:text-[#F2B84B] inline-flex items-center gap-0.5 cursor-pointer"
                  >
                    <span>Все</span>
                    <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6 gap-3 sm:gap-4">
                  {loading
                    ? Array.from({ length: 5 }).map((_, i) => <MediaCardSkeleton key={i} />)
                    : topRatedAnime.slice(0, 10).map((item) => (
                        <MediaCard key={`top-anime-${item.title_id}`} item={item} onSelect={onOpenTitle} />
                      ))}
                </div>
              </section>
            )}

            {/* SHELF 5: Полнометражные аниме-фильмы */}
            {(loading || animeMovies.length > 0) && (
              <section className="space-y-3.5">
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-2">
                    <Film className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                    <h2 className="text-base sm:text-lg font-semibold text-white">
                      Полнометражные аниме-фильмы
                    </h2>
                  </div>
                  <button
                    type="button"
                    onClick={() => onOpenCatalogQuery({ tab: 'MOVIE', lang: 'ja', sort: 'popular' })}
                    className="text-xs font-medium text-slate-400 hover:text-[#F2B84B] inline-flex items-center gap-0.5 cursor-pointer"
                  >
                    <span>Все</span>
                    <ChevronRight className="w-3.5 h-3.5" />
                  </button>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 xl:grid-cols-5 2xl:grid-cols-6 gap-3 sm:gap-4">
                  {loading
                    ? Array.from({ length: 5 }).map((_, i) => <MediaCardSkeleton key={i} />)
                    : animeMovies.slice(0, 10).map((item) => (
                        <MediaCard key={`anime-mov-${item.title_id}`} item={item} onSelect={onOpenTitle} />
                      ))}
                </div>
              </section>
            )}
          </div>

          {/* RIGHT STICKY SIDEBAR: Расписание выхода */}
          <aside
            aria-label="Расписание выхода аниме и донхуа"
            className="hidden lg:flex flex-col w-[330px] xl:w-[350px] shrink-0 sticky top-[68px] bg-[#181C23] border border-white/[0.08] rounded-2xl overflow-hidden shadow-xl"
          >
            <div className="p-4 border-b border-white/[0.08] space-y-3 bg-[#151920]">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Calendar className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                  <h2 className="text-sm font-bold text-white">Расписание выхода</h2>
                </div>
                <span className="text-[11px] font-mono tabular-nums text-slate-400">
                  {WEEKDAYS_SHORT.find((d) => d.dow === selectedDow)?.full}
                </span>
              </div>

              {/* Day-of-week selector pills */}
              <div className="grid grid-cols-7 gap-1">
                {WEEKDAYS_SHORT.map((d) => {
                  const isSelected = selectedDow === d.dow;
                  const isToday = d.dow === todayDow;
                  const cnt = (scheduleByDay[d.dow] || []).length;
                  return (
                    <button
                      key={d.dow}
                      type="button"
                      onClick={() => setSelectedDow(d.dow)}
                      title={`${d.full}${cnt > 0 ? ` (${cnt})` : ''}`}
                      className={`py-1.5 rounded-lg flex flex-col items-center justify-center gap-0.5 text-[11px] font-medium transition-colors cursor-pointer ${
                        isSelected
                          ? 'bg-[#E8A838] text-[#0F1115] font-bold'
                          : isToday
                          ? 'bg-[#E8A838]/15 text-[#F2B84B] border border-[#E8A838]/40'
                          : 'bg-[#0F1115]/70 text-slate-300 hover:bg-white/[0.07] hover:text-white'
                      }`}
                    >
                      <span>{d.short}</span>
                      <span
                        className={`text-[9px] font-mono tabular-nums leading-none ${
                          isSelected ? 'text-[#0F1115]/80' : 'text-slate-500'
                        }`}
                      >
                        {cnt}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Schedule list for selected day */}
            <div className="p-3 max-h-[calc(100vh-215px)] overflow-y-auto space-y-2">
              {loading ? (
                Array.from({ length: 5 }).map((_, idx) => (
                  <div
                    key={idx}
                    className="h-16 rounded-xl bg-[#0F1115]/60 animate-pulse border border-white/[0.04]"
                  />
                ))
              ) : activeDayItems.length === 0 ? (
                <div className="py-10 px-4 text-center space-y-1.5">
                  <Clock className="w-5 h-5 text-slate-500 mx-auto" aria-hidden="true" />
                  <p className="text-xs font-medium text-slate-300">На этот день выходов нет</p>
                  <p className="text-[11px] text-slate-500">
                    Выберите другой день недели или загляните в онгоинги
                  </p>
                </div>
              ) : (
                activeDayItems.map((item) => {
                  const timeStr = extractAirTimeLabel(item.next_episode_at);
                  const epText =
                    item.latest_episode && item.latest_episode > 0
                      ? `Серия ${item.latest_episode}`
                      : item.episodes_count > 0
                      ? `${item.episodes_count} эп.`
                      : 'Онгоинг';

                  return (
                    <button
                      key={`sched-${selectedDow}-${item.title_id}`}
                      type="button"
                      onClick={() => onOpenTitle(item)}
                      className="group w-full p-2 rounded-xl bg-[#0F1115]/65 hover:bg-[#0F1115] border border-white/[0.05] hover:border-[#E8A838]/50 flex items-center gap-2.5 text-left transition-all cursor-pointer"
                    >
                      <PosterImage
                        src={item.poster_url}
                        alt={item.title}
                        className="w-11 h-16 rounded-lg shrink-0 border border-white/[0.06]"
                      />

                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex items-center justify-between gap-1.5">
                          <span
                            className={`text-[10px] font-semibold px-1.5 py-0.5 rounded ${
                              item.content_kind === 'DONGHUA'
                                ? 'bg-indigo-500/20 text-indigo-300'
                                : 'bg-white/[0.07] text-slate-300'
                            }`}
                          >
                            {KIND_LABELS[item.content_kind]}
                          </span>
                          {timeStr ? (
                            <span className="text-[11px] font-mono tabular-nums font-semibold text-[#F2B84B]">
                              {timeStr}
                            </span>
                          ) : (
                            item.rating > 0 && (
                              <span className="text-[10px] font-mono tabular-nums text-slate-400">
                                ★ {item.rating.toFixed(1)}
                              </span>
                            )
                          )}
                        </div>

                        <div className="text-xs font-semibold text-slate-100 group-hover:text-[#F2B84B] transition-colors line-clamp-2 leading-snug">
                          {item.title}
                        </div>

                        <div className="text-[11px] text-slate-400 truncate">{epText}</div>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </aside>
        </div>
      )}
    </div>
  );
}
