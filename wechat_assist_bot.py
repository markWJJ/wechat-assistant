"""
微信人工辅助机器人：吸附框控制 → 监控待回复个人私聊 → 弹窗填写 → 模拟打字发送。

- 点击吸附框启动/恢复监控
- 人工移动鼠标则暂停，需再次点击恢复
"""

from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Callable, Literal

from wechat_dock import DockState, WechatDock, place_window_near_wechat
from wechat_human_send import send_message_human
from wechat_mouse_guard import MouseGuard
from wechat_unreplied import (
    DEFAULT_SKIP_NAMES,
    advance_session_list_page,
    connect_wxauto4,
    fetch_chat_history,
    focus_session_list,
    inspect_personal_unreplied,
    pick_next_unchecked_session,
    scroll_session_list_to_top,
)


@dataclass
class ReplyTask:
    name: str
    new_count: int
    preview: str
    messages: list[dict[str, Any]]
    fingerprint: str


def _fingerprint(name: str, last_message: str) -> str:
    return f"{name}|{last_message}"


class ReplyDialog(tk.Toplevel):
    """待回复私聊弹窗：上半历史对话，下半回复输入。"""

    def __init__(
        self,
        master: tk.Misc,
        task: ReplyTask,
        *,
        since: str = "2days",
        history_turns: int = 30,
        on_result,
    ) -> None:
        super().__init__(master)
        self.title(f"待回复 · {task.name}")
        self.resizable(True, True)
        self.minsize(500, 520)
        self._on_result = on_result
        self._sent = False

        self.protocol("WM_DELETE_WINDOW", self._block_close)

        header = ttk.Frame(self, padding=(12, 10, 12, 6))
        header.pack(fill=tk.X)
        unread = f"（{task.new_count} 条未读）" if task.new_count else ""
        ttk.Label(
            header,
            text=f"待回复：{task.name}{unread}",
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(anchor=tk.W)
        if task.preview:
            ttk.Label(
                header,
                text=f"对方最后说：{task.preview.replace(chr(10), ' / ')}",
                wraplength=460,
                foreground="#555",
            ).pack(anchor=tk.W, pady=(4, 0))

        body = ttk.Panedwindow(self, orient=tk.VERTICAL)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 6))

        hist_wrap = ttk.LabelFrame(
            body,
            text=f"历史对话 · {history_turns} 轮 / {since}（先达者）· 共 {len(task.messages)} 条",
            padding=6,
        )
        self._hist = scrolledtext.ScrolledText(
            hist_wrap,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Microsoft YaHei UI", 10),
        )
        self._hist.pack(fill=tk.BOTH, expand=True)
        self._hist.configure(state=tk.NORMAL)
        if task.messages:
            for row in task.messages:
                t = row.get("time") or ""
                sender = row.get("sender") or row.get("from") or "?"
                content = (row.get("content") or "").replace("\n", " ")
                self._hist.insert(tk.END, f"[{t}] {sender}: {content}\n")
        else:
            self._hist.insert(tk.END, "（未能读取到历史，请根据预览回复）\n")
        self._hist.configure(state=tk.DISABLED)
        body.add(hist_wrap, weight=3)

        reply_wrap = ttk.LabelFrame(body, text="你的回复（Ctrl+Enter 发送，发送完成后恢复监控）", padding=6)
        self.reply_box = scrolledtext.ScrolledText(
            reply_wrap,
            height=6,
            wrap=tk.WORD,
            font=("Microsoft YaHei UI", 11),
        )
        self.reply_box.pack(fill=tk.BOTH, expand=True)
        body.add(reply_wrap, weight=2)

        btns = ttk.Frame(self, padding=(10, 0, 10, 10))
        btns.pack(fill=tk.X)
        self._status_var = tk.StringVar(value="")
        ttk.Label(btns, textvariable=self._status_var, foreground="#666").pack(side=tk.LEFT)
        self._send_btn = ttk.Button(btns, text="发送", command=self._send)
        self._send_btn.pack(side=tk.RIGHT, padx=(6, 0))
        self._rag_btn = ttk.Button(btns, text="RAG 生成", command=self._request_rag)
        self._rag_btn.pack(side=tk.RIGHT)

        self._rag_callback = None
        self._rag_running = False

        self.reply_box.focus_set()
        self.reply_box.bind("<Control-Return>", lambda _e: (self._send(), "break")[1])

        self.update_idletasks()
        place_window_near_wechat(self, width=520, height=580)

        self.attributes("-topmost", True)
        self.after(300, lambda: self.attributes("-topmost", False))
        self.lift()
        self.focus_force()
        self.reply_box.focus_set()

    def _block_close(self) -> None:
        if self._sent:
            return
        messagebox.showinfo("待回复", "请先输入内容并点击「发送」，发送完成后才会恢复监控。", parent=self)

    def set_rag_handler(self, callback) -> None:
        self._rag_callback = callback

    def start_rag(self) -> None:
        if self._rag_callback and not self._rag_running:
            self._request_rag()

    def _request_rag(self) -> None:
        if self._sent or self._rag_running or not self._rag_callback:
            return
        self._rag_running = True
        self._rag_btn.configure(state=tk.DISABLED)
        self._status_var.set("RAG 生成中…")
        self._rag_callback(self)

    def apply_rag_result(self, *, ok: bool, reply: str = "", notice: str = "", matches_hint: str = "") -> None:
        self._rag_running = False
        self._rag_btn.configure(state=tk.NORMAL)
        if ok and reply:
            self.reply_box.delete("1.0", tk.END)
            self.reply_box.insert("1.0", reply)
            hint = matches_hint or "已填入 RAG 建议回复"
            self._status_var.set(hint)
        else:
            self._status_var.set("RAG 未生成 · 请人工回复")
            if notice:
                messagebox.showinfo("RAG 提示", notice, parent=self)

    def _send(self) -> None:
        if self._sent:
            return
        text = self.reply_box.get("1.0", tk.END).strip()
        if not text:
            messagebox.showwarning("提示", "请输入回复内容后再发送", parent=self)
            return
        self._sent = True
        self.reply_box.configure(state=tk.DISABLED)
        self._send_btn.configure(state=tk.DISABLED)
        self._status_var.set("正在模拟打字发送…")
        self._on_result(text)


