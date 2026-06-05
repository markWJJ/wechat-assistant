"""
wxauto4 聊天记录读取与时间范围过滤。
"""

from __future__ import annotations

import ctypes
import time
from datetime import datetime, timedelta
from typing import Any, Literal

SincePreset = Literal["today", "yesterday", "2days", "week", "all"]
ScrollMode = Literal["fast", "full"]

SINCE_CHOICES: tuple[str, ...] = ("today", "yesterday", "2days", "week", "all")

# 聊天区坐标见 wechat_layout（窗口矩形 + 像素混合，非固定屏幕坐标）

# 滚动前等待焦点稳定；批间滚轮间隔
FOCUS_SETTLE_SEC = 0.03
SCROLL_BATCH_DELAY = 0.004
WHEEL_NOTCH_BATCH = 6
WHEEL_DELTA = 120
MOUSEEVENTF_WHEEL = 0x0800

# 回底：大幅度快速向下滑，不做消息探测
RESTORE_DOWN_ROUNDS = 2
RESTORE_FOCUS_SETTLE_SEC = 0.012
RESTORE_WHEEL_BATCH = 48
RESTORE_WHEEL_DELAY = 0.001

# max_scroll_rounds 是安全上限，不是固定次数；实际会滚到 since 边界或连续无新消息再停
SCROLL_PRESETS: dict[ScrollMode, dict[str, dict[str, int | float]]] = {
    "fast": {
        "today": {
            "max_scroll_rounds": 8,
            "scroll_steps": 1,
            "scroll_clicks": 20,
            "page_up_times": 0,
            "pause": 0.0,
            "round_pause": 0.015,
            "stagnant_limit": 3,
            "enough_messages": 15,
        },
        "yesterday": {
            "max_scroll_rounds": 10,
            "scroll_steps": 1,
            "scroll_clicks": 20,
            "page_up_times": 0,
            "pause": 0.0,
            "round_pause": 0.015,
            "stagnant_limit": 3,
            "enough_messages": 0,
        },
        "2days": {
            "max_scroll_rounds": 32,
            "scroll_steps": 1,
            "scroll_clicks": 20,
            "page_up_times": 0,
            "pause": 0.0,
            "round_pause": 0.015,
            "stagnant_limit": 3,
            "enough_messages": 0,
        },
        "week": {
            "max_scroll_rounds": 42,
            "scroll_steps": 1,
            "scroll_clicks": 28,
            "page_up_times": 0,
            "pause": 0.0,
            "round_pause": 0.015,
            "stagnant_limit": 3,
            "enough_messages": 0,
        },
        "all": {
            "max_scroll_rounds": 50,
            "scroll_steps": 1,
            "scroll_clicks": 28,
            "page_up_times": 1,
            "pause": 0.0,
            "round_pause": 0.015,
            "stagnant_limit": 3,
            "enough_messages": 0,
        },
    },
    "full": {
        "today": {
            "max_scroll_rounds": 30,
            "scroll_steps": 6,
            "scroll_clicks": 5,
            "page_up_times": 0,
            "pause": 0.10,
            "round_pause": 0.20,
            "stagnant_limit": 4,
            "enough_messages": 0,
        },
        "yesterday": {
            "max_scroll_rounds": 40,
            "scroll_steps": 6,
            "scroll_clicks": 5,
            "page_up_times": 0,
            "pause": 0.10,
            "round_pause": 0.20,
            "stagnant_limit": 4,
            "enough_messages": 0,
        },
        "2days": {
            "max_scroll_rounds": 60,
            "scroll_steps": 6,
            "scroll_clicks": 5,
            "page_up_times": 1,
            "pause": 0.10,
            "round_pause": 0.22,
            "stagnant_limit": 4,
            "enough_messages": 0,
        },
        "week": {
            "max_scroll_rounds": 90,
            "scroll_steps": 6,
            "scroll_clicks": 5,
            "page_up_times": 1,
            "pause": 0.10,
            "round_pause": 0.22,
            "stagnant_limit": 4,
            "enough_messages": 0,
        },
        "all": {
            "max_scroll_rounds": 120,
            "scroll_steps": 6,
            "scroll_clicks": 5,
            "page_up_times": 1,
            "pause": 0.10,
            "round_pause": 0.22,
            "stagnant_limit": 4,
            "enough_messages": 0,
        },
    },
}

_chat_focus: tuple[int, int] | None = None
_scroll_focused: bool = False
_scroll_point_index: int = 0
_scroll_points: list[tuple[int, int]] = []
PROBE_SCROLL_CLICKS = 2


