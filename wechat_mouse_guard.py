"""
检测用户人工移动鼠标，用于暂停自动监控/发送。
程序自动化操作期间（automation_active）忽略位移。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import pyautogui


class MouseGuard:
    def __init__(
        self,
        *,
        poll_interval: float = 0.12,
        move_threshold: int = 4,
        on_user_move: Callable[[], None] | None = None,
    ) -> None:
        self.poll_interval = poll_interval
        self.move_threshold = move_threshold
        self.on_user_move = on_user_move

        self._watching = False
        self._automation_active = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_pos: tuple[int, int] | None = None

    def set_automation_active(self, active: bool) -> None:
        with self._lock:
            self._automation_active = active
            if active:
                self._last_pos = pyautogui.position()

    def reset_baseline(self) -> None:
        with self._lock:
            self._last_pos = pyautogui.position()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            self._watching = True
            self.reset_baseline()
            return
        self._stop_event.clear()
        self._watching = True
        self.reset_baseline()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="mouse-guard")
        self._thread.start()

    def pause(self) -> None:
        self._watching = False

    def resume(self) -> None:
        self.reset_baseline()
        self._watching = True

    def stop(self) -> None:
        self._watching = False
        self._stop_event.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self._watching:
                self._tick()
            time.sleep(self.poll_interval)

    def _tick(self) -> None:
        pos = pyautogui.position()
        with self._lock:
            if self._automation_active:
                self._last_pos = pos
                return
            if self._last_pos is None:
                self._last_pos = pos
                return
            dx = abs(pos[0] - self._last_pos[0])
            dy = abs(pos[1] - self._last_pos[1])
            if dx >= self.move_threshold or dy >= self.move_threshold:
                self._last_pos = pos
                self._watching = False
                if self.on_user_move:
                    self.on_user_move()
