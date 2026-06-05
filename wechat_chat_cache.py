"""
按联系人持久化聊天记录，命中缓存时跳过滚动加载。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from wechat_history import (
    SINCE_CHOICES,
    ScrollMode,
    apply_history_limits,
    collect_raw_messages,
    content_row_key,
    count_conversation_turns,
    count_missing_timestamps,
    detect_suspicious_time_gaps,
    history_fetch_incomplete,
    history_fetch_limit_reached,
    history_cache_fetch_complete,
    history_limit_cache_key,
    normalize_messages,
    parse_message_datetime,
    reached_since_cutoff,
    renumber_messages_in_order,
    resolve_order_without_scrolling,
    resolve_timestamps_by_scrolling,
    scroll_chat_to_bottom,
    supplement_raw_messages,
    try_load_more,
    turns_scroll_complete_key,
)

from client.paths import CHAT_HISTORY_DIR as CACHE_DIR


def _row_identity_key(row: dict[str, Any]) -> tuple:
    """匹配/去重键：不含时间，便于上下文锚点对齐。"""
    return content_row_key(row)


def _cache_path(chat_name: str) -> Path:
    safe = re.sub(r'[<>:"/\\|?*]', "_", chat_name.strip())[:100] or "unknown"
    return CACHE_DIR / f"{safe}.json"


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in row.items() if k != "_seq"}
    if "_seq" in row:
        out["seq"] = int(row["_seq"])
    ts = out.get("timestamp")
    if isinstance(ts, datetime):
        out["timestamp"] = ts.strftime("%Y-%m-%d %H:%M:%S")
    return out


def _deserialize_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    ts = item.get("timestamp")
    if isinstance(ts, str):
        item["timestamp"] = parse_message_datetime(ts)
    if "seq" in item:
        item["_seq"] = int(item["seq"])
    return item


def load_chat_cache(chat_name: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = _cache_path(chat_name)
    if not path.is_file():
        return [], {"scroll_complete": {}}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], {"scroll_complete": {}}

    messages = [_deserialize_row(m) for m in data.get("messages", [])]
    meta = {
        "scroll_complete": dict(data.get("scroll_complete", {})),
        "updated_at": data.get("updated_at"),
    }
    return messages, meta


def save_chat_cache(
    chat_name: str,
    messages: list[dict[str, Any]],
    *,
    meta: dict[str, Any] | None = None,
) -> None:
    path = _cache_path(chat_name)
    path.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "chat_name": chat_name,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "scroll_complete": (meta or {}).get("scroll_complete", {}),
        "messages": [_serialize_row(m) for m in messages],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _longest_suffix_prefix_overlap(existing_keys: list[tuple], incoming_keys: list[tuple]) -> int:
    max_k = min(len(existing_keys), len(incoming_keys))
    for k in range(max_k, 0, -1):
        if existing_keys[-k:] == incoming_keys[:k]:
            return k
    return 0


def _longest_prefix_suffix_overlap(existing_keys: list[tuple], incoming_keys: list[tuple]) -> int:
    max_k = min(len(existing_keys), len(incoming_keys))
    for k in range(max_k, 0, -1):
        if existing_keys[:k] == incoming_keys[-k:]:
            return k
    return 0


def merge_message_history(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    合并聊天记录，保持「旧→新、末尾最新」。

    合并后按列表顺序重编号，不再按 _seq 字段重排（避免可见区 seq 从 0 起导致乱序）。
    """
    if not incoming:
        return renumber_messages_in_order(existing)
    if not existing:
        return renumber_messages_in_order(incoming)

    base = [dict(r) for r in existing]
    incoming_rows = [dict(r) for r in incoming]
    exist_keys = [_row_identity_key(r) for r in base]
    incoming_keys = [_row_identity_key(r) for r in incoming_rows]
    exist_set = set(exist_keys)

    overlap_tail = _longest_suffix_prefix_overlap(exist_keys, incoming_keys)
    if overlap_tail > 0:
        tail_new = [
            dict(r)
            for r in incoming_rows[overlap_tail:]
            if _row_identity_key(r) not in exist_set
        ]
        if tail_new:
            return renumber_messages_in_order(base + tail_new)
        return renumber_messages_in_order(base)

    # 尾对齐失败：按 incoming 顺序找 base 中最靠后的公共消息作为锚点
    incoming_index: dict[tuple, int] = {}
    for i, key in enumerate(incoming_keys):
        incoming_index[key] = i
    best_base_idx = -1
    best_incoming_idx = -1
    for j, key in enumerate(exist_keys):
        i = incoming_index.get(key)
        if i is None:
            continue
        if j > best_base_idx or (j == best_base_idx and i > best_incoming_idx):
            best_base_idx = j
            best_incoming_idx = i
    if best_base_idx >= 0:
        head = base[: best_base_idx + 1]
        head_keys = {_row_identity_key(r) for r in head}
        tail_new = [
            dict(r)
            for r in incoming_rows[best_incoming_idx + 1 :]
            if _row_identity_key(r) not in head_keys
        ]
        if tail_new:
            return renumber_messages_in_order(head + tail_new)
        return renumber_messages_in_order(base)

    overlap_head = _longest_prefix_suffix_overlap(exist_keys, incoming_keys)
    if overlap_head > 0:
        head_new = [
            dict(r)
            for r in incoming_rows[:-overlap_head]
            if _row_identity_key(r) not in exist_set
        ]
        if head_new:
            return renumber_messages_in_order(head_new + base)

    tail_new = [dict(r) for r in incoming_rows if _row_identity_key(r) not in exist_set]
    if tail_new:
        return renumber_messages_in_order(base + tail_new)
    return renumber_messages_in_order(base)


