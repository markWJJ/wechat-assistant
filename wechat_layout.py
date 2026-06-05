"""
微信窗口布局标准化与聊天区坐标计算。

自动化前将窗口贴左半屏并保证最小尺寸，点击/滚动坐标按窗口矩形 + 像素下限混合计算，
避免纯比例在不同分辨率或窄窗下偏移。
"""

from __future__ import annotations

import ctypes
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import win32con
import win32gui

# 微信 4.x：左侧导航栏 + 会话列表 + 聊天区
NAV_BAR_PX = 56
SESSION_SIDEBAR_MIN_PX = 240
SESSION_SIDEBAR_MAX_PX = 320
SESSION_SIDEBAR_RATIO = 0.30
SCROLLBAR_INSET_PX = 6
WINDOW_EDGE_MARGIN_PX = 4
# 滚动条点击 Y：相对整窗比例（与旧版 0.38 一致）再钳制在消息可视区内
SCROLL_Y_RATIOS = (0.38, 0.52)
CHAT_HEADER_MIN_PX = 72
CHAT_HEADER_MAX_PX = 120
CHAT_HEADER_RATIO = 0.12
INPUT_BOTTOM_MIN_PX = 44
INPUT_BOTTOM_RATIO = 0.09

DEFAULT_SNAP = "left"
DEFAULT_WIDTH_RATIO = 0.52
DEFAULT_MIN_W = 960
DEFAULT_MIN_H = 640
LAYOUT_SETTLE_SEC = 0.05

SCROLL_CLICKS_MIN = 14
SCROLL_CLICKS_MAX = 28
SCROLL_CLICKS_HEIGHT_DIV = 22
WINDOW_SIZE_DRIFT_PX = 10

from client.paths import LAYOUT_CALIBRATION_PATH as CALIBRATION_PATH

_prepared_signature: tuple[int, tuple[int, int, int, int]] | None = None
_calibration_cache: dict[str, int] | None = None


@dataclass(frozen=True)
class WindowLayout:
    left: int
    top: int
    width: int
    height: int
    chat_left: int
    chat_right: int
    chat_top: int
    chat_bottom: int

    @property
    def chat_width(self) -> int:
        return max(1, self.chat_right - self.chat_left)

    @property
    def chat_height(self) -> int:
        return max(1, self.chat_bottom - self.chat_top)


_layout_cache: dict[int, tuple[tuple[int, int, int, int], WindowLayout]] = {}


def virtual_screen() -> tuple[int, int, int, int]:
    """虚拟桌面 (x, y, width, height)，支持多显示器。"""
    user32 = ctypes.windll.user32
    x = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    y = user32.GetSystemMetrics(77)
    w = user32.GetSystemMetrics(78)
    h = user32.GetSystemMetrics(79)
    if w > 0 and h > 0:
        return x, y, w, h
    w = user32.GetSystemMetrics(0)
    h = user32.GetSystemMetrics(1)
    return 0, 0, w, h


def _env_bool(key: str) -> bool:
    return os.environ.get(key, "").strip().lower() in ("1", "true", "yes")


def _layout_enabled() -> bool:
    return not _env_bool("WECHAT_NO_LAYOUT")


def _snap_mode() -> str:
    raw = os.environ.get("WECHAT_LAYOUT_SNAP", DEFAULT_SNAP).strip().lower()
    return raw if raw in ("left", "center", "none") else DEFAULT_SNAP


def _nav_bar_px() -> int:
    raw = os.environ.get("WECHAT_NAV_BAR_PX", "").strip()
    if raw.isdigit():
        return max(0, int(raw))
    return NAV_BAR_PX


def invalidate_layout_cache() -> None:
    _layout_cache.clear()
    global _prepared_signature
    _prepared_signature = None


def load_layout_calibration(*, reload: bool = False) -> dict[str, int]:
    global _calibration_cache
    if _calibration_cache is not None and not reload:
        return _calibration_cache
    if not CALIBRATION_PATH.is_file():
        _calibration_cache = {}
        return _calibration_cache
    try:
        data = json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
        _calibration_cache = {
            "scroll_x_offset": int(data.get("scroll_x_offset", 0)),
            "scroll_y_offset": int(data.get("scroll_y_offset", 0)),
            "input_x_offset": int(data.get("input_x_offset", 0)),
            "input_y_offset": int(data.get("input_y_offset", 0)),
        }
    except Exception:
        _calibration_cache = {}
    return _calibration_cache


