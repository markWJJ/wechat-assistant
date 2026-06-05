"""
微信自动回复主服务。

推荐从客户端启动（嵌入同一进程）:
    py cs_client.py          # 主入口：知识库 + AI 配置 + 启动模块

独立命令行（仅吸附框，无管理界面）:
    py server.py
    py server.py --interval 5 --since 2days

环境变量（可选，写入 .env）:
    WECHAT_POLL_INTERVAL=3
    WECHAT_SINCE=2days
    WECHAT_CHAT_WAIT=0.45
    WECHAT_MIN_TYPE_DELAY=0.05
    WECHAT_MAX_TYPE_DELAY=0.14
    WECHAT_SKIP=订阅号,服务号
    WECHAT_SCROLL_MODE=fast
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from client.paths import LOG_DIR, ROOT


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass


def _setup_logging(*, verbose: bool = False) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    root = logging.getLogger("wechat-server")
    root.setLevel(level)
    root.handlers.clear()

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    fh = logging.FileHandler(LOG_DIR / "server.log", encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


log = logging.getLogger("wechat-server")


@dataclass
class ServerConfig:
    interval: float = 3.0
    since: str = "2days"
    history_turns: int = 30
    chat_wait: float = 0.45
    min_type_delay: float = 0.05
    max_type_delay: float = 0.14
    skip_names: frozenset[str] | None = None
    include_file_helper: bool = False
    restore: bool = True
    verbose: bool = False
    scroll_mode: str = "fast"
    rag_enabled: bool = True


def _env_float(key: str, default: float) -> float:
    raw = os.environ.get(key)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _env_skip() -> frozenset[str] | None:
    raw = os.environ.get("WECHAT_SKIP", "").strip()
    if not raw:
        return None
    return frozenset(s.strip() for s in raw.split(",") if s.strip())


def config_from_env() -> ServerConfig:
    return ServerConfig(
        interval=_env_float("WECHAT_POLL_INTERVAL", 3.0),
        since=os.environ.get("WECHAT_SINCE", "2days").strip() or "2days",
        history_turns=int(os.environ.get("WECHAT_HISTORY_TURNS", "30").strip() or "30"),
        chat_wait=_env_float("WECHAT_CHAT_WAIT", 0.45),
        min_type_delay=_env_float("WECHAT_MIN_TYPE_DELAY", 0.05),
        max_type_delay=_env_float("WECHAT_MAX_TYPE_DELAY", 0.14),
        skip_names=_env_skip(),
        include_file_helper=os.environ.get("WECHAT_INCLUDE_FILE_HELPER", "").lower() in ("1", "true", "yes"),
        restore=os.environ.get("WECHAT_NO_RESTORE", "").lower() not in ("1", "true", "yes"),
        scroll_mode=_env_scroll_mode(),
        rag_enabled=os.environ.get("WECHAT_RAG", "1").strip().lower() not in ("0", "false", "no"),
    )


def _env_scroll_mode() -> str:
    raw = os.environ.get("WECHAT_SCROLL_MODE", "fast").strip().lower()
    return raw if raw in ("fast", "full") else "fast"


def _parse_skip(args: argparse.Namespace, base: frozenset[str] | None) -> frozenset[str] | None:
    from wechat_unreplied import DEFAULT_SKIP_NAMES

    skip = base if base is not None else DEFAULT_SKIP_NAMES
    if args.skip:
        skip = skip | {s.strip() for s in args.skip.split(",") if s.strip()}
    if args.include_file_helper:
        skip = frozenset(n for n in skip if n != "文件传输助手")
    return skip


def config_from_args(args: argparse.Namespace) -> ServerConfig:
    cfg = config_from_env()
    if args.interval is not None:
        cfg.interval = args.interval
    if getattr(args, "history_turns", None) is not None:
        cfg.history_turns = args.history_turns
    if args.since is not None:
        cfg.since = args.since
    if args.wait is not None:
        cfg.chat_wait = args.wait
    if args.min_delay is not None:
        cfg.min_type_delay = args.min_delay
    if args.max_delay is not None:
        cfg.max_type_delay = args.max_delay
    if args.no_restore:
        cfg.restore = False
    if args.verbose:
        cfg.verbose = True
    if getattr(args, "scroll", None):
        cfg.scroll_mode = args.scroll
    if getattr(args, "no_rag", False):
        cfg.rag_enabled = False
    cfg.include_file_helper = args.include_file_helper or cfg.include_file_helper
    cfg.skip_names = _parse_skip(args, cfg.skip_names)
    return cfg


def run_server(cfg: ServerConfig) -> int:
    from wechat_assist_bot import run_assist_bot

    if cfg.history_turns < 1:
        log.error("history_turns 无效: %s，必须 >= 1", cfg.history_turns)
        return 1

    log_server_banner(cfg)

    try:
        run_assist_bot(
            interval=cfg.interval,
            since=cfg.since,
            history_turns=cfg.history_turns,
            skip_names=cfg.skip_names,
            chat_wait=cfg.chat_wait,
            min_type_delay=cfg.min_type_delay,
            max_type_delay=cfg.max_type_delay,
            restore=cfg.restore,
            scroll_mode=cfg.scroll_mode,
            rag_enabled=cfg.rag_enabled,
        )
    except KeyboardInterrupt:
        log.info("服务已停止")
        return 0
    except Exception as exc:
        log.exception("服务异常退出: %s", exc)
        return 1

    log.info("服务已退出")
    return 0


def log_server_banner(cfg: ServerConfig) -> None:
    log.info("=" * 48)
    log.info("微信自动回复服务启动（待回复 + 最近 %s 轮 / %s 历史，先达者）", cfg.history_turns, cfg.since)
    log.info("  轮询间隔: %ss", cfg.interval)
    log.info("  历史轮数: %s", cfg.history_turns)
    log.info("  历史范围: %s", cfg.since)
    log.info("  历史加载: %s", cfg.scroll_mode)
    log.info("  RAG 建议: %s", "开" if cfg.rag_enabled else "关")
    log.info("  打字延迟: %.2f ~ %.2fs / token", cfg.min_type_delay, cfg.max_type_delay)
    log.info("  窗口恢复: %s", "是" if cfg.restore else "否")
    log.info("=" * 48)
    log.info("请保持微信已登录")
    log.info("点击吸附框启动/恢复监控（吸附在微信窗口边框）")
    log.info("发现待回复私聊将弹出对话框，须发送回复后才恢复监控")
    if cfg.rag_enabled:
        log.info("弹窗将自动 RAG：最新用户消息 → 知识库匹配 → LLM 建议回复（可编辑后发送）")
    log.info("人工移动鼠标将暂停，再次点击吸附框恢复并重新扫描")
    log.info("关闭吸附框停止服务")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="微信自动回复主服务（待回复私聊监控 + 人工弹窗 + 模拟打字）")
    p.add_argument("--interval", type=float, default=None, help="轮询间隔秒数，默认 3 或 WECHAT_POLL_INTERVAL")
    p.add_argument(
        "--history-turns",
        type=int,
        default=None,
        help="冷启动拉取的历史对话轮数，默认 30 或 WECHAT_HISTORY_TURNS",
    )
    p.add_argument(
        "--since",
        default=None,
        choices=("today", "yesterday", "2days", "week", "all"),
        help="（已弃用，请用 --history-turns）按时间范围拉历史",
    )
    p.add_argument("--wait", type=float, default=None, help="切换会话等待秒数")
    p.add_argument("--min-delay", type=float, default=None, help="每个 token 最小打字间隔")
    p.add_argument("--max-delay", type=float, default=None, help="每个 token 最大打字间隔")
    p.add_argument("--skip", help="额外跳过的会话名，逗号分隔")
    p.add_argument("--include-file-helper", action="store_true", help="不跳过文件传输助手")
    p.add_argument("--no-restore", action="store_true", help="不尝试从托盘恢复微信窗口")
    p.add_argument(
        "--scroll",
        choices=("fast", "full"),
        default=None,
        help="历史加载模式：fast=机器人快速(默认) full=尽量完整",
    )
    p.add_argument("--no-rag", action="store_true", help="关闭弹窗 RAG 自动建议回复")
    p.add_argument("-v", "--verbose", action="store_true", help="详细日志")
    return p


def main(argv: list[str] | None = None) -> int:
    _load_dotenv()
    args = build_parser().parse_args(argv)
    _setup_logging(verbose=bool(args.verbose))
    cfg = config_from_args(args)
    return run_server(cfg)


if __name__ == "__main__":
    raise SystemExit(main())
