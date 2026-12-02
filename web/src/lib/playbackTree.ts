import type {
  AudioGroupNode,
  ContentKind,
  PlaybackOptionsTree,
  QualityTierNode,
  QualityVariantItem,
  ResolvedPlayback,
  StreamVariantNode,
  TitleDetail,
  TorrentCandidate,
  TorrentFileNode,
} from '../types';

export const REMUX_BUSY_TOAST =
  'Сервер занят перекодированием другого потока, попробуйте через пару секунд';
export const FAILOVER_SWITCHING_TOAST = 'Источник недоступен, переключаю на резерв…';

export type FailoverDecision =
  | {
      action: 'switch_variant';
      variantId: string;
      resolutionHeight?: number;
      transport: 'http' | 'torrent';
      reason: 'same_voiceover_http' | 'any_http' | 'torrent_fallback';
    }
  | {
      action: 'fetch_torrents';
      reason: 'anime_torrent_fallback';
    }
  | {
      action: 'exhausted';
      reason: 'no_candidates';
    };

export function qualityLabelFromHeight(height: number | undefined | null): string {
  const h = Number(height || 0);
  if (h >= 2160) return '4K';
  if (h >= 1080) return '1080p';
  if (h >= 720) return '720p';
  if (h >= 480) return '480p';
  if (h > 0) return `${h}p`;
  return 'Auto';
}

/**
 * Normalize server `playback_options` OR synthesize a compatible 2-step tree
 * from legacy `available_audio` + `quality_variants` so player UI always renders
 * "Озвучка / Субтитры -> Качество -> Раздачи".
 */