def save_layout_calibration(
    *,
    scroll_x_offset: int,
    scroll_y_offset: int,
    input_x_offset: int = 0,
    input_y_offset: int = 0,
) -> Path:
    global _calibration_cache
    CALIBRATION_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "scroll_x_offset": scroll_x_offset,
        "scroll_y_offset": scroll_y_offset,
        "input_x_offset": input_x_offset,
        "input_y_offset": input_y_offset,
    }
    CALIBRATION_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _calibration_cache = payload
    invalidate_layout_cache()
    return CALIBRATION_PATH


def _apply_xy_offset(x: int, y: int, *, kind: str) -> tuple[int, int]:
    cal = load_layout_calibration()
    if kind == "input":
        return x + cal.get("input_x_offset", 0), y + cal.get("input_y_offset", 0)
    return x + cal.get("scroll_x_offset", 0), y + cal.get("scroll_y_offset", 0)


def resolve_scroll_clicks(base: int, hwnd: int) -> int:
    """按聊天区可视高度计算滚轮格数，并限制在合理区间。"""
    layout = get_window_layout(hwnd)
    dynamic = layout.chat_height // SCROLL_CLICKS_HEIGHT_DIV
    clicks = max(SCROLL_CLICKS_MIN, min(SCROLL_CLICKS_MAX, dynamic))
    if base > 0:
        clicks = min(clicks, base)
    return max(SCROLL_CLICKS_MIN, clicks)


def resolve_restore_down_clicks(hwnd: int) -> int:
    """回底时单轮向下滑动幅度（大 notch 数，配合 fast wheel 一两轮到底）。"""
    layout = get_window_layout(hwnd)
    per_burst = max(320, layout.chat_height * 8)
    return min(900, per_burst)


def ensure_wechat_ready(hwnd: int, *, force: bool = False) -> bool:
    """窗口看门狗：最小化、尺寸漂移时重新标准化布局。"""
    if not win32gui.IsWindow(hwnd):
        return False
    rect = win32gui.GetWindowRect(hwnd)
    global _prepared_signature
    need_prepare = force or win32gui.IsIconic(hwnd)
    if not need_prepare:
        if _prepared_signature is None or _prepared_signature[0] != hwnd:
            need_prepare = True
        else:
            old = _prepared_signature[1]
            old_w, old_h = old[2] - old[0], old[3] - old[1]
            cur_w, cur_h = rect[2] - rect[0], rect[3] - rect[1]
            if abs(cur_w - old_w) > WINDOW_SIZE_DRIFT_PX or abs(cur_h - old_h) > WINDOW_SIZE_DRIFT_PX:
                need_prepare = True
            if abs(rect[0] - old[0]) > WINDOW_SIZE_DRIFT_PX or abs(rect[1] - old[1]) > WINDOW_SIZE_DRIFT_PX:
                need_prepare = True

    if need_prepare:
        prepare_wechat_for_automation(hwnd, force=True)
    else:
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
    return True


def compute_layout(left: int, top: int, right: int, bottom: int) -> WindowLayout:
    w = max(1, right - left)
    h = max(1, bottom - top)

    session_w = min(
        SESSION_SIDEBAR_MAX_PX,
        max(SESSION_SIDEBAR_MIN_PX, int(w * SESSION_SIDEBAR_RATIO)),
    )
    chat_left = left + _nav_bar_px() + session_w
    chat_right = right - WINDOW_EDGE_MARGIN_PX

    header = min(CHAT_HEADER_MAX_PX, max(CHAT_HEADER_MIN_PX, int(h * CHAT_HEADER_RATIO)))
    input_band = max(INPUT_BOTTOM_MIN_PX, int(h * INPUT_BOTTOM_RATIO))

    chat_top = top + header
    chat_bottom = bottom - input_band

    if chat_bottom <= chat_top + 80:
        chat_top = top + int(h * 0.14)
        chat_bottom = top + int(h * 0.78)

    return WindowLayout(
        left=left,
        top=top,
        width=w,
        height=h,
        chat_left=chat_left,
        chat_right=chat_right,
        chat_top=chat_top,
        chat_bottom=chat_bottom,
    )


def get_window_layout(hwnd: int) -> WindowLayout:
    rect = win32gui.GetWindowRect(hwnd)
    cached = _layout_cache.get(hwnd)
    if cached and cached[0] == rect:
        return cached[1]
    layout = compute_layout(*rect)
    _layout_cache[hwnd] = (rect, layout)
    return layout


def scroll_bar_x(layout: WindowLayout) -> int:
    """滚动条轨道 X：聊天区右缘向内，与旧版 width*0.935 对齐。"""
    x_panel = layout.chat_left + layout.chat_width - SCROLLBAR_INSET_PX
    x_ratio = layout.left + int(layout.width * 0.930)
    x = min(x_panel, x_ratio)
    return max(x, layout.chat_left + int(layout.chat_width * 0.88))


