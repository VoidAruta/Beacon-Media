import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Calendar,
  CheckCircle2,
  Clock,
  HardDrive,
  Play,
  Radio,
  RefreshCw,
  Search,
  Server,
  SlidersHorizontal,
  Sparkles,
} from 'lucide-react';
import { api, KIND_LABELS, LIST_STATUS_LABELS } from '../lib/api';
import {
  buildCatalogUrl,
  defaultCatalogQuery,
  type CatalogQueryState,
  type CinemaSection,
  type YearRangePreset,
} from '../lib/router';
import type {
  CatalogMode,
  CinemaCalendarData,
  CinemaCatalogData,
  CinemaHomeData,
  TitleCard,
  TvCategoryInfo,
  TvChannelInfo,
  WebListStatus,
} from '../types';
import { PosterImage } from './PosterImage';
import { VideoPlayerModal } from './VideoPlayerModal';

const WORLD_TABS: Array<{ id: CinemaSection; label: string }> = [
  { id: 'HOME', label: 'Главная' },
  { id: 'MOVIE', label: 'Фильмы' },
  { id: 'SERIES', label: 'Сериалы' },
  { id: 'ANIME', label: 'Аниме' },
  { id: 'DONGHUA', label: 'Донхуа' },
  { id: 'DORAMA', label: 'Дорамы' },
  { id: 'TV', label: 'ТВ-каналы' },
  { id: 'CALENDAR', label: 'Календарь' },
  { id: 'LISTS', label: 'Мои списки' },
];

const USER_LIST_TABS: Array<{ id: Exclude<WebListStatus, 'NONE'>; label: string }> = [
  { id: 'WATCHING', label: 'Смотрю' },
  { id: 'PLANNED', label: 'В планах' },
  { id: 'COMPLETED', label: 'Просмотрено' },
  { id: 'ON_HOLD', label: 'Отложено' },
  { id: 'DROPPED', label: 'Брошено' },
];

const YEAR_RANGE_PRESETS: Array<{
  id: YearRangePreset;
  label: string;
  from?: number;
  to?: number;
}> = [
  { id: 'all', label: 'Все' },
  { id: '2020_2026', label: '2020–2026', from: 2020, to: 2026 },
  { id: '2010_2019', label: '2010–2019', from: 2010, to: 2019 },
  { id: 'before_2010', label: 'До 2010', to: 2009 },
];

const LANGUAGE_FILTER_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Все языки' },
  { value: 'ru', label: 'Русский' },
  { value: 'en', label: 'Английский' },
  { value: 'ja', label: 'Японский' },
  { value: 'ko', label: 'Корейский' },
  { value: 'eu', label: 'Европейские' },
];

function MediaPosterCard({ item, onSelect }: { item: TitleCard; onSelect: (card: TitleCard) => void }) {
  const hasTopBadges = Boolean(
    item.is_cached ||
      item.playable_status === 'verified' ||
      item.is_upcoming ||
      item.release_badge ||
      (item.sources && item.sources.length > 1),
  );
  return (
    <button
      type="button"
      onClick={() => onSelect(item)}
      className="group text-left flex flex-col focus:outline-none focus-visible:ring-2 focus-visible:ring-[#E8A838] rounded-xl cursor-pointer"
    >
      <div className="relative aspect-[2/3] w-full rounded-xl overflow-hidden bg-[#181C23] border border-white/[0.06]">
        <PosterImage
          src={item.poster_url}
          alt={item.title}
          className="w-full h-full transition-transform duration-200 group-hover:scale-[1.03]"
        />
        {hasTopBadges && (
          <div className="absolute top-2 left-2 right-2 flex flex-wrap items-center gap-1">
            {item.is_cached && (
              <span className="px-1.5 py-0.5 rounded-md bg-emerald-500/85 text-[#08120B] text-[10px] font-semibold inline-flex items-center gap-0.5">
                <HardDrive className="w-2.5 h-2.5" aria-hidden="true" />
                <span>Кэш</span>
              </span>
            )}
            {!item.is_cached && item.playable_status === 'verified' && (
              <span className="px-1.5 py-0.5 rounded-md bg-emerald-500/80 text-[#07150C] text-[10px] font-semibold inline-flex items-center gap-0.5">
                <CheckCircle2 className="w-2.5 h-2.5" aria-hidden="true" />
                <span>Доступно</span>
              </span>
            )}
            {item.is_upcoming && (
              <span className="px-1.5 py-0.5 rounded-md bg-amber-400/90 text-[#120E04] text-[10px] font-semibold inline-flex items-center gap-0.5">
                <Clock className="w-2.5 h-2.5" aria-hidden="true" />
                <span>Скоро</span>
              </span>
            )}
            {item.release_badge && (
              <span className="px-1.5 py-0.5 rounded-md bg-[#E8A838]/90 text-[#0F1115] text-[10px] font-semibold truncate max-w-[140px]">
                {item.release_badge}
              </span>
            )}
            {item.sources && item.sources.length > 1 && (
              <span className="px-1.5 py-0.5 rounded-md bg-black/70 backdrop-blur-sm border border-white/10 text-[10px] text-slate-200">
                {item.sources.length} ист.
              </span>
            )}
          </div>
        )}
        {item.progress_percent && item.progress_percent > 0 ? (
          <div className="absolute bottom-0 inset-x-0 h-1 bg-black/60">
            <div className="h-full bg-[#E8A838]" style={{ width: `${item.progress_percent}%` }} />
          </div>
        ) : null}
      </div>
      <div className="mt-2.5 space-y-0.5 min-w-0">
        <div className="text-sm font-semibold text-white group-hover:text-[#F2B84B] transition-colors truncate">
          {item.title}
        </div>
        <div className="text-xs text-slate-400 truncate">
          <span className="font-mono tabular-nums text-[#F2B84B]">★ {item.rating.toFixed(1)}</span>
          <span aria-hidden="true"> · </span>
          <span className="tabular-nums">{item.year}</span>
          {item.web_list_status !== 'NONE' && (
            <>
              <span aria-hidden="true"> · </span>
              <span className="text-slate-300">{LIST_STATUS_LABELS[item.web_list_status]}</span>
            </>
          )}
        </div>
      </div>
    </button>
  );
}

/**
 * Windowed responsive poster grid: renders only visible rows + 2-row overscan buffer
 * so DOM stays lightweight even across 10,000+ catalog cards.
 */
