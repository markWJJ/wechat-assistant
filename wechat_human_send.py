"""
模拟人工打字发送（分 token 粘贴，非整段一次性输入）。
"""

from __future__ import annotations

import random
import re
import time
from typing import Callable, Iterator

import pyautogui
import win32clipboard

from wechat_capture import get_wechat_hwnd
from wechat_layout import chat_input_point, ensure_wechat_ready, get_window_layout

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.02


def iter_type_tokens(text: str) -> Iterator[str]:
    """
    将文本拆成打字 token：
    - 中文等 CJK：逐字
    - 英文数字：按单词
    - 空白与标点：单独成 token
    """
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch.isspace():
            yield ch
            i += 1
            continue
        if ord(ch) < 128:
            word = re.match(r"[A-Za-z0-9_]+", text[i:])
            if word:
                yield word.group()
                i += len(word.group())
                continue
            yield ch
            i += 1
            continue
        yield ch
        i += 1


def _set_clipboard(text: str) -> bool:
    for _ in range(3):
        try:
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, text)
            win32clipboard.CloseClipboard()
            return True
        except Exception:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass
            time.sleep(0.1)
    return False


def _paste_token(token: str) -> None:
    if not token:
        return
    if _set_clipboard(token):
        pyautogui.hotkey("ctrl", "v")
    else:
        pyautogui.write(token, interval=0.02)


def _click_chat_input(hwnd: int) -> None:
    x, y = chat_input_point(get_window_layout(hwnd))
    pyautogui.click(x, y)
    time.sleep(0.15)


def _delay_after_token(token: str, *, min_delay: float, max_delay: float) -> None:
    delay = random.uniform(min_delay, max_delay)
    if token in "\n":
        delay += random.uniform(0.12, 0.28)
    elif token in "。！？!?":
        delay += random.uniform(0.18, 0.42)
    elif token in "，、；：,.;:":
        delay += random.uniform(0.08, 0.22)
    time.sleep(delay)


def type_message_human(
    message: str,
    *,
    min_delay: float = 0.05,
    max_delay: float = 0.14,
    pre_delay: float = 0.25,
    post_delay: float = 0.2,
    should_abort: Callable[[], bool] | None = None,
) -> bool:
    """在当前已打开的聊天窗口输入框中逐 token 输入（不发送）。返回 False 表示被中止。"""
    if not message:
        return True

    if should_abort and should_abort():
        return False

    hwnd = get_wechat_hwnd()
    ensure_wechat_ready(hwnd, force=True)
    time.sleep(pre_delay)
    if should_abort and should_abort():
        return False
    _click_chat_input(hwnd)

    for token in iter_type_tokens(message):
        if should_abort and should_abort():
            return False
        _paste_token(token)
        _delay_after_token(token, min_delay=min_delay, max_delay=max_delay)

    if should_abort and should_abort():
        return False
    time.sleep(post_delay)
    return True


def send_message_human(
    wx,
    target: str,
    message: str,
    *,
    chat_wait: float = 0.45,
    min_delay: float = 0.05,
    max_delay: float = 0.14,
    should_abort: Callable[[], bool] | None = None,
) -> bool:
    """
    打开目标会话，模拟人工打字后回车发送。
    wx: wxauto4 WeChat 实例（用于 ChatWith）。
    返回 False 表示未发送或被中止。
    """
    if not message.strip():
        return False

    if should_abort and should_abort():
        return False

    wx.ChatWith(target)
    if chat_wait > 0:
        time.sleep(chat_wait)

    if should_abort and should_abort():
        return False

    if not type_message_human(
        message,
        min_delay=min_delay,
        max_delay=max_delay,
        should_abort=should_abort,
    ):
        return False

    pyautogui.press("enter")
    time.sleep(0.25)
    return True
