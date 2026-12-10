#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dsh-screen-recorder: 小范围录屏（GDI BitBlt + ffmpeg 管道）。

交互模式:  python recorder.py
           拖一个框 -> 回车开始 -> 屏幕上出现控制条（暂停 / 结束 / 取消）
自测模式:  python recorder.py --box 100,100,800,500 --duration 5
"""
import argparse
import ctypes
import datetime
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

OUT_W, OUT_H, FPS = 1280, 720, 30


def _find_ffmpeg():
    """找 ffmpeg：环境变量 > PATH > 插件目录 ./tools/ffmpeg/bin。找不到返回 None。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cand = [
        os.environ.get("DSH_FFMPEG"),
        shutil.which("ffmpeg"),
        os.path.join(here, "tools", "ffmpeg", "bin", "ffmpeg.exe"),
        os.path.join(os.path.dirname(here), "tools", "ffmpeg", "bin", "ffmpeg.exe"),
    ]
    for c in cand:
        if c and os.path.isfile(c):
            return c
    return None


FFMPEG = _find_ffmpeg()
DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads", "录屏")
RUNDIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP", "."), "dsh-screen-recorder")
WORK = os.environ.get("DSH_RECORDER_WORK") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "recordings"
)
os.makedirs(RUNDIR, exist_ok=True)
STATE = os.path.join(RUNDIR, "state.json")
STOP = os.path.join(RUNDIR, "stop")

BG = "#101418"
FG = "#e6edf6"
ACC = "#4fd1c5"
RED = "#f28b82"


