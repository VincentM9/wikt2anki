"""Metadata and helpers for non-English Wiktionary editions on kaikki.org.

English Wiktionary lives at https://kaikki.org/dictionary/. Non-English editions live at
https://kaikki.org/{code}wiktionary/ with the same per-word-language JSONL layout (using
localized language folder names) and the same wiktextract entry schema.

Note: thwiktionary returned HTTP 404 for per-language files during research, and
simplewiktionary contains only English words; neither is listed here.
"""

import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

DEFAULT_DEF_LANG = "en"
KAIKKI_BASE = "https://kaikki.org/"


@dataclass(frozen=True)
class Edition:
    code: str
    name: str
    folder: str
    lang_names: dict[str, str]


# Localized word-language folder names verified against each edition's alphabetical.html
# on kaikki.org. Add more as needed; unknown names can still be looked up via the index page.
EDITIONS: dict[str, Edition] = {
    "en": Edition("en", "English", "dictionary", {}),
    "fr": Edition("fr", "French", "frwiktionary", {
        "ar": "Arabe", "cs": "Tchèque", "de": "Allemand", "el": "Grec", "en": "Anglais",
        "es": "Espagnol", "fi": "Finnois", "fr": "Français", "he": "Hébreu", "hi": "Hindi",
        "id": "Indonésien", "it": "Italien", "ja": "Japonais", "ko": "Coréen", "la": "Latin",
        "ms": "Malais", "nl": "Néerlandais", "pl": "Polonais", "pt": "Portugais", "ru": "Russe",
        "sv": "Suédois", "tr": "Turc", "uk": "Ukrainien", "vi": "Vietnamien", "zh": "Chinois",
    }),
    "de": Edition("de", "German", "dewiktionary", {
        "ar": "Arabisch", "cs": "Tschechisch", "de": "Deutsch", "en": "Englisch", "es": "Spanisch",
        "fi": "Finnisch", "fr": "Französisch", "it": "Italienisch", "ja": "Japanisch",
        "la": "Latein", "nl": "Niederländisch", "pl": "Polnisch", "pt": "Portugiesisch",
        "ru": "Russisch", "sv": "Schwedisch", "tr": "Türkisch", "uk": "Ukrainisch",
        "vi": "Vietnamesisch", "zh": "Chinesisch",
    }),
    "es": Edition("es", "Spanish", "eswiktionary", {
        "ar": "Árabe", "cs": "Checo", "de": "Alemán", "el": "Griego", "en": "Inglés",
        "es": "Español", "fi": "Finés", "fr": "Francés", "he": "Hebreo", "it": "Italiano",
        "ko": "Coreano", "la": "Latín", "nl": "Neerlandés", "pl": "Polaco", "pt": "Portugués",
        "ru": "Ruso", "sv": "Sueco", "tr": "Turco",
    }),
    "pt": Edition("pt", "Portuguese", "ptwiktionary", {
        "ar": "Árabe", "de": "Alemão", "el": "Grego", "en": "Inglês", "es": "Espanhol",
        "fi": "Finlandês", "fr": "Francês", "he": "Hebraico", "hi": "Hindi", "id": "Indonésio",
        "it": "Italiano", "ja": "Japonês", "ko": "Coreano", "la": "Latim", "pl": "Polonês",
        "pt": "Português", "ru": "Russo", "sv": "Sueco", "tr": "Turco", "uk": "Ucraniano",
        "vi": "Vietnamita", "zh": "Chinês",
    }),
    "ru": Edition("ru", "Russian", "ruwiktionary", {
        "ar": "Арабский", "cs": "Чешский", "de": "Немецкий", "el": "Греческий",
        "en": "Английский", "es": "Испанский", "fi": "Финский", "fr": "Французский",
        "he": "Иврит", "hi": "Хинди", "id": "Индонезийский", "it": "Итальянский",
        "ja": "Японский", "ko": "Корейский", "la": "Латинский", "nl": "Нидерландский",
        "pl": "Польский", "pt": "Португальский", "ru": "Русский", "sv": "Шведский",
        "tr": "Турецкий", "uk": "Украинский", "vi": "Вьетнамский",
    }),
    "zh": Edition("zh", "Chinese", "zhwiktionary", {
        "ar": "阿拉伯語", "cs": "捷克語", "de": "德語", "el": "希臘語", "en": "英語",
        "es": "西班牙語", "fi": "芬蘭語", "fr": "法語", "he": "希伯來語", "hi": "印地語",
        "id": "印尼語", "it": "意大利語", "ja": "日語", "ko": "朝鮮語", "la": "拉丁語",
        "ms": "馬來語", "nl": "荷蘭語", "pl": "波蘭語", "pt": "葡萄牙語", "ru": "俄語",
        "sv": "瑞典語", "tr": "土耳其語", "uk": "烏克蘭語", "vi": "越南語", "zh": "漢語",
    }),
    "ja": Edition("ja", "Japanese", "jawiktionary", {
        "ar": "アラビア語", "cs": "チェコ語", "de": "ドイツ語", "el": "ギリシア語", "en": "英語",
        "es": "スペイン語", "fi": "フィンランド語", "fr": "フランス語", "he": "ヘブライ語",
        "hi": "ヒンディー語", "id": "インドネシア語", "it": "イタリア語", "ja": "日本語",
        "ko": "朝鮮語", "la": "ラテン語", "nl": "オランダ語", "pl": "ポーランド語",
        "pt": "ポルトガル語", "ru": "ロシア語", "sv": "スウェーデン語", "tr": "トルコ語",
        "uk": "ウクライナ語", "vi": "ベトナム語", "zh": "中国語",
    }),
    "it": Edition("it", "Italian", "itwiktionary", {
        "ar": "Arabo", "cs": "Ceco", "de": "Tedesco", "el": "Greco", "en": "Inglese",
        "es": "Spagnolo", "fi": "Finlandese", "fr": "Francese", "he": "Ebraico", "hi": "Hindi",
        "it": "Italiano", "ja": "Giapponese", "ko": "Coreano", "la": "Latino", "nl": "Olandese",
        "pl": "Polacco", "pt": "Portoghese", "ru": "Russo", "sv": "Svedese", "tr": "Turco",
        "zh": "Cinese",
    }),
    "pl": Edition("pl", "Polish", "plwiktionary", {
        "ar": "język arabski", "cs": "język czeski", "de": "język niemiecki",
        "en": "język angielski", "es": "język hiszpański", "fi": "język fiński",
        "fr": "język francuski", "he": "język hebrajski", "id": "język indonezyjski",
        "it": "język włoski", "ja": "język japoński", "ko": "język koreański",
        "la": "język łaciński", "nl": "język niderlandzki", "pl": "język polski",
        "pt": "język portugalski", "ru": "język rosyjski", "sv": "język szwedzki",
        "tr": "język turecki", "uk": "język ukraiński", "vi": "język wietnamski",
        "el": "język nowogrecki", "zh": "język chiński standardowy", "hi": "hindi",
    }),
    "nl": Edition("nl", "Dutch", "nlwiktionary", {
        "ar": "Arabisch", "cs": "Tsjechisch", "de": "Duits", "el": "Grieks", "en": "Engels",
        "es": "Spaans", "fi": "Fins", "fr": "Frans", "hi": "Hindi", "id": "Indonesisch",
        "it": "Italiaans", "ja": "Japans", "ko": "Koreaans", "la": "Latijn",
        "nl": "Nederlands", "pl": "Pools", "pt": "Portugees", "ru": "Russisch",
        "sv": "Zweeds", "tr": "Turks", "uk": "Oekraïens", "vi": "Vietnamees", "zh": "Chinees",
    }),
    "ko": Edition("ko", "Korean", "kowiktionary", {
        "ar": "아랍어", "cs": "체코어", "de": "독일어", "el": "그리스어", "en": "영어",
        "es": "스페인어", "fi": "핀란드어", "fr": "프랑스어", "hi": "힌디어",
        "id": "인도네시아어", "it": "이탈리아어", "ja": "일본어", "ko": "한국어", "la": "라틴어",
        "nl": "네덜란드어", "pl": "폴란드어", "pt": "포르투갈어", "ru": "러시아어",
        "sv": "스웨덴어", "tr": "터키어", "uk": "우크라이나어", "vi": "베트남어", "zh": "중국어",
    }),
    "el": Edition("el", "Greek", "elwiktionary", {
        "ar": "Arabic", "cs": "Czech", "de": "German", "el": "Greek", "en": "English",
        "es": "Spanish", "fi": "Finnish", "fr": "French", "he": "Hebrew", "it": "Italian",
        "ja": "Japanese", "ko": "Korean", "la": "Latin", "nl": "Dutch", "pl": "Polish",
        "pt": "Portuguese", "ru": "Russian", "sv": "Swedish", "tr": "Turkish",
        "uk": "Ukrainian", "zh": "Chinese",
    }),
    "vi": Edition("vi", "Vietnamese", "viwiktionary", {
        "ar": "Tiếng Ả Rập", "cs": "Tiếng Séc", "de": "Tiếng Đức", "el": "Tiếng Hy Lạp",
        "en": "Tiếng Anh", "es": "Tiếng Tây Ban Nha", "fi": "Tiếng Phần Lan",
        "fr": "Tiếng Pháp", "it": "Tiếng Ý", "ja": "Tiếng Nhật", "la": "Tiếng Latinh",
        "nl": "Tiếng Hà Lan", "pl": "Tiếng Ba Lan", "pt": "Tiếng Bồ Đào Nha",
        "ru": "Tiếng Nga", "sv": "Tiếng Thụy Điển", "tr": "Tiếng Thổ Nhĩ Kỳ",
        "vi": "Tiếng Việt", "zh": "Tiếng Trung Quốc",
    }),
    "cs": Edition("cs", "Czech", "cswiktionary", {
        "ar": "arabština", "cs": "čeština", "de": "němčina", "el": "řečtina",
        "en": "angličtina", "es": "španělština", "fi": "finština", "fr": "francouzština",
        "he": "hebrejština", "it": "italština", "ja": "japonština", "ko": "korejština",
        "la": "latina", "nl": "nizozemština", "pl": "polština", "pt": "portugalština",
        "ru": "ruština", "sv": "švédština", "tr": "turečtina", "uk": "ukrajinština",
        "zh": "čínština",
    }),
    "tr": Edition("tr", "Turkish", "trwiktionary", {
        "ar": "Arapça", "cs": "Çekçe", "de": "Almanca", "el": "Yunanca", "en": "İngilizce",
        "es": "İspanyolca", "fi": "Fince", "fr": "Fransızca", "he": "İbranice", "hi": "Hintçe",
        "id": "Endonezce", "it": "İtalyanca", "ja": "Japonca", "ko": "Korece", "la": "Latince",
        "nl": "Felemenkçe", "pl": "Lehçe", "pt": "Portekizce", "ru": "Rusça",
        "sv": "İsveççe", "tr": "Türkçe", "uk": "Ukraynaca", "zh": "Çince",
    }),
    "id": Edition("id", "Indonesian", "idwiktionary", {
        "id": "Bahasa Indonesia", "en": "Bahasa Inggris", "ru": "Bahasa Rusia",
        "zh": "Bahasa Tionghoa",
    }),
    "ms": Edition("ms", "Malay", "mswiktionary", {
        "id": "Bahasa Indonesia", "en": "Bahasa Inggeris", "fr": "Bahasa Perancis",
        "de": "Bahasa Jerman", "ja": "Bahasa Jepun", "ko": "Bahasa Korea",
        "ms": "Bahasa Melayu", "zh": "Bahasa Mandarin",
    }),
    "ku": Edition("ku", "Kurdish", "kuwiktionary", {
        "ar": "Erebî", "de": "Almanî", "en": "Îngilîzî", "es": "Spanî", "fi": "Fînî",
        "fr": "Fransî", "it": "Îtalî", "ja": "Japonî", "nl": "Holendî", "pl": "Polonî",
        "pt": "Portugalî", "sv": "Swêdî", "tr": "Tirkî", "uk": "Ûkraynî", "zh": "Çînî",
    }),
}


