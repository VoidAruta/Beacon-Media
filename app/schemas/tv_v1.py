"""Pydantic v2 models matching BACKEND_CONTRACT.md 100%."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


# --- 2.1 System & Devices ---


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "beacon"
    api_version: str = "1.0"
    healthcheck_url: str = "/api/v1/health"
    server_time: str
    pairing_required: bool = False


class ProfileSummary(BaseModel):
    profile_id: str
    display_name: str
    ui_mode: Literal["senior_tv", "web_full"]
    onboarding_completed: bool
    content_filters_summary: str


class ProfilesResponse(BaseModel):
    profiles: list[ProfileSummary]


class HardwareInfo(BaseModel):
    model: str | None = None
    abi: str | None = None
    ram_mb: int | None = None
    android_sdk: int | None = None


class DeviceRegisterRequest(BaseModel):
    device_id: str = Field(..., min_length=2, max_length=128)
    device_name: str = Field(..., min_length=1, max_length=128)
    profile_id: str = Field(..., min_length=1, max_length=64)
    pairing_pin: str | None = None
    hardware: HardwareInfo | None = None


class RemoteConfigFull(BaseModel):
    completion_threshold_percent: int = 93
    progress_save_interval_sec: int = 15
    binge_prompt_before_end_sec: int = 35
    binge_countdown_sec: int = 10
    binge_max_unattended_episodes: int = 3
    default_max_height: int = 1080


class DeviceRegisterResponse(BaseModel):
    device_id: str
    device_token: str
    profile_id: str
    profile_name: str
    server_time: str
    remote_config: RemoteConfigFull


# --- 2.2 Home & Cards ---


class TitleCard(BaseModel):
    title_id: str
    type: Literal["MOVIE", "SERIES"]
    title: str
    year: int
    duration_minutes: int
    seasons_count: int | None = None
    poster_url: str | None = None
    short_tagline: str
    badge_type: str = "NONE"
    badge_text: str | None = None


class PinnedItem(BaseModel):
    pin_id: str
    badge_text: str
    expires_at: str
    card: TitleCard


class ContinueWatchingItem(BaseModel):
    title_id: str
    type: Literal["MOVIE", "SERIES"]
    title: str
    year: int
    poster_url: str | None = None
    backdrop_url: str | None = None
    episode_id: str = Field(..., min_length=1)
    season_number: int
    episode_number: int
    episode_label: str
    position_sec: int
    duration_sec: int
    progress_percent: int
    cta_label: str
    badge_type: str = "NONE"
    badge_text: str | None = None
    updated_at: str


class HomeShelf(BaseModel):
    shelf_id: str
    title: str
    items: list[TitleCard]


class SurveyStep2Option(BaseModel):
    code: str
    label: str


class SurveyStep2Template(BaseModel):
    question: str
    options: list[SurveyStep2Option]


class SurveyPolicy(BaseModel):
    profile_confidence: float
    ask_on_movie_end: bool = True
    ask_on_season_end: bool = True
    ask_on_series_end: bool = True
    ask_step2: bool = True
    cooldown_completed_titles: int = 0
    auto_dismiss_sec: int = 15
    step2_templates: dict[str, SurveyStep2Template]


class HomeRemoteConfig(BaseModel):
    completion_threshold_percent: int = 93
    binge_prompt_before_end_sec: int = 35
    binge_countdown_sec: int = 10
    binge_max_unattended_episodes: int = 3


class HomeResponse(BaseModel):
    snapshot_version: str
    server_time: str
    onboarding_required: bool
    remote_config: HomeRemoteConfig
    pinned_item: PinnedItem | None = None
    continue_watching: list[ContinueWatchingItem]
    shelves: list[HomeShelf]
    watched_count: int
    survey_policy: SurveyPolicy


# --- 2.3 Watched ---


class WatchedItem(BaseModel):
    title_id: str
    type: Literal["MOVIE", "SERIES"]
    title: str
    year: int
    poster_url: str | None = None
    watched_status: Literal["WATCHED", "WAITING_NEW_SEASON", "NEW_EPISODE_AVAILABLE"]
    status_label: str
    completed_at: str
    user_rating: str | None = None
    can_rewatch: bool = True


class WatchedResponse(BaseModel):
    items: list[WatchedItem]
    next_cursor: str | None = None
    has_more: bool


# --- 2.4 Title Details & Episodes ---


class PrimaryAction(BaseModel):
    mode: Literal["PLAY", "CONTINUE", "REWATCH"]
    button_label: str
    sub_label: str | None = None
    episode_id: str = Field(..., min_length=1)
    season_number: int
    episode_number: int
    position_sec: int
    duration_sec: int


class SeasonSummary(BaseModel):
    season_number: int
    label: str
    episodes_count: int
    is_watched: bool


class SurveyOverride(BaseModel):
    should_ask_on_finish: bool
    ask_step2: bool


class TitleDetailResponse(BaseModel):
    title_id: str
    type: Literal["MOVIE", "SERIES"]
    title: str
    year: int
    duration_label: str
    country_label: str
    genres_label: str
    rating_label: str
    short_description: str
    poster_url: str | None = None
    backdrop_url: str | None = None
    series_status: str
    watch_state: str
    primary_action: PrimaryAction
    seasons: list[SeasonSummary]
    survey_override: SurveyOverride


class EpisodeItem(BaseModel):
    episode_id: str = Field(..., min_length=1)
    season_number: int
    episode_number: int
    title: str
    subtitle: str | None = None
    duration_sec: int
    position_sec: int
    is_watched: bool
    credits_start_sec: int | None = None


class SeasonEpisodesResponse(BaseModel):
    title_id: str
    season_number: int
    total_seasons: int
    episodes: list[EpisodeItem]


# --- 2.5 Playback Resolve ---


class PlaybackResolveRequest(BaseModel):
    title_id: str = Field(..., min_length=1)
    episode_id: str = Field(..., min_length=1)
    max_height: int = Field(default=1080)
    preferred_format: str = Field(default="HLS")
    force_refresh: bool = False
    is_rewatch: bool = False

    @field_validator("max_height")
    @classmethod
    def clamp_max_height(cls, v: int) -> int:
        if v <= 480:
            return 480
        if v <= 720:
            return 720
        return 1080


class NextEpisodeInfo(BaseModel):
    episode_id: str = Field(..., min_length=1)
    season_number: int
    episode_number: int
    display_subtitle: str
    is_new_season_transition: bool


class PlaybackResolveResponse(BaseModel):
    stream_id: str
    title_id: str
    episode_id: str = Field(..., min_length=1)
    display_title: str
    display_subtitle: str
    stream_url: str
    fallback_url: str | None = None
    format: str = "HLS"
    resolution_height: int
    audio_label: str
    http_headers: dict[str, str]
    expires_at: str
    duration_sec: int
    resume_position_sec: int
    credits_start_sec: int | None = None
    is_season_finale: bool
    is_series_finale: bool
    next_episode: NextEpisodeInfo | None = None
    selected_variant_id: str | None = None
    selected_studio_key: str | None = None
    transport: str = "http"
    remux_url: str | None = None
    available_audio: list[dict[str, Any]] = Field(default_factory=list)
    quality_variants: list[dict[str, Any]] = Field(default_factory=list)
    alternative_streams: list[dict[str, Any]] = Field(default_factory=list)
    playback_options: dict[str, Any] | None = None
    torrent_meta: dict[str, Any] | None = None


# --- 2.6 Catalog & Search ---


class CatalogTab(BaseModel):
    tab_id: str
    label: str


class CatalogToggle(BaseModel):
    key: str
    label: str
    default_value: bool = False


class CatalogConfigResponse(BaseModel):
    version: str
    tabs: list[CatalogTab]
    toggles: list[CatalogToggle]


class CatalogItemsResponse(BaseModel):
    tab_id: str
    items: list[TitleCard]
    next_cursor: str | None = None
    has_more: bool
    total_estimated: int


class SearchResponse(BaseModel):
    query: str
    items: list[TitleCard]
    next_cursor: str | None = None
    has_more: bool
    total_estimated: int


# --- 2.7 Onboarding ---


class QuizOption(BaseModel):
    code: str
    label: str


class QuizGroup(BaseModel):
    group_key: str
    group_title: str
    options: list[QuizOption]


class BlitzItem(BaseModel):
    title_id: str
    title: str
    year: int
    short_line: str
    poster_url: str | None = None


class QuizStep(BaseModel):
    step_number: int
    step_key: str
    title: str
    subtitle: str
    selection_mode: Literal["MULTI_GROUPED", "MULTI", "BLITZ"]
    groups: list[QuizGroup] | None = None
    options: list[QuizOption] | None = None
    blitz_items: list[BlitzItem] | None = None


class OnboardingQuizResponse(BaseModel):
    quiz_version: str = "onb-v1"
    steps: list[QuizStep]


class BlitzAnswer(BaseModel):
    title_id: str
    reaction: Literal["LIKED_OR_WATCHED", "WANT_TO_WATCH", "NOT_FOR_ME"]


class OnboardingAnswers(BaseModel):
    format: list[str] = Field(default_factory=list)
    pace: list[str] = Field(default_factory=list)
    favorite_topics: list[str] = Field(default_factory=list)
    stop_filters: list[str] = Field(default_factory=list)
    origin: list[str] = Field(default_factory=list)
    era: list[str] = Field(default_factory=list)
    blitz: list[BlitzAnswer] = Field(default_factory=list)


class OnboardingSubmitRequest(BaseModel):
    submission_id: str = Field(..., min_length=2)
    quiz_version: str = "onb-v1"
    client_timestamp: str | None = None
    answers: OnboardingAnswers


class OnboardingSubmitResponse(BaseModel):
    status: Literal["accepted"] = "accepted"
    snapshot_version: str
    should_refresh_home: bool = True


# --- 2.8 Outbox Sync ---


class SyncEvent(BaseModel):
    event_id: str = Field(..., min_length=1)
    event_type: str = Field(..., min_length=1)
    client_timestamp: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class SyncEventsRequest(BaseModel):
    batch_id: str = Field(..., min_length=1)
    sent_at: str | None = None
    events: list[SyncEvent] = Field(default_factory=list, max_length=200)


class RejectedEvent(BaseModel):
    event_id: str
    code: str
    message: str


class ProgressOverride(BaseModel):
    title_id: str
    episode_id: str = Field(..., min_length=1)
    position_sec: int
    updated_at: str
    source: str


class SyncEventsResponse(BaseModel):
    server_time: str
    accepted_event_ids: list[str]
    duplicate_event_ids: list[str]
    rejected_events: list[RejectedEvent]
    should_refresh_home: bool
    snapshot_version: str
    progress_overrides: list[ProgressOverride]


# --- 2.9 TV Channels ---


class TvCategory(BaseModel):
    category_id: str
    label: str


class TvChannel(BaseModel):
    channel_id: str
    number: int
    name: str
    category_id: str
    logo_url: str | None = None
    stream_url: str
    fallback_url: str | None = None
    http_headers: dict[str, str]
    current_program: str | None = None


class TvChannelsResponse(BaseModel):
    version: str
    categories: list[TvCategory]
    channels: list[TvChannel]
