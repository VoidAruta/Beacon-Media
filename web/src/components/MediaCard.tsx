import { Play } from 'lucide-react';
import { LIST_STATUS_LABELS } from '../lib/api';
import type { TitleCard } from '../types';
import { PosterImage } from './PosterImage';

interface MediaCardProps {
  item: TitleCard;
  onSelect: (card: TitleCard) => void;
  badgeOverride?: string | null;
}

function resolvePrimaryRightBadge(
  item: TitleCard,
  badgeOverride?: string | null,
): { label: string; tone: 'gold' | 'emerald' | 'amber' | 'violet' | 'rose' | 'slate' } | null {
  if (badgeOverride) {
    return { label: badgeOverride, tone: 'gold' };
  }
  if (item.release_badge) {
    return { label: item.release_badge, tone: 'gold' };
  }
  if (item.is_upcoming) {
    return { label: 'Скоро', tone: 'amber' };
  }
  if (item.is_cached) {
    return { label: 'В кэше', tone: 'emerald' };
  }
  if (item.content_kind === 'DORAMA') {
    return { label: 'Дорама', tone: 'rose' };
  }
  if (item.content_kind === 'DONGHUA') {
    return { label: 'Донхуа', tone: 'violet' };
  }
  if (item.content_kind === 'ANIME') {
    return { label: 'Аниме', tone: 'slate' };
  }
  if (item.series_status === 'ONGOING') {
    return { label: 'Онгоинг', tone: 'emerald' };
  }
  if (item.type === 'SERIES' && item.episodes_count > 1) {
    return { label: `${item.episodes_count} эп.`, tone: 'slate' };
  }
  return null;
}

const BADGE_TONE_CLASSES: Record<'gold' | 'emerald' | 'amber' | 'violet' | 'rose' | 'slate', string> = {
  gold: 'bg-[#E8A838] text-[#0F1115] font-semibold',
  emerald: 'bg-emerald-500/90 text-[#06140B] font-semibold',
  amber: 'bg-amber-400/90 text-[#140E03] font-semibold',
  violet: 'bg-indigo-500/85 text-white font-semibold',
  rose: 'bg-rose-500/85 text-white font-semibold',
  slate: 'bg-black/75 text-slate-100 border border-white/12 font-medium',
};