def since_cutoff(since: str, *, now: datetime | None = None) -> datetime | None:
    if since == "all":
        return None

    now = now or datetime.now()
    today = now.date()

    if since == "today":
        start = today
    elif since == "yesterday":
        start = today - timedelta(days=1)
    elif since == "2days":
        start = today - timedelta(days=1)
    elif since == "week":
        start = today - timedelta(days=6)
    else:
        raise ValueError(f"不支持的 since: {since}，可选: {', '.join(SINCE_CHOICES)}")

    return datetime.combine(start, datetime.min.time())


def scroll_preset(since: str, *, mode: ScrollMode = "fast") -> dict[str, int | float]:
    bucket = SCROLL_PRESETS.get(mode, SCROLL_PRESETS["fast"])
    return bucket.get(since, bucket["2days"])


def parse_message_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if content is not None:
        return str(content).strip()
    raw = getattr(msg, "raw", None)
    return str(raw).strip() if raw is not None else ""


def _msg_dedupe_key(msg: Any) -> tuple:
    return (
        getattr(msg, "attr", None),
        getattr(msg, "type", None),
        getattr(msg, "sender", None),
        _message_text(msg),
        getattr(msg, "time", None),
    )


def content_row_key(row: dict[str, Any]) -> tuple:
    """不含时间的消息匹配键，用于回填 timestamp。"""
    return (
        row.get("from"),
        row.get("type"),
        row.get("sender"),
        (row.get("content") or "").strip(),
    )


def count_missing_timestamps(
    messages: list[dict[str, Any]],
    since: str,
    *,
    include_unknown_time: bool = True,
) -> int:
    rows = filter_messages_by_since(messages, since, include_unknown_time=include_unknown_time)
    return sum(1 for r in rows if r.get("timestamp") is None)


def count_missing_timestamps_all(messages: list[dict[str, Any]]) -> int:
    return sum(1 for r in messages if r.get("timestamp") is None)


