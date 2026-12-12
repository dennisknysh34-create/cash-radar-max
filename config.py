import os


def _parse_id_set(raw: str) -> set[int]:
    result = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            result.add(int(part))
    return result


def _parse_ssl_verify():
    ca_bundle = os.getenv("RUSSIAN_CA_BUNDLE", "").strip()
    if ca_bundle and os.path.exists(ca_bundle):
        return ca_bundle
    if os.path.exists("russian_trusted_root_ca.cer"):
        return "russian_trusted_root_ca.cer"
    raw = os.getenv("SSL_VERIFY", "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


# --- MAX Bot API ---
MAX_BOT_TOKEN = (os.getenv("MAX_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
MAX_API_BASE_URL = os.getenv("MAX_API_BASE_URL", "https://platform-api2.max.ru").rstrip("/")

# --- Выбор ИИ-провайдера ("cloudru" или "gigachat") ---
AI_PROVIDER = os.getenv("AI_PROVIDER", "cloudru").strip().lower()

# --- Cloud.ru Evolution Foundation Models ---
CLOUDRU_API_KEY = os.getenv("CLOUDRU_API_KEY", "").strip()
CLOUDRU_MODEL = os.getenv("CLOUDRU_MODEL", "GigaChat/GigaChat-4-708B-A41").strip()
CLOUDRU_BASE_URL = os.getenv(
    "CLOUDRU_BASE_URL", "https://foundation-models.api.cloud.ru/v1"
).rstrip("/")
CLOUDRU_COOLDOWN_SEC = float(os.getenv("CLOUDRU_COOLDOWN_SEC", "3"))
CLOUDRU_TIMEOUT_SEC = int(os.getenv("CLOUDRU_TIMEOUT_SEC", "120"))
CLOUDRU_MAX_TOKENS = int(os.getenv("CLOUDRU_MAX_TOKENS", "2500"))

# --- Sber Studio GigaChat API (резервный / основной при AI_PROVIDER=gigachat) ---
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "").strip()
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS").strip()
GIGACHAT_MODEL = os.getenv("GIGACHAT_MODEL", "GigaChat-3-Pro").strip()
GIGACHAT_COOLDOWN_SEC = float(os.getenv("GIGACHAT_COOLDOWN_SEC", "15"))

# --- Доступ ---
ADMIN_IDS = _parse_id_set(os.getenv("ADMIN_IDS", ""))
ALLOWED_USERS = _parse_id_set(os.getenv("ALLOWED_USERS", "")) | ADMIN_IDS

# --- Параметры сканирования ---
SCAN_INTERVAL_SEC = int(os.getenv("SCAN_INTERVAL_SEC", "360"))  # 6 минут
MAX_POST_AGE_HOURS = int(os.getenv("MAX_POST_AGE_HOURS", "18"))
FIRST_RUN_LOOKBACK_HOURS = int(os.getenv("FIRST_RUN_LOOKBACK_HOURS", "2"))
MAX_AI_PER_CYCLE = int(os.getenv("MAX_AI_PER_CYCLE", "10"))
DEDUP_HOURS = int(os.getenv("DEDUP_HOURS", "12"))

# --- Сеть и хранилище ---
SSL_VERIFY = _parse_ssl_verify()
DATA_DIR = os.getenv("DATA_DIR", "data").strip() or "data"
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "cash_radar.db"))

# --- Справочники фильтров ---
DEAL_TYPES = {
    "bank_cashback": "🏦 Кэшбэк банков (50%+)",
    "price_error": "⚡ Ошибки цен",
    "marketplace": "🛍 Скидки маркетплейсов",
    "promo": "🎟 Весомые промокоды",
}

BANKS = {
    "tbank": "Т-Банк",
    "sber": "Сбер",
    "ozon": "Ozon / Ozon Банк",
    "vtb": "ВТБ",
    "wb": "Wildberries (WB)",
    "magnit": "Магнит",
    "pyaterochka": "Пятёрочка",
    "yandex": "Яндекс Пэй",
    "alfa": "Альфа-Банк",
    "other": "Другие банки / СБП",
}

DEFAULT_USER_BANKS = [
    "tbank",
    "sber",
    "ozon",
    "vtb",
    "wb",
    "magnit",
    "pyaterochka",
    "other",
]

CATEGORIES = {
    "food": "🛒 Продукты и еда",
    "electronics": "📱 Электроника и техника",
    "home": "🏠 Дом, быт и химия",
    "clothes": "👕 Одежда и обувь",
    "beauty": "💄 Косметика и здоровье",
    "auto": "🚗 Авто и инструменты",
    "digital": "🎮 Игры, подписки и сервисы",
    "other": "📦 Прочее",
}

DEFAULT_CHANNELS = [
    ("moscowpan_cashback", None),
    ("pepperru", None),
    ("nahalyavu", None),
    ("Poblat", None),
    ("bespiatno", None),
    ("skidki", None),
    ("tbank", "tbank"),
    ("sberbank", "sber"),
    ("sber_spasibo", "sber"),
    ("ozon_bank_official", "ozon"),
    ("bankvtb", "vtb"),
    ("wildberriesru_official", "wb"),
    ("magnit_retail", "magnit"),
    ("tspyaterochka", "pyaterochka"),
    ("yandexfintech", "yandex"),
    ("AlfaBank", "alfa"),
]

BANK_KEYWORDS = {
    "tbank": ["т-банк", "тбанк", "тинькофф", "тиньк", "t-bank", "tbank", "кэшбэк дня"],
    "sber": ["сбербанк", "сберспасибо", "сберпрайм", "сберпэй", "sberpay", "сбера", "в сбере", "сбер "],
    "ozon": ["озон банк", "ozon банк", "ozon карта", "озон карта", "озон карт", "ozon card", "озоне", "ozon"],
    "vtb": ["втб", "vtb"],
    "wb": ["wildberries", "вайлдберриз", "валдберис", "вб кошелёк", "вб кошелек", "wb кошелёк", "wb кошелек", " wb ", " вб "],
    "magnit": ["магнит", "магнит плюс", "магнит косметик", "магнит доставк"],
    "pyaterochka": ["пятёрочк", "пятерочк", "5ka", "х5 клуб", "x5 клуб"],
    "yandex": ["яндекс пэй", "яндекс пей", "yandex pay", "карта пэй", "картой пэй"],
    "alfa": ["альфа-банк", "альфа банк", "альфабанк", "альфа-пятниц", "альфа пятниц", "альфа-выгодно", "альфа выгодно", "альфы"],
}
