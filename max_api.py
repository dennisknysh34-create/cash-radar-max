import logging
import time
from typing import Any, Optional

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)


class MaxBotAPI:
    """Лёгкий REST-клиент для MAX Bot API (platform-api2.max.ru) с загрузкой изображений."""

    def __init__(self, token: str, base_url: str, verify=False):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.verify = verify
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": self.token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        resp = self.session.request(
            method=method,
            url=url,
            params=params,
            json=json_body,
            timeout=timeout,
            verify=self.verify,
        )
        if not resp.ok:
            logger.error(
                "MAX API error %s %s -> HTTP %s: %s",
                method,
                path,
                resp.status_code,
                resp.text[:500],
            )
            resp.raise_for_status()
        if not resp.text.strip():
            return {}
        return resp.json()

    def get_me(self) -> dict[str, Any]:
        return self._request("GET", "/me", timeout=15)

    def get_updates(
        self,
        marker: Optional[int] = None,
        timeout: int = 25,
        limit: int = 50,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"timeout": timeout, "limit": limit}
        if marker is not None:
            params["marker"] = marker
        return self._request("GET", "/updates", params=params, timeout=timeout + 15)

    def upload_image_from_url(self, image_url: str) -> Optional[dict[str, Any]]:
        """
        Скачивает картинку с CDN Telegram и загружает в MAX через POST /uploads?type=image.
        Возвращает готовый элемент для attachments или None при ошибке.
        """
        try:
            img_resp = requests.get(
                image_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=20,
            )
            img_resp.raise_for_status()
            img_bytes = img_resp.content
            if not img_bytes or len(img_bytes) > 15 * 1024 * 1024:
                return None

            content_type = (img_resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
            ext = "png" if "png" in content_type else ("webp" if "webp" in content_type else "jpg")
            filename = f"deal.{ext}"

            # Шаг 1: получаем URL для загрузки
            init_data = self._request("POST", "/uploads", params={"type": "image"}, timeout=20)
            upload_url = init_data.get("url")
            if not upload_url:
                logger.warning("MAX /uploads не вернул url: %s", init_data)
                return None

            # Шаг 2: отправляем бинарник multipart/form-data (без Content-Type: application/json)
            up_resp = requests.post(
                upload_url,
                headers={"Authorization": self.token},
                files={"data": (filename, img_bytes, content_type)},
                timeout=30,
                verify=self.verify,
            )
            if not up_resp.ok:
                logger.warning("Ошибка загрузки картинки в MAX HTTP %s: %s", up_resp.status_code, up_resp.text[:300])
                return None

            up_json = up_resp.json() if up_resp.text.strip() else {}
            payload: Optional[dict[str, Any]] = None
            if isinstance(up_json, dict) and up_json.get("photos"):
                payload = {"photos": up_json["photos"]}
            elif isinstance(up_json, dict) and up_json.get("token"):
                payload = {"token": up_json["token"]}
            elif init_data.get("token"):
                payload = {"token": init_data["token"]}

            if not payload:
                logger.warning("MAX upload не вернул photos/token: %s", up_json)
                return None

            # Короткая пауза, чтобы сервер MAX успел обработать картинку до POST /messages
            time.sleep(1.2)
            return {"type": "image", "payload": payload}
        except Exception as exc:
            logger.warning("Не удалось загрузить картинку %s в MAX: %s", image_url, exc)
            return None

    @staticmethod
    def _build_body(
        text: str,
        buttons: Optional[list[list[dict[str, Any]]]] = None,
        image_attachment: Optional[dict[str, Any]] = None,
        fmt: Optional[str] = "markdown",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if fmt:
            body["format"] = fmt
        attachments: list[dict[str, Any]] = []
        if image_attachment:
            attachments.append(image_attachment)
        if buttons:
            attachments.append(
                {
                    "type": "inline_keyboard",
                    "payload": {"buttons": buttons},
                }
            )
        if attachments:
            body["attachments"] = attachments
        return body

    def send_message(
        self,
        text: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        buttons: Optional[list[list[dict[str, Any]]]] = None,
        image_attachment: Optional[dict[str, Any]] = None,
        fmt: Optional[str] = "markdown",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if chat_id is not None:
            params["chat_id"] = chat_id
        elif user_id is not None:
            params["user_id"] = user_id
        else:
            raise ValueError("Нужен chat_id или user_id")

        body = self._build_body(
            text=text,
            buttons=buttons,
            image_attachment=image_attachment,
            fmt=fmt,
        )

        # Если есть картинка, обрабатываем возможный attachment.not.ready с повторами
        if image_attachment:
            for delay in (1.5, 3.0, 0.0):
                url = f"{self.base_url}/messages"
                resp = self.session.post(url, params=params, json=body, timeout=25, verify=self.verify)
                if resp.ok:
                    return resp.json() if resp.text.strip() else {}
                if resp.status_code == 400 and "attachment.not.ready" in resp.text and delay > 0:
                    logger.info("MAX: attachment.not.ready, повторяю через %.1f сек...", delay)
                    time.sleep(delay)
                    continue
                logger.warning(
                    "Не удалось отправить сообщение с картинкой (HTTP %s: %s) — отправляю без картинки",
                    resp.status_code,
                    resp.text[:300],
                )
                break

            # Запасной вариант: отправляем текст и кнопки без картинки, чтобы акция не потерялась
            body = self._build_body(text=text, buttons=buttons, image_attachment=None, fmt=fmt)

        return self._request("POST", "/messages", params=params, json_body=body, timeout=20)

    def edit_message(
        self,
        message_id: str,
        text: str,
        buttons: Optional[list[list[dict[str, Any]]]] = None,
        fmt: Optional[str] = "markdown",
    ) -> dict[str, Any]:
        body = self._build_body(text=text, buttons=buttons, fmt=fmt)
        return self._request(
            "PUT",
            "/messages",
            params={"message_id": message_id},
            json_body=body,
            timeout=20,
        )

    def answer_callback(
        self,
        callback_id: str,
        notification: Optional[str] = None,
        text: Optional[str] = None,
        buttons: Optional[list[list[dict[str, Any]]]] = None,
        fmt: Optional[str] = "markdown",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if text is not None:
            body["message"] = self._build_body(text=text, buttons=buttons, fmt=fmt)
        if notification:
            body["notification"] = notification
        if not body:
            return {}
        return self._request(
            "POST",
            "/answers",
            params={"callback_id": callback_id},
            json_body=body,
            timeout=15,
        )