export function normalizePlaybackOptionsTree(
  playback: ResolvedPlayback | null,
): PlaybackOptionsTree | null {
  if (!playback) return null;
  if (playback.playback_options && playback.playback_options.voiceovers.length > 0) {
    return playback.playback_options;
  }

  const variants: QualityVariantItem[] = playback.quality_variants || [];
  if (variants.length === 0 && (!playback.available_audio || playback.available_audio.length === 0)) {
    return playback.playback_options ?? null;
  }

  const groupMap = new Map<string, { meta: AudioGroupNode; items: QualityVariantItem[] }>();
  const ensureGroup = (
    audioId: string,
    studioKey: string,
    studioName: string,
    audioLabel: string,
    audioType: 'DUB' | 'SUB' | 'ORIGINAL',
    lang?: string,
  ) => {
    let entry = groupMap.get(audioId);
    if (!entry) {
      entry = {
        meta: {
          audio_id: audioId,
          studio_key: studioKey,
          studio_name: studioName,
          audio_label: audioLabel,
          audio_type: audioType,
          language: lang || (audioType === 'ORIGINAL' ? 'orig' : 'ru'),
          is_selected:
            (playback.selected_studio_key && playback.selected_studio_key === studioKey) ||
            (playback.selected_studio === studioName && playback.selected_audio_type === audioType),
          best_variant_id: '',
          transports: [],
          max_height: 0,
          qualities: [],
        },
        items: [],
      };
      groupMap.set(audioId, entry);
    }
    return entry;
  };

  for (const tr of playback.available_audio || []) {
    const key = tr.studio_key || `${tr.studio_name}::${tr.audio_type}`;
    const audioId = tr.audio_id || `${tr.audio_type}:${key}`;
    const entry = ensureGroup(
      audioId,
      key,
      tr.studio_name,
      tr.audio_label,
      tr.audio_type,
      tr.lang,
    );
    if (tr.best_variant_id) entry.meta.best_variant_id = tr.best_variant_id;
    if (tr.transports && tr.transports.length > 0) {
      entry.meta.transports = [...tr.transports];
    }
  }

  for (let i = 0; i < variants.length; i += 1) {
    const v = variants[i];
    const studioName = v.studio_name || playback.selected_studio || 'Озвучка';
    const audioType = v.audio_type || playback.selected_audio_type || 'DUB';
    const studioKey = v.studio_key || `${studioName}::${audioType}`;
    const audioId = v.audio_id || `${audioType}:${studioKey}`;
    const entry = ensureGroup(
      audioId,
      studioKey,
      studioName,
      v.audio_label || studioName,
      audioType,
    );
    entry.items.push(v);
  }

  const voiceovers: AudioGroupNode[] = [];
  for (const { meta, items } of groupMap.values()) {
    const byHeight = new Map<number, StreamVariantNode[]>();
    const transportSet = new Set<'http' | 'torrent'>(meta.transports);
    for (let idx = 0; idx < items.length; idx += 1) {
      const it = items[idx];
      const h = Number(it.resolution_height || it.height || 720);
      const tp: 'http' | 'torrent' = it.transport === 'torrent' ? 'torrent' : 'http';
      transportSet.add(tp);
      const vid = it.variant_id || `${meta.audio_id}_${h}_${idx}`;
      const rel: StreamVariantNode = {
        variant_id: vid,
        transport: tp,
        source_id: it.source_id || '',
        source_name: it.source_name || (tp === 'torrent' ? 'Торрент' : 'HTTP'),
        provider_key: tp === 'torrent' ? 'torrent' : 'http',
        tracker: tp === 'torrent' ? it.source_name || '' : '',
        quality: it.quality || qualityLabelFromHeight(h),
        resolution_height: h,
        video_codecs: it.video_codecs || [],
        container: it.container || '',
        seeders: Number(it.seeders || 0),
        size_label: it.size_label || '',
        info_hash: it.info_hash ?? null,
        file_idx: it.file_idx ?? null,
        raw_title: it.title || it.label || '',
        is_active: Boolean(it.is_active || vid === playback.selected_variant_id),
        browser_compatible: true,
        needs_audio_remux: tp === 'torrent' && String(it.container || '').toLowerCase() === 'mkv',
      };
      const arr = byHeight.get(h) || [];
      arr.push(rel);
      byHeight.set(h, arr);
    }

    const heights = [...byHeight.keys()].sort((a, b) => b - a);
    const qualities: QualityTierNode[] = heights.map((h) => {
      const rels = byHeight.get(h) || [];
      return {
        height: h,
        quality_label: qualityLabelFromHeight(h),
        is_selected: meta.is_selected && Number(playback.resolution_height || 0) === h,
        best_variant_id: rels[0]?.variant_id || meta.best_variant_id,
        releases: rels,
      };
    });

    meta.qualities = qualities;
    meta.max_height = heights[0] || 0;
    meta.transports = [...transportSet];
    if (!meta.best_variant_id) {
      meta.best_variant_id = qualities[0]?.best_variant_id || '';
    }
    voiceovers.push(meta);
  }

  const allRels = voiceovers.flatMap((v) => v.qualities.flatMap((q) => q.releases));
  const torRels = allRels.filter((r) => r.transport === 'torrent');
  const httpRels = allRels.filter((r) => r.transport === 'http');

  return {
    strategy: playback.playback_options?.strategy || 'hybrid',
    torrents_enabled: Boolean(playback.playback_options?.torrents_enabled || torRels.length > 0),
    torrents_searched: Boolean(playback.playback_options?.torrents_searched || torRels.length > 0),
    can_search_torrents: Boolean(playback.playback_options?.can_search_torrents),
    selected_variant_id: playback.selected_variant_id || '',
    selected_audio_id:
      voiceovers.find((v) => v.is_selected)?.audio_id || voiceovers[0]?.audio_id || '',
    selected_studio_key: playback.selected_studio_key || '',
    selected_transport: playback.transport === 'torrent' ? 'torrent' : 'http',
    selected_resolution: Number(playback.resolution_height || 0),
    total_variants: allRels.length,
    transports_summary: {
      torrent: {
        count: torRels.length,
        best_variant_id: torRels[0]?.variant_id || null,
        max_height: torRels.reduce((m, r) => Math.max(m, r.resolution_height), 0),
        max_seeders: torRels.reduce((m, r) => Math.max(m, r.seeders), 0),
      },
      http: {
        count: httpRels.length,
        best_variant_id: httpRels[0]?.variant_id || null,
        max_height: httpRels.reduce((m, r) => Math.max(m, r.resolution_height), 0),
      },
    },
    voiceovers,
  };
}

