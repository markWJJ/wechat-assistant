"""
微信 4.x 命令行（wxauto4）。

用法:
    py wechat_cli.py unreplied
    py wechat_cli.py unreplied --reply "收到"
    py wechat_cli.py unread
    py wechat_cli.py unread --history --since today
    py wechat_cli.py unread --to 张三 --since 2days --history
    py wechat_cli.py assist
    py wechat_cli.py assist --interval 5 --since today
"""

from __future__ import annotations

import argparse
import json
import sys
import time


def _parse_skip_names(args) -> frozenset[str]:
    from wechat_unreplied import DEFAULT_SKIP_NAMES

    skip = DEFAULT_SKIP_NAMES
    if getattr(args, "skip", None):
        skip = skip | {s.strip() for s in args.skip.split(",") if s.strip()}
    if getattr(args, "include_file_helper", False):
        skip = frozenset(n for n in skip if n != "文件传输助手")
    return skip


def _print_chat_history(item, *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(item.to_dict(), ensure_ascii=False, indent=2))
        return

    unread = f" 未读{item.new_count}" if item.new_count else ""
    print(f"\n=== {item.name} ({item.chat_type}){unread} ===")
    print(f"时间范围: {item.since}  共 {item.message_count} 条")
    if item.preview:
        print(f"列表预览: {item.preview}")
    for row in item.messages:
        sender = row.get("sender") or row.get("from") or "?"
        t = row.get("time") or ""
        content = row.get("content") or ""
        print(f"[{t}] {sender}: {content}")


def cmd_unread(args: argparse.Namespace) -> int:
    from wechat_history import SINCE_CHOICES
    from wechat_unreplied import (
        connect_wxauto4,
        fetch_chat_history,
        list_unread_sessions,
        list_unread_with_history,
    )

    if args.since not in SINCE_CHOICES:
        print(f"错误: --since 必须是 {', '.join(SINCE_CHOICES)}", file=sys.stderr)
        return 1

    skip = _parse_skip_names(args)
    wx = connect_wxauto4(restore=not args.no_restore)

    chat_type = args.type
    if args.personal_only:
        chat_type = "friend"

    if args.to:
        item = fetch_chat_history(
            wx,
            args.to,
            since=args.since,
            chat_wait=args.wait,
            load_more=args.load_more,
        )
        _print_chat_history(item, json_output=args.json)
        return 0 if item.message_count else 1

    if args.history:
        items = list_unread_with_history(
            wx,
            since=args.since,
            skip_names=skip,
            chat_type=chat_type,
            personal_only=args.personal_only,
            max_results=args.max_results,
            chat_wait=args.wait,
            load_more=args.load_more,
        )
        if not items:
            print(f"没有找到未读会话，或 {args.since} 范围内无消息。")
            return 1
        if args.json:
            print(json.dumps([i.to_dict() for i in items], ensure_ascii=False, indent=2))
        else:
            for item in items:
                _print_chat_history(item)
        return 0

    sessions = list_unread_sessions(wx, skip_names=skip)
    if args.personal_only or chat_type != "all":
        filtered = []
        for brief in sessions:
            wx.ChatWith(brief.name)
            if args.wait > 0:
                time.sleep(args.wait)
            try:
                info = wx.ChatInfo() or {}
            except Exception:
                continue
            ctype = info.get("chat_type") or "unknown"
            if args.personal_only and ctype != "friend":
                continue
            if chat_type == "friend" and ctype != "friend":
                continue
            if chat_type == "group" and ctype != "group":
                continue
            brief.chat_type = ctype
            brief.name = info.get("chat_name") or brief.name
            filtered.append(brief)
        sessions = filtered

    if not sessions:
        print("当前没有未读会话。")
        return 1

    if args.json:
        print(json.dumps([s.to_dict() for s in sessions], ensure_ascii=False, indent=2))
    else:
        print(f"未读会话 {len(sessions)} 个（加 --history --since {args.since} 拉取聊天记录）:\n")
        for i, s in enumerate(sessions, 1):
            unread = f" [{s.new_count}条未读]" if s.new_count else " [有新消息]"
            preview = f" — {s.preview}" if s.preview else ""
            print(f"{i}. {s.name}{unread}{preview}")
    return 0