class BI(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def _init_dpi():
    """Tk 在 150% 缩放下不是 DPI-aware 时，winfo 坐标与鼠标物理坐标错位，
    按钮点击会落到错误控件上（表现为“点了没反应”）。启动时设成 aware，
    再按缩放系数放大控件尺寸，视觉不变、坐标自洽。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _dpi_scale():
    try:
        dpi = ctypes.windll.user32.GetDpiForSystem()
    except Exception:
        dpi = 96
    return max(1.0, dpi / 96.0)


_init_dpi()
SCALE = _dpi_scale()


def plan_output(w, h, alpha=False):
    """按框的原比例算出输出尺寸：最长边不超过 1280×720，宽高取偶数。

    800×600 → 960×720；1920×1080 → 1280×720；1920×200 → 1280×134。
    输出画布就是这个尺寸，所以内容铺满、不留黑边，也不裁掉框里的东西。

    透明模式例外：画布固定 1280×720，框比例不是 16:9 时框外那块留白 alpha=0，
    方便把成片叠到别的视频/画面上（"透明"的意义就在这里）。
    """
    if alpha:
        return OUT_W, OUT_H
    s = min(OUT_W / max(1, w), OUT_H / max(1, h))
    ow = max(2, int(round(w * s / 2.0)) * 2)
    oh = max(2, int(round(h * s / 2.0)) * 2)
    return ow, oh


class Grabber:
    """把屏幕上的一块矩形等比缩放进输出尺寸，完整显示、不裁切。

    输出尺寸由开录时的框比例决定（plan_output），框里有什么就录什么；
    录制中自由改框时比例可能对不上，此时按原比例缩放居中、空出来的地方填黑。
    """

    def __init__(self, out_w, out_h):
        self.u = ctypes.windll.user32
        self.g = ctypes.windll.gdi32
        self.src = self.u.GetDC(0)
        self.mem = self.g.CreateCompatibleDC(self.src)
        bi = BI()
        bi.biSize = ctypes.sizeof(BI)
        bi.biWidth = out_w
        bi.biHeight = -out_h
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0
        self.bits = ctypes.c_void_p()
        self.bmp = self.g.CreateDIBSection(
            self.src, ctypes.byref(bi), 0, ctypes.byref(self.bits), None, 0
        )
        self.g.SelectObject(self.mem, self.bmp)
        self.w, self.h = out_w, out_h
        self.buf = ctypes.create_string_buffer(out_w * out_h * 4)

    def grab(self, x, y, w, h):
        # 等比缩放、完整塞进画布（contain）：不裁内容、不拉伸、不改原比例。
        # 框比例 == 画布比例时正好铺满；录制中自由改框导致比例不一致时，
        # 空出来的地方填黑（视频里的"透明"就是黑，mp4 不带 alpha 通道）。
        sx = self.w / max(1, w)
        sy = self.h / max(1, h)
        scale = min(sx, sy)
        tw = max(2, int(round(w * scale)))
        th = max(2, int(round(h * scale)))
        ox = (self.w - tw) // 2
        oy = (self.h - th) // 2
        if ox > 0 or oy > 0:
            self.g.PatBlt(self.mem, 0, 0, self.w, self.h, 0x00000042)  # BLACKNESS
        self.g.SetStretchBltMode(self.mem, 3)
        self.g.StretchBlt(self.mem, ox, oy, tw, th, self.src, x, y, w, h, 0x00CC0020)
        ctypes.memmove(self.buf, self.bits, self.w * self.h * 4)
        return self.buf.raw

    def close(self):
        try:
            self.g.DeleteObject(self.bmp)
            self.g.DeleteDC(self.mem)
            self.u.ReleaseDC(0, self.src)
        except Exception:
            pass


_TK = {"root": None}


def tk_root():
    import tkinter as tk

    if _TK["root"] is None:
        r = tk.Tk()
        r.withdraw()
        _TK["root"] = r
    return _TK["root"]


def write_state(**kw):
    kw.setdefault("pid", os.getpid())
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(kw, f, ensure_ascii=False)
    except Exception:
        pass


def is_stop_requested():
    if os.path.exists(STOP):
        try:
            os.remove(STOP)
        except OSError:
            pass
        return True
    u = ctypes.windll.user32
    return bool(u.GetAsyncKeyState(0x78) & 0x8000)  # F9


# ---- 界面偏好：控制条字号倍率（A- / A+ 调节，落盘到 config.json，下次沿用） ----
CONFIG = os.path.join(RUNDIR, "config.json")
UI_SCALE_MIN, UI_SCALE_MAX, UI_SCALE_STEP = 0.8, 2.0, 0.1


def load_ui_scale():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            v = float(json.load(f).get("uiFontScale", 1.0))
        return round(min(UI_SCALE_MAX, max(UI_SCALE_MIN, v)), 2)
    except Exception:
        return 1.0


def save_ui_scale(v):
    try:
        os.makedirs(RUNDIR, exist_ok=True)
        data = {}
        if os.path.exists(CONFIG):
            try:
                with open(CONFIG, encoding="utf-8") as f:
                    data = json.load(f) or {}
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}
        data["uiFontScale"] = round(float(v), 2)
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("CONFIG-WARN", e)


class Hotkeys:
    """录制中改框：Ctrl+PageUp/PageDown 缩放，Ctrl+方向键 平移。"""

    def __init__(self):
        self.u = ctypes.windll.user32
        self.last = {}

    def _edge(self, vk):
        now = bool(self.u.GetAsyncKeyState(vk) & 0x8000)
        was = self.last.get(vk, False)
        self.last[vk] = now
        return now and not was

    def apply(self, box):
        if not (self.u.GetAsyncKeyState(0x11) & 0x8000):
            return False
        x, y, w, h = box
        changed = False
        if self._edge(0x21):
            nw, nh = max(160, int(w / 1.06)), max(90, int(h / 1.06))
            x, y = x + (w - nw) // 2, y + (h - nh) // 2
            w, h = nw, nh
            changed = True
        if self._edge(0x22):
            nw, nh = min(1920, int(w * 1.06)), min(1080, int(h * 1.06))
            x, y = max(0, x - (nw - w) // 2), max(0, y - (nh - h) // 2)
            w, h = nw, nh
            changed = True
        step = 10
        if self._edge(0x25):
            x = max(0, x - step); changed = True
        if self._edge(0x26):
            y = max(0, y - step); changed = True
        if self._edge(0x27):
            x = min(1920 - w, x + step); changed = True
        if self._edge(0x28):
            y = min(1080 - h, y + step); changed = True
        if changed:
            box[:] = [x, y, w, h]
        return changed


class ControlBar:
    """录制中的悬浮控制条：计时 / 锁定 / 暂停 / 结束 / 取消。整个窗口放在选框外，不会被录进去。

    字号可调：条上「A-」「A+」按 0.1 步进放大缩小（0.8–2.0 倍），倍率写进 config.json，
    下次录制沿用；调字号时控制条按内容重新量宽高，不会把字裁掉。
    """

    W, H = int(800 * SCALE), int(58 * SCALE)

    def __init__(self, box):
        import tkinter as tk

        self.tk = tk
        self.root = tk_root()
        self.box = box
        self.fs = load_ui_scale()
        self.win = tk.Toplevel(self.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BG)
        self.action = None
        self.paused = False
        self.closed = False
        self.locked = False
        self._down = False
        self._hit = None
        self._drag0 = None
        self._tk_seen = 0.0
        self._box0 = None

        x, y, w, h = box
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        bx, by = x, y + h + 10
        if by + self.H > sh:
            by = y - self.H - 10
        if by < 0:
            by = min(max(0, y + h + 10), sh - self.H)
        bx = min(max(0, bx), sw - self.W)
        self.win.geometry(f"{self.W}x{self.H}+{bx}+{by}")

        s = SCALE * self.fs
        body = tk.Frame(self.win, bg=BG, padx=int(10 * s), pady=int(8 * s))
        body.pack(fill="both", expand=True)
        self.body = body
        self.btn_stop = self._btn(body, "结束", self.stop)
        self.btn_stop.pack(side="right", padx=(6, 0))
        self.btn_pause = self._btn(body, "暂停", self.toggle_pause)
        self.btn_pause.pack(side="right", padx=(6, 0))
        self.btn_cancel = self._btn(body, "取消", self.cancel)
        self.btn_cancel.pack(side="right", padx=(6, 0))
        self.btn_lock = self._btn(body, "锁定", self.toggle_lock)
        self.btn_lock.pack(side="right", padx=(6, 0))
        self.btn_plus = self._btn(body, "A+", lambda: self.adjust_scale(+UI_SCALE_STEP), small=True)
        self.btn_plus.pack(side="right", padx=(6, 0))
        self.btn_minus = self._btn(body, "A-", lambda: self.adjust_scale(-UI_SCALE_STEP), small=True)
        self.btn_minus.pack(side="right", padx=(6, 0))
        self.dot = tk.Label(body, text="●", fg=RED, bg=BG, font=("Microsoft YaHei", int(14 * s), "bold"))
        self.dot.pack(side="left")
        self.lbl = tk.Label(body, text="REC 00:00", fg=FG, bg=BG,
                            font=("Microsoft YaHei", int(11 * s)), anchor="w")
        self.lbl.pack(side="left", fill="x", expand=True, padx=(2, 8))
        for w_ in (body, self.lbl, self.dot):
            w_.bind("<ButtonPress-1>", self._drag_start)
            w_.bind("<B1-Motion>", self._drag_move)
            w_.bind("<ButtonRelease-1>", self._drag_end)
        self.win.update_idletasks()
        self.root.update()
        self._fit()

    def _fit(self):
        """按当前字号把窗口量成内容大小，并重新贴到框下方（放不下就翻到上方）。"""
        try:
            self.win.update_idletasks()
            reqw = self.win.winfo_reqwidth()
            reqh = self.win.winfo_reqheight()
        except Exception:
            return
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        # 宽度跟内容走（字号小时不必留一大片空白），下限只保证 A- / A+ / 锁定 / 取消 / 暂停 / 结束 排得下
        self.W = min(sw, max(int(420 * SCALE), reqw))
        self.H = max(int(58 * SCALE), reqh)
        x, y, w, h = self.box
        bx = min(max(0, x), sw - self.W)
        by = y + h + 10
        if by + self.H > sh:
            by = y - self.H - 10
        if by < 0:
            by = min(max(0, y + h + 10), sh - self.H)
        self.win.geometry(f"{self.W}x{self.H}+{bx}+{by}")

    def adjust_scale(self, delta):
        """A- / A+：调字号倍率，立即生效并记住（下次录制沿用）。"""
        self.fs = round(min(UI_SCALE_MAX, max(UI_SCALE_MIN, self.fs + delta)), 2)
        save_ui_scale(self.fs)
        s = SCALE * self.fs
        try:
            self.body.configure(padx=int(10 * s), pady=int(8 * s))
            self.dot.configure(font=("Microsoft YaHei", int(14 * s), "bold"))
            self.lbl.configure(font=("Microsoft YaHei", int(11 * s)))
            for b in (self.btn_lock, self.btn_cancel, self.btn_pause, self.btn_stop):
                b.configure(font=("Microsoft YaHei", int(10 * s)),
                            padx=int(12 * s), pady=int(4 * s))
            for b in (self.btn_minus, self.btn_plus):
                b.configure(font=("Microsoft YaHei", int(10 * s)),
                            padx=int(5 * s), pady=int(4 * s))
        except Exception:
            pass
        self._fit()

    def _btn_rects(self):
        out = {}
        for name, wid in (("lock", self.btn_lock), ("cancel", self.btn_cancel),
                          ("pause", self.btn_pause), ("stop", self.btn_stop)):
            try:
                x0 = wid.winfo_rootx(); y0 = wid.winfo_rooty()
                out[name] = (x0, y0, x0 + wid.winfo_width(), y0 + wid.winfo_height())
            except Exception:
                pass
        return out

    def poll(self):
        """兜底轮询：只有在 Tk 收不到鼠标事件时才接管（detached 启动的旧环境）。
        Tk 事件正常时由控件自身的 command 处理，这里让路，避免一次点击被派发两遍
        （toggle_pause 被调用两次会互相抵消，表现为「点了没反应」）。"""
        if time.time() - getattr(self, "_tk_seen", 0.0) < 2.0:
            self._down = False
            self._hit = None
            self._drag0 = None
            return
        u = ctypes.windll.user32
        pt = wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        mx, my = pt.x, pt.y
        down = bool(u.GetAsyncKeyState(0x01) & 0x8000)
        wx, wy = self.win.winfo_rootx(), self.win.winfo_rooty()
        ww, wh = self.win.winfo_width(), self.win.winfo_height()
        inside = wx <= mx < wx + ww and wy <= my < wy + wh
        now = time.time()
        if now - getattr(self, "_dbg_t", 0.0) > 0.25:
            self._dbg_t = now
            try:
                with open(os.path.join(RUNDIR, "poll.log"), "a", encoding="utf-8") as f:
                    f.write("%.2f cur=%s,%s down=%s inside=%s win=%s,%s,%s,%s hit=%s\\n"
                            % (now, mx, my, down, inside, wx, wy, ww, wh, self._hit))
            except Exception:
                pass
        if down and not self._down:
            self._down = True
            self._hit = None
            if inside:
                for name, (x0, y0, x1, y1) in self._btn_rects().items():
                    if x0 <= mx < x1 and y0 <= my < y1:
                        self._hit = name
                        break
                if self._hit is None and not self.locked:
                    self._drag0 = (mx, my, list(self.box))
        elif down and self._down:
            if self._hit:
                r = self._btn_rects().get(self._hit)
                if r and not (r[0] <= mx < r[2] and r[1] <= my < r[3]):
                    self._hit = None
            elif self._drag0:
                b0 = self._drag0[2]
                self.box[0] = b0[0] + (mx - self._drag0[0])
                self.box[1] = b0[1] + (my - self._drag0[1])
                self.win.geometry(f"{self.W}x{self.H}+{self.box[0]}+{self.box[1] + self.box[3] + 10}")
        elif not down and self._down:
            self._down = False
            hit = self._hit
            self._hit = None
            self._drag0 = None
            if hit:
                fn = {"lock": self.toggle_lock, "cancel": self.cancel,
                      "pause": self.toggle_pause, "stop": self.stop}.get(hit)
                if fn:
                    fn()

    def _btn(self, parent, text, cmd, small=False):
        s = SCALE * self.fs
        b = self.tk.Button(
            parent, text=text, command=cmd, bg="#1b2530", fg=FG,
            activebackground="#243242", activeforeground="#ffffff",
            relief="flat", bd=0, padx=int((5 if small else 12) * s), pady=int(4 * s),
            font=("Microsoft YaHei", int(10 * s)),
        )
        b.bind("<Button-1>", self._note_tk, add="+")
        return b

    def _note_tk(self, _e=None):
        self._tk_seen = time.time()

    def toggle_lock(self):
        self.locked = not self.locked
        self.btn_lock.config(text="解锁" if self.locked else "锁定",
                             bg=ACC if self.locked else "#1b2530",
                             fg="#0b1017" if self.locked else FG)

    def _drag_start(self, e):
        if self.locked:
            return
        self._drag0 = (e.x_root, e.y_root)
        self._box0 = list(self.box)

    def _drag_move(self, e):
        if self.locked or not self._drag0:
            return
        x, y, w, h = self._box0
        dx = e.x_root - self._drag0[0]
        dy = e.y_root - self._drag0[1]
        nx = min(max(0, x + dx), 1920 - w)
        ny = min(max(0, y + dy), 1080 - h)
        self.box[:] = [nx, ny, w, h]
        by = ny + h + 10
        if by + self.H > 1080:
            by = ny - self.H - 10
        self.win.geometry(f"{self.W}x{self.H}+{min(max(0, nx), 1920 - self.W)}+{min(max(0, by), 1080 - self.H)}")

    def _drag_end(self, _e):
        self._drag0 = None
        self._box0 = None

    def toggle_pause(self):
        self.paused = not self.paused
        self.btn_pause.config(text="继续" if self.paused else "暂停")
        self.action = "pause" if self.paused else "resume"

    def stop(self):
        self.action = "stop"

    def cancel(self):
        self.action = "cancel"

    def update(self, active_sec, box, paused, out_size=None):
        self.paused = paused
        m, s = divmod(int(active_sec), 60)
        tag = "已暂停" if paused else "REC"
        arrow = f"→{out_size[0]}×{out_size[1]}" if out_size else ""
        self.lbl.config(text=f"{tag} {m:02d}:{s:02d}  {box[2]}×{box[3]}{arrow}")
        self.dot.config(fg="#f0c674" if paused else RED)
        try:
            self.win.update()
        except Exception as e:
            try:
                with open(os.path.join(RUNDIR, "ui-err.log"), "a", encoding="utf-8") as f:
                    f.write("UPDATE %r\n" % (e,))
            except Exception:
                pass

    def status(self, text, color=ACC, hold=2.6):
        try:
            self.lbl.config(text=text, fg=color)
            self.btn_pause.config(state="disabled")
            self.btn_stop.config(state="disabled")
            self.btn_cancel.config(state="disabled")
            t0 = time.time()
            while time.time() - t0 < hold:
                self.win.update()
                time.sleep(0.05)
        except Exception:
            pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.win.destroy()
            self.root.update_idletasks()
        except Exception:
            pass


class Outline:
    """录制区域外侧的 4 条细线：让用户一直看得见录的是哪一块（在选框外，不会被录进去）。"""

    def __init__(self, x, y, w, h):
        import tkinter as tk

        self.tk = tk
        self.root = tk_root()
        self.wins = []
        self.specs = []
        for wx, wy, ww, wh in self._specs(x, y, w, h):
            if wx < -3 or wy < -3:
                continue
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=ACC)
            win.geometry(f"{max(1, ww)}x{max(1, wh)}+{max(0, wx)}+{max(0, wy)}")
            self.wins.append(win)
            self.specs.append((wx, wy, ww, wh))
        self.root.update()

    @staticmethod
    def _specs(x, y, w, h):
        return [(x - 2, y - 4, w + 4, 2), (x - 2, y + h + 2, w + 4, 2),
                (x - 4, y, 2, h), (x + w + 2, y, 2, h)]

    def move(self, x, y, w, h):
        for win, (wx, wy, ww, wh) in zip(self.wins, self._specs(x, y, w, h)):
            try:
                win.geometry(f"{max(1, ww)}x{max(1, wh)}+{max(0, wx)}+{max(0, wy)}")
            except Exception:
                pass

    def close(self):
        for win in self.wins:
            try:
                win.destroy()
            except Exception:
                pass
        self.wins = []


class ResizeHandles:
    """录屏框的 8 个拖拽把手（4 边 + 4 角）。全部贴在框外侧，不会被录进画面。

    宽高自由改、不锁比例：开录时定下的输出画布在整段录制里不变，框拉成别的
    比例就由 Grabber 拉伸铺满 —— 不裁内容、不留黑边。
    """

    BAND = 8
    CORNER = 18
    MIN_W = 160
    MIN_H = 90

    def __init__(self, box, on_change):
        import tkinter as tk

        self.tk = tk
        self.root = tk_root()
        self.box = box          # 与主循环共享同一个 list，拖动时直接改
        self.on_change = on_change
        self.parts = []
        self._drag = None
        self._build()

    def _spec(self, box):
        x, y, w, h = box
        b, c = self.BAND, self.CORNER
        return [
            ("n", x + c, y - b, max(1, w - 2 * c), b, "sb_v_double_arrow"),
            ("s", x + c, y + h, max(1, w - 2 * c), b, "sb_v_double_arrow"),
            ("w", x - b, y + c, b, max(1, h - 2 * c), "sb_h_double_arrow"),
            ("e", x + w, y + c, b, max(1, h - 2 * c), "sb_h_double_arrow"),
            ("nw", x - c, y - c, c, c, "size_nw_se"),
            ("ne", x + w, y - c, c, c, "size_ne_sw"),
            ("sw", x - c, y + h, c, c, "size_ne_sw"),
            ("se", x + w, y + h, c, c, "size_nw_se"),
        ]

    def _build(self):
        for edge, gx, gy, gw, gh, cur in self._spec(self.box):
            win = self.tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", 0.45)
            except Exception:
                pass
            win.configure(bg=ACC, cursor=cur)
            win.geometry(f"{gw}x{gh}+{max(0, gx)}+{max(0, gy)}")
            win.bind("<Button-1>", lambda e, d=edge: self._press(e, d))
            win.bind("<B1-Motion>", self._move)
            win.bind("<ButtonRelease-1>", self._release)
            self.parts.append((win, edge))
        self.root.update()

    def _press(self, e, edge):
        self._drag = (edge, e.x_root, e.y_root, list(self.box))

    def _move(self, e):
        if not self._drag:
            return
        edge, sx, sy, b0 = self._drag
        dx, dy = e.x_root - sx, e.y_root - sy
        x, y, w, h = b0
        if "w" in edge:
            nx = min(max(0, x + dx), x + w - self.MIN_W)
            w = (x + w) - nx
            x = nx
        if "e" in edge:
            w = max(self.MIN_W, min(w + dx, 1920 - x))
        if "n" in edge:
            ny = min(max(0, y + dy), y + h - self.MIN_H)
            h = (y + h) - ny
            y = ny
        if "s" in edge:
            h = max(self.MIN_H, min(h + dy, 1080 - y))
        # 只改 box；把手的重排交给主循环每帧做（鼠标事件可能 100+ 次/秒，
        # 每次都 SetWindowPos 十个 topmost 窗口会把合成器压出撕裂/残影）
        self.box[:] = self._clamp(x, y, w, h)

    def _clamp(self, x, y, w, h):
        """只保证不越界、不小于最小值；宽高各自独立，不按比例修正。"""
        w = min(max(w, self.MIN_W), 1920.0)
        h = min(max(h, self.MIN_H), 1080.0)
        x = min(max(0.0, x), 1920 - w)
        y = min(max(0.0, y), 1080 - h)
        return [int(round(x)), int(round(y)),
                max(2, int(round(w))), max(2, int(round(h)))]

    def _release(self, _e=None):
        self._drag = None
        # 松手时补齐一次：拖动过程中重排由主循环负责，这里保证最终位置精确对齐
        self.on_change(self.box)

    def move(self, box=None):
        b = box or self.box
        spec = {e: (gx, gy, gw, gh) for e, gx, gy, gw, gh, _cur in self._spec(b)}
        for win, edge in self.parts:
            if edge not in spec:
                continue
            gx, gy, gw, gh = spec[edge]
            try:
                win.geometry(f"{gw}x{gh}+{max(0, gx)}+{max(0, gy)}")
            except Exception:
                pass

    def close(self):
        for win, _ in self.parts:
            try:
                win.destroy()
            except Exception:
                pass
        self.parts = []


def _relayout(bar, outline, handles, box):
    x, y, w, h = box
    if outline:
        outline.move(*box)
    if handles:
        handles.move(box)
    if bar:
        try:
            sw = bar.root.winfo_screenwidth()
            sh = bar.root.winfo_screenheight()
            bar.win.geometry(
                f"{bar.W}x{bar.H}+{min(max(0, x), sw - bar.W)}"
                f"+{min(max(0, y + h + 10), sh - bar.H)}"
            )
        except Exception:
            pass


def record(box, duration=None, ui=True, auto_test=False):
    if not FFMPEG:
        raise SystemExit(
            "找不到 ffmpeg：把 ffmpeg.exe 放进 PATH，"
            "或设置环境变量 DSH_FFMPEG 指向它，或放在插件目录 tools\\ffmpeg\\bin\\ffmpeg.exe"
        )
    box = list(box)
    x, y, w, h = box
    os.makedirs(WORK, exist_ok=True)
    os.makedirs(DOWNLOADS, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    # 透明模式：留白（contain 的空白区）alpha=0，成品走 QuickTime Animation(mov)，
    # 因为 mp4/H.264 的 yuv420p 没有 alpha 通道——"透明"在 mp4 里只能是黑色。
    alpha = os.environ.get("DSH_RECORDER_ALPHA") == "1"
    ext = ".mov" if alpha else ".mkv"
    mkv = os.path.join(WORK, f"rec-{stamp}{ext}")   # 直录文件；alpha 模式下它本身就是成品
    mp4 = os.path.join(WORK, f"rec-{stamp}.mp4")    # 转封装成品（仅非 alpha）

    out_w, out_h = plan_output(w, h, alpha)
    grab = Grabber(out_w, out_h)
    # ffmpeg 的报错必须留下来：写不进去时（磁盘权限/路径非法）它会立刻退出，
    # 只吞掉 stderr 就会录出 0 帧还报「成功」。这里落到文件，失败时贴进结果。
    err_log = os.path.join(WORK, "ffmpeg-err.log")
    err_fp = None
    err_text = ""
    try:
        err_fp = open(err_log, "w+", encoding="utf-8", errors="replace")
    except OSError as e:
        print("ERRLOG-WARN", e)
    # qtrle(QuickTime Animation)带 alpha，体积比 H.264 大一个量级，换来的是"真透明"；
    # 非 alpha 仍走 libx264 + yuv420p（体积小、兼容性好）。
    enc = (
        ["-c:v", "qtrle", "-pix_fmt", "argb"]
        if alpha
        else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    )
    proc = subprocess.Popen(
        [FFMPEG, "-y", "-loglevel", "error",
         "-f", "rawvideo", "-pixel_format", "bgra",
         "-video_size", f"{out_w}x{out_h}", "-framerate", str(FPS), "-i", "-",
         *enc, mkv],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=err_fp if err_fp else subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    write_state(state="recording", started=time.time(), out=(mkv if alpha else mp4), box=[x, y, w, h],
                out_size=[out_w, out_h], fps=FPS, alpha=alpha)

    # ffmpeg 的 stdin 写可能阻塞（编码跟不上/磁盘压力），绝不能让主线程卡在写管道上，
    # 否则 Tk 事件循环停摆，控制条按钮看起来"没反应"。用有界队列 + 写线程，满了丢帧。
    frames_q = queue.Queue(maxsize=12)

    def _writer():
        while True:
            item = frames_q.get()
            if item is None:
                return
            try:
                proc.stdin.write(item)
            except Exception:
                return

    wt = threading.Thread(target=_writer, name="ffmpeg-writer", daemon=True)
    wt.start()

    bar = outline = handles = None
    if ui:
        try:
            bar = ControlBar(box)
            outline = Outline(x, y, w, h)
            handles = ResizeHandles(box, lambda b: _relayout(bar, outline, handles, b))
        except Exception as e:
            print("UI-WARN", e)
    if os.environ.get("DSH_REC_DEBUG"):
        import faulthandler
        faulthandler.dump_traceback_later(8, repeat=True)
        print("DBG loop-start", flush=True)
    hk = Hotkeys()
    start = time.time()
    active = 0.0
    frames = 0
    paused = False
    discard = False
    prev_box = tuple(box)
    try:
        while True:
            t0 = time.perf_counter()
            hk.apply(box)
            if proc.poll() is not None:
                # ffmpeg 已经退出（最常见：输出路径写不进去）。再转下去只会录到空，
                # 直接收尾，让后面的错误分支把原因说出来。
                break
            if tuple(box) != prev_box:
                prev_box = tuple(box)
                _relayout(bar, outline, handles, box)
            if bar:
                bar.update(active, box, paused, (out_w, out_h))
                bar.poll()
                act = bar.action
                bar.action = None
                if act == "pause":
                    paused = True
                elif act == "resume":
                    paused = False
                elif act == "stop":
                    break
                elif act == "cancel":
                    discard = True
                    break
            if duration and time.time() - start >= duration:
                break
            if is_stop_requested():
                break
            if auto_test:
                t = time.time() - start
                if 1.2 <= t < 2.2 and not paused:
                    paused = True
                    if bar:
                        bar.btn_pause.config(text="继续")
                elif 2.2 <= t < 3.5 and paused:
                    paused = False
                    if bar:
                        bar.btn_pause.config(text="暂停")
                elif t >= 3.5:
                    break
            if paused:
                time.sleep(1.0 / FPS)
                continue
            x, y, w, h = box
            try:
                frames_q.put_nowait(grab.grab(x, y, w, h))
            except queue.Full:
                time.sleep(1.0 / FPS)
                continue
            frames += 1
            active += 1.0 / FPS
            dt = 1.0 / FPS - (time.perf_counter() - t0)
            if dt > 0:
                time.sleep(dt)
    finally:
        if os.environ.get("DSH_REC_DEBUG"):
            print("DBG loop-end", round(time.time() - start, 2), "frames", frames, flush=True)
        try:
            frames_q.put_nowait(None)
        except queue.Full:
            pass
        wt.join(timeout=10)
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=20)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if os.environ.get("DSH_REC_DEBUG"):
            print("DBG ffmpeg-done", round(time.time() - start, 2), flush=True)
        grab.close()
        if outline:
            outline.close()
        if handles:
            handles.close()
        # 收尾时把 ffmpeg 的 stderr 读出来：写不进去时全靠它说明原因
        if err_fp:
            try:
                err_fp.flush()
                err_fp.seek(0)
                err_text = err_fp.read().strip()
                err_fp.close()
            except OSError:
                pass
        final = None
        if not discard and os.path.exists(mkv) and os.path.getsize(mkv) > 0:
            if alpha:
                src = mkv  # qtrle/mov 直录即成品，不再转封装（转封装会丢 alpha 的兼容性）
            else:
                subprocess.run(
                    [FFMPEG, "-y", "-loglevel", "error", "-i", mkv, "-c", "copy",
                     "-movflags", "+faststart", mp4],
                    check=False,
                )
                try:
                    os.remove(mkv)
                except OSError:
                    pass
                src = mp4
            if os.path.exists(src) and os.path.getsize(src) > 0:
                final = os.path.join(DOWNLOADS, os.path.basename(src))
                try:
                    shutil.copy2(src, final)
                except Exception as e:
                    print("COPY-WARN", e)
                    final = src
        if discard:
            for p in (mkv, mp4):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if bar:
            if discard:
                bar.status("已取消，文件已删除", "#c9d3df", hold=1.8)
            elif final:
                bar.status(f"已保存 {os.path.basename(final)}", ACC, hold=2.6)
            elif err_text:
                bar.status("录制失败：写不进文件", "#e06c75", hold=2.6)
            else:
                bar.status("没有录到内容", "#f0c674", hold=2.0)
            bar.close()
    if discard:
        write_state(state="idle", cancelled=True)
        print("CANCELLED")
        return None
    if final is None:
        lines = [ln for ln in (err_text or "").splitlines() if ln.strip()]
        msg = " · ".join(lines[-3:]) if lines else f"ffmpeg 没有产出文件（{WORK}）"
        write_state(state="error", error=msg, box=[x, y, w, h], out_size=[out_w, out_h],
                    frames=frames, seconds=round(active, 1))
        print("RECORD-FAIL", msg)
        raise SystemExit(2)
    write_state(state="done", out=final, seconds=round(active, 1), frames=frames,
                out_size=[out_w, out_h], box=[x, y, w, h], alpha=alpha)
    print("SAVED", final, os.path.getsize(final) if final and os.path.exists(final) else 0)
    return final


def pick_box():
    """全屏半透明遮罩上拖一个矩形，回车确认。"""
    import tkinter as tk

    root = tk_root()
    win = tk.Toplevel(root)
    win.overrideredirect(True)
    win.attributes("-topmost", True)
    win.attributes("-alpha", 0.28)
    win.configure(bg="black")
    win.geometry(f"{root.winfo_screenwidth()}x{root.winfo_screenheight()}+0+0")
    canvas = tk.Canvas(win, bg="black", highlightthickness=0, cursor="cross")
    canvas.pack(fill="both", expand=True)
    canvas.create_text(
        20, 20, text="拖拽框选录制区域，回车开始，Esc 取消", fill="#4fd1c5",
        font=("Microsoft YaHei", 14, "bold"), anchor="nw",
    )
    state = {"x0": 0, "y0": 0, "rect": None}
    result = {"box": None}

    def on_press(e):
        state["x0"], state["y0"] = e.x, e.y
        if state["rect"]:
            canvas.delete(state["rect"])

    def on_drag(e):
        if state["rect"]:
            canvas.delete(state["rect"])
        state["rect"] = canvas.create_rectangle(
            state["x0"], state["y0"], e.x, e.y, outline="#4fd1c5", width=2
        )

    def on_release(e):
        x1, y1 = min(state["x0"], e.x), min(state["y0"], e.y)
        x2, y2 = max(state["x0"], e.x), max(state["y0"], e.y)
        if x2 - x1 > 40 and y2 - y1 > 40:
            result["box"] = (x1, y1, x2 - x1, y2 - y1)

    def on_enter(e):
        if result["box"]:
            win.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    win.bind("<Return>", on_enter)
    win.bind("<Escape>", lambda e: win.destroy())
    win.focus_force()
    win.wait_window()
    return result["box"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--box", help="x,y,w,h 免交互录制")
    ap.add_argument("--duration", type=float, default=None, help="秒，到点自动停")
    ap.add_argument("--no-ui", action="store_true")
    ap.add_argument("--auto-test", action="store_true")
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if os.path.exists(STOP):
        os.remove(STOP)

    box = None
    if args.box:
        box = tuple(int(v) for v in args.box.split(","))
    if not box:
        write_state(state="selecting")
        box = pick_box()
    if not box:
        write_state(state="idle", cancelled=True)
        print("CANCELLED")
        return 1
    write_state(state="recording", box=list(box))
    record(box, args.duration, ui=not args.no_ui, auto_test=args.auto_test)
    return 0


if __name__ == "__main__":
    sys.exit(main())