interface CandidateFlat {
  variantId: string;
  transport: 'http' | 'torrent';
  audioId: string;
  studioKey: string;
  resolutionHeight: number;
  seeders: number;
  score: number;
  browserCompatible: boolean;
}

function collectFlatCandidates(playback: ResolvedPlayback): CandidateFlat[] {
  const seen = new Set<string>();
  const out: CandidateFlat[] = [];
  const tree = playback.playback_options;

  if (tree && tree.voiceovers.length > 0) {
    for (const vo of tree.voiceovers) {
      for (const tier of vo.qualities) {
        for (const rel of tier.releases) {
          if (!rel.variant_id || seen.has(rel.variant_id)) continue;
          seen.add(rel.variant_id);
          out.push({
            variantId: rel.variant_id,
            transport: rel.transport === 'torrent' ? 'torrent' : 'http',
            audioId: vo.audio_id,
            studioKey: vo.studio_key,
            resolutionHeight: Number(rel.resolution_height || tier.height || 0),
            seeders: Number(rel.seeders || 0),
            score: Number(rel.score ?? 0),
            browserCompatible:
              rel.browser_compatible !== undefined
                ? Boolean(rel.browser_compatible)
                : !rel.is_dv_p5 && !rel.is_hi10p && !rel.web_compat_warning,
          });
        }
      }
    }
  }

  for (const v of playback.quality_variants || []) {
    if (!v.variant_id || seen.has(v.variant_id)) continue;
    seen.add(v.variant_id);
    out.push({
      variantId: v.variant_id,
      transport: v.transport === 'torrent' ? 'torrent' : 'http',
      audioId: v.audio_id || '',
      studioKey: v.studio_key || '',
      resolutionHeight: Number(v.resolution_height || v.height || 0),
      seeders: Number(v.seeders || 0),
      score: 0,
      browserCompatible: true,
    });
  }

  return out;
}

/**
 * Smart multi-variant auto-failover picker:
 * 1. Another untried HTTP mirror with the same voiceover (`audio_id` / `studio_key`)
 * 2. Any other untried HTTP variant
 * 3. Untried torrent variant (preferring same voiceover, browser-compatible, higher score/seeders)
 * 4. For ANIME/DONGHUA when torrents haven't been queried yet, trigger `include_torrents: true`
 * 5. Exhausted
 */