class AssistBotApp:
    def __init__(
        self,
        *,
        interval: float = 3.0,
        since: str = "2days",
        history_turns: int = 30,
        skip_names: frozenset[str] | None = None,
        chat_wait: float = 0.45,
        min_type_delay: float = 0.05,
        max_type_delay: float = 0.14,
        restore: bool = True,
        scroll_mode: str = "fast",
        rag_enabled: bool = True,
        llm_only: bool = False,
        master: tk.Misc | None = None,
        status_callback: Callable[[str], None] | None = None,
        reply_preview_callback: Callable[[str, list[dict[str, str]], list], None] | None = None,
    ) -> None:
        self.interval = interval
        self.since = since
        self.history_turns = max(1, int(history_turns))
        self.skip_names = skip_names or DEFAULT_SKIP_NAMES
        self.chat_wait = chat_wait
        self.min_type_delay = min_type_delay
        self.max_type_delay = max_type_delay
        self.restore = restore
        self.scroll_mode = scroll_mode if scroll_mode in ("fast", "full") else "fast"
        self.rag_enabled = rag_enabled
        self.llm_only = llm_only
        self._embedded = master is not None
        self._master = master
        self._status_callback = status_callback
        self._reply_preview_callback = reply_preview_callback

        self._task_queue: queue.Queue[ReplyTask | None] = queue.Queue()
        self._handled: dict[str, str] = {}
        self._sessions_checked: int = 0        # 本轮已检查的会话数（满 30 从头）
        self._checked_session_names: set[str] = set()  # 本轮已处理的会话名（含跳过项）
        self._pending_scroll_to_top: bool = False
        self._on_client_placed: Callable[[], None] | None = None
        self._sessions_per_round: int = 30
        self._scan_batch_size: int = 12        # 每轮连续检查的会话数
        self._scan_chat_wait: float = 0.05     # 扫描时打开会话的等待
        self._skip_scan_delay: float = 0.06    # 跳过/已回复后继续扫下一个的间隔
        self._running = True
        self._monitoring = False
        self._wx = None
        self._dialog_open = False
        self._awaiting_reply = False
        self._abort_send = threading.Event()
        self._active_dialog: ReplyDialog | None = None

        if not self._embedded:
            self.dock = WechatDock(on_toggle=self._on_dock_click)
            self.dock.on_quit = self.stop
        else:
            self.dock = None  # type: ignore[assignment]

        self._mouse_guard = MouseGuard()
        self._mouse_guard.start()

    def set_on_client_placed(self, callback: Callable[[], None] | None) -> None:
        """会话列表回顶完成后回调（用于嵌入模式下再吸附客户端，避免抢焦点）。"""
        self._on_client_placed = callback

    def _log(self, msg: str) -> None:
        """统一的状态输出：嵌入模式走 status_callback，独立模式走 dock 状态栏。"""
        if self._embedded and self._status_callback:
            self._status_callback(msg)
        elif self.dock is not None:
            self.dock.set_state(DockState.RUNNING, detail=msg)

    def _emit_reply_preview(self, contact: str, llm_context: list[dict[str, str]], matches: list) -> None:
        if not self._reply_preview_callback:
            return
        root = self._root()

        def show() -> None:
            if self._reply_preview_callback:
                self._reply_preview_callback(contact, llm_context, matches)

        root.after(0, show)

    def _on_dock_click(self) -> None:
        if self._monitoring or self._awaiting_reply or self._dialog_open:
            return
        self._start_monitoring(fresh=True)

    def _start_monitoring(self, *, fresh: bool = False) -> None:
        """fresh=True：服务启动/手动启动，回顶并从 0 开始；fresh=False：回复后继续当前轮次。"""
        if not self._running:
            return
        self._abort_send.clear()
        self._monitoring = True
        if fresh:
            self._sessions_checked = 0
            self._checked_session_names.clear()
            self._pending_scroll_to_top = True
            self._log("监控已启动 · 会话列表回顶后开始轮询")
        else:
            self._log(
                f"继续轮询 · 从 {self._sessions_checked + 1}/{self._sessions_per_round} 起"
            )
        self._mouse_guard.reset_baseline()
        self._mouse_guard.start()
        if self.dock is not None:
            self.dock.set_state(DockState.RUNNING, detail="监控中 · 扫描待回复")
            self.dock._place_on_wechat(force_show=False)

    def _resume_monitoring(self) -> None:
        """回复/跳过后恢复监控，不重置已查进度、不回顶。"""
        self._start_monitoring(fresh=False)

    def _scroll_sessions_to_top(
        self,
        *,
        log_msg: str | None = None,
        place_client_after: bool = False,
        reset_progress: bool = True,
    ) -> None:
        if reset_progress:
            self._sessions_checked = 0
            self._checked_session_names.clear()
        self._mouse_guard.set_automation_active(True)
        try:
            scroll_session_list_to_top(wx=self._wx, fast=True)
        except Exception as exc:
            self._log(f"会话列表回顶失败: {exc}")
        finally:
            self._mouse_guard.set_automation_active(False)
        if log_msg:
            self._log(log_msg)
        if self._wx is not None:
            try:
                sessions = self._wx.GetSession() or []
                if sessions:
                    top = (getattr(sessions[0], "name", None) or "").strip()
                    if top:
                        self._log(f"列表顶部: {top}")
            except Exception:
                pass
        if place_client_after and self._on_client_placed:
            root = self._root()
            root.after(0, self._on_client_placed)
            root.after(450, lambda: self._retry_scroll_after_client())

    def _retry_scroll_after_client(self) -> None:
        """客户端窗口吸附后二次回顶（避免抢焦点导致首次回顶无效）。"""
        if not self._monitoring or self._wx is None:
            return
        self._mouse_guard.set_automation_active(True)
        try:
            scroll_session_list_to_top(wx=self._wx, fast=True)
        except Exception as exc:
            self._log(f"二次回顶失败: {exc}")
        finally:
            self._mouse_guard.set_automation_active(False)
        try:
            sessions = self._wx.GetSession() or []
            if sessions:
                top = (getattr(sessions[0], "name", None) or "").strip()
                if top:
                    self._log(f"二次回顶完成 · 列表顶部: {top}")
        except Exception:
            pass

    def _on_mouse_move(self) -> None:
        pass  # 不再因鼠标移动暂停

    def _should_abort(self) -> bool:
        return self._abort_send.is_set()

    def _monitor_loop(self) -> None:
        while self._running:
            if not self._monitoring:
                time.sleep(0.05)
                continue

            if self._wx is None:
                try:
                    self._wx = connect_wxauto4(restore=self.restore)
                    self._log("已连接微信 · 监控中")
                except Exception as exc:
                    self._monitoring = False
                    self._log(f"连接失败: {exc} · 重试中")
                    if self.dock is not None:
                        self.dock.root.after(
                            0,
                            lambda: messagebox.showerror("连接失败", str(exc), parent=self.dock.root),
                        )
                    self._wx = None
                    time.sleep(1)
                    continue
                if self._pending_scroll_to_top:
                    self._pending_scroll_to_top = False
                    self._scroll_sessions_to_top(
                        log_msg="会话列表已回到顶部 · 开始轮询",
                        place_client_after=True,
                        reset_progress=False,
                    )
                    continue

            if self._pending_scroll_to_top:
                self._pending_scroll_to_top = False
                self._scroll_sessions_to_top(
                    log_msg="会话列表已回到顶部 · 开始轮询",
                    place_client_after=True,
                    reset_progress=False,
                )
                continue

            try:
                scan_result = self._scan_once()
            except Exception as exc:
                self._log(f"扫描异常: {exc}")
                scan_result = "idle"

            if not self._monitoring:
                time.sleep(0.05)
                continue

            # 跳过/已回复：短间隔继续扫；整轮无会话：用用户配置的轮询间隔
            delay = self.interval if scan_result == "idle" else self._skip_scan_delay
            end = time.time() + delay
            while self._monitoring and self._running and time.time() < end:
                time.sleep(0.02)

    def _reset_session_scan(self) -> None:
        """查满一轮后滚回会话列表顶部，从头再扫。"""
        self._scroll_sessions_to_top(log_msg="已检查 30 个会话 · 回到列表顶部重新轮询")

    def _scan_once(self) -> Literal["queued", "scanned", "idle"]:
        """连续检查多个会话；发现待回复则入队并返回 queued。"""
        assert self._wx is not None
        if self._awaiting_reply or self._dialog_open:
            return "idle"

        if self._sessions_checked >= self._sessions_per_round:
            self._reset_session_scan()
            return "scanned"

        stagnant_scrolls = 0
        max_stagnant = 8
        checked_this_tick = 0

        while checked_this_tick < self._scan_batch_size:
            if not self._monitoring or self._awaiting_reply:
                return "queued" if self._awaiting_reply else "scanned"

            if self._sessions_checked >= self._sessions_per_round:
                break

            self._mouse_guard.set_automation_active(True)
            try:
                sessions = self._wx.GetSession() or []
                if not sessions:
                    return "idle" if checked_this_tick == 0 else "scanned"

                raw_name = pick_next_unchecked_session(
                    sessions,
                    checked=self._checked_session_names,
                    skip_names=self.skip_names,
                )

                if raw_name is None:
                    sessions, progressed = advance_session_list_page(self._wx, sessions)
                    if not sessions:
                        return "scanned"
                    if not progressed:
                        stagnant_scrolls += 1
                        if stagnant_scrolls >= max_stagnant:
                            if self._sessions_checked < self._sessions_per_round:
                                self._log(
                                    f"列表已到底 · 已检查 "
                                    f"{self._sessions_checked}/{self._sessions_per_round}"
                                )
                            self._reset_session_scan()
                            return "scanned"
                    else:
                        stagnant_scrolls = 0
                    continue

                self._sessions_checked += 1
                checked_this_tick += 1
                self._log(
                    f"已查询联系人 {self._sessions_checked}/{self._sessions_per_round}"
                )

                item, skip_reason = inspect_personal_unreplied(
                    self._wx,
                    raw_name,
                    skip_names=self.skip_names,
                    chat_wait=self._scan_chat_wait,
                )
                if skip_reason == "self_last":
                    self._log(f"跳过 {raw_name} · 最后一条为自己发送")
                try:
                    focus_session_list(fast=True)
                except Exception:
                    pass
            except Exception as exc:
                self._log(f"扫描异常: {exc}")
                return "scanned"
            finally:
                self._mouse_guard.set_automation_active(False)

            if item is None:
                continue

            fp = _fingerprint(item.name, item.last_message)
            if self._handled.get(item.name) == fp:
                continue

            self._log(
                f"发现待回复: {item.name} · {self._sessions_checked}/{self._sessions_per_round}"
            )

            self._mouse_guard.set_automation_active(True)
            try:
                hist = fetch_chat_history(
                    self._wx,
                    item.name,
                    since=self.since,
                    max_turns=self.history_turns,
                    chat_wait=0,
                    scroll_mode=self.scroll_mode,  # type: ignore[arg-type]
                )
            finally:
                self._mouse_guard.set_automation_active(False)

            task = ReplyTask(
                name=hist.name,
                new_count=item.new_count,
                preview=item.last_message or item.preview,
                messages=hist.messages,
                fingerprint=fp,
            )
            self._awaiting_reply = True
            self._monitoring = False
            self._task_queue.put(task)
            self._log(f"待回复: {hist.name} · 生成回复中")
            return "queued"

        return "scanned"

    def _root(self) -> tk.Misc:
        """返回当前模式下的事件调度根控件。"""
        if self._embedded and self._master is not None:
            return self._master
        assert self.dock is not None
        return self.dock.root

    def _poll_queue(self) -> None:
        if not self._running:
            return
        root = self._root()
        if self._dialog_open:
            root.after(100, self._poll_queue)
            return
        try:
            task = self._task_queue.get_nowait()
        except queue.Empty:
            root.after(100, self._poll_queue)
            return

        if task is None:
            return

        self._dialog_open = True
        self._mouse_guard.pause()
        self._mouse_guard.set_automation_active(False)

        def worker() -> None:
            self._mouse_guard.set_automation_active(True)
            self._abort_send.clear()

            rag_text: str | None = None
            rag_err: str | None = None

            def on_before_llm(ctx: list[dict[str, str]], matches: list) -> None:
                self._emit_reply_preview(task.name, ctx, matches)

            if self.llm_only:
                # 全 LLM：检索知识库后由 LLM 自由生成（未命中仍回复）
                try:
                    from client.rag_service import generate_llm_only_reply

                    result = generate_llm_only_reply(
                        task.messages,
                        preview=task.preview,
                        on_before_llm=on_before_llm,
                        max_turns=self.history_turns,
                    )
                    if result.ok and result.reply:
                        rag_text = result.reply
                    else:
                        rag_err = result.notice
                except Exception as exc:
                    rag_err = f"LLM 生成失败: {exc}"
                if not rag_err and rag_text:
                    hit = len(result.matches) if result.ok else 0
                    self._log(f"全LLM生成(检索{hit}条): {rag_text[:30]}…")
            elif self.rag_enabled:
                # RAG 严格：须命中知识库才回复
                try:
                    from client.rag_service import generate_rag_reply

                    result = generate_rag_reply(
                        task.messages,
                        preview=task.preview,
                        on_before_llm=on_before_llm,
                        max_turns=self.history_turns,
                    )
                    if result.ok and result.reply:
                        rag_text = result.reply
                    else:
                        rag_err = result.notice
                except Exception as exc:
                    rag_err = f"RAG 生成失败: {exc}"
                if not rag_err and rag_text:
                    self._log(f"RAG生成: {rag_text[:30]}…")
            else:
                rag_err = "未开启任何回复模式"

            if rag_err:
                self._log(f"回复生成失败: {rag_err} · 跳过")
                self._mouse_guard.set_automation_active(False)

                def finish_skip() -> None:
                    self._dialog_open = False
                    self._awaiting_reply = False
                    self._handled[task.name] = task.fingerprint
                    self._resume_monitoring()
                    root.after(100, self._poll_queue)

                root.after(0, finish_skip)
                return

            if not rag_text:
                self._log("LLM 未生成回复 · 跳过")
                self._mouse_guard.set_automation_active(False)

                def finish_empty() -> None:
                    self._dialog_open = False
                    self._awaiting_reply = False
                    self._resume_monitoring()
                    self._handled[task.name] = task.fingerprint
                    root.after(100, self._poll_queue)

                root.after(0, finish_empty)
                return

            self._log(f"发送中: {task.name} · {rag_text[:30]}…")

            ok = False
            err: str | None = None
            try:
                ok = send_message_human(
                    self._wx,
                    task.name,
                    rag_text,
                    chat_wait=self.chat_wait,
                    min_delay=self.min_type_delay,
                    max_delay=self.max_type_delay,
                    should_abort=self._should_abort,
                )
            except Exception as exc:
                err = str(exc)
            finally:
                self._mouse_guard.set_automation_active(False)

            def finish() -> None:
                self._dialog_open = False
                self._awaiting_reply = False

                if not self._running:
                    root.after(100, self._poll_queue)
                    return

                if err:
                    self._handled[task.name] = task.fingerprint
                    self._log(f"发送失败: {err}")
                    self._resume_monitoring()
                elif not ok:
                    self._handled[task.name] = task.fingerprint
                    self._log("发送未完成 · 继续监控")
                    self._resume_monitoring()
                else:
                    self._handled[task.name] = task.fingerprint
                    self._resume_monitoring()
                    self._log(f"已发送: {task.name}")

                self._mouse_guard.reset_baseline()
                if self._monitoring:
                    self._mouse_guard.start()
                root.after(100, self._poll_queue)

            root.after(0, finish)

        threading.Thread(target=worker, daemon=True).start()

    def stop(self) -> None:
        self._running = False
        self._monitoring = False
        self._abort_send.set()
        self._mouse_guard.stop()
        self._task_queue.put(None)
        if self.dock is not None:
            self.dock.on_quit = None
            self.dock.destroy()
        if self._embedded and self._status_callback:
            self._status_callback("服务已停止")

    @property
    def is_running(self) -> bool:
        return self._running

    def start_embedded(self) -> None:
        """嵌入 cs_client 主窗口，不创建独立吸附框，直接启动监控。"""
        if not self._embedded or self._master is None:
            raise RuntimeError("start_embedded 需要传入 master 窗口")
        self._log("服务启动 · 正在连接微信…")
        worker = threading.Thread(target=self._monitor_loop, daemon=True)
        worker.start()
        self._start_monitoring(fresh=True)
        self._master.after(100, self._poll_queue)

    def run(self) -> None:
        if self._embedded:
            self.start_embedded()
            return
        self.dock.set_state(DockState.IDLE)
        worker = threading.Thread(target=self._monitor_loop, daemon=True)
        worker.start()
        self.dock.root.after(100, self._poll_queue)
        self.dock.run()


def run_assist_bot(
    *,
    interval: float = 3.0,
    since: str = "2days",
    history_turns: int = 30,
    skip_names: frozenset[str] | None = None,
    chat_wait: float = 0.45,
    min_type_delay: float = 0.05,
    max_type_delay: float = 0.14,
    restore: bool = True,
    scroll_mode: str = "fast",
    rag_enabled: bool = True,
    master: tk.Misc | None = None,
    status_callback: Callable[[str], None] | None = None,
) -> AssistBotApp:
    if history_turns < 1:
        raise ValueError("history_turns 必须 >= 1")
    app = AssistBotApp(
        interval=interval,
        since=since,
        history_turns=history_turns,
        skip_names=skip_names,
        chat_wait=chat_wait,
        min_type_delay=min_type_delay,
        max_type_delay=max_type_delay,
        restore=restore,
        scroll_mode=scroll_mode,
        rag_enabled=rag_enabled,
        master=master,
        status_callback=status_callback,
    )
    app.run()
    return app
