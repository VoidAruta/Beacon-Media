import test from 'node:test';
import assert from 'node:assert/strict';
import { appendRemuxSessionId } from './api';
import {
  findMatchingTorrentPackFile,
  formatReleaseTechSummary,
  groupTorrentCandidatesByVoiceover,
  normalizePlaybackOptionsTree,
  pickNextFailoverCandidate,
} from './playbackTree';
import type { ResolvedPlayback, TorrentCandidate, TorrentFileNode } from '../types';

function makePlayback(overrides: Partial<ResolvedPlayback> = {}): ResolvedPlayback {
  return {
    stream_id: 's1',
    title_id: 't1',
    episode_id: 'ep1',
    display_title: 'Test Show',
    display_subtitle: 'S01E01',
    stream_url: 'https://cdn1.example/ep1.m3u8',
    format: 'HLS',
    resolution_height: 1080,
    audio_label: 'AniLibria (RU)',
    selected_studio: 'AniLibria',
    selected_audio_type: 'DUB',
    selected_variant_id: 'http_anilibria_1080',
    selected_studio_key: 'anilibria',
    transport: 'http',
    available_audio: [],
    duration_sec: 1440,
    resume_position_sec: 0,
    expires_at: '2099-01-01T00:00:00Z',
    playback_options: {
      strategy: 'direct_first',
      torrents_enabled: true,
      torrents_searched: false,
      can_search_torrents: true,
      selected_variant_id: 'http_anilibria_1080',
      selected_audio_id: 'DUB:anilibria',
      selected_studio_key: 'anilibria',
      selected_transport: 'http',
      selected_resolution: 1080,
      total_variants: 3,
      transports_summary: {
        torrent: { count: 0, best_variant_id: null, max_height: 0, max_seeders: 0 },
        http: { count: 3, best_variant_id: 'http_anilibria_1080', max_height: 1080 },
      },
      voiceovers: [
        {
          audio_id: 'DUB:anilibria',
          studio_key: 'anilibria',
          studio_name: 'AniLibria',
          audio_label: 'AniLibria (RU)',
          audio_type: 'DUB',
          language: 'ru',
          is_selected: true,
          best_variant_id: 'http_anilibria_1080',
          transports: ['http'],
          max_height: 1080,
          qualities: [
            {
              height: 1080,
              quality_label: '1080p',
              is_selected: true,
              best_variant_id: 'http_anilibria_1080',
              releases: [
                {
                  variant_id: 'http_anilibria_1080',
                  transport: 'http',
                  source_id: 'src1',
                  source_name: 'AniLiberty',
                  provider_key: 'online_extractors',
                  quality: '1080p',
                  resolution_height: 1080,
                  seeders: 0,
                  score: 90,
                  is_active: true,
                },
                {
                  variant_id: 'http_anilibria_mirror_720',
                  transport: 'http',
                  source_id: 'src2',
                  source_name: 'Kodik',
                  provider_key: 'online_extractors',
                  quality: '720p',
                  resolution_height: 720,
                  seeders: 0,
                  score: 80,
                },
              ],
            },
          ],
        },
        {
          audio_id: 'DUB:anidub',
          studio_key: 'anidub',
          studio_name: 'AniDUB',
          audio_label: 'AniDUB (RU)',
          audio_type: 'DUB',
          language: 'ru',
          is_selected: false,
          best_variant_id: 'http_anidub_1080',
          transports: ['http'],
          max_height: 1080,
          qualities: [
            {
              height: 1080,
              quality_label: '1080p',
              is_selected: false,
              best_variant_id: 'http_anidub_1080',
              releases: [
                {
                  variant_id: 'http_anidub_1080',
                  transport: 'http',
                  source_id: 'src2',
                  source_name: 'Kodik',
                  provider_key: 'online_extractors',
                  quality: '1080p',
                  resolution_height: 1080,
                  seeders: 0,
                  score: 75,
                },
              ],
            },
          ],
        },
      ],
    },
    ...overrides,
  };
}