def _prepare_visible(raw_msgs: list) -> list[dict[str, Any]]:
    """可见区消息已是时间顺序，不在此处写 _seq（避免与缓存序号冲突）。"""
    return normalize_messages(raw_msgs)


def merge_visible_from_chat(
    wx,
    cache: list[dict[str, Any]],
    *,
    since: str,
    scroll_mode: ScrollMode,
    max_turns: int | None,
) -> list[dict[str, Any]]:
    """读取会话底部可见消息并合并进缓存（去重由 merge_message_history 处理）。"""
    try:
        raw_visible = _read_visible_at_bottom(wx)
    except Exception:
        raw_visible = []
    visible = _prepare_visible(raw_visible)
    if not visible:
        return renumber_messages_in_order(cache)
    cache = merge_message_history(cache, visible)
    return _ensure_timestamps(
        wx, cache, since=since, scroll_mode=scroll_mode, max_turns=max_turns, reference=visible
    )


def visible_in_cache(visible: list[dict[str, Any]], cache: list[dict[str, Any]]) -> bool:
    if not visible:
        return bool(cache)
    cache_keys = {_row_identity_key(r) for r in cache}
    return all(_row_identity_key(r) in cache_keys for r in visible)


def cache_covers_history(
    cache: list[dict[str, Any]],
    since: str,
    max_turns: int | None,
    *,
    meta: dict[str, Any] | None = None,
) -> bool:
    """轮数、时间范围已满足，或短对话已滚到尽头（scroll_complete 标记）即视为缓存足够。"""
    key = history_limit_cache_key(max_turns, since)
    if (meta or {}).get("scroll_complete", {}).get(key):
        return True
    turns_ok = max_turns is None or count_conversation_turns(cache) >= max_turns
    since_ok = not since or since == "all" or (
        count_missing_timestamps(cache, since) == 0 and reached_since_cutoff(cache, since)
    )
    return turns_ok or since_ok


def cache_covers_since(
    cache: list[dict[str, Any]],
    since: str,
    *,
    meta: dict[str, Any] | None = None,
) -> bool:
    if count_missing_timestamps(cache, since) > 0:
        return False
    if since == "all":
        return bool((meta or {}).get("scroll_complete", {}).get("all"))
    if (meta or {}).get("scroll_complete", {}).get(since):
        return reached_since_cutoff(cache, since)
    return False


def cache_covers_turns(
    cache: list[dict[str, Any]],
    max_turns: int,
    *,
    meta: dict[str, Any] | None = None,
) -> bool:
    key = turns_scroll_complete_key(max_turns)
    if (meta or {}).get("scroll_complete", {}).get(key):
        return True
    return count_conversation_turns(cache) >= max_turns