def normalize_def_lang(def_lang):
    """Normalize a definition language code; None or empty defaults to 'en'."""
    if not def_lang:
        return DEFAULT_DEF_LANG
    return str(def_lang).strip().lower() or DEFAULT_DEF_LANG


def get_edition(def_lang=DEFAULT_DEF_LANG):
    """Return the Edition for `def_lang`, or raise LookupError if unsupported."""
    code = normalize_def_lang(def_lang)
    edition = EDITIONS.get(code)
    if edition is None:
        supported = ", ".join(EDITIONS)
        raise LookupError(
            f"Definition language '{code}' is not supported. Available editions: {supported}."
        )
    return edition


def edition_name(def_lang):
    code = normalize_def_lang(def_lang)
    edition = EDITIONS.get(code)
    return edition.name if edition else code


def edition_url(def_lang=DEFAULT_DEF_LANG):
    return f"{KAIKKI_BASE}{get_edition(def_lang).folder}/"


def kaikki_url(name, def_lang=DEFAULT_DEF_LANG):
    base = edition_url(def_lang)
    return f"{base}{quote(name)}/kaikki.org-dictionary-{quote(name.replace(' ', ''))}.jsonl.gz"


def localized_name(code, def_lang=DEFAULT_DEF_LANG):
    """Return the localized kaikki.org folder name for word language `code` in `def_lang`."""
    edition = get_edition(def_lang)
    return edition.lang_names.get(code.strip().lower())


