import re
from typing import Optional

from config import BANK_KEYWORDS

# Стоп-слова, которые всегда отсекаем до обращения к ИИ
HARD_STOP_PHRASES = [
    "микрозайм",
    "займ без процентов",
    "кредитная карта",
    "кредитную карту",
    "оформить кредит",
    "оформите кредит",
    "оформить вклад",
    "реферальная ссылка",
    "подпишись на канал",
    "подпишитесь на канал",
    "условия розыгрыша",
    "итоги розыгрыша",
    "разыгрываем",
    "розыгрыш среди подписчиков",
    "ставки на спорт",
    "букмекер",
    "казино",
]

# Фразы про первый заказ (отсекаем, если нет триггера 50%+ кэшбэка или ошибки цены)
FIRST_ORDER_PHRASES = [
    "на первый заказ",
    "на первую покупку",
    "для новых пользователей",
    "для новых клиентов",
    "только новым",
    "только для новых",
]

# Триггеры, что пост вообще про выгоду/акцию (нужно для официальных каналов банков и сетей)
DEAL_TRIGGERS = [
    "кэшбэк",
    "кешбэк",
    "кэшбек",
    "кешбек",
    "скидк",
    "ошибка цен",
    "ошибку цен",
    "баг цен",
    "глюк",
    "бесплатн",
    "за 1 руб",
    "за 1₽",
    "за 0 руб",
    "промокод",
    "выгод",
    "распродаж",
    "дешевле",
    "вместо ",
    "вернём",
    "вернем",
    "возврат ",
    "100%",
    "%",
]

PRICE_ERROR_TRIGGERS = [
    "ошибка цен",
    "ошибку цен",
    "баг",
    "глюк",
    "за копейки",
    "за 1 руб",
    "за 1₽",
    "за 0 руб",
    "даром",
    "халява",
    "бесплатно",
]

CASHBACK_TRIGGERS = ["кэшбэк", "кешбэк", "кэшбек", "кешбек", "вернём", "вернем"]
PROMO_TRIGGERS = ["промокод", "по коду", "купон"]


def detect_banks(text: str) -> set[str]:
    low = f" {text.lower()} "
    found = set()
    for bank_key, keywords in BANK_KEYWORDS.items():
        if any(kw in low for kw in keywords):
            found.add(bank_key)
    return found


def _extract_percents(text: str) -> list[int]:
    matches = re.findall(r"(?<!\d)(\d{1,3})\s*%", text)
    return [int(m) for m in matches if 1 <= int(m) <= 100]


def prefilter_post(
    text: str,
    channel_bank_key: Optional[str],
    active_banks: set[str],
) -> tuple[bool, str, set[str]]:
    """
    Быстрый бесплатный отсев мусора до вызова GigaChat.
    Возвращает: (прошёл_ли, причина, найденные_банки).
    """
    low = text.lower()
    detected = detect_banks(text)
    if channel_bank_key:
        detected.add(channel_bank_key)

    # 1. Жёсткий спам, розыгрыши, кредиты
    for phrase in HARD_STOP_PHRASES:
        if phrase in low:
            return False, f"stop:{phrase}", detected

    # 2. В официальных каналах банков/сетей отсекаем обычные новости без триггеров выгоды
    if channel_bank_key and not any(tr in low for tr in DEAL_TRIGGERS):
        return False, "official_news", detected

    # 3. Ленивый фильтр по банкам: если пост строго про банки, которых нет НИ У КОГО — не жжём ИИ
    if detected and active_banks and not (detected & active_banks):
        return False, f"inactive_banks:{','.join(sorted(detected))}", detected

    has_price_error = any(tr in low for tr in PRICE_ERROR_TRIGGERS)
    has_cashback = any(tr in low for tr in CASHBACK_TRIGGERS)
    has_promo = any(tr in low for tr in PROMO_TRIGGERS)
    percents = _extract_percents(low)
    max_pct = max(percents) if percents else None

    # 4. Отсекаем промокоды "только на первый заказ" (кроме случаев 50%+ кэшбэка или бага цены)
    if any(ph in low for ph in FIRST_ORDER_PHRASES) and not has_price_error:
        if not (has_cashback and max_pct is not None and max_pct >= 50):
            return False, "first_order_only", detected

    # 5. Если пост явно про кэшбэк, указаны проценты и максимум < 50% (без бага цены) — в корзину
    if has_cashback and not has_price_error and max_pct is not None and max_pct < 50:
        if "1000 за 1000" not in low and "полную стоимость" not in low:
            return False, f"low_cashback:{max_pct}%", detected

    # 6. Если пост про промокод с мелким процентом (< 25%) и без кэшбэка/бага — в корзину
    if has_promo and not has_cashback and not has_price_error and max_pct is not None and max_pct < 25:
        return False, f"low_promo:{max_pct}%", detected

    # 7. Для общих каналов всё равно требуем хоть какой-то признак цены/процента/акции
    if not channel_bank_key:
        has_price_digits = bool(re.search(r"\d+\s*(?:₽|руб|р\.)", low))
        if not has_price_digits and not any(tr in low for tr in DEAL_TRIGGERS):
            return False, "no_deal_signals", detected

    return True, "ok", detected


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-zа-яё0-9]{3,}", text.lower())
    stop = {"акция", "скидка", "кэшбэк", "кешбэк", "рублей", "бесплатно", "промокод", "только", "сегодня"}
    return {w for w in words if w not in stop}


def is_duplicate_deal(title: str, bank_key: str, recent_deals: list[dict]) -> bool:
    """Антидубль между каналами за последние N часов."""
    new_tokens = _tokenize(title)
    if not new_tokens:
        return False

    for deal in recent_deals:
        old_tokens = _tokenize(deal.get("title", ""))
        if not old_tokens:
            continue
        inter = len(new_tokens & old_tokens)
        union = len(new_tokens | old_tokens)
        similarity = inter / union if union else 0.0

        # Если банк совпадает, порог чуть мягче, чтобы ловить пересказы одной акции
        threshold = 0.45 if (bank_key != "other" and deal.get("bank_key") == bank_key) else 0.60
        if similarity >= threshold:
            return True

    return False
