import { ChangeEvent, MouseEvent, PointerEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Hls from 'hls.js';
import {
  Cast,
  Check,
  Copy,
  Download,
  ExternalLink,
  FastForward,
  HardDrive,
  ListVideo,
  Maximize,
  Minimize,
  Pause,
  PictureInPicture2,
  Play,
  Settings,
  SkipBack,
  SkipForward,
  Subtitles,
  Volume1,
  Volume2,
  VolumeX,
  X,
} from 'lucide-react';
import { api, formatDuration } from '../lib/api';
import type {
  AudioTrack,
  DeviceInfo,
  QualityVariantItem,
  ResolvedPlayback,
  SubtitleTrack,
  TitleDetail,
  TorrentCandidate,
  TorrentResolveResult,
  TorrServerFile,
} from '../types';

export interface TorrentPlayerLaunchData {
  resolved: TorrentResolveResult;
  titleId: string;
  displayTitle: string;
  displaySubtitle: string;
  candidate: TorrentCandidate;
  season?: number;
  episode?: number;
  episodeId?: string;
  resumePositionSec?: number;
}

interface VideoPlayerModalProps {
  /** Either VOD playback request (titleId + episodeId), live TV stream, or TorrServer stream */
  mode: 'vod' | 'live' | 'torrent';
  titleId?: string;
  episodeId?: string;
  initialStudio?: string;
  initialAudioType?: 'DUB' | 'SUB' | 'ORIGINAL';
  profileId?: string;
  liveChannel?: {
    channel_id: string;
    name: string;
    stream_url: string;
    current_program?: string | null;
  };
  torrentData?: TorrentPlayerLaunchData;
  onClose: () => void;
  onProgressSaved?: () => void;
}

interface ParsedCue {
  start: number;
  end: number;
  text: string;
}

const SPEEDS = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0];
const QUALITIES = [2160, 1080, 720, 480];
const FRAME_STEP_SEC = 1 / 24;

function parseTimestampSec(raw: string): number | null {
  const cleaned = raw.trim().replace(',', '.');
  const parts = cleaned.split(':');
  if (parts.length < 2 || parts.length > 3) return null;
  const nums = parts.map((p) => Number(p));
  if (nums.some((n) => !Number.isFinite(n))) return null;
  if (nums.length === 3) {
    return nums[0] * 3600 + nums[1] * 60 + nums[2];
  }
  return nums[0] * 60 + nums[1];
}

function parseSubtitleText(content: string): ParsedCue[] {
  const normalized = content.replace(/\r\n/g, '\n').replace(/\r/g, '\n').replace(/^\uFEFF/, '');
  const blocks = normalized.split(/\n{2,}/);
  const cues: ParsedCue[] = [];
  for (const block of blocks) {
    const lines = block
      .split('\n')
      .map((l) => l.trimEnd())
      .filter((l) => l.length > 0);
    if (lines.length === 0) continue;
    let timeIdx = lines.findIndex((l) => l.includes('-->'));
    if (timeIdx === -1) continue;
    const timingLine = lines[timeIdx];
    const [left, rightFull] = timingLine.split('-->');
    if (!left || !rightFull) continue;
    const right = rightFull.trim().split(/\s+/)[0];
    const start = parseTimestampSec(left);
    const end = parseTimestampSec(right);
    if (start == null || end == null || end <= start) continue;
    const bodyLines = lines.slice(timeIdx + 1);
    if (bodyLines.length === 0) continue;
    const cleanText = bodyLines
      .join('\n')
      .replace(/<[^>]+>/g, '')
      .trim();
    if (cleanText) {
      cues.push({ start, end, text: cleanText });
    }
  }
  return cues;
}

function formatTimecodeDetailed(sec: number): string {
  const clamped = Math.max(0, sec);
  const totalMs = Math.round(clamped * 1000);
  const ms = totalMs % 1000;
  const whole = Math.floor(totalMs / 1000);
  const h = Math.floor(whole / 3600);
  const m = Math.floor((whole % 3600) / 60);
  const s = whole % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(s).padStart(2, '0');
  const mmm = String(ms).padStart(3, '0');
  return h > 0 ? `${h}:${mm}:${ss}.${mmm}` : `${mm}:${ss}.${mmm}`;
}