def wiktionary_source(word, def_lang=DEFAULT_DEF_LANG):
    code = normalize_def_lang(def_lang)
    return f"https://{code}.wiktionary.org/wiki/{quote(word.replace(' ', '_'))}"


def source_def_lang(source):
    """Infer the definition language from a Wiktionary source URL, defaulting to 'en'."""
    if not isinstance(source, str) or not source:
        return DEFAULT_DEF_LANG
    try:
        host = (urlsplit(source).hostname or "").lower()
    except ValueError:
        return DEFAULT_DEF_LANG
    match = re.fullmatch(r"([a-z]{2,3}(?:-[a-z0-9]+)*)\.wiktionary\.org", host)
    return match.group(1) if match else DEFAULT_DEF_LANG


def edition_pos_name(entry, fallback_fn):
    """Use the edition's own pos_title when present (stripping homonym numbers), else fallback."""
    title = entry.get("pos_title")
    if isinstance(title, str):
        cleaned = re.sub(r"\s+\d+$", "", title.strip())
        if cleaned:
            return cleaned
    return fallback_fn(entry.get("pos", ""))


def missing_edition_message(word_lang, def_lang):
    code = normalize_def_lang(def_lang)
    return (
        f"Online lookups only support English definitions. For '{code}' definitions of "
        f"'{word_lang}' words, download the offline dictionary first: "
        f"python run.py dictionary download {word_lang} --defs {code}"
    )


def offline_missing_message(word_lang, def_lang):
    code = normalize_def_lang(def_lang)
    return (
        f"No '{code}' definitions for '{word_lang}' in the offline dictionary. Download it first: "
        f"python run.py dictionary download {word_lang} --defs {code}"
    )


def parse_defs_flag(args, default=DEFAULT_DEF_LANG):
    """Split optional `--defs LANG` (or `--defs=LANG`) out of a slash-command argument list."""
    rest = []
    def_lang = default
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--defs":
            if i + 1 >= len(args) or not args[i + 1].strip():
                raise ValueError("Missing language code after --defs (e.g. /download en --defs fr).")
            def_lang = normalize_def_lang(args[i + 1])
            i += 2
            continue
        if token.startswith("--defs="):
            value = token.split("=", 1)[1].strip()
            if not value:
                raise ValueError("Missing language code after --defs= (e.g. /download en --defs fr).")
            def_lang = normalize_def_lang(value)
            i += 1
            continue
        rest.append(token)
        i += 1
    return rest, def_lang