export function pickNextFailoverCandidate(
  playback: ResolvedPlayback | null,
  triedVariantIds: ReadonlySet<string>,
  contentKind?: ContentKind | string | null,
  alreadyRequestedTorrents = false,
): FailoverDecision {
  if (!playback) {
    return { action: 'exhausted', reason: 'no_candidates' };
  }

  const currentId = playback.selected_variant_id || '';
  const currentAudioId = playback.playback_options?.selected_audio_id || '';
  const currentStudioKey =
    playback.playback_options?.selected_studio_key || playback.selected_studio_key || '';

  const untried = collectFlatCandidates(playback).filter(
    (c) => c.variantId !== currentId && !triedVariantIds.has(c.variantId),
  );

  const isSameVoiceover = (c: CandidateFlat): boolean => {
    if (currentAudioId && c.audioId && c.audioId === currentAudioId) return true;
    if (currentStudioKey && c.studioKey && c.studioKey === currentStudioKey) return true;
    return false;
  };

  const rankHttp = (a: CandidateFlat, b: CandidateFlat) =>
    Number(b.browserCompatible) - Number(a.browserCompatible) ||
    b.score - a.score ||
    b.resolutionHeight - a.resolutionHeight;

  const rankTorrent = (a: CandidateFlat, b: CandidateFlat) =>
    Number(isSameVoiceover(b)) - Number(isSameVoiceover(a)) ||
    Number(b.browserCompatible) - Number(a.browserCompatible) ||
    b.score - a.score ||
    b.seeders - a.seeders ||
    b.resolutionHeight - a.resolutionHeight;

  // 1. Another HTTP mirror with the same voiceover
  const sameVoHttp = untried.filter((c) => c.transport === 'http' && isSameVoiceover(c)).sort(rankHttp);
  if (sameVoHttp.length > 0) {
    return {
      action: 'switch_variant',
      variantId: sameVoHttp[0].variantId,
      resolutionHeight: sameVoHttp[0].resolutionHeight || undefined,
      transport: 'http',
      reason: 'same_voiceover_http',
    };
  }

  // 2. Any other working HTTP variant
  const anyHttp = untried.filter((c) => c.transport === 'http').sort(rankHttp);
  if (anyHttp.length > 0) {
    return {
      action: 'switch_variant',
      variantId: anyHttp[0].variantId,
      resolutionHeight: anyHttp[0].resolutionHeight || undefined,
      transport: 'http',
      reason: 'any_http',
    };
  }

  // 3. Any untried torrent variant
  const torrentCandidates = untried.filter((c) => c.transport === 'torrent').sort(rankTorrent);
  if (torrentCandidates.length > 0) {
    return {
      action: 'switch_variant',
      variantId: torrentCandidates[0].variantId,
      resolutionHeight: torrentCandidates[0].resolutionHeight || undefined,
      transport: 'torrent',
      reason: 'torrent_fallback',
    };
  }

  // 4. For ANIME/DONGHUA (or direct_first strategy), auto-request torrents when Wave 2 wasn't run yet
  const opts = playback.playback_options;
  const isAnimeOrDonghua =
    contentKind === 'ANIME' ||
    contentKind === 'DONGHUA' ||
    opts?.strategy === 'direct_first';
  const torrentsNotYetLoaded =
    opts != null
      ? opts.torrents_enabled && !opts.torrents_searched
      : Boolean(isAnimeOrDonghua);

  if (isAnimeOrDonghua && torrentsNotYetLoaded && !alreadyRequestedTorrents) {
    return {
      action: 'fetch_torrents',
      reason: 'anime_torrent_fallback',
    };
  }

  return { action: 'exhausted', reason: 'no_candidates' };
}

export function sortTitleSeasons(
  seasons: TitleDetail['seasons'] | null | undefined,
): TitleDetail['seasons'] {
  if (!seasons || seasons.length === 0) return [];
  return [...seasons]
    .sort((a, b) => {
      const aSpec = Number(a.season_number) === 0 ? 1 : 0;
      const bSpec = Number(b.season_number) === 0 ? 1 : 0;
      if (aSpec !== bSpec) return aSpec - bSpec;
      return Number(a.season_number) - Number(b.season_number);
    })
    .map((s) => ({
      ...s,
      episodes: [...(s.episodes || [])].sort(
        (a, b) => Number(a.episode_number) - Number(b.episode_number),
      ),
    }));
}

export function countTitleEpisodes(
  seasons: TitleDetail['seasons'] | null | undefined,
  fallbackCount: number = 0,
): number {
  if (!seasons || seasons.length === 0) return fallbackCount;
  const mainSeasons = seasons.filter((s) => Number(s.season_number) > 0);
  const targetSeasons = mainSeasons.length > 0 ? mainSeasons : seasons;
  return targetSeasons.reduce((sum, s) => sum + (s.episodes?.length || 0), 0);
}

/**
 * Find a matching video file inside an already-mounted multi-file torrent pack
 * so episode switching (Next/Prev or Episodes Drawer) happens instantaneously
 * inside TorrServer without re-searching trackers.
 */
