import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  ArrowLeft,
  Check,
  Download,
  FileVideo,
  HardDrive,
  Layers,
  Link2,
  List,
  Loader2,
  Magnet,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  Trash2,
  X,
} from 'lucide-react';
import { api, formatDuration, KIND_LABELS, LIST_STATUS_LABELS } from '../lib/api';
import {
  countTitleEpisodes,
  groupTorrentCandidatesByVoiceover,
  sortTitleSeasons,
} from '../lib/playbackTree';
import type {
  MatchCandidate,
  TitleCard,
  TitleDetail,
  TitleStreamsInfo,
  TorrentCandidate,
  TorrentResolveResult,
  TorrServerFile,
  WebListStatus,
} from '../types';
import { MediaCard } from './MediaCard';
import { PosterImage } from './PosterImage';

export interface TitleRouteTarget {
  titleId?: string;
  source?: string;
  externalId?: string;
  initialCard?: TitleCard;
}

interface TitleDetailPageProps {
  target: TitleRouteTarget;
  profileId?: string;
  onBack: () => void;
  onOpenRelated: (card: TitleCard) => void;
  onPlayEpisode: (opts: {
    titleId: string;
    episodeId: string;
    studioName?: string;
    audioType?: 'DUB' | 'SUB' | 'ORIGINAL';
  }) => void;
  onPlayTorrent?: (opts: {
    resolved: TorrentResolveResult;
    titleId: string;
    displayTitle: string;
    displaySubtitle: string;
    candidate: TorrentCandidate;
    season?: number;
    episode?: number;
    episodeId?: string;
    resumePositionSec?: number;
  }) => void;
  onListChanged?: () => void;
}

const LIST_OPTIONS: WebListStatus[] = [
  'WATCHING',
  'PLANNED',
  'COMPLETED',
  'ON_HOLD',
  'DROPPED',
  'NONE',
];

const SOURCE_LABELS: Record<string, string> = {
  aniliberty: 'AniLiberty',
  hdrezka: 'HDRezka',
};

