import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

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

IGNORED_LINK_DOMAINS = (
    "t.me",
    "telegram.me",
    "telegram.dog",
    "vk.com",
    "m.vk.com",
    "max.ru",
    "dzen.ru",
    "youtube.com",
    "youtu.be",
)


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


def _extract_image_url(msg_el) -> Optional[str]:
    """Достаёт URL первого фото из поста в t.me/s/."""
    for photo_el in msg_el.select(".tgme_widget_message_photo_wrap"):
        style = photo_el.get("style") or ""
        match = re.search(r"background-image\s*:\s*url\(['\"]?(https?://[^'\"\)]+)['\"]?\)", style)
        if match:
            return match.group(1)

    # Запасной вариант — превью ссылки (например, у Pepper.ru)
    preview_el = msg_el.select_one(".link_preview_image, .link_preview_right_image")
    if preview_el:
        style = preview_el.get("style") or ""
        match = re.search(r"background-image\s*:\s*url\(['\"]?(https?://[^'\"\)]+)['\"]?\)", style)
        if match:
            return match.group(1)

    return None


def _extract_external_links(text_el) -> list[dict[str, str]]:
    """Извлекает реальные внешние ссылки (магазины/товары/сайты) с текстом анкора."""
    links: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for a_tag in text_el.find_all("a", href=True):
        href = (a_tag.get("href") or "").strip()
        if not href.startswith(("http://", "https://")):
            continue
        if "?q=%23" in href or "?q=#" in href:
            continue

        host = (urlparse(href).netloc or "").lower().removeprefix("www.")
        if not host:
            continue
        if any(host == dom or host.endswith("." + dom) for dom in IGNORED_LINK_DOMAINS):
            continue

        if href in seen_urls:
            continue
        seen_urls.add(href)

        anchor = a_tag.get_text(" ", strip=True)[:80]
        links.append({"text": anchor or href, "url": href})
        if len(links) >= 10:
            break

    return links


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

        links = _extract_external_links(text_el)
        image_url = _extract_image_url(msg)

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
                "image_url": image_url,
                "links": links,
                "published_at": published_at,
            }
        )

    posts.sort(key=lambda item: item["post_id"])
    return posts