export function findMatchingTorrentPackFile(
  files: TorrentFileNode[] | null | undefined,
  target: {
    episodeId?: string | null;
    seasonNumber?: number | null;
    episodeNumber?: number | null;
    absoluteEpisode?: number | null;
  },
): TorrentFileNode | null {
  if (!files || files.length === 0) return null;
  const videoFiles = files.filter((f) => f.is_video !== false);
  const pool = videoFiles.length > 0 ? videoFiles : files;

  // Priority 1: explicit server-provided matched_episode_id
  if (target.episodeId) {
    const exactId = pool.find((f) => f.matched_episode_id && f.matched_episode_id === target.episodeId);
    if (exactId) return exactId;
  }

  const targetEp = target.episodeNumber != null ? Number(target.episodeNumber) : null;
  const targetSeason = target.seasonNumber != null ? Number(target.seasonNumber) : null;
  const targetAbsEp = target.absoluteEpisode != null ? Number(target.absoluteEpisode) : null;
  if (targetEp == null || !Number.isFinite(targetEp) || targetEp <= 0) return null;

  const hasTargetSeasonTag =
    targetSeason != null && targetSeason > 0 && pool.some((f) => f.season === targetSeason);

  // Priority 2: exact (season, episode)
  if (targetSeason != null) {
    const exactSE = pool.find(
      (f) => f.season != null && f.episode != null && f.season === targetSeason && f.episode === targetEp,
    );
    if (exactSE) return exactSE;
  }

  // Priority 2b: continuous multi-season pack (e.g. S02E01 -> Ep 13)
  if (
    !hasTargetSeasonTag &&
    targetSeason != null &&
    targetSeason > 1 &&
    targetAbsEp != null &&
    Number.isFinite(targetAbsEp) &&
    targetAbsEp > targetEp
  ) {
    const absStructured = pool.find(
      (f) => f.episode != null && f.episode === targetAbsEp && (f.season == null || f.season <= 1),
    );
    if (absStructured) return absStructured;
    const paddedAbs = String(targetAbsEp).padStart(2, '0');
    const absERegex = new RegExp(`(?:^|[^0-9a-z])(?:E|EP|Episode|Серия)[._\\s-]*0?${targetAbsEp}(?:[^0-9]|$)`, 'i');
    const absDashRegex = new RegExp(`(?:\\s-\\s|\\[)${paddedAbs}(?:\\s|\\]|\\.|v\\d)`, 'i');
    const absByName = pool.find((f) => absERegex.test(f.name || f.path) || absDashRegex.test(f.name || f.path));
    if (absByName) return absByName;
  }

  // Priority 3: single-season / absolute episode match when season is 1 or unspecified on files
  const distinctSeasons = new Set(pool.map((f) => f.season).filter((s) => s != null));
  const packIsSingleSeason = distinctSeasons.size === 0 || (distinctSeasons.size === 1 && (targetSeason == null || distinctSeasons.has(targetSeason)));
  if (packIsSingleSeason || targetSeason === 1 || targetSeason == null) {
    const epMatch = pool.find(
      (f) =>
        f.episode != null &&
        f.episode === targetEp &&
        (f.season == null || targetSeason == null || f.season === targetSeason),
    );
    if (epMatch) return epMatch;
  }

  // Priority 4: lightweight filename SxxExx / E01 / - 05 fallback if backend didn't populate season/episode
  const paddedEp = String(targetEp).padStart(2, '0');
  const sRegex =
    targetSeason != null
      ? new RegExp(`(?:^|[^0-9])S0?${targetSeason}[._\\s-]*E0?${targetEp}(?:[^0-9]|$)`, 'i')
      : null;
  const eRegex = new RegExp(`(?:^|[^0-9a-z])(?:E|EP|Episode|Серия)[._\\s-]*0?${targetEp}(?:[^0-9]|$)`, 'i');
  const dashEpRegex = new RegExp(`(?:\\s-\\s|\\[)${paddedEp}(?:\\s|\\]|\\.|v\\d)`, 'i');

  if (sRegex) {
    const byS = pool.find((f) => sRegex.test(f.name || f.path));
    if (byS) return byS;
  }
  if (packIsSingleSeason) {
    const byE = pool.find((f) => eRegex.test(f.name || f.path) || dashEpRegex.test(f.name || f.path));
    if (byE) return byE;
  }

  return null;
}

export interface GroupedTorrentQualityTier {
  height: number;
  qualityLabel: string;
  items: TorrentCandidate[];
  maxSeeders: number;
}