export function TitleDetailPage({
  target,
  profileId = 'prof_main_web',
  onBack,
  onOpenRelated,
  onPlayEpisode,
  onPlayTorrent,
  onListChanged,
}: TitleDetailPageProps) {
  const [detail, setDetail] = useState<TitleDetail | null>(null);
  const [streamsInfo, setStreamsInfo] = useState<TitleStreamsInfo | null>(null);
  const [streamsLoading, setStreamsLoading] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [activeSeason, setActiveSeason] = useState<number>(1);
  const [selectedStudio, setSelectedStudio] = useState<string>('');
  const [selectedAudioType, setSelectedAudioType] = useState<'DUB' | 'SUB' | 'ORIGINAL'>('DUB');
  const [updatingList, setUpdatingList] = useState(false);
  const [cacheMessage, setCacheMessage] = useState<string | null>(null);
  const [queuingSeason, setQueuingSeason] = useState(false);

  // Manual re-match picker ("Не тот тайтл?")
  const [matcherOpen, setMatcherOpen] = useState(false);
  const [matcherLoading, setMatcherLoading] = useState(false);
  const [matchCandidates, setMatchCandidates] = useState<MatchCandidate[]>([]);
  const [matchSaving, setMatchSaving] = useState(false);
  const [matchBanner, setMatchBanner] = useState<string | null>(null);

  // Page section tab ('overview' vs 'torrents') + Torrents list/resolve state
  const [detailTab, setDetailTab] = useState<'overview' | 'torrents'>('overview');
  const [torrentsLoading, setTorrentsLoading] = useState(false);
  const [torrentsError, setTorrentsError] = useState<string | null>(null);
  const [torrentsList, setTorrentsList] = useState<TorrentCandidate[]>([]);
  const [torrentsServerReady, setTorrentsServerReady] = useState(true);
  const [torrentSort, setTorrentSort] = useState<'seeders' | 'quality' | 'size'>('seeders');
  const [torrentViewMode, setTorrentViewMode] = useState<'grouped' | 'flat'>('grouped');
  const [selectedTorrentVoKey, setSelectedTorrentVoKey] = useState<string>('');
  const [torrentRawOnly, setTorrentRawOnly] = useState(false);
  const [torrentQueryInput, setTorrentQueryInput] = useState('');
  const [resolvingMagnetKey, setResolvingMagnetKey] = useState<string | null>(null);
  const [packPickerState, setPackPickerState] = useState<{
    candidate: TorrentCandidate;
    resolved: TorrentResolveResult;
  } | null>(null);

  const loadStreams = useCallback(
    async (tid: string) => {
      setStreamsLoading(true);
      try {
        const info = await api.getCinemaTitleStreams(tid, profileId);
        setStreamsInfo(info);
        return info;
      } catch {
        return null;
      } finally {
        setStreamsLoading(false);
      }
    },
    [profileId],
  );

  const reloadDetail = useCallback(async () => {
    let d: TitleDetail;
    if (target.titleId) {
      d = await api.getCinemaTitle(target.titleId, profileId);
    } else if (target.source && target.externalId) {
      d = await api.getCinemaTitleByRef(target.source, target.externalId, profileId);
    } else {
      throw new Error('Некорректный адрес карточки тайтла');
    }
    const normalized: any = { ...d };
    if (Array.isArray(normalized.seasons)) {
      const seasonMap = new Map();
      for (const s of normalized.seasons as any[]) {
        const epMap = new Map();
        for (const ep of (s.episodes || []) as any[]) {
          const key = `${s.season_number}-${ep.episode_number}`;
          const prev = epMap.get(key);
          const score = (ep.position_sec || 0) + (ep.is_completed ? 1000 : 0) + ((ep.available_audio || []).length * 10) + (ep.cache_status === 'READY' ? 50 : 0);
          const prevScore = prev ? (prev.position_sec || 0) + (prev.is_completed ? 1000 : 0) + ((prev.available_audio || []).length * 10) + (prev.cache_status === 'READY' ? 50 : 0) : -1;
          if (!prev || score > prevScore) epMap.set(key, ep);
        }
        seasonMap.set(s.season_number, {
          season_number: s.season_number,
          episodes: [...epMap.values()].sort((a: any, b: any) => a.episode_number - b.episode_number),
        });
      }
      normalized.seasons = [...seasonMap.values()].sort((a: any, b: any) => {
        const az = a.season_number === 0 ? 1 : 0;
        const bz = b.season_number === 0 ? 1 : 0;
        if (az !== bz) return az - bz;
        return a.season_number - b.season_number;
      });
    }
    setDetail(normalized);
    return normalized;
  }, [target.titleId, target.source, target.externalId, profileId]);

  useEffect(() => {
    let active = true;
    setDetail(null);
    setStreamsInfo(null);
    setLoading(true);
    setLoadError(null);
    setMatcherOpen(false);
    setMatchBanner(null);
    setDetailTab('overview');
    setTorrentsList([]);
    setTorrentsError(null);
    setPackPickerState(null);
    window.scrollTo({ top: 0, behavior: 'auto' });

    // Independent request #2: fetch streams/voiceovers in parallel immediately when titleId is known
    let parallelStreamsStarted = false;
    if (target.titleId) {
      parallelStreamsStarted = true;
      void loadStreams(target.titleId);
    }

    // Independent request #1: fetch full metadata, episodes, and related titles
    reloadDetail()
      .then((d: TitleDetail) => {
        if (!active) return;
        if (!parallelStreamsStarted && d.title_id) {
          void loadStreams(d.title_id);
        }
        const orderedSeasons = sortTitleSeasons(d.seasons);
        if (orderedSeasons.length > 0) {
          setActiveSeason((prev) =>
            orderedSeasons.some((s) => s.season_number === prev)
              ? prev
              : orderedSeasons[0].season_number,
          );
        }
        // Prioritize server-side per-profile title preference for cross-device sync (PC <-> Mobile <-> TV)
        let restoredStudio = '';
        let restoredAudio: 'DUB' | 'SUB' | 'ORIGINAL' = 'DUB';
        if (
          d.title_pref?.studio_name &&
          d.available_studios.some((s) => s.studio_name === d.title_pref?.studio_name)
        ) {
          restoredStudio = d.title_pref.studio_name;
          restoredAudio = d.title_pref.audio_type || 'DUB';
        } else {
          try {
            const savedRaw = localStorage.getItem(`beacon_player_pref_${profileId}_${d.title_id}`);
            if (savedRaw) {
              const parsed = JSON.parse(savedRaw);
              if (
                parsed?.studio &&
                d.available_studios.some((s) => s.studio_name === parsed.studio)
              ) {
                restoredStudio = parsed.studio;
                restoredAudio = parsed.audioType || 'DUB';
              }
            }
          } catch {
            // ignore localStorage errors
          }
        }
        if (restoredStudio) {
          setSelectedStudio(restoredStudio);
          setSelectedAudioType(restoredAudio);
        } else if (
          d.preferred_studio &&
          d.available_studios.some((s) => s.studio_name === d.preferred_studio?.studio_name)
        ) {
          setSelectedStudio(d.preferred_studio.studio_name);
          setSelectedAudioType(d.preferred_studio.audio_type);
        } else if (d.available_studios.length > 0) {
          setSelectedStudio(d.available_studios[0].studio_name);
          setSelectedAudioType(d.available_studios[0].audio_type);
        } else {
          setSelectedStudio('');
        }
        setLoading(false);
      })
      .catch((err) => {
        if (!active) return;
        setLoadError(err instanceof Error ? err.message : 'Не удалось загрузить страницу тайтла');
        setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [reloadDetail, loadStreams, target.titleId, profileId]);

  const hasActiveDownloads = Boolean(
    detail?.seasons.some((s) =>
      s.episodes.some((e) => e.cache_status === 'QUEUED' || e.cache_status === 'DOWNLOADING'),
    ),
  );

  useEffect(() => {
    if (!hasActiveDownloads) return;
    const id = window.setInterval(() => {
      void reloadDetail().then(() => onListChanged?.());
    }, 2000);
    return () => window.clearInterval(id);
  }, [hasActiveDownloads, reloadDetail, onListChanged]);

  async function loadTorrents(overrideRawOnly?: boolean, overrideQuery?: string) {
    if (!detail) return;
    setTorrentsLoading(true);
    setTorrentsError(null);
    const useRaw = overrideRawOnly !== undefined ? overrideRawOnly : torrentRawOnly;
    const useQ = (overrideQuery !== undefined ? overrideQuery : torrentQueryInput).trim() || undefined;
    try {
      const res = await api.getTitleTorrents(detail.title_id, {
        season: detail.type === 'SERIES' ? activeSeason : undefined,
        raw_only: useRaw,
        q: useQ,
      });
      setTorrentsList(res.items || []);
      setTorrentsServerReady(Boolean(res.torrserver_configured));
    } catch (err) {
      setTorrentsError(err instanceof Error ? err.message : 'Не удалось загрузить торренты');
    } finally {
      setTorrentsLoading(false);
    }
  }

  async function handlePlayTorrentCandidate(
    cand: TorrentCandidate,
    selectedFile?: TorrServerFile,
  ) {
    if (!detail) return;
    const key = cand.info_hash || cand.link || cand.title;
    setResolvingMagnetKey(key);
    setTorrentsError(null);
    try {
      const resolved = await api.resolveTorrentPlayback({
        link: cand.link,
        title_id: detail.title_id,
        title: detail.title,
        poster: detail.poster_url || undefined,
        season: detail.type === 'SERIES' ? activeSeason : undefined,
        episode: cand.episode ?? undefined,
        file_idx: cand.file_idx ?? undefined,
        selected_file_id: selectedFile?.id,
      });
      if (!selectedFile && resolved.files.length > 1 && !cand.file_idx) {
        setPackPickerState({ candidate: cand, resolved });
        return;
      }
      setPackPickerState(null);
      const _seasonNum = detail.type === 'SERIES' ? activeSeason : undefined;
      const _epNum = selectedFile?.episode ?? cand.episode ?? undefined;
      const _epItem = detail.seasons
        .flatMap((ss: any) => ss.episodes || [])
        .find((e: any) => (_seasonNum == null || e.season_number === _seasonNum) && (_epNum == null || e.episode_number === _epNum));
      onPlayTorrent?.({
        resolved,
        titleId: detail.title_id,
        displayTitle: detail.title,
        displaySubtitle: `${cand.quality}${cand.tracker ? ` · ${cand.tracker}` : ''}`,
        candidate: cand,
        season: _seasonNum,
        episode: _epNum,
        episodeId: _epItem?.episode_id,
        resumePositionSec: _epItem?.position_sec,
      });
    } catch (err) {
      setTorrentsError(
        err instanceof Error ? err.message : 'Ошибка запуска торрента через TorrServer',
      );
    } finally {
      setResolvingMagnetKey(null);
    }
  }

  const sortedTorrents = useMemo(
    () =>
      [...torrentsList].sort((a, b) => {
        if (torrentSort === 'quality') {
          const score = (c: TorrentCandidate) =>
            (c.resolution_height || 0) + (c.is_raw_original ? 250 : 0);
          if (score(b) !== score(a)) return score(b) - score(a);
        } else if (torrentSort === 'size') {
          if (b.size_bytes !== a.size_bytes) return b.size_bytes - a.size_bytes;
        }
        return b.seeders - a.seeders || b.resolution_height - a.resolution_height;
      }),
    [torrentsList, torrentSort],
  );

  const groupedTorrents = useMemo(
    () => groupTorrentCandidatesByVoiceover(sortedTorrents),
    [sortedTorrents],
  );

  const activeTorrentVoGroup = useMemo(() => {
    if (groupedTorrents.length === 0) return null;
    return (
      groupedTorrents.find((g) => g.key === selectedTorrentVoKey) || groupedTorrents[0]
    );
  }, [groupedTorrents, selectedTorrentVoKey]);

  async function handleOpenMatchPicker() {
    if (!detail) return;
    setMatcherOpen(true);
    setMatcherLoading(true);
    setMatchBanner(null);
    try {
      const res = await api.getTitleMatchCandidates(detail.title_id);
      setMatchCandidates(res.candidates || []);
    } catch (err) {
      setMatchCandidates([]);
      setMatchBanner(err instanceof Error ? err.message : 'Не удалось загрузить кандидатов');
    } finally {
      setMatcherLoading(false);
    }
  }

  async function handleSelectMatchCandidate(cand: MatchCandidate) {
    if (!detail) return;
    setMatchSaving(true);
    setMatchBanner(null);
    try {
      const label = `${cand.title}${cand.year ? ` (${cand.year})` : ''}`;
      await api.overrideTitleMatch(detail.title_id, {
        source: cand.source,
        external_key: cand.external_key,
        label,
      });
      await reloadDetail();
      setMatcherOpen(false);
      setMatchBanner(`Привязка обновлена: ${SOURCE_LABELS[cand.source] || cand.source} · ${label}`);
    } catch (err) {
      setMatchBanner(err instanceof Error ? err.message : 'Не удалось сохранить привязку');
    } finally {
      setMatchSaving(false);
    }
  }

  async function handleResetMatch() {
    if (!detail) return;
    setMatchSaving(true);
    try {
      await api.overrideTitleMatch(detail.title_id, { source: 'reset' });
      await reloadDetail();
      setMatcherOpen(false);
      setMatchBanner('Привязка сброшена — при следующем запуске будет выполнен строгий автопоиск');
    } catch (err) {
      setMatchBanner(err instanceof Error ? err.message : 'Не удалось сбросить привязку');
    } finally {
      setMatchSaving(false);
    }
  }

  async function handleQueueEpisode(epId: string) {
    if (!detail) return;
    setCacheMessage(null);
    try {
      await api.queueEpisodeCache({
        title_id: detail.title_id,
        episode_id: epId,
        voiceover: selectedStudio || undefined,
        profile_id: profileId,
      });
      await reloadDetail();
      onListChanged?.();
    } catch (err) {
      setCacheMessage(err instanceof Error ? err.message : 'Не удалось добавить в кэш');
    }
  }

  async function handleDeleteEpisodeCache(epId: string) {
    setCacheMessage(null);
    try {
      await api.deleteCachedEpisode(epId);
      await reloadDetail();
      onListChanged?.();
    } catch (err) {
      setCacheMessage(err instanceof Error ? err.message : 'Не удалось удалить из кэша');
    }
  }

  async function handleQueueSeason(seasonNumber: number) {
    if (!detail) return;
    setQueuingSeason(true);
    setCacheMessage(null);
    try {
      const res = await api.queueSeasonCache({
        title_id: detail.title_id,
        season_number: seasonNumber,
        voiceover: selectedStudio || undefined,
        profile_id: profileId,
      });
      setCacheMessage(`В очередь кэша добавлено серий: ${res.queued_count}`);
      await reloadDetail();
      onListChanged?.();
    } catch (err) {
      setCacheMessage(err instanceof Error ? err.message : 'Не удалось скачать сезон в кэш');
    } finally {
      setQueuingSeason(false);
    }
  }

  async function handleListChange(status: WebListStatus) {
    if (!detail) return;
    setUpdatingList(true);
    try {
      await api.updateTitleList(detail.title_id, status, profileId);
      setDetail({ ...detail, web_list_status: status });
      onListChanged?.();
    } finally {
      setUpdatingList(false);
    }
  }

  const previewCard = detail ?? target.initialCard ?? null;

  if (loading && !previewCard) {
    return (
      <div className="max-w-7xl mx-auto px-4 sm:px-6 py-12 space-y-6">
        <button
          type="button"
          onClick={onBack}
          className="h-9 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-medium text-slate-200 hover:text-white inline-flex items-center gap-1.5 cursor-pointer"
        >
          <ArrowLeft className="w-3.5 h-3.5" aria-hidden="true" />
          <span>Назад к каталогу</span>
        </button>
        <div className="flex flex-col md:flex-row gap-6 animate-pulse">
          <div className="w-40 md:w-52 aspect-[2/3] rounded-2xl bg-[#181C23] border border-white/[0.06]" />
          <div className="flex-1 space-y-4 pt-4">
            <div className="h-4 w-48 rounded bg-white/[0.07]" />
            <div className="h-10 w-2/3 rounded bg-white/[0.08]" />
            <div className="h-4 w-1/2 rounded bg-white/[0.06]" />
            <div className="h-11 w-44 rounded-xl bg-white/[0.08]" />
          </div>
        </div>
      </div>
    );
  }

  if (loadError && !detail) {
    return (
      <div className="max-w-3xl mx-auto px-4 sm:px-6 py-12 space-y-4">
        <button
          type="button"
          onClick={onBack}
          className="h-9 px-3 rounded-lg bg-[#181C23] border border-white/10 text-xs font-medium text-slate-200 hover:text-white inline-flex items-center gap-1.5 cursor-pointer"
        >
          <ArrowLeft className="w-3.5 h-3.5" aria-hidden="true" />
          <span>Назад к каталогу</span>
        </button>
        <div className="p-6 rounded-2xl bg-[#181C23] border border-white/10 space-y-2">
          <h1 className="text-lg font-semibold text-white">Карточка не найдена</h1>
          <p className="text-sm text-slate-400">{loadError || 'Не удалось открыть выбранный тайтл.'}</p>
        </div>
      </div>
    );
  }

  if (!previewCard) {
    return null;
  }

  const effectiveStudios =
    streamsInfo && streamsInfo.available_studios.length > 0
      ? streamsInfo.available_studios
      : detail?.available_studios || [];
  const effectivePlayableStatus =
    streamsInfo?.playable_status || detail?.playable_status || previewCard.playable_status;
  const sortedSeasons = useMemo(() => sortTitleSeasons(detail?.seasons), [detail?.seasons]);
  const seasonObj = sortedSeasons.length > 0
    ? sortedSeasons.find((s) => s.season_number === activeSeason) || sortedSeasons[0]
    : undefined;
  const primaryEpisode = sortedSeasons.length > 0
    ? sortedSeasons
        .flatMap((s) => s.episodes)
        .find((e) => e.episode_id === (detail?.new_episode_id || detail?.current_episode_id)) ||
      sortedSeasons[0]?.episodes[0]
    : undefined;
  const hasResume = Boolean(
    primaryEpisode && (primaryEpisode.position_sec > 15 || previewCard.watch_state === 'IN_PROGRESS'),
  );
  const matchInfo = streamsInfo?.match_info || detail?.match_info;
  const matchedLabel = matchInfo?.label || null;
  const matchedSourceLabel = matchInfo?.source ? SOURCE_LABELS[matchInfo.source] || matchInfo.source : null;
  const matchedConfPct =
    typeof matchInfo?.confidence === 'number' ? Math.round(matchInfo.confidence * 100) : null;

  return (
    <div className="pb-16">
      {/* Wide Backdrop Hero Banner (Optimistic Instant Render) */}
      <section className="relative overflow-hidden border-b border-white/[0.08] bg-[#0F1115]">
        <div className="absolute inset-0">
          <PosterImage
            src={previewCard.backdrop_url || previewCard.poster_url}
            alt=""
            size="w780"
            className="w-full h-full object-cover scale-105 opacity-35"
          />
          <div className="absolute inset-0 bg-gradient-to-t from-[#0F1115] via-[#0F1115]/80 to-[#0F1115]/45" />
          <div className="absolute inset-0 bg-gradient-to-r from-[#0F1115] via-[#0F1115]/60 to-transparent" />
        </div>

        <div className="relative max-w-7xl mx-auto px-4 sm:px-6 pt-5 pb-8 sm:pb-10 space-y-6">
          {/* Top Back Action */}
          <div className="flex items-center justify-between gap-4">
            <button
              type="button"
              onClick={onBack}
              className="h-9 px-3.5 rounded-xl bg-black/45 hover:bg-black/70 backdrop-blur-md border border-white/10 text-xs font-medium text-slate-100 inline-flex items-center gap-1.5 transition-colors cursor-pointer"
            >
              <ArrowLeft className="w-3.5 h-3.5" aria-hidden="true" />
              <span>Назад к каталогу</span>
            </button>

            {detail?.source_name && (
              <span className="text-xs text-slate-400 truncate">
                Каталог: {detail.source_name}
              </span>
            )}
          </div>

          {/* Poster + Headline + Primary Actions */}
          <div className="flex flex-col md:flex-row items-start md:items-end gap-6 lg:gap-8">
            <PosterImage
              src={previewCard.poster_url}
              alt={previewCard.title}
              size="w500"
              className="w-36 sm:w-44 md:w-52 aspect-[2/3] rounded-2xl border border-white/15 shadow-2xl shrink-0"
            />

            <div className="min-w-0 flex-1 space-y-4">
              <div className="space-y-1.5">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-300">
                  <span className="font-mono tabular-nums text-[#F2B84B] font-semibold">
                    ★ {previewCard.rating.toFixed(1)}
                  </span>
                  <span aria-hidden="true">·</span>
                  <span className="tabular-nums">{previewCard.year}</span>
                  <span aria-hidden="true">·</span>
                  <span>{KIND_LABELS[previewCard.content_kind] || previewCard.content_kind}</span>
                  {previewCard.country_label && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span>{previewCard.country_label}</span>
                    </>
                  )}
                  {previewCard.series_status === 'ONGOING' && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span className="text-emerald-400 font-medium">Онгоинг</span>
                    </>
                  )}
                  {(() => {
                    const _cnt =
                      sortedSeasons.length > 0
                        ? countTitleEpisodes(sortedSeasons, detail?.episodes_count ?? previewCard.episodes_count)
                        : (detail?.episodes_count ?? previewCard.episodes_count);
                    return _cnt > 0 && previewCard.type === 'SERIES' ? (
                      <>
                        <span aria-hidden="true">·</span>
                        <span className="tabular-nums">{_cnt} сер.</span>
                      </>
                    ) : null;
                  })()}
                  {effectivePlayableStatus === 'verified' && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span className="text-emerald-400 font-medium">Доступно</span>
                    </>
                  )}
                  {effectivePlayableStatus === 'unavailable' && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span className="text-amber-300/90 font-medium">Поток не найден</span>
                    </>
                  )}
                </div>

                <h1 className="text-3xl sm:text-4xl lg:text-5xl font-bold text-white tracking-tight leading-tight text-balance">
                  {previewCard.title}
                </h1>

                {(previewCard.original_title || previewCard.romaji_title) && (
                  <p className="text-sm text-slate-400 truncate">
                    {[previewCard.original_title, previewCard.romaji_title].filter(Boolean).join(' · ')}
                  </p>
                )}

                {previewCard.genres_label && (
                  <p className="text-xs text-slate-300/90 pt-0.5">{previewCard.genres_label}</p>
                )}
              </div>

              {/* Primary Play CTA + Voiceover Selector */}
              <div className="flex flex-wrap items-center gap-3 pt-1">
                {detail && primaryEpisode ? (
                  <button
                    type="button"
                    onClick={() =>
                      onPlayEpisode({
                        titleId: detail.title_id,
                        episodeId: primaryEpisode.episode_id,
                        studioName: selectedStudio || undefined,
                        audioType: selectedAudioType,
                      })
                    }
                    className="h-11 px-6 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] font-semibold text-sm inline-flex items-center gap-2 transition-colors cursor-pointer"
                  >
                    <Play className="w-4 h-4 fill-current" aria-hidden="true" />
                    <span>
                      {detail.type === 'MOVIE'
                        ? hasResume
                          ? 'Продолжить фильм'
                          : 'Смотреть фильм'
                        : hasResume
                        ? `Продолжить С${primaryEpisode.season_number}·Э${primaryEpisode.episode_number}`
                        : `Смотреть С${primaryEpisode.season_number}·Э${primaryEpisode.episode_number}`}
                    </span>
                  </button>
                ) : loading ? (
                  <div className="h-11 px-5 rounded-xl bg-[#181C23] border border-white/10 text-xs text-slate-300 inline-flex items-center gap-2">
                    <Loader2 className="w-4 h-4 animate-spin text-[#E8A838]" aria-hidden="true" />
                    <span>Загрузка серий...</span>
                  </div>
                ) : null}

                {effectiveStudios.length > 0 ? (
                  <div className="flex items-center gap-2">
                    <label htmlFor="page-studio-select" className="text-xs text-slate-400">
                      Озвучка:
                    </label>
                    <select
                      id="page-studio-select"
                      value={`${selectedStudio}::${selectedAudioType}`}
                      onChange={(e) => {
                        const [st, at] = e.target.value.split('::');
                        const nextAudio = (at as 'DUB' | 'SUB' | 'ORIGINAL') || 'DUB';
                        setSelectedStudio(st);
                        setSelectedAudioType(nextAudio);
                        if (detail) {
                          void api
                            .saveTitlePref(profileId, detail.title_id, {
                              studio_name: st,
                              audio_type: nextAudio,
                            })
                            .catch(() => {});
                        }
                      }}
                      className="h-11 px-3 rounded-xl bg-[#181C23]/95 border border-white/12 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                    >
                      {effectiveStudios.map((tr) => (
                        <option
                          key={`${tr.studio_name}-${tr.audio_type}`}
                          value={`${tr.studio_name}::${tr.audio_type}`}
                        >
                          {tr.audio_label}
                        </option>
                      ))}
                    </select>
                  </div>
                ) : streamsLoading || loading ? (
                  <span className="text-xs text-slate-400 inline-flex items-center gap-1.5">
                    <Loader2 className="w-3.5 h-3.5 animate-spin text-[#E8A838]" aria-hidden="true" />
                    <span>Проверка озвучек...</span>
                  </span>
                ) : (
                  <span className="text-xs text-slate-400">Нет доступных озвучек</span>
                )}

                {detail?.type === 'MOVIE' && primaryEpisode && (
                  <>
                    {primaryEpisode.cache_status === 'READY' ? (
                      <button
                        type="button"
                        onClick={() => void handleDeleteEpisodeCache(primaryEpisode.episode_id)}
                        className="h-11 px-4 rounded-xl bg-emerald-500/15 hover:bg-red-500/20 text-emerald-300 hover:text-red-300 text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                      >
                        <HardDrive className="w-4 h-4" aria-hidden="true" />
                        <span>В кэше · Удалить</span>
                      </button>
                    ) : primaryEpisode.cache_status === 'QUEUED' ||
                      primaryEpisode.cache_status === 'DOWNLOADING' ? (
                      <button
                        type="button"
                        onClick={() => void handleDeleteEpisodeCache(primaryEpisode.episode_id)}
                        className="h-11 px-4 rounded-xl bg-amber-500/15 text-amber-300 text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                      >
                        <Loader2 className="w-4 h-4 animate-spin" aria-hidden="true" />
                        <span>
                          {primaryEpisode.cache_status === 'DOWNLOADING'
                            ? `Кэшируется ${primaryEpisode.cache_progress_percent || 0}%`
                            : 'В очереди · Отмена'}
                        </span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={() => void handleQueueEpisode(primaryEpisode.episode_id)}
                        className="h-11 px-4 rounded-xl bg-white/[0.08] hover:bg-white/14 border border-white/10 text-slate-200 text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                      >
                        <Download className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                        <span>Скачать в кэш</span>
                      </button>
                    )}
                  </>
                )}
              </div>

              {/* User List Status Strip */}
              <div className="flex flex-wrap items-center gap-1.5 pt-1">
                {LIST_OPTIONS.map((st) => {
                  const active = previewCard.web_list_status === st;
                  return (
                    <button
                      key={st}
                      type="button"
                      disabled={updatingList || !detail}
                      onClick={() => void handleListChange(st)}
                      className={`h-8 px-3 rounded-lg text-xs font-medium transition-colors whitespace-nowrap cursor-pointer disabled:opacity-60 ${
                        active
                          ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                          : 'bg-[#181C23]/80 border border-white/[0.08] text-slate-300 hover:text-white hover:bg-white/10'
                      }`}
                    >
                      {LIST_STATUS_LABELS[st]}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* Main Content Container */}
      <div className="max-w-7xl mx-auto px-4 sm:px-6 pt-7 space-y-8">
        {/* Matched Release Banner & Manual Re-Bind ("Не тот тайтл?") */}
        <section className="rounded-2xl bg-[#181C23] border border-white/[0.08] p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div className="min-w-0 space-y-0.5">
            <div className="flex items-center gap-2 text-xs font-medium text-slate-300">
              <Link2 className="w-3.5 h-3.5 text-[#E8A838] shrink-0" aria-hidden="true" />
              <span>Привязка видеопотока</span>
            </div>
            <div className="text-xs text-slate-400 truncate">
              {matchedLabel ? (
                <>
                  <span className="text-white font-medium">
                    {matchedSourceLabel || 'Источник'}: {matchedLabel}
                  </span>
                  {matchedConfPct !== null && (
                    <span className="ml-2 font-mono tabular-nums text-emerald-400">
                      ({matchedConfPct}% совпадение)
                    </span>
                  )}
                </>
              ) : (
                <span>Автоподбор по названию, году и типу релиза при запуске видео</span>
              )}
            </div>
            {matchBanner && <div className="text-xs text-[#F2B84B] pt-1">{matchBanner}</div>}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={!detail}
              onClick={() => void handleOpenMatchPicker()}
              className="h-9 px-3.5 rounded-xl bg-white/[0.07] hover:bg-white/12 disabled:opacity-50 border border-white/10 text-xs font-medium text-white inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
            >
              <AlertCircle className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
              <span>Не тот тайтл? Выбрать вручную</span>
            </button>
          </div>
        </section>

        {/* Detail Page Tabs: Обзор и серии vs Торренты */}
        <div className="flex items-center gap-2 border-b border-white/[0.08] pb-3">
          <button
            type="button"
            onClick={() => setDetailTab('overview')}
            className={`min-h-[44px] sm:min-h-0 sm:h-9 px-4 rounded-xl text-xs font-medium cursor-pointer transition-colors ${
              detailTab === 'overview'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'bg-[#181C23] border border-white/[0.08] text-slate-300 hover:text-white'
            }`}
          >
            Обзор и серии
          </button>
          <button
            type="button"
            onClick={() => {
              setDetailTab('torrents');
              if (torrentsList.length === 0 && detail && !torrentsLoading) {
                void loadTorrents();
              }
            }}
            className={`min-h-[44px] sm:min-h-0 sm:h-9 px-4 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-colors ${
              detailTab === 'torrents'
                ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                : 'bg-[#181C23] border border-white/[0.08] text-slate-300 hover:text-white'
            }`}
          >
            <Magnet className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Торренты{torrentsList.length > 0 ? ` (${torrentsList.length})` : ''}</span>
          </button>
        </div>

        {/* Torrents Tab */}
        {detailTab === 'torrents' && (
          <section className="space-y-4">
            <div className="px-4 py-3 rounded-xl bg-white/[0.04] border border-white/[0.08] text-xs text-slate-300">
              Ручной режим для экспертов. Кнопка <strong>«Смотреть»</strong> выше всегда запускает единый
              плеер и сама подбирает HTTP- или торрент-поток. Здесь можно вручную выбрать конкретную
              раздачу или файл.
            </div>
            {!torrentsServerReady && (
              <div className="px-4 py-3 rounded-xl bg-amber-500/10 border border-amber-500/30 text-xs text-amber-200">
                TorrServer не настроен — укажите адрес TorrServer в <strong>Настройки → Торрент-движок</strong>, чтобы запускать торренты прямо в плеере.
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2">
                {/* View mode toggle: Grouped (Озвучка -> Качество) vs Flat */}
                <div
                  role="group"
                  aria-label="Режим отображения раздач"
                  className="inline-flex items-center p-0.5 rounded-xl bg-[#181C23] border border-white/[0.08]"
                >
                  <button
                    type="button"
                    onClick={() => setTorrentViewMode('grouped')}
                    className={`min-h-[40px] sm:min-h-0 sm:h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-colors ${
                      torrentViewMode === 'grouped'
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'text-slate-300 hover:text-white'
                    }`}
                  >
                    <Layers className="w-3.5 h-3.5" aria-hidden="true" />
                    <span>Озвучка → Качество</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setTorrentViewMode('flat')}
                    className={`min-h-[40px] sm:min-h-0 sm:h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-colors ${
                      torrentViewMode === 'flat'
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'text-slate-300 hover:text-white'
                    }`}
                  >
                    <List className="w-3.5 h-3.5" aria-hidden="true" />
                    <span>Список</span>
                  </button>
                </div>

                {(
                  [
                    { id: 'seeders', label: 'По сидам' },
                    { id: 'quality', label: 'По качеству' },
                    { id: 'size', label: 'По размеру' },
                  ] as const
                ).map((s) => (
                  <button
                    key={s.id}
                    type="button"
                    onClick={() => setTorrentSort(s.id)}
                    className={`min-h-[44px] sm:min-h-0 sm:h-8 px-3 rounded-lg text-xs font-medium cursor-pointer transition-colors ${
                      torrentSort === s.id
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'bg-[#181C23] border border-white/[0.08] text-slate-300 hover:text-white'
                    }`}
                  >
                    {s.label}
                  </button>
                ))}
                <button
                  type="button"
                  onClick={() => {
                    const next = !torrentRawOnly;
                    setTorrentRawOnly(next);
                    void loadTorrents(next);
                  }}
                  className={`min-h-[44px] sm:min-h-0 sm:h-8 px-3 rounded-lg text-xs font-medium cursor-pointer border transition-colors ${
                    torrentRawOnly
                      ? 'bg-sky-500/20 border-sky-400/50 text-sky-200'
                      : 'bg-[#181C23] border border-white/[0.08] text-slate-300 hover:text-white'
                  }`}
                >
                  RAW / Original
                </button>
              </div>

              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void loadTorrents();
                }}
                className="flex items-center gap-2 w-full sm:w-auto"
              >
                <div className="relative flex-1 sm:flex-none">
                  <Search className="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2" />
                  <input
                    type="text"
                    value={torrentQueryInput}
                    onChange={(e) => setTorrentQueryInput(e.target.value)}
                    placeholder="Уточнить запрос..."
                    className="w-full sm:w-48 min-h-[44px] sm:min-h-0 sm:h-8 pl-8 pr-2.5 rounded-lg bg-[#181C23] border border-white/10 text-xs text-white placeholder:text-slate-500"
                  />
                </div>
                <button
                  type="submit"
                  disabled={torrentsLoading}
                  className="min-h-[44px] sm:min-h-0 sm:h-8 px-3.5 rounded-lg bg-white/[0.08] hover:bg-white/14 text-xs text-white cursor-pointer shrink-0"
                >
                  {torrentsLoading ? 'Поиск...' : 'Найти'}
                </button>
              </form>
            </div>

            {torrentsError && (
              <div className="px-4 py-2.5 rounded-xl bg-red-500/10 border border-red-500/30 text-xs text-red-200">
                {torrentsError}
              </div>
            )}

            {torrentsLoading ? (
              <div className="py-12 flex items-center justify-center gap-2 text-sm text-slate-400">
                <Loader2 className="w-4 h-4 animate-spin text-[#E8A838]" />
                <span>Поиск раздач в Torznab, JacRed, Nyaa RSS и Stremio...</span>
              </div>
            ) : sortedTorrents.length === 0 ? (
              <div className="py-10 px-5 rounded-2xl bg-[#181C23] border border-white/[0.08] text-center space-y-2">
                <p className="text-sm text-slate-300">Торренты не найдены.</p>
                <p className="text-xs text-slate-500">
                  Подключите Torznab (Jackett/Prowlarr), JacRed или Nyaa RSS во вкладке «Источники и логи».
                </p>
              </div>
            ) : torrentViewMode === 'grouped' && activeTorrentVoGroup ? (
              <div className="space-y-4">
                {/* Step 1: Voiceovers selector strip */}
                <div className="space-y-2">
                  <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
                    1. Озвучка / Субтитры ({groupedTorrents.length})
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {groupedTorrents.map((grp) => {
                      const active = grp.key === activeTorrentVoGroup.key;
                      return (
                        <button
                          key={grp.key}
                          type="button"
                          onClick={() => setSelectedTorrentVoKey(grp.key)}
                          className={`min-h-[44px] sm:min-h-0 px-3 py-2 rounded-xl border text-left transition-colors cursor-pointer flex items-center gap-2 ${
                            active
                              ? 'bg-[#E8A838]/15 border-[#E8A838]/70 text-[#F2B84B]'
                              : 'bg-[#181C23] border-white/[0.08] text-slate-200 hover:border-white/25'
                          }`}
                        >
                          <span className="text-xs font-semibold">{grp.label}</span>
                          <span className="text-[11px] font-mono tabular-nums text-slate-400">
                            {grp.totalReleases} · ▲{grp.maxSeeders}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Step 2: Quality tiers inside selected voiceover */}
                <div className="space-y-3">
                  <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
                    2. Качество и раздачи · {activeTorrentVoGroup.label}
                  </div>
                  {activeTorrentVoGroup.qualities.map((tier) => (
                    <div
                      key={`${activeTorrentVoGroup.key}-${tier.height}`}
                      className="rounded-2xl bg-[#151922] border border-white/[0.08] overflow-hidden"
                    >
                      <div className="px-4 py-2.5 bg-white/[0.03] border-b border-white/[0.06] flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-xs font-bold text-[#F2B84B]">
                            {tier.qualityLabel}
                          </span>
                          <span className="text-[11px] text-slate-400">
                            Раздач: {tier.items.length}
                          </span>
                        </div>
                        <span className="font-mono tabular-nums text-[11px] text-emerald-400">
                          до ▲ {tier.maxSeeders} сид.
                        </span>
                      </div>
                      <div className="divide-y divide-white/[0.06]">
                        {tier.items.map((cand) => {
                          const key = cand.info_hash || cand.link || cand.title;
                          const isBusy = resolvingMagnetKey === key;
                          return (
                            <div
                              key={`${cand.source_id}:${key}`}
                              className="p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3 hover:bg-white/[0.02]"
                            >
                              <div className="min-w-0 space-y-1">
                                <div className="text-xs sm:text-sm font-medium text-white break-words">
                                  {cand.title}
                                </div>
                                <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-slate-400">
                                  {cand.source_type && cand.source_type !== 'UNKNOWN' && (
                                    <span className="text-slate-200 font-medium">{cand.source_type}</span>
                                  )}
                                  {cand.video_codec && cand.video_codec !== 'UNKNOWN' && (
                                    <span className="font-mono uppercase text-slate-300">
                                      {cand.video_codec}
                                      {cand.bit_depth && cand.bit_depth >= 10 ? ` ${cand.bit_depth}b` : ''}
                                    </span>
                                  )}
                                  {cand.hdr_formats && cand.hdr_formats.length > 0 && (
                                    <span className="text-amber-300 font-medium">
                                      {cand.hdr_formats.join('+')}
                                    </span>
                                  )}
                                  {cand.is_dv_p5 && (
                                    <span className="text-rose-300 font-medium">DV P5</span>
                                  )}
                                  {cand.is_hi10p && (
                                    <span className="text-amber-300 font-medium">Hi10P</span>
                                  )}
                                  <span>{cand.tracker || cand.source_name}</span>
                                  <span className="font-mono tabular-nums text-emerald-400">
                                    ▲ {cand.seeders} сид.
                                  </span>
                                  <span className="font-mono tabular-nums">{cand.size_label}</span>
                                </div>
                              </div>

                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void handlePlayTorrentCandidate(cand)}
                                className="min-h-[44px] sm:min-h-0 sm:h-9 px-3.5 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center justify-center gap-1.5 whitespace-nowrap cursor-pointer shrink-0"
                              >
                                {isBusy ? (
                                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                                ) : (
                                  <Play className="w-3.5 h-3.5 fill-current" />
                                )}
                                <span>{isBusy ? 'Подключение...' : 'Смотреть'}</span>
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              <div className="space-y-2.5">
                {sortedTorrents.map((cand) => {
                  const key = cand.info_hash || cand.link || cand.title;
                  const isBusy = resolvingMagnetKey === key;
                  return (
                    <div
                      key={`${cand.source_id}:${key}`}
                      className="rounded-xl bg-[#181C23] border border-white/[0.08] hover:border-white/20 p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
                    >
                      <div className="min-w-0 space-y-1.5">
                        <div className="text-sm font-medium text-white break-words">
                          {cand.title}
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                          <span className="px-2 py-0.5 rounded bg-[#E8A838]/20 text-[#F2B84B] font-semibold">
                            {cand.quality}
                          </span>
                          {cand.source_type && cand.source_type !== 'UNKNOWN' && (
                            <span className="px-2 py-0.5 rounded bg-white/[0.06] text-slate-200 font-medium">
                              {cand.source_type}
                            </span>
                          )}
                          {cand.video_codec && cand.video_codec !== 'UNKNOWN' && (
                            <span className="px-2 py-0.5 rounded bg-white/[0.06] text-slate-300 font-mono">
                              {cand.video_codec}
                              {cand.bit_depth && cand.bit_depth >= 10 ? ` ${cand.bit_depth}b` : ''}
                            </span>
                          )}
                          {cand.hdr_formats && cand.hdr_formats.length > 0 && (
                            <span className="px-2 py-0.5 rounded bg-amber-500/15 text-amber-300 font-medium">
                              {cand.hdr_formats.join('+')}
                            </span>
                          )}
                          {cand.is_raw_original && (
                            <span className="px-2 py-0.5 rounded bg-sky-500/20 text-sky-300 font-medium">
                              RAW / Original
                            </span>
                          )}
                          {cand.audio_tags
                            .filter((t) => t !== 'RAW / Original')
                            .map((tag) => (
                              <span
                                key={tag}
                                className="px-2 py-0.5 rounded bg-white/[0.06] text-slate-300"
                              >
                                {tag}
                              </span>
                            ))}
                          <span className="text-slate-400">
                            {cand.tracker || cand.source_name}
                          </span>
                          <span className="font-mono tabular-nums text-emerald-400">
                            ▲ {cand.seeders} сид.
                          </span>
                          <span className="font-mono tabular-nums text-slate-400">
                            {cand.size_label}
                          </span>
                        </div>
                      </div>

                      <div className="flex items-center gap-2 shrink-0">
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handlePlayTorrentCandidate(cand)}
                          className="min-h-[44px] sm:min-h-0 sm:h-9 px-3.5 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer"
                        >
                          {isBusy ? (
                            <Loader2 className="w-3.5 h-3.5 animate-spin" />
                          ) : (
                            <Play className="w-3.5 h-3.5 fill-current" />
                          )}
                          <span>{isBusy ? 'Подключение...' : 'Смотреть'}</span>
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        )}

        {/* Synopsis & Cast (or Skeleton while metadata finishes loading) */}
        {detailTab === 'overview' && (loading && !detail ? (
          <section className="space-y-2.5 max-w-4xl animate-pulse">
            <div className="h-4 w-28 rounded bg-white/[0.08]" />
            <div className="h-4 w-full rounded bg-white/[0.06]" />
            <div className="h-4 w-5/6 rounded bg-white/[0.06]" />
          </section>
        ) : (detail?.short_description || detail?.cast_text) && (
          <section className="space-y-2 max-w-4xl">
            <h2 className="text-sm font-semibold text-slate-300 uppercase tracking-wider">Описание</h2>
            <p className="text-sm sm:text-[15px] text-slate-200 leading-relaxed">
              {detail.short_description}
            </p>
            {detail.cast_text && (
              <p className="text-xs text-slate-400 pt-1">В ролях: {detail.cast_text}</p>
            )}
          </section>
        ))}

        {cacheMessage && (
          <div className="px-4 py-2.5 rounded-xl bg-[#181C23] border border-[#E8A838]/35 text-xs text-slate-100">
            {cacheMessage}
          </div>
        )}

        {/* Seasons & Episodes Grid (or Skeleton while loading series) */}
        {detailTab === 'overview' && (loading && !detail && previewCard.type === 'SERIES' ? (
          <section className="space-y-4 animate-pulse">
            <div className="h-6 w-44 rounded bg-white/[0.08]" />
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
              {[1, 2, 3].map((idx) => (
                <div
                  key={idx}
                  className="h-24 rounded-xl bg-[#181C23] border border-white/[0.06]"
                />
              ))}
            </div>
          </section>
        ) : detail && detail.type === 'SERIES' && sortedSeasons.length > 0 && (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/[0.08] pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-lg font-semibold text-white mr-2">Сезоны и серии</h2>
                {sortedSeasons.map((s) => (
                  <button
                    key={s.season_number}
                    type="button"
                    onClick={() => setActiveSeason(s.season_number)}
                    className={`h-9 px-3.5 rounded-lg text-xs font-medium whitespace-nowrap cursor-pointer transition-colors ${
                      activeSeason === s.season_number
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'bg-[#181C23] border border-white/[0.08] text-slate-300 hover:text-white'
                    }`}
                  >
                    {s.season_number === 0 ? 'Спешлы' : `Сезон ${s.season_number}`}
                  </button>
                ))}
              </div>

              {seasonObj && (
                <button
                  type="button"
                  disabled={queuingSeason}
                  onClick={() => void handleQueueSeason(seasonObj.season_number)}
                  className="h-9 px-3.5 rounded-xl bg-[#181C23] hover:bg-white/10 border border-white/10 text-xs font-medium text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <Download className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                  <span>
                    {queuingSeason
                      ? 'Добавление в очередь...'
                      : `Скачать сезон ${seasonObj.season_number} в кэш`}
                  </span>
                </button>
              )}
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
              {(seasonObj?.episodes || []).map((ep) => {
                const pct =
                  ep.duration_sec > 0
                    ? Math.min(100, Math.round((ep.position_sec / ep.duration_sec) * 100))
                    : 0;
                const cStatus = ep.cache_status || 'NONE';
                const isCurrent = detail.current_episode_id === ep.episode_id;

                return (
                  <div
                    key={ep.episode_id}
                    className={`rounded-xl bg-[#181C23] border p-3.5 flex flex-col justify-between gap-3 transition-colors ${
                      isCurrent
                        ? 'border-[#E8A838]/60'
                        : 'border-white/[0.08] hover:border-white/20'
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() =>
                        onPlayEpisode({
                          titleId: detail.title_id,
                          episodeId: ep.episode_id,
                          studioName: selectedStudio || undefined,
                          audioType: selectedAudioType,
                        })
                      }
                      className="text-left space-y-2 cursor-pointer"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <span className="font-mono tabular-nums text-xs font-semibold text-[#F2B84B] shrink-0">
                            Э{String(ep.episode_number).padStart(2, '0')}
                          </span>
                          <span className="text-sm font-semibold text-white truncate">
                            {ep.title}
                          </span>
                        </div>
                        {ep.is_completed ? (
                          <Check
                            className="w-4 h-4 text-emerald-400 shrink-0 mt-0.5"
                            aria-label="Просмотрено"
                          />
                        ) : (
                          <Play className="w-4 h-4 text-[#E8A838] shrink-0 mt-0.5" aria-hidden="true" />
                        )}
                      </div>

                      {ep.subtitle && (
                        <p className="text-xs text-slate-400 line-clamp-1">{ep.subtitle}</p>
                      )}

                      {/* Watch Progress Bar */}
                      <div className="h-1 w-full bg-white/10 rounded-full overflow-hidden">
                        <div
                          className={`h-full ${ep.is_completed ? 'bg-emerald-400' : 'bg-[#E8A838]'}`}
                          style={{ width: `${ep.is_completed ? 100 : pct}%` }}
                        />
                      </div>
                    </button>

                    <div className="flex items-center justify-between gap-2 text-xs text-slate-400">
                      <span className="font-mono tabular-nums">
                        {formatDuration(ep.duration_sec)}
                        {pct > 0 && !ep.is_completed ? ` · ${pct}%` : ''}
                      </span>

                      <div className="flex items-center gap-1.5">
                        {cStatus === 'READY' ? (
                          <button
                            type="button"
                            onClick={() => void handleDeleteEpisodeCache(ep.episode_id)}
                            title="Удалить серию из кэша"
                            className="h-7 px-2 rounded-md bg-emerald-500/15 hover:bg-red-500/20 text-emerald-300 hover:text-red-300 text-[11px] inline-flex items-center gap-1 cursor-pointer"
                          >
                            <HardDrive className="w-3 h-3" />
                            <span>В кэше</span>
                            <Trash2 className="w-3 h-3" />
                          </button>
                        ) : cStatus === 'QUEUED' || cStatus === 'DOWNLOADING' ? (
                          <button
                            type="button"
                            onClick={() => void handleDeleteEpisodeCache(ep.episode_id)}
                            title="Отменить загрузку"
                            className="h-7 px-2 rounded-md bg-amber-500/15 text-amber-300 text-[11px] font-mono inline-flex items-center gap-1 cursor-pointer"
                          >
                            <Loader2 className="w-3 h-3 animate-spin" />
                            <span>
                              {cStatus === 'DOWNLOADING'
                                ? `${ep.cache_progress_percent || 0}%`
                                : 'Очередь'}
                            </span>
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={() => void handleQueueEpisode(ep.episode_id)}
                            title={
                              cStatus === 'ERROR'
                                ? ep.cache_error || 'Повторить скачивание'
                                : 'Скачать в кэш'
                            }
                            className={`h-7 px-2 rounded-md text-[11px] inline-flex items-center gap-1 cursor-pointer ${
                              cStatus === 'ERROR'
                                ? 'bg-red-500/15 text-red-300 hover:bg-red-500/25'
                                : 'bg-white/[0.06] hover:bg-white/12 text-slate-300'
                            }`}
                          >
                            <Download className="w-3 h-3 text-[#E8A838]" />
                            <span>{cStatus === 'ERROR' ? 'Повтор' : 'В кэш'}</span>
                          </button>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
        ))}

        {/* Related Seasons / Sequels Shelf */}
        {detail?.related_titles && detail.related_titles.length > 0 && (
          <section className="space-y-4 pt-2 border-t border-white/[0.08]">
            <h2 className="text-lg font-semibold text-white">Связанные сезоны и продолжения</h2>
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-5 lg:grid-cols-6 gap-4">
              {detail.related_titles.map((rel) => (
                <MediaCard key={rel.title_id} item={rel} onSelect={onOpenRelated} />
              ))}
            </div>
          </section>
        )}
      </div>

      {/* Pack File Picker Modal (for season packs with multiple video files) */}
      {packPickerState && detail && (
        <div
          className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="Выбор файла из торрент-раздачи"
        >
          <div className="w-full max-w-2xl bg-[#181C23] border border-white/12 rounded-2xl overflow-hidden flex flex-col max-h-[85vh]">
            <div className="px-5 py-4 border-b border-white/[0.08] flex items-center justify-between gap-3">
              <div>
                <h3 className="text-base font-semibold text-white">Выбор файла в раздаче</h3>
                <p className="text-xs text-slate-400 mt-0.5 truncate">
                  {packPickerState.candidate.title}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setPackPickerState(null)}
                aria-label="Закрыть выбор файла"
                className="w-8 h-8 rounded-lg bg-white/[0.06] hover:bg-white/12 flex items-center justify-center text-slate-200 cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-4 space-y-2">
              {packPickerState.resolved.files.map((f) => {
                const isRecommended = packPickerState.resolved.selected_file_id === f.id;
                return (
                  <button
                    key={f.id}
                    type="button"
                    onClick={() => void handlePlayTorrentCandidate(packPickerState.candidate, f)}
                    className={`w-full p-3 rounded-xl border text-left flex items-center justify-between gap-3 cursor-pointer transition-colors ${
                      isRecommended
                        ? 'bg-[#E8A838]/12 border-[#E8A838]/60'
                        : 'bg-[#0F1115] border-white/[0.08] hover:border-[#E8A838]/50'
                    }`}
                  >
                    <div className="min-w-0 flex items-center gap-2.5">
                      <FileVideo className="w-4 h-4 text-[#E8A838] shrink-0" />
                      <div className="min-w-0">
                        <div className="text-xs font-medium text-white truncate">{f.name}</div>
                        <div className="text-[11px] text-slate-400 font-mono">
                          {f.season != null && f.episode != null
                            ? `С${f.season}·Э${f.episode} · `
                            : ''}
                          {f.size_label}
                          {isRecommended ? ' · Автовыбор' : ''}
                        </div>
                      </div>
                    </div>
                    <Play className="w-4 h-4 text-[#E8A838] shrink-0" />
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      )}

      {/* Manual Release Candidate Picker Modal ("Не тот тайтл?") */}
      {matcherOpen && detail && (
        <div
          className="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4"
          role="dialog"
          aria-modal="true"
          aria-label="Выбор правильного релиза"
        >
          <div className="w-full max-w-2xl bg-[#181C23] border border-white/12 rounded-2xl overflow-hidden flex flex-col max-h-[85vh]">
            <div className="px-5 py-4 border-b border-white/[0.08] flex items-center justify-between gap-3">
              <div>
                <h3 className="text-base font-semibold text-white">Выбрать релиз вручную</h3>
                <p className="text-xs text-slate-400 mt-0.5">
                  Для «{detail.title}» ({detail.year}) — выберите точное совпадение, кэш потоков очистится автоматически
                </p>
              </div>
              <button
                type="button"
                onClick={() => setMatcherOpen(false)}
                aria-label="Закрыть окно выбора релиза"
                className="w-8 h-8 rounded-lg bg-white/[0.06] hover:bg-white/12 flex items-center justify-center text-slate-200 cursor-pointer"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-4 space-y-2.5">
              {matcherLoading ? (
                <div className="py-10 text-center text-sm text-slate-400 flex items-center justify-center gap-2">
                  <Loader2 className="w-4 h-4 animate-spin text-[#E8A838]" />
                  <span>Поиск кандидатов в AniLiberty и HDRezka...</span>
                </div>
              ) : matchCandidates.length === 0 ? (
                <div className="py-10 text-center text-sm text-slate-400">
                  Кандидаты не найдены. Проверьте зеркала AniLiberty / HDRezka в разделе «Источники и логи».
                </div>
              ) : (
                matchCandidates.map((cand) => {
                  const isCurrent =
                    (cand.source === 'aniliberty' && matchInfo?.aniliberty_alias === cand.external_key) ||
                    (cand.source === 'hdrezka' && matchInfo?.rezka_url === cand.external_key);
                  return (
                    <button
                      key={`${cand.source}:${cand.external_key}`}
                      type="button"
                      disabled={matchSaving}
                      onClick={() => void handleSelectMatchCandidate(cand)}
                      className={`w-full p-3.5 rounded-xl border text-left transition-colors flex items-center justify-between gap-3 cursor-pointer ${
                        isCurrent
                          ? 'bg-[#E8A838]/12 border-[#E8A838]/60'
                          : 'bg-[#0F1115] border-white/[0.08] hover:border-[#E8A838]/50'
                      }`}
                    >
                      <div className="min-w-0 space-y-1">
                        <div className="text-sm font-semibold text-white truncate">
                          {cand.title}
                          {isCurrent && (
                            <span className="ml-2 text-xs font-medium text-[#F2B84B]">
                              · Текущая привязка
                            </span>
                          )}
                        </div>
                        {cand.original_title && (
                          <div className="text-xs text-slate-400 truncate">{cand.original_title}</div>
                        )}
                        <div className="flex flex-wrap items-center gap-x-2 text-xs text-slate-400 tabular-nums">
                          <span className="text-slate-200 font-medium">
                            {SOURCE_LABELS[cand.source] || cand.source}
                          </span>
                          {cand.year && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{cand.year}</span>
                            </>
                          )}
                          {cand.release_type && (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{cand.release_type}</span>
                            </>
                          )}
                          {cand.episodes_count ? (
                            <>
                              <span aria-hidden="true">·</span>
                              <span>{cand.episodes_count} сер.</span>
                            </>
                          ) : null}
                        </div>
                      </div>

                      <div className="shrink-0 text-right">
                        <div className="text-xs font-mono tabular-nums font-semibold text-emerald-400">
                          {Math.round(cand.confidence * 100)}%
                        </div>
                        <div className="text-[11px] text-slate-400 mt-0.5">Выбрать</div>
                      </div>
                    </button>
                  );
                })
              )}
            </div>

            <div className="px-5 py-3 border-t border-white/[0.08] flex flex-wrap items-center justify-between gap-2 bg-[#0F1115]/60">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={matcherLoading}
                  onClick={() => void handleOpenMatchPicker()}
                  className="h-9 px-3 rounded-lg bg-white/[0.06] hover:bg-white/10 text-xs text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${matcherLoading ? 'animate-spin' : ''}`} />
                  <span>Обновить список</span>
                </button>
                <button
                  type="button"
                  disabled={matchSaving}
                  onClick={() => void handleResetMatch()}
                  className="h-9 px-3 rounded-lg bg-white/[0.06] hover:bg-red-500/20 text-xs text-slate-300 hover:text-red-300 inline-flex items-center gap-1.5 cursor-pointer"
                >
                  <RotateCcw className="w-3.5 h-3.5" />
                  <span>Сбросить привязку</span>
                </button>
              </div>
              <button
                type="button"
                onClick={() => setMatcherOpen(false)}
                className="h-9 px-4 rounded-lg bg-white/[0.08] hover:bg-white/15 text-xs font-medium text-white cursor-pointer"
              >
                Закрыть
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