function VirtualizedPosterGrid({
  items,
  onSelect,
  hasMore,
  loadingMore,
  onLoadMore,
}: {
  items: TitleCard[];
  onSelect: (card: TitleCard) => void;
  hasMore: boolean;
  loadingMore: boolean;
  onLoadMore: () => void;
}) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const [cols, setCols] = useState<number>(6);
  const [rowHeight, setRowHeight] = useState<number>(330);
  const [visibleRange, setVisibleRange] = useState<{ startRow: number; endRow: number }>({
    startRow: 0,
    endRow: 8,
  });

  const gapPx = 16;

  // Measure grid width & derive exact responsive column count + row height
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const computeLayout = () => {
      const width = el.clientWidth || window.innerWidth;
      let nextCols = 2;
      if (width >= 1024) nextCols = 6;
      else if (width >= 768) nextCols = 4;
      else if (width >= 640) nextCols = 3;
      const cardW = (width - gapPx * (nextCols - 1)) / nextCols;
      const posterH = cardW * 1.5;
      const nextRowH = Math.max(210, Math.round(posterH + 54 + gapPx));
      setCols(nextCols);
      setRowHeight(nextRowH);
    };

    computeLayout();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', computeLayout);
      return () => window.removeEventListener('resize', computeLayout);
    }
    const ro = new ResizeObserver(computeLayout);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const totalRows = Math.ceil(items.length / cols);

  // Track window scroll to render visible rows + 2-row buffer above/below
  useEffect(() => {
    let rafId: number | null = null;
    const recalc = () => {
      rafId = null;
      const el = containerRef.current;
      if (!el) return;
      const rect = el.getBoundingClientRect();
      const viewportH = window.innerHeight || 900;
      const scrollPastTop = Math.max(0, -rect.top);
      const firstRow = Math.floor(scrollPastTop / rowHeight);
      const visibleRowCount = Math.ceil(viewportH / rowHeight) + 1;
      const startRow = Math.max(0, firstRow - 2);
      const endRow = Math.min(totalRows, firstRow + visibleRowCount + 2);
      setVisibleRange((prev) =>
        prev.startRow === startRow && prev.endRow === endRow ? prev : { startRow, endRow },
      );
    };
    const onScrollOrResize = () => {
      if (rafId === null) {
        rafId = window.requestAnimationFrame(recalc);
      }
    };
    recalc();
    window.addEventListener('scroll', onScrollOrResize, { passive: true });
    window.addEventListener('resize', onScrollOrResize, { passive: true });
    return () => {
      if (rafId !== null) window.cancelAnimationFrame(rafId);
      window.removeEventListener('scroll', onScrollOrResize);
      window.removeEventListener('resize', onScrollOrResize);
    };
  }, [rowHeight, totalRows]);

  // Infinite scroll sentinel
  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel || !hasMore || loadingMore || typeof IntersectionObserver === 'undefined') return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          onLoadMore();
        }
      },
      { rootMargin: '420px' },
    );
    io.observe(sentinel);
    return () => io.disconnect();
  }, [hasMore, loadingMore, onLoadMore]);

  const startIdx = visibleRange.startRow * cols;
  const endIdx = Math.min(items.length, visibleRange.endRow * cols);
  const visibleItems = items.slice(startIdx, endIdx);
  const topSpacer = visibleRange.startRow * rowHeight;
  const bottomSpacer = Math.max(0, (totalRows - visibleRange.endRow) * rowHeight);

  return (
    <div ref={containerRef} className="w-full">
      {topSpacer > 0 && <div style={{ height: `${topSpacer}px` }} aria-hidden="true" />}
      <div
        className="grid gap-4"
        style={{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }}
      >
        {visibleItems.map((item) => (
          <MediaPosterCard key={item.title_id} item={item} onSelect={onSelect} />
        ))}
      </div>
      {bottomSpacer > 0 && <div style={{ height: `${bottomSpacer}px` }} aria-hidden="true" />}
      <div ref={sentinelRef} className="h-2" aria-hidden="true" />
    </div>
  );
}

function EmptyCatalogState({ onOpenSources }: { onOpenSources?: () => void }) {
  return (
    <div className="py-12 px-6 bg-[#181C23] border border-white/[0.08] rounded-2xl text-center space-y-4">
      <div className="space-y-1.5">
        <p className="text-sm sm:text-base font-medium text-slate-200">
          Раздел пока пуст — добавьте источник или воспользуйтесь поиском
        </p>
        <p className="text-xs text-slate-400">
          Подключите Stremio-аддон, AniLiberty/Lampac или синхронизируйте метаданные TMDB / Shikimori.
        </p>
      </div>
      {onOpenSources && (
        <button
          type="button"
          onClick={onOpenSources}
          className="h-10 px-4 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold inline-flex items-center gap-2 transition-colors cursor-pointer"
        >
          <Server className="w-4 h-4" aria-hidden="true" />
          <span>Источники и логи</span>
        </button>
      )}
    </div>
  );
}