export interface GroupedTorrentVoiceover {
  key: string;
  label: string;
  audioMode?: string;
  totalReleases: number;
  maxSeeders: number;
  maxHeight: number;
  qualities: GroupedTorrentQualityTier[];
}

/**
 * Group flat TorrentCandidate list on TitleDetailPage into "Озвучка -> Качество -> Раздачи".
 */
export function groupTorrentCandidatesByVoiceover(
  candidates: TorrentCandidate[],
): GroupedTorrentVoiceover[] {
  const voMap = new Map<
    string,
    {
      label: string;
      audioMode?: string;
      byHeight: Map<number, TorrentCandidate[]>;
      maxSeeders: number;
      maxHeight: number;
      totalReleases: number;
    }
  >();

  for (const cand of candidates) {
    const studioName = (cand.audio_studio_name || '').trim();
    const firstTag = (cand.audio_tags || []).find(
      (t) => t && t !== 'RAW / Original' && t !== 'Sub',
    );
    const label = cand.is_raw_original
      ? studioName || 'Оригинал / RAW'
      : studioName || firstTag || (cand.audio_tags?.includes('Sub') ? 'Субтитры' : 'Другие / без метки озвучки');
    const key = (cand.audio_studio_key || label.toLowerCase()).trim();

    let bucket = voMap.get(key);
    if (!bucket) {
      bucket = {
        label,
        audioMode: cand.audio_mode,
        byHeight: new Map(),
        maxSeeders: 0,
        maxHeight: 0,
        totalReleases: 0,
      };
      voMap.set(key, bucket);
    }
    const h = Number(cand.resolution_height || 0);
    const arr = bucket.byHeight.get(h) || [];
    arr.push(cand);
    bucket.byHeight.set(h, arr);
    bucket.totalReleases += 1;
    bucket.maxSeeders = Math.max(bucket.maxSeeders, Number(cand.seeders || 0));
    bucket.maxHeight = Math.max(bucket.maxHeight, h);
  }

  const groups: GroupedTorrentVoiceover[] = [];
  for (const [key, b] of voMap.entries()) {
    const heights = [...b.byHeight.keys()].sort((a, c) => c - a);
    const qualities: GroupedTorrentQualityTier[] = heights.map((h) => {
      const items = [...(b.byHeight.get(h) || [])].sort(
        (x, y) => Number(y.seeders || 0) - Number(x.seeders || 0) || y.size_bytes - x.size_bytes,
      );
      return {
        height: h,
        qualityLabel: qualityLabelFromHeight(h),
        items,
        maxSeeders: items.reduce((m, it) => Math.max(m, Number(it.seeders || 0)), 0),
      };
    });
    groups.push({
      key,
      label: b.label,
      audioMode: b.audioMode,
      totalReleases: b.totalReleases,
      maxSeeders: b.maxSeeders,
      maxHeight: b.maxHeight,
      qualities,
    });
  }

  groups.sort((a, b) => b.maxSeeders - a.maxSeeders || b.maxHeight - a.maxHeight);
  return groups;
}

export function formatReleaseTechSummary(rel: StreamVariantNode): string[] {
  const tokens: string[] = [];
  if (rel.source_type && rel.source_type !== 'UNKNOWN') {
    tokens.push(rel.source_type);
  }
  if (rel.video_codec && rel.video_codec !== 'UNKNOWN') {
    const bit = rel.bit_depth && rel.bit_depth >= 10 ? ` ${rel.bit_depth}-bit` : '';
    tokens.push(`${rel.video_codec}${bit}`);
  } else if (rel.video_codecs && rel.video_codecs.length > 0) {
    tokens.push(rel.video_codecs.slice(0, 2).join('/'));
  }
  const hdrList = rel.hdr_formats && rel.hdr_formats.length > 0 ? rel.hdr_formats : rel.hdr || [];
  if (hdrList.length > 0) {
    tokens.push(hdrList.slice(0, 2).join('+'));
  }
  return tokens;
}
