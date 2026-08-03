from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from email.message import Message
from http.cookies import SimpleCookie
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from .models import AccountConfig


class AuthenticationError(RuntimeError):
    pass


@dataclass(frozen=True)
class _HttpResult:
    status_code: int
    headers: Message
    body: str


class AuthenticationManager:
    """Prepare one API session and share it with API and browser test traffic."""

    def __init__(self, account: AccountConfig, api_base_url: str):
        self.account = account
        self.api_base_url = api_base_url
        self.mode: str | None = None
        self.username: str | None = None
        self._cookie_name: str | None = None
        self._cookie_value: str | None = None
        self._lock = threading.Lock()

    def prepare(self, timeout_seconds: int) -> None:
        with self._lock:
            if self.mode is not None:
                return

            config_result = self._request(
                method="GET",
                path="/api/v1/auth/config",
                timeout_seconds=timeout_seconds,
            )
            if config_result.status_code != 200:
                raise AuthenticationError(
                    "认证模式检查失败：GET /api/v1/auth/config "
                    f"返回 HTTP {config_result.status_code}"
                )
            config_body = self._json_object(config_result.body, "认证模式响应")
            mode = config_body.get("mode")
            if mode not in {"development", "password"}:
                raise AuthenticationError(f"目标返回未知认证模式：{mode!r}")
            if mode == "development":
                self.mode = mode
                return
            if not self.account.configured:
                raise AuthenticationError(
                    "目标已启用密码登录，请在 automation_test_config.yaml 的 "
                    "account.username 和 account.password 中配置测试账号"
                )

            login_result = self._request(
                method="POST",
                path="/api/v1/auth/login",
                timeout_seconds=timeout_seconds,
                json_body={
                    "username": self.account.username,
                    "password": self.account.password,
                },
            )
            if login_result.status_code != 200:
                raise AuthenticationError(
                    "测试账号登录失败："
                    f"HTTP {login_result.status_code}，{self._safe_error(login_result.body)}"
                )
            login_body = self._json_object(login_result.body, "登录响应")
            user = login_body.get("user")
            if (
                not isinstance(user, dict)
                or user.get("username") != self.account.username
            ):
                raise AuthenticationError("登录响应中的 username 与配置账号不一致")
            cookie_name, cookie_value = self._session_cookie(login_result.headers)
            if not cookie_name or not cookie_value:
                raise AuthenticationError("登录成功但响应未设置会话 Cookie")

            me_result = self._request(
                method="GET",
                path="/api/v1/auth/me",
                timeout_seconds=timeout_seconds,
                headers={"Cookie": f"{cookie_name}={cookie_value}"},
            )
            if me_result.status_code != 200:
                raise AuthenticationError(
                    "测试账号会话校验失败：GET /api/v1/auth/me "
                    f"返回 HTTP {me_result.status_code}"
                )
            self.mode = mode
            self.username = self.account.username
            self._cookie_name = cookie_name
            self._cookie_value = cookie_value

    def api_headers(self) -> dict[str, str]:
        if not self._cookie_name or not self._cookie_value:
            return {}
        return {"Cookie": f"{self._cookie_name}={self._cookie_value}"}

    def install_browser_cookie(self, context: Any, base_url: str) -> None:
        if not self._cookie_name or not self._cookie_value:
            return
        context.add_cookies(
            [
                {
                    "name": self._cookie_name,
                    "value": self._cookie_value,
                    "url": base_url,
                }
            ]
        )

    def ensure_browser_authenticated(
        self,
        page: Any,
        base_url: str,
        timeout_seconds: int,
    ) -> str:
        if self.mode is None:
            raise AuthenticationError("认证管理器尚未执行 prepare")
        if self.mode == "development":
            return "development_mode"

        timeout_ms = timeout_seconds * 1000
        me_url = urljoin(base_url, "/api/v1/auth/me")
        me_response = page.request.get(me_url, timeout=timeout_ms)
        if me_response.status == 200:
            return "already_authenticated"
        if me_response.status != 401:
            raise AuthenticationError(
                f"浏览器登录状态检查失败：GET /api/v1/auth/me 返回 HTTP {me_response.status}"
            )

        login_response = page.request.post(
            urljoin(base_url, "/api/v1/auth/login"),
            data={
                "username": self.account.username,
                "password": self.account.password,
            },
            timeout=timeout_ms,
        )
        if login_response.status != 200:
            raise AuthenticationError(
                "浏览器测试账号登录失败："
                f"HTTP {login_response.status}，{self._safe_error(login_response.text())}"
            )
        page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
        verified = page.request.get(me_url, timeout=timeout_ms)
        if verified.status != 200:
            raise AuthenticationError(
                f"浏览器登录后校验失败：GET /api/v1/auth/me 返回 HTTP {verified.status}"
            )
        return "logged_in"

    def _request(
        self,
        *,
        method: str,
        path: str,
        timeout_seconds: int,
        json_body: object | None = None,
        headers: dict[str, str] | None = None,
    ) -> _HttpResult:
        request_headers = {
            "User-Agent": "PMAGENT automation authentication",
            "Accept": "application/json",
            **(headers or {}),
        }
        data = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(
            urljoin(self.api_base_url, path),
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                return _HttpResult(
                    response.getcode(),
                    response.headers,
                    response.read().decode("utf-8", errors="replace"),
                )
        except HTTPError as exc:
            return _HttpResult(
                exc.code,
                exc.headers,
                exc.read().decode("utf-8", errors="replace"),
            )
        except (URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise AuthenticationError(f"认证接口不可访问：{reason}") from exc

    @staticmethod
    def _json_object(raw_body: str, label: str) -> dict[str, object]:
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise AuthenticationError(f"{label}不是有效 JSON") from exc
        if not isinstance(parsed, dict):
            raise AuthenticationError(f"{label}必须是 JSON 对象")
        return parsed

    @staticmethod
    def _session_cookie(headers: Message) -> tuple[str | None, str | None]:
        for header in headers.get_all("Set-Cookie", []):
            parsed = SimpleCookie()
            parsed.load(header)
            for name, morsel in parsed.items():
                if morsel.value:
                    return name, morsel.value
        return None, None

    @staticmethod
    def _safe_error(raw_body: str) -> str:
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError:
            return raw_body[:200] or "无响应正文"
        if isinstance(parsed, dict):
            error = parsed.get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or "unknown_error")
                message = str(error.get("message") or "")
                return f"{code}: {message}".strip()
        return str(parsed)[:200]