export function CinemaView({
  profileId,
  catalogMode: controlledCatalogMode,
  onCatalogModeChange,
  initialQuery,
  isActive = true,
  onOpenSources,
  onOpenTitle,
  refreshToken = 0,
}: {
  profileId: string;
  catalogMode?: CatalogMode;
  onCatalogModeChange?: (mode: CatalogMode) => void;
  initialQuery?: CatalogQueryState;
  isActive?: boolean;
  onOpenSources?: () => void;
  onOpenTitle: (card: TitleCard) => void;
  refreshToken?: number;
}) {
  const initQ = initialQuery || defaultCatalogQuery();
  const [section, setSection] = useState<CinemaSection>(initQ.tab);
  const [searchQuery, setSearchQuery] = useState(initQ.q);
  const [statusFilter, setStatusFilter] = useState<string>('');
  const [yearFilter, setYearFilter] = useState<string>(initQ.year);
  const [yearRange, setYearRange] = useState<YearRangePreset>(initQ.yearRange);
  const [tagFilter, setTagFilter] = useState<string>('');
  const [sortOrder, setSortOrder] = useState<'new' | 'popular' | 'rating'>(initQ.sort);
  const [activeListTab, setActiveListTab] = useState<Exclude<WebListStatus, 'NONE'>>(initQ.listStatus);
  const [langFilter, setLangFilter] = useState<string>(initQ.lang || '');
  const [localCatalogMode, setLocalCatalogMode] = useState<CatalogMode>(
    initQ.catalogMode || (initQ.playableOnly === false ? 'all' : 'smart'),
  );
  const catalogMode: CatalogMode =
    controlledCatalogMode ?? (initQ.catalogMode || localCatalogMode);
  const [playableOnly, setPlayableOnly] = useState<boolean>(
    initQ.playableOnly ?? catalogMode !== 'all',
  );
  const [upcomingOnly, setUpcomingOnly] = useState<boolean>(initQ.upcomingOnly ?? false);

  const handleCatalogModeSelect = useCallback(
    (nextMode: CatalogMode) => {
      setLocalCatalogMode(nextMode);
      setUpcomingOnly(false);
      setPlayableOnly(nextMode !== 'all');
      onCatalogModeChange?.(nextMode);
    },
    [onCatalogModeChange],
  );

  const [homeData, setHomeData] = useState<CinemaHomeData | null>(null);
  const [catalogData, setCatalogData] = useState<CinemaCatalogData | null>(null);
  const [pendingRemoteItems, setPendingRemoteItems] = useState<TitleCard[]>([]);
  const [backgroundRefreshing, setBackgroundRefreshing] = useState(false);
  const [calendarData, setCalendarData] = useState<CinemaCalendarData | null>(null);
  const [tvChannels, setTvChannels] = useState<TvChannelInfo[]>([]);
  const [tvCategories, setTvCategories] = useState<TvCategoryInfo[]>([]);
  const [selectedTvCat, setSelectedTvCat] = useState<string>('ALL');
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [catalogPage, setCatalogPage] = useState(1);
  const [refreshingNewEps, setRefreshingNewEps] = useState(false);

  const [livePlay, setLivePlay] = useState<TvChannelInfo | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const skipNextUrlSyncRef = useRef<boolean>(false);
  const probedIdsRef = useRef<Set<string>>(new Set());

  // Sync URL query params on browser Back/Forward when initialQuery changes
  useEffect(() => {
    if (!initialQuery) return;
    skipNextUrlSyncRef.current = true;
    setSection(initialQuery.tab);
    setSearchQuery(initialQuery.q);
    setYearRange(initialQuery.yearRange);
    setYearFilter(initialQuery.year);
    setSortOrder(initialQuery.sort);
    setActiveListTab(initialQuery.listStatus);
    setLangFilter(initialQuery.lang || '');
    if (initialQuery.catalogMode) {
      setLocalCatalogMode(initialQuery.catalogMode);
    }
    setPlayableOnly(initialQuery.playableOnly ?? true);
    setUpcomingOnly(initialQuery.upcomingOnly ?? false);
  }, [
    initialQuery?.tab,
    initialQuery?.q,
    initialQuery?.yearRange,
    initialQuery?.year,
    initialQuery?.sort,
    initialQuery?.listStatus,
    initialQuery?.lang,
    initialQuery?.catalogMode,
    initialQuery?.playableOnly,
    initialQuery?.upcomingOnly,
  ]);

  // Keep URL query parameters synchronized with storefront filters so F5 never resets state
  useEffect(() => {
    if (!isActive || typeof window === 'undefined') return;
    if (skipNextUrlSyncRef.current) {
      skipNextUrlSyncRef.current = false;
      return;
    }
    const nextUrl = buildCatalogUrl({
      tab: section,
      yearRange,
      year: yearFilter,
      q: searchQuery,
      sort: sortOrder,
      listStatus: activeListTab,
      lang: langFilter,
      playableOnly,
      upcomingOnly,
      catalogMode,
    });
    const currentUrl = `${window.location.pathname}${window.location.search}`;
    if (currentUrl !== nextUrl && window.location.pathname === '/') {
      window.history.replaceState(window.history.state, '', nextUrl);
    }
  }, [
    isActive,
    section,
    yearRange,
    yearFilter,
    searchQuery,
    sortOrder,
    activeListTab,
    langFilter,
    playableOnly,
    upcomingOnly,
    catalogMode,
  ]);

  const isSearching = searchQuery.trim().length > 0;
  const effectiveSection: CinemaSection = isSearching && section === 'HOME' ? 'MOVIE' : section;
  const activePreset = useMemo(
    () => YEAR_RANGE_PRESETS.find((p) => p.id === yearRange) || YEAR_RANGE_PRESETS[0],
    [yearRange],
  );

  const filterSearchItemsByYear = useCallback(
    (items: TitleCard[]) => {
      let filtered = items;
      if (yearFilter) {
        filtered = filtered.filter((x) => String(x.year) === yearFilter);
      } else {
        if (activePreset.from !== undefined) {
          filtered = filtered.filter((x) => x.year >= activePreset.from!);
        }
        if (activePreset.to !== undefined) {
          filtered = filtered.filter((x) => x.year <= activePreset.to!);
        }
      }
      return filtered;
    },
    [yearFilter, activePreset.from, activePreset.to],
  );

  const applyPendingRemoteItems = useCallback(() => {
    setCatalogData((prev) => {
      if (!prev || pendingRemoteItems.length === 0) return prev;
      const seen = new Set(prev.items.map((x) => x.title_id));
      const fresh = pendingRemoteItems.filter((x) => !seen.has(x.title_id));
      if (fresh.length === 0) return prev;
      return {
        ...prev,
        items: [...fresh, ...prev.items],
        total: Math.max(prev.total, prev.items.length + fresh.length),
      };
    });
    setPendingRemoteItems([]);
  }, [pendingRemoteItems]);

  const loadData = useCallback(async () => {
    if (abortRef.current) {
      abortRef.current.abort();
    }
    const controller = new AbortController();
    abortRef.current = controller;

    setLoading(true);
    setBackgroundRefreshing(false);
    setPendingRemoteItems([]);
    setCatalogPage(1);
    try {
      if (isSearching && searchQuery.trim().length >= 2) {
        const targetKind =
          section === 'MOVIE' ||
          section === 'SERIES' ||
          section === 'ANIME' ||
          section === 'DONGHUA' ||
          section === 'DORAMA'
            ? section
            : 'ALL';
        const baseSearchParams = {
          q: searchQuery.trim(),
          kind: targetKind,
          limit: 48,
          profile_id: profileId,
          lang: langFilter || undefined,
          playable_only: upcomingOnly ? false : playableOnly,
          upcoming_only: upcomingOnly,
          catalog_mode: upcomingOnly ? undefined : catalogMode,
        };

        // Phase 1: Instant local SQLite FTS search (0 external network wait)
        let localItems: TitleCard[] = [];
        try {
          const localRes = await api.searchCinema(
            { ...baseSearchParams, source: 'local' },
            { signal: controller.signal },
          );
          if (controller.signal.aborted) return;
          localItems = filterSearchItemsByYear(localRes.items);
          setCatalogData({
            profile_id: localRes.profile_id,
            source: 'local',
            page: 1,
            has_more: false,
            total: localItems.length,
            items: localItems,
            available_years: Array.from(new Set(localRes.items.map((x) => x.year))).sort((a, b) => b - a),
            available_tags: [],
            provider_statuses: localRes.provider_statuses,
          });
          if (localItems.length > 0 && abortRef.current === controller) {
            setLoading(false);
          }
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
        }

        // Phase 2: Silent background remote search & merge
        if (controller.signal.aborted) return;
        setBackgroundRefreshing(true);
        try {
          const remoteRes = await api.searchCinema(
            { ...baseSearchParams, source: 'remote' },
            { signal: controller.signal },
          );
          if (controller.signal.aborted) return;
          const remoteItems = filterSearchItemsByYear(remoteRes.items);
          const localIds = new Set(localItems.map((x) => x.title_id));
          const novel = remoteItems.filter((x) => !localIds.has(x.title_id));

          if (localItems.length === 0 || window.scrollY < 160) {
            const merged = [...localItems, ...novel];
            setCatalogData({
              profile_id: remoteRes.profile_id,
              source: 'hybrid',
              page: 1,
              has_more: false,
              total: merged.length,
              items: merged,
              available_years: Array.from(new Set(merged.map((x) => x.year))).sort((a, b) => b - a),
              available_tags: [],
              provider_statuses: remoteRes.provider_statuses,
            });
          } else if (novel.length > 0) {
            setPendingRemoteItems(novel);
          }
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
        } finally {
          if (abortRef.current === controller) {
            setBackgroundRefreshing(false);
          }
        }
        return;
      }

      if (section === 'HOME') {
        const h = await api.getCinemaHome(profileId, catalogMode);
        if (!controller.signal.aborted) setHomeData(h);
      } else if (section === 'CALENDAR') {
        const cal = await api.getCinemaCalendar(profileId);
        if (!controller.signal.aborted) setCalendarData(cal);
      } else if (section === 'TV') {
        const tv = await api.getTvChannels();
        if (!controller.signal.aborted) {
          setTvChannels(tv.channels.filter((c) => c.enabled));
          setTvCategories(tv.categories);
        }
      } else if (section === 'LISTS') {
        const [h, cat] = await Promise.all([
          api.getCinemaHome(profileId, catalogMode),
          api.getCinemaCatalog(
            { profile_id: profileId, list_status: activeListTab, sort: sortOrder, page: 1, limit: 36 },
            { signal: controller.signal },
          ),
        ]);
        if (!controller.signal.aborted) {
          setHomeData(h);
          setCatalogData(cat);
        }
      } else {
        const baseCatalogParams = {
          profile_id: profileId,
          kind: section,
          status: statusFilter || undefined,
          year: yearFilter || undefined,
          year_from: yearFilter ? undefined : activePreset.from,
          year_to: yearFilter ? undefined : activePreset.to,
          tag: tagFilter || undefined,
          lang: langFilter || undefined,
          playable_only: upcomingOnly ? false : playableOnly,
          upcoming_only: upcomingOnly,
          catalog_mode: upcomingOnly ? undefined : catalogMode,
          sort: sortOrder,
          page: 1,
          limit: 36,
        };

        // Phase 1: Instant local SQLite catalog paint (Stale-While-Revalidate)
        let localCat: CinemaCatalogData | null = null;
        try {
          localCat = await api.getCinemaCatalog(
            { ...baseCatalogParams, source: 'local' },
            { signal: controller.signal },
          );
          if (controller.signal.aborted) return;
          setCatalogData(localCat);
          if (localCat.items.length > 0 && abortRef.current === controller) {
            setLoading(false);
          }
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
        }

        // Phase 2: Silent background remote fetch without blocking or jumping scroll
        if (controller.signal.aborted) return;
        setBackgroundRefreshing(true);
        try {
          const remoteCat = await api.getCinemaCatalog(
            { ...baseCatalogParams, source: 'remote' },
            { signal: controller.signal },
          );
          if (controller.signal.aborted) return;
          const prevItems = localCat?.items || [];
          const seenIds = new Set(prevItems.map((x) => x.title_id));
          const novel = remoteCat.items.filter((x) => !seenIds.has(x.title_id));

          if (prevItems.length === 0) {
            setCatalogData(remoteCat);
          } else if (novel.length > 0) {
            if (window.scrollY < 160) {
              setCatalogData((prev) => {
                if (!prev) return remoteCat;
                const currSeen = new Set(prev.items.map((x) => x.title_id));
                const fresh = novel.filter((x) => !currSeen.has(x.title_id));
                return {
                  ...prev,
                  has_more: Boolean(prev.has_more || remoteCat.has_more),
                  total: Math.max(prev.total, prev.items.length + fresh.length),
                  available_years: Array.from(
                    new Set([...(prev.available_years || []), ...(remoteCat.available_years || [])]),
                  ).sort((a, b) => b - a),
                  items: [...prev.items, ...fresh],
                };
              });
            } else {
              setPendingRemoteItems(novel);
            }
          }
        } catch (err) {
          if (err instanceof DOMException && err.name === 'AbortError') return;
        } finally {
          if (abortRef.current === controller) {
            setBackgroundRefreshing(false);
          }
        }
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return;
    } finally {
      if (abortRef.current === controller) {
        setLoading(false);
      }
    }
  }, [
    profileId,
    section,
    isSearching,
    searchQuery,
    statusFilter,
    yearFilter,
    activePreset.from,
    activePreset.to,
    tagFilter,
    langFilter,
    playableOnly,
    upcomingOnly,
    catalogMode,
    sortOrder,
    activeListTab,
    filterSearchItemsByYear,
  ]);

  const handleLoadMore = useCallback(async () => {
    if (!catalogData || !catalogData.has_more || loadingMore || isSearching) return;
    const nextPage = catalogPage + 1;
    setLoadingMore(true);
    try {
      const more = await api.getCinemaCatalog({
        profile_id: profileId,
        kind: section === 'LISTS' ? 'ALL' : section,
        list_status: section === 'LISTS' ? activeListTab : undefined,
        status: statusFilter || undefined,
        year: yearFilter || undefined,
        year_from: yearFilter ? undefined : activePreset.from,
        year_to: yearFilter ? undefined : activePreset.to,
        tag: tagFilter || undefined,
        lang: langFilter || undefined,
        playable_only: upcomingOnly ? false : playableOnly,
        upcoming_only: upcomingOnly,
        catalog_mode: upcomingOnly ? undefined : catalogMode,
        sort: sortOrder,
        source: 'hybrid',
        page: nextPage,
        limit: 36,
      });
      setCatalogData((prev) => {
        if (!prev) return more;
        const seen = new Set(prev.items.map((x) => x.title_id));
        const appended = more.items.filter((x) => !seen.has(x.title_id));
        return {
          ...more,
          items: [...prev.items, ...appended],
        };
      });
      setCatalogPage(nextPage);
    } finally {
      setLoadingMore(false);
    }
  }, [
    profileId,
    catalogData,
    loadingMore,
    isSearching,
    catalogPage,
    section,
    activeListTab,
    statusFilter,
    yearFilter,
    activePreset.from,
    activePreset.to,
    tagFilter,
    langFilter,
    playableOnly,
    upcomingOnly,
    catalogMode,
    sortOrder,
  ]);

  useEffect(() => {
    const t = window.setTimeout(() => {
      void loadData();
    }, isSearching ? 160 : 0);
    return () => {
      window.clearTimeout(t);
      if (abortRef.current) abortRef.current.abort();
    };
  }, [loadData, isSearching, refreshToken]);

  // Silent background availability probing for visible unknown cards (enabled in 'smart' mode)
  useEffect(() => {
    if (!catalogData || catalogData.items.length === 0 || upcomingOnly || catalogMode !== 'smart') return;
    const unknownIds = catalogData.items
      .slice(0, 24)
      .filter(
        (it) =>
          it.is_materialized !== false &&
          (!it.playable_status || it.playable_status === 'unknown') &&
          !probedIdsRef.current.has(it.title_id),
      )
      .map((it) => it.title_id);
    if (unknownIds.length === 0) return;

    unknownIds.forEach((id) => probedIdsRef.current.add(id));
    let active = true;
    const t = window.setTimeout(() => {
      api
        .probePlayableTitles(unknownIds)
        .then((res) => {
          if (!active || !res.statuses) return;
          const statusEntries = Object.entries(res.statuses);
          if (statusEntries.length === 0) return;
          setCatalogData((prev) => {
            if (!prev) return prev;
            let changed = false;
            const nextItems = prev.items
              .map((it) => {
                const st = res.statuses[it.title_id];
                if (st && st !== it.playable_status) {
                  changed = true;
                  return { ...it, playable_status: st };
                }
                return it;
              })
              .filter((it) => !(playableOnly && it.playable_status === 'unavailable'));
            return changed ? { ...prev, items: nextItems } : prev;
          });
        })
        .catch(() => {
          // non-blocking availability probe
        });
    }, 350);
    return () => {
      active = false;
      window.clearTimeout(t);
    };
  }, [catalogData?.items, playableOnly, upcomingOnly]);

  const todayDow = useMemo(() => {
    const js = new Date().getDay();
    return js === 0 ? 7 : js;
  }, []);

  const filteredTvChannels = useMemo(
    () =>
      selectedTvCat === 'ALL'
        ? tvChannels
        : tvChannels.filter((c) => c.category_id === selectedTvCat),
    [tvChannels, selectedTvCat],
  );

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 py-5 space-y-6">
      {/* Worlds Navigation + Live Search Bar */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 border-b border-white/[0.08] pb-4">
        <nav
          aria-label="Миры кинотеатра"
          className="flex items-center gap-1 overflow-x-auto no-scrollbar -mx-1 px-1"
        >
          {WORLD_TABS.map((t) => {
            const active = !isSearching && section === t.id;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => {
                  setSearchQuery('');
                  setSection(t.id);
                }}
                className={`h-9 px-3 rounded-lg text-sm font-medium whitespace-nowrap shrink-0 transition-colors cursor-pointer ${
                  active
                    ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                    : 'text-slate-300 hover:text-white hover:bg-white/[0.06]'
                }`}
              >
                {t.label}
              </button>
            );
          })}
        </nav>

        <div className="relative w-full lg:w-72 shrink-0">
          <Search
            className="w-4 h-4 text-slate-400 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none"
            aria-hidden="true"
          />
          <input
            type="search"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Кириллица, оригинал, ромадзи..."
            aria-label="Поиск по каталогу кинотеатра"
            className="w-full h-10 pl-10 pr-3.5 rounded-xl bg-[#181C23] border border-white/10 text-sm text-white placeholder:text-slate-500 focus:outline-none focus:border-[#E8A838]"
          />
        </div>
      </div>

      {/* HOME SECTION */}
      {!isSearching && section === 'HOME' && homeData && (
        <div className="space-y-9">
          {/* Quick 3-mode Storefront Switcher on Home */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div
              role="group"
              aria-label="Режим строгости витрины"
              className="inline-flex items-center p-1 rounded-xl bg-[#181C23] border border-white/[0.08]"
            >
              {(
                [
                  { id: 'playable_only', label: 'Только с видео' },
                  { id: 'smart', label: 'Умная витрина' },
                  { id: 'all', label: 'Весь каталог / Анонсы' },
                ] as Array<{ id: CatalogMode; label: string }>
              ).map((m) => {
                const active = catalogMode === m.id;
                return (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => handleCatalogModeSelect(m.id)}
                    className={`h-7 px-3 rounded-lg text-xs font-medium whitespace-nowrap cursor-pointer transition-colors ${
                      active
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'text-slate-300 hover:text-white'
                    }`}
                  >
                    {m.label}
                  </button>
                );
              })}
            </div>
            <span className="text-[11px] text-slate-400">
              {catalogMode === 'playable_only'
                ? 'Показаны только карточки с готовым видеопотоком или кэшем'
                : catalogMode === 'smart'
                  ? 'Скрыты невышедшие релизы и недоступное видео'
                  : 'Полный каталог, включая будущие анонсы'}
            </span>
          </div>

          {!homeData.spotlight &&
            (homeData.ready_releases?.length || 0) === 0 &&
            homeData.continue_watching.length === 0 &&
            homeData.worlds.length === 0 && (
              <EmptyCatalogState onOpenSources={onOpenSources} />
            )}

          {/* Featured Hero Spotlight */}
          {homeData.spotlight && (
            <section className="relative rounded-2xl overflow-hidden bg-[#181C23] border border-white/[0.08] min-h-[280px] sm:min-h-[340px] flex items-end justify-between gap-8">
              <PosterImage
                src={homeData.spotlight.backdrop_url || homeData.spotlight.poster_url}
                alt=""
                className="absolute inset-0 w-full h-full object-cover scale-110 blur-md opacity-45"
              />
              <div className="absolute inset-0 bg-gradient-to-r from-[#0F1115] via-[#0F1115]/80 to-[#0F1115]/35" />
              <div className="relative p-6 sm:p-8 max-w-2xl space-y-3">
                <div className="text-xs text-slate-300">
                  <span>{KIND_LABELS[homeData.spotlight.content_kind]}</span>
                  <span aria-hidden="true"> · </span>
                  <span className="tabular-nums">{homeData.spotlight.year}</span>
                  <span aria-hidden="true"> · </span>
                  <span className="font-mono tabular-nums text-[#F2B84B] font-semibold">
                    ★ {homeData.spotlight.rating.toFixed(1)}
                  </span>
                </div>
                <h1 className="text-2xl sm:text-4xl font-bold text-white tracking-tight text-balance">
                  {homeData.spotlight.title}
                </h1>
                <p className="text-sm text-slate-300 line-clamp-2 max-w-xl">
                  {homeData.spotlight.short_tagline}
                </p>
                <div className="pt-2">
                  <button
                    type="button"
                    onClick={() => onOpenTitle(homeData.spotlight!)}
                    className="h-11 px-6 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] font-semibold text-sm inline-flex items-center gap-2 transition-colors cursor-pointer"
                  >
                    <Play className="w-4 h-4 fill-current" aria-hidden="true" />
                    <span>Открыть и смотреть</span>
                  </button>
                </div>
              </div>
              <div className="relative hidden md:block p-6 sm:p-8 shrink-0">
                <PosterImage
                  src={homeData.spotlight.poster_url}
                  alt={homeData.spotlight.title}
                  className="w-40 h-60 rounded-xl border border-white/15 shadow-2xl"
                />
              </div>
            </section>
          )}

          {/* Video-First Shelf ("Новинки в доступе прямо сейчас") */}
          {homeData.ready_releases && homeData.ready_releases.length > 0 && (
            <section className="space-y-3.5">
              <div className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <CheckCircle2 className="w-4 h-4 text-emerald-400" aria-hidden="true" />
                  <h2 className="text-lg font-semibold text-white">Новинки в доступе прямо сейчас</h2>
                </div>
                <span className="text-xs text-slate-400">Готовый поток, кэш или живые торренты</span>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-4">
                {homeData.ready_releases.map((item) => (
                  <MediaPosterCard key={`ready-${item.title_id}`} item={item} onSelect={onOpenTitle} />
                ))}
              </div>
            </section>
          )}

          {/* New Episodes Shelf ("Вышла новая серия") */}
          {(homeData.new_episodes?.length > 0 || homeData.continue_watching.length > 0) && (
            <section className="space-y-3.5">
              <div className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <Sparkles className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                  <h2 className="text-lg font-semibold text-white">Вышла новая серия</h2>
                </div>
                <button
                  type="button"
                  disabled={refreshingNewEps}
                  onClick={async () => {
                    setRefreshingNewEps(true);
                    try {
                      await api.refreshNewEpisodes();
                      await loadData();
                    } finally {
                      setRefreshingNewEps(false);
                    }
                  }}
                  className="text-xs text-slate-400 hover:text-[#F2B84B] inline-flex items-center gap-1 cursor-pointer"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${refreshingNewEps ? 'animate-spin' : ''}`} />
                  <span>Проверить обновления</span>
                </button>
              </div>
              {homeData.new_episodes && homeData.new_episodes.length > 0 ? (
                <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-4">
                  {homeData.new_episodes.map((item) => (
                    <MediaPosterCard key={item.title_id} item={item} onSelect={onOpenTitle} />
                  ))}
                </div>
              ) : (
                <p className="text-xs text-slate-400">
                  Новых серий для сериалов из списка «Смотрю сейчас» пока не обнаружено.
                </p>
              )}
            </section>
          )}

          {/* Continue Watching */}
          {homeData.continue_watching.length > 0 && (
            <section className="space-y-3.5">
              <h2 className="text-lg font-semibold text-white">Продолжить просмотр</h2>
              <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-4">
                {homeData.continue_watching.map((item) => (
                  <MediaPosterCard key={item.title_id} item={item} onSelect={onOpenTitle} />
                ))}
              </div>
            </section>
          )}

          {/* World Shelves */}
          {homeData.worlds.map((world) => (
            <section key={world.kind} className="space-y-3.5">
              <div className="flex items-center justify-between gap-4">
                <h2 className="text-lg font-semibold text-white">{world.title}</h2>
                <button
                  type="button"
                  onClick={() => setSection(world.kind)}
                  className="text-xs font-medium text-slate-400 hover:text-[#F2B84B] cursor-pointer"
                >
                  Смотреть все
                </button>
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 gap-4">
                {world.items.map((item) => (
                  <MediaPosterCard key={item.title_id} item={item} onSelect={onOpenTitle} />
                ))}
              </div>
            </section>
          ))}
        </div>
      )}

      {/* CALENDAR SECTION */}
      {!isSearching && section === 'CALENDAR' && calendarData && (
        <div className="space-y-8">
          {calendarData.new_episodes.length === 0 &&
          calendarData.days.every((d) => d.items.length === 0) &&
          calendarData.unscheduled.length === 0 ? (
            <EmptyCatalogState onOpenSources={onOpenSources} />
          ) : (
            <>
              <section className="space-y-3.5">
                <div className="flex items-center gap-2">
                  <Calendar className="w-5 h-5 text-[#E8A838]" aria-hidden="true" />
                  <h1 className="text-xl font-bold text-white">Вышли новые серии</h1>
                </div>
                {calendarData.new_episodes.length === 0 ? (
                  <p className="text-sm text-slate-400">Новых серий онгоингов пока нет.</p>
                ) : (
                  <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
                    {calendarData.new_episodes.map((item) => (
                      <button
                        key={item.title_id}
                        type="button"
                        onClick={() => onOpenTitle(item)}
                        className="bg-[#181C23] border border-white/[0.08] hover:border-[#E8A838]/50 rounded-xl p-3 flex items-center gap-3.5 text-left transition-colors cursor-pointer"
                      >
                        <PosterImage
                          src={item.poster_url}
                          alt={item.title}
                          className="w-14 h-20 rounded-lg shrink-0"
                        />
                        <div className="min-w-0 flex-1">
                          <div className="text-sm font-semibold text-white truncate">{item.title}</div>
                          <div className="text-xs text-slate-400 mt-0.5">
                            {KIND_LABELS[item.content_kind]} · С{item.latest_season} Э{item.latest_episode}
                          </div>
                          {item.is_unseen_new && (
                            <div className="text-xs font-medium text-[#F2B84B] mt-1">Новая серия</div>
                          )}
                        </div>
                      </button>
                    ))}
                  </div>
                )}
              </section>

              <section className="space-y-3.5">
                <h2 className="text-lg font-semibold text-white">Расписание онгоингов по дням недели</h2>
                <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4">
                  {calendarData.days.map((day) => {
                    const isToday = day.day_of_week === todayDow;
                    return (
                      <div
                        key={day.day_of_week}
                        className={`bg-[#181C23] border rounded-2xl p-4 space-y-3 ${
                          isToday ? 'border-[#E8A838]/60' : 'border-white/[0.08]'
                        }`}
                      >
                        <div className="flex items-center justify-between">
                          <h3 className="text-sm font-semibold text-white">{day.label}</h3>
                          {isToday && <span className="text-xs font-medium text-[#F2B84B]">Сегодня</span>}
                        </div>
                        {day.items.length === 0 ? (
                          <p className="text-xs text-slate-500">Выходов нет</p>
                        ) : (
                          <div className="space-y-2.5">
                            {day.items.map((item) => (
                              <button
                                key={item.title_id}
                                type="button"
                                onClick={() => onOpenTitle(item)}
                                className="w-full flex items-center gap-2.5 text-left hover:bg-white/[0.04] p-1.5 -mx-1.5 rounded-lg cursor-pointer"
                              >
                                <PosterImage
                                  src={item.poster_url}
                                  alt={item.title}
                                  className="w-10 h-14 rounded-md shrink-0"
                                />
                                <div className="min-w-0">
                                  <div className="text-xs font-medium text-white truncate">
                                    {item.title}
                                  </div>
                                  <div className="text-[11px] text-slate-400">
                                    {KIND_LABELS[item.content_kind]} · ★ {item.rating.toFixed(1)}
                                  </div>
                                </div>
                              </button>
                            ))}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </section>
            </>
          )}
        </div>
      )}

      {/* TV CHANNELS SECTION */}
      {!isSearching && section === 'TV' && (
        <section className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h1 className="text-xl font-bold text-white">ТВ-каналы</h1>
            <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar">
              <button
                type="button"
                onClick={() => setSelectedTvCat('ALL')}
                className={`h-9 px-3 rounded-lg text-xs font-medium whitespace-nowrap cursor-pointer ${
                  selectedTvCat === 'ALL'
                    ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                    : 'bg-[#181C23] text-slate-300 hover:text-white'
                }`}
              >
                Все каналы
              </button>
              {tvCategories.map((c) => (
                <button
                  key={c.category_id}
                  type="button"
                  onClick={() => setSelectedTvCat(c.category_id)}
                  className={`h-9 px-3 rounded-lg text-xs font-medium whitespace-nowrap cursor-pointer ${
                    selectedTvCat === c.category_id
                      ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                      : 'bg-[#181C23] text-slate-300 hover:text-white'
                  }`}
                >
                  {c.label}
                </button>
              ))}
            </div>
          </div>

          {filteredTvChannels.length === 0 ? (
            <EmptyCatalogState onOpenSources={onOpenSources} />
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3.5">
              {filteredTvChannels.map((ch) => (
                <button
                  key={ch.channel_id}
                  type="button"
                  onClick={() => setLivePlay(ch)}
                  className="bg-[#181C23] border border-white/[0.08] hover:border-[#E8A838]/50 rounded-xl p-4 flex items-center gap-3.5 text-left transition-colors cursor-pointer"
                >
                  <div className="w-12 h-12 rounded-xl bg-[#0F1115] flex items-center justify-center shrink-0 overflow-hidden">
                    {ch.logo_url ? (
                      <img
                        src={ch.logo_url}
                        alt={ch.name}
                        loading="lazy"
                        decoding="async"
                        referrerPolicy="no-referrer"
                        className="w-full h-full object-cover"
                      />
                    ) : (
                      <Radio className="w-5 h-5 text-[#E8A838]" aria-hidden="true" />
                    )}
                  </div>
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-semibold text-white truncate">
                      <span className="font-mono tabular-nums text-slate-400 mr-2">{ch.number}</span>
                      {ch.name}
                    </div>
                    <div className="text-xs text-slate-400 mt-0.5 truncate">
                      {ch.current_program || ch.category_label}
                    </div>
                  </div>
                  <Play className="w-4 h-4 text-[#E8A838] shrink-0" aria-hidden="true" />
                </button>
              ))}
            </div>
          )}
        </section>
      )}

      {/* CATALOG / LISTS / SEARCH RESULTS */}
      {(isSearching ||
        section === 'LISTS' ||
        section === 'MOVIE' ||
        section === 'SERIES' ||
        section === 'ANIME' ||
        section === 'DONGHUA' ||
        section === 'DORAMA') && (
        <section className="space-y-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h1 className="text-xl font-bold text-white">
                {isSearching
                  ? `Поиск: «${searchQuery}»`
                  : section === 'LISTS'
                  ? 'Мои списки'
                  : KIND_LABELS[effectiveSection] || 'Каталог'}
              </h1>
              {catalogData && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-slate-400 mt-0.5 tabular-nums">
                  <span>Показано: {catalogData.items.length}</span>
                  {catalogData.provider_statuses &&
                    catalogData.provider_statuses.some((p) => p.status === 'timeout') && (
                      <span className="text-amber-300/90">
                        · Быстрый таймаут:{' '}
                        {catalogData.provider_statuses
                          .filter((p) => p.status === 'timeout')
                          .map((p) => p.name)
                          .join(', ')}
                      </span>
                    )}
                </div>
              )}
            </div>

            {section !== 'LISTS' && (
              <div className="flex flex-wrap items-center gap-2">
                <SlidersHorizontal className="w-4 h-4 text-slate-400 hidden sm:block" aria-hidden="true" />
                <select
                  aria-label="Фильтр по статусу"
                  value={statusFilter}
                  onChange={(e) => setStatusFilter(e.target.value)}
                  className="h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-slate-200"
                >
                  <option value="">Любой статус</option>
                  <option value="ONGOING">Онгоинг</option>
                  <option value="COMPLETED">Завершён</option>
                </select>

                <select
                  aria-label="Фильтр по году"
                  value={yearFilter}
                  onChange={(e) => {
                    setYearFilter(e.target.value);
                    if (e.target.value) setYearRange('all');
                  }}
                  className="h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs font-mono text-slate-200"
                >
                  <option value="">Все годы</option>
                  {(catalogData?.available_years || []).map((y) => (
                    <option key={y} value={y}>
                      {y}
                    </option>
                  ))}
                </select>

                <select
                  aria-label="Фильтр по тегу"
                  value={tagFilter}
                  onChange={(e) => setTagFilter(e.target.value)}
                  className="h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-slate-200"
                >
                  <option value="">Все темы</option>
                  {(catalogData?.available_tags || []).map((t) => (
                    <option key={t} value={t}>
                      {t}
                    </option>
                  ))}
                </select>

                <select
                  aria-label="Фильтр по языку"
                  value={langFilter}
                  onChange={(e) => setLangFilter(e.target.value)}
                  className="h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-slate-200"
                >
                  {LANGUAGE_FILTER_OPTIONS.map((opt) => (
                    <option key={opt.value || 'all'} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>

                <select
                  aria-label="Сортировка"
                  value={sortOrder}
                  onChange={(e) => setSortOrder(e.target.value as 'new' | 'popular' | 'rating')}
                  className="h-9 px-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-slate-200"
                >
                  <option value="new">Сначала новые (2026→2010)</option>
                  <option value="popular">Популярные</option>
                  <option value="rating">По рейтингу</option>
                </select>
              </div>
            )}
          </div>

          {/* Quick Year Range + Playable / Upcoming Toggles */}
          {section !== 'LISTS' && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar">
                {YEAR_RANGE_PRESETS.map((preset) => {
                  const active = !yearFilter && yearRange === preset.id;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      onClick={() => {
                        setYearFilter('');
                        setYearRange(preset.id);
                      }}
                      className={`h-8 px-3 rounded-lg text-xs font-medium whitespace-nowrap tabular-nums cursor-pointer transition-colors ${
                        active
                          ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                          : 'bg-[#181C23] border border-white/[0.06] text-slate-300 hover:text-white'
                      }`}
                    >
                      {preset.label}
                    </button>
                  );
                })}
              </div>

              <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar">
                <div
                  role="group"
                  aria-label="Режим строгости каталога"
                  className="inline-flex items-center p-0.5 rounded-lg bg-[#181C23] border border-white/[0.06]"
                >
                  {(
                    [
                      { id: 'playable_only', label: 'Только с видео' },
                      { id: 'smart', label: 'Умная витрина' },
                      { id: 'all', label: 'Весь каталог' },
                    ] as Array<{ id: CatalogMode; label: string }>
                  ).map((m) => {
                    const active = !upcomingOnly && catalogMode === m.id;
                    return (
                      <button
                        key={m.id}
                        type="button"
                        onClick={() => handleCatalogModeSelect(m.id)}
                        className={`h-7 px-2.5 rounded-md text-xs font-medium whitespace-nowrap cursor-pointer transition-colors ${
                          active
                            ? m.id === 'playable_only'
                              ? 'bg-emerald-500/25 text-emerald-200 font-semibold'
                              : 'bg-[#E8A838] text-[#0F1115] font-semibold'
                            : 'text-slate-300 hover:text-white'
                        }`}
                      >
                        {m.label}
                      </button>
                    );
                  })}
                </div>

                <button
                  type="button"
                  onClick={() => setUpcomingOnly((v) => !v)}
                  className={`h-8 px-3 rounded-lg text-xs font-medium whitespace-nowrap inline-flex items-center gap-1.5 cursor-pointer transition-colors ${
                    upcomingOnly
                      ? 'bg-amber-400/20 border border-amber-400/45 text-amber-200'
                      : 'bg-[#181C23] border border-white/[0.06] text-slate-300 hover:text-white'
                  }`}
                >
                  <Clock className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Скоро выйдет</span>
                </button>

                {backgroundRefreshing && (
                  <span className="text-[11px] text-slate-400 inline-flex items-center gap-1 pl-1 whitespace-nowrap">
                    <RefreshCw className="w-3 h-3 animate-spin text-[#E8A838]" aria-hidden="true" />
                    <span className="hidden sm:inline">Обновление...</span>
                  </span>
                )}
              </div>
            </div>
          )}

          {/* Unobtrusive banner when silent remote refresh brings new cards while scrolled */}
          {pendingRemoteItems.length > 0 && (
            <div className="px-4 py-2.5 rounded-xl bg-[#181C23] border border-[#E8A838]/40 flex items-center justify-between gap-3 text-xs">
              <span className="text-slate-200">
                Появились новинки (+{pendingRemoteItems.length}) из внешних каталогов
              </span>
              <button
                type="button"
                onClick={applyPendingRemoteItems}
                className="h-7 px-3 rounded-lg bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] font-semibold cursor-pointer whitespace-nowrap"
              >
                Показать
              </button>
            </div>
          )}

          {section === 'LISTS' && !isSearching && (
            <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar">
              {USER_LIST_TABS.map((lt) => {
                const active = activeListTab === lt.id;
                const cnt = homeData?.list_counts?.[lt.id] ?? 0;
                return (
                  <button
                    key={lt.id}
                    type="button"
                    onClick={() => setActiveListTab(lt.id)}
                    className={`h-9 px-3.5 rounded-lg text-xs font-medium whitespace-nowrap cursor-pointer ${
                      active
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'bg-[#181C23] text-slate-300 hover:text-white'
                    }`}
                  >
                    {lt.label} ({cnt})
                  </button>
                );
              })}
            </div>
          )}

          {loading ? (
            <div className="py-12 text-center text-sm text-slate-400">Загрузка каталога...</div>
          ) : !catalogData || catalogData.items.length === 0 ? (
            isSearching ? (
              <div className="py-12 px-6 bg-[#181C23] border border-white/[0.08] rounded-2xl text-center space-y-3">
                <p className="text-sm sm:text-base font-medium text-slate-200">Ничего не найдено</p>
                <p className="text-xs text-slate-400">
                  По запросу «{searchQuery.trim()}» нет совпадений. Попробуйте изменить написание или сбросить фильтры.
                </p>
                <button
                  type="button"
                  onClick={() => {
                    setSearchQuery('');
                    setYearFilter('');
                    setYearRange('all');
                  }}
                  className="h-9 px-4 rounded-xl bg-white/[0.08] hover:bg-white/15 text-xs font-medium text-white cursor-pointer"
                >
                  Сбросить поиск
                </button>
              </div>
            ) : section === 'LISTS' ? (
              <div className="py-12 bg-[#181C23] border border-white/[0.08] rounded-2xl text-center space-y-2">
                <p className="text-sm text-slate-300">Список пуст.</p>
                <p className="text-xs text-slate-500">
                  Попробуйте сбросить фильтры или добавить тайтлы в список из карточки.
                </p>
              </div>
            ) : (
              <EmptyCatalogState onOpenSources={onOpenSources} />
            )
          ) : (
            <div className="space-y-6">
              <VirtualizedPosterGrid
                items={catalogData.items}
                onSelect={onOpenTitle}
                hasMore={Boolean(!isSearching && catalogData.has_more)}
                loadingMore={loadingMore}
                onLoadMore={() => void handleLoadMore()}
              />
              {!isSearching && catalogData.has_more && (
                <div className="flex justify-center pt-2">
                  <button
                    type="button"
                    disabled={loadingMore}
                    onClick={() => void handleLoadMore()}
                    className="h-10 px-6 rounded-xl bg-[#181C23] hover:bg-white/10 border border-white/10 text-sm font-medium text-white cursor-pointer disabled:opacity-50"
                  >
                    {loadingMore ? 'Загрузка...' : 'Показать ещё'}
                  </button>
                </div>
              )}
            </div>
          )}
        </section>
      )}

      {/* Live TV Player Modal */}
      {livePlay && (
        <VideoPlayerModal
          mode="live"
          liveChannel={{
            channel_id: livePlay.channel_id,
            name: livePlay.name,
            stream_url: livePlay.stream_url,
            current_program: livePlay.current_program,
          }}
          onClose={() => setLivePlay(null)}
        />
      )}
    </div>
  );
}