def cmd_unreplied(args: argparse.Namespace) -> int:
    from wechat_unreplied import (
        connect_wxauto4,
        fetch_chat_history,
        find_latest_unreplied_personal,
        list_unreplied_personal,
    )

    skip = _parse_skip_names(args)
    wx = connect_wxauto4(restore=not args.no_restore)

    if args.list:
        items = list_unreplied_personal(
            wx,
            skip_names=skip,
            scan_limit=args.scan_limit,
            max_results=args.max_results,
            only_unread=args.only_unread,
            chat_wait=args.wait,
        )
        if args.json:
            print(json.dumps([i.to_dict() for i in items], ensure_ascii=False, indent=2))
        elif not items:
            print("没有找到待回复的个人私聊。")
        else:
            for i, item in enumerate(items, 1):
                unread = f" 未读{item.new_count}" if item.new_count else ""
                print(f"{i}. {item.name}{unread}")
                print(f"   最后消息: {item.last_message}")
        return 0 if items else 1

    item = find_latest_unreplied_personal(
        wx,
        skip_names=skip,
        scan_limit=args.scan_limit,
        only_unread=args.only_unread,
        chat_wait=args.wait,
    )
    if not item:
        print("没有找到待回复的个人私聊。")
        return 1

    if args.history:
        hist = fetch_chat_history(
            wx,
            item.name,
            since=args.since,
            chat_wait=args.wait,
            load_more=args.load_more,
        )
        if args.json:
            data = item.to_dict()
            data["since"] = hist.since
            data["message_count"] = hist.message_count
            data["messages"] = hist.to_dict()["messages"]
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            unread = f"（未读 {item.new_count}）" if item.new_count else ""
            print(f"联系人: {item.name}{unread}")
            if item.last_sender:
                print(f"发送者: {item.last_sender}")
            print(f"最后消息: {item.last_message}")
            _print_chat_history(hist)
    elif args.json:
        print(json.dumps(item.to_dict(), ensure_ascii=False, indent=2))
    else:
        unread = f"（未读 {item.new_count}）" if item.new_count else ""
        print(f"联系人: {item.name}{unread}")
        if item.last_sender:
            print(f"发送者: {item.last_sender}")
        print(f"最后消息: {item.last_message}")
        if item.preview and item.preview != item.last_message:
            print(f"列表预览: {item.preview}")

    if args.reply:
        wx.ChatWith(item.name)
        if args.wait > 0:
            time.sleep(args.wait)
        resp = wx.SendMsg(args.reply)
        if hasattr(resp, "is_success") and not resp.is_success():
            print(f"回复失败: {resp}", file=sys.stderr)
            return 1
        print(f"[OK] 已回复 {item.name}: {args.reply!r}")

    return 0


def cmd_calibrate_scroll(args: argparse.Namespace) -> int:
    import pyautogui

    from wechat_capture import get_wechat_hwnd
    from wechat_layout import (
        chat_input_point,
        chat_scroll_points,
        ensure_wechat_ready,
        get_window_layout,
        load_layout_calibration,
        save_layout_calibration,
    )
    from wechat_unreplied import connect_wxauto4

    connect_wxauto4(restore=not args.no_restore)
    hwnd = get_wechat_hwnd()
    ensure_wechat_ready(hwnd, force=True)
    layout = get_window_layout(hwnd)
    raw_points = chat_scroll_points(layout, apply_calibration=False)
    raw_input = chat_input_point(layout, apply_calibration=False)
    cal = load_layout_calibration(reload=True)

    print("微信窗口已标准化。请按提示把鼠标移到目标位置后回车。")
    print(f"1/2 滚动条（计算坐标 {raw_points[0]}）")
    input("   对准滚动条后按 Enter…")
    sx, sy = pyautogui.position()
    scroll_x_offset = sx - raw_points[0][0]
    scroll_y_offset = sy - raw_points[0][1]
    print(f"   偏移: x={scroll_x_offset}, y={scroll_y_offset}")

    print(f"2/2 输入框（计算坐标 {raw_input}，可跳过直接 Enter）")
    ans = input("   对准输入框后按 Enter（输入 s 跳过）: ").strip().lower()
    input_x_offset = cal.get("input_x_offset", 0)
    input_y_offset = cal.get("input_y_offset", 0)
    if ans != "s":
        ix, iy = pyautogui.position()
        input_x_offset = ix - raw_input[0]
        input_y_offset = iy - raw_input[1]
        print(f"   偏移: x={input_x_offset}, y={input_y_offset}")

    path = save_layout_calibration(
        scroll_x_offset=scroll_x_offset,
        scroll_y_offset=scroll_y_offset,
        input_x_offset=input_x_offset,
        input_y_offset=input_y_offset,
    )
    print(f"已保存校准: {path}")
    return 0


