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

OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
CHAT_URL = "https://api.giga.chat/v1/chat/completions"
BALANCE_URL = "https://api.giga.chat/v1/balance"
MODELS_URL = "https://api.giga.chat/v1/models"

SYSTEM_PROMPT = f"""Ты — строгий фильтр выгодных акций и скидок для личного бота.
Тебе дают текст публичного поста из Telegram-канала. Оцени, действительно ли это стоящая выгода.

КРИТЕРИИ ОТБОРА (is_worthy = true ТОЛЬКО если выполнено хотя бы одно):
1. bank_cashback: кэшбэк банка/сети СТРОГО ОТ 50% до 100% (или возврат полной стоимости товара / акция формата "1000 ₽ за покупку от 1000 ₽"). Кэшбэк меньше 50% ВСЕГДА отклоняй (is_worthy = false).
2. price_error: явная ошибка цены / баг на маркетплейсе или в магазине (товар продаётся в разы дешевле рынка или за копейки).
3. marketplace: действительно крупная, ощутимая скидка на маркетплейсе (WB, Ozon, Я.Маркет, Мегамаркет и др.) — ощутимое падение цены от ~40% ниже обычной, без накрученного "перечёркнутого ценника".
4. promo: весомый промокод (от ~25-30% или крупная сумма), который работает ДЛЯ ВСЕХ или НА ПОВТОРНЫЕ заказы. Промокоды только на первый заказ / для новых клиентов или на мелкие 5-20% ВСЕГДА отклоняй (is_worthy = false).

ВСЕГДА отклоняй (is_worthy = false):
- новости банков, советы, финансовые статьи, розыгрыши, конкурсы;
- оформление кредиток, займов, вкладов, подписок ради мелкого бонуса;
- обычные повседневные скидки 10-30% без реального профита.

Верни СТРОГО валидный JSON без пояснений снаружи:
{{
  "is_worthy": true или false,
  "deal_type": одно из {list(DEAL_TYPES.keys())},
  "bank": одно из {list(BANKS.keys())} (если акция не привязана к конкретному банку/сети — ставь "other"),
  "category": одно из {list(CATEGORIES.keys()) + ["universal"]} ("universal" ставь ТОЛЬКО если акция действует на любые покупки без привязки к категории товара, например СБП/любая покупка),
  "title": "Короткий понятный заголовок до 80 символов",
  "summary": "2-4 короткие строки по делу: что дают, где/как получить, лимит/цена, есть ли подвох",
  "reject_reason": "короткая причина отказа, если is_worthy=false, иначе пустая строка"
}}
"""