def _ensure_timestamps(
    wx,
    cache: list[dict[str, Any]],
    *,
    since: str,
    scroll_mode: ScrollMode,
    max_turns: int | None = None,
    reference: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    cache = resolve_order_without_scrolling(cache, reference)

    if max_turns is not None:
        return cache

    if count_missing_timestamps(cache, since) == 0:
        return cache

    return resolve_timestamps_by_scrolling(wx, cache, since=since, scroll_mode=scroll_mode)


def _finalize(
    messages: list[dict[str, Any]],
    since: str,
    *,
    max_turns: int | None = None,
) -> list[dict[str, Any]]:
    return apply_history_limits(messages, since=since, max_turns=max_turns)


def _mark_scroll_complete(
    cache: list[dict[str, Any]],
    meta: dict[str, Any],
    *,
    since: str,
    max_turns: int | None,
    history_exhausted: bool = False,
) -> dict[str, Any]:
    scroll_complete = dict(meta.get("scroll_complete", {}))
    key = history_limit_cache_key(max_turns, since)
    if history_cache_fetch_complete(
        cache, since=since, max_turns=max_turns, history_exhausted=history_exhausted
    ):
        scroll_complete[key] = True
    if max_turns is not None and count_conversation_turns(cache) >= max_turns:
        scroll_complete[turns_scroll_complete_key(max_turns)] = True
    if since and since != "all" and reached_since_cutoff(cache, since):
        scroll_complete[since] = True
    return {"scroll_complete": scroll_complete}


def _read_visible_at_bottom(wx) -> list:
    scroll_chat_to_bottom()
    time.sleep(0.05)
    return wx.GetAllMessage()


def fetch_cached_messages(
    wx,
    chat_name: str,
    *,
    since: str = "2days",
    scroll_mode: ScrollMode = "fast",
    use_cache: bool = True,
    max_scroll_rounds: int | None = None,
    max_turns: int | None = None,
) -> list[dict[str, Any]]:
    if since not in SINCE_CHOICES:
        raise ValueError(f"since 必须是 {', '.join(SINCE_CHOICES)} 之一")
    if max_turns is not None and max_turns < 1:
        raise ValueError("max_turns 必须 >= 1")

    cache, meta = load_chat_cache(chat_name) if use_cache else ([], {"scroll_complete": {}})

    def _cache_ready() -> bool:
        if max_turns is not None:
            return cache_covers_history(cache, since, max_turns, meta=meta)
        return cache_covers_since(cache, since, meta=meta)

    # 缓存已够：滚到底读取可见区，合并新消息并写回 json
    if use_cache and _cache_ready():
        cache = merge_visible_from_chat(
            wx, cache, since=since, scroll_mode=scroll_mode, max_turns=max_turns
        )
        save_chat_cache(chat_name, cache, meta=meta)
        return _finalize(cache, since, max_turns=max_turns)

    # 冷启动：跳过「先滚到底读可见区」，直接 collect_raw_messages（内部会滚到底→上翻→回底）
    if scroll_mode == "full":
        try_load_more(wx, times=2)

    raw_scrolled, history_exhausted = collect_raw_messages(
        wx,
        since=since,
        scroll_mode=scroll_mode,
        max_scroll_rounds=max_scroll_rounds,
        max_turns=max_turns,
    )
    scrolled = _prepare_visible(raw_scrolled)
    cache = merge_message_history(cache, scrolled)
    cache = _ensure_timestamps(
        wx, cache, since=since, scroll_mode=scroll_mode, max_turns=max_turns, reference=scrolled
    )

    need_supplement = max_turns is None and (
        history_fetch_incomplete(cache, since) or detect_suspicious_time_gaps(cache, since)
    )
    if need_supplement:
        raw_extra = supplement_raw_messages(
            wx,
            raw_scrolled,
            since=since,
            scroll_mode=scroll_mode,
            max_turns=max_turns,
        )
        extra = _prepare_visible(raw_extra)
        cache = merge_message_history(cache, extra)
        cache = _ensure_timestamps(
            wx, cache, since=since, scroll_mode=scroll_mode, max_turns=max_turns, reference=extra
        )

    cache = renumber_messages_in_order(cache)
    meta = _mark_scroll_complete(
        cache,
        meta,
        since=since,
        max_turns=max_turns,
        history_exhausted=history_exhausted,
    )
    if use_cache:
        save_chat_cache(chat_name, cache, meta=meta)

    return _finalize(cache, since, max_turns=max_turns)