test('appendRemuxSessionId attaches session_id only to remux URLs and stays idempotent', () => {
  const url = '/api/web/v1/torrents/remux?hash=abc&index=1&start=120';
  const withSid = appendRemuxSessionId(url, 'tab_sess_42');
  assert.equal(withSid, '/api/web/v1/torrents/remux?hash=abc&index=1&start=120&session_id=tab_sess_42');
  assert.equal(appendRemuxSessionId(withSid, 'other'), withSid);
  assert.equal(appendRemuxSessionId('/api/web/v1/torrents/stream?hash=abc&index=1', 'tab_sess_42'), '/api/web/v1/torrents/stream?hash=abc&index=1');
});

test('pickNextFailoverCandidate prioritizes same-voiceover HTTP -> any HTTP -> torrent -> anime torrent fetch', () => {
  const pb = makePlayback();
  const tried = new Set<string>(['http_anilibria_1080']);

  // Step 1: same voiceover HTTP mirror
  const step1 = pickNextFailoverCandidate(pb, tried, 'ANIME', false);
  assert.equal(step1.action, 'switch_variant');
  if (step1.action === 'switch_variant') {
    assert.equal(step1.variantId, 'http_anilibria_mirror_720');
    assert.equal(step1.reason, 'same_voiceover_http');
  }

  // Step 2: other voiceover HTTP
  tried.add('http_anilibria_mirror_720');
  const step2 = pickNextFailoverCandidate(pb, tried, 'ANIME', false);
  assert.equal(step2.action, 'switch_variant');
  if (step2.action === 'switch_variant') {
    assert.equal(step2.variantId, 'http_anidub_1080');
    assert.equal(step2.reason, 'any_http');
  }

  // Step 3: ANIME with torrents_searched=false triggers fetch_torrents
  tried.add('http_anidub_1080');
  const step3 = pickNextFailoverCandidate(pb, tried, 'ANIME', false);
  assert.equal(step3.action, 'fetch_torrents');

  // Step 4: after torrents already requested with no remaining variants -> exhausted
  const step4 = pickNextFailoverCandidate(pb, tried, 'ANIME', true);
  assert.equal(step4.action, 'exhausted');
});

test('pickNextFailoverCandidate falls back to torrent variant when present', () => {
  const pb = makePlayback();
  pb.playback_options!.torrents_searched = true;
  pb.playback_options!.voiceovers[0].qualities[0].releases.push({
    variant_id: 'tor_anilibria_1080',
    transport: 'torrent',
    source_id: 'jacred',
    source_name: 'JacRed',
    provider_key: 'jacred',
    quality: '1080p',
    resolution_height: 1080,
    seeders: 45,
    score: 95,
    browser_compatible: true,
  });
  const tried = new Set<string>(['http_anilibria_1080', 'http_anilibria_mirror_720', 'http_anidub_1080']);
  const decision = pickNextFailoverCandidate(pb, tried, 'MOVIE', false);
  assert.equal(decision.action, 'switch_variant');
  if (decision.action === 'switch_variant') {
    assert.equal(decision.variantId, 'tor_anilibria_1080');
    assert.equal(decision.transport, 'torrent');
  }
});

test('findMatchingTorrentPackFile matches by matched_episode_id, (season, episode), or filename', () => {
  const files: TorrentFileNode[] = [
    { id: 1, path: 'Show/S01E01.mkv', name: 'Show.S01E01.1080p.mkv', length: 1000, size_label: '1 GB', is_video: true, season: 1, episode: 1, matched_episode_id: 'ep_1' },
    { id: 2, path: 'Show/S01E02.mkv', name: 'Show.S01E02.1080p.mkv', length: 1000, size_label: '1 GB', is_video: true, season: 1, episode: 2, matched_episode_id: 'ep_2' },
    { id: 3, path: 'Show/03.mkv', name: 'Show - 03 [1080p].mkv', length: 1000, size_label: '1 GB', is_video: true, season: null, episode: null },
  ];

  assert.equal(findMatchingTorrentPackFile(files, { episodeId: 'ep_2', seasonNumber: 1, episodeNumber: 2 })?.id, 2);
  assert.equal(findMatchingTorrentPackFile(files, { seasonNumber: 1, episodeNumber: 1 })?.id, 1);
  assert.equal(findMatchingTorrentPackFile(files, { seasonNumber: 1, episodeNumber: 3 })?.id, 3);
  assert.equal(findMatchingTorrentPackFile(files, { seasonNumber: 2, episodeNumber: 5 }), null);
});

