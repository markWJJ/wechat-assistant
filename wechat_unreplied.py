"""
未读 / 待回复会话扫描与聊天记录拉取（基于 wxauto4）。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from wechat_chat_cache import fetch_cached_messages
from wechat_history import (
    SINCE_CHOICES,
    ScrollMode,
    _strip_internal_fields,
    filter_messages_by_since,
    normalize_messages,
    serialize_messages,
    sort_messages_chronologically,
    try_load_more,
)

ChatTypeFilter = Literal["all", "friend", "group"]

DEFAULT_SKIP_NAMES = frozenset(
    {
        "文件传输助手",
        "折叠的群聊",
        "折叠置顶聊天",
        "订阅号",
        "服务号",
        "公众号",
        "微信团队",
        "企业微信联系人",
    }
)

PERSONAL_CHAT_TYPES = frozenset({"friend"})

# 非个人私聊类型（服务号/公众号/群等），轮询时不打开
NON_PERSONAL_CHAT_TYPES = frozenset(
    {
        "group",
        "chatroom",
        "official",
        "service",
        "gh",
        "open",
        "public",
        "subscription",
    }
)

SKIP_SESSION_NAME_KEYWORDS = (
    "订阅号",
    "服务号",
    "公众号",
    "视频号",
    "折叠的群聊",
    "折叠置顶聊天",
    "文件传输助手",
    "微信团队",
    "企业微信联系人",
)


def should_skip_session_name(name: str, skip_names: frozenset[str] | None = None) -> bool:
    """会话列表名称是否应跳过（精确匹配 + 服务号/订阅号等系统入口）。"""
    skip = skip_names or DEFAULT_SKIP_NAMES
    text = (name or "").strip()
    if not text:
        return True
    if text in skip:
        return True
    for kw in SKIP_SESSION_NAME_KEYWORDS:
        if text == kw or text.startswith(kw):
            return True
    return False


def _session_list_chat_type(session: Any) -> str:
    for attr in ("chat_type", "type", "chatType"):
        val = getattr(session, attr, None)
        if val is not None and str(val).strip():
            return str(val).strip().lower()
    return ""


def should_skip_session(
    session: Any,
    *,
    skip_names: frozenset[str] | None = None,
) -> bool:
    """轮询联系人列表时是否跳过该会话（不 ChatWith）。"""
    name = (getattr(session, "name", None) or "").strip()
    if should_skip_session_name(name, skip_names):
        return True
    chat_type = _session_list_chat_type(session)
    return chat_type in NON_PERSONAL_CHAT_TYPES


def is_personal_chat_type(chat_type: str) -> bool:
    return (chat_type or "").strip().lower() in PERSONAL_CHAT_TYPES


@dataclass
class SessionBrief:
    name: str
    chat_type: str
    session_index: int
    isnew: bool
    new_count: int
    preview: str
    time: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class UnrepliedChat:
    name: str
    last_message: str
    last_sender: str | None
    chat_type: str
    session_index: int
    isnew: bool
    new_count: int
    preview: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChatWithHistory:
    name: str
    chat_type: str
    session_index: int
    isnew: bool
    new_count: int
    preview: str
    since: str
    message_count: int
    messages: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "chat_type": self.chat_type,
            "session_index": self.session_index,
            "isnew": self.isnew,
            "new_count": self.new_count,
            "preview": self.preview,
            "since": self.since,
            "message_count": self.message_count,
            "messages": serialize_messages(self.messages),
        }


def connect_wxauto4(*, restore: bool = True):
    try:
        from wxauto4 import WeChat
    except ImportError as e:
        raise RuntimeError("请先安装: py -m pip install wxauto4") from e

    if restore:
        try:
            from wechat_capture import get_wechat_hwnd
            from wechat_layout import prepare_wechat_for_automation

            prepare_wechat_for_automation(get_wechat_hwnd())
            time.sleep(0.12)
        except Exception:
            pass

    return WeChat(ads=False, resize=False)


def _normalize_msg_side(attr: Any) -> Literal["friend", "self"] | None:
    """wxauto 消息 attr：friend=对方，self/me=自己。"""
    key = (str(attr or "")).strip().lower()
    if key in ("friend",):
        return "friend"
    if key in ("self", "me"):
        return "self"
    return None


def _last_human_message(msgs: list) -> Any | None:
    for msg in reversed(msgs):
        attr = getattr(msg, "attr", None)
        msg_type = getattr(msg, "type", None)
        if msg_type == "time" or attr == "system":
            continue
        if _normalize_msg_side(attr) is not None:
            return msg
    return None


def last_message_is_from_friend(msgs: list) -> bool:
    """最后一条有效消息是否来自对方（仅此时需要回复）。"""
    last = _last_human_message(msgs)
    if last is None:
        return False
    return _normalize_msg_side(getattr(last, "attr", None)) == "friend"


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if content is not None:
        return str(content).strip()
    raw = getattr(msg, "raw", None)
    return str(raw).strip() if raw is not None else ""


def _chat_type_allowed(chat_type: str, filter_type: ChatTypeFilter) -> bool:
    if filter_type == "all":
        return True
    if filter_type == "friend":
        return chat_type == "friend"
    if filter_type == "group":
        return chat_type == "group"
    return True


def _session_list_focus_point() -> tuple[int, int, int, int]:
    """返回 (cx, top_y, bottom_y, list_left) 用于在会话列表上滚动。"""
    from wechat_capture import get_wechat_hwnd
    from wechat_layout import _nav_bar_px, ensure_wechat_ready, get_window_layout

    hwnd = get_wechat_hwnd()
    ensure_wechat_ready(hwnd)
    layout = get_window_layout(hwnd)
    list_left = layout.left + _nav_bar_px()
    cx = list_left + 80
    top_y = layout.top + 70
    bottom_y = layout.top + layout.height - 50
    return cx, top_y, bottom_y, list_left


def _session_list_header_point() -> tuple[int, int]:
    """会话列表搜索/标题区坐标，点击不会选中第一条会话。"""
    _cx, top_y, _bottom_y, list_left = _session_list_focus_point()
    return list_left + 48, top_y + 16


def _session_list_wheel_point() -> tuple[int, int]:
    """会话列表滚轮坐标（列表列中部，确保滚轮作用在联系人列表上）。"""
    _cx, top_y, bottom_y, list_left = _session_list_focus_point()
    return list_left + 55, (top_y + bottom_y) // 2


def _wheel_session_list(*, notches: int, x: int, y: int) -> None:
    """Windows 原生滚轮，比 pyautogui.scroll 更容易作用在微信列表上。"""
    import ctypes

    import pyautogui

    if notches == 0:
        return
    pyautogui.moveTo(x, y, duration=0)
    delta = 120 if notches > 0 else -120
    count = abs(notches)
    for i in range(count):
        ctypes.windll.user32.mouse_event(0x0800, 0, 0, delta, 0)
        if (i + 1) % 6 == 0:
            time.sleep(0.012)


def focus_session_list(*, fast: bool = False) -> None:
    """将会话列表置于焦点（点在标题/搜索区，不打开具体会话）。"""
    import pyautogui

    x, y = _session_list_header_point()
    pyautogui.click(x, y)
    time.sleep(0.03 if fast else 0.08)


def scroll_session_list(
    *,
    direction: Literal["up", "down"],
    steps: int = 4,
    fast: bool = False,
) -> None:
    """滚动左侧会话列表。down=看更靠下的会话，up=回到上方。"""
    from wechat_capture import get_wechat_hwnd
    from wechat_layout import ensure_wechat_ready

    ensure_wechat_ready(get_wechat_hwnd(), force=True)
    time.sleep(0.04 if fast else 0.08)

    focus_session_list(fast=fast)
    wheel_x, wheel_y = _session_list_wheel_point()
    notches_per_step = 5 if direction == "up" else 4
    total = max(1, steps) * notches_per_step
    signed = total if direction == "up" else -total
    _wheel_session_list(notches=signed, x=wheel_x, y=wheel_y)
    time.sleep(0.04 if fast else 0.12)


def scroll_session_list_to_top(*, wx=None, fast: bool = False) -> None:
    """滚回会话列表顶部；传入 wx 时根据首条会话名判断是否已到头。"""
    burst = 10 if fast else 8
    max_rounds = 14 if fast else 10
    if wx is None:
        scroll_session_list(direction="up", steps=max(burst, 14), fast=fast)
        return

    prev_top: str | None = None
    stable = 0
    for _ in range(max(1, max_rounds)):
        scroll_session_list(direction="up", steps=burst, fast=fast)
        sessions = wx.GetSession() or []
        if not sessions:
            break
        top = (getattr(sessions[0], "name", None) or "").strip()
        if top and top == prev_top:
            stable += 1
            if stable >= 2:
                break
        else:
            stable = 0
        prev_top = top
    scroll_session_list(direction="up", steps=6, fast=True)


def session_list_page_overlap(prev_names: list[str], new_names: list[str]) -> int:
    """滚屏后上一屏末尾与下一屏开头的重叠条数。"""
    max_k = min(len(prev_names), len(new_names))
    for k in range(max_k, 0, -1):
        if prev_names[-k:] == new_names[:k]:
            return k
    return 0


def advance_session_list_page(wx, prev_sessions: list) -> tuple[list, bool]:
    """
    会话列表向下翻页。
    返回 (新列表, 是否出现新内容)。滚屏前后列表完全相同则 progressed=False。
    """
    prev_names = [(getattr(s, "name", None) or "").strip() for s in prev_sessions]
    scroll_session_list(direction="down", steps=5, fast=True)
    sessions = wx.GetSession() or []
    if not sessions:
        return [], False
    new_names = [(getattr(s, "name", None) or "").strip() for s in sessions]
    if new_names != prev_names:
        return sessions, True
    scroll_session_list(direction="down", steps=10, fast=True)
    sessions = wx.GetSession() or []
    if not sessions:
        return [], False
    new_names = [(getattr(s, "name", None) or "").strip() for s in sessions]
    return sessions, new_names != prev_names


def pick_next_unchecked_session(
    sessions: list,
    *,
    checked: set[str],
    skip_names: frozenset[str],
) -> str | None:
    """在当前可见会话中取第一个本轮尚未处理的联系人（按列表顺序）。"""
    for session in sessions:
        name = (getattr(session, "name", None) or "").strip()
        if not name or name in checked:
            continue
        if should_skip_session(session, skip_names=skip_names):
            checked.add(name)
            continue
        checked.add(name)
        return name
    return None


def inspect_personal_unreplied(
    wx,
    name: str,
    *,
    skip_names: frozenset[str] | None = None,
    chat_wait: float = 0.45,
) -> tuple[UnrepliedChat | None, str | None]:
    """
    打开指定会话，若是个人私聊且最后一条来自对方则返回 UnrepliedChat。
    第二项为跳过原因：self_last=最后一条为自己发送，无需回复。
    """
    skip = skip_names or DEFAULT_SKIP_NAMES
    name = name.strip()
    if should_skip_session_name(name, skip):
        return None, None

    wx.ChatWith(name)
    if chat_wait > 0:
        time.sleep(chat_wait)

    try:
        info = wx.ChatInfo() or {}
    except Exception:
        return None, None

    chat_type = info.get("chat_type") or ""
    if not is_personal_chat_type(chat_type):
        try:
            focus_session_list(fast=True)
        except Exception:
            pass
        return None, None

    try:
        msgs = wx.GetAllMessage()
    except Exception:
        try:
            focus_session_list(fast=True)
        except Exception:
            pass
        return None, None

    if not last_message_is_from_friend(msgs):
        try:
            focus_session_list(fast=True)
        except Exception:
            pass
        last = _last_human_message(msgs)
        if last is not None and _normalize_msg_side(getattr(last, "attr", None)) == "self":
            return None, "self_last"
        return None, None

    last = _last_human_message(msgs)
    resolved = (info.get("chat_name") or name).strip()
    return (
        UnrepliedChat(
            name=resolved,
            last_message=_message_text(last),
            last_sender=getattr(last, "sender", None),
            chat_type=chat_type,
            session_index=-1,
            isnew=False,
            new_count=0,
            preview=_message_text(last),
        ),
        None,
    )


def list_unread_sessions(
    wx,
    *,
    skip_names: frozenset[str] | None = None,
) -> list[SessionBrief]:
    """从左侧会话列表读取有未读标记的会话（不打开聊天窗口）。"""
    skip = skip_names or DEFAULT_SKIP_NAMES
    sessions = wx.GetSession()
    results: list[SessionBrief] = []

    for index, session in enumerate(sessions):
        name = (session.name or "").strip()
        if should_skip_session_name(name, skip):
            continue
        if not (session.isnew or (session.new_count or 0) > 0):
            continue

        results.append(
            SessionBrief(
                name=name,
                chat_type="unknown",
                session_index=index,
                isnew=bool(session.isnew),
                new_count=int(session.new_count or 0),
                preview=(session.content or "").strip(),
                time=(session.time or "").strip(),
            )
        )

    return results


def _resolve_session_type(wx, brief: SessionBrief, chat_wait: float) -> SessionBrief | None:
    wx.ChatWith(brief.name)
    if chat_wait > 0:
        time.sleep(chat_wait)
    try:
        info = wx.ChatInfo() or {}
    except Exception:
        return None
    brief.chat_type = info.get("chat_type") or "unknown"
    brief.name = info.get("chat_name") or brief.name
    return brief


def chat_with_verify(
    wx,
    target: str,
    *,
    chat_wait: float = 0.45,
    retries: int = 2,
) -> str:
    """打开会话并校验 ChatInfo 名称，降低切错窗口概率。"""
    want = target.strip()
    last_name = want
    for attempt in range(retries + 1):
        wx.ChatWith(want)
        if chat_wait > 0:
            time.sleep(chat_wait)
        try:
            info = wx.ChatInfo() or {}
        except Exception:
            info = {}
        name = (info.get("chat_name") or "").strip()
        if name:
            last_name = name
        if name == want or want in name or name in want:
            return name or want
        if attempt < retries:
            time.sleep(0.25)
    return last_name


def fetch_chat_history(
    wx,
    target: str,
    *,
    since: str = "today",
    max_turns: int | None = None,
    chat_wait: float = 0.45,
    load_more: int = 0,
    max_scroll_rounds: int | None = None,
    scroll_mode: ScrollMode = "fast",
    use_cache: bool = True,
) -> ChatWithHistory:
    """打开会话，优先读本地缓存，必要时滚动加载并合并历史。"""
    if max_turns is None and since not in SINCE_CHOICES:
        raise ValueError(f"since 必须是 {', '.join(SINCE_CHOICES)} 之一")
    if max_turns is not None and max_turns < 1:
        raise ValueError("max_turns 必须 >= 1")

    chat_name = chat_with_verify(wx, target, chat_wait=chat_wait)
    try:
        info = wx.ChatInfo() or {}
    except Exception:
        info = {}
    chat_type = info.get("chat_type") or "unknown"

    if load_more > 0:
        try_load_more(wx, times=load_more)

    history_label = f"{max_turns}turns+{since}" if max_turns is not None else since

    if (
        max_turns is None
        and since == "all"
        and load_more == 0
        and max_scroll_rounds == 0
        and scroll_mode == "fast"
        and not use_cache
    ):
        raw_msgs = wx.GetAllMessage()
        normalized = normalize_messages(raw_msgs)
        for i, row in enumerate(normalized):
            row["_seq"] = i
        filtered = _strip_internal_fields(sort_messages_chronologically(normalized))
    else:
        filtered = fetch_cached_messages(
            wx,
            chat_name,
            since=since,
            scroll_mode=scroll_mode,
            use_cache=use_cache,
            max_scroll_rounds=max_scroll_rounds,
            max_turns=max_turns,
        )

    return ChatWithHistory(
        name=chat_name,
        chat_type=chat_type,
        session_index=-1,
        isnew=False,
        new_count=0,
        preview="",
        since=history_label,
        message_count=len(filtered),
        messages=filtered,
    )


def list_unread_with_history(
    wx,
    *,
    since: str = "today",
    skip_names: frozenset[str] | None = None,
    chat_type: ChatTypeFilter = "all",
    personal_only: bool = False,
    max_results: int = 10,
    chat_wait: float = 0.45,
    load_more: int = 0,
    scroll_mode: ScrollMode = "fast",
) -> list[ChatWithHistory]:
    """扫描未读会话并拉取各自在 since 范围内的聊天记录。"""
    unread = list_unread_sessions(wx, skip_names=skip_names)
    results: list[ChatWithHistory] = []

    for brief in unread:
        if len(results) >= max_results:
            break

        resolved = _resolve_session_type(wx, brief, chat_wait)
        if resolved is None:
            continue

        ctype = resolved.chat_type
        if personal_only and ctype != "friend":
            continue
        if not _chat_type_allowed(ctype, chat_type):
            continue

        if load_more > 0:
            try_load_more(wx, times=load_more)

        filtered = fetch_cached_messages(
            wx,
            resolved.name,
            since=since,
            scroll_mode=scroll_mode,
        )

        results.append(
            ChatWithHistory(
                name=resolved.name,
                chat_type=ctype,
                session_index=resolved.session_index,
                isnew=resolved.isnew,
                new_count=resolved.new_count,
                preview=resolved.preview,
                since=since,
                message_count=len(filtered),
                messages=filtered,
            )
        )

    return results


def find_latest_unreplied_personal(
    wx,
    *,
    skip_names: frozenset[str] | None = None,
    scan_limit: int = 30,
    only_unread: bool = False,
    chat_wait: float = 0.45,
) -> UnrepliedChat | None:
    """
    返回会话列表中最靠上、且最后一条消息来自对方的个人私聊。
    """
    skip = skip_names or DEFAULT_SKIP_NAMES
    sessions = wx.GetSession()
    if not sessions:
        return None

    checked = 0
    for index, session in enumerate(sessions):
        if checked >= scan_limit:
            break

        name = (session.name or "").strip()
        if should_skip_session(session, skip_names=skip):
            continue

        if only_unread and not (session.isnew or (session.new_count or 0) > 0):
            continue

        wx.ChatWith(name)
        if chat_wait > 0:
            time.sleep(chat_wait)

        try:
            info = wx.ChatInfo() or {}
        except Exception:
            continue

        chat_type = info.get("chat_type") or ""
        if not is_personal_chat_type(chat_type):
            try:
                focus_session_list(fast=True)
            except Exception:
                pass
            continue  # 群聊/服务号等不计入 scan_limit

        checked += 1  # 只有个人会话才计数

        try:
            msgs = wx.GetAllMessage()
        except Exception:
            continue

        last = _last_human_message(msgs)
        if not last_message_is_from_friend(msgs):
            continue

        preview = (session.content or "").strip()
        return UnrepliedChat(
            name=info.get("chat_name") or name,
            last_message=_message_text(last),
            last_sender=getattr(last, "sender", None),
            chat_type=chat_type,
            session_index=index,
            isnew=bool(session.isnew),
            new_count=int(session.new_count or 0),
            preview=preview,
        )

    return None


def find_next_unreplied_personal(
    wx,
    *,
    skip_names: frozenset[str] | None = None,
    scan_limit: int = 100,
    recent_names: frozenset[str] = frozenset(),
    chat_wait: float = 0.45,
) -> UnrepliedChat | None:
    """
    同 find_latest_unreplied_personal，但跳过 recent_names 中的联系人，
    优先回复最近没有被处理过的会话（实现简单的轮转调度）。
    """
    skip = skip_names or DEFAULT_SKIP_NAMES
    sessions = wx.GetSession()
    if not sessions:
        return None

    # 第一遍：先找不在近期已处理列表里的待回复联系人
    checked = 0
    for index, session in enumerate(sessions):
        if checked >= scan_limit:
            break

        name = (session.name or "").strip()
        if not name or name in recent_names or should_skip_session(session, skip_names=skip):
            continue

        wx.ChatWith(name)
        if chat_wait > 0:
            time.sleep(chat_wait)

        try:
            info = wx.ChatInfo() or {}
        except Exception:
            continue

        chat_type = info.get("chat_type") or ""
        if not is_personal_chat_type(chat_type):
            try:
                focus_session_list(fast=True)
            except Exception:
                pass
            continue  # 群聊/服务号等不计入 scan_limit

        checked += 1  # 只有个人会话才计数

        try:
            msgs = wx.GetAllMessage()
        except Exception:
            continue

        last = _last_human_message(msgs)
        if not last_message_is_from_friend(msgs):
            continue

        resolved = info.get("chat_name") or name
        preview = (session.content or "").strip()
        return UnrepliedChat(
            name=resolved,
            last_message=_message_text(last),
            last_sender=getattr(last, "sender", None),
            chat_type=chat_type,
            session_index=index,
            isnew=bool(session.isnew),
            new_count=int(session.new_count or 0),
            preview=preview,
        )

    # 第二遍：全都在 recent_names 里（都已回复过但又发了新消息），取最早的
    return find_latest_unreplied_personal(
        wx,
        skip_names=skip,
        scan_limit=scan_limit,
        chat_wait=chat_wait,
    )


def list_unreplied_personal(
    wx,
    *,
    skip_names: frozenset[str] | None = None,
    scan_limit: int = 30,
    max_results: int = 5,
    only_unread: bool = False,
    chat_wait: float = 0.45,
) -> list[UnrepliedChat]:
    """返回多个待回复个人会话（仍按列表顺序）。"""
    skip = skip_names or DEFAULT_SKIP_NAMES
    sessions = wx.GetSession()
    results: list[UnrepliedChat] = []
    if not sessions:
        return results

    checked = 0
    for index, session in enumerate(sessions):
        if checked >= scan_limit or len(results) >= max_results:
            break

        name = (session.name or "").strip()
        if should_skip_session(session, skip_names=skip):
            continue

        if only_unread and not (session.isnew or (session.new_count or 0) > 0):
            continue

        wx.ChatWith(name)
        if chat_wait > 0:
            time.sleep(chat_wait)

        try:
            info = wx.ChatInfo() or {}
        except Exception:
            continue

        chat_type = info.get("chat_type") or ""
        if not is_personal_chat_type(chat_type):
            try:
                focus_session_list(fast=True)
            except Exception:
                pass
            continue  # 群聊/服务号等不计入 scan_limit

        checked += 1  # 只有个人会话才计数

        try:
            msgs = wx.GetAllMessage()
        except Exception:
            continue

        last = _last_human_message(msgs)
        if not last_message_is_from_friend(msgs):
            continue

        results.append(
            UnrepliedChat(
                name=info.get("chat_name") or name,
                last_message=_message_text(last),
                last_sender=getattr(last, "sender", None),
                chat_type=chat_type,
                session_index=index,
                isnew=bool(session.isnew),
                new_count=int(session.new_count or 0),
                preview=(session.content or "").strip(),
            )
        )

    return results
