import json
from email.message import Message
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from framework.authentication import AuthenticationError, AuthenticationManager
from framework.models import AccountConfig


def _http_result(status_code, body, *, set_cookie=None):
    headers = Message()
    if set_cookie:
        headers.add_header("Set-Cookie", set_cookie)
    return SimpleNamespace(
        status_code=status_code,
        headers=headers,
        body=json.dumps(body, ensure_ascii=False),
    )


def test_development_authentication_needs_no_account(monkeypatch):
    manager = AuthenticationManager(AccountConfig(), "http://example.test/")
    monkeypatch.setattr(
        manager,
        "_request",
        lambda **_kwargs: _http_result(200, {"mode": "development"}),
    )

    manager.prepare(10)

    assert manager.mode == "development"
    assert manager.api_headers() == {}


def test_password_authentication_requires_configured_account(monkeypatch):
    manager = AuthenticationManager(AccountConfig(), "http://example.test/")
    monkeypatch.setattr(
        manager,
        "_request",
        lambda **_kwargs: _http_result(200, {"mode": "password"}),
    )

    with pytest.raises(AuthenticationError, match="account.username"):
        manager.prepare(10)


def test_authentication_network_error_is_reported_as_startup_error(monkeypatch):
    manager = AuthenticationManager(AccountConfig(), "http://example.test/")

    def fail_urlopen(*_args, **_kwargs):
        raise URLError("offline")

    monkeypatch.setattr("framework.authentication.urlopen", fail_urlopen)

    with pytest.raises(AuthenticationError, match="认证接口不可访问：offline"):
        manager.prepare(10)


def test_password_authentication_reuses_session_cookie(monkeypatch):
    manager = AuthenticationManager(
        AccountConfig(username="automation", password="password-123"),
        "http://example.test/",
    )
    calls = []

    def fake_request(**kwargs):
        calls.append(kwargs)
        if kwargs["path"].endswith("/config"):
            return _http_result(200, {"mode": "password"})
        if kwargs["path"].endswith("/login"):
            assert kwargs["json_body"] == {
                "username": "automation",
                "password": "password-123",
            }
            return _http_result(
                200,
                {"user": {"username": "automation"}},
                set_cookie="pmagent_session=session-token; HttpOnly; Path=/; SameSite=lax",
            )
        assert kwargs["headers"] == {"Cookie": "pmagent_session=session-token"}
        return _http_result(200, {"username": "automation"})

    monkeypatch.setattr(manager, "_request", fake_request)

    manager.prepare(10)
    manager.prepare(10)

    assert len(calls) == 3
    assert manager.username == "automation"
    assert manager.api_headers() == {"Cookie": "pmagent_session=session-token"}


def test_browser_checks_existing_login_and_logs_in_only_when_missing():
    manager = AuthenticationManager(
        AccountConfig(username="automation", password="password-123"),
        "http://example.test/",
    )
    manager.mode = "password"
    responses = [SimpleNamespace(status=401), SimpleNamespace(status=200)]
    posted = []

    class FakeRequestContext:
        def get(self, _url, *, timeout):
            assert timeout == 5000
            return responses.pop(0)

        def post(self, _url, *, data, timeout):
            posted.append(data)
            assert timeout == 5000
            return SimpleNamespace(status=200, text=lambda: "")

    class FakePage:
        request = FakeRequestContext()

        def __init__(self):
            self.reloaded = False

        def reload(self, **kwargs):
            assert kwargs == {"wait_until": "domcontentloaded", "timeout": 5000}
            self.reloaded = True

    page = FakePage()

    result = manager.ensure_browser_authenticated(page, "http://example.test/", 5)

    assert result == "logged_in"
    assert posted == [{"username": "automation", "password": "password-123"}]
    assert page.reloaded is True


def test_browser_cookie_is_installed_without_exposing_password():
    manager = AuthenticationManager(
        AccountConfig(username="automation", password="password-123"),
        "http://example.test/",
    )
    manager._cookie_name = "pmagent_session"
    manager._cookie_value = "session-token"
    installed = []
    context = SimpleNamespace(add_cookies=lambda cookies: installed.extend(cookies))

    manager.install_browser_cookie(context, "http://example.test/")

    assert installed == [
        {
            "name": "pmagent_session",
            "value": "session-token",
            "url": "http://example.test/",
        }
    ]
    assert "password-123" not in str(installed)
