import logging
from datetime import datetime, timezone
from typing import Any, Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}


def _parse_iso_datetime(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def fetch_channel_posts(username: str, timeout: int = 20) -> list[dict[str, Any]]:
    """Парсит последние посты публичного Telegram-канала через t.me/s/<username>."""
    uname = username.lstrip("@").strip()
    url = f"https://t.me/s/{uname}"
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    posts: list[dict[str, Any]] = []

    for msg in soup.select(".tgme_widget_message"):
        data_post = msg.get("data-post", "")
        if "/" not in data_post:
            continue
        try:
            post_id = int(data_post.split("/")[-1])
        except ValueError:
            continue

        text_el = msg.select_one(".tgme_widget_message_text")
        if not text_el:
            continue

        # Сохраняем переносы строк
        for br in text_el.find_all("br"):
            br.replace_with("\n")

        text = text_el.get_text(separator="", strip=True)
        if not text or len(text) < 25:
            continue

        time_el = msg.select_one("time[datetime]")
        published_at = _parse_iso_datetime(time_el["datetime"]) if time_el else None

        posts.append(
            {
                "channel": uname,
                "post_id": post_id,
                "text": text,
                "post_url": f"https://t.me/{uname}/{post_id}",
                "published_at": published_at,
            }
        )

    posts.sort(key=lambda item: item["post_id"])
    return posts