export function MediaCard({ item, onSelect, badgeOverride }: MediaCardProps) {
  const rightBadge = resolvePrimaryRightBadge(item, badgeOverride);
  const primaryGenre = (item.genres_label || '')
    .split(',')
    .map((g) => g.trim())
    .find(Boolean);
  const secondaryMeta = primaryGenre || (item.country_label && item.country_label !== 'Мир' ? item.country_label : '');
  const progressPct =
    typeof item.progress_percent === 'number' && item.progress_percent > 0
      ? Math.min(100, Math.max(3, item.progress_percent))
      : 0;

  return (
    <button
      type="button"
      onClick={() => onSelect(item)}
      className="group text-left flex flex-col focus:outline-none focus-visible:ring-2 focus-visible:ring-[#E8A838] rounded-2xl cursor-pointer"
    >
      {/* 2:3 Cinematic Poster */}
      <div className="relative aspect-[2/3] w-full rounded-2xl overflow-hidden bg-[#161A22] border border-white/[0.07] group-hover:border-[#E8A838]/55 shadow-sm group-hover:shadow-[0_14px_30px_-10px_rgba(0,0,0,0.85)] transition-all duration-300">
        <PosterImage
          src={item.poster_url}
          alt={item.title}
          className="w-full h-full transition-transform duration-300 ease-out group-hover:scale-[1.04]"
        />

        {/* Subtle bottom vignette */}
        <div
          aria-hidden="true"
          className="absolute inset-x-0 bottom-0 h-24 bg-gradient-to-t from-[#0B0D11]/95 via-[#0B0D11]/35 to-transparent opacity-75 group-hover:opacity-95 transition-opacity pointer-events-none"
        />

        {/* Top-left: Rating */}
        {item.rating > 0 && (
          <div className="absolute top-2.5 left-2.5 px-2 py-0.5 rounded-lg bg-black/75 backdrop-blur-md border border-white/10 text-[11px] font-mono tabular-nums font-semibold text-[#F2B84B] shadow-sm">
            ★ {item.rating.toFixed(1)}
          </div>
        )}

        {/* Top-right: Single Status / Kind Badge */}
        {rightBadge && (
          <div
            className={`absolute top-2.5 right-2.5 px-2 py-0.5 rounded-lg backdrop-blur-md text-[10px] tracking-tight shadow-sm max-w-[116px] truncate ${
              BADGE_TONE_CLASSES[rightBadge.tone]
            }`}
          >
            {rightBadge.label}
          </div>
        )}

        {/* Hover / Focus Quick-Play Pill */}
        <div className="absolute inset-x-2.5 bottom-3 flex items-center justify-between gap-2 opacity-0 translate-y-1 group-hover:opacity-100 group-hover:translate-y-0 group-focus-visible:opacity-100 group-focus-visible:translate-y-0 transition-all duration-200 pointer-events-none">
          <span className="h-8 px-3 rounded-xl bg-[#E8A838] text-[#0F1115] text-xs font-semibold inline-flex items-center gap-1.5 shadow-lg">
            <Play className="w-3.5 h-3.5 fill-current" aria-hidden="true" />
            <span>Смотреть</span>
          </span>
          {item.playable_status === 'verified' && !item.is_cached && (
            <span
              title="Поток подтверждён"
              className="w-2.5 h-2.5 rounded-full bg-emerald-400 ring-4 ring-black/60 shrink-0"
            />
          )}
        </div>

        {/* Watch Progress Bar */}
        {progressPct > 0 && (
          <div className="absolute bottom-0 inset-x-0 h-1 bg-black/70">
            <div
              className="h-full bg-[#E8A838] transition-all"
              style={{ width: `${progressPct}%` }}
            />
          </div>
        )}
      </div>

      {/* Title & Compact Metadata */}
      <div className="mt-2.5 px-0.5 space-y-1 min-w-0">
        <div className="text-[13.5px] leading-snug font-semibold text-slate-100 group-hover:text-[#F2B84B] transition-colors line-clamp-2">
          {item.title}
        </div>
        <div className="text-[11.5px] text-slate-400 truncate flex items-center gap-1.5">
          {item.year > 0 && <span className="tabular-nums shrink-0">{item.year}</span>}
          {item.type === 'SERIES' && item.episodes_count > 0 && (
            <>
              {item.year > 0 && <span aria-hidden="true">·</span>}
              <span className="tabular-nums shrink-0">{item.episodes_count} сер.</span>
            </>
          )}
          {secondaryMeta && (
            <>
              {(item.year > 0 || (item.type === 'SERIES' && item.episodes_count > 0)) && (
                <span aria-hidden="true">·</span>
              )}
              <span className="truncate">{secondaryMeta}</span>
            </>
          )}
          {item.web_list_status !== 'NONE' && (
            <>
              <span aria-hidden="true">·</span>
              <span className="text-[#F2B84B] font-medium shrink-0">
                {LIST_STATUS_LABELS[item.web_list_status]}
              </span>
            </>
          )}
        </div>
      </div>
    </button>
  );
}

export function MediaCardSkeleton() {
  return (
    <div className="flex flex-col animate-pulse" aria-hidden="true">
      <div className="aspect-[2/3] w-full rounded-2xl bg-[#181C23] border border-white/[0.05]" />
      <div className="mt-2.5 px-0.5 space-y-1.5">
        <div className="h-3.5 w-4/5 rounded bg-[#181C23]" />
        <div className="h-3 w-1/2 rounded bg-[#181C23]/80" />
      </div>
    </div>
  );
}