export function VideoPlayerModal({
  mode,
  titleId,
  episodeId,
  initialStudio,
  initialAudioType,
  profileId = 'prof_main_web',
  liveChannel,
  torrentData,
  onClose,
  onProgressSaved,
}: VideoPlayerModalProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const progressBarRef = useRef<HTMLDivElement | null>(null);
  const hlsRef = useRef<Hls | null>(null);
  const lastSavedSecRef = useRef<number>(0);
  const completed85Ref = useRef<string | null>(null);
  const hudTimerRef = useRef<number | null>(null);

  // Stable mirrors so interval/keydown/media listeners never re-create on every tick
  const currentTimeRef = useRef<number>(0);
  const durationRef = useRef<number>(0);
  const playbackRef = useRef<ResolvedPlayback | null>(null);
  const speedRef = useRef<number>(1.0);
  const volumeRef = useRef<number>(1.0);
  const mutedRef = useRef<boolean>(false);
  const localSubUrlRef = useRef<string | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  // Decode fallback bookkeeping (per variant / per remux attempt)
  const triedRemuxRef = useRef<Set<string>>(new Set());
  const triedVariantRef = useRef<Set<string>>(new Set());

  // Gesture refs (2x hold & single-vs-double-click isolation)
  const holdTimerRef = useRef<number | null>(null);
  const isHolding2xRef = useRef<boolean>(false);
  const prevSpeedBeforeHoldRef = useRef<number>(1.0);
  const spacePressedAtRef = useRef<number | null>(null);
  const pointerDownAtRef = useRef<number | null>(null);
  const singleClickTimerRef = useRef<number | null>(null);

  const [activeTitleId, setActiveTitleId] = useState<string>(titleId || '');
  const [currentEpId, setCurrentEpId] = useState<string>(episodeId || '');
  const [titleDetail, setTitleDetail] = useState<TitleDetail | null>(null);
  const [drawerSeasonNum, setDrawerSeasonNum] = useState<number>(1);
  const [episodesDrawerOpen, setEpisodesDrawerOpen] = useState(false);
  const activeEpisodeItemRef = useRef<HTMLButtonElement | null>(null);

  const prefStorageKey = activeTitleId ? `beacon_player_pref_${profileId}_${activeTitleId}` : null;
  const savedPref = useMemo(() => {
    if (!prefStorageKey) return null;
    try {
      const raw = localStorage.getItem(prefStorageKey);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return typeof parsed === 'object' && parsed !== null ? parsed : null;
    } catch {
      return null;
    }
  }, [prefStorageKey]);

  const [selectedStudio, setSelectedStudio] = useState<string | undefined>(
    initialStudio || savedPref?.studio || undefined,
  );
  const [selectedAudioType, setSelectedAudioType] = useState<'DUB' | 'SUB' | 'ORIGINAL' | undefined>(
    initialAudioType || savedPref?.audioType || undefined,
  );
  const [quality, setQuality] = useState<number>(
    typeof savedPref?.quality === 'number' && QUALITIES.includes(savedPref.quality)
      ? savedPref.quality
      : 1080,
  );
  const [playback, setPlayback] = useState<ResolvedPlayback | null>(null);
  const [loading, setLoading] = useState<boolean>(mode === 'vod');
  const [streamError, setStreamError] = useState<string | null>(null);

  const [playing, setPlaying] = useState(false);
  const [muted, setMuted] = useState(false);
  const [volume, setVolume] = useState(1.0);
  const [currentTime, setCurrentTime] = useState(0);
  const [duration, setDuration] = useState(0);
  const [speed, setSpeed] = useState(1.0);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [hudVisible, setHudVisible] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [isScrubbing, setIsScrubbing] = useState(false);
  const [castDevices, setCastDevices] = useState<DeviceInfo[]>([]);
  const [sendingTv, setSendingTv] = useState(false);

  const [autoSkipCredits, setAutoSkipCredits] = useState(true);
  const [autoNextEpisode, setAutoNextEpisode] = useState(true);
  const [rollingCache, setRollingCache] = useState<boolean>(() => {
    try { return localStorage.getItem('beacon_rolling_cache') === '1'; } catch { return false; }
  });
  useEffect(() => { try { localStorage.setItem('beacon_rolling_cache', rollingCache ? '1' : '0'); } catch {} }, [rollingCache]);
  const [toastText, setToastText] = useState<string | null>(null);
  const [holdBadgeActive, setHoldBadgeActive] = useState(false);

  // Progress bar hover / drag timestamp preview
  const [hoverSec, setHoverSec] = useState<number | null>(null);
  const [hoverPct, setHoverPct] = useState<number>(0);

  // Subtitles state (server tracks + local VTT/SRT upload)
  const [localSubTrack, setLocalSubTrack] = useState<SubtitleTrack | null>(null);
  const [selectedSubId, setSelectedSubId] = useState<string>('off');
  const [parsedCues, setParsedCues] = useState<ParsedCue[]>([]);
  const [subFontSize, setSubFontSize] = useState<number>(20);
  const [subBgOpacity, setSubBgOpacity] = useState<number>(0.65);
  const [subOffsetSec, setSubOffsetSec] = useState<number>(0);

  // Manual offline cache action state
  const [cacheBusy, setCacheBusy] = useState(false);

  // TorrServer torrent streaming state
  const [torrentResolved, setTorrentResolved] = useState<TorrentResolveResult | null>(
    torrentData?.resolved ?? null,
  );
  const [torrentFileId, setTorrentFileId] = useState<number>(
    torrentData?.resolved.selected_file_id ?? 1,
  );
  const [useAudioRemux, setUseAudioRemux] = useState<boolean>(false);
  const [torrentSwitching, setTorrentSwitching] = useState<boolean>(false);
  const [torrentFilesDrawerOpen, setTorrentFilesDrawerOpen] = useState<boolean>(false);
  const [externalMenuOpen, setExternalMenuOpen] = useState<boolean>(false);
  // Unified VOD player: TorrServer re-resolve when the user picks another file from a pack
  const [vodTorrentOverride, setVodTorrentOverride] = useState<TorrentResolveResult | null>(null);
  // Base offset (in seconds) when fragmented AAC remux is started from ?start=<sec>
  const [remuxBaseSec, setRemuxBaseSec] = useState<number>(0);
  const remuxBaseSecRef = useRef<number>(0);
  remuxBaseSecRef.current = remuxBaseSec;

  useEffect(() => {
    if (mode !== 'torrent' || !torrentData) return;
    setTorrentResolved(torrentData.resolved);
    setTorrentFileId(torrentData.resolved.selected_file_id);
    setUseAudioRemux(torrentData.resolved.stream_url.includes('/torrents/remux'));
    setStreamError(null);
    setLoading(false);
  }, [mode, torrentData]);

  const torrentVideoFiles: TorrServerFile[] = useMemo(() => {
    const allFiles =
      mode === 'torrent'
        ? torrentResolved?.files || []
        : vodTorrentOverride?.files || playback?.torrent_meta?.files || [];
    const vids = allFiles.filter((f) => f.is_video);
    return vids.length > 0 ? vids : allFiles;
  }, [mode, torrentResolved, vodTorrentOverride, playback?.torrent_meta]);

  const activeTorrentFile = useMemo(() => {
    const source =
      mode === 'torrent' ? torrentResolved : vodTorrentOverride || playback?.torrent_meta || null;
    const currentId =
      mode === 'torrent'
        ? torrentFileId
        : vodTorrentOverride?.selected_file_id ?? playback?.torrent_meta?.selected_file_id;
    return (
      source?.files.find((f) => f.id === currentId) ||
      source?.selected_file ||
      null
    );
  }, [mode, torrentResolved, torrentFileId, vodTorrentOverride, playback?.torrent_meta]);

  useEffect(() => {
    const td = Number(
      torrentResolved?.duration_sec ||
        torrentData?.resumePositionSec ? 0 : 0 ||
        0,
    );
    if (mode === 'torrent') {
      const d = Number(torrentResolved?.duration_sec || 0);
      if (d > 0) setDuration((prev) => (prev > 15 ? prev : d));
    }
  }, [mode, torrentResolved?.duration_sec]);

  useEffect(() => {
    if (mode === 'torrent' && titleDetail?.duration_minutes) {
      const d = titleDetail.duration_minutes * 60;
      setDuration((prev) => (prev > 15 ? prev : d));
    }
  }, [mode, titleDetail?.duration_minutes]);

  // Live refs so the single 2.5s HUD auto-hide timer never depends on currentTime
  const playingRef = useRef(playing);
  const settingsOpenRef = useRef(settingsOpen);
  const episodesDrawerOpenRef = useRef(episodesDrawerOpen);
  const isScrubbingRef = useRef(isScrubbing);
  const pendingSeekSecRef = useRef<number | null>(null);
  playingRef.current = playing;
  settingsOpenRef.current = settingsOpen;
  episodesDrawerOpenRef.current = episodesDrawerOpen;
  isScrubbingRef.current = isScrubbing;
  currentTimeRef.current = currentTime;
  durationRef.current = duration;
  playbackRef.current = playback;
  speedRef.current = speed;
  volumeRef.current = volume;
  mutedRef.current = muted;

  // Persist per-profile per-title voiceover and quality preference locally
  useEffect(() => {
    if (!prefStorageKey) return;
    try {
      localStorage.setItem(
        prefStorageKey,
        JSON.stringify({
          studio: selectedStudio,
          audioType: selectedAudioType,
          quality,
        }),
      );
    } catch {
      // ignore quota errors
    }
  }, [prefStorageKey, selectedStudio, selectedAudioType, quality]);

  const showToast = useCallback((msg: string, ms = 2200) => {
    setToastText(msg);
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    toastTimerRef.current = window.setTimeout(() => {
      toastTimerRef.current = null;
      setToastText((prev) => (prev === msg ? null : prev));
    }, ms);
  }, []);

  const clearHudTimer = useCallback(() => {
    if (hudTimerRef.current !== null) {
      window.clearTimeout(hudTimerRef.current);
      hudTimerRef.current = null;
    }
  }, []);

  const scheduleHudHide = useCallback(() => {
    clearHudTimer();
    if (
      playingRef.current &&
      !settingsOpenRef.current &&
      !episodesDrawerOpenRef.current &&
      !isScrubbingRef.current
    ) {
      hudTimerRef.current = window.setTimeout(() => {
        hudTimerRef.current = null;
        if (
          playingRef.current &&
          !settingsOpenRef.current &&
          !episodesDrawerOpenRef.current &&
          !isScrubbingRef.current
        ) {
          setHudVisible(false);
        }
      }, 2500);
    }
  }, [clearHudTimer]);

  const bumpHud = useCallback(() => {
    setHudVisible(true);
    scheduleHudHide();
  }, [scheduleHudHide]);

  // Single unified auto-hide effect (never resets on currentTime ticks)
  useEffect(() => {
    if (!playing || settingsOpen || episodesDrawerOpen || isScrubbing) {
      clearHudTimer();
      setHudVisible(true);
      return;
    }
    scheduleHudHide();
    return () => {
      clearHudTimer();
    };
  }, [playing, settingsOpen, episodesDrawerOpen, isScrubbing, clearHudTimer, scheduleHudHide]);

  const persistProgress = useCallback(
    async (forceCompleted = false) => {
      if (!((mode === 'vod') || (mode === 'torrent' && activeTitleId && currentEpId)) || !activeTitleId || !currentEpId) return;
      const vid = videoRef.current;
      // currentTime / duration live in refs so this callback never re-creates
      // (otherwise the 10s interval and keydown listener churn on every tick).
      const rawVidSec =
        vid && Number.isFinite(vid.currentTime) ? remuxBaseSecRef.current + vid.currentTime : currentTimeRef.current;
      const pos = Math.floor(rawVidSec);
      const dur = Math.floor(
        (vid && Number.isFinite(vid.duration) && vid.duration > 0
          ? vid.duration
          : durationRef.current || playbackRef.current?.duration_sec || 0) || 0,
      );
      if (!forceCompleted && Math.abs(pos - lastSavedSecRef.current) < 5 && pos < 5) return;
      lastSavedSecRef.current = pos;
      try {
        await api.saveCinemaProgress({
          title_id: activeTitleId,
          episode_id: currentEpId,
          position_sec: Math.max(0, pos),
          duration_sec: Math.max(0, dur),
          is_completed: forceCompleted,
          profile_id: profileId,
        });
        onProgressSaved?.();
      } catch {
        // non-blocking progress save
      }
    },
    [mode, activeTitleId, currentEpId, profileId, onProgressSaved],
  );

  // Load ONLY cast-enabled devices for Settings -> "Передать на устройство"
  useEffect(() => {
    if (mode !== 'vod') return;
    api
      .getDevices({ castOnly: true })
      .then((res) => setCastDevices((res.devices || []).filter((d) => d.allow_cast !== false)))
      .catch(() => setCastDevices([]));
  }, [mode]);

  // Load title detail (seasons, episodes, progress, cache badges, related seasons, server prefs)
  useEffect(() => {
    if (mode !== 'vod' || !activeTitleId) return;
    let active = true;
    api
      .getCinemaTitle(activeTitleId, profileId)
      .then((d) => {
        if (!active) return;
        setTitleDetail(d);
        const matchSeason = d.seasons.find((s) =>
          s.episodes.some((ep) => ep.episode_id === currentEpId),
        );
        if (matchSeason) {
          setDrawerSeasonNum(matchSeason.season_number);
        } else if (d.seasons.length > 0) {
          setDrawerSeasonNum(d.seasons[0].season_number);
        }
        if (d.title_pref?.max_height && QUALITIES.includes(d.title_pref.max_height)) {
          setQuality(d.title_pref.max_height);
        }
      })
      .catch(() => {
        // non-blocking for drawer
      });
    return () => {
      active = false;
    };
  }, [mode, activeTitleId, profileId]);

  // Sync active drawer season tab & auto-scroll to active episode when drawer opens
  useEffect(() => {
    if (!episodesDrawerOpen) return;
    if (titleDetail) {
      const matchSeason = titleDetail.seasons.find((s) =>
        s.episodes.some((ep) => ep.episode_id === currentEpId),
      );
      if (matchSeason) {
        setDrawerSeasonNum(matchSeason.season_number);
      }
    }
    const raf = window.requestAnimationFrame(() => {
      activeEpisodeItemRef.current?.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
    return () => window.cancelAnimationFrame(raf);
  }, [episodesDrawerOpen, currentEpId, titleDetail]);

  // Apply a resolved playback payload (initial load, explicit switches, auto-fallback)
  const applyPlayback = useCallback(
    (res: ResolvedPlayback) => {
      setPlayback(res);
      setSelectedStudio(res.selected_studio);
      setSelectedAudioType(res.selected_audio_type);
      if (res.disable_subtitles_default && !localSubTrack) {
        setSelectedSubId('off');
      }
      setDuration(res.duration_sec || (titleDetail?.duration_minutes ? titleDetail.duration_minutes * 60 : 0));
      // A fresh resolve invalidates the manual TorrServer file override
      setVodTorrentOverride(null);
      setUseAudioRemux(false);
      setRemuxBaseSec(0);
      setTorrentFilesDrawerOpen(false);
      if (res.selected_variant_id) triedVariantRef.current.add(res.selected_variant_id);
      setLoading(false);
    },
    [localSubTrack],
  );

  // Explicit single-shot variant switch (voiceover / quality / remux).
  // Called only from a user click or an auto-fallback — never from an effect,
  // so it cannot produce duplicate POST requests.
  const switchVariant = useCallback(
    async (opts: {
      variant_id?: string;
      studio_key?: string;
      max_height?: number;
      prefer_remux?: boolean;
      studio_name?: string;
      audio_type?: 'DUB' | 'SUB' | 'ORIGINAL';
    }): Promise<ResolvedPlayback | null> => {
      if (mode !== 'vod' || !activeTitleId || !currentEpId) return null;
      setLoading(true);
      setStreamError(null);
      try {
        const res = await api.resolveCinemaPlayback({
          title_id: activeTitleId,
          episode_id: currentEpId,
          studio_name:
            opts.variant_id || opts.studio_key ? undefined : opts.studio_name ?? selectedStudio,
          studio_key: opts.studio_key,
          variant_id: opts.variant_id,
          audio_type: opts.audio_type ?? selectedAudioType,
          max_height: opts.max_height ?? quality,
          prefer_remux: opts.prefer_remux,
          profile_id: profileId,
        });
        applyPlayback(res);
        return res;
      } catch (err) {
        setStreamError(err instanceof Error ? err.message : 'Не удалось переключить вариант');
        setLoading(false);
        return null;
      }
    },
    [
      mode,
      activeTitleId,
      currentEpId,
      selectedStudio,
      selectedAudioType,
      quality,
      profileId,
      applyPlayback,
    ],
  );

  // Initial resolve: only title / episode / profile changes trigger it.
  // Voiceover and quality now go through `switchVariant` (single explicit request).
  useEffect(() => {
    if (mode !== 'vod' || !activeTitleId || !currentEpId) return;
    let active = true;
    setLoading(true);
    setStreamError(null);
    completed85Ref.current = null;
    api
      .resolveCinemaPlayback({
        title_id: activeTitleId,
        episode_id: currentEpId,
        studio_name: selectedStudio,
        audio_type: selectedAudioType,
        max_height: quality,
        profile_id: profileId,
      })
      .then((res) => {
        if (!active) return;
        applyPlayback(res);
      })
      .catch((err) => {
        if (!active) return;
        setStreamError(err instanceof Error ? err.message : 'Не удалось получить поток');
        setLoading(false);
      });
    return () => {
      active = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode, activeTitleId, currentEpId, profileId]);

  // Unified torrent context: works for the expert TorrServer modal (mode="torrent")
  // and for the single VOD player that resolved a torrent variant (transport="torrent").
  const torrentCtx = useMemo(() => {
    if (mode === 'torrent') {
      if (!torrentResolved) return null;
      return {
        infoHash: torrentResolved.info_hash,
        files: torrentVideoFiles,
        selectedFileId: torrentResolved.selected_file_id,
        remuxUrl: torrentResolved.remux_url || null,
        ffmpegAvailable: torrentResolved.ffmpeg_available,
        isMkv: torrentResolved.is_mkv,
        externalLinks: (torrentResolved.external_links || {}) as Record<string, string>,
        remuxActive: useAudioRemux,
        isOverride: false,
      };
    }
    if (mode !== 'vod') return null;
    if (vodTorrentOverride) {
      return {
        infoHash: vodTorrentOverride.info_hash,
        files: torrentVideoFiles,
        selectedFileId: vodTorrentOverride.selected_file_id,
        remuxUrl: vodTorrentOverride.remux_url || null,
        ffmpegAvailable: vodTorrentOverride.ffmpeg_available,
        isMkv: vodTorrentOverride.is_mkv,
        externalLinks: (vodTorrentOverride.external_links || {}) as Record<string, string>,
        remuxActive: useAudioRemux,
        isOverride: true,
      };
    }
    if (playback?.transport !== 'torrent' || !playback.torrent_meta) return null;
    const tm = playback.torrent_meta;
    const streamIsRemux = /\/torrents\/remux/.test(playback.stream_url || '');
    return {
      infoHash: tm.info_hash,
      files: torrentVideoFiles,
      selectedFileId: tm.selected_file_id,
      remuxUrl: playback.remux_url || tm.remux_url || null,
      ffmpegAvailable: Boolean(tm.ffmpeg_available),
      isMkv: Boolean(tm.is_mkv),
      externalLinks: (tm.external_links || {}) as Record<string, string>,
      remuxActive: streamIsRemux || Boolean(tm.remux_active),
      isOverride: false,
    };
  }, [mode, torrentResolved, torrentVideoFiles, vodTorrentOverride, playback, useAudioRemux]);

  const isTorrentStream = mode === 'torrent' || playback?.transport === 'torrent';
  const torrentRemuxAvailable = Boolean(
    torrentCtx && torrentCtx.remuxUrl && (torrentCtx.isMkv || Boolean(torrentCtx.remuxUrl)),
  );

  const audioTracks: AudioTrack[] = useMemo(
    () => playback?.available_audio || [],
    [playback?.available_audio],
  );

  // Quality matrix of the currently selected voiceover (falls back to the full matrix)
  const studioQualityVariants: QualityVariantItem[] = useMemo(() => {
    const all = playback?.quality_variants || [];
    const key = playback?.selected_studio_key || '';
    const name = playback?.selected_studio || selectedStudio || '';
    const filtered = all.filter((v) =>
      key ? v.studio_key === key : Boolean(v.studio_name && v.studio_name === name),
    );
    const list = filtered.length > 0 ? filtered : all;
    return [...list].sort(
      (a, b) => Number(b.resolution_height || 0) - Number(a.resolution_height || 0),
    );
  }, [
    playback?.quality_variants,
    playback?.selected_studio_key,
    playback?.selected_studio,
    selectedStudio,
  ]);

  const currentEpisodeMeta = useMemo(
    () =>
      titleDetail?.seasons
        .flatMap((s) => s.episodes)
        .find((e) => e.episode_id === currentEpId) || null,
    [titleDetail, currentEpId],
  );

  const rawStreamUrl =
    mode === 'live'
      ? liveChannel?.stream_url || ''
      : mode === 'torrent'
        ? useAudioRemux && torrentResolved?.remux_url
          ? torrentResolved.remux_url
          : torrentResolved?.stream_url || torrentResolved?.proxy_stream_url || ''
        : vodTorrentOverride
          ? useAudioRemux && vodTorrentOverride.remux_url
            ? vodTorrentOverride.remux_url
            : vodTorrentOverride.proxy_stream_url || vodTorrentOverride.stream_url || ''
          : playback?.stream_url || '';

  const isRemuxStream = /\/torrents\/remux/.test(rawStreamUrl);
  const activeStreamUrl = useMemo(() => {
    if (!rawStreamUrl) return '';
    if (!isRemuxStream || remuxBaseSec <= 0) return rawStreamUrl;
    const sep = rawStreamUrl.includes('?') ? '&' : '?';
    return `${rawStreamUrl}${sep}start=${Math.floor(remuxBaseSec)}`;
  }, [rawStreamUrl, isRemuxStream, remuxBaseSec]);

  const handleSwitchTorrentFile = useCallback(
    async (file: TorrServerFile) => {
      if (mode !== 'torrent' || !torrentData) return;
      setTorrentSwitching(true);
      setStreamError(null);
      try {
        const res = await api.resolveTorrentPlayback({
          link:
            torrentData.candidate.link ||
            torrentData.candidate.magnet ||
            torrentData.candidate.torrent_url ||
            torrentResolved?.info_hash ||
            torrentData.candidate.info_hash ||
            '',
          title_id: torrentData.titleId,
          title: torrentData.displayTitle,
          selected_file_id: file.id,
          season: file.season ?? torrentData.season,
          episode: file.episode ?? torrentData.episode,
        });
        setTorrentResolved(res);
        setTorrentFileId(file.id);
        setTorrentFilesDrawerOpen(false);
        showToast(`Файл: ${file.name}`);
      } catch (err) {
        setStreamError(err instanceof Error ? err.message : 'Не удалось переключить файл в торренте');
      } finally {
        setTorrentSwitching(false);
      }
    },
    [mode, torrentData, torrentResolved?.info_hash, showToast],
  );

  const handleCopyTorrentLink = useCallback(async () => {
    const rawLink =
      torrentCtx?.externalLinks?.http ||
      (typeof window !== 'undefined' && activeStreamUrl.startsWith('/')
        ? `${window.location.origin}${activeStreamUrl}`
        : activeStreamUrl);
    if (!rawLink) return;
    try {
      await navigator.clipboard.writeText(rawLink);
      showToast('HTTP-ссылка скопирована');
    } catch {
      showToast(rawLink);
    }
  }, [torrentCtx?.externalLinks, activeStreamUrl, showToast]);

  // AAC remux toggle that keeps the current second (pendingSeek survives the stream restart)
  const handleToggleRemux = useCallback(async () => {
    if (!torrentCtx) return;
    const sec = videoRef.current?.currentTime || currentTimeRef.current || 0;
    if (sec > 0) pendingSeekSecRef.current = sec;
    setStreamError(null);
    if (mode === 'torrent' || torrentCtx.isOverride) {
      const next = !useAudioRemux;
      setUseAudioRemux(next);
      showToast(next ? 'Включён AAC-ремукс (AC3/DTS → AAC)' : 'Оригинальный торрент-поток');
      return;
    }
    const next = !torrentCtx.remuxActive;
    const res = await switchVariant({
      variant_id: playback?.selected_variant_id,
      studio_key: playback?.selected_studio_key,
      max_height: quality,
      prefer_remux: next,
    });
    // The server may force the remux for AC3/DTS audio — report what actually plays.
    const actualRemux = res
      ? /\/torrents\/remux/.test(res.stream_url || '')
      : next;
    if (next && res && !actualRemux) {
      showToast('Ремукс недоступен, играет оригинальный поток');
      return;
    }
    showToast(
      actualRemux ? 'Включён AAC-ремукс (AC3/DTS → AAC)' : 'Оригинальный торрент-поток',
    );
  }, [
    torrentCtx,
    mode,
    useAudioRemux,
    switchVariant,
    playback?.selected_variant_id,
    playback?.selected_studio_key,
    quality,
    showToast,
  ]);

  // Unified torrent file picker (expert TorrServer modal + unified VOD torrent transport)
  const handleSelectTorrentFile = useCallback(
    async (file: TorrServerFile) => {
      if (!torrentCtx) return;
      const sec = videoRef.current?.currentTime || currentTimeRef.current || 0;
      if (sec > 0) pendingSeekSecRef.current = sec;
      setTorrentFilesDrawerOpen(false);
      if (mode === 'torrent') {
        await handleSwitchTorrentFile(file);
        return;
      }
      setTorrentSwitching(true);
      setStreamError(null);
      try {
        const res = await api.resolveTorrentPlayback({
          link: torrentCtx.infoHash,
          title_id: activeTitleId || undefined,
          title: playbackRef.current?.display_title || titleDetail?.title,
          season: currentEpisodeMeta?.season_number,
          episode: currentEpisodeMeta?.episode_number,
          selected_file_id: file.id,
        });
        setVodTorrentOverride(res);
        setUseAudioRemux(Boolean(res.remux_url) && res.stream_url === res.remux_url);
        showToast(`Файл: ${file.name}`);
      } catch (err) {
        setStreamError(err instanceof Error ? err.message : 'Не удалось переключить файл в торренте');
      } finally {
        setTorrentSwitching(false);
      }
    },
    [
      torrentCtx,
      mode,
      handleSwitchTorrentFile,
      activeTitleId,
      titleDetail?.title,
      currentEpisodeMeta,
      showToast,
    ],
  );

  const handleSelectAudioTrack = useCallback(
    (track: AudioTrack) => {
      const sec = videoRef.current?.currentTime || currentTimeRef.current || 0;
      if (sec > 0) pendingSeekSecRef.current = sec;
      setSelectedStudio(track.studio_name);
      setSelectedAudioType(track.audio_type);
      showToast(`Озвучка: ${track.audio_label}`);
      if (activeTitleId) {
        void api
          .saveTitlePref(profileId, activeTitleId, {
            studio_name: track.studio_name,
            audio_type: track.audio_type,
            max_height: quality,
          })
          .catch(() => {});
      }
      void switchVariant({
        variant_id: track.best_variant_id,
        studio_key: track.studio_key,
        studio_name: track.studio_name,
        audio_type: track.audio_type,
        max_height: quality,
      });
    },
    [activeTitleId, profileId, quality, showToast, switchVariant],
  );

  const handleSelectQualityVariant = useCallback(
    (variant: QualityVariantItem) => {
      const sec = videoRef.current?.currentTime || currentTimeRef.current || 0;
      if (sec > 0) pendingSeekSecRef.current = sec;
      const height = Number(variant.resolution_height || 0);
      if (height > 0) setQuality(height);
      if (activeTitleId) {
        void api
          .saveTitlePref(profileId, activeTitleId, {
            studio_name: selectedStudio || null,
            audio_type: selectedAudioType || 'DUB',
            max_height: height || quality,
          })
          .catch(() => {});
      }
      showToast(`Качество: ${height > 0 ? `${height}p` : variant.quality}`);
      void switchVariant({
        variant_id: variant.variant_id,
        max_height: height || quality,
      });
    },
    [activeTitleId, profileId, selectedStudio, selectedAudioType, quality, showToast, switchVariant],
  );

  // Mount hls.js or native playback on <video>
  useEffect(() => {
    const video = videoRef.current;
    if (!video || !activeStreamUrl) return;

    if (hlsRef.current) {
      hlsRef.current.destroy();
      hlsRef.current = null;
    }

    const isHls =
      activeStreamUrl.includes('.m3u8') || playbackRef.current?.format === 'HLS' || mode === 'live';
    const fallbackUrl = playbackRef.current?.fallback_url || null;

    const seekResume = () => {
      // pendingSeekSecRef (explicit user switch) always wins over the server resume position
      const pending = pendingSeekSecRef.current;
      const resume =
        mode === 'vod'
          ? playbackRef.current?.resume_position_sec || 0
          : mode === 'torrent'
            ? torrentData?.resumePositionSec || 0
            : 0;
      let target = 0;
      if (pending !== null && pending > 0) {
        target = pending;
        pendingSeekSecRef.current = null;
      } else if (resume > 5) {
        target = resume;
      }
      if (target > 0) {
        if (isRemuxStream) {
          const wholeTarget = Math.floor(target);
          if (Math.abs(wholeTarget - remuxBaseSecRef.current) > 2) {
            setRemuxBaseSec(wholeTarget);
            setCurrentTime(wholeTarget);
            return;
          }
        } else {
          try {
            video.currentTime = target;
          } catch {
            // ignore
          }
        }
      }
      video.playbackRate = speedRef.current;
      video.volume = volumeRef.current;
      video.muted = mutedRef.current;
      video.play().catch(() => {
        // autoplay policy
      });
    };

    let mediaRecoveries = 0;

    if (isHls && Hls.isSupported()) {
      const hls = new Hls({
        enableWorker: true,
        lowLatencyMode: mode === 'live',
        maxBufferLength: 45,
        maxMaxBufferLength: 90,
        backBufferLength: 20,
        startFragPrefetch: true,
      });
      hlsRef.current = hls;
      hls.loadSource(activeStreamUrl);
      hls.attachMedia(video);
      hls.on(Hls.Events.MANIFEST_PARSED, seekResume);
      hls.on(Hls.Events.ERROR, (_ev: unknown, data: { fatal?: boolean; type?: unknown }) => {
        if (!data.fatal) return;
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR && mediaRecoveries < 2) {
          mediaRecoveries += 1;
          try {
            hls.recoverMediaError();
          } catch {
            // ignore recovery failure
          }
          return;
        }
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR && fallbackUrl) {
          hls.loadSource(fallbackUrl);
          return;
        }
        setStreamError('Поток недоступен в текущем окружении.');
      });
    } else {
      video.src = activeStreamUrl;
      video.addEventListener('loadedmetadata', seekResume, { once: true });
    }

    return () => {
      video.removeEventListener('loadedmetadata', seekResume);
      if (hlsRef.current) {
        hlsRef.current.destroy();
        hlsRef.current = null;
      }
      try {
        video.pause();
      } catch {
        // ignore
      }
      video.removeAttribute('src');
      try {
        video.load();
      } catch {
        // ignore
      }
    };
  }, [activeStreamUrl, mode]);

  // Release every timer / object URL created by the player on unmount
  useEffect(
    () => () => {
      if (hudTimerRef.current !== null) window.clearTimeout(hudTimerRef.current);
      if (holdTimerRef.current !== null) window.clearTimeout(holdTimerRef.current);
      if (singleClickTimerRef.current !== null) window.clearTimeout(singleClickTimerRef.current);
      if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
      hudTimerRef.current = null;
      holdTimerRef.current = null;
      singleClickTimerRef.current = null;
      toastTimerRef.current = null;
      if (localSubUrlRef.current) {
        URL.revokeObjectURL(localSubUrlRef.current);
        localSubUrlRef.current = null;
      }
    },
    [],
  );

  useEffect(() => {
    if (videoRef.current) {
      videoRef.current.playbackRate = speed;
    }
  }, [speed]);

  useEffect(() => {
    if (videoRef.current) {
      videoRef.current.volume = volume;
      videoRef.current.muted = muted;
    }
  }, [volume, muted]);

  // All subtitle tracks available (server + user loaded)
  const subtitleTracks = useMemo(() => {
    const list: SubtitleTrack[] = [...(playback?.subtitles || [])];
    if (localSubTrack) list.push(localSubTrack);
    return list;
  }, [playback?.subtitles, localSubTrack]);

  // Fetch & parse selected subtitle track into custom timed cues
  useEffect(() => {
    if (selectedSubId === 'off') {
      setParsedCues([]);
      return;
    }
    const track = subtitleTracks.find((t) => t.id === selectedSubId);
    if (!track) {
      setParsedCues([]);
      return;
    }
    let cancelled = false;
    fetch(track.url)
      .then((r) => r.text())
      .then((txt) => {
        if (!cancelled) {
          setParsedCues(parseSubtitleText(txt));
        }
      })
      .catch(() => {
        if (!cancelled) setParsedCues([]);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedSubId, subtitleTracks]);

  const activeSubtitleCue = useMemo(() => {
    if (selectedSubId === 'off' || parsedCues.length === 0) return null;
    const t = currentTime - subOffsetSec;
    return parsedCues.find((c) => t >= c.start && t <= c.end) || null;
  }, [selectedSubId, parsedCues, currentTime, subOffsetSec]);

  // Periodic progress save every 10s + instant 85% auto-completion trigger
  useEffect(() => {
    if (mode !== 'vod') return;
    const id = window.setInterval(() => {
      void persistProgress(false);
    }, 10000);
    return () => window.clearInterval(id);
  }, [mode, persistProgress]);

  const rollingQueuedRef = useRef<string | null>(null);
  const prevEpisodeForCacheRef = useRef<string | null>(null);
  useEffect(() => {
    if (!rollingCache || mode !== 'vod' || !playback?.next_episode || !activeTitleId) return;
    const effDur = duration || playback.duration_sec || 0;
    if (effDur <= 0) return;
    if (currentTime / effDur >= 0.5) {
      const nextId = playback.next_episode.episode_id;
      if (rollingQueuedRef.current === nextId) return;
      rollingQueuedRef.current = nextId;
      void api.queueEpisodeCache({ title_id: activeTitleId, episode_id: nextId, profile_id: profileId }).catch(() => {});
    }
  }, [rollingCache, mode, playback, currentTime, duration, activeTitleId, profileId]);

  useEffect(() => {
    if (!rollingCache || mode !== 'vod') return;
    if (prevEpisodeForCacheRef.current && prevEpisodeForCacheRef.current !== currentEpId) {
      const prev = prevEpisodeForCacheRef.current;
      void api.deleteCachedEpisode(prev).catch(() => {});
    }
    prevEpisodeForCacheRef.current = currentEpId;
  }, [rollingCache, mode, currentEpId]);

  useEffect(() => {
    if (!rollingCache || mode !== 'vod') return;
    const effDur = duration || playback?.duration_sec || 0;
    if (effDur <= 0) return;
    if (currentTime / effDur >= 0.85 && currentEpId) {
      const prev = prevEpisodeForCacheRef.current;
      if (prev && prev !== currentEpId) {
        void api.deleteCachedEpisode(prev).catch(() => {});
      }
    }
  }, [rollingCache, mode, currentTime, duration, playback, currentEpId]);

  useEffect(() => {
    if (mode !== 'vod' || !playback || !currentEpId) return;
    const effDur = duration || playback.duration_sec || 0;
    if (effDur <= 0) return;
    if (currentTime / effDur >= 0.85 && completed85Ref.current !== currentEpId) {
      completed85Ref.current = currentEpId;
      void persistProgress(true);
      showToast('Серия отмечена просмотренной (85%)');
    }
  }, [mode, playback, currentEpId, currentTime, duration, persistProgress, showToast]);

  const prefetchedNextRef = useRef<string | null>(null);
  useEffect(() => {
    if (mode !== 'vod' || !playback?.next_episode) return;
    const effDur = duration || playback.duration_sec || 0;
    if (effDur <= 0) return;
    if (currentTime / effDur >= 0.75) {
      const nextId = playback.next_episode.episode_id;
      if (prefetchedNextRef.current === nextId) return;
      prefetchedNextRef.current = nextId;
      void api
        .resolveCinemaPlayback({
          title_id: activeTitleId,
          episode_id: nextId,
          studio_name: selectedStudio,
          audio_type: selectedAudioType,
          max_height: quality,
          profile_id: profileId,
        })
        .catch(() => {});
    }
  }, [mode, playback, currentTime, duration, activeTitleId, selectedStudio, selectedAudioType, quality, profileId]);

  const handleClose = useCallback(() => {
    void persistProgress(false);
    onClose();
  }, [persistProgress, onClose]);

  const togglePlay = useCallback(() => {
    const v = videoRef.current;
    bumpHud();
    if (!v) return;
    if (v.paused) {
      v.play().catch(() => {});
    } else {
      v.pause();
      void persistProgress(false);
    }
  }, [bumpHud, persistProgress]);

  const seekToTargetSec = useCallback(
    (targetSec: number) => {
      const v = videoRef.current;
      if (isRemuxStream) {
        const base = remuxBaseSecRef.current;
        let bufferedEnd = 0;
        if (v && v.buffered && v.buffered.length > 0) {
          bufferedEnd = v.buffered.end(v.buffered.length - 1);
        }
        const relTarget = targetSec - base;
        if (v && relTarget >= 0 && relTarget <= Math.max(0, bufferedEnd - 1)) {
          try {
            v.currentTime = relTarget;
            setCurrentTime(targetSec);
            return;
          } catch {
            // fall back to stream restart with ?start=
          }
        }
        const clampedStart = Math.max(0, Math.floor(targetSec));
        setRemuxBaseSec(clampedStart);
        setCurrentTime(clampedStart);
        return;
      }
      if (v) {
        try {
          v.currentTime = targetSec;
        } catch {
          // ignore
        }
      }
      setCurrentTime(targetSec);
    },
    [isRemuxStream],
  );

  const seekBy = useCallback(
    (delta: number, toastLabel?: string) => {
      const v = videoRef.current;
      const maxDur =
        (isRemuxStream
          ? duration
          : v && Number.isFinite(v.duration) && v.duration > 15
            ? v.duration
            : duration) || 3600;
      const base =
        v && Number.isFinite(v.currentTime) ? remuxBaseSecRef.current + v.currentTime : currentTime;
      const next = Math.max(0, Math.min(maxDur, base + delta));
      seekToTargetSec(next);
      bumpHud();
      if (toastLabel) showToast(toastLabel);
    },
    [isRemuxStream, currentTime, duration, seekToTargetSec, bumpHud, showToast],
  );

  const stepFrame = useCallback(
    (direction: -1 | 1) => {
      const v = videoRef.current;
      if (v && !v.paused) {
        v.pause();
      }
      const maxDur = (v && Number.isFinite(v.duration) && v.duration > 0 ? v.duration : duration) || 3600;
      const base = v && Number.isFinite(v.currentTime) ? v.currentTime : currentTime;
      const next = Math.max(0, Math.min(maxDur, base + direction * FRAME_STEP_SEC));
      if (v) {
        try {
          v.currentTime = next;
        } catch {
          // ignore
        }
      }
      setCurrentTime(next);
      bumpHud();
      showToast(`${direction > 0 ? '+1 кадр' : '−1 кадр'} · ${formatTimecodeDetailed(next)}`, 1600);
    },
    [currentTime, duration, bumpHud, showToast],
  );

  const goToNextEpisode = useCallback(() => {
    if (!playback?.next_episode) return;
    void persistProgress(true);
    setCurrentEpId(playback.next_episode.episode_id);
    setCurrentTime(0);
    bumpHud();
    showToast(`Сезон ${playback.next_episode.season_number} · Серия ${playback.next_episode.episode_number}`);
  }, [playback?.next_episode, persistProgress, bumpHud, showToast]);

  const goToPrevEpisode = useCallback(() => {
    if (!playback?.prev_episode) return;
    void persistProgress(false);
    setCurrentEpId(playback.prev_episode.episode_id);
    setCurrentTime(0);
    bumpHud();
    showToast(`Сезон ${playback.prev_episode.season_number} · Серия ${playback.prev_episode.episode_number}`);
  }, [playback?.prev_episode, persistProgress, bumpHud, showToast]);

  const handleSkipOpeningOrCredits = useCallback(() => {
    const v = videoRef.current;
    const nowSec = v && Number.isFinite(v.currentTime) ? v.currentTime : currentTime;
    if (
      playback?.credits_start_sec != null &&
      nowSec >= playback.credits_start_sec &&
      playback.next_episode
    ) {
      goToNextEpisode();
      return;
    }
    if (
      playback?.intro_start_sec != null &&
      playback?.intro_end_sec != null &&
      nowSec >= playback.intro_start_sec &&
      nowSec < playback.intro_end_sec
    ) {
      const target = playback.intro_end_sec;
      if (v) {
        try {
          v.currentTime = target;
        } catch {
          // ignore
        }
      }
      setCurrentTime(target);
      showToast('Опенинг пропущен');
      return;
    }
    seekBy(85, '+85 сек');
  }, [
    currentTime,
    playback?.intro_start_sec,
    playback?.intro_end_sec,
    playback?.credits_start_sec,
    playback?.next_episode,
    goToNextEpisode,
    seekBy,
    showToast,
  ]);

  const toggleFullscreen = useCallback(() => {
    const el = containerRef.current;
    if (!el) return;
    if (!document.fullscreenElement) {
      el.requestFullscreen?.().catch(() => {});
    } else {
      document.exitFullscreen?.().catch(() => {});
    }
  }, []);

  const togglePiP = useCallback(async () => {
    const v = videoRef.current;
    if (!v || !document.pictureInPictureEnabled) {
      showToast('Режим PiP не поддерживается браузером');
      return;
    }
    try {
      if (document.pictureInPictureElement) {
        await document.exitPictureInPicture();
      } else {
        await v.requestPictureInPicture();
      }
    } catch {
      showToast('Не удалось включить PiP');
    }
  }, [showToast]);

  const start2xHold = useCallback(() => {
    if (isHolding2xRef.current) return;
    isHolding2xRef.current = true;
    prevSpeedBeforeHoldRef.current = speed;
    setSpeed(2.0);
    setHoldBadgeActive(true);
    const v = videoRef.current;
    if (v && v.paused) {
      v.play().catch(() => {});
    }
  }, [speed]);

  const end2xHold = useCallback((): boolean => {
    if (!isHolding2xRef.current) return false;
    isHolding2xRef.current = false;
    setSpeed(prevSpeedBeforeHoldRef.current || 1.0);
    setHoldBadgeActive(false);
    return true;
  }, []);

  // Keyboard shortcuts: hold Space (>250ms = 2x speed), tap Space (play/pause), ','/'.' (frame step), Arrows, F, N, Escape
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;

      bumpHud();
      // Hotkeys help modal toggle
      if ((e.code === 'Slash' && e.shiftKey) || e.code === 'KeyH') {
        e.preventDefault();
        showToast('Горячие клавиши: Space/K пауза, J/L ±10с, ←/→ ±5с (Shift ±10), ↑/↓ громкость, M mute, F fullscreen, P PiP, C субтитры, S пропуск, N/B серия, E список, [/] скорость, 0-9 позиция', 4000);
        return;
      }
      if (e.code === 'KeyK') {
        e.preventDefault();
        togglePlay();
        return;
      }
      if (e.code === 'KeyJ') {
        e.preventDefault();
        seekBy(-10, '−10 сек');
        return;
      }
      if (e.code === 'KeyL') {
        e.preventDefault();
        seekBy(10, '+10 сек');
        return;
      }
      if (e.code === 'ArrowLeft') {
        e.preventDefault();
        seekBy(e.shiftKey ? -10 : -5, e.shiftKey ? '−10 сек' : '−5 сек');
        return;
      }
      if (e.code === 'ArrowRight') {
        e.preventDefault();
        seekBy(e.shiftKey ? 10 : 5, e.shiftKey ? '+10 сек' : '+5 сек');
        return;
      }
      if (e.code === 'ArrowUp') {
        e.preventDefault();
        setVolume((v) => Math.min(1, v + 0.05));
        return;
      }
      if (e.code === 'ArrowDown') {
        e.preventDefault();
        setVolume((v) => Math.max(0, v - 0.05));
        return;
      }
      if (e.code === 'KeyM') {
        e.preventDefault();
        setMuted((m) => !m);
        return;
      }
      if (e.code === 'KeyF') {
        e.preventDefault();
        toggleFullscreen();
        return;
      }
      if (e.code === 'KeyP') {
        e.preventDefault();
        void togglePiP();
        return;
      }
      if (e.code === 'KeyC') {
        e.preventDefault();
        // cycle subtitles
        const idx = subtitleTracks.findIndex((t) => t.id === selectedSubId);
        const next = subtitleTracks[(idx + 1) % (subtitleTracks.length + 1)];
        setSelectedSubId(next ? next.id : 'off');
        return;
      }
      if (e.code === 'KeyS') {
        e.preventDefault();
        handleSkipOpeningOrCredits();
        return;
      }
      if (e.code === 'KeyN') {
        e.preventDefault();
        goToNextEpisode();
        return;
      }
      if (e.code === 'KeyB') {
        e.preventDefault();
        goToPrevEpisode();
        return;
      }
      if (e.code === 'KeyE') {
        e.preventDefault();
        setEpisodesDrawerOpen((o) => !o);
        return;
      }
      if (e.code === 'BracketLeft') {
        e.preventDefault();
        setSpeed((sp) => Math.max(0.25, Math.round((sp - 0.25) * 100) / 100));
        return;
      }
      if (e.code === 'BracketRight') {
        e.preventDefault();
        setSpeed((sp) => Math.min(2, Math.round((sp + 0.25) * 100) / 100));
        return;
      }
      if (e.code.startsWith('Digit')) {
        e.preventDefault();
        const d = Number(e.code.replace('Digit', ''));
        const vid = videoRef.current;
        const dur = (vid && Number.isFinite(vid.duration) && vid.duration > 0 ? vid.duration : duration) || 0;
        if (dur > 0) seekToTargetSec((dur * d) / 10);
        return;
      }
      if (e.code === 'Space') {
        e.preventDefault();
        if (e.repeat) return;
        spacePressedAtRef.current = performance.now();
        holdTimerRef.current = window.setTimeout(() => {
          start2xHold();
        }, 250);
      } else if (e.key === ',' || e.key === '<' || e.code === 'Comma') {
        e.preventDefault();
        stepFrame(-1);
      } else if (e.key === '.' || e.key === '>' || e.code === 'Period') {
        e.preventDefault();
        stepFrame(1);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        seekBy(10, '+10 сек');
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        seekBy(-10, '−10 сек');
      } else if (e.key.toLowerCase() === 'f') {
        e.preventDefault();
        toggleFullscreen();
      } else if (e.key.toLowerCase() === 'n') {
        e.preventDefault();
        goToNextEpisode();
      } else if (e.key.toLowerCase() === 'p') {
        e.preventDefault();
        goToPrevEpisode();
      } else if (e.key === 'Escape') {
        if (settingsOpen) {
          setSettingsOpen(false);
        } else if (episodesDrawerOpen) {
          setEpisodesDrawerOpen(false);
        } else if (!document.fullscreenElement) {
          handleClose();
        }
      }
    }

    function onKeyUp(e: KeyboardEvent) {
      if (e.code !== 'Space') return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
      e.preventDefault();
      if (holdTimerRef.current !== null) {
        window.clearTimeout(holdTimerRef.current);
        holdTimerRef.current = null;
      }
      const wasHold = end2xHold();
      const heldMs = spacePressedAtRef.current != null ? performance.now() - spacePressedAtRef.current : 0;
      spacePressedAtRef.current = null;
      if (!wasHold && heldMs < 250) {
        togglePlay();
      }
    }

    window.addEventListener('keydown', onKeyDown);
    window.addEventListener('keyup', onKeyUp);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('keyup', onKeyUp);
    };
  }, [
    bumpHud,
    start2xHold,
    end2xHold,
    togglePlay,
    stepFrame,
    seekBy,
    toggleFullscreen,
    goToNextEpisode,
    goToPrevEpisode,
    handleClose,
    settingsOpen,
    episodesDrawerOpen,
  ]);

  useEffect(() => {
    function onFsChange() {
      setIsFullscreen(Boolean(document.fullscreenElement));
      setSettingsOpen(false);
      bumpHud();
    }
    document.addEventListener('fullscreenchange', onFsChange);
    return () => document.removeEventListener('fullscreenchange', onFsChange);
  }, [bumpHud]);

  // Video pointer gestures: hold LMB (>250ms -> 2x speed), double click left/right half (±10s), tap (play/pause)
  const handleStagePointerDown = () => {
    bumpHud();
    if (settingsOpen) {
      setSettingsOpen(false);
      return;
    }
    if (episodesDrawerOpen) {
      setEpisodesDrawerOpen(false);
      return;
    }
    pointerDownAtRef.current = performance.now();
    holdTimerRef.current = window.setTimeout(() => {
      start2xHold();
    }, 250);
  };

  const handleStagePointerUp = (e: MouseEvent<HTMLDivElement>) => {
    if (holdTimerRef.current !== null) {
      window.clearTimeout(holdTimerRef.current);
      holdTimerRef.current = null;
    }
    const wasHold = end2xHold();
    const downAt = pointerDownAtRef.current;
    pointerDownAtRef.current = null;
    if (wasHold || downAt == null || performance.now() - downAt >= 250) {
      return;
    }
    if (e.detail >= 2) {
      if (singleClickTimerRef.current !== null) {
        window.clearTimeout(singleClickTimerRef.current);
        singleClickTimerRef.current = null;
      }
      const rect = e.currentTarget.getBoundingClientRect();
      const relX = e.clientX - rect.left;
      if (relX < rect.width * 0.5) {
        seekBy(-10, '−10 сек');
      } else {
        seekBy(10, '+10 сек');
      }
      return;
    }
    if (singleClickTimerRef.current !== null) {
      window.clearTimeout(singleClickTimerRef.current);
    }
    singleClickTimerRef.current = window.setTimeout(() => {
      singleClickTimerRef.current = null;
      togglePlay();
    }, 210);
  };

  // Auto-skip intro & credits only when toggle enabled
  const introHandledRef = useRef<string | null>(null);
  const creditsHandledRef = useRef<string | null>(null);
  const effDur = duration || playback?.duration_sec || 0;

  const inIntroWindow =
    mode === 'vod' &&
    playback?.intro_start_sec != null &&
    playback?.intro_end_sec != null &&
    currentTime >= playback.intro_start_sec &&
    currentTime < playback.intro_end_sec;

  const inCreditsWindow =
    mode === 'vod' &&
    playback?.credits_start_sec != null &&
    effDur > 0 &&
    currentTime >= playback.credits_start_sec;

  useEffect(() => {
    if (mode !== 'vod' || !playback || !autoSkipCredits) return;
    if (
      inIntroWindow &&
      playback.intro_end_sec != null &&
      introHandledRef.current !== playback.episode_id
    ) {
      introHandledRef.current = playback.episode_id;
      const v = videoRef.current;
      if (v) v.currentTime = playback.intro_end_sec;
      setCurrentTime(playback.intro_end_sec);
      showToast('Опенинг пропущен автоматически');
    }
  }, [mode, playback, autoSkipCredits, inIntroWindow, showToast]);

  useEffect(() => {
    if (
      mode === 'vod' &&
      autoSkipCredits &&
      autoNextEpisode &&
      playback?.credits_start_sec != null &&
      playback.next_episode &&
      currentTime >= playback.credits_start_sec &&
      creditsHandledRef.current !== playback.episode_id
    ) {
      creditsHandledRef.current = playback.episode_id;
      goToNextEpisode();
    }
  }, [mode, autoSkipCredits, autoNextEpisode, playback, currentTime, goToNextEpisode]);

  async function handleCastToTv(targetDevice: DeviceInfo) {
    if (!activeTitleId || !currentEpId) return;
    setSendingTv(true);
    try {
      const pos = Math.floor(videoRef.current?.currentTime || currentTime);
      await api.remotePlay(targetDevice.device_id, {
        title_id: activeTitleId,
        episode_id: currentEpId,
        position_sec: pos,
        force_interrupt: true,
      });
      videoRef.current?.pause();
      setSettingsOpen(false);
      showToast(`Отправлено на «${targetDevice.device_name}» (${formatDuration(pos)})`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Не удалось отправить на устройство');
    } finally {
      setSendingTv(false);
    }
  }

  async function handleQueueCurrentEpisodeCache() {
    if (!activeTitleId || !currentEpId) return;
    setCacheBusy(true);
    try {
      await api.queueEpisodeCache({
        title_id: activeTitleId,
        episode_id: currentEpId,
        voiceover: selectedStudio,
        profile_id: profileId,
      });
      showToast('Серия добавлена в очередь кэширования на диск');
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Ошибка постановки в кэш');
    } finally {
      setCacheBusy(false);
    }
  }

  function handleSelectDrawerEpisode(epId: string, seasonNum: number, epNum: number) {
    if (epId === currentEpId) {
      setEpisodesDrawerOpen(false);
      return;
    }
    void persistProgress(false);
    setCurrentEpId(epId);
    setCurrentTime(0);
    setEpisodesDrawerOpen(false);
    bumpHud();
    showToast(`Сезон ${seasonNum} · Серия ${epNum}`);
  }

  async function handleSwitchRelatedTitle(relatedTitleId: string, relatedTitleName: string) {
    try {
      void persistProgress(false);
      const nextDetail = await api.getCinemaTitle(relatedTitleId, profileId);
      const firstEp =
        nextDetail.seasons
          .flatMap((s) => s.episodes)
          .find((e) => e.episode_id === (nextDetail.new_episode_id || nextDetail.current_episode_id)) ||
        nextDetail.seasons[0]?.episodes[0];
      if (!firstEp) {
        showToast('У выбранного сезона пока нет серий');
        return;
      }
      setTitleDetail(nextDetail);
      setActiveTitleId(nextDetail.title_id);
      setCurrentEpId(firstEp.episode_id);
      setDrawerSeasonNum(firstEp.season_number);
      setCurrentTime(0);
      setEpisodesDrawerOpen(false);
      showToast(`${relatedTitleName} · С${firstEp.season_number}·Э${firstEp.episode_number}`);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Не удалось переключить сезон');
    }
  }

  function handleLocalSubUpload(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    const url = URL.createObjectURL(file);
    if (localSubUrlRef.current) {
      URL.revokeObjectURL(localSubUrlRef.current);
    }
    localSubUrlRef.current = url;
    const id = `local_${Date.now()}`;
    setLocalSubTrack({
      id,
      label: file.name,
      lang: 'ru',
      url,
      format: file.name.toLowerCase().endsWith('.srt') ? 'srt' : 'vtt',
    });
    setSelectedSubId(id);
    showToast(`Субтитры: ${file.name}`);
  }

  const progressPct = effDur > 0 ? Math.min(100, (currentTime / effDur) * 100) : 0;
  const introStartPct =
    effDur > 0 && playback?.intro_start_sec != null
      ? Math.max(0, Math.min(100, (playback.intro_start_sec / effDur) * 100))
      : null;
  const introWidthPct =
    effDur > 0 && playback?.intro_start_sec != null && playback?.intro_end_sec != null
      ? Math.max(0, Math.min(100, ((playback.intro_end_sec - playback.intro_start_sec) / effDur) * 100))
      : null;
  const creditsStartPct =
    effDur > 0 && playback?.credits_start_sec != null
      ? Math.max(0, Math.min(100, (playback.credits_start_sec / effDur) * 100))
      : null;

  const updateScrubFromPointer = useCallback(
    (clientX: number, commitSeek: boolean) => {
      const bar = progressBarRef.current;
      if (!bar) return;
      const rect = bar.getBoundingClientRect();
      if (rect.width <= 0) return;
      const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      const sec = effDur > 0 ? ratio * effDur : 0;
      setHoverPct(ratio * 100);
      setHoverSec(sec);
      if (commitSeek && effDur > 0) {
        seekToTargetSec(sec);
      }
    },
    [effDur, seekToTargetSec],
  );

  const handleBarPointerDown = useCallback(
    (e: PointerEvent<HTMLDivElement>) => {
      e.stopPropagation();
      e.currentTarget.setPointerCapture?.(e.pointerId);
      setIsScrubbing(true);
      bumpHud();
      updateScrubFromPointer(e.clientX, true);
    },
    [bumpHud, updateScrubFromPointer],
  );

  const handleBarPointerMove = useCallback(
    (e: PointerEvent<HTMLDivElement>) => {
      updateScrubFromPointer(e.clientX, isScrubbingRef.current);
    },
    [updateScrubFromPointer],
  );

  const handleBarPointerUp = useCallback(
    (e: PointerEvent<HTMLDivElement>) => {
      if (!isScrubbingRef.current) return;
      e.currentTarget.releasePointerCapture?.(e.pointerId);
      updateScrubFromPointer(e.clientX, true);
      setIsScrubbing(false);
    },
    [updateScrubFromPointer],
  );

  const drawerSeasons = titleDetail?.seasons || [];
  const activeDrawerSeason =
    drawerSeasons.find((s) => s.season_number === drawerSeasonNum) || drawerSeasons[0] || null;
  const hasSeriesPicker =
    mode === 'vod' &&
    Boolean(
      (titleDetail && titleDetail.type === 'SERIES' && drawerSeasons.length > 0) ||
        (titleDetail?.related_titles && titleDetail.related_titles.length > 0),
    );

  return (
    <div
      ref={containerRef}
      tabIndex={-1}
      onPointerMove={bumpHud}
      onPointerDown={bumpHud}
      onKeyDown={bumpHud}
      className={`fixed inset-0 z-50 bg-black text-white select-none overflow-hidden focus:outline-none ${
        !hudVisible && playing && !settingsOpen && !episodesDrawerOpen && !isScrubbing ? 'cursor-none' : ''
      }`}
      role="dialog"
      aria-modal="true"
      aria-label="Видеоплеер"
    >
      {/* Fullscreen Video Canvas */}
      <div
        className="absolute inset-0 flex items-center justify-center bg-black"
        onPointerDown={handleStagePointerDown}
        onPointerUp={handleStagePointerUp}
      >
        <video
        preload="auto"
          ref={videoRef}
          className="w-full h-full object-contain pointer-events-none"
          playsInline
          onPlay={() => setPlaying(true)}
          onPause={() => setPlaying(false)}
          onTimeUpdate={() => {
            const v = videoRef.current;
            if (v) setCurrentTime(remuxBaseSecRef.current + v.currentTime);
          }}
          onLoadedMetadata={() => {
            const v = videoRef.current;
            const fallbackTitleDur = titleDetail?.duration_minutes
              ? titleDetail.duration_minutes * 60
              : 0;
            const knownDur = Number(
              playbackRef.current?.duration_sec ||
                torrentResolved?.duration_sec ||
                vodTorrentOverride?.duration_sec ||
                fallbackTitleDur ||
                0,
            );
            if (isRemuxStream) {
              if (knownDur > 0) {
                setDuration(knownDur);
              } else if (v && Number.isFinite(v.duration) && v.duration > 0) {
                setDuration((prev) => Math.max(prev, remuxBaseSecRef.current + v.duration));
              }
            } else if (v && Number.isFinite(v.duration) && v.duration > 15) {
              setDuration(v.duration);
            } else if (knownDur > 0) {
              setDuration(knownDur);
            }
            // pendingSeekSecRef is intentionally NOT cleared here — seekResume() owns the
            // "pending seek wins over resume_position_sec" priority.
            if (!isRemuxStream && v && pendingSeekSecRef.current !== null && pendingSeekSecRef.current > 1) {
              try {
                v.currentTime = pendingSeekSecRef.current;
              } catch {
                // ignore seek before buffer ready
              }
            }
          }}
          onDurationChange={() => {
            const v = videoRef.current;
            const fallbackTitleDur = titleDetail?.duration_minutes
              ? titleDetail.duration_minutes * 60
              : 0;
            const knownDur = Number(
              playbackRef.current?.duration_sec ||
                torrentResolved?.duration_sec ||
                vodTorrentOverride?.duration_sec ||
                fallbackTitleDur ||
                0,
            );
            // Fragmented MP4 remux (empty_moov) reports cumulative buffered length as v.duration.
            // Never let it overwrite the known movie/episode duration once v.duration crosses 15s.
            if (isRemuxStream) {
              if (knownDur > 0) {
                setDuration((prev) => (prev === knownDur ? prev : knownDur));
              } else if (v && Number.isFinite(v.duration) && v.duration > 0) {
                setDuration((prev) => Math.max(prev, remuxBaseSecRef.current + v.duration));
              }
              return;
            }
            if (v && Number.isFinite(v.duration) && v.duration > 15) {
              setDuration(v.duration);
            } else if (knownDur > 0) {
              setDuration((prev) => (prev > 15 ? prev : knownDur));
            }
          }}
          onError={() => {
            const v = videoRef.current;
            // Ignore the intentional teardown (cleanup removes src and calls load()).
            if (!v || (!v.getAttribute('src') && !v.src)) return;
            const code = v.error?.code;
            const decodeIssue = code === 3 || code === 4; // MEDIA_ERR_DECODE / MEDIA_ERR_SRC_NOT_SUPPORTED
            const curSec =
              v && Number.isFinite(v.currentTime) ? v.currentTime : currentTimeRef.current;

            if (mode === 'torrent') {
              if (!useAudioRemux && torrentResolved?.remux_url && torrentResolved.ffmpeg_available) {
                if (curSec > 0) pendingSeekSecRef.current = curSec;
                setStreamError(null);
                setUseAudioRemux(true);
                showToast('Включён AAC-ремукс для совместимости с браузером');
                return;
              }
              setStreamError(
                useAudioRemux
                  ? 'Браузер не смог воспроизвести этот торрент-поток. Откройте его во внешнем плеере (VLC / MX).'
                  : 'MKV или аудиокодек (AC3/DTS) не поддерживается браузером. Включите «Ремукс аудио (AAC)» или откройте поток во внешнем плеере.',
              );
              return;
            }

            if (mode !== 'vod') {
              setStreamError('Поток недоступен в текущем окружении.');
              return;
            }

            const current = playbackRef.current;
            if (decodeIssue && current) {
              const variantKey = current.selected_variant_id || 'default';
              const remuxUrl = current.remux_url || current.torrent_meta?.remux_url || null;
              // Step 1: try the AAC remux once per variant
              if (remuxUrl && !triedRemuxRef.current.has(variantKey)) {
                triedRemuxRef.current.add(variantKey);
                if (curSec > 0) pendingSeekSecRef.current = curSec;
                showToast('Включён AAC-ремукс — совместимость с браузером');
                void switchVariant({
                  variant_id: current.selected_variant_id,
                  studio_key: current.selected_studio_key,
                  max_height: quality,
                  prefer_remux: true,
                });
                return;
              }
              // Step 2: hop to the next untried variant (HTTP or torrent)
              const nextVariant = (current.quality_variants || []).find(
                (item) =>
                  Boolean(item.variant_id) &&
                  item.variant_id !== current.selected_variant_id &&
                  !triedVariantRef.current.has(String(item.variant_id)),
              );
              if (nextVariant?.variant_id) {
                triedVariantRef.current.add(nextVariant.variant_id);
                if (curSec > 0) pendingSeekSecRef.current = curSec;
                showToast(
                  `Переключение на ${nextVariant.resolution_height || '—'}p · ${
                    nextVariant.transport === 'torrent' ? 'торрент' : 'HTTP'
                  }`,
                );
                void switchVariant({
                  variant_id: nextVariant.variant_id,
                  max_height: nextVariant.resolution_height,
                });
                return;
              }
            }
            setStreamError(
              'Браузер не смог декодировать поток. Попробуйте другое качество или озвучку.',
            );
          }}
          onEnded={() => {
            void persistProgress(true);
            if (mode === 'vod' && autoNextEpisode && playback?.next_episode) {
              goToNextEpisode();
            }
          }}
        />

        {(loading || torrentSwitching) && (
          <div className="absolute inset-0 flex items-center justify-center bg-black/50 backdrop-blur-sm pointer-events-none">
            <div className="px-4 py-2 rounded-full bg-black/60 border border-white/10 text-xs text-slate-200">
              {torrentSwitching ? 'Переключение файла в TorrServer...' : 'Загрузка потока...'}
            </div>
          </div>
        )}

        {streamError && !loading && !torrentSwitching && (
          <div
            className="absolute inset-0 flex items-center justify-center p-6 pointer-events-none"
          >
            <div
              onPointerDown={(e) => e.stopPropagation()}
              onPointerUp={(e) => e.stopPropagation()}
              className="pointer-events-auto max-w-md bg-black/85 backdrop-blur-md border border-white/15 rounded-2xl p-5 text-center space-y-3"
            >
              <p className="text-sm font-medium text-amber-300">{streamError}</p>
              {torrentCtx && (
                <div className="flex flex-wrap items-center justify-center gap-2 pt-1">
                  {torrentRemuxAvailable && !torrentCtx.remuxActive && (
                    <button
                      type="button"
                      onClick={() => {
                        setStreamError(null);
                        handleToggleRemux();
                      }}
                      className="h-8 px-3 rounded-lg bg-[#E8A838] hover:bg-[#F2B84B] text-[#0F1115] text-xs font-semibold cursor-pointer"
                    >
                      Ремукс аудио (AAC)
                    </button>
                  )}
                  {torrentCtx.externalLinks?.vlc && (
                    <a
                      href={torrentCtx.externalLinks.vlc}
                      className="h-8 px-3 rounded-lg bg-white/10 hover:bg-white/20 text-white text-xs font-medium inline-flex items-center gap-1.5"
                    >
                      <ExternalLink className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>Открыть в VLC</span>
                    </a>
                  )}
                  {torrentCtx.externalLinks?.intent && (
                    <a
                      href={torrentCtx.externalLinks.intent}
                      className="h-8 px-3 rounded-lg bg-white/10 hover:bg-white/20 text-white text-xs font-medium inline-flex items-center gap-1.5"
                    >
                      <ExternalLink className="w-3.5 h-3.5" aria-hidden="true" />
                      <span>MX Player</span>
                    </a>
                  )}
                  <button
                    type="button"
                    onClick={() => void handleCopyTorrentLink()}
                    className="h-8 px-3 rounded-lg bg-white/10 hover:bg-white/20 text-white text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer"
                  >
                    <Copy className="w-3.5 h-3.5" aria-hidden="true" />
                    <span>Копировать HTTP</span>
                  </button>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Custom synchronized subtitle overlay */}
        {activeSubtitleCue && (
          <div
            className="absolute inset-x-4 flex justify-center pointer-events-none transition-all duration-150"
            style={{ bottom: hudVisible ? '108px' : '40px' }}
          >
            <div
              className="max-w-3xl text-center px-3.5 py-1.5 rounded-lg leading-snug whitespace-pre-line text-white shadow-lg"
              style={{
                fontSize: `${subFontSize}px`,
                backgroundColor: `rgba(8, 10, 14, ${subBgOpacity})`,
              }}
            >
              {activeSubtitleCue.text}
            </div>
          </div>
        )}

        {/* 2x hold speed badge at top center */}
        {holdBadgeActive && (
          <div className="absolute top-16 left-1/2 -translate-x-1/2 px-4 py-1.5 rounded-full bg-black/65 backdrop-blur-md border border-white/15 text-sm font-mono font-semibold text-[#F2B84B] flex items-center gap-1.5 pointer-events-none shadow-xl">
            <span>2x</span>
            <FastForward className="w-4 h-4 fill-current" aria-hidden="true" />
          </div>
        )}

        {/* Transient status toast */}
        {toastText && (
          <div className="absolute top-28 left-1/2 -translate-x-1/2 px-4 py-2 rounded-full bg-black/70 backdrop-blur-md border border-white/15 text-xs font-medium text-white pointer-events-none shadow-lg">
            {toastText}
          </div>
        )}
      </div>

      {/* Top Translucent Gradient HUD */}
      <div
        className={`absolute top-0 inset-x-0 z-20 flex items-center justify-between gap-4 px-5 sm:px-7 py-4 bg-gradient-to-b from-black/80 via-black/35 to-transparent transition-opacity duration-200 ${
          hudVisible ? 'opacity-100' : 'opacity-0 pointer-events-none'
        }`}
      >
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h2 className="text-sm sm:text-base font-semibold text-white truncate drop-shadow">
              {mode === 'live'
                ? liveChannel?.name
                : mode === 'torrent'
                  ? torrentData?.displayTitle || torrentData?.candidate.title || 'Торрент-поток'
                  : playback?.display_title || 'Загрузка...'}
            </h2>
            {playback?.is_cached && (
              <span className="px-2 py-0.5 rounded-full bg-emerald-500/20 border border-emerald-400/30 text-[10px] font-medium text-emerald-300 shrink-0 flex items-center gap-1">
                <HardDrive className="w-3 h-3" aria-hidden="true" />
                <span>Кэш</span>
              </span>
            )}
            {isTorrentStream && (
              <span className="px-2 py-0.5 rounded-full bg-[#E8A838]/20 border border-[#E8A838]/40 text-[10px] font-medium text-[#F2B84B] shrink-0">
                {torrentCtx?.remuxActive ? 'TorrServer · AAC Remux' : 'TorrServer'}
              </span>
            )}
          </div>
          <p className="text-xs text-slate-300/90 truncate drop-shadow">
            {mode === 'live'
              ? liveChannel?.current_program || 'Прямой эфир'
              : mode === 'torrent'
                ? `${torrentData?.displaySubtitle || ''} · ${activeTorrentFile?.name || torrentData?.candidate.title || ''}`
                : `${playback?.display_subtitle || ''}${
                    playback?.audio_label ? ` · ${playback.audio_label}` : ''
                  }${isTorrentStream && activeTorrentFile ? ` · ${activeTorrentFile.name}` : ''}`}
          </p>
        </div>

        <button
          type="button"
          onClick={handleClose}
          aria-label="Закрыть плеер"
          className="w-9 h-9 rounded-full bg-black/45 backdrop-blur-md border border-white/10 hover:bg-white/15 flex items-center justify-center text-slate-100 cursor-pointer transition-colors"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      {/* Floating Contextual Skip Pill — visible ONLY inside OP or ED window */}
      {(inIntroWindow || inCreditsWindow) && mode === 'vod' && (
        <button
          type="button"
          onClick={handleSkipOpeningOrCredits}
          className="absolute right-6 z-30 h-9 px-4 rounded-full bg-black/65 backdrop-blur-md border border-white/15 hover:bg-[#E8A838] hover:text-[#0F1115] hover:border-[#E8A838] text-xs font-semibold text-white inline-flex items-center gap-1.5 shadow-xl cursor-pointer transition-all"
          style={{ bottom: hudVisible ? '96px' : '28px' }}
        >
          <FastForward className="w-3.5 h-3.5" aria-hidden="true" />
          <span>{inCreditsWindow && playback?.next_episode ? 'Следующая серия' : 'Пропустить (+85с)'}</span>
        </button>
      )}

      {/* Bottom Translucent Gradient HUD */}
      <div
        className={`absolute bottom-0 inset-x-0 z-20 px-5 sm:px-7 pt-10 pb-4 bg-gradient-to-t from-black/85 via-black/45 to-transparent transition-opacity duration-200 ${
          hudVisible ? 'opacity-100' : 'opacity-0 pointer-events-none'
        }`}
      >
        {/* Slim Progress Bar with Hover Timestamp Preview + Smooth Pointer Drag Scrubbing + OP/ED ticks */}
        {mode !== 'live' && (
          <div
            ref={progressBarRef}
            className="relative group/bar py-2.5 cursor-pointer touch-none"
            onPointerDown={handleBarPointerDown}
            onPointerMove={handleBarPointerMove}
            onPointerUp={handleBarPointerUp}
            onPointerCancel={handleBarPointerUp}
            onPointerLeave={() => {
              if (!isScrubbingRef.current) setHoverSec(null);
            }}
          >
            {hoverSec !== null && (
              <div
                className="absolute -top-7 -translate-x-1/2 px-2 py-0.5 rounded bg-black/85 backdrop-blur-md border border-white/15 text-[11px] font-mono tabular-nums text-white pointer-events-none"
                style={{ left: `${hoverPct}%` }}
              >
                {formatDuration(Math.floor(hoverSec))}
              </div>
            )}

            <div
              className={`relative transition-all w-full rounded-full bg-white/20 overflow-hidden ${
                isScrubbing ? 'h-2.5' : 'h-1.5 group-hover/bar:h-2'
              }`}
            >
              {introStartPct != null && introWidthPct != null && introWidthPct > 0 && (
                <div
                  className="absolute inset-y-0 bg-sky-400/55"
                  style={{ left: `${introStartPct}%`, width: `${introWidthPct}%` }}
                />
              )}
              {creditsStartPct != null && (
                <div
                  className="absolute inset-y-0 right-0 bg-amber-300/45"
                  style={{ left: `${creditsStartPct}%` }}
                />
              )}
              <div
                className="relative h-full bg-[#E8A838] rounded-full transition-[width] duration-75"
                style={{ width: `${progressPct}%` }}
              />
            </div>
          </div>
        )}

        {/* Compact Controls Row */}
        <div className="flex items-center justify-between gap-3 pt-1">
          <div className="flex items-center gap-1.5 sm:gap-2.5">
            {mode === 'vod' && playback?.prev_episode && (
              <button
                type="button"
                onClick={goToPrevEpisode}
                aria-label="Предыдущая серия"
                title={`Серия ${playback.prev_episode.episode_number}`}
                className="w-8 h-8 rounded-full hover:bg-white/15 flex items-center justify-center text-slate-200 cursor-pointer"
              >
                <SkipBack className="w-4 h-4" />
              </button>
            )}

            <button
              type="button"
              onClick={togglePlay}
              aria-label={playing ? 'Пауза' : 'Воспроизвести'}
              className="w-9 h-9 rounded-full bg-white/15 hover:bg-white/25 backdrop-blur-md flex items-center justify-center text-white cursor-pointer transition-colors"
            >
              {playing ? (
                <Pause className="w-4 h-4 fill-current" />
              ) : (
                <Play className="w-4 h-4 fill-current ml-0.5" />
              )}
            </button>

            {mode === 'vod' && playback?.next_episode && (
              <button
                type="button"
                onClick={goToNextEpisode}
                aria-label="Следующая серия"
                title={`Серия ${playback.next_episode.episode_number}`}
                className="h-8 px-2.5 rounded-full hover:bg-white/15 flex items-center gap-1 text-xs text-slate-200 cursor-pointer"
              >
                <SkipForward className="w-4 h-4" />
                <span className="hidden md:inline">Следующая</span>
              </button>
            )}

            {/* Hover-expandable volume control */}
            <div className="group/vol flex items-center">
              <button
                type="button"
                onClick={() => setMuted((m) => !m)}
                aria-label={muted || volume === 0 ? 'Включить звук' : 'Выключить звук'}
                className="w-9 h-9 rounded-full hover:bg-white/15 flex items-center justify-center text-slate-200 cursor-pointer"
              >
                {muted || volume === 0 ? (
                  <VolumeX className="w-4 h-4" />
                ) : volume < 0.5 ? (
                  <Volume1 className="w-4 h-4" />
                ) : (
                  <Volume2 className="w-4 h-4" />
                )}
              </button>
              <div className="w-0 overflow-hidden group-hover/vol:w-20 transition-all duration-200 flex items-center">
                <input
                  type="range"
                  aria-label="Громкость"
                  min={0}
                  max={1}
                  step={0.05}
                  value={muted ? 0 : volume}
                  onChange={(e) => {
                    const val = Number(e.target.value);
                    setVolume(val);
                    setMuted(val === 0);
                  }}
                  className="w-18 ml-1 accent-[#E8A838] cursor-pointer"
                />
              </div>
            </div>

            {mode !== 'live' && (
              <span className="text-xs font-mono tabular-nums text-slate-200/90">
                {formatDuration(Math.floor(currentTime))} / {formatDuration(Math.floor(effDur))}
              </span>
            )}
          </div>

          {/* Right compact icons: Seasons & Episodes drawer / Torrent Pack files / External Player / Remux / Gear Settings / PiP / Fullscreen */}
          <div className="relative flex items-center gap-1.5">
            {torrentCtx && (
              <>
                {torrentRemuxAvailable && (
                  <button
                    type="button"
                    onClick={handleToggleRemux}
                    className={`h-9 px-3 rounded-full backdrop-blur-md border text-xs font-medium whitespace-nowrap cursor-pointer transition-colors ${
                      torrentCtx.remuxActive
                        ? 'bg-[#E8A838] text-[#0F1115] border-[#E8A838] font-semibold'
                        : 'bg-black/45 border-white/10 hover:bg-white/15 text-slate-100'
                    }`}
                  >
                    {torrentCtx.remuxActive ? 'AAC Ремукс' : 'Оригинал'}
                  </button>
                )}

                {torrentCtx.files.length > 1 && (
                  <button
                    type="button"
                    onClick={() => {
                      setTorrentFilesDrawerOpen((o) => !o);
                      setExternalMenuOpen(false);
                      setSettingsOpen(false);
                    }}
                    className={`h-9 px-3 rounded-full backdrop-blur-md border text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
                      torrentFilesDrawerOpen
                        ? 'bg-[#E8A838] text-[#0F1115] border-[#E8A838] font-semibold'
                        : 'bg-black/45 border-white/10 hover:bg-white/15 text-slate-100'
                    }`}
                  >
                    <ListVideo className="w-3.5 h-3.5" aria-hidden="true" />
                    <span className="hidden sm:inline">Файлы ({torrentCtx.files.length})</span>
                  </button>
                )}

                <div className="relative">
                  <button
                    type="button"
                    onClick={() => {
                      setExternalMenuOpen((o) => !o);
                      setTorrentFilesDrawerOpen(false);
                      setSettingsOpen(false);
                    }}
                    className={`h-9 px-3 rounded-full backdrop-blur-md border text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
                      externalMenuOpen
                        ? 'bg-[#E8A838] text-[#0F1115] border-[#E8A838] font-semibold'
                        : 'bg-black/45 border-white/10 hover:bg-white/15 text-slate-100'
                    }`}
                  >
                    <ExternalLink className="w-3.5 h-3.5" aria-hidden="true" />
                    <span className="hidden sm:inline">Внешний плеер</span>
                  </button>

                  {externalMenuOpen && (
                    <div className="absolute right-0 bottom-11 w-64 p-2.5 rounded-2xl bg-[#12161E]/95 backdrop-blur-xl border border-white/12 shadow-2xl space-y-1.5 text-xs z-30">
                      <div className="px-2 py-1 text-[11px] font-medium text-slate-400">
                        Открыть во внешнем плеере
                      </div>
                      {torrentCtx.externalLinks?.vlc && (
                        <a
                          href={torrentCtx.externalLinks.vlc}
                          className="w-full h-8 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-white flex items-center justify-between"
                        >
                          <span>VLC (vlc://)</span>
                          <ExternalLink className="w-3.5 h-3.5 text-[#E8A838]" />
                        </a>
                      )}
                      {torrentCtx.externalLinks?.intent && (
                        <a
                          href={torrentCtx.externalLinks.intent}
                          className="w-full h-8 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-white flex items-center justify-between"
                        >
                          <span>MX Player / Android intent</span>
                          <ExternalLink className="w-3.5 h-3.5 text-[#E8A838]" />
                        </a>
                      )}
                      <button
                        type="button"
                        onClick={() => void handleCopyTorrentLink()}
                        className="w-full h-8 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-white flex items-center justify-between cursor-pointer"
                      >
                        <span>Копировать HTTP-ссылку</span>
                        <Copy className="w-3.5 h-3.5 text-slate-300" />
                      </button>
                    </div>
                  )}
                </div>
              </>
            )}

            {hasSeriesPicker && (
              <button
                type="button"
                onClick={() => {
                  setEpisodesDrawerOpen((o) => !o);
                  setSettingsOpen(false);
                }}
                aria-label="Сезоны и серии"
                className={`h-9 px-3 rounded-full backdrop-blur-md border text-xs font-medium inline-flex items-center gap-1.5 whitespace-nowrap cursor-pointer transition-colors ${
                  episodesDrawerOpen
                    ? 'bg-[#E8A838] text-[#0F1115] border-[#E8A838] font-semibold'
                    : 'bg-black/45 border-white/10 hover:bg-white/15 text-slate-100'
                }`}
              >
                <ListVideo className="w-3.5 h-3.5" aria-hidden="true" />
                <span className="hidden sm:inline">Сезоны и серии</span>
              </button>
            )}

            {mode === 'vod' && (
              <div className="relative">
                <button
                  type="button"
                  onClick={() => {
                    setSettingsOpen((o) => !o);
                    setEpisodesDrawerOpen(false);
                  }}
                  aria-label="Настройки плеера"
                  className={`w-9 h-9 rounded-full backdrop-blur-md border flex items-center justify-center cursor-pointer transition-colors ${
                    settingsOpen
                      ? 'bg-[#E8A838] text-[#0F1115] border-[#E8A838]'
                      : 'bg-black/45 border-white/10 hover:bg-white/15 text-slate-100'
                  }`}
                >
                  <Settings className="w-4 h-4" />
                </button>

                {settingsOpen && (
                  <div className="absolute right-0 bottom-11 w-80 max-h-[75vh] overflow-y-auto p-3.5 rounded-2xl bg-[#12161E]/95 backdrop-blur-xl border border-white/12 shadow-2xl space-y-3.5 text-xs z-30">
                    {/* Audio / Voiceover */}
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-medium text-slate-400">Озвучка / источник</div>
                      {audioTracks.length > 0 ? (
                        <div className="space-y-1 max-h-40 overflow-y-auto pr-0.5">
                          {audioTracks.map((tr) => {
                            const active = playback?.selected_studio_key
                              ? tr.studio_key === playback.selected_studio_key
                              : tr.studio_name === selectedStudio &&
                                tr.audio_type === selectedAudioType;
                            const transports: Array<'http' | 'torrent'> =
                              tr.transports && tr.transports.length > 0 ? tr.transports : ['http'];
                            return (
                              <button
                                key={tr.audio_id || `${tr.studio_name}-${tr.audio_type}`}
                                type="button"
                                onClick={() => handleSelectAudioTrack(tr)}
                                className={`w-full px-2.5 py-2 rounded-lg text-left flex items-center justify-between gap-2 cursor-pointer transition-colors ${
                                  active
                                    ? 'bg-[#E8A838]/15 border border-[#E8A838]/60 text-[#F2B84B]'
                                    : 'bg-white/[0.05] border border-white/[0.07] hover:bg-white/12 text-slate-200'
                                }`}
                              >
                                <span className="truncate">{tr.audio_label}</span>
                                <span className="flex items-center gap-1 shrink-0">
                                  {transports.map((tp) => (
                                    <span
                                      key={tp}
                                      className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                                        tp === 'torrent'
                                          ? 'bg-emerald-500/15 text-emerald-300'
                                          : 'bg-sky-500/15 text-sky-300'
                                      }`}
                                    >
                                      {tp === 'torrent' ? 'Торрент' : 'HTTP'}
                                    </span>
                                  ))}
                                  {tr.qualities && tr.qualities.length > 0 && (
                                    <span className="font-mono text-[10px] text-slate-400">
                                      {tr.qualities
                                        .slice(0, 3)
                                        .map((q) => `${q}p`)
                                        .join(' · ')}
                                    </span>
                                  )}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      ) : (
                        <div className="px-2.5 py-2 rounded-lg bg-white/[0.04] border border-white/[0.06] text-slate-400">
                          Нет доступных озвучек
                        </div>
                      )}
                    </div>

                    {/* Quality variants of the selected voiceover (HTTP + torrent) */}
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-medium text-slate-400">
                        Качество
                        {playback?.selected_studio ? ` · ${playback.selected_studio}` : ''}
                      </div>
                      {studioQualityVariants.length > 0 ? (
                        <div className="space-y-1 max-h-44 overflow-y-auto pr-0.5">
                          {studioQualityVariants.map((variant, idx) => {
                            const height = Number(variant.resolution_height || 0);
                            const isTorrentVariant = variant.transport === 'torrent';
                            return (
                              <button
                                key={variant.variant_id || `${height}-${idx}`}
                                type="button"
                                onClick={() => handleSelectQualityVariant(variant)}
                                className={`w-full px-2.5 py-2 rounded-lg text-left flex items-center justify-between gap-2 cursor-pointer transition-colors ${
                                  variant.is_active
                                    ? 'bg-[#E8A838]/15 border border-[#E8A838]/60'
                                    : 'bg-white/[0.05] border border-white/[0.07] hover:bg-white/12'
                                }`}
                              >
                                <span className="flex items-center gap-1.5 min-w-0">
                                  <span
                                    className={`font-mono text-[11px] font-semibold ${
                                      variant.is_active ? 'text-[#F2B84B]' : 'text-white'
                                    }`}
                                  >
                                    {height > 0 ? `${height}p` : variant.quality}
                                  </span>
                                  {variant.video_codecs && variant.video_codecs.length > 0 && (
                                    <span className="text-[10px] uppercase text-slate-400 truncate">
                                      {variant.video_codecs.slice(0, 2).join('/')}
                                    </span>
                                  )}
                                  <span
                                    className={`px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0 ${
                                      isTorrentVariant
                                        ? 'bg-emerald-500/15 text-emerald-300'
                                        : 'bg-sky-500/15 text-sky-300'
                                    }`}
                                  >
                                    {isTorrentVariant ? 'Торрент' : 'HTTP'}
                                  </span>
                                </span>
                                <span className="font-mono text-[10px] text-slate-400 shrink-0 max-w-[45%] truncate text-right">
                                  {isTorrentVariant
                                    ? `▲ ${variant.seeders ?? 0}${
                                        variant.size_label ? ` · ${variant.size_label}` : ''
                                      }`
                                    : variant.source_name || 'HTTP'}
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      ) : (
                        <div className="flex flex-wrap gap-1">
                          {QUALITIES.map((q) => (
                            <button
                              key={q}
                              type="button"
                              onClick={() => {
                                const cur = videoRef.current?.currentTime || currentTimeRef.current;
                                if (cur > 1) pendingSeekSecRef.current = cur;
                                setQuality(q);
                                if (activeTitleId) {
                                  void api
                                    .saveTitlePref(profileId, activeTitleId, {
                                      studio_name: selectedStudio || null,
                                      audio_type: selectedAudioType || 'DUB',
                                      max_height: q,
                                    })
                                    .catch(() => {});
                                }
                                void switchVariant({ max_height: q });
                              }}
                              className={`flex-1 h-7 rounded-lg font-mono text-[11px] cursor-pointer ${
                                quality === q
                                  ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                                  : 'bg-white/[0.06] text-slate-300 hover:bg-white/10'
                              }`}
                            >
                              {q}p
                            </button>
                          ))}
                        </div>
                      )}
                    </div>

                    {/* Torrent transport controls (unified player) */}
                    {torrentCtx && (
                      <div className="space-y-2 pt-2 border-t border-white/10">
                        <div className="text-[11px] font-medium text-slate-400">
                          Торрент-поток
                          {torrentCtx.isMkv ? ' · MKV' : ''}
                        </div>

                        {torrentRemuxAvailable && (
                          <label className="flex items-center justify-between gap-2 cursor-pointer">
                            <span className="text-slate-200">AAC Ремукс (AC3/DTS → AAC)</span>
                            <input
                              type="checkbox"
                              checked={Boolean(torrentCtx.remuxActive)}
                              onChange={handleToggleRemux}
                              className="accent-[#E8A838]"
                            />
                          </label>
                        )}

                        {torrentCtx.files.length > 1 && (
                          <select
                            aria-label="Файл раздачи"
                            value={torrentCtx.selectedFileId}
                            onChange={(e) => {
                              const next = torrentCtx.files.find(
                                (f) => f.id === Number(e.target.value),
                              );
                              if (next) void handleSelectTorrentFile(next);
                            }}
                            className="w-full h-8 px-2.5 rounded-lg bg-white/[0.06] border border-white/10 text-xs text-white"
                          >
                            {torrentCtx.files.map((f) => (
                              <option key={f.id} value={f.id} className="bg-[#12161E]">
                                {f.name}
                              </option>
                            ))}
                          </select>
                        )}

                        <div className="flex flex-wrap items-center gap-1.5">
                          {torrentCtx.externalLinks?.vlc && (
                            <a
                              href={torrentCtx.externalLinks.vlc}
                              className="h-7 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-white text-[11px] inline-flex items-center gap-1"
                            >
                              <ExternalLink className="w-3 h-3 text-[#E8A838]" aria-hidden="true" />
                              <span>VLC</span>
                            </a>
                          )}
                          {torrentCtx.externalLinks?.intent && (
                            <a
                              href={torrentCtx.externalLinks.intent}
                              className="h-7 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-white text-[11px] inline-flex items-center gap-1"
                            >
                              <ExternalLink className="w-3 h-3 text-[#E8A838]" aria-hidden="true" />
                              <span>MX Player</span>
                            </a>
                          )}
                          <button
                            type="button"
                            onClick={() => void handleCopyTorrentLink()}
                            className="h-7 px-2.5 rounded-lg bg-white/[0.06] hover:bg-white/12 text-white text-[11px] inline-flex items-center gap-1 cursor-pointer"
                          >
                            <Copy className="w-3 h-3 text-slate-300" aria-hidden="true" />
                            <span>HTTP-ссылка</span>
                          </button>
                        </div>
                      </div>
                    )}

                    {/* Speed */}
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-medium text-slate-400">Скорость</div>
                      <select
                        aria-label="Скорость воспроизведения"
                        value={speed}
                        onChange={(e) => setSpeed(Number(e.target.value))}
                        className="w-full h-7 px-2 rounded-lg bg-white/[0.06] border border-white/10 font-mono text-[11px] text-white"
                      >
                        {SPEEDS.map((sp) => (
                          <option key={sp} value={sp} className="bg-[#12161E]">
                            {sp}x
                          </option>
                        ))}
                      </select>
                    </div>

                    {/* Subtitles */}
                    <div className="space-y-2 pt-2 border-t border-white/10">
                      <div className="flex items-center justify-between">
                        <span className="text-[11px] font-medium text-slate-400 flex items-center gap-1">
                          <Subtitles className="w-3.5 h-3.5" aria-hidden="true" />
                          <span>Субтитры (VTT / SRT)</span>
                        </span>
                        <label className="text-[11px] text-[#F2B84B] hover:underline cursor-pointer">
                          Загрузить файл
                          <input
                            type="file"
                            accept=".vtt,.srt,text/vtt"
                            onChange={handleLocalSubUpload}
                            className="hidden"
                          />
                        </label>
                      </div>

                      <select
                        aria-label="Дорожка субтитров"
                        value={selectedSubId}
                        onChange={(e) => setSelectedSubId(e.target.value)}
                        className="w-full h-8 px-2.5 rounded-lg bg-white/[0.06] border border-white/10 text-xs text-white"
                      >
                        <option value="off" className="bg-[#12161E]">
                          Выкл (Без субтитров)
                        </option>
                        {subtitleTracks.map((st) => (
                          <option key={st.id} value={st.id} className="bg-[#12161E]">
                            {st.label} ({st.format.toUpperCase()})
                          </option>
                        ))}
                      </select>

                      {selectedSubId !== 'off' && (
                        <div className="space-y-2 pt-1">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[11px] text-slate-400">Размер: {subFontSize}px</span>
                            <input
                              type="range"
                              min={14}
                              max={32}
                              step={1}
                              value={subFontSize}
                              onChange={(e) => setSubFontSize(Number(e.target.value))}
                              className="w-28 accent-[#E8A838]"
                            />
                          </div>
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[11px] text-slate-400">
                              Фон: {Math.round(subBgOpacity * 100)}%
                            </span>
                            <input
                              type="range"
                              min={0}
                              max={0.9}
                              step={0.05}
                              value={subBgOpacity}
                              onChange={(e) => setSubBgOpacity(Number(e.target.value))}
                              className="w-28 accent-[#E8A838]"
                            />
                          </div>
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[11px] text-slate-400">
                              Сдвиг: {subOffsetSec >= 0 ? `+${subOffsetSec.toFixed(1)}` : subOffsetSec.toFixed(1)}с
                            </span>
                            <div className="flex items-center gap-1">
                              <button
                                type="button"
                                onClick={() => setSubOffsetSec((v) => Math.round((v - 0.5) * 10) / 10)}
                                className="px-2 h-6 rounded bg-white/[0.08] hover:bg-white/15 font-mono cursor-pointer"
                              >
                                −0.5с
                              </button>
                              <button
                                type="button"
                                onClick={() => setSubOffsetSec(0)}
                                className="px-1.5 h-6 rounded bg-white/[0.06] hover:bg-white/15 text-[10px] cursor-pointer"
                              >
                                0
                              </button>
                              <button
                                type="button"
                                onClick={() => setSubOffsetSec((v) => Math.round((v + 0.5) * 10) / 10)}
                                className="px-2 h-6 rounded bg-white/[0.08] hover:bg-white/15 font-mono cursor-pointer"
                              >
                                +0.5с
                              </button>
                            </div>
                          </div>
                        </div>
                      )}
                    </div>

                    {/* Automation toggles */}
                    <div className="space-y-2 pt-2 border-t border-white/10">
                      <label className="flex items-center justify-between gap-2 cursor-pointer">
                        <span className="text-slate-200">Автопропуск опенинга/концовки</span>
                        <input
                          type="checkbox"
                          checked={autoSkipCredits}
                          onChange={(e) => setAutoSkipCredits(e.target.checked)}
                          className="accent-[#E8A838]"
                        />
                      </label>
                      <label className="flex items-center justify-between gap-2 cursor-pointer">
                        <span className="text-slate-200">Автопереход следующей серии</span>
                        <input
                          type="checkbox"
                          checked={autoNextEpisode}
                          onChange={(e) => setAutoNextEpisode(e.target.checked)}
                          className="accent-[#E8A838]"
                        />
                      </label>
                    </div>

                    {/* Safe Cast inside ⚙ Settings (ONLY allow_cast=true devices) */}
                    <div className="space-y-1.5 pt-2 border-t border-white/10">
                      <div className="text-[11px] font-medium text-slate-400 flex items-center gap-1.5">
                        <Cast className="w-3.5 h-3.5 text-[#E8A838]" aria-hidden="true" />
                        <span>Передать на устройство</span>
                      </div>
                      {castDevices.length > 0 ? (
                        <div className="space-y-1">
                          {castDevices.map((dev) => (
                            <button
                              key={dev.device_id}
                              type="button"
                              disabled={sendingTv}
                              onClick={() => void handleCastToTv(dev)}
                              className="w-full px-2.5 py-2 rounded-lg bg-white/[0.05] hover:bg-white/12 disabled:opacity-50 text-left flex items-center justify-between gap-2 cursor-pointer transition-colors"
                            >
                              <span className="text-white truncate">{dev.device_name}</span>
                              <span
                                className={`text-[10px] shrink-0 ${
                                  dev.ws_connected ? 'text-emerald-400' : 'text-slate-500'
                                }`}
                              >
                                {dev.ws_connected ? 'онлайн' : 'офлайн'}
                              </span>
                            </button>
                          ))}
                        </div>
                      ) : (
                        <p className="text-[11px] text-slate-500 leading-relaxed">
                          Нет разрешённых устройств. Включите Cast в «Настройки → Устройства и ТВ».
                        </p>
                      )}
                    </div>

                    {/* Offline Cache Button */}
                    <div className="pt-2 border-t border-white/10">
                      <button
                        type="button"
                        disabled={cacheBusy || Boolean(playback?.is_cached)}
                        onClick={() => void handleQueueCurrentEpisodeCache()}
                        className="w-full h-8 px-3 rounded-lg bg-white/[0.08] hover:bg-white/15 disabled:opacity-60 text-white font-medium flex items-center justify-center gap-1.5 cursor-pointer"
                      >
                        {playback?.is_cached ? (
                          <>
                            <Check className="w-3.5 h-3.5 text-emerald-400" />
                            <span>Серия уже в кэше</span>
                          </>
                        ) : (
                          <>
                            <Download className="w-3.5 h-3.5 text-[#E8A838]" />
                            <span>{cacheBusy ? 'Добавление...' : 'Скачать серию в кэш'}</span>
                          </>
                        )}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            <button
              type="button"
              onClick={togglePiP}
              aria-label="Картинка в картинке"
              className="w-9 h-9 rounded-full hover:bg-white/15 flex items-center justify-center text-slate-200 cursor-pointer"
            >
              <PictureInPicture2 className="w-4 h-4" />
            </button>

            <button
              type="button"
              onClick={toggleFullscreen}
              aria-label={isFullscreen ? 'Выйти из полноэкранного режима' : 'На весь экран'}
              className="w-9 h-9 rounded-full hover:bg-white/15 flex items-center justify-center text-slate-200 cursor-pointer"
            >
              {isFullscreen ? <Minimize className="w-4 h-4" /> : <Maximize className="w-4 h-4" />}
            </button>
          </div>
        </div>
      </div>

      {/* Right Translucent Slide-Over Drawer: Seasons & Episodes Picker (works inside Fullscreen too) */}
      {episodesDrawerOpen && hasSeriesPicker && (
        <aside
          aria-label="Выбор сезона и серии"
          onPointerDown={(e) => e.stopPropagation()}
          className="absolute top-0 right-0 bottom-0 z-40 w-full max-w-sm bg-[#0F1115]/90 backdrop-blur-xl border-l border-white/12 shadow-2xl flex flex-col"
        >
          <div className="px-4 py-3.5 border-b border-white/10 flex items-center justify-between gap-2">
            <div className="min-w-0">
              <h3 className="text-sm font-semibold text-white truncate">Сезоны и серии</h3>
              <p className="text-[11px] text-slate-400 truncate">
                {titleDetail?.title || playback?.display_title}
              </p>
            </div>
            <button
              type="button"
              onClick={() => setEpisodesDrawerOpen(false)}
              aria-label="Закрыть список серий"
              className="w-8 h-8 rounded-lg bg-white/[0.07] hover:bg-white/15 flex items-center justify-center text-slate-200 cursor-pointer shrink-0"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          {/* Horizontal Season Tabs + Related Anime Seasons */}
          {(drawerSeasons.length > 1 || (titleDetail?.related_titles && titleDetail.related_titles.length > 0)) && (
            <div className="px-4 py-2.5 border-b border-white/10 flex items-center gap-1.5 overflow-x-auto no-scrollbar">
              {drawerSeasons.map((s) => {
                const active = activeDrawerSeason?.season_number === s.season_number;
                return (
                  <button
                    key={s.season_number}
                    type="button"
                    onClick={() => setDrawerSeasonNum(s.season_number)}
                    className={`h-8 px-3 rounded-lg text-xs font-medium whitespace-nowrap shrink-0 cursor-pointer transition-colors ${
                      active
                        ? 'bg-[#E8A838] text-[#0F1115] font-semibold'
                        : 'bg-white/[0.06] text-slate-300 hover:bg-white/12 hover:text-white'
                    }`}
                  >
                    Сезон {s.season_number}
                  </button>
                );
              })}

              {(titleDetail?.related_titles || []).map((rel) => (
                <button
                  key={rel.title_id}
                  type="button"
                  onClick={() => void handleSwitchRelatedTitle(rel.title_id, rel.title)}
                  title={`Перейти к «${rel.title}» (${rel.year})`}
                  className="h-8 px-3 rounded-lg text-xs font-medium whitespace-nowrap shrink-0 bg-white/[0.05] border border-white/10 text-slate-300 hover:border-[#E8A838]/60 hover:text-white cursor-pointer transition-colors"
                >
                  {rel.title} ({rel.year})
                </button>
              ))}
            </div>
          )}

          {/* Episode List with Auto-Scroll, Progress Bar & Offline Cache Badge */}
          <div className="flex-1 overflow-y-auto p-3 space-y-2">
            {(activeDrawerSeason?.episodes || []).map((ep) => {
              const isCurrent = ep.episode_id === currentEpId;
              const pct =
                ep.duration_sec > 0
                  ? Math.min(100, Math.round((ep.position_sec / ep.duration_sec) * 100))
                  : 0;
              return (
                <button
                  key={ep.episode_id}
                  ref={isCurrent ? activeEpisodeItemRef : null}
                  type="button"
                  onClick={() =>
                    handleSelectDrawerEpisode(ep.episode_id, ep.season_number, ep.episode_number)
                  }
                  className={`w-full p-3 rounded-xl border text-left transition-colors space-y-2 cursor-pointer ${
                    isCurrent
                      ? 'bg-[#E8A838]/15 border-[#E8A838]/70'
                      : 'bg-white/[0.04] border-white/[0.07] hover:bg-white/[0.09] hover:border-white/20'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex items-center gap-2">
                      <span className="font-mono tabular-nums text-xs font-semibold text-[#F2B84B] shrink-0">
                        Э{String(ep.episode_number).padStart(2, '0')}
                      </span>
                      <span className="text-xs font-semibold text-white truncate">
                        {ep.title}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {ep.cache_status === 'READY' && (
                        <span className="px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300 text-[10px] font-medium inline-flex items-center gap-0.5">
                          <HardDrive className="w-2.5 h-2.5" aria-hidden="true" />
                          <span>Кэш</span>
                        </span>
                      )}
                      {ep.is_completed ? (
                        <Check className="w-3.5 h-3.5 text-emerald-400" aria-label="Просмотрено" />
                      ) : isCurrent ? (
                        <Play className="w-3.5 h-3.5 text-[#E8A838] fill-current" aria-hidden="true" />
                      ) : null}
                    </div>
                  </div>

                  <div className="flex items-center justify-between text-[11px] text-slate-400 font-mono tabular-nums">
                    <span>{formatDuration(ep.duration_sec)}</span>
                    {ep.is_completed ? (
                      <span className="text-emerald-400">Просмотрено</span>
                    ) : pct > 0 ? (
                      <span>{pct}%</span>
                    ) : null}
                  </div>

                  <div className="h-1 w-full bg-white/10 rounded-full overflow-hidden">
                    <div
                      className={`h-full ${ep.is_completed ? 'bg-emerald-400' : 'bg-[#E8A838]'}`}
                      style={{ width: `${ep.is_completed ? 100 : pct}%` }}
                    />
                  </div>
                </button>
              );
            })}
          </div>
        </aside>
      )}

      {/* Right Translucent Slide-Over Drawer: Torrent Pack File Picker */}
      {torrentCtx && torrentFilesDrawerOpen && torrentCtx.files.length > 0 && (
        <aside
          aria-label="Файлы торрент-раздачи"
          onPointerDown={(e) => e.stopPropagation()}
          className="absolute top-0 right-0 bottom-0 z-40 w-full max-w-sm bg-[#0F1115]/90 backdrop-blur-xl border-l border-white/12 shadow-2xl flex flex-col"
        >
          <div className="px-4 py-3.5 border-b border-white/10 flex items-center justify-between gap-2">
            <div className="min-w-0">
              <h3 className="text-sm font-semibold text-white truncate">Файлы раздачи</h3>
              <p className="text-[11px] text-slate-400 truncate">
                {torrentData?.candidate.title || playback?.display_title || 'TorrServer'}
              </p>
            </div>
            <button
              type="button"
              onClick={() => setTorrentFilesDrawerOpen(false)}
              aria-label="Закрыть список файлов"
              className="w-8 h-8 rounded-lg bg-white/[0.07] hover:bg-white/15 flex items-center justify-center text-slate-200 cursor-pointer shrink-0"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
          <div className="flex-1 overflow-y-auto p-3 space-y-2">
            {torrentCtx.files.map((f) => {
              const isCurrent = f.id === torrentCtx.selectedFileId;
              return (
                <button
                  key={f.id}
                  type="button"
                  disabled={torrentSwitching}
                  onClick={() => void handleSelectTorrentFile(f)}
                  className={`w-full p-3 rounded-xl border text-left transition-colors space-y-1 cursor-pointer disabled:opacity-60 ${
                    isCurrent
                      ? 'bg-[#E8A838]/15 border-[#E8A838]/70'
                      : 'bg-white/[0.04] border-white/[0.07] hover:bg-white/[0.09] hover:border-white/20'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <span className="text-xs font-medium text-white break-words">{f.name}</span>
                    {isCurrent && (
                      <Play className="w-3.5 h-3.5 text-[#E8A838] fill-current shrink-0 mt-0.5" aria-hidden="true" />
                    )}
                  </div>
                  <div className="flex items-center justify-between text-[11px] text-slate-400 font-mono">
                    <span>
                      {f.season != null && f.episode != null
                        ? `S${String(f.season).padStart(2, '0')}E${String(f.episode).padStart(2, '0')}`
                        : `Файл #${f.id}`}
                    </span>
                    <span>{f.size_label}</span>
                  </div>
                </button>
              );
            })}
          </div>
        </aside>
      )}
    </div>
  );
}
