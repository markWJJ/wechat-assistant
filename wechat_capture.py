"""
获取微信 PC 客户端窗口句柄，并对当前窗口截图。

依赖：已登录的 Windows 版微信（WeChat.exe / Weixin.exe），且窗口未最小化效果更佳。

用法：
    python wechat_capture.py
    python wechat_capture.py -o screenshot.png
    python wechat_capture.py --list
"""

from __future__ import annotations

import argparse
import ctypes
import sys
import time
from datetime import datetime
from pathlib import Path

import psutil
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageGrab

# PrintWindow：Win8+ 可尝试渲染完整内容（部分 UWP/自绘窗口更有效）
PW_RENDERFULLCONTENT = 2
PW_CLIENTONLY = 1

# 恢复窗口时的默认比例（相对屏幕），避免固定 1200x800 裁切不全
DEFAULT_WINDOW_WIDTH_RATIO = 0.88
DEFAULT_WINDOW_HEIGHT_RATIO = 0.88
CAPTURE_SETTLE_SEC = 0.25


def _enable_dpi_awareness() -> None:
    """避免高 DPI 下 GetWindowRect 偏小、截图只截到左上角一块。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

WECHAT_PROCESS_NAMES = ("WeChat.exe", "Weixin.exe", "wechat.exe", "weixin.exe")

# 常见主窗口类名（3.9 / 4.x 可能不同，仅作辅助匹配）
WECHAT_CLASS_HINTS = (
    "WeChatMainWndForPC",
    "WeChatLoginWndForPC",
    "WeChat",
    "Weixin",
    "Qt51514QWindowIcon",
)

# 排除托盘、工具窗口等
EXCLUDED_CLASS_SUBSTR = (
    "Tray",
    "ToolSaveBits",
    "SystemMessageWindow",
)

WECHAT_TITLE_KEYWORDS = ("微信", "WeChat", "Weixin", "WeChat")


def _window_area(hwnd: int) -> int:
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        return max(0, right - left) * max(0, bottom - top)
    except Exception:
        return 0


def _get_window_info(hwnd: int) -> dict:
    title = win32gui.GetWindowText(hwnd)
    class_name = win32gui.GetClassName(hwnd)
    rect = win32gui.GetWindowRect(hwnd)
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    try:
        proc_name = psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        proc_name = ""
    return {
        "hwnd": hwnd,
        "title": title,
        "class_name": class_name,
        "rect": rect,
        "pid": pid,
        "process": proc_name,
        "area": _window_area(hwnd),
        "visible": bool(win32gui.IsWindowVisible(hwnd)),
    }


def find_wechat_processes() -> list[psutil.Process]:
    procs: list[psutil.Process] = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            if p.info["name"] in WECHAT_PROCESS_NAMES:
                procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return procs


def hwnds_for_pid(pid: int) -> list[int]:
    result: list[int] = []

    def _enum(hwnd: int, _: object) -> bool:
        if not win32gui.IsWindow(hwnd):
            return True
        _, found_pid = win32process.GetWindowThreadProcessId(hwnd)
        if found_pid == pid:
            result.append(hwnd)
        return True

    win32gui.EnumWindows(_enum, None)
    return result


def _is_excluded_window(class_name: str) -> bool:
    return any(s in class_name for s in EXCLUDED_CLASS_SUBSTR)


def _is_offscreen(rect: tuple[int, int, int, int]) -> bool:
    return rect[0] < -1000 or rect[1] < -1000


def restore_wechat_window(hwnd: int) -> None:
    """将最小化/移出屏幕的主窗口恢复到可见区域。"""
    if not win32gui.IsWindow(hwnd):
        return

    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)

    try:
        placement = win32gui.GetWindowPlacement(hwnd)
        # placement[1]=showCmd; placement[4]=normal position when minimized
        normal = placement[4]
        if normal and len(normal) == 4:
            left, top, right, bottom = normal
            w, h = right - left, bottom - top
            if w > 200 and h > 200:
                sw = ctypes.windll.user32.GetSystemMetrics(0)
                sh = ctypes.windll.user32.GetSystemMetrics(1)
                x = max(0, min(left, sw - w))
                y = max(0, min(top, sh - h))
                win32gui.MoveWindow(hwnd, x, y, w, h, True)
    except Exception:
        pass

    rect = win32gui.GetWindowRect(hwnd)
    if _is_offscreen(rect):
        sw = ctypes.windll.user32.GetSystemMetrics(0)
        sh = ctypes.windll.user32.GetSystemMetrics(1)
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        # 移出屏幕时 rect 不可信，用屏幕比例；否则保留用户原有窗口大小
        if w < 400 or h < 400:
            w = int(sw * DEFAULT_WINDOW_WIDTH_RATIO)
            h = int(sh * DEFAULT_WINDOW_HEIGHT_RATIO)
        x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2)
        win32gui.MoveWindow(hwnd, x, y, w, h, True)

    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass

    time.sleep(CAPTURE_SETTLE_SEC)


def pick_main_wechat_hwnd(pid: int | None = None) -> int | None:
    """从微信进程中选出最可能的主窗口句柄。"""
    pids: list[int] = []
    if pid is not None:
        pids = [pid]
    else:
        pids = [p.pid for p in find_wechat_processes()]

    if not pids:
        return None

    candidates: list[int] = []
    for p in pids:
        for hwnd in hwnds_for_pid(p):
            info = _get_window_info(hwnd)
            if _is_excluded_window(info["class_name"]):
                continue
            if info["area"] < 3000 and not info["visible"]:
                continue
            if any(k in info["title"] for k in WECHAT_TITLE_KEYWORDS) or any(
                h in info["class_name"] for h in WECHAT_CLASS_HINTS
            ):
                candidates.append(hwnd)

    if not candidates:
        return None

    def score(hwnd: int) -> tuple[int, int, int]:
        info = _get_window_info(hwnd)
        title_main = 2 if info["title"] in ("微信", "WeChat", "Weixin") else 0
        title_nick = 1 if info["title"] and title_main == 0 else 0
        class_bonus = 1 if "QWindowIcon" in info["class_name"] or any(
            h in info["class_name"] for h in WECHAT_CLASS_HINTS
        ) else 0
        visible_bonus = 1 if info["visible"] else 0
        return (title_main + title_nick + class_bonus + visible_bonus, info["area"])

    return max(candidates, key=score)


def find_wechat_hwnds_by_title() -> list[int]:
    """按标题枚举（未找到进程时的兜底）。"""
    found: list[int] = []

    def _enum(hwnd: int, _: object) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return True
        if any(k in title for k in ("微信", "WeChat", "Weixin", "WeChat")):
            if _window_area(hwnd) >= 200 * 200:
                found.append(hwnd)
        return True

    win32gui.EnumWindows(_enum, None)
    return found


def get_wechat_hwnd(pid: int | None = None) -> int:
    hwnd = pick_main_wechat_hwnd(pid)
    if hwnd:
        return hwnd

    by_title = find_wechat_hwnds_by_title()
    if by_title:
        return max(by_title, key=_window_area)

    raise RuntimeError(
        "未找到微信窗口。请确认：\n"
        "  1. 微信 PC 版已启动并登录\n"
        "  2. 窗口未完全最小化到托盘（可先点击任务栏图标显示主窗口）\n"
        "  3. 进程名为 WeChat.exe 或 Weixin.exe"
    )


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """窗口外框屏幕坐标 (left, top, right, bottom)。"""
    return win32gui.GetWindowRect(hwnd)


def _is_mostly_blank(img: Image.Image, threshold: float = 0.92) -> bool:
    """PrintWindow 失败时常得到大面积纯色图。"""
    gray = img.convert("L")
    hist = gray.histogram()
    total = sum(hist) or 1
    peak = max(hist) / total
    return peak >= threshold


def _capture_print_window(hwnd: int, width: int, height: int) -> Image.Image:
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    if not hwnd_dc:
        raise RuntimeError("GetWindowDC 失败")

    try:
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(bitmap)

        ok = False
        for flag in (PW_RENDERFULLCONTENT, 0, PW_CLIENTONLY):
            ok = bool(
                ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), flag)
            )
            if ok:
                break
        if not ok:
            save_dc.BitBlt((0, 0), (width, height), mfc_dc, (0, 0), win32con.SRCCOPY)

        bmp_info = bitmap.GetInfo()
        bmp_bits = bitmap.GetBitmapBits(True)
        img = Image.frombuffer(
            "RGB",
            (bmp_info["bmWidth"], bmp_info["bmHeight"]),
            bmp_bits,
            "raw",
            "BGRX",
            0,
            1,
        )

        win32gui.DeleteObject(bitmap.GetHandle())
        save_dc.DeleteDC()
        mfc_dc.DeleteDC()
        return img
    finally:
        win32gui.ReleaseDC(hwnd, hwnd_dc)


def _capture_screen_region(hwnd: int) -> Image.Image:
    """按屏幕可见区域截图，与肉眼所见一致（需窗口在前台、未被遮挡）。"""
    left, top, right, bottom = _window_rect(hwnd)
    return ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)


def capture_hwnd(
    hwnd: int,
    use_print_window: bool = True,
    method: str = "auto",
) -> Image.Image:
    """
    对指定 HWND 截图，返回 PIL Image。

    method:
        auto        - 优先 PrintWindow，异常或大面积空白时改用屏幕截取
        printwindow - 仅 PrintWindow（按当前 GetWindowRect 整窗，非固定裁剪框）
        screen      - 仅屏幕区域截取（推荐微信/Qt 窗口不全时使用）
    """
    if not win32gui.IsWindow(hwnd):
        raise ValueError(f"无效窗口句柄: {hwnd}")

    method = method.lower()
    restore_wechat_window(hwnd)

    left, top, right, bottom = _window_rect(hwnd)
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        raise RuntimeError(f"窗口尺寸异常: {width}x{height}")

    if method == "screen":
        return _capture_screen_region(hwnd)

    img_pw: Image.Image | None = None
    if method in ("auto", "printwindow") and use_print_window:
        img_pw = _capture_print_window(hwnd, width, height)

    if method == "printwindow" and img_pw is not None:
        return img_pw

    img_scr = _capture_screen_region(hwnd)

    if method == "auto" and img_pw is not None:
        # 屏幕图更大或 PrintWindow 近乎空白 → 用屏幕图
        if _is_mostly_blank(img_pw):
            return img_scr
        pw_pixels = img_pw.size[0] * img_pw.size[1]
        scr_pixels = img_scr.size[0] * img_scr.size[1]
        if scr_pixels > pw_pixels * 1.05:
            return img_scr
        return img_pw

    return img_scr


def list_wechat_windows() -> None:
    procs = find_wechat_processes()
    if not procs:
        print("未发现微信进程 (WeChat.exe / Weixin.exe)")
    else:
        print("微信进程:")
        for p in procs:
            print(f"  PID={p.pid}  name={p.name()}")

    print("\n候选窗口:")
    seen: set[int] = set()
    for p in procs:
        for hwnd in hwnds_for_pid(p.pid):
            if hwnd in seen:
                continue
            seen.add(hwnd)
            info = _get_window_info(hwnd)
            if info["area"] < 100 * 100:
                continue
            print(
                f"  HWND=0x{info['hwnd']:X} ({info['hwnd']})  "
                f"title={info['title']!r}  class={info['class_name']!r}  "
                f"size={info['rect'][2]-info['rect'][0]}x{info['rect'][3]-info['rect'][1]}  "
                f"visible={info['visible']}"
            )

    for hwnd in find_wechat_hwnds_by_title():
        if hwnd in seen:
            continue
        info = _get_window_info(hwnd)
        print(
            f"  [标题匹配] HWND=0x{info['hwnd']:X}  title={info['title']!r}  "
            f"class={info['class_name']!r}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="获取微信窗口句柄并截图")
    parser.add_argument("-o", "--output", help="截图保存路径（默认 outputs/wechat_时间戳.png）")
    parser.add_argument("--hwnd", type=lambda x: int(x, 0), help="指定句柄（十进制或 0x 十六进制）")
    parser.add_argument("--pid", type=int, help="指定微信进程 PID")
    parser.add_argument("--list", action="store_true", help="列出候选窗口后退出")
    parser.add_argument(
        "--no-print-window",
        action="store_true",
        help="等同 --method screen",
    )
    parser.add_argument(
        "--method",
        choices=("auto", "printwindow", "screen"),
        default="auto",
        help="截图方式：auto=自动；screen=屏幕区域（微信截不全时推荐）",
    )
    args = parser.parse_args()

    if args.list:
        list_wechat_windows()
        return 0

    hwnd = args.hwnd if args.hwnd is not None else get_wechat_hwnd(args.pid)
    restore_wechat_window(hwnd)
    info = _get_window_info(hwnd)

    print("微信窗口信息:")
    print(f"  句柄 HWND : 0x{hwnd:X}  (十进制 {hwnd})")
    print(f"  标题      : {info['title']}")
    print(f"  类名      : {info['class_name']}")
    print(f"  进程      : {info['process']} (PID {info['pid']})")
    print(f"  位置尺寸  : left={info['rect'][0]} top={info['rect'][1]} "
          f"width={info['rect'][2]-info['rect'][0]} height={info['rect'][3]-info['rect'][1]}")

    method = "screen" if args.no_print_window else args.method
    img = capture_hwnd(hwnd, use_print_window=(method != "screen"), method=method)
    print(f"  截图方式  : {method}  像素: {img.size[0]}x{img.size[1]}")

    if args.output:
        out = Path(args.output)
    else:
        out_dir = Path(__file__).resolve().parent / "outputs"
        out_dir.mkdir(exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = out_dir / f"wechat_{ts}.png"

    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    print(f"\n截图已保存: {out.resolve()}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        print(f"错误: {e}", file=sys.stderr)
        raise SystemExit(1) from e
