import re
from typing import Optional

from config import BANK_KEYWORDS

HARD_STOP_PHRASES = [
    "микрозайм",
    "займ без процентов",
    "оформить кредит",
    "оформите кредит",
    "оформить вклад",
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

FIRST_ORDER_PHRASES = [
    "на первый заказ",
    "на первую покупку",
    "для новых пользователей",
    "для новых клиентов",
    "только новым",
    "только для новых",
]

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
    "с кодом",
    "по коду",
    "выгод",
    "распродаж",
    "дешевле",
    "вместо ",
    "везде:",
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

PRICE_COMPARE_TRIGGERS = [
    "вместо ",
    "везде:",
    "везде ",
    "обычная цена",
    "старая цена",
    "в других магазинах",
]

CASHBACK_TRIGGERS = ["кэшбэк", "кешбэк", "кэшбек", "кешбек", "кэш до", "вернём", "вернем"]
PROMO_TRIGGERS = ["промокод", "по коду", "с кодом", "код:", "промо:", "купон"]


def detect_banks(text: str) -> set[str]:
    low = f" {text.lower()} "
    found = set()
    for bank_key, keywords in BANK_KEYWORDS.items():
        if any(kw in low for kw in keywords):
            found.add(bank_key)
    return found


def _extract_percents(text: str) -> list[int]:
    # Игнорируем дробные проценты вроде 2.5% или 3,2% (жирность, состав и т.д.)
    matches = re.findall(r"(?<![\d.,])(\d{1,3})\s*%", text)
    return [int(m) for m in matches if 1 <= int(m) <= 100]


def _parse_price(raw: str) -> Optional[int]:
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    val = int(digits)
    return val if val >= 50 else None


def _estimate_single_item_discount(low: str) -> Optional[int]:
    """
    Если в посте один товар с явной парой «за X ₽ ... (везде/вместо: Y ₽)»,
    считает точный процент скидки кодом, чтобы не тратить ИИ на 15-20%.
    """
    new_matches = re.findall(
        r"(?:за|цена|стоит|отдают\s+за)\s+(\d[\d\s]{1,8})\s*(?:₽|руб|р\b)",
        low,
    )
    old_matches = re.findall(
        r"(?:везде|вместо|обычная\s+цена|обычно|старая\s+цена|в\s+других\s+магазинах)[^\d]{0,15}(\d[\d\s]{1,8})\s*\+?\s*(?:₽|руб|р\b)",
        low,
    )
    if len(new_matches) == 1 and len(old_matches) == 1:
        new_p = _parse_price(new_matches[0])
        old_p = _parse_price(old_matches[0])
        if new_p and old_p and old_p > new_p:
            return round((old_p - new_p) / old_p * 100)
    return None


def prefilter_post(
    text: str,
    channel_bank_key: Optional[str],
    active_banks: set[str],
) -> tuple[bool, str, set[str]]:
    """
    Быстрый бесплатный отсев мусора до вызова ИИ.
    Возвращает: (прошёл_ли, причина, найденные_банки).
    """
    low = text.lower()
    detected = detect_banks(text)
    if channel_bank_key:
        detected.add(channel_bank_key)

    # 1. Жёсткий спам, розыгрыши, займы
    for phrase in HARD_STOP_PHRASES:
        if phrase in low:
            return False, f"stop:{phrase}", detected

    # 2. В официальных каналах банков/сетей отсекаем обычные новости без триггеров выгоды
    if channel_bank_key and not any(tr in low for tr in DEAL_TRIGGERS):
        return False, "official_news", detected

    # 3. Ленивый фильтр по банкам: если пост строго про банки, которых нет НИ У КОГО — в корзину
    if detected and active_banks and not (detected & active_banks):
        return False, f"inactive_banks:{','.join(sorted(detected))}", detected

    has_price_error = any(tr in low for tr in PRICE_ERROR_TRIGGERS)
    has_price_compare = any(tr in low for tr in PRICE_COMPARE_TRIGGERS)
    has_cashback = any(tr in low for tr in CASHBACK_TRIGGERS)
    has_promo = any(tr in low for tr in PROMO_TRIGGERS)
    percents = _extract_percents(low)
    max_pct = max(percents) if percents else None

    # 4. Отсекаем промокоды "только на первый заказ" (если нет 50%+ кэшбэка или бага цены)
    if any(ph in low for ph in FIRST_ORDER_PHRASES) and not has_price_error:
        if not (has_cashback and max_pct is not None and max_pct >= 50):
            return False, "first_order_only", detected

    # 5. Кэшбэк меньше 50% (если нет сравнения старой/новой цены и бага цены) — сразу в корзину
    if has_cashback and not has_price_error and not has_price_compare and max_pct is not None and max_pct < 50:
        if "1000 за 1000" not in low and "полную стоимость" not in low:
            return False, f"low_cashback:{max_pct}%", detected

    # 6. Мелкие промокоды и скидки (< 25-30%), включая посты вида "-10%" без слова "скидка"
    if not has_price_error and not has_price_compare and not (has_cashback and (max_pct is None or max_pct >= 50)):
        if has_promo and max_pct is not None and max_pct < 25:
            return False, f"low_promo:{max_pct}%", detected
        if "скидк" in low and max_pct is not None and max_pct < 30:
            return False, f"low_discount:{max_pct}%", detected
        if max_pct is not None and 5 <= max_pct < 25 and "бесплатн" not in low:
            return False, f"low_percent:{max_pct}%", detected

    # 7. Точная арифметика для одиночного товара «за X ₽ (везде: Y ₽)» — режем ниже 35%
    if not has_price_error and not (has_cashback and max_pct is not None and max_pct >= 50):
        calc_pct = _estimate_single_item_discount(low)
        if calc_pct is not None and calc_pct < 35:
            return False, f"low_price_drop:{calc_pct}%", detected

    # 8. Для общих каналов требуем хоть какой-то признак цены/процента/акции
    if not channel_bank_key:
        has_price_digits = bool(re.search(r"\d+\s*(?:₽|руб|р\.)", low))
        if not has_price_digits and not any(tr in low for tr in DEAL_TRIGGERS):
            return False, "no_deal_signals", detected

    return True, "ok", detected


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-zа-яё0-9]{3,}", text.lower())
    stop = {
        "акция",
        "акции",
        "скидка",
        "скидки",
        "кэшбэк",
        "кешбэк",
        "кэшбэка",
        "рублей",
        "бесплатно",
        "промокод",
        "промокоды",
        "только",
        "сегодня",
        "товары",
        "товар",
        "выгодные",
        "цены",
        "цена",
        "магазине",
    }
    return {w for w in words if w not in stop}


def is_duplicate_deal(
    title: str,
    bank_key: str,
    recent_deals: list[dict],
    deal_type: str = "",
) -> bool:
    """Антидубль между каналами за последние N часов (Jaccard + коэффициент перекрытия)."""
    new_tokens = _tokenize(title)
    if not new_tokens:
        return False

    for deal in recent_deals:
        old_tokens = _tokenize(deal.get("title", ""))
        if not old_tokens:
            continue

        inter = len(new_tokens & old_tokens)
        if inter == 0:
            continue

        union = len(new_tokens | old_tokens)
        min_len = min(len(new_tokens), len(old_tokens))
        jaccard = inter / union if union else 0.0
        overlap = inter / min_len if min_len else 0.0

        same_bank = bank_key != "other" and deal.get("bank_key") == bank_key
        same_type = bool(deal_type) and deal.get("deal_type") == deal_type

        if same_bank:
            if jaccard >= 0.40 or (inter >= 3 and overlap >= 0.65):
                return True
        elif same_type:
            if jaccard >= 0.50 or (inter >= 3 and overlap >= 0.70):
                return True
        else:
            if jaccard >= 0.60 or (inter >= 3 and overlap >= 0.75):
                return True

    return False
