import logging
from typing import Any, Optional

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)


class MaxBotAPI:
    """Лёгкий REST-клиент для MAX Bot API (platform-api2.max.ru)."""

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

    @staticmethod
    def _build_body(
        text: str,
        buttons: Optional[list[list[dict[str, Any]]]] = None,
        fmt: Optional[str] = "markdown",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if fmt:
            body["format"] = fmt
        if buttons:
            body["attachments"] = [
                {
                    "type": "inline_keyboard",
                    "payload": {"buttons": buttons},
                }
            ]
        return body

    def send_message(
        self,
        text: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        buttons: Optional[list[list[dict[str, Any]]]] = None,
        fmt: Optional[str] = "markdown",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if chat_id is not None:
            params["chat_id"] = chat_id
        elif user_id is not None:
            params["user_id"] = user_id
        else:
            raise ValueError("Нужен chat_id или user_id")

        body = self._build_body(text=text, buttons=buttons, fmt=fmt)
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
        # MAX API требует хотя бы message или notification — пустой словарь не отправляем
        if not body:
            return {}
        return self._request(
            "POST",
            "/answers",
            params={"callback_id": callback_id},
            json_body=body,
            timeout=15,
        )
