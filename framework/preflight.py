from __future__ import annotations

from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class PreflightError(RuntimeError):
    pass


def assert_target_reachable(base_url: str, timeout_seconds: int) -> None:
    request = Request(base_url, headers={"User-Agent": "PMAGENT automation preflight"})
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            status = response.getcode()
    except HTTPError as exc:
        status = exc.code
    except URLError as exc:
        raise PreflightError(
            f"目标网页不可访问：{base_url}（{exc.reason}）"
        ) from exc
    except OSError as exc:
        raise PreflightError(f"目标网页不可访问：{base_url}（{exc}）") from exc

    if status >= 500:
        raise PreflightError(f"目标网页返回 HTTP {status}：{base_url}")
