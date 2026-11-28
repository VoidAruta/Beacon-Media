import { useEffect, useState } from 'react';
import { Check, ThumbsDown, ThumbsUp, Minus, X } from 'lucide-react';
import { api } from '../lib/api';
import type { TitleCard, TitleDetail } from '../types';

interface MarkWatchedModalProps {
  title: TitleCard;
  profileId: string;
  profileName: string;
  onClose: () => void;
  onSaved: (summary: string) => void;
}

export function MarkWatchedModal({
  title,
  profileId,
  profileName,
  onClose,
  onSaved,
}: MarkWatchedModalProps) {
  const [detail, setDetail] = useState<TitleDetail | null>(null);
  const [mode, setMode] = useState<'full' | 'partial'>('full');
  const [selectedSeason, setSelectedSeason] = useState<number>(1);
  const [selectedEpisode, setSelectedEpisode] = useState<number>(1);
  const [rating, setRating] = useState<'LIKED' | 'NEUTRAL' | 'DISLIKED'>('LIKED');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    api
      .getCinemaTitle(title.title_id, profileId)
      .then((d) => {
        if (!active) return;
        setDetail(d);
        if (d.seasons.length > 0) {
          const firstSeason = d.seasons[0];
          setSelectedSeason(firstSeason.season_number);
          setSelectedEpisode(firstSeason.episodes[firstSeason.episodes.length - 1]?.episode_number || 1);
        }
      })
      .catch(() => {
        // Keep modal usable in full mode even if detail fetch fails
      });
    return () => {
      active = false;
    };
  }, [title.title_id, profileId]);

  const activeSeasonObj = detail?.seasons.find((s) => s.season_number === selectedSeason);

  async function handleConfirm() {
    setSaving(true);
    setError(null);
    try {
      const res = await api.markWatched(profileId, {
        title_id: title.title_id,
        mark_full_title: title.type === 'MOVIE' || mode === 'full',
        up_to_season: mode === 'partial' ? selectedSeason : null,
        up_to_episode: mode === 'partial' ? selectedEpisode : null,
        rating,
      });
      onSaved(
        `«${title.title}»: отмечено серий — ${res.marked_episodes_count}${
          res.tv_notified ? ', ТВ обновлён' : ''
        }`,
      );
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Не удалось сохранить отметку');
    } finally {
      setSaving(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4"
      role="dialog"
      aria-modal="true"
      aria-label={`Отметить просмотренным: ${title.title}`}
    >
      <div className="w-full sm:max-w-md bg-[#181C23] border border-white/10 rounded-t-2xl sm:rounded-2xl p-5 space-y-5">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-white truncate">Отметить просмотренным</h2>
            <p className="text-xs text-slate-400 mt-0.5 truncate">
              {title.title} · Профиль «{profileName}»
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Закрыть окно"
            className="w-10 h-10 rounded-xl flex items-center justify-center text-slate-400 hover:text-white hover:bg-white/5 cursor-pointer shrink-0"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {title.type === 'SERIES' && detail && detail.seasons.length > 0 && (
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-1.5 p-1 bg-[#0F1115] rounded-xl">
              <button
                type="button"
                onClick={() => setMode('full')}
                className={`h-10 rounded-lg text-xs font-medium transition-colors cursor-pointer ${
                  mode === 'full' ? 'bg-[#181C23] text-white' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                Весь сериал целиком
              </button>
              <button
                type="button"
                onClick={() => setMode('partial')}
                className={`h-10 rounded-lg text-xs font-medium transition-colors cursor-pointer ${
                  mode === 'partial' ? 'bg-[#181C23] text-white' : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                До указанной серии
              </button>
            </div>

            {mode === 'partial' && (
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label htmlFor="mw-season" className="block text-xs text-slate-400 mb-1">
                    Сезон
                  </label>
                  <select
                    id="mw-season"
                    value={selectedSeason}
                    onChange={(e) => {
                      const s = Number(e.target.value);
                      setSelectedSeason(s);
                      const found = detail.seasons.find((x) => x.season_number === s);
                      setSelectedEpisode(found?.episodes[0]?.episode_number || 1);
                    }}
                    className="w-full h-11 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                  >
                    {detail.seasons.map((s) => (
                      <option key={s.season_number} value={s.season_number}>
                        Сезон {s.season_number}
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label htmlFor="mw-episode" className="block text-xs text-slate-400 mb-1">
                    Включая серию
                  </label>
                  <select
                    id="mw-episode"
                    value={selectedEpisode}
                    onChange={(e) => setSelectedEpisode(Number(e.target.value))}
                    className="w-full h-11 px-3 rounded-xl bg-[#0F1115] border border-white/10 text-sm text-white focus:outline-none focus:border-[#E8A838]"
                  >
                    {(activeSeasonObj?.episodes || []).map((ep) => (
                      <option key={ep.episode_id} value={ep.episode_number}>
                        Серия {ep.episode_number}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            )}
          </div>
        )}

        <div>
          <span className="block text-xs text-slate-400 mb-2">Влияние на рекомендации ТВ</span>
          <div className="grid grid-cols-3 gap-2">
            {(
              [
                { id: 'LIKED', label: 'Понравилось', icon: ThumbsUp },
                { id: 'NEUTRAL', label: 'Нейтрально', icon: Minus },
                { id: 'DISLIKED', label: 'Не зашло', icon: ThumbsDown },
              ] as const
            ).map(({ id, label, icon: Icon }) => {
              const active = rating === id;
              return (
                <button
                  key={id}
                  type="button"
                  onClick={() => setRating(id)}
                  className={`min-h-[44px] px-2 py-2 rounded-xl border text-xs font-medium flex flex-col items-center justify-center gap-1 transition-colors cursor-pointer ${
                    active
                      ? 'bg-[#E8A838]/15 border-[#E8A838] text-[#F2B84B]'
                      : 'bg-[#0F1115] border-white/[0.08] text-slate-300 hover:border-white/20'
                  }`}
                >
                  <Icon className="w-4 h-4" aria-hidden="true" />
                  <span>{label}</span>
                </button>
              );
            })}
          </div>
        </div>

        {error && (
          <p role="alert" className="text-xs text-red-400">
            {error}
          </p>
        )}

        <div className="flex items-center gap-2 pt-1">
          <button
            type="button"
            onClick={onClose}
            className="flex-1 h-12 rounded-xl bg-white/[0.06] hover:bg-white/10 text-sm font-medium text-slate-200 transition-colors cursor-pointer"
          >
            Отмена
          </button>
          <button
            type="button"
            disabled={saving}
            onClick={handleConfirm}
            className="flex-1 h-12 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] text-sm font-semibold flex items-center justify-center gap-2 transition-colors cursor-pointer"
          >
            <Check className="w-4 h-4" aria-hidden="true" />
            <span>{saving ? 'Сохранение...' : 'Сохранить'}</span>
          </button>
        </div>
      </div>
    </div>
  );
}
