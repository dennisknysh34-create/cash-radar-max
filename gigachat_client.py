import json
import logging
import re
import threading
import time
import uuid
from typing import Any, Optional

import requests
import urllib3

from config import BANKS, CATEGORIES, DEAL_TYPES

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

SBER_OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
SBER_CHAT_URL = "https://api.giga.chat/v1/chat/completions"
SBER_BALANCE_URL = "https://api.giga.chat/v1/balance"
SBER_MODELS_URL = "https://api.giga.chat/v1/models"

SYSTEM_PROMPT = f"""Ты — строгий редактор и фильтр выгодных акций для семейного бота в мессенджере MAX.
Твоя аудитория НЕ пользуется Telegram и не будет переходить в исходный пост. Твой текст должен быть полностью самодостаточным, понятным и очищенным от рекламы.

ПРИНЦИП ПРЕЗУМПЦИИ ОТКАЗА: по умолчанию любой пост считается мусором (is_worthy = false). Ставь is_worthy = true ТОЛЬКО если выгода доказана конкретными цифрами и проходит строгий порог:

1. bank_cashback: кэшбэк банка или сети СТРОГО ОТ 50% до 100% (или акция формата «вернём 100% / 1000 ₽ за покупку от 1000 ₽»). Если кэшбэк меньше 50% — ВСЕГДА is_worthy = false.
2. price_error: явная ошибка цены / баг (товар продаётся в 2+ раза дешевле рынка или за копейки/1 ₽).
3. marketplace: крупная, ДОКАЗАННАЯ скидка на маркетплейсе (WB, Ozon, Я.Маркет и др.) — ОБЯЗАТЕЛЬНО посчитай процент: (обычная_цена - новая_цена) / обычная_цена * 100. Пропускай ТОЛЬКО если реальная скидка >= 40%.
   - Если скидка 10-35% (например, 27 147 ₽ вместо 33 000 ₽ — это 17,7%) — ВСЕГДА is_worthy = false!
   - Подборки товаров «по выгодным ценам» БЕЗ старой цены для сравнения и БЕЗ доказанной скидки >= 40% — ВСЕГДА is_worthy = false!
4. promo: весомый промокод (>= 25-30% или крупная скидка рублями), который действует ДЛЯ ВСЕХ или НА ПОВТОРНЫЕ заказы. Промокоды «на первый заказ / для новых клиентов» или на 5-20% — ВСЕГДА is_worthy = false.

ВСЕГДА отклоняй (is_worthy = false):
- новости банков, советы, розыгрыши, конкурсы, викторины;
- оформление кредитных карт, займов, вкладов, подписок ради мелкого бонуса;
- мелкие повседневные скидки 10-35%.

ПРАВИЛА РЕДАКТУРЫ (если is_worthy = true):
- Если в одном посте склеены годная акция (например, 100% кэшбэк Т-Банка или 40% на анализы) и лишние предложения (рефералка на кредитку, подарки в другом магазине, реклама, слабые промокоды) — ОСТАВЛЯЙ ТОЛЬКО ГОДНУЮ АКЦИЮ, всё лишнее молча вырезай.
- НИКОГДА не пиши в summary о том, что ты вырезал из поста, что не прошло фильтр или не соответствует порогу выгоды (никаких фраз вроде «остальные промокоды не учитываются», «не проходят порог»). Пиши ТОЛЬКО про саму годную акцию, как живой редактор для читателей.
- ОБЯЗАТЕЛЬНО сохраняй все важные детали выбранной акции: конкретные названия товаров, цены (новая и старая), лимиты кэшбэка (например, «до 80 ₽», «до 700 ₽»), промокоды, сроки действия («до конца дня»), и ЧЁТКУЮ инструкцию, куда зайти (например: «Откройте приложение Т-Банка → раздел «Кэшбэк дня» и «Товары с кэшбэком»»).
- Пиши простым, чистым русским языком в виде аккуратных коротких пунктов (можно с «• »), без воды и без упоминаний Telegram-каналов.
- В поле deal_url выбери ОДНУ самую прямую ссылку на сам товар/магазин/акцию из переданного списка ссылок. НЕ бери рефералки на оформление карт/кредиток и рекламные ссылки. Если это акция внутри приложения банка (или подходящей прямой ссылки нет) — оставь deal_url пустой строкой "".
- В поле use_post_image ставь false, если исходный пост — это сборная солянка из нескольких РАЗНЫХ несвязанных акций/магазинов (чтобы не прикрепить чужую картинку к выбранной акции). Если весь пост посвящён одной этой акции (или одному банку) — ставь true.

Верни СТРОГО валидный JSON без пояснений снаружи:
{{
  "is_worthy": true или false,
  "deal_type": одно из {list(DEAL_TYPES.keys())},
  "bank": одно из {list(BANKS.keys())} (если акция не привязана к конкретному банку/сети — ставь "other"),
  "category": одно из {list(CATEGORIES.keys()) + ["universal"]} ("universal" ставь ТОЛЬКО если акция на любые покупки без привязки к товару, например СБП),
  "title": "Короткий понятный заголовок до 85 символов",
  "summary": "Полноценный отредактированный текст акции с цифрами, лимитами, сроками и шагами, что делать (до 900 символов)",
  "deal_url": "https://... или пустая строка",
  "use_post_image": true или false,
  "reject_reason": "короткая причина отказа с расчётом процента, если is_worthy=false, иначе пустая строка"
}}
"""