def _clamp_scroll_y(layout: WindowLayout, y: int) -> int:
    margin = 36
    lo = layout.chat_top + margin
    hi = layout.chat_bottom - margin
    if hi <= lo:
        return layout.chat_top + int(layout.chat_height * 0.45)
    return max(lo, min(y, hi))


def chat_scroll_points(layout: WindowLayout, *, apply_calibration: bool = True) -> list[tuple[int, int]]:
    """聊天消息区滚动安全点（滚动条轨道 + 聊天区左缘备用）。"""
    x = scroll_bar_x(layout)
    mid_y = _clamp_scroll_y(layout, layout.top + int(layout.height * SCROLL_Y_RATIOS[0]))
    low_y = _clamp_scroll_y(layout, layout.top + int(layout.height * SCROLL_Y_RATIOS[1]))
    points = [(x, mid_y), (x, low_y), (layout.chat_left + 16, mid_y)]
    if not apply_calibration:
        return points
    return [_apply_xy_offset(px, py, kind="scroll") for px, py in points]


def chat_message_focus_point(layout: WindowLayout) -> tuple[int, int]:
    """聊天消息可视区中心，用于定焦，避免滚轮作用在左侧会话列表。"""
    x = layout.chat_left + int(layout.chat_width * 0.50)
    y = layout.chat_top + int(layout.chat_height * 0.55)
    return x, y


def chat_input_point(layout: WindowLayout, *, apply_calibration: bool = True) -> tuple[int, int]:
    """输入框区域中心偏左（避免点到发送按钮）。"""
    x = layout.chat_left + int(layout.chat_width * 0.42)
    y = layout.top + layout.height - max(INPUT_BOTTOM_MIN_PX, int(layout.height * INPUT_BOTTOM_RATIO)) // 2
    if not apply_calibration:
        return x, y
    return _apply_xy_offset(x, y, kind="input")


def normalize_wechat_window(hwnd: int) -> bool:
    """
    将微信主窗口调整为稳定布局（默认贴虚拟屏幕左侧、约半屏宽）。
    返回是否执行了 MoveWindow。
    """
    if not _layout_enabled() or _snap_mode() == "none":
        return False
    if not win32gui.IsWindow(hwnd):
        return False

    vx, vy, vw, vh = virtual_screen()
    width_ratio = float(os.environ.get("WECHAT_LAYOUT_WIDTH_RATIO", str(DEFAULT_WIDTH_RATIO)))
    min_w = int(os.environ.get("WECHAT_MIN_WINDOW_W", str(DEFAULT_MIN_W)))
    min_h = int(os.environ.get("WECHAT_MIN_WINDOW_H", str(DEFAULT_MIN_H)))

    target_w = max(min_w, min(vw, int(vw * width_ratio)))
    target_h = max(min_h, min(vh, int(vh * 0.94)))

    snap = _snap_mode()
    if snap == "center":
        x = vx + max(0, (vw - target_w) // 2)
        y = vy + max(0, (vh - target_h) // 2)
    else:
        x, y = vx, vy

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    cur_w, cur_h = right - left, bottom - top
    if abs(left - x) <= 2 and abs(top - y) <= 2 and abs(cur_w - target_w) <= 4 and abs(cur_h - target_h) <= 4:
        return False

    win32gui.MoveWindow(hwnd, x, y, target_w, target_h, True)
    invalidate_layout_cache()
    time.sleep(LAYOUT_SETTLE_SEC)
    return True


def _is_offscreen(rect: tuple[int, int, int, int]) -> bool:
    return rect[0] < -1000 or rect[1] < -1000


def prepare_wechat_for_automation(hwnd: int, *, restore: bool = True, force: bool = False) -> None:
    """
    自动化前准备：恢复窗口 → 标准化布局 → 置前。
    截图等非自动化场景请继续用 restore_wechat_window。
    """
    global _prepared_signature
    if not win32gui.IsWindow(hwnd):
        return

    if restore:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        rect = win32gui.GetWindowRect(hwnd)
        if _is_offscreen(rect):
            vx, vy, vw, vh = virtual_screen()
            w = max(int(vw * 0.88), DEFAULT_MIN_W)
            h = max(int(vh * 0.88), DEFAULT_MIN_H)
            win32gui.MoveWindow(hwnd, vx + (vw - w) // 2, vy + (vh - h) // 2, w, h, True)
            invalidate_layout_cache()
            time.sleep(0.05)

    sig = (hwnd, win32gui.GetWindowRect(hwnd))
    if not force and _prepared_signature == sig:
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return

    normalize_wechat_window(hwnd)

    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass

    _prepared_signature = (hwnd, win32gui.GetWindowRect(hwnd))
    time.sleep(0.025)
