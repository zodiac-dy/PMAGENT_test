from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Tuple
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Locator, Page

from .models import AssertionRecord


MODULE_BUTTONS = {
    "unified_entry": "切换到统一入口",
    "ai_clinic": "切换到AI诊室",
}
SESSION_CACHE_KEY = "pmagent:sessions-by-tab"
CONVERSATION_ID_PATTERN = re.compile(r"\bconv_[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\b")
VISIBLE_ERROR_SELECTOR = 'main [class~="text-red-700"]'


class PageInteractionError(AssertionError):
    pass


def extract_conversation_ids(text: str) -> List[str]:
    return CONVERSATION_ID_PATTERN.findall(text)


def _dedupe_strings(values: Iterable[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def conversation_id_from_session_cache(raw: str | None, tab_key: str) -> str | None:
    if not raw:
        return None
    try:
        sessions = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(sessions, dict):
        return None
    session = sessions.get(tab_key)
    if not isinstance(session, dict):
        return None
    session_id = session.get("sessionId")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    normalized = session_id.strip()
    return normalized if normalized.startswith("conv_") else f"conv_{normalized}"


class PMAgentPage:
    def __init__(self, page: Page, default_timeout_seconds: int):
        self.page = page
        self.default_timeout_seconds = default_timeout_seconds
        self.page.set_default_timeout(default_timeout_seconds * 1000)

    def _unique(self, locator: Locator, label: str) -> Locator:
        count = locator.count()
        if count != 1:
            raise PageInteractionError(f"{label} 应唯一，实际找到 {count} 个")
        return locator

    def main_text(self) -> str:
        body = self._unique(self.page.locator("body"), "页面正文")
        return body.inner_text().strip()

    def open_url(self, base_url: str, target: str, timeout_seconds: int) -> str:
        url = target if urlparse(target).scheme else urljoin(base_url, target)
        response = self.page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=timeout_seconds * 1000,
        )
        if response and response.status >= 400:
            raise PageInteractionError(f"{url} 返回 HTTP {response.status}")
        self.page.wait_for_load_state("domcontentloaded")
        return self.main_text()

    def conversation_ids(self, module: str) -> List[str]:
        ids = self._dom_conversation_ids()
        if ids:
            return _dedupe_strings(ids)
        if module == "ai_clinic":
            conversation_id = self._conversation_id_for_tab("clinic")
            return [conversation_id] if conversation_id else []
        return []

    def _dom_conversation_ids(self) -> List[str]:
        ids: List[str] = []
        locator = self.page.get_by_test_id("chat-message-conversation-id")
        for index in range(locator.count()):
            ids.extend(extract_conversation_ids(locator.nth(index).inner_text()))
        ids.extend(extract_conversation_ids(self.main_text()))
        return ids

    def _conversation_id_for_tab(self, tab_key: str) -> str | None:
        try:
            raw = self.page.evaluate(f"window.localStorage.getItem({SESSION_CACHE_KEY!r})")
        except Exception:
            return None
        return conversation_id_from_session_cache(raw, tab_key)

    def assistant_count(self) -> int:
        return self.page.get_by_test_id("chat-message-assistant").count()

    def visible_error_text(self) -> str:
        """Read visible request errors rendered outside the assistant message list."""
        locator = self.page.locator(VISIBLE_ERROR_SELECTOR)
        messages: List[str] = []
        for index in range(locator.count()):
            item = locator.nth(index)
            if item.is_visible():
                text = item.inner_text().strip()
                if text:
                    messages.append(text)
        return "\n".join(messages)

    def switch_module(self, module: str) -> None:
        button_name = MODULE_BUTTONS[module]
        button = self._unique(
            self.page.get_by_role("button", name=button_name, exact=True), button_name
        )
        button.click()
        expected_heading = "统一聊天入口" if module == "unified_entry" else "AI 智能诊室"
        self.page.get_by_role("heading", name=expected_heading, exact=True).wait_for(
            state="visible"
        )

    def upload_images(self, paths: List[Path]) -> None:
        if not paths:
            return
        file_input = self._unique(
            self.page.locator('main input[type="file"]'), "主内容区图片上传控件"
        )
        file_input.set_input_files([str(path) for path in paths])

    def send_message(
        self,
        text: str | None,
        image_paths: List[Path],
        timeout_seconds: int,
        *,
        allow_visible_error: bool = False,
    ) -> str:
        before = self.main_text()
        before_error = self.visible_error_text()
        assistant_count = self.assistant_count()
        self.upload_images(image_paths)
        if text:
            textbox = self._unique(
                self.page.get_by_role("textbox", name="聊天输入框", exact=True),
                "聊天输入框",
            )
            self._wait_for_chat_enabled(textbox, min(10, timeout_seconds))
            textbox.fill(text)
        send = self._unique(
            self.page.get_by_role("button", name="发送消息", exact=True), "发送消息按钮"
        )
        deadline = time.monotonic() + min(5, timeout_seconds)
        while not send.is_enabled() and time.monotonic() < deadline:
            self.page.wait_for_timeout(200)
        if not send.is_enabled():
            raise PageInteractionError("发送消息按钮仍为禁用状态")
        send.click()
        return self.wait_for_new_assistant(
            assistant_count,
            before,
            timeout_seconds,
            before_error_text=before_error,
            allow_visible_error=allow_visible_error,
        )

    def expect_send_disabled(self, text: str | None, image_paths: List[Path]) -> str:
        self.upload_images(image_paths)
        if text is not None:
            textbox = self._unique(
                self.page.get_by_role("textbox", name="聊天输入框", exact=True),
                "聊天输入框",
            )
            if textbox.is_enabled():
                textbox.fill(text)
        send = self._unique(
            self.page.get_by_role("button", name="发送消息", exact=True), "发送消息按钮"
        )
        if send.is_enabled():
            raise PageInteractionError("发送消息按钮应保持禁用，实际为可点击")
        return self.main_text()

    def wait_for_new_assistant(
        self,
        before_count: int,
        before_text: str,
        timeout_seconds: int,
        *,
        before_error_text: str | None = None,
        allow_visible_error: bool = False,
    ) -> str:
        deadline = time.monotonic() + timeout_seconds
        last_reply = ""
        stable_since = time.monotonic()
        baseline_error = (
            self.visible_error_text()
            if before_error_text is None
            else before_error_text
        )
        while time.monotonic() < deadline:
            current_error = self.visible_error_text()
            if current_error and current_error != baseline_error:
                if allow_visible_error:
                    return self.main_text()
                raise PageInteractionError(f"页面请求失败：{current_error}")

            assistants = self.page.get_by_test_id("chat-message-assistant")
            count = assistants.count()
            if count > before_count:
                reply = assistants.nth(count - 1).inner_text().strip()
                if reply != last_reply:
                    last_reply = reply
                    stable_since = time.monotonic()
                chat_input = self.page.get_by_test_id("chat-input")
                chat_ready = chat_input.count() == 1 and chat_input.is_enabled()
                card = self.page.get_by_test_id("structured-question-card")
                card_ready = card.count() == 1 and card.is_visible()
                if (
                    reply
                    and (chat_ready or card_ready)
                    and time.monotonic() - stable_since >= 0.5
                ):
                    return self.main_text()
            self.page.wait_for_timeout(500)
        current = self.main_text()
        if current == before_text:
            detail = "页面没有变化"
        else:
            detail = "未等到完整的助手回复"
        raise PageInteractionError(
            f"等待页面回复超时（{timeout_seconds} 秒，{detail}）"
        )

    def _wait_for_chat_enabled(self, textbox: Locator, timeout_seconds: int) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if textbox.is_enabled():
                return
            card = self.page.get_by_test_id("structured-question-card")
            if card.count() == 1 and card.is_visible():
                raise PageInteractionError(
                    "当前状态禁用聊天输入框，应提交页面上的结构化题卡"
                )
            self.page.wait_for_timeout(200)
        raise PageInteractionError("等待聊天输入框启用超时")

    def wait_for_changed_output(self, before: str, timeout_seconds: int) -> str:
        deadline = time.monotonic() + timeout_seconds
        last = before
        stable_since = time.monotonic()
        while time.monotonic() < deadline:
            current = self.main_text()
            if current != last:
                last = current
                stable_since = time.monotonic()
            busy = self.page.get_by_role("button", name="停止生成", exact=True)
            generating = "生成中" in current or "正在生成" in current
            ready = busy.count() == 0 and not generating
            if current != before and ready and time.monotonic() - stable_since >= 2.0:
                return current
            self.page.wait_for_timeout(500)
        raise PageInteractionError(f"等待页面回复超时（{timeout_seconds} 秒）")

    def click_named_button(self, names: List[str]) -> str:
        main = self._unique(self.page.get_by_role("main"), "主内容区")
        name, locator = self._find_named_candidate(
            names,
            "候选按钮",
            lambda candidate: [
                main.get_by_role("button", name=candidate, exact=True),
                main.get_by_text(candidate, exact=True),
            ],
        )
        locator.click()
        return name

    def _find_named_candidate(
        self,
        names: List[str],
        label: str,
        candidates_for_name: Callable[[str], Iterable[Locator]],
    ) -> Tuple[str, Locator]:
        found: List[Tuple[str, Locator]] = []
        for name in names:
            for locator in candidates_for_name(name):
                if locator.count() == 1 and locator.is_visible():
                    found.append((name, locator))
                    break
        if len(found) != 1:
            raise PageInteractionError(
                f"{label}应命中一个，实际命中 {[name for name, _ in found]}"
            )
        return found[0]

    def choose_option(self, names: List[str], submit_button: str | None = None) -> str:
        main = self._unique(self.page.get_by_role("main"), "主内容区")
        name, locator = self._find_named_candidate(
            names,
            "候选选项",
            lambda candidate: [
                main.get_by_role("button", name=candidate, exact=True),
                # 页面用 sr-only 原生 input + 可视化卡片实现题卡。
                # 优先点击用户实际可见的文字，避免装饰 span 拦截 input 点击。
                main.get_by_text(candidate, exact=True),
                main.get_by_role("checkbox", name=candidate, exact=True),
                main.get_by_role("radio", name=candidate, exact=True),
            ],
        )
        role = locator.get_attribute("role")
        element_type = locator.get_attribute("type")
        if role in {"checkbox", "radio"} or element_type in {"checkbox", "radio"}:
            locator.check()
        else:
            locator.click()
        if submit_button:
            structured_submit = self.page.get_by_test_id("structured-submit-button")
            if structured_submit.count() == 1 and structured_submit.is_visible():
                structured_submit.click()
            else:
                self.click_named_button([submit_button])
        return name

    def answer_card(self, text: str, timeout_seconds: int) -> str:
        before = self.main_text()
        before_error = self.visible_error_text()
        assistant_count = self.assistant_count()
        card = self._unique(
            self.page.get_by_test_id("structured-question-card"), "结构化题卡"
        )
        textarea = self._unique(card.locator("textarea"), "结构化题卡文本框")
        textarea.fill(text)
        submit = self._unique(
            card.get_by_test_id("structured-submit-button"), "结构化题卡提交按钮"
        )
        if not submit.is_enabled():
            raise PageInteractionError("填写结构化题卡后提交按钮仍为禁用状态")
        submit.click()
        return self.wait_for_new_assistant(
            assistant_count,
            before,
            timeout_seconds,
            before_error_text=before_error,
        )

    def assert_visible(
        self,
        any_keywords: List[str],
        all_keywords: List[str],
        none_keywords: List[str],
        keyword_groups: List[List[str]],
        timeout_seconds: int,
    ) -> Tuple[str, List[AssertionRecord]]:
        return self._assert_keywords_until(
            self.main_text,
            "页面可见文字",
            any_keywords,
            all_keywords,
            none_keywords,
            keyword_groups,
            timeout_seconds,
        )

    def latest_assistant_text(self) -> str:
        assistants = self.page.get_by_test_id("chat-message-assistant")
        count = assistants.count()
        if count == 0:
            raise PageInteractionError("未找到助手回复")
        return assistants.nth(count - 1).inner_text().strip()

    def assert_latest_reply(
        self,
        any_keywords: List[str],
        all_keywords: List[str],
        none_keywords: List[str],
        keyword_groups: List[List[str]],
        timeout_seconds: int,
    ) -> Tuple[str, List[AssertionRecord]]:
        return self._assert_keywords_until(
            self.latest_assistant_text,
            "最近助手回复",
            any_keywords,
            all_keywords,
            none_keywords,
            keyword_groups,
            timeout_seconds,
        )

    def _assert_keywords_until(
        self,
        get_text: Callable[[], str],
        failure_label: str,
        any_keywords: List[str],
        all_keywords: List[str],
        none_keywords: List[str],
        keyword_groups: List[List[str]],
        timeout_seconds: int,
    ) -> Tuple[str, List[AssertionRecord]]:
        deadline = time.monotonic() + timeout_seconds
        last_text = ""
        records: List[AssertionRecord] = []
        while time.monotonic() < deadline:
            last_text = get_text()
            records = self._keyword_records(
                last_text, any_keywords, all_keywords, none_keywords, keyword_groups
            )
            if all(record.passed for record in records):
                break
            self.page.wait_for_timeout(500)
        records = self._keyword_records(
            last_text, any_keywords, all_keywords, none_keywords, keyword_groups
        )
        failures = [record for record in records if not record.passed]
        if failures:
            details = "; ".join(
                f"{record.kind}: missing={record.missing}, forbidden={record.found_forbidden}"
                for record in failures
            )
            raise PageInteractionError(f"{failure_label}断言失败：{details}")
        return last_text, records

    def _keyword_records(
        self,
        text: str,
        any_keywords: List[str],
        all_keywords: List[str],
        none_keywords: List[str],
        keyword_groups: List[List[str]],
    ) -> List[AssertionRecord]:
        records: List[AssertionRecord] = []
        if any_keywords:
            matched = [word for word in any_keywords if word in text]
            records.append(
                AssertionRecord(
                    passed=bool(matched),
                    kind="any_keywords",
                    expected=any_keywords,
                    missing=[] if matched else any_keywords,
                )
            )
        if all_keywords:
            missing = [word for word in all_keywords if word not in text]
            records.append(
                AssertionRecord(
                    passed=not missing,
                    kind="all_keywords",
                    expected=all_keywords,
                    missing=missing,
                )
            )
        if none_keywords:
            found = [word for word in none_keywords if word in text]
            records.append(
                AssertionRecord(
                    passed=not found,
                    kind="none_keywords",
                    expected=none_keywords,
                    found_forbidden=found,
                )
            )
        for index, group in enumerate(keyword_groups, start=1):
            matched = [word for word in group if word in text]
            records.append(
                AssertionRecord(
                    passed=bool(matched),
                    kind=f"keyword_group_{index}",
                    expected=group,
                    missing=[] if matched else group,
                )
            )
        return records
