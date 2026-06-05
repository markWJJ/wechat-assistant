"""
吸附到微信窗口边框的控制框：点击启动/恢复监控。
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from enum import Enum
from typing import Callable, Literal

import win32gui

from wechat_capture import get_wechat_hwnd

AttachSide = Literal["left", "right"]


def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _virtual_screen() -> tuple[int, int, int, int]:
    if sys.platform == "win32":
        user32 = ctypes.windll.user32
        x = user32.GetSystemMetrics(76)
        y = user32.GetSystemMetrics(77)
        w = user32.GetSystemMetrics(78)
        h = user32.GetSystemMetrics(79)
        if w > 0 and h > 0:
            return x, y, w, h
    return 0, 0, 1920, 1080


def _wechat_rect() -> tuple[int, int, int, int] | None:
    try:
        hwnd = get_wechat_hwnd()
        if not win32gui.IsWindow(hwnd):
            return None
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right - left < 200 or bottom - top < 200:
            return None
        return left, top, right, bottom
    except Exception:
        return None


def wechat_window_rect() -> tuple[int, int, int, int] | None:
    """微信主窗口屏幕坐标 (left, top, right, bottom)。"""
    return _wechat_rect()


def place_window_near_wechat(
    win: tk.Misc,
    *,
    width: int,
    height: int,
    margin: int = 10,
) -> None:
    """将弹窗贴在微信窗口旁（优先右侧，空间不足则放左侧）。"""
    rect = _wechat_rect()
    vx, vy, vw, vh = _virtual_screen()
    if rect is None:
        x = vx + vw - width - margin
        y = vy + max(margin, (vh - height) // 4)
    else:
        left, top, right, bottom = rect
        x = right + margin
        if x + width > vx + vw - margin:
            x = left - width - margin
        x = max(vx + margin, min(x, vx + vw - width - margin))
        y = top + max(0, (bottom - top - height) // 2)
        y = max(vy + margin, min(y, vy + vh - height - margin))
    win.geometry(f"{width}x{height}+{x}+{y}")


_enable_dpi_awareness()


class DockState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"


class WechatDock:
    DOCK_W = 168
    DOCK_H = 64
    FOLLOW_MS = 280
    BORDER_OVERLAP = 1

    def __init__(
        self,
        *,
        on_toggle: Callable[[], None],
        title: str = "微信监控",
        master: tk.Misc | None = None,
    ) -> None:
        self.on_toggle = on_toggle
        self.title = title
        self.state = DockState.IDLE
        self._attach_side: AttachSide | None = "right"
        self._attach_y: int | None = None
        self._embedded = master is not None

        if master is not None:
            self.root = tk.Toplevel(master)
        else:
            self.root = tk.Tk()
        self.root.title(title)
        if sys.platform == "win32":
            try:
                self.root.attributes("-toolwindow", True)
            except tk.TclError:
                pass
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)
        self.root.configure(bg="#1e1e22")
        self.root.minsize(self.DOCK_W, self.DOCK_H)

        self._drag_x = 0
        self._drag_y = 0
        self._dragging = False

        self._frame = tk.Frame(self.root, bg="#1e1e22", highlightthickness=0)
        self._frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        self._dot = tk.Canvas(self._frame, width=12, height=12, bg="#1e1e22", highlightthickness=0)
        self._dot.pack(side=tk.LEFT, padx=(12, 6), pady=16)
        self._dot_id = self._dot.create_oval(2, 2, 10, 10, fill="#888", outline="")

        text_col = tk.Frame(self._frame, bg="#1e1e22")
        text_col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, pady=10)

        self._title_var = tk.StringVar(value=title)
        tk.Label(
            text_col,
            textvariable=self._title_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#ffffff",
            bg="#1e1e22",
            anchor=tk.W,
        ).pack(fill=tk.X)

        self._hint_var = tk.StringVar(value="点击启动 · 吸附微信边框")
        tk.Label(
            text_col,
            textvariable=self._hint_var,
            font=("Microsoft YaHei UI", 9),
            fg="#b0b0b8",
            bg="#1e1e22",
            anchor=tk.W,
        ).pack(fill=tk.X)

        for w in (self.root, self._frame, self._dot, text_col):
            w.bind("<Button-1>", self._on_press)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<ButtonRelease-1>", self._on_release)

        self.root.bind("<Button-3>", self._show_menu)
        self.root.protocol("WM_DELETE_WINDOW", self._request_quit)
        self._place_on_wechat(force_show=True)

    def _show_menu(self, event: tk.Event) -> None:
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="重新吸附微信", command=lambda: self._place_on_wechat(force_show=True))
        menu.add_command(label="退出", command=self._request_quit)
        menu.tk_popup(event.x_root, event.y_root)

    def _request_quit(self) -> None:
        if callable(getattr(self, "on_quit", None)):
            self.on_quit()

    def _clamp_y(self, y: int, wx_top: int, wx_bottom: int) -> int:
        min_y = wx_top + 8
        max_y = wx_bottom - self.DOCK_H - 8
        if max_y < min_y:
            return wx_top + max(0, (wx_bottom - wx_top - self.DOCK_H) // 2)
        return max(min_y, min(y, max_y))

    def _pos_for_side(
        self,
        rect: tuple[int, int, int, int],
        side: AttachSide,
        y: int | None = None,
    ) -> tuple[int, int]:
        left, top, right, bottom = rect
        if y is None:
            y = top + (bottom - top - self.DOCK_H) // 2
        y = self._clamp_y(y, top, bottom)
        if side == "right":
            x = right - self.BORDER_OVERLAP
        else:
            x = left - self.DOCK_W + self.BORDER_OVERLAP
        return x, y

    def _place_on_wechat(self, *, side: AttachSide = "right", force_show: bool = False) -> bool:
        try:
            from wechat_layout import ensure_wechat_ready

            from wechat_capture import get_wechat_hwnd

            ensure_wechat_ready(get_wechat_hwnd())
        except Exception:
            pass

        rect = _wechat_rect()
        if rect is None:
            self._attach_side = None
            return self._place_on_screen(force_show=force_show)

        self._attach_side = side
        if self._attach_y is None:
            self._attach_y = rect[1] + (rect[3] - rect[1] - self.DOCK_H) // 2
        x, y = self._pos_for_side(rect, side, self._attach_y)
        self._attach_y = y
        self.root.geometry(f"{self.DOCK_W}x{self.DOCK_H}+{x}+{y}")
        self.root.update_idletasks()
        if force_show:
            self._bring_to_front()
        return True

    def _place_on_screen(self, *, force_show: bool = False) -> bool:
        vx, vy, vw, vh = _virtual_screen()
        x = vx + vw - self.DOCK_W - 12
        y = vy + max(12, (vh - self.DOCK_H) // 2)
        self.root.geometry(f"{self.DOCK_W}x{self.DOCK_H}+{x}+{y}")
        self.root.update_idletasks()
        if force_show:
            self._bring_to_front()
        return True

    def _bring_to_front(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.update_idletasks()
        self.root.update()
        if sys.platform == "win32":
            try:
                hwnd = self.root.winfo_id()
                ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0043)
            except Exception:
                pass

    def _on_press(self, event: tk.Event) -> None:
        self._dragging = False
        self._drag_x = event.x_root
        self._drag_y = event.y_root

    def _on_drag(self, event: tk.Event) -> None:
        if abs(event.x_root - self._drag_x) > 3 or abs(event.y_root - self._drag_y) > 3:
            self._dragging = True
        if not self._dragging:
            return
        x = self.root.winfo_x() + event.x_root - self._drag_x
        y = self.root.winfo_y() + event.y_root - self._drag_y
        self.root.geometry(f"+{x}+{y}")
        self._drag_x = event.x_root
        self._drag_y = event.y_root

    def _on_release(self, _event: tk.Event) -> None:
        if self._dragging:
            self._snap_to_wechat()
        else:
            self.on_toggle()
        self._dragging = False

    def _snap_to_wechat(self) -> None:
        rect = _wechat_rect()
        if rect is None:
            self._attach_side = None
            self._place_on_screen()
            return

        left, top, right, bottom = rect
        dock_cx = self.root.winfo_x() + self.DOCK_W // 2
        wx_cx = (left + right) // 2
        side: AttachSide = "right" if dock_cx >= wx_cx else "left"
        self._attach_y = self.root.winfo_y()
        self._attach_side = side
        x, y = self._pos_for_side(rect, side, self._attach_y)
        self._attach_y = y
        self.root.geometry(f"+{x}+{y}")

    def _follow_wechat(self) -> None:
        if self._attach_side and not self._dragging:
            rect = _wechat_rect()
            if rect is not None:
                x, y = self._pos_for_side(rect, self._attach_side, self._attach_y)
                cur_x, cur_y = self.root.winfo_x(), self.root.winfo_y()
                if abs(x - cur_x) > 1 or abs(y - cur_y) > 1:
                    self.root.geometry(f"+{x}+{y}")
            else:
                self._attach_side = None
        self.root.after(self.FOLLOW_MS, self._follow_wechat)

    def set_state(self, state: DockState, *, detail: str = "") -> None:
        self.state = state
        colors = {
            DockState.IDLE: ("#888", "点击启动 · 吸附微信边框"),
            DockState.RUNNING: ("#34c759", "监控中"),
            DockState.PAUSED: ("#ff9f0a", "已暂停 · 点击恢复"),
        }
        dot, hint = colors[state]
        if detail:
            hint = detail
        self.root.after(0, lambda: self._apply_visual(dot, hint))

    def _apply_visual(self, dot_color: str, hint: str) -> None:
        self._dot.itemconfig(self._dot_id, fill=dot_color)
        self._hint_var.set(hint)

    def run(self) -> None:
        self.attach()
        self.root.mainloop()

    def attach(self) -> None:
        """显示吸附框并启动跟随（embedded 模式不进入 mainloop）。"""
        self._place_on_wechat(force_show=True)
        self.root.after(300, self._bring_to_front)
        self.root.after(self.FOLLOW_MS, self._follow_wechat)

    def destroy(self) -> None:
        try:
            self.root.after(0, self.root.quit)
            self.root.after(50, self.root.destroy)
        except tk.TclError:
            pass
