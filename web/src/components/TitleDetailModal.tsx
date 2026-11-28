import { useCallback, useEffect, useState } from 'react';
import { Check, Download, HardDrive, Loader2, Play, Trash2, X } from 'lucide-react';
import { api, formatDuration, LIST_STATUS_LABELS } from '../lib/api';
import type { TitleDetail, WebListStatus } from '../types';
import { PosterImage } from './PosterImage';

interface TitleDetailModalProps {
  titleId: string;
  profileId?: string;
  onClose: () => void;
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

export function TitleDetailModal({
  titleId,
  profileId = 'prof_main_web',
  onClose,
  onPlayEpisode,
  onListChanged,
}: TitleDetailModalProps) {
  const [detail, setDetail] = useState<TitleDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeSeason, setActiveSeason] = useState<number>(1);
  const [selectedStudio, setSelectedStudio] = useState<string>('');
  const [selectedAudioType, setSelectedAudioType] = useState<'DUB' | 'SUB' | 'ORIGINAL'>('DUB');
  const [updatingList, setUpdatingList] = useState(false);
  const [cacheMessage, setCacheMessage] = useState<string | null>(null);
  const [queuingSeason, setQueuingSeason] = useState(false);

  const reloadDetail = useCallback(async () => {
    const d = await api.getCinemaTitle(titleId, profileId);
    setDetail(d);
    return d;
  }, [titleId, profileId]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    reloadDetail()
      .then((d) => {
        if (!active) return;
        if (d.seasons.length > 0) {
          setActiveSeason((prev) =>
            d.seasons.some((s) => s.season_number === prev) ? prev : d.seasons[0].season_number,
          );
        }
        const pref = d.preferred_studio;
        if (pref && d.available_studios.some((s) => s.studio_name === pref.studio_name)) {
          setSelectedStudio(pref.studio_name);
          setSelectedAudioType(pref.audio_type);
        } else if (d.available_studios.length > 0) {
          setSelectedStudio(d.available_studios[0].studio_name);
          setSelectedAudioType(d.available_studios[0].audio_type);
        }
        setLoading(false);
      })
      .catch(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [reloadDetail]);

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

  const seasonObj = detail?.seasons.find((s) => s.season_number === activeSeason) || detail?.seasons[0];
  const primaryEpisode =
    detail?.seasons
      .flatMap((s) => s.episodes)
      .find((e) => e.episode_id === (detail.new_episode_id || detail.current_episode_id)) ||
    detail?.seasons[0]?.episodes[0];

  return (
    <div
      className="fixed inset-0 z-40 bg-black/80 backdrop-blur-sm flex items-center justify-center p-0 sm:p-6 overflow-y-auto"
      role="dialog"
      aria-modal="true"
      aria-label={detail?.title || 'Карточка тайтла'}
    >
      <div className="relative w-full max-w-4xl bg-[#181C23] border border-white/10 sm:rounded-2xl overflow-hidden max-h-[94vh] flex flex-col">
        {loading || !detail ? (
          <div className="p-10 text-center text-sm text-slate-400">Загрузка карточки...</div>
        ) : (
          <>
            {/* Backdrop Header */}
            <div className="relative h-56 sm:h-64 shrink-0 overflow-hidden bg-[#0F1115]">
              <PosterImage
                src={detail.backdrop_url || detail.poster_url}
                alt=""
                className="w-full h-full object-cover scale-110 blur-md opacity-45"
              />
              <div className="absolute inset-0 bg-gradient-to-t from-[#181C23] via-[#181C23]/65 to-transparent" />
              <button
                type="button"
                onClick={onClose}
                aria-label="Закрыть карточку"
                className="absolute top-4 right-4 w-10 h-10 rounded-xl bg-black/55 hover:bg-black/80 flex items-center justify-center text-white cursor-pointer"
              >
                <X className="w-5 h-5" />
              </button>

              <div className="absolute bottom-5 left-5 right-5 flex items-end gap-5">
                <PosterImage
                  src={detail.poster_url}
                  alt={detail.title}
                  className="hidden sm:block w-28 h-40 rounded-xl border border-white/10 shrink-0 shadow-xl"
                />
                <div className="min-w-0 flex-1">
                  <h2 className="text-2xl sm:text-3xl font-bold text-white tracking-tight leading-tight text-balance">
                    {detail.title}
                  </h2>
                  {(detail.original_title || detail.romaji_title) && (
                    <p className="text-xs text-slate-400 mt-1 truncate">
                      {[detail.original_title, detail.romaji_title].filter(Boolean).join(' · ')}
                    </p>
                  )}
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-slate-300 mt-2">
                    <span className="font-mono tabular-nums text-[#F2B84B] font-semibold">
                      ★ {detail.rating.toFixed(1)}
                    </span>
                    <span aria-hidden="true">·</span>
                    <span className="tabular-nums">{detail.year}</span>
                    <span aria-hidden="true">·</span>
                    <span>{detail.country_label}</span>
                    <span aria-hidden="true">·</span>
                    <span>{detail.genres_label}</span>
                    {detail.series_status === 'ONGOING' && (
                      <>
                        <span aria-hidden="true">·</span>
                        <span className="text-emerald-400 font-medium">Онгоинг</span>
                      </>
                    )}
                  </div>
                </div>
              </div>
            </div>

            {/* Scrollable Body */}
            <div className="flex-1 overflow-y-auto p-5 sm:p-6 space-y-6">
              {/* Primary Play + List Status + Studio Controls */}
              <div className="flex flex-wrap items-center gap-3">
                {primaryEpisode && (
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
                    className="h-11 px-5 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] font-semibold text-sm flex items-center gap-2 transition-colors cursor-pointer"
                  >
                    <Play className="w-4 h-4 fill-current" aria-hidden="true" />
                    <span>
                      {detail.type === 'MOVIE'
                        ? 'Смотреть фильм'
                        : `Смотреть С${primaryEpisode.season_number}·Э${primaryEpisode.episode_number}`}
                    </span>
                  </button>
                )}

                {detail.available_studios.length > 0 && (
                  <div className="flex items-center gap-2">
                    <label htmlFor="detail-studio" className="text-xs text-slate-400">
                      Озвучка:
                    </label>
                    <select
                      id="detail-studio"
                      value={`${selectedStudio}::${selectedAudioType}`}
                      onChange={(e) => {
                        const [st, at] = e.target.value.split('::');
                        setSelectedStudio(st);
                        setSelectedAudioType((at as 'DUB' | 'SUB' | 'ORIGINAL') || 'DUB');
                      }}
                      className="h-11 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                    >
                      {detail.available_studios.map((tr) => (
                        <option
                          key={`${tr.studio_name}-${tr.audio_type}`}
                          value={`${tr.studio_name}::${tr.audio_type}`}
                        >
                          {tr.audio_label}
                        </option>
                      ))}
                    </select>
                  </div>
                )}
              </div>

              {/* User List Status Segmented Selector */}
              <div className="space-y-2">
                <span className="block text-xs font-medium text-slate-400">Мой список</span>
                <div className="flex flex-wrap gap-1.5">
                  {LIST_OPTIONS.map((st) => {
                    const active = detail.web_list_status === st;
                    return (
                      <button
                        key={st}
                        type="button"
                        disabled={updatingList}
                        onClick={() => handleListChange(st)}
                        className={`h-9 px-3.5 rounded-lg text-xs font-medium transition-colors whitespace-nowrap cursor-pointer ${
                          active
                            ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                            : 'bg-[#0F1115] text-slate-300 hover:bg-white/[0.07]'
                        }`}
                      >
                        {LIST_STATUS_LABELS[st]}
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Synopsis */}
              <div className="space-y-2">
                <p className="text-sm text-slate-200 leading-relaxed max-w-3xl">
                  {detail.short_description}
                </p>
                {detail.cast_text && (
                  <p className="text-xs text-slate-400">В ролях: {detail.cast_text}</p>
                )}
              </div>

              {/* Seasons & Episodes */}
              {cacheMessage && (
                <div className="px-3 py-2 rounded-lg bg-[#0F1115] border border-white/10 text-xs text-slate-200">
                  {cacheMessage}
                </div>
              )}

              {detail.type === 'MOVIE' && primaryEpisode && (
                <div className="flex flex-wrap items-center gap-2 pt-2 border-t border-white/[0.08]">
                  {primaryEpisode.cache_status === 'READY' ? (
                    <button
                      type="button"
                      onClick={() => void handleDeleteEpisodeCache(primaryEpisode.episode_id)}
                      className="h-9 px-3 rounded-lg bg-emerald-500/15 hover:bg-red-500/20 text-emerald-300 hover:text-red-300 text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                    >
                      <HardDrive className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>В кэше · Удалить</span>
                    </button>
                  ) : primaryEpisode.cache_status === 'QUEUED' || primaryEpisode.cache_status === 'DOWNLOADING' ? (
                    <button
                      type="button"
                      onClick={() => void handleDeleteEpisodeCache(primaryEpisode.episode_id)}
                      className="h-9 px-3 rounded-lg bg-amber-500/15 text-amber-300 text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                    >
                      <Loader2 className="w-3.5 h-3.5 animate-spin" aria-hidden="true" />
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
                      className="h-9 px-3 rounded-lg bg-white/[0.06] hover:bg-white/12 text-slate-200 text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                    >
                      <Download className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                      <span>Скачать фильм в кэш</span>
                    </button>
                  )}
                </div>
              )}

              {detail.type === 'SERIES' && detail.seasons.length > 0 && (
                <div className="space-y-3 pt-2 border-t border-white/[0.08]">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex items-center gap-3">
                      <h3 className="text-sm font-semibold text-white">Серии</h3>
                      {seasonObj && (
                        <button
                          type="button"
                          disabled={queuingSeason}
                          onClick={() => void handleQueueSeason(seasonObj.season_number)}
                          className="h-8 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-[11px] font-medium text-slate-200 inline-flex items-center gap-1.5 cursor-pointer"
                        >
                          <Download className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                          <span>
                            {queuingSeason ? 'Очередь...' : `Скачать сезон ${seasonObj.season_number} в кэш`}
                          </span>
                        </button>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar">
                      {detail.seasons.map((s) => (
                        <button
                          key={s.season_number}
                          type="button"
                          onClick={() => setActiveSeason(s.season_number)}
                          className={`h-9 px-3.5 rounded-lg text-xs font-medium whitespace-nowrap cursor-pointer transition-colors ${
                            activeSeason === s.season_number
                              ? 'bg-white text-[#0F1115] font-semibold'
                              : 'bg-[#0F1115] text-slate-300 hover:text-white'
                          }`}
                        >
                          Сезон {s.season_number}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="divide-y divide-white/[0.06] border border-white/[0.08] rounded-xl overflow-hidden bg-[#0F1115]">
                    {(seasonObj?.episodes || []).map((ep) => {
                      const pct =
                        ep.duration_sec > 0
                          ? Math.min(100, Math.round((ep.position_sec / ep.duration_sec) * 100))
                          : 0;
                      const cStatus = ep.cache_status || 'NONE';
                      return (
                        <div
                          key={ep.episode_id}
                          className="px-4 py-3 flex items-center justify-between gap-3 hover:bg-white/[0.04] transition-colors"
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
                            className="min-w-0 flex-1 text-left cursor-pointer"
                          >
                            <div className="flex items-center gap-2 text-sm font-medium text-white">
                              <span className="font-mono tabular-nums text-slate-400 w-7 shrink-0">
                                {String(ep.episode_number).padStart(2, '0')}
                              </span>
                              <span className="truncate">
                                {ep.subtitle ? `${ep.title} — ${ep.subtitle}` : ep.title}
                              </span>
                              {ep.is_completed && (
                                <Check className="w-4 h-4 text-emerald-400 shrink-0" aria-label="Просмотрено" />
                              )}
                            </div>
                            {pct > 0 && !ep.is_completed && (
                              <div className="mt-1.5 ml-9 w-40 h-1 bg-white/10 rounded-full overflow-hidden">
                                <div
                                  className="h-full bg-[#E8A838]"
                                  style={{ width: `${pct}%` }}
                                />
                              </div>
                            )}
                          </button>

                          <div className="flex items-center gap-2 shrink-0">
                            {cStatus === 'READY' ? (
                              <button
                                type="button"
                                onClick={() => void handleDeleteEpisodeCache(ep.episode_id)}
                                title="Удалить серию из кэша"
                                className="h-7 px-2 rounded-md bg-emerald-500/15 hover:bg-red-500/20 text-emerald-300 hover:text-red-300 text-[11px] inline-flex items-center gap-1 cursor-pointer"
                              >
                                <HardDrive className="w-3 h-3" />
                                <span className="hidden sm:inline">В кэше</span>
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
                                title={cStatus === 'ERROR' ? ep.cache_error || 'Повторить скачивание' : 'Скачать в кэш'}
                                className={`h-7 px-2 rounded-md text-[11px] inline-flex items-center gap-1 cursor-pointer ${
                                  cStatus === 'ERROR'
                                    ? 'bg-red-500/15 text-red-300 hover:bg-red-500/25'
                                    : 'bg-white/[0.06] hover:bg-white/12 text-slate-300'
                                }`}
                              >
                                <Download className="w-3 h-3 text-[#E8A838]" />
                                <span className="hidden sm:inline">
                                  {cStatus === 'ERROR' ? 'Повтор' : 'В кэш'}
                                </span>
                              </button>
                            )}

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
                              className="flex items-center gap-2 text-xs font-mono tabular-nums text-slate-400 hover:text-white cursor-pointer pl-1"
                            >
                              <span>{formatDuration(ep.duration_sec)}</span>
                              <Play className="w-4 h-4 text-[#E8A838]" aria-hidden="true" />
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
