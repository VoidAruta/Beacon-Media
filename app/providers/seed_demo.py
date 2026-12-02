"""Built-in SeedDemoProvider with 18 rich titles (senior_tv + web_full) and IPTV channels."""
from __future__ import annotations

from dataclasses import dataclass

from app.providers.audio_parser import normalize_studio_key
from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    MediaTitleDTO,
    PlaybackContextDTO,
    ResolvedStreamDTO,
    StreamNotFoundError,
)
from app.services.stream_models import StreamVariantDTO, make_variant_id

# Public standard H.264 8-bit SDR + AAC-LC 2.0 HLS test streams (Apple / Mux)
DEMO_HLS_1080 = "https://test-streams.mux.dev/x36xhzz/url_0/193039199_mp4_h264_aac_hd_7.m3u8"
DEMO_HLS_720 = "https://test-streams.mux.dev/x36xhzz/url_2/193039199_mp4_h264_aac_7.m3u8"
DEMO_HLS_480 = "https://test-streams.mux.dev/x36xhzz/url_6/193039199_mp4_h264_aac_ld_7.m3u8"


@dataclass
class SeedTvChannelDTO:
    channel_id: str
    number: int
    name: str
    category_id: str
    stream_url_upstream: str
    fallback_url_upstream: str | None
    current_program: str
    palette_rgb: tuple[int, int, int]


SEED_TV_CATEGORIES: list[tuple[str, str, int]] = [
    ("federal", "Федеральные", 1),
    ("movies", "Фильмы", 2),
    ("series", "Сериалы", 3),
    ("educational", "Познавательные", 4),
]

SEED_TV_CHANNELS: list[SeedTvChannelDTO] = [
    SeedTvChannelDTO(
        channel_id="ch_01",
        number=1,
        name="Первый канал",
        category_id="federal",
        stream_url_upstream=DEMO_HLS_1080,
        fallback_url_upstream=DEMO_HLS_720,
        current_program="Время новостей",
        palette_rgb=(28, 78, 166),
    ),
    SeedTvChannelDTO(
        channel_id="ch_02",
        number=2,
        name="Россия 1",
        category_id="federal",
        stream_url_upstream=DEMO_HLS_1080,
        fallback_url_upstream=DEMO_HLS_720,
        current_program="Вести. Главный выпуск",
        palette_rgb=(176, 36, 48),
    ),
    SeedTvChannelDTO(
        channel_id="ch_05",
        number=5,
        name="Мосфильм. Золотая коллекция",
        category_id="movies",
        stream_url_upstream=DEMO_HLS_1080,
        fallback_url_upstream=None,
        current_program="Любовь и голуби",
        palette_rgb=(156, 112, 34),
    ),
    SeedTvChannelDTO(
        channel_id="ch_06",
        number=6,
        name="Дом Кино",
        category_id="movies",
        stream_url_upstream=DEMO_HLS_720,
        fallback_url_upstream=DEMO_HLS_480,
        current_program="Москва слезам не верит",
        palette_rgb=(122, 48, 86),
    ),
    SeedTvChannelDTO(
        channel_id="ch_07",
        number=7,
        name="НТВ Сериал",
        category_id="series",
        stream_url_upstream=DEMO_HLS_720,
        fallback_url_upstream=DEMO_HLS_480,
        current_program="Тайны следствия",
        palette_rgb=(24, 118, 92),
    ),
    SeedTvChannelDTO(
        channel_id="ch_08",
        number=8,
        name="Моя Планета",
        category_id="educational",
        stream_url_upstream=DEMO_HLS_1080,
        fallback_url_upstream=DEMO_HLS_720,
        current_program="Тропами Горного Алтая",
        palette_rgb=(36, 114, 72),
    ),
]


def _movie_ep(
    title_id: str,
    duration_min: int,
    audio: list[AudioTrackDTO],
) -> list[EpisodeDTO]:
    dur = duration_min * 60
    return [
        EpisodeDTO(
            episode_id=f"ep_{title_id}_movie",
            season_number=0,
            episode_number=0,
            title="Фильм",
            subtitle=None,
            duration_sec=dur,
            credits_start_sec=max(60, dur - 180),
            external_episode_id=f"ext_ep_{title_id}_movie",
            available_audio=audio,
        )
    ]