def backfill_trailing_timestamps(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """列表末尾、时间分隔条尚未滚入视图的消息，沿用最后已知时间块。"""
    filled = [dict(r) for r in rows]
    last_ts: datetime | None = None
    last_time_str: str | None = None

    for row in reversed(filled):
        ts = row.get("timestamp")
        if ts is not None:
            last_ts = ts
            last_time_str = row.get("time")
        elif last_ts is not None:
            row["timestamp"] = last_ts
            row["time"] = last_time_str

    return filled


def enrich_timestamps_from_normalized(
    cache: list[dict[str, Any]],
    normalized: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """用新采集结果给历史中缺时间的消息补上 timestamp。"""
    lookup: dict[tuple, dict[str, Any]] = {}
    for row in normalized:
        if row.get("timestamp") is not None:
            lookup[content_row_key(row)] = row

    enriched: list[dict[str, Any]] = []
    for row in cache:
        item = dict(row)
        if item.get("timestamp") is None:
            fresh = lookup.get(content_row_key(item))
            if fresh and fresh.get("timestamp") is not None:
                item["timestamp"] = fresh["timestamp"]
                item["time"] = fresh.get("time")
        enriched.append(item)
    return enriched


def _order_by_collection_seq(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    indexed = list(enumerate(messages))
    indexed.sort(key=lambda pair: (int(pair[1].get("_seq", pair[0])), pair[0]))
    return [dict(row) for _, row in indexed]


def infer_timestamps_from_sequence(
    messages: list[dict[str, Any]],
    *,
    preserve_list_order: bool = False,
) -> list[dict[str, Any]]:
    """
    在采集/合并顺序下，用相邻已知时间块填充缺失 timestamp。
    preserve_list_order=True 时严格保持传入列表顺序（合并/缓存写入用）。
    """
    if not messages:
        return []
    rows = [dict(r) for r in messages]
    if not preserve_list_order:
        rows = _order_by_collection_seq(rows)

    last_ts: datetime | None = None
    last_time_str: str | None = None
    for row in rows:
        ts = row.get("timestamp")
        if ts is not None:
            last_ts = ts
            last_time_str = row.get("time")
        elif last_ts is not None:
            row["timestamp"] = last_ts
            row["time"] = last_time_str

    next_ts: datetime | None = None
    next_time_str: str | None = None
    for row in reversed(rows):
        ts = row.get("timestamp")
        if ts is not None:
            next_ts = ts
            next_time_str = row.get("time")
        elif next_ts is not None:
            row["timestamp"] = next_ts
            row["time"] = next_time_str

    return rows


def sort_messages_for_cache(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 timestamp 升序；同时间块内保持合并/采集时的相对顺序（稳定排序）。"""
    indexed = list(enumerate(messages))
    indexed.sort(
        key=lambda pair: (
            pair[1].get("timestamp") is None,
            pair[1].get("timestamp") or datetime.min,
            pair[0],
        )
    )
    return [dict(row) for _, row in indexed]


def renumber_messages_in_order(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按时间排序后重编号；同 timestamp 内保持合并前的相对顺序。"""
    ordered = sort_messages_for_cache(messages)
    rows = infer_timestamps_from_sequence(ordered, preserve_list_order=True)
    return [{**row, "_seq": i} for i, row in enumerate(rows)]


def resolve_order_without_scrolling(
    cache: list[dict[str, Any]],
    reference: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """用参考批次的内容匹配 + 采集顺序推断相对次序，不滚屏补时间。"""
    rows = [dict(r) for r in cache]
    if reference:
        rows = enrich_timestamps_from_normalized(rows, reference)
    return renumber_messages_in_order(rows)


def normalize_messages(msgs: list) -> list[dict[str, Any]]:
    current_dt: datetime | None = None
    rows: list[dict[str, Any]] = []

    for msg in msgs:
        msg_type = getattr(msg, "type", None)
        attr = getattr(msg, "attr", None)

        if msg_type == "time":
            current_dt = parse_message_datetime(getattr(msg, "time", None))
            continue

        if attr == "system":
            continue

        if attr not in ("friend", "self"):
            continue

        rows.append(
            {
                "time": current_dt.strftime("%Y-%m-%d %H:%M:%S") if current_dt else None,
                "timestamp": current_dt,
                "sender": getattr(msg, "sender", None) or ("self" if attr == "self" else None),
                "from": attr,
                "type": msg_type or "text",
                "content": _message_text(msg),
            }
        )

    return backfill_trailing_timestamps(rows)


def sort_messages_chronologically(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按时间从早到晚排序；同秒内按 seq / 原列表顺序稳定排序。"""
    indexed = list(enumerate(messages))
    indexed.sort(
        key=lambda pair: (
            pair[1].get("timestamp") is None,
            pair[1].get("timestamp") or datetime.min,
            int(pair[1].get("_seq", pair[0])),
            pair[0],
        )
    )
    return [row for _, row in indexed]


def assign_message_sequence(
    messages: list[dict[str, Any]],
    *,
    prefer_collection_order: bool = False,
) -> list[dict[str, Any]]:
    """规范化顺序并写入连续 _seq（旧→新，末尾为最新）。"""
    total = len(messages)
    missing = count_missing_timestamps_all(messages)
    use_seq = prefer_collection_order or (total > 0 and missing / total > 0.2)
    if use_seq:
        ordered = infer_timestamps_from_sequence(messages)
    else:
        ordered = infer_timestamps_from_sequence(sort_messages_chronologically(messages))
    return [{**row, "_seq": i} for i, row in enumerate(ordered)]


def _strip_internal_fields(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for row in messages:
        cleaned.append({k: v for k, v in row.items() if k != "_seq"})
    return cleaned


def _oldest_timestamp(messages: list[dict[str, Any]]) -> datetime | None:
    stamps = [row["timestamp"] for row in messages if row.get("timestamp")]
    return min(stamps) if stamps else None


def reached_since_cutoff(messages: list[dict[str, Any]], since: str) -> bool:
    """最早一条消息的时间已到达 since 起点，说明该范围历史基本拉全。"""
    cutoff = since_cutoff(since)
    if cutoff is None:
        return False
    if count_missing_timestamps(messages, since) > 0:
        return False
    oldest = _oldest_timestamp(messages)
    return oldest is not None and oldest <= cutoff


def history_fetch_incomplete(messages: list[dict[str, Any]], since: str) -> bool:
    """是否尚未拉全 since 范围（用于触发补滚）。"""
    if since == "all":
        return False
    if count_missing_timestamps(messages, since) > 0:
        return True
    if reached_since_cutoff(messages, since):
        return False
    filtered = filter_messages_by_since(messages, since, include_unknown_time=True)
    return len(filtered) > 0


def detect_suspicious_time_gaps(
    messages: list[dict[str, Any]],
    since: str,
    *,
    gap_hours: float = 4.0,
) -> bool:
    """相邻消息时间间隔异常大且未滚到 since 边界时，怀疑中间有漏段。"""
    cutoff = since_cutoff(since)
    if cutoff is None or reached_since_cutoff(messages, since):
        return False
    rows = sorted(
        [
            r
            for r in messages
            if r.get("timestamp") is not None and r["timestamp"] >= cutoff
        ],
        key=lambda r: r["timestamp"],
    )
    if len(rows) < 3:
        return False
    threshold = gap_hours * 3600
    for i in range(1, len(rows)):
        gap = (rows[i]["timestamp"] - rows[i - 1]["timestamp"]).total_seconds()
        if gap > threshold:
            return True
    return False


def filter_messages_by_since(
    messages: list[dict[str, Any]],
    since: str,
    *,
    now: datetime | None = None,
    include_unknown_time: bool = False,
) -> list[dict[str, Any]]:
    cutoff = since_cutoff(since, now=now)
    if cutoff is None:
        return messages

    filtered: list[dict[str, Any]] = []
    for row in messages:
        ts = row.get("timestamp")
        if ts is None:
            if include_unknown_time:
                filtered.append(row)
            continue
        if ts >= cutoff:
            filtered.append(row)
    return filtered


def message_row_role(row: dict[str, Any]) -> str:
    frm = str(row.get("from") or "").lower()
    return "assistant" if frm in ("self", "me") else "user"


def count_conversation_turns(messages: list[dict[str, Any]]) -> int:
    """统计对话轮数（同角色连续消息合并为一轮）。"""
    sorted_msgs = sort_messages_chronologically(messages)
    if not sorted_msgs:
        return 0
    turns = 1
    for i in range(1, len(sorted_msgs)):
        if message_row_role(sorted_msgs[i]) != message_row_role(sorted_msgs[i - 1]):
            turns += 1
    return turns


def trim_messages_to_turns(messages: list[dict[str, Any]], max_turns: int) -> list[dict[str, Any]]:
    """保留最近 max_turns 轮对话对应的原始消息。"""
    sorted_msgs = sort_messages_chronologically(messages)
    if not sorted_msgs or max_turns <= 0:
        return _strip_internal_fields(sorted_msgs)
    turn_starts = [0]
    for i in range(1, len(sorted_msgs)):
        if message_row_role(sorted_msgs[i]) != message_row_role(sorted_msgs[i - 1]):
            turn_starts.append(i)
    if len(turn_starts) <= max_turns:
        return _strip_internal_fields(sorted_msgs)
    start_idx = turn_starts[len(turn_starts) - max_turns]
    return _strip_internal_fields(sorted_msgs[start_idx:])


def turns_scroll_complete_key(max_turns: int) -> str:
    return f"turns:{max_turns}"


def history_limit_cache_key(max_turns: int | None, since: str) -> str:
    return f"limit:{max_turns or 0}+{since}"


def history_cache_fetch_complete(
    messages: list[dict[str, Any]],
    *,
    since: str,
    max_turns: int | None,
    history_exhausted: bool = False,
) -> bool:
    """历史是否已拉全：双阈值任一满足，或短对话已滚到尽头无更多消息。"""
    if history_fetch_limit_reached(messages, since=since, max_turns=max_turns):
        return True
    return history_exhausted


def history_fetch_limit_reached(
    messages: list[dict[str, Any]],
    *,
    since: str,
    max_turns: int | None,
) -> bool:
    """30 轮 / since 时间范围，任一达到即停止继续上滚。"""
    if max_turns is not None and count_conversation_turns(messages) >= max_turns:
        return True
    if since and since != "all" and reached_since_cutoff(messages, since):
        return True
    return False


def apply_history_limits(
    messages: list[dict[str, Any]],
    *,
    since: str = "2days",
    max_turns: int | None = 30,
) -> list[dict[str, Any]]:
    """按采集停止条件输出历史：先触达轮数或时间范围者优先。"""
    ordered = assign_message_sequence(messages, prefer_collection_order=True)
    turns = count_conversation_turns(ordered)
    since_limited = bool(since and since != "all")
    since_reached = reached_since_cutoff(ordered, since) if since_limited else False
    turns_reached = max_turns is not None and turns >= max_turns

    if turns_reached and not (since_limited and since_reached):
        out = trim_messages_to_turns(ordered, max_turns)  # type: ignore[arg-type]
    elif since_limited and since_reached and not turns_reached:
        out = filter_messages_by_since(ordered, since, include_unknown_time=True)
    else:
        out = ordered
        if since_limited:
            out = filter_messages_by_since(out, since, include_unknown_time=True)
        if max_turns is not None:
            out = trim_messages_to_turns(out, max_turns)
    return _strip_internal_fields(out)


def serialize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in messages:
        item = {k: v for k, v in row.items() if k != "timestamp"}
        out.append(item)
    return out


def _wheel_up(clicks: int, *, x: int, y: int) -> None:
    """逐 notch 滚轮；微信/Qt 会截断单次超大 delta，导致幅度很小。"""
    import pyautogui

    if clicks <= 0:
        return
    pyautogui.moveTo(x, y, duration=0)
    batch = 0
    for _ in range(clicks):
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, WHEEL_DELTA, 0)
        batch += 1
        if batch >= WHEEL_NOTCH_BATCH:
            time.sleep(SCROLL_BATCH_DELAY)
            batch = 0
    time.sleep(0.008)


def _wheel_down(clicks: int, *, x: int, y: int) -> None:
    import pyautogui

    if clicks <= 0:
        return
    pyautogui.moveTo(x, y, duration=0)
    for i in range(clicks):
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -WHEEL_DELTA, 0)
        if (i + 1) % WHEEL_NOTCH_BATCH == 0:
            time.sleep(SCROLL_BATCH_DELAY)
    time.sleep(0.008)


def _wheel_down_fast(clicks: int, *, x: int, y: int) -> None:
    """回底专用：大幅度快速向下滑，最小等待。"""
    import pyautogui

    if clicks <= 0:
        return
    pyautogui.moveTo(x, y, duration=0)
    for i in range(clicks):
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -WHEEL_DELTA, 0)
        if RESTORE_WHEEL_DELAY > 0 and (i + 1) % RESTORE_WHEEL_BATCH == 0:
            time.sleep(RESTORE_WHEEL_DELAY)


def _chat_safe_points(hwnd: int) -> list[tuple[int, int]]:
    from wechat_layout import chat_scroll_points, get_window_layout

    return chat_scroll_points(get_window_layout(hwnd))


def _reset_scroll_session(hwnd: int) -> None:
    global _scroll_point_index, _scroll_points, _scroll_focused, _chat_focus
    _scroll_points = _chat_safe_points(hwnd)
    _scroll_point_index = 0
    _scroll_focused = False
    _chat_focus = _scroll_points[0] if _scroll_points else None


def _focus_scroll_point(index: int, *, click: bool = True) -> tuple[int, int]:
    global _scroll_point_index, _chat_focus, _scroll_focused
    import pyautogui

    from wechat_capture import get_wechat_hwnd

    if not _scroll_points:
        _reset_scroll_session(get_wechat_hwnd())
    if not _scroll_points:
        return 0, 0

    _scroll_point_index = index % len(_scroll_points)
    x, y = _scroll_points[_scroll_point_index]
    pyautogui.moveTo(x, y, duration=0)
    if click:
        pyautogui.click(x, y)
        time.sleep(FOCUS_SETTLE_SEC)
        _scroll_focused = True
    _chat_focus = (x, y)
    return x, y


def _rotate_scroll_point() -> tuple[int, int]:
    return _focus_scroll_point(_scroll_point_index + 1, click=True)


def _visible_dedupe_keys(wx) -> set[tuple]:
    try:
        batch = wx.GetAllMessage()
    except Exception:
        return set()
    return {_msg_dedupe_key(m) for m in batch}


def _probe_scroll_effective(wx) -> bool:
    if _chat_focus is None:
        return False
    x, y = _chat_focus
    before = _visible_dedupe_keys(wx)
    _wheel_up(PROBE_SCROLL_CLICKS, x=x, y=y)
    time.sleep(0.015)
    after = _visible_dedupe_keys(wx)
    changed = before != after
    # 探测性上滚后还原，避免下一轮与当前视口大量重叠
    _wheel_down(PROBE_SCROLL_CLICKS, x=x, y=y)
    time.sleep(0.01)
    return changed


def _recover_scroll_focus(wx) -> None:
    _rotate_scroll_point()
    scroll_chat_to_bottom(refocus=False)
    time.sleep(0.012)


def focus_chat_area(*, restore: bool = True) -> tuple[int, int]:
    global _scroll_focused
    from wechat_capture import get_wechat_hwnd
    from wechat_layout import ensure_wechat_ready, invalidate_layout_cache

    hwnd = get_wechat_hwnd()
    if restore:
        ensure_wechat_ready(hwnd)
        invalidate_layout_cache()
        _scroll_focused = False
    _reset_scroll_session(hwnd)
    return _focus_scroll_point(0, click=False)


def _prepare_scroll_focus(*, restore: bool = False) -> tuple[int, int]:
    """首轮点击滚动条定焦点；后续使用当前点击点。"""
    global _chat_focus

    if restore or _chat_focus is None:
        focus_chat_area(restore=restore)
        return _focus_scroll_point(_scroll_point_index, click=True)

    from wechat_capture import get_wechat_hwnd
    from wechat_layout import ensure_wechat_ready

    ensure_wechat_ready(get_wechat_hwnd())
    _scroll_points[:] = _chat_safe_points(get_wechat_hwnd())
    if _scroll_points:
        _chat_focus = _scroll_points[_scroll_point_index % len(_scroll_points)]
    return _focus_scroll_point(_scroll_point_index, click=False)


def _click_chat_safe() -> tuple[int, int]:
    """点击聊天区边界以获取焦点，避免点到图片/视频。"""
    return _prepare_scroll_focus(restore=False)


def _focus_for_chat_scroll(hwnd: int, *, fast: bool = False) -> tuple[int, int]:
    """先点聊天消息区正中定焦，再移到聊天区滚动条；避免滚到左侧会话列表。"""
    global _chat_focus, _scroll_focused, _scroll_point_index

    import pyautogui

    from wechat_layout import chat_message_focus_point, chat_scroll_points, get_window_layout

    layout = get_window_layout(hwnd)
    fx, fy = chat_message_focus_point(layout)
    pyautogui.moveTo(fx, fy, duration=0)
    pyautogui.click(fx, fy)
    time.sleep(RESTORE_FOCUS_SETTLE_SEC if fast else FOCUS_SETTLE_SEC)

    _scroll_point_index = 0
    sx, sy = chat_scroll_points(layout)[0]
    pyautogui.moveTo(sx, sy, duration=0)
    _chat_focus = (sx, sy)
    _scroll_focused = True
    return sx, sy


def scroll_chat_to_bottom(*, refocus: bool = False, wx=None) -> None:
    """先回到聊天底部（最新消息），避免停在上次滚动位置。"""
    restore_chat_view_to_latest(refocus=refocus)


def restore_chat_view_to_latest(wx=None, *, refocus: bool = False) -> None:
    """历史拉取结束后在聊天消息区大幅度快速滑到底部（不探测消息）。"""
    from wechat_capture import get_wechat_hwnd
    from wechat_layout import ensure_wechat_ready, resolve_restore_down_clicks

    hwnd = get_wechat_hwnd()
    try:
        ensure_wechat_ready(hwnd)
    except Exception:
        pass

    x, y = _focus_for_chat_scroll(hwnd, fast=True)
    if x == 0 and y == 0:
        return

    burst = resolve_restore_down_clicks(hwnd)
    for _ in range(RESTORE_DOWN_ROUNDS):
        _wheel_down_fast(burst, x=x, y=y)


def scroll_chat_up(
    wx,
    *,
    steps: int = 3,
    scroll_clicks: int = 45,
    pause: float = 0.0,
    page_up_times: int = 6,
    refocus: bool = False,
) -> None:
    """向上滚动（首轮定焦点，后续零等待直接滚）。"""
    import pyautogui

    x, y = _prepare_scroll_focus(restore=refocus)
    if not refocus and not _scroll_focused:
        x, y = _focus_scroll_point(_scroll_point_index, click=True)

    per_step = max(4, scroll_clicks // max(1, steps))

    for _ in range(max(1, steps)):
        _wheel_up(per_step, x=x, y=y)
        if pause > 0:
            time.sleep(pause)

    for _ in range(page_up_times):
        pyautogui.moveTo(x, y, duration=0)
        pyautogui.press("pageup")
        if pause > 0:
            time.sleep(pause)


def collect_raw_messages(
    wx,
    *,
    since: str = "all",
    scroll_mode: ScrollMode = "fast",
    max_scroll_rounds: int | None = None,
    scroll_steps: int | None = None,
    scroll_clicks: int | None = None,
    page_up_times: int | None = None,
    max_turns: int | None = None,
) -> tuple[list, bool]:
    preset = scroll_preset(since, mode=scroll_mode)
    max_scroll_rounds = int(max_scroll_rounds if max_scroll_rounds is not None else preset["max_scroll_rounds"])
    scroll_steps = int(scroll_steps if scroll_steps is not None else preset["scroll_steps"])
    scroll_clicks = int(scroll_clicks if scroll_clicks is not None else preset["scroll_clicks"])
    page_up_times = int(page_up_times if page_up_times is not None else preset["page_up_times"])
    pause = float(preset["pause"])
    round_pause = float(preset["round_pause"])
    stagnant_limit = int(preset["stagnant_limit"])
    enough_messages = int(preset["enough_messages"])

    from wechat_capture import get_wechat_hwnd
    from wechat_layout import resolve_scroll_clicks

    hwnd = get_wechat_hwnd()
    scroll_clicks = resolve_scroll_clicks(scroll_clicks, hwnd)

    cutoff = since_cutoff(since)
    merged: list = []
    seen: set[tuple] = set()
    prev_total = 0
    stagnant = 0
    history_exhausted = False

    focus_chat_area(restore=True)
    scroll_chat_to_bottom()
    time.sleep(0.012)

    try:
        for round_idx in range(max_scroll_rounds + 1):
            if round_idx > 0:
                scroll_chat_up(
                    wx,
                    steps=scroll_steps,
                    scroll_clicks=scroll_clicks,
                    pause=pause,
                    page_up_times=page_up_times,
                )
                if round_pause > 0:
                    time.sleep(round_pause)

            try:
                batch = wx.GetAllMessage()
            except Exception:
                break

            new_msgs: list = []
            for msg in batch:
                key = _msg_dedupe_key(msg)
                if key in seen:
                    continue
                seen.add(key)
                new_msgs.append(msg)

            if round_idx == 0:
                merged.extend(new_msgs)
            elif new_msgs:
                # 向上滚屏：新可见区在更早一侧，整体应 prepend 到已有列表前
                merged = new_msgs + merged

            if len(merged) == prev_total:
                stagnant += 1
                if stagnant == 1 and not _probe_scroll_effective(wx):
                    _rotate_scroll_point()
                elif stagnant >= stagnant_limit:
                    if _scroll_point_index < len(_scroll_points) - 1:
                        _recover_scroll_focus(wx)
                        stagnant = 0
                    else:
                        history_exhausted = True
                        break
            else:
                stagnant = 0
            prev_total = len(merged)

            normalized = normalize_messages(merged)

            if history_fetch_limit_reached(normalized, since=since, max_turns=max_turns):
                break

            if max_turns is None:
                if reached_since_cutoff(normalized, since):
                    break

                filtered_count = len(filter_messages_by_since(normalized, since, include_unknown_time=True))
                if enough_messages and filtered_count >= enough_messages:
                    if count_missing_timestamps(normalized, since) == 0 and reached_since_cutoff(normalized, since):
                        break

                if cutoff is None:
                    if stagnant >= stagnant_limit:
                        history_exhausted = True
                        break
                    continue

            if stagnant >= stagnant_limit:
                history_exhausted = True
                break

        return merged, history_exhausted
    finally:
        restore_chat_view_to_latest(wx)


def supplement_raw_messages(
    wx,
    merged: list,
    *,
    since: str,
    scroll_mode: ScrollMode = "fast",
    max_rounds: int = 10,
    max_turns: int | None = None,
) -> list:
    """缺口/未达边界时用小步补滚。"""
    preset = scroll_preset(since, mode=scroll_mode)
    from wechat_capture import get_wechat_hwnd
    from wechat_layout import resolve_scroll_clicks

    hwnd = get_wechat_hwnd()
    base_clicks = max(12, int(preset["scroll_clicks"]) // 2)
    scroll_clicks = max(12, resolve_scroll_clicks(base_clicks, hwnd) // 2)
    round_pause = float(preset["round_pause"])
    stagnant_limit = 2

    seen: set[tuple] = {_msg_dedupe_key(m) for m in merged}
    prev_total = len(merged)
    stagnant = 0

    focus_chat_area(restore=True)
    scroll_chat_to_bottom()

    try:
        for round_idx in range(max_rounds + 1):
            if round_idx > 0:
                scroll_chat_up(wx, scroll_clicks=scroll_clicks, refocus=False)
                if round_pause > 0:
                    time.sleep(round_pause)

            try:
                batch = wx.GetAllMessage()
            except Exception:
                break

            new_msgs: list = []
            for msg in batch:
                key = _msg_dedupe_key(msg)
                if key in seen:
                    continue
                seen.add(key)
                new_msgs.append(msg)

            if new_msgs:
                merged = new_msgs + merged
            if len(merged) == prev_total:
                stagnant += 1
                if stagnant == 1 and not _probe_scroll_effective(wx):
                    _rotate_scroll_point()
            else:
                stagnant = 0
            prev_total = len(merged)

            normalized = normalize_messages(merged)
            if history_fetch_limit_reached(normalized, since=since, max_turns=max_turns):
                break
            if max_turns is None:
                if reached_since_cutoff(normalized, since):
                    break
                if not history_fetch_incomplete(normalized, since) and not detect_suspicious_time_gaps(normalized, since):
                    break
            if stagnant >= stagnant_limit:
                break

        return merged
    finally:
        restore_chat_view_to_latest(wx)


TIMESTAMP_RESOLVE_ROUNDS: dict[ScrollMode, int] = {"fast": 5, "full": 15}


def _absorb_raw_batch(merged: list, batch: list, seen: set[tuple]) -> list:
    new_msgs: list = []
    for msg in batch:
        key = _msg_dedupe_key(msg)
        if key in seen:
            continue
        seen.add(key)
        new_msgs.append(msg)
    if not merged:
        return new_msgs
    if new_msgs:
        return new_msgs + merged
    return merged


def resolve_timestamps_by_scrolling(
    wx,
    cache: list[dict[str, Any]],
    *,
    since: str,
    scroll_mode: ScrollMode = "fast",
) -> list[dict[str, Any]]:
    """
    对缺 timestamp 的消息向上滚动，直到加载到时间分隔条并回填。
    先滚到底部再向上翻，尽量覆盖最新和较早的无时间消息。
    """
    if count_missing_timestamps(cache, since) == 0:
        return cache

    preset = scroll_preset(since, mode=scroll_mode)
    max_rounds = TIMESTAMP_RESOLVE_ROUNDS.get(scroll_mode, 8)
    scroll_steps = int(preset["scroll_steps"])
    scroll_clicks = int(preset["scroll_clicks"])
    page_up_times = int(preset["page_up_times"])
    pause = float(preset["pause"])
    round_pause = float(preset["round_pause"])

    focus_chat_area(restore=True)
    scroll_chat_to_bottom()

    merged_raw: list = []
    seen: set[tuple] = set()

    try:
        merged_raw = _absorb_raw_batch(merged_raw, wx.GetAllMessage(), seen)
    except Exception:
        pass

    cache = enrich_timestamps_from_normalized(cache, normalize_messages(merged_raw))
    if count_missing_timestamps(cache, since) == 0:
        return cache

    stagnant = 0
    prev_missing = count_missing_timestamps(cache, since)

    try:
        for _ in range(max_rounds):
            scroll_chat_up(
                wx,
                steps=scroll_steps,
                scroll_clicks=scroll_clicks,
                pause=pause,
                page_up_times=page_up_times,
            )
            if round_pause > 0:
                time.sleep(round_pause)

            try:
                merged_raw = _absorb_raw_batch(merged_raw, wx.GetAllMessage(), seen)
            except Exception:
                break

            cache = enrich_timestamps_from_normalized(cache, normalize_messages(merged_raw))
            missing = count_missing_timestamps(cache, since)
            if missing == 0:
                break
            if missing >= prev_missing:
                stagnant += 1
            else:
                stagnant = 0
            prev_missing = missing
            if stagnant >= 2:
                break

        return cache
    finally:
        restore_chat_view_to_latest(wx)


def try_load_more(wx, *, times: int = 3) -> int:
    if not hasattr(wx, "LoadMoreCache"):
        return 0
    loaded = 0
    for _ in range(times):
        try:
            wx.LoadMoreCache(load_times=1)
            loaded += 1
        except Exception:
            break
    return loaded


def fetch_messages_for_since(
    wx,
    *,
    since: str = "today",
    scroll_mode: ScrollMode = "fast",
    max_scroll_rounds: int | None = None,
    scroll_steps: int | None = None,
    scroll_clicks: int | None = None,
    page_up_times: int | None = None,
) -> list[dict[str, Any]]:
    if since not in SINCE_CHOICES:
        raise ValueError(f"since 必须是 {', '.join(SINCE_CHOICES)} 之一")

    if scroll_mode == "full":
        try_load_more(wx, times=2)

    raw, _history_exhausted = collect_raw_messages(
        wx,
        since=since,
        scroll_mode=scroll_mode,
        max_scroll_rounds=max_scroll_rounds,
        scroll_steps=scroll_steps,
        scroll_clicks=scroll_clicks,
        page_up_times=page_up_times,
    )
    normalized = normalize_messages(raw)
    for i, row in enumerate(normalized):
        row["_seq"] = i
    filtered = filter_messages_by_since(normalized, since, include_unknown_time=True)
    return _strip_internal_fields(sort_messages_chronologically(filtered))