def cmd_assist(args: argparse.Namespace) -> int:
    from server import ServerConfig, _parse_skip, run_server

    cfg = ServerConfig(
        interval=args.interval,
        since=args.since,
        chat_wait=args.wait,
        min_type_delay=args.min_delay,
        max_type_delay=args.max_delay,
        skip_names=_parse_skip(args, None),
        include_file_helper=args.include_file_helper,
        restore=not args.no_restore,
    )
    return run_server(cfg)


def main() -> int:
    parser = argparse.ArgumentParser(description="微信 4.x 助手 (wxauto4)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_unreplied = sub.add_parser("unreplied", help="最新待回复的个人私聊")
    p_unreplied.add_argument("--reply", help="找到后直接回复")
    p_unreplied.add_argument("--list", action="store_true")
    p_unreplied.add_argument("--max-results", type=int, default=5)
    p_unreplied.add_argument("--scan-limit", type=int, default=30)
    p_unreplied.add_argument("--only-unread", action="store_true")
    p_unreplied.add_argument("--include-file-helper", action="store_true")
    p_unreplied.add_argument("--skip")
    p_unreplied.add_argument("--wait", type=float, default=0.45)
    p_unreplied.add_argument("--json", action="store_true")
    p_unreplied.add_argument("--no-restore", action="store_true")
    p_unreplied.add_argument("--history", action="store_true")
    p_unreplied.add_argument(
        "--since",
        default="2days",
        choices=("today", "yesterday", "2days", "week", "all"),
    )
    p_unreplied.add_argument("--load-more", type=int, default=0)
    p_unreplied.set_defaults(func=cmd_unreplied)

    p_unread = sub.add_parser("unread", help="未读会话与聊天记录")
    p_unread.add_argument("--to")
    p_unread.add_argument("--history", action="store_true")
    p_unread.add_argument(
        "--since",
        default="2days",
        choices=("today", "yesterday", "2days", "week", "all"),
    )
    p_unread.add_argument("--personal-only", action="store_true")
    p_unread.add_argument("--type", choices=("all", "friend", "group"), default="all")
    p_unread.add_argument("--max-results", type=int, default=10)
    p_unread.add_argument("--load-more", type=int, default=0)
    p_unread.add_argument("--skip")
    p_unread.add_argument("--include-file-helper", action="store_true")
    p_unread.add_argument("--wait", type=float, default=0.45)
    p_unread.add_argument("--json", action="store_true")
    p_unread.add_argument("--no-restore", action="store_true")
    p_unread.set_defaults(func=cmd_unread)

    p_assist = sub.add_parser("assist", help="人工辅助机器人（弹窗 + 模拟打字）")
    p_assist.add_argument("--interval", type=float, default=3.0)
    p_assist.add_argument(
        "--since",
        default="2days",
        choices=("today", "yesterday", "2days", "week", "all"),
    )
    p_assist.add_argument("--wait", type=float, default=0.45)
    p_assist.add_argument("--min-delay", type=float, default=0.05)
    p_assist.add_argument("--max-delay", type=float, default=0.14)
    p_assist.add_argument("--skip")
    p_assist.add_argument("--include-file-helper", action="store_true")
    p_assist.add_argument("--no-restore", action="store_true")
    p_assist.set_defaults(func=cmd_assist)

    p_cal = sub.add_parser("calibrate-scroll", help="校准滚动条/输入框点击偏移")
    p_cal.add_argument("--no-restore", action="store_true")
    p_cal.set_defaults(func=cmd_calibrate_scroll)

    args = parser.parse_args()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已停止")
        return 0
    except Exception as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