def _series_eps(
    short_code: str,
    season_map: dict[int, list[str]],
    ep_duration_sec: int,
    audio: list[AudioTrackDTO],
    intro_start: int | None = None,
    intro_end: int | None = None,
) -> list[EpisodeDTO]:
    eps: list[EpisodeDTO] = []
    for season_num, subtitles in season_map.items():
        for idx, sub in enumerate(subtitles, start=1):
            ep_id = f"ep_{short_code}_s{season_num:02d}_e{idx:02d}"
            eps.append(
                EpisodeDTO(
                    episode_id=ep_id,
                    season_number=season_num,
                    episode_number=idx,
                    title=f"Серия {idx}",
                    subtitle=sub,
                    duration_sec=ep_duration_sec,
                    intro_start_sec=intro_start,
                    intro_end_sec=intro_end,
                    credits_start_sec=max(30, ep_duration_sec - 70),
                    external_episode_id=f"ext_{ep_id}",
                    available_audio=audio,
                )
            )
    return eps


def _build_seed_titles() -> list[MediaTitleDTO]:
    ru_orig = [AudioTrackDTO("Оригинал (Русский)", "Русский оригинал", "ORIGINAL", "ru")]
    western_dubs = [
        AudioTrackDTO("Пифагор", "Русская озвучка (Пифагор)", "DUB", "ru"),
        AudioTrackDTO("Культура ТВ", "Русская озвучка (Культура ТВ)", "DUB", "ru"),
        AudioTrackDTO("LostFilm", "Русская озвучка (LostFilm)", "DUB", "ru"),
    ]
    anime_dubs = [
        AudioTrackDTO("AniLibria", "AniLibria (Озвучка)", "DUB", "ru"),
        AudioTrackDTO("StudioBand", "Студийная Банда (Озвучка)", "DUB", "ru"),
        AudioTrackDTO("Crunchyroll Subs", "Русские субтитры", "SUB", "ru"),
    ]
    donghua_dubs = [
        AudioTrackDTO("AniStar", "AniStar (Озвучка)", "DUB", "ru"),
        AudioTrackDTO("LightFamily", "LightFamily (Озвучка)", "DUB", "ru"),
        AudioTrackDTO("FSD Subs", "Русские субтитры", "SUB", "ru"),
    ]
    dorama_dubs = [
        AudioTrackDTO("SoftBox", "SoftBox (Озвучка)", "DUB", "ru"),
        AudioTrackDTO("ДубликТВ", "ДубликТВ (Озвучка)", "DUB", "ru"),
        AudioTrackDTO("Мания Subs", "Русские субтитры", "SUB", "ru"),
    ]

    return [
        # --- 1. Тайны следствия (SERIES, senior_tv, multi-season) ---
        MediaTitleDTO(
            title_id="ttl_1042",
            external_id="demo_1042",
            type="SERIES",
            content_kind="SERIES",
            title="Тайны следствия",
            original_title="Tayny sledstviya",
            year=2023,
            duration_minutes=48,
            seasons_count=2,
            country_label="Россия",
            genres_label="Детектив • Драма",
            rating=7.8,
            short_tagline="Спокойный петербургский детектив",
            short_description="Следователь Мария Швецова распутывает самые сложные дела в Санкт-Петербурге. Спокойный ритм, живые герои и неожиданные развязки в каждой истории.",
            cast_text="Анна Ковальчук, Вячеслав Захаров, Александр Новиков",
            series_status="ONGOING",
            palette_rgb=(32, 64, 96),
            is_calibration_blitz=True,
            blitz_short_line="Спокойный петербургский детектив с Анной Ковальчук.",
            tags=[
                ("TOPIC", "DETECTIVE_MYSTERY"),
                ("PACE", "CALM"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "MODERN"),
                ("PERSON", "ANNA_KOVALCHUK"),
            ],
            episodes=_series_eps(
                "1042",
                {
                    1: ["Тихий двор", "Письмо из прошлого", "Последний свидетель"],
                    2: ["Загадка старого дома", "Ключ от архива", "Туман на Неве", "Ночной звонок", "Чистая улика"],
                },
                2880,
                ru_orig,
            ),
        ),
        # --- 2. Склифосовский (SERIES, senior_tv, ONGOING) ---
        MediaTitleDTO(
            title_id="ttl_2088",
            external_id="demo_2088",
            type="SERIES",
            content_kind="SERIES",
            title="Склифосовский",
            original_title="Sklifosovskiy",
            year=2024,
            duration_minutes=50,
            seasons_count=2,
            country_label="Россия",
            genres_label="Драма • Медицина",
            rating=8.0,
            short_tagline="Истории врачей скорой помощи",
            short_description="Будни хирургов легендарного института скорой помощи: спасение жизней, трудный выбор и тёплые человеческие судьбы.",
            cast_text="Максим Аверин, Мария Куликова, Елена Яковлева",
            series_status="ONGOING",
            palette_rgb=(28, 92, 108),
            is_calibration_blitz=True,
            blitz_short_line="Трогательный сериал о врачах и их судьбах.",
            tags=[
                ("TOPIC", "DOCTORS_FATES"),
                ("TOPIC", "FAMILY_STORIES"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "MODERN"),
                ("PERSON", "MAKSIM_AVERIN"),
            ],
            episodes=_series_eps(
                "2088",
                {
                    1: ["Дежурство", "Трудная смена"],
                    2: ["Новое отделение", "Выбор хирурга"],
                },
                3000,
                ru_orig,
            ),
        ),
        # --- 3. Мисс Марпл (SERIES, senior_tv, Western cozy detective) ---
        MediaTitleDTO(
            title_id="ttl_3011",
            external_id="demo_3011",
            type="SERIES",
            content_kind="SERIES",
            title="Мисс Марпл",
            original_title="Agatha Christie's Marple",
            year=2004,
            duration_minutes=90,
            seasons_count=2,
            country_label="Великобритания",
            genres_label="Детектив • Классика",
            rating=8.2,
            short_tagline="Спокойный английский детектив",
            short_description="Обаятельная и проницательная мисс Джейн Марпл раскрывает тайны английских поместий без суеты и лишней жестокости.",
            cast_text="Джеральдин Макьюэн, Джулия Маккензи",
            series_status="COMPLETED",
            palette_rgb=(74, 58, 96),
            is_calibration_blitz=True,
            blitz_short_line="Уютный английский детектив по книгам Агаты Кристи.",
            tags=[
                ("TOPIC", "DETECTIVE_MYSTERY"),
                ("TOPIC", "HISTORY"),
                ("PACE", "CALM"),
                ("FORMAT", "SHORT_SERIES"),
                ("ORIGIN", "WESTERN"),
                ("ERA", "CLASSIC"),
            ],
            episodes=_series_eps(
                "3011",
                {
                    1: ["Труп в библиотеке", "Убийство в доме викария"],
                    2: ["Щёлкни пальцем только раз", "Забытое убийство"],
                },
                5400,
                western_dubs,
            ),
        ),
        # --- 4. Любовь и голуби (MOVIE, senior_tv) ---
        MediaTitleDTO(
            title_id="ttl_5501",
            external_id="demo_5501",
            type="MOVIE",
            content_kind="MOVIE",
            title="Любовь и голуби",
            original_title="Lyubov i golubi",
            year=1984,
            duration_minutes=107,
            seasons_count=0,
            country_label="СССР",
            genres_label="Комедия • Мелодрама",
            rating=8.4,
            short_tagline="Добрая семейная комедия на вечер",
            short_description="Лирическая и невероятно смешная история Василия Кузякина, его семьи, курортного увлечения и настоящей любви.",
            cast_text="Александр Михайлов, Нина Дорошина, Людмила Гурченко",
            series_status="RELEASED",
            palette_rgb=(42, 112, 138),
            is_calibration_blitz=True,
            blitz_short_line="Тёплая советская комедия о семье и любви.",
            tags=[
                ("TOPIC", "FAMILY_STORIES"),
                ("TOPIC", "LIGHT_COMEDY"),
                ("PACE", "CALM"),
                ("FORMAT", "MOVIES_EVENING"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "CLASSIC"),
            ],
            episodes=_movie_ep("ttl_5501", 107, ru_orig),
        ),
        # --- 5. Пуаро Агаты Кристи (SERIES, senior_tv) ---
        MediaTitleDTO(
            title_id="ttl_0912",
            external_id="demo_0912",
            type="SERIES",
            content_kind="SERIES",
            title="Пуаро Агаты Кристи",
            original_title="Agatha Christie's Poirot",
            year=1989,
            duration_minutes=52,
            seasons_count=2,
            country_label="Великобритания",
            genres_label="Детектив • История",
            rating=8.6,
            short_tagline="Классические расследования Эркюля Пуаро",
            short_description="Знаменитый бельгийский сыщик Эркюль Пуаро распутывает изящные загадки Англии 1930-х годов силой логики.",
            cast_text="Дэвид Суше, Хью Фрейзер, Филип Джексон",
            series_status="COMPLETED",
            palette_rgb=(92, 68, 42),
            is_calibration_blitz=True,
            blitz_short_line="Классический детектив с Дэвидом Суше.",
            tags=[
                ("TOPIC", "DETECTIVE_MYSTERY"),
                ("TOPIC", "HISTORY"),
                ("PACE", "CALM"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "WESTERN"),
                ("ERA", "CLASSIC"),
            ],
            episodes=_series_eps(
                "0912",
                {
                    1: ["Приключение кухарки", "Убийство в проходном дворе"],
                    2: ["Опасность в доме на окраине", "Загадка Корнуолла"],
                },
                3120,
                western_dubs,
            ),
        ),
        # --- 6. Метод Михайлова (SERIES, senior_tv, ONGOING) ---
        MediaTitleDTO(
            title_id="ttl_1190",
            external_id="demo_1190",
            type="SERIES",
            content_kind="SERIES",
            title="Метод Михайлова",
            original_title="Metod Mikhaylova",
            year=2024,
            duration_minutes=46,
            seasons_count=1,
            country_label="Россия",
            genres_label="Драма • Медицина",
            rating=7.9,
            short_tagline="Талантливый хирург возвращается в родной город",
            short_description="Врач Максим Михайлов возвращается из столицы в провинциальную больницу, чтобы помогать людям и навести порядок в отделении.",
            cast_text="Дмитрий Ульянов, Ольга Павловец",
            series_status="ONGOING",
            palette_rgb=(44, 88, 122),
            is_calibration_blitz=True,
            blitz_short_line="Душевная медицинская история о преданности профессии.",
            tags=[
                ("TOPIC", "DOCTORS_FATES"),
                ("TOPIC", "FAMILY_STORIES"),
                ("PACE", "CALM"),
                ("FORMAT", "SHORT_SERIES"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "1190",
                {1: ["Возвращение домой", "Сложный диагноз", "Спасение"]},
                2760,
                ru_orig,
            ),
        ),
        # --- 7. Москва слезам не верит (MOVIE, senior_tv) ---
        MediaTitleDTO(
            title_id="ttl_5502",
            external_id="demo_5502",
            type="MOVIE",
            content_kind="MOVIE",
            title="Москва слезам не верит",
            original_title="Moskva slezam ne verit",
            year=1979,
            duration_minutes=148,
            seasons_count=0,
            country_label="СССР",
            genres_label="Мелодрама • Классика",
            rating=8.5,
            short_tagline="История трёх подруг и большого счастья",
            short_description="Три молодые провинциалки приезжают в Москву в поисках любви, дружбы и своего призвания — история, проверенная десятилетиями.",
            cast_text="Вера Алентова, Алексей Баталов, Ирина Муравьёва",
            series_status="RELEASED",
            palette_rgb=(118, 52, 62),
            is_calibration_blitz=True,
            blitz_short_line="Любимая классика о дружбе, судьбе и любви.",
            tags=[
                ("TOPIC", "FAMILY_STORIES"),
                ("TOPIC", "HISTORY"),
                ("PACE", "CALM"),
                ("FORMAT", "MOVIES_EVENING"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "CLASSIC"),
            ],
            episodes=_movie_ep("ttl_5502", 148, ru_orig),
        ),
        # --- 8. Приключения Шурика (MOVIE, senior_tv, light comedy) ---
        MediaTitleDTO(
            title_id="ttl_5503",
            external_id="demo_5503",
            type="MOVIE",
            content_kind="MOVIE",
            title="Операция «Ы» и другие приключения Шурика",
            original_title="Operatsiya Y",
            year=1965,
            duration_minutes=95,
            seasons_count=0,
            country_label="СССР",
            genres_label="Комедия • Классика",
            rating=8.7,
            short_tagline="Неувядающий лёгкий юмор для хорошего настроения",
            short_description="Три весёлые новеллы о находчивом студенте Шурике, который с улыбкой выходит из самых невероятных ситуаций.",
            cast_text="Александр Демьяненко, Наталья Селезнёва, Юрий Никулин",
            series_status="RELEASED",
            palette_rgb=(162, 118, 36),
            is_calibration_blitz=True,
            blitz_short_line="Весёлая добрая комедия Леонида Гайдая.",
            tags=[
                ("TOPIC", "LIGHT_COMEDY"),
                ("TOPIC", "FAMILY_STORIES"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "MOVIES_EVENING"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "CLASSIC"),
            ],
            episodes=_movie_ep("ttl_5503", 95, ru_orig),
        ),
        # --- 9. Прогулки по Алтаю (MOVIE, senior_tv, nature/travel) ---
        MediaTitleDTO(
            title_id="ttl_5504",
            external_id="demo_5504",
            type="MOVIE",
            content_kind="MOVIE",
            title="Заповедный Алтай",
            original_title="Wild Altai",
            year=2025,
            duration_minutes=74,
            seasons_count=0,
            country_label="Россия",
            genres_label="Документальный • Природа",
            rating=8.3,
            short_tagline="Спокойное путешествие по горам и озёрам",
            short_description="Красочный видовой фильм о бирюзовых озёрах, горных реках и дикой природе Алтая в разные времена года.",
            cast_text="Николай Дроздов",
            series_status="RELEASED",
            palette_rgb=(36, 112, 74),
            is_calibration_blitz=False,
            tags=[
                ("TOPIC", "NATURE_TRAVEL"),
                ("PACE", "CALM"),
                ("FORMAT", "MOVIES_EVENING"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_movie_ep("ttl_5504", 74, ru_orig),
        ),
        # --- 10. Земский доктор (SERIES, senior_tv) ---
        MediaTitleDTO(
            title_id="ttl_3020",
            external_id="demo_3020",
            type="SERIES",
            content_kind="SERIES",
            title="Земский доктор",
            original_title="Zemskiy doktor",
            year=2022,
            duration_minutes=45,
            seasons_count=1,
            country_label="Россия",
            genres_label="Мелодрама • Медицина",
            rating=7.7,
            short_tagline="Тёплая история врача в маленьком городке",
            short_description="Ольга Самойлова переезжает в тихий город, где заново открывает радость работы врачом и находит новых друзей.",
            cast_text="Ольга Будина, Ирина Купченко, Александр Лазарев",
            series_status="COMPLETED",
            palette_rgb=(54, 102, 92),
            is_calibration_blitz=False,
            tags=[
                ("TOPIC", "DOCTORS_FATES"),
                ("TOPIC", "FAMILY_STORIES"),
                ("PACE", "CALM"),
                ("FORMAT", "SHORT_SERIES"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "3020",
                {1: ["Новая жизнь", "Тёплый приём", "Семейный совет"]},
                2700,
                ru_orig,
            ),
        ),
        # --- 11. Великолепный век (SERIES, Turkish history) ---
        MediaTitleDTO(
            title_id="ttl_3030",
            external_id="demo_3030",
            type="SERIES",
            content_kind="SERIES",
            title="Великолепный век",
            original_title="Muhtesem Yuzyil",
            year=2014,
            duration_minutes=60,
            seasons_count=1,
            country_label="Турция",
            genres_label="История • Драма",
            rating=8.2,
            short_tagline="Красивая историческая сага о дворцовой эпохе",
            short_description="Роскошные костюмы, масштабные исторические события и сильные чувства во времена расцвета Османской империи.",
            cast_text="Халит Эргенч, Мерьем Узерли",
            series_status="COMPLETED",
            palette_rgb=(132, 74, 36),
            is_calibration_blitz=True,
            blitz_short_line="Масштабная турецкая историческая драма.",
            tags=[
                ("TOPIC", "HISTORY"),
                ("TOPIC", "FAMILY_STORIES"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "TURKISH"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "3030",
                {1: ["Путь во дворец", "Золотой век", "Испытание"]},
                3600,
                western_dubs,
            ),
        ),
        # --- 12. Стоп-фильтр тест: Ужасы + Жестокость ---
        MediaTitleDTO(
            title_id="ttl_8801",
            external_id="demo_8801",
            type="MOVIE",
            content_kind="MOVIE",
            title="Ночной кошмар на окраине",
            original_title="Midnight Terror",
            year=2024,
            duration_minutes=98,
            seasons_count=0,
            country_label="США",
            genres_label="Ужасы • Триллер",
            rating=6.8,
            short_tagline="Мрачный мистический триллер",
            short_description="Пугающая история о заброшенном доме с мрачными тайнами и жёстким противостоянием.",
            cast_text="Джеймс Харпер",
            series_status="RELEASED",
            palette_rgb=(48, 22, 26),
            is_calibration_blitz=False,
            tags=[
                ("TOPIC", "DETECTIVE_MYSTERY"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "MOVIES_EVENING"),
                ("ORIGIN", "WESTERN"),
                ("ERA", "MODERN"),
                ("STOP_FLAG", "HORROR_MYSTIC"),
                ("STOP_FLAG", "GORE_VIOLENCE"),
            ],
            episodes=_movie_ep("ttl_8801", 98, western_dubs),
        ),
        # --- 13. Стоп-фильтр тест: Старое Ч/Б кино ---
        MediaTitleDTO(
            title_id="ttl_8802",
            external_id="demo_8802",
            type="MOVIE",
            content_kind="MOVIE",
            title="Летят журавли",
            original_title="Letyat zhuravli",
            year=1957,
            duration_minutes=97,
            seasons_count=0,
            country_label="СССР",
            genres_label="Драма • Военный • Классика",
            rating=8.4,
            short_tagline="Легендарная чёрно-белая военная драма",
            short_description="Пронзительная классическая история о любви и разлуке в годы войны.",
            cast_text="Татьяна Самойлова, Алексей Баталов",
            series_status="RELEASED",
            palette_rgb=(68, 68, 72),
            is_calibration_blitz=False,
            tags=[
                ("TOPIC", "HISTORY"),
                ("PACE", "CALM"),
                ("FORMAT", "MOVIES_EVENING"),
                ("ORIGIN", "RUSSIAN"),
                ("ERA", "CLASSIC"),
                ("STOP_FLAG", "OLD_BW"),
                ("STOP_FLAG", "HOPELESS_DRAMA"),
            ],
            episodes=_movie_ep("ttl_8802", 97, ru_orig),
        ),
        # --- 14. Аниме (web_full) ---
        MediaTitleDTO(
            title_id="ttl_9001",
            external_id="demo_9001",
            type="SERIES",
            content_kind="ANIME",
            title="Провожающая в последний путь Фрирен",
            original_title="Sousou no Frieren",
            romaji_title="Sousou no Frieren",
            year=2024,
            duration_minutes=24,
            seasons_count=1,
            country_label="Япония",
            genres_label="Аниме • Фэнтези • Приключения",
            rating=9.1,
            short_tagline="Философское путешествие эльфийки-мага",
            short_description="После победы над Королём Демонов эльфийка Фрирен отправляется в новое путешествие, чтобы лучше понять людей и память о друзьях.",
            cast_text="Ацуми Танэдзаки, Кана Итиносэ",
            series_status="ONGOING",
            air_day_of_week=4,  # Friday
            next_episode_at="2026-11-27T18:00:00Z",
            palette_rgb=(52, 84, 128),
            tags=[
                ("TOPIC", "NATURE_TRAVEL"),
                ("PACE", "CALM"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "ASIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "9001",
                {1: ["Конец приключения", "Не обязательно магия", "Зольтраак"]},
                1440,
                anime_dubs,
                intro_start=65,
                intro_end=150,
            ),
        ),
        # --- 15. Аниме 2 (web_full) ---
        MediaTitleDTO(
            title_id="ttl_9002",
            external_id="demo_9002",
            type="SERIES",
            content_kind="ANIME",
            title="Стальной алхимик: Братство",
            original_title="Fullmetal Alchemist: Brotherhood",
            romaji_title="Hagane no Renkinjutsushi",
            year=2010,
            duration_minutes=24,
            seasons_count=1,
            country_label="Япония",
            genres_label="Аниме • Приключения • Детектив",
            rating=9.0,
            short_tagline="История двух братьев и тайны алхимии",
            short_description="Эдвард и Альфонс Элрики ищут Философский камень, раскрывая заговор в масштабах целой страны.",
            cast_text="Роми Паку, Риэ Кугимия",
            series_status="COMPLETED",
            palette_rgb=(138, 46, 42),
            tags=[
                ("TOPIC", "DETECTIVE_MYSTERY"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "ASIAN"),
                ("ERA", "CLASSIC"),
            ],
            episodes=_series_eps(
                "9002",
                {1: ["Стальной алхимик", "День начала", "Город ереси"]},
                1440,
                anime_dubs,
                intro_start=45,
                intro_end=130,
            ),
        ),
        # --- 16. Донхуа 1 (web_full, intro skip +85s) ---
        MediaTitleDTO(
            title_id="ttl_9101",
            external_id="demo_9101",
            type="SERIES",
            content_kind="DONGHUA",
            title="Боевой континент",
            original_title="Douluo Dalu",
            romaji_title="Soul Land",
            year=2025,
            duration_minutes=20,
            seasons_count=1,
            country_label="Китай",
            genres_label="Донхуа • Фэнтези • Экшен",
            rating=8.5,
            short_tagline="Культивация, боевые духи и путь мастера",
            short_description="Тан Сан перерождается в мире боевых духов и шаг за шагом возрождает легендарную секту Тан.",
            cast_text="Шэнь Лэй, Чэн Юйчжу",
            series_status="ONGOING",
            air_day_of_week=5,  # Saturday
            next_episode_at="2026-11-28T10:00:00Z",
            palette_rgb=(42, 74, 148),
            tags=[
                ("TOPIC", "HISTORY"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "ASIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "9101",
                {1: ["Пробуждение духа", "Академия Шрэк", "Первое кольцо"]},
                1200,
                donghua_dubs,
                intro_start=0,
                intro_end=85,
            ),
        ),
        # --- 17. Донхуа 2 (web_full, short episodes with intro skip) ---
        MediaTitleDTO(
            title_id="ttl_9102",
            external_id="demo_9102",
            type="SERIES",
            content_kind="DONGHUA",
            title="Путешествие к бессмертию",
            original_title="Fanren Xiu Xian Chuan",
            romaji_title="A Record of a Mortal's Journey to Immortality",
            year=2025,
            duration_minutes=19,
            seasons_count=1,
            country_label="Китай",
            genres_label="Донхуа • Сянься • Приключения",
            rating=8.8,
            short_tagline="Обычный юноша на пути к вершине культивации",
            short_description="Хань Ли без выдающегося таланта, но с холодным умом и настойчивостью проходит путь от скромного ученика до великого мастера.",
            cast_text="Цянь Вэньцин",
            series_status="ONGOING",
            air_day_of_week=6,  # Sunday
            next_episode_at="2026-11-29T08:00:00Z",
            palette_rgb=(36, 98, 108),
            tags=[
                ("TOPIC", "NATURE_TRAVEL"),
                ("PACE", "DYNAMIC"),
                ("FORMAT", "LONG_SERIES"),
                ("ORIGIN", "ASIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "9102",
                {1: ["Долина Семи Тайн", "Зелёный флакон", "Испытание секты"]},
                1140,
                donghua_dubs,
                intro_start=0,
                intro_end=85,
            ),
        ),
        # --- 18. Дорама (web_full) ---
        MediaTitleDTO(
            title_id="ttl_9201",
            external_id="demo_9201",
            type="SERIES",
            content_kind="DORAMA",
            title="Токкэби (Гоблин)",
            original_title="Dokkaebi",
            romaji_title="Guardian: The Lonely and Great God",
            year=2016,
            duration_minutes=68,
            seasons_count=1,
            country_label="Южная Корея",
            genres_label="Дорама • Фэнтези • Мелодрама",
            rating=8.6,
            short_tagline="Красивая корейская дорама о бессмертии и любви",
            short_description="Бессмертный хранитель Ким Син ищет свою невесту в современном Сеуле — тёплая, атмосферная и остроумная история.",
            cast_text="Кон Ю, Ким Го Ын, Ли Дон Ук",
            series_status="COMPLETED",
            palette_rgb=(84, 54, 92),
            tags=[
                ("TOPIC", "FAMILY_STORIES"),
                ("TOPIC", "LIGHT_COMEDY"),
                ("PACE", "CALM"),
                ("FORMAT", "SHORT_SERIES"),
                ("ORIGIN", "ASIAN"),
                ("ERA", "MODERN"),
            ],
            episodes=_series_eps(
                "9201",
                {1: ["Первая встреча", "Осенний Квебек", "Обещание"]},
                4080,
                dorama_dubs,
            ),
        ),
    ]


class SeedDemoProvider(BaseMediaProvider):
    """Out-of-the-box demo provider with H.264 SDR HLS streams and rich metadata."""

    provider_key = "seed_demo"
    display_name = "Beacon Demo Catalog"

    def __init__(self) -> None:
        self._titles = _build_seed_titles()
        self._by_external = {t.external_id: t for t in self._titles}
        self._ep_audio: dict[str, list[AudioTrackDTO]] = {}
        for t in self._titles:
            for ep in t.episodes:
                self._ep_audio[ep.external_episode_id] = ep.available_audio

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        return list(self._titles)

    async def search(self, query: str) -> list[MediaTitleDTO]:
        q = query.casefold().strip()
        if not q:
            return []
        result: list[MediaTitleDTO] = []
        for t in self._titles:
            haystack = " ".join(
                filter(
                    None,
                    [t.title, t.original_title, t.romaji_title, t.cast_text, t.short_description],
                )
            ).casefold()
            if q in haystack:
                result.append(t)
        return result

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        return self._by_external.get(external_id)

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        t = self._by_external.get(external_id)
        if not t:
            return []
        return [ep for ep in t.episodes if ep.season_number == season]

    async def collect_variants(self, ctx: PlaybackContextDTO) -> list[StreamVariantDTO]:
        """Expose all demo voiceover tracks across 1080p/720p/480p for unified pool selection."""
        if (
            ctx.title_source_id
            and ctx.title_source_id != "src_seed_demo"
            and ctx.external_episode_id not in self._ep_audio
        ):
            return []
        if ctx.external_episode_id not in self._ep_audio and ctx.title_source_id not in ("", "src_seed_demo"):
            return []
        tracks = self._ep_audio.get(ctx.external_episode_id) or [
            AudioTrackDTO("Русская озвучка", "Русская озвучка", "DUB", "ru")
        ]
        src_id = ctx.source_id or ctx.title_source_id or "src_seed_demo"
        out: list[StreamVariantDTO] = []
        for track in tracks:
            s_key = normalize_studio_key(track.studio_name)
            for height, url in ((1080, DEMO_HLS_1080), (720, DEMO_HLS_720), (480, DEMO_HLS_480)):
                out.append(
                    StreamVariantDTO(
                        variant_id=make_variant_id(
                            "http",
                            src_id,
                            f"{ctx.external_episode_id}:{track.studio_name}:{track.audio_type}:{height}",
                        ),
                        transport="http",
                        source_id=src_id,
                        source_name=self.display_name,
                        provider_key=self.provider_key,
                        studio_key=s_key,
                        studio_name=track.studio_name,
                        audio_type=track.audio_type,
                        language=track.language,
                        resolution_height=height,
                        quality_label=f"{height}p",
                        video_codecs=("h264",),
                        video_codec="H264",
                        container="hls",
                        stream_url=url,
                        headers={"User-Agent": "BeaconTV/1.0"},
                        raw_title=f"{self.display_name} {track.studio_name} {height}p",
                        use_proxy=True,
                    )
                )
        return out

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        if (
            ctx.title_source_id
            and ctx.title_source_id != "src_seed_demo"
            and ctx.external_episode_id not in self._ep_audio
        ):
            raise StreamNotFoundError("SeedDemoProvider only serves built-in demo titles")
        return await self.resolve_stream(
            external_episode_id=ctx.external_episode_id,
            max_height=ctx.max_height,
            preferred_voiceovers=ctx.preferred_voiceovers or None,
        )

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        tracks = self._ep_audio.get(external_episode_id) or [
            AudioTrackDTO("Русская озвучка", "Русская озвучка", "DUB", "ru")
        ]
        chosen = tracks[0]
        if preferred_voiceovers:
            for pref in preferred_voiceovers:
                for track in tracks:
                    if track.studio_name == pref:
                        chosen = track
                        break
                else:
                    continue
                break

        if max_height <= 480:
            height = 480
            upstream = DEMO_HLS_480
            fallback = None
        elif max_height <= 720:
            height = 720
            upstream = DEMO_HLS_720
            fallback = DEMO_HLS_480
        else:
            height = 1080
            upstream = DEMO_HLS_1080
            fallback = DEMO_HLS_720

        return ResolvedStreamDTO(
            upstream_url=upstream,
            fallback_upstream_url=fallback,
            format="HLS",
            resolution_height=height,
            audio_label=chosen.audio_label,
            studio_name=chosen.studio_name,
            audio_type=chosen.audio_type,
            http_headers={"User-Agent": "BeaconTV/1.0"},
            use_proxy=True,
        )
