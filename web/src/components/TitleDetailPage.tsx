import { useCallback, useEffect, useState } from 'react';
import {
  AlertCircle,
  ArrowLeft,
  Check,
  Download,
  HardDrive,
  Link2,
  Loader2,
  Play,
  RefreshCw,
  RotateCcw,
  Trash2,
  X,
} from 'lucide-react';
import { api, formatDuration, KIND_LABELS, LIST_STATUS_LABELS } from '../lib/api';
import type {
  MatchCandidate,
  TitleCard,
  TitleDetail,
  TitleStreamsInfo,
  WebListStatus,
} from '../types';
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
    setDetail(d);
    return d;
  }, [target.titleId, target.source, target.externalId, profileId]);

  useEffect(() => {
    let active = true;
    setDetail(null);
    setStreamsInfo(null);
    setLoading(true);
    setLoadError(null);
    setMatcherOpen(false);
    setMatchBanner(null);
    window.scrollTo({ top: 0, behavior: 'auto' });

    // Independent request #2: fetch streams/voiceovers in parallel immediately when titleId is known
    let parallelStreamsStarted = false;
    if (target.titleId) {
      parallelStreamsStarted = true;
      void loadStreams(target.titleId);
    }

    // Independent request #1: fetch full metadata, episodes, and related titles
    reloadDetail()
      .then((d) => {
        if (!active) return;
        if (!parallelStreamsStarted && d.title_id) {
          void loadStreams(d.title_id);
        }
        if (d.seasons.length > 0) {
          setActiveSeason((prev) =>
            d.seasons.some((s) => s.season_number === prev) ? prev : d.seasons[0].season_number,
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
  const seasonObj = detail
    ? detail.seasons.find((s) => s.season_number === activeSeason) || detail.seasons[0]
    : undefined;
  const primaryEpisode = detail
    ? detail.seasons
        .flatMap((s) => s.episodes)
        .find((e) => e.episode_id === (detail.new_episode_id || detail.current_episode_id)) ||
      detail.seasons[0]?.episodes[0]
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
                  {previewCard.episodes_count > 0 && previewCard.type === 'SERIES' && (
                    <>
                      <span aria-hidden="true">·</span>
                      <span className="tabular-nums">{previewCard.episodes_count} сер.</span>
                    </>
                  )}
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

        {/* Synopsis & Cast (or Skeleton while metadata finishes loading) */}
        {loading && !detail ? (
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
        )}

        {cacheMessage && (
          <div className="px-4 py-2.5 rounded-xl bg-[#181C23] border border-[#E8A838]/35 text-xs text-slate-100">
            {cacheMessage}
          </div>
        )}

        {/* Seasons & Episodes Grid (or Skeleton while loading series) */}
        {loading && !detail && previewCard.type === 'SERIES' ? (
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
        ) : detail && detail.type === 'SERIES' && detail.seasons.length > 0 && (
          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/[0.08] pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-lg font-semibold text-white mr-2">Сезоны и серии</h2>
                {detail.seasons.map((s) => (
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
                    Сезон {s.season_number}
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
        )}

        {/* Related Seasons / Sequels Shelf */}
        {detail?.related_titles && detail.related_titles.length > 0 && (
          <section className="space-y-4 pt-2 border-t border-white/[0.08]">
            <h2 className="text-lg font-semibold text-white">Связанные сезоны и продолжения</h2>
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-5 lg:grid-cols-6 gap-4">
              {detail.related_titles.map((rel) => (
                <button
                  key={rel.title_id}
                  type="button"
                  onClick={() => onOpenRelated(rel)}
                  className="group text-left flex flex-col focus:outline-none focus-visible:ring-2 focus-visible:ring-[#E8A838] rounded-xl cursor-pointer"
                >
                  <div className="relative aspect-[2/3] w-full rounded-xl overflow-hidden bg-[#181C23] border border-white/[0.06]">
                    <PosterImage
                      src={rel.poster_url}
                      alt={rel.title}
                      className="w-full h-full transition-transform duration-200 group-hover:scale-[1.03]"
                    />
                  </div>
                  <div className="mt-2 space-y-0.5 min-w-0">
                    <div className="text-sm font-semibold text-white group-hover:text-[#F2B84B] transition-colors truncate">
                      {rel.title}
                    </div>
                    <div className="text-xs text-slate-400 tabular-nums">
                      <span className="font-mono text-[#F2B84B]">★ {rel.rating.toFixed(1)}</span>
                      <span aria-hidden="true"> · </span>
                      <span>{rel.year}</span>
                    </div>
                  </div>
                </button>
              ))}
            </div>
          </section>
        )}
      </div>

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