class GigaChatClient:
    """Универсальный ИИ-клиент: поддерживает Cloud.ru (OpenAI-compatible) и Sber Studio."""

    def __init__(
        self,
        provider: str = "cloudru",
        cloudru_api_key: str = "",
        cloudru_model: str = "GigaChat/GigaChat-4-708B-A41",
        cloudru_base_url: str = "https://foundation-models.api.cloud.ru/v1",
        cloudru_cooldown_sec: float = 3.0,
        cloudru_timeout_sec: int = 120,
        cloudru_max_tokens: int = 2500,
        credentials: str = "",
        scope: str = "GIGACHAT_API_PERS",
        model: str = "GigaChat-3-Pro",
        cooldown_sec: float = 15.0,
        verify=False,
    ):
        self.provider = (provider or "cloudru").strip().lower()
        if self.provider not in ("cloudru", "gigachat"):
            self.provider = "cloudru"

        # Cloud.ru
        self.cloudru_api_key = cloudru_api_key.strip()
        self.cloudru_model = cloudru_model.strip()
        self.cloudru_base_url = cloudru_base_url.rstrip("/")
        self.cloudru_cooldown_sec = cloudru_cooldown_sec
        self.cloudru_timeout_sec = cloudru_timeout_sec
        self.cloudru_max_tokens = cloudru_max_tokens

        # Sber Studio
        cleaned = (credentials or "").strip()
        if cleaned.lower().startswith("basic "):
            cleaned = cleaned[6:].strip()
        self.credentials = cleaned
        self.scope = scope
        self.sber_model = model.strip()
        self.sber_cooldown_sec = cooldown_sec
        self.verify = verify

        self._lock = threading.Lock()
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._last_call_at: float = 0.0

        self.last_error: str = "нет"
        self.last_tokens: int = 0

    @property
    def active_model(self) -> str:
        return self.cloudru_model if self.provider == "cloudru" else self.sber_model

    @property
    def active_cooldown(self) -> float:
        return self.cloudru_cooldown_sec if self.provider == "cloudru" else self.sber_cooldown_sec

    def _get_sber_token(self) -> str:
        now = time.time()
        if self._access_token and now < (self._token_expires_at - 90):
            return self._access_token

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": str(uuid.uuid4()),
            "Authorization": f"Basic {self.credentials}",
        }
        resp = requests.post(
            SBER_OAUTH_URL,
            headers=headers,
            data={"scope": self.scope},
            timeout=20,
            verify=self.verify,
        )
        if not resp.ok:
            err = f"OAuth HTTP {resp.status_code}: {resp.text[:250]}"
            self.last_error = err
            logger.error("Ошибка OAuth GigaChat: %s", err)
            resp.raise_for_status()
        data = resp.json()
        self._access_token = data["access_token"]
        expires_ms = data.get("expires_at", 0)
        self._token_expires_at = (expires_ms / 1000.0) if expires_ms else (now + 1700)
        return self._access_token

    def _wait_cooldown(self) -> None:
        elapsed = time.time() - self._last_call_at
        cd = self.active_cooldown
        if elapsed < cd:
            time.sleep(cd - elapsed)

    @staticmethod
    def _strip_thinking(raw_text: str) -> str:
        cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE)
        return cleaned.strip()

    @classmethod
    def _extract_json(cls, raw_text: str) -> Optional[dict[str, Any]]:
        cleaned = cls._strip_thinking(raw_text)
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
            if not match:
                return None
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                return None

    def _chat_request_unlocked(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.1,
        max_tokens: Optional[int] = None,
    ) -> tuple[Optional[str], int, Optional[str]]:
        if self.provider == "cloudru":
            if not self.cloudru_api_key:
                return None, 0, "CLOUDRU_API_KEY не задан"
            url = f"{self.cloudru_base_url}/chat/completions"
            headers = {
                "Authorization": f"Bearer {self.cloudru_api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            payload = {
                "model": self.cloudru_model,
                "temperature": temperature,
                "max_tokens": max_tokens or self.cloudru_max_tokens,
                "messages": messages,
            }
            timeout = self.cloudru_timeout_sec
        else:
            if not self.credentials:
                return None, 0, "GIGACHAT_CREDENTIALS не задан"
            token = self._get_sber_token()
            url = SBER_CHAT_URL
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            payload = {
                "model": self.sber_model,
                "temperature": temperature,
                "max_tokens": max_tokens or 900,
                "messages": messages,
            }
            timeout = 45

        resp = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=timeout,
            verify=self.verify,
        )
        self._last_call_at = time.time()
        if not resp.ok:
            return None, 0, f"HTTP {resp.status_code}: {resp.text[:300]}"

        data = resp.json()
        usage = data.get("usage") or {}
        tokens = int(usage.get("total_tokens", 0))
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = (msg.get("content") or "").strip()

        if not content:
            finish = choice.get("finish_reason")
            return None, tokens, f"пустой ответ модели (finish_reason={finish}, попробуй увеличить CLOUDRU_MAX_TOKENS)"

        return content, tokens, None

    def analyze_post(
        self,
        post_text: str,
        channel: str,
        channel_bank_key: Optional[str] = None,
        links: Optional[list[dict[str, str]]] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            self._wait_cooldown()
            try:
                user_parts = [f"Текст поста:\n{post_text[:3000]}"]
                if links:
                    links_lines = [f"- {it['text']}: {it['url']}" for it in links[:10]]
                    user_parts.append("Внешние ссылки из поста:\n" + "\n".join(links_lines))
                else:
                    user_parts.append("Внешние ссылки из поста: отсутствуют")

                hint = f"Канал-источник: @{channel}"
                if channel_bank_key:
                    hint += f" (официальный канал: {channel_bank_key})"
                user_parts.append(hint)

                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": "\n\n".join(user_parts)},
                ]
                content, tokens, err = self._chat_request_unlocked(messages=messages, temperature=0.1)
                self.last_tokens = tokens

                if err or not content:
                    self.last_error = err or "пустой ответ"
                    logger.error("Ошибка ИИ (%s / %s): %s", self.provider, self.active_model, self.last_error)
                    return None

                parsed = self._extract_json(content)
                if not parsed:
                    self.last_error = f"невалидный JSON: {content[:160]}"
                    logger.warning("ИИ вернул невалидный JSON: %s", content[:400])
                    return None

                self.last_error = "нет"
                allowed_urls = {it["url"] for it in (links or [])}
                return self._normalize_result(parsed, channel_bank_key, allowed_urls)
            except Exception as exc:
                self._last_call_at = time.time()
                self.last_error = str(exc)[:250]
                logger.exception("Ошибка вызова ИИ (%s): %s", self.provider, exc)
                return None

    def _fetch_models_unlocked(self) -> list[str]:
        try:
            if self.provider == "cloudru":
                if not self.cloudru_api_key:
                    return []
                resp = requests.get(
                    f"{self.cloudru_base_url}/models",
                    headers={"Authorization": f"Bearer {self.cloudru_api_key}", "Accept": "application/json"},
                    timeout=15,
                    verify=self.verify,
                )
            else:
                token = self._get_sber_token()
                resp = requests.get(
                    SBER_MODELS_URL,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    timeout=15,
                    verify=self.verify,
                )
            if not resp.ok:
                return []
            items = resp.json().get("data", [])
            return [str(m.get("id")) for m in items if m.get("id")]
        except Exception:
            return []

    def test_connection(self) -> str:
        with self._lock:
            try:
                t0 = time.time()
                messages = [{"role": "user", "content": "Ответь ровно одним словом: ОК"}]
                test_max_tokens = 600 if self.provider == "cloudru" else 30
                content, tokens, err = self._chat_request_unlocked(
                    messages=messages,
                    temperature=0.0,
                    max_tokens=test_max_tokens,
                )
                elapsed = time.time() - t0

                available = self._fetch_models_unlocked()
                if self.provider == "cloudru" and len(available) > 12:
                    gc_models = [m for m in available if "giga" in m.lower()]
                    models_line = (
                        f"\n\nGigaChat в Cloud ({len(available)} всего):\n`{', '.join(gc_models[:10])}`"
                        if gc_models
                        else f"\n\nВсего моделей в Cloud: {len(available)}"
                    )
                elif available:
                    models_line = f"\n\nДоступные модели:\n`{', '.join(available)}`"
                else:
                    models_line = ""

                if err or not content:
                    self.last_error = err or "пустой ответ"
                    return (
                        f"❌ Ошибка ИИ (`{self.provider}` / `{self.active_model}`):\n"
                        f"`{self.last_error}`{models_line}"
                    )

                reply_clean = self._strip_thinking(content)[:120]
                self.last_tokens = tokens
                self.last_error = "нет"
                return (
                    f"✅ **ИИ отвечает штатно**\n"
                    f"Провайдер: `{self.provider}`\n"
                    f"Модель: `{self.active_model}`\n"
                    f"Время ответа: {elapsed:.1f} сек\n"
                    f"Ответ: `{reply_clean}`\n"
                    f"Потрачено токенов: {tokens}{models_line}"
                )
            except Exception as exc:
                self.last_error = str(exc)[:250]
                return f"❌ Исключение при запросе к `{self.provider}` / `{self.active_model}`:\n`{exc}`"

    @staticmethod
    def _normalize_result(
        data: dict[str, Any],
        channel_bank_key: Optional[str],
        allowed_urls: set[str],
    ) -> dict[str, Any]:
        deal_type = str(data.get("deal_type", "marketplace")).strip()
        if deal_type not in DEAL_TYPES:
            deal_type = "marketplace"

        bank = str(data.get("bank", "other")).strip()
        if bank not in BANKS:
            bank = channel_bank_key if channel_bank_key in BANKS else "other"

        valid_cats = set(CATEGORIES.keys()) | {"universal"}
        category = str(data.get("category", "other")).strip()
        if category not in valid_cats:
            category = "other"

        raw_url = str(data.get("deal_url", "")).strip()
        deal_url = raw_url if (raw_url.startswith(("http://", "https://")) and raw_url in allowed_urls) else ""

        return {
            "is_worthy": bool(data.get("is_worthy", False)),
            "deal_type": deal_type,
            "bank": bank,
            "category": category,
            "title": str(data.get("title", "")).strip()[:100],
            "summary": str(data.get("summary", "")).strip()[:1200],
            "deal_url": deal_url,
            "use_post_image": bool(data.get("use_post_image", True)),
            "reject_reason": str(data.get("reject_reason", "")).strip()[:160],
        }

    def get_balance(self) -> str:
        """Форматированный вывод тарифа и (если задан ключ Сбера) резервного баланса Sber Studio."""
        lines: list[str] = []
        if self.provider == "cloudru":
            lines.append("• Cloud (Evolution FM Preview): 0 ₽")

        if self.credentials:
            with self._lock:
                try:
                    token = self._get_sber_token()
                    resp = requests.get(
                        SBER_BALANCE_URL,
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                        timeout=15,
                        verify=self.verify,
                    )
                    if resp.status_code == 200:
                        items = resp.json().get("balance", [])
                        if items:
                            if self.provider == "cloudru":
                                lines.append("\n**Резерв Sber Studio:**")
                            for it in items:
                                val = f"{it.get('value'):,}".replace(",", " ")
                                lines.append(f"• {it.get('usage')}: {val}")
                except Exception as exc:
                    if self.provider == "gigachat":
                        lines.append(f"• Sber Studio: ошибка ({exc})")

        return "\n".join(lines) if lines else "нет данных"