test('groupTorrentCandidatesByVoiceover groups by studio and quality descending', () => {
  const cands: TorrentCandidate[] = [
    {
      title: 'Dorama.E01-16.1080p.WEB-DL.SoftBox',
      source_id: 'jacred',
      source_name: 'JacRed',
      provider_key: 'jacred',
      size_bytes: 10_000_000_000,
      size_label: '10 GB',
      seeders: 40,
      peers: 5,
      quality: '1080p',
      resolution_height: 1080,
      audio_studio_key: 'softbox',
      audio_studio_name: 'SoftBox',
      audio_tags: ['SoftBox'],
      is_raw_original: false,
      link: 'magnet:?xt=1',
    },
    {
      title: 'Dorama.E01-16.720p.SoftBox',
      source_id: 'jacred',
      source_name: 'JacRed',
      provider_key: 'jacred',
      size_bytes: 5_000_000_000,
      size_label: '5 GB',
      seeders: 15,
      peers: 2,
      quality: '720p',
      resolution_height: 720,
      audio_studio_key: 'softbox',
      audio_studio_name: 'SoftBox',
      audio_tags: ['SoftBox'],
      is_raw_original: false,
      link: 'magnet:?xt=2',
    },
    {
      title: 'Dorama.E01-16.1080p.FSG.Mania',
      source_id: 'rutor',
      source_name: 'Rutor',
      provider_key: 'torznab',
      size_bytes: 12_000_000_000,
      size_label: '12 GB',
      seeders: 65,
      peers: 10,
      quality: '1080p',
      resolution_height: 1080,
      audio_studio_key: 'mania',
      audio_studio_name: 'FSG Mania',
      audio_tags: ['FSG Mania', 'Sub'],
      is_raw_original: false,
      link: 'magnet:?xt=3',
    },
  ];

  const grouped = groupTorrentCandidatesByVoiceover(cands);
  assert.equal(grouped.length, 2);
  assert.equal(grouped[0].label, 'FSG Mania');
  assert.equal(grouped[1].label, 'SoftBox');
  assert.deepEqual(
    grouped[1].qualities.map((q) => q.height),
    [1080, 720],
  );
});

test('normalizePlaybackOptionsTree synthesizes fallback tree when playback_options is absent', () => {
  const legacy = makePlayback({
    playback_options: null,
    available_audio: [
      {
        audio_id: 'DUB:lostfilm',
        studio_key: 'lostfilm',
        studio_name: 'LostFilm',
        audio_label: 'LostFilm (RU)',
        audio_type: 'DUB',
        transports: ['http'],
        qualities: [1080],
        best_variant_id: 'v_lf_1080',
      },
    ],
    quality_variants: [
      {
        variant_id: 'v_lf_1080',
        label: '1080p',
        quality: '1080p',
        resolution_height: 1080,
        studio_key: 'lostfilm',
        studio_name: 'LostFilm',
        audio_id: 'DUB:lostfilm',
        audio_type: 'DUB',
        transport: 'http',
        seeders: 0,
        is_active: true,
      },
    ],
  });

  const tree = normalizePlaybackOptionsTree(legacy);
  assert.ok(tree);
  assert.equal(tree!.voiceovers.length, 1);
  assert.equal(tree!.voiceovers[0].studio_name, 'LostFilm');
  assert.equal(tree!.voiceovers[0].qualities[0].height, 1080);

  const badges = formatReleaseTechSummary({
    variant_id: 'v1',
    transport: 'torrent',
    source_id: 's',
    source_name: 's',
    provider_key: 'jacred',
    quality: '4K',
    resolution_height: 2160,
    source_type: 'WEB-DL',
    video_codec: 'HEVC',
    bit_depth: 10,
    hdr_formats: ['HDR10', 'DV'],
    seeders: 10,
  });
  assert.deepEqual(badges, ['WEB-DL', 'HEVC 10-bit', 'HDR10+DV']);
});