class GigaChatClient:
    def __init__(
        self,
        credentials: str,
        scope: str = "GIGACHAT_API_PERS",
        model: str = "GigaChat-2",
        cooldown_sec: float = 15.0,
        verify=False,
    ):
        cleaned = credentials.strip()
        if cleaned.lower().startswith("basic "):
            cleaned = cleaned[6:].strip()
        self.credentials = cleaned
        self.scope = scope
        self.model = model
        self.cooldown_sec = cooldown_sec
        self.verify = verify

        self._lock = threading.Lock()
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._last_call_at: float = 0.0

        self.last_error: str = "нет"
        self.last_tokens: int = 0

    def _get_token(self) -> str:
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
            OAUTH_URL,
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

    def _fetch_models_unlocked(self, token: str) -> list[str]:
        try:
            resp = requests.get(
                MODELS_URL,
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

    def _wait_cooldown(self) -> None:
        elapsed = time.time() - self._last_call_at
        if elapsed < self.cooldown_sec:
            time.sleep(self.cooldown_sec - elapsed)

    @staticmethod
    def _extract_json(raw_text: str) -> Optional[dict[str, Any]]:
        cleaned = raw_text.strip()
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

    def analyze_post(
        self,
        post_text: str,
        channel: str,
        channel_bank_key: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if not self.credentials:
            self.last_error = "GIGACHAT_CREDENTIALS не задан"
            logger.error(self.last_error)
            return None

        with self._lock:
            self._wait_cooldown()
            try:
                token = self._get_token()
                hint = f"\nПодсказка по каналу: @{channel}"
                if channel_bank_key:
                    hint += f" (официальный канал: {channel_bank_key})"

                payload = {
                    "model": self.model,
                    "temperature": 0.1,
                    "max_tokens": 450,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": f"Текст поста:\n{post_text[:2500]}{hint}"},
                    ],
                }
                resp = requests.post(
                    CHAT_URL,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json=payload,
                    timeout=35,
                    verify=self.verify,
                )
                self._last_call_at = time.time()
                if not resp.ok:
                    err = f"HTTP {resp.status_code}: {resp.text[:250]}"
                    self.last_error = err
                    logger.error("Ошибка GigaChat chat (%s): %s", self.model, err)
                    return None

                data = resp.json()
                usage = data.get("usage") or {}
                self.last_tokens = int(usage.get("total_tokens", 0))
                content = data["choices"][0]["message"]["content"]
                parsed = self._extract_json(content)
                if not parsed:
                    self.last_error = f"невалидный JSON: {content[:150]}"
                    logger.warning("GigaChat вернул невалидный JSON: %s", content[:300])
                    return None

                self.last_error = "нет"
                return self._normalize_result(parsed, channel_bank_key)
            except Exception as exc:
                self._last_call_at = time.time()
                self.last_error = str(exc)[:250]
                logger.exception("Ошибка вызова GigaChat: %s", exc)
                return None

    def test_connection(self) -> str:
        """Проверка выбранной модели и вывод точного списка доступных моделей на ключе."""
        if not self.credentials:
            return "❌ GIGACHAT_CREDENTIALS не задан."

        with self._lock:
            try:
                token = self._get_token()
                available = self._fetch_models_unlocked(token)
                models_line = (
                    f"\n\nДоступные модели на ключе:\n`{', '.join(available)}`"
                    if available
                    else ""
                )

                payload = {
                    "model": self.model,
                    "temperature": 0.0,
                    "max_tokens": 20,
                    "messages": [
                        {"role": "user", "content": "Ответь ровно одним словом: ОК"},
                    ],
                }
                resp = requests.post(
                    CHAT_URL,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json=payload,
                    timeout=25,
                    verify=self.verify,
                )
                self._last_call_at = time.time()
                if not resp.ok:
                    err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    self.last_error = err
                    return f"❌ Ошибка модели `{self.model}`:\n`{err}`{models_line}"

                data = resp.json()
                reply_text = data["choices"][0]["message"]["content"].strip()
                usage = data.get("usage") or {}
                tokens = int(usage.get("total_tokens", 0))
                self.last_tokens = tokens
                self.last_error = "нет"
                return (
                    f"✅ **GigaChat отвечает штатно**\n"
                    f"Модель: `{self.model}`\n"
                    f"Ответ: `{reply_text}`\n"
                    f"Потрачено токенов: {tokens}{models_line}"
                )
            except Exception as exc:
                self.last_error = str(exc)[:250]
                return f"❌ Исключение при запросе к `{self.model}`:\n`{exc}`"

    @staticmethod
    def _normalize_result(
        data: dict[str, Any], channel_bank_key: Optional[str]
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

        return {
            "is_worthy": bool(data.get("is_worthy", False)),
            "deal_type": deal_type,
            "bank": bank,
            "category": category,
            "title": str(data.get("title", "")).strip()[:100],
            "summary": str(data.get("summary", "")).strip()[:700],
            "reject_reason": str(data.get("reject_reason", "")).strip()[:120],
        }

    def get_balance(self) -> str:
        if not self.credentials:
            return "ключ не задан"
        with self._lock:
            try:
                token = self._get_token()
                resp = requests.get(
                    BALANCE_URL,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    timeout=15,
                    verify=self.verify,
                )
                if resp.status_code != 200:
                    return f"недоступно (HTTP {resp.status_code})"
                items = resp.json().get("balance", [])
                if not items:
                    return "нет данных"
                lines = [f"{it.get('usage')}: {it.get('value'):,}".replace(",", " ") for it in items]
                return "; ".join(lines)
            except Exception as exc:
                return f"ошибка ({exc})"
