# -*- coding: utf-8 -*-
"""
抓题助手（带桌面开关按钮）
------------------------------------------------
- 桌面上常驻一个可点击的大按钮：点一下开始，再点一下停止
- 翻页再快也能抓到：约 0.05 秒采样一次，页面一稳定就存，离开页面前补存
- 只抓练习软件窗口，自动忽略被遮挡的情况，图片存到 snaps3/
- 全局热键：F9 或 Ctrl+Shift+S 也能开始/停止
"""
import ctypes
import os
import queue
import re
import threading
import time
from ctypes import wintypes

import numpy as np
import tkinter as tk
import tkinter.messagebox
from PIL import Image, ImageDraw

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
user32.SetProcessDPIAware()

# 截图输出目录：默认放在脚本同级 snaps3/，可用环境变量 SNAP_OUT 改
BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("SNAP_OUT") or os.path.join(BASE, "snaps3")
INDEX = os.path.join(OUT, "index.csv")
PANEL_TITLE = "抓题助手"

SW = user32.GetSystemMetrics(0)
SH = user32.GetSystemMetrics(1)

# 练习软件窗口标题：强特征优先（学号+日期、ExamClient），弱特征兜底
STRONG_RE = re.compile(r"\d{6,}[，,]\s*20\d\d\.")
STRONG_KEYS = ["ExamClient"]
WEAK_KEYS = ["练习", "考试", "答题"]

# 判定参数
STEP = 8            # 采样步长（像素）
DIFF_PIX = 20       # 单个采样点差异阈值
CHANGE_RATIO = 0.002  # 变化点占比超过该值即认为画面变了（灵敏）
DEDUPE_RATIO = 0.001  # 与已存图片差异低于该值才算重复（严格，避免漏题）
STABLE_N = 2        # 连续稳定多少帧后确认保存
FORCE_SAVE = 0.04   # 离开某页时，只要停留超过这么久就一定补存（翻再快也不漏）
SAMPLE_SLEEP = 0.05  # 采样间隔

VK_F9 = 0x78
VK_S = 0x53
VK_CONTROL = 0x11
VK_SHIFT = 0x10


class BIH(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class Grabber:
    """复用同一块显存缓冲，截屏不重复分配内存。"""

    def __init__(self):
        self.W, self.H = SW, SH
        self.hdc = user32.GetDC(0)
        self.mem = gdi32.CreateCompatibleDC(self.hdc)
        self.bmp = gdi32.CreateCompatibleBitmap(self.hdc, self.W, self.H)
        gdi32.SelectObject(self.mem, self.bmp)
        self.buf = ctypes.create_string_buffer(self.W * self.H * 4)
        self.arr = np.frombuffer(self.buf, dtype=np.uint8).reshape(self.H, self.W, 4)

    def grab(self):
        gdi32.BitBlt(self.mem, 0, 0, self.W, self.H, self.hdc, 0, 0, 0x00CC0020)
        bi = BIH()
        bi.biSize = ctypes.sizeof(BIH)
        bi.biWidth = self.W
        bi.biHeight = -self.H
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0
        gdi32.GetDIBits(self.mem, self.bmp, 0, self.H, self.buf, ctypes.byref(bi), 0)
        return self.arr

    def signature(self, rect, mask):
        x0, y0, x1, y1 = rect
        sig = self.arr[y0:y1:STEP, x0:x1:STEP, :3].astype(np.int16)
        if mask:
            mx0, my0, mx1, my1 = mask
            # 换算到采样坐标
            a0 = max(0, (mx0 - x0) // STEP)
            a1 = max(0, (mx1 - x0) // STEP)
            b0 = max(0, (my0 - y0) // STEP)
            b1 = max(0, (my1 - y0) // STEP)
            if a1 > a0 and b1 > b0:
                sig[b0:b1, a0:a1] = 0
        return sig

    def copy_rect(self, rect):
        x0, y0, x1, y1 = rect
        return self.arr[y0:y1, x0:x1, :].copy()


def find_exam():
    """找到练习软件窗口，返回 (hwnd, title, rect) 或 None。强特征窗口优先。"""
    best = [None, "", None, 0, 0]
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _):
        if not user32.IsWindowVisible(h) or user32.IsIconic(h):
            return True
        b = ctypes.create_unicode_buffer(300)
        user32.GetWindowTextW(h, b, 300)
        t = b.value
        if not t:
            return True
        if STRONG_RE.search(t) or any(k in t for k in STRONG_KEYS):
            score = 2
        elif any(k in t for k in WEAK_KEYS):
            score = 1
        else:
            return True
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
        if score > best[4] or (score == best[4] and area > best[3]):
            best[0], best[1], best[2], best[3], best[4] = h, t, (r.left, r.top, r.right, r.bottom), area, score
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    if not best[0]:
        return None
    l, t, r, b = best[2]
    rect = (max(0, l), max(0, t), min(SW, r), min(SH, b))
    if rect[2] - rect[0] < 200 or rect[3] - rect[1] < 200:
        return None
    return best[0], best[1], rect


def is_visible(hwnd, rect):
    """窗口没被别的窗口盖住时才算数（取 5 个点判断）。"""
    l, t, r, b = rect
    pts = [(l + (r - l) * 0.5, t + (b - t) * 0.5),
           (l + (r - l) * 0.25, t + (b - t) * 0.35),
           (l + (r - l) * 0.75, t + (b - t) * 0.35),
           (l + (r - l) * 0.25, t + (b - t) * 0.7),
           (l + (r - l) * 0.75, t + (b - t) * 0.7)]
    ok = 0
    for x, y in pts:
        p = wintypes.POINT(int(x), int(y))
        h = user32.WindowFromPoint(p)
        if h and user32.GetAncestor(h, 2) == hwnd:
            ok += 1
    return ok >= 3


PANEL_HWND = [0]


def panel_rect():
    h = PANEL_HWND[0] or user32.FindWindowW(None, PANEL_TITLE)
    if not h:
        return None
    r = wintypes.RECT()
    user32.GetWindowRect(h, ctypes.byref(r))
    return (r.left, r.top, r.right, r.bottom)


def diff_ratio(a, b):
    if a is None or b is None or a.shape != b.shape:
        return 1.0
    return float((np.abs(a - b) > DIFF_PIX).mean())


class Detector:
    """
    页面切换判定（翻得再快也不漏）：
    - 画面稳定 STABLE_N 帧 → 立刻存（停在某页时马上有图）
    - 画面又变了 → 离开前把上一页补存（哪怕它只停留了一瞬间）
    - 与上一张重复的画面自动跳过
    """

    def __init__(self):
        self.prev_sig = None
        self.cand = None
        self.history = []      # 已保存过的画面签名，防止同一页被存两次

    def reset(self):
        self.prev_sig = None
        self.cand = None

    def feed(self, sig, snapshot, w, h, now=None):
        """喂一帧画面，返回本次需要保存的帧列表。snapshot() 只在换页时才调用。"""
        now = time.time() if now is None else now
        out = []
        if self.prev_sig is not None and diff_ratio(sig, self.prev_sig) <= CHANGE_RATIO:
            if self.cand and not self.cand["saved"]:
                self.cand["stable"] += 1
        else:
            # 画面变了：先把上一页补存
            if self.cand and not self.cand["saved"]:
                if self.cand["stable"] >= 1 or (now - self.cand["t"]) >= FORCE_SAVE:
                    self._commit(out)
            self.cand = {"raw": snapshot(), "w": w, "h": h, "sig": sig,
                         "t": now, "stable": 0, "saved": False}
        if self.cand and not self.cand["saved"] and self.cand["stable"] >= STABLE_N:
            self._commit(out)
        self.prev_sig = sig
        return out

    def _commit(self, out):
        c = self.cand
        c["saved"] = True
        for s in self.history:
            if diff_ratio(c["sig"], s) <= DEDUPE_RATIO:
                return
        self.history.append(c["sig"])
        if len(self.history) > 400:
            self.history.pop(0)
        out.append(c)


class Saver(threading.Thread):
    """后台存图，不拖慢抓帧。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue(maxsize=80)

    def run(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            raw, w, h, path, mask = item
            try:
                img = Image.frombuffer('RGBA', (w, h), raw, 'raw', 'BGRA', 0, 1).convert('RGB')
                if mask:
                    mx0, my0, mx1, my1 = mask
                    ImageDraw.Draw(img).rectangle([mx0, my0, mx1, my1], fill=(255, 255, 255))
                if w > 1600:
                    img = img.resize((1600, int(h * 1600 / w)), Image.LANCZOS)
                img.save(path, 'JPEG', quality=88)
            except Exception as e:
                print("save err", e, flush=True)

    def put(self, raw, w, h, path, mask):
        try:
            self.q.put_nowait((raw, w, h, path, mask))
        except queue.Full:
            pass


class App:
    def __init__(self):
        self.running = False
        self.count = 0
        self.last_file = "-"
        self.msgq = queue.Queue()
        self.saver = Saver()
        self.saver.start()
        self._build_ui()
        self._hotkey_thread()
        self.root.after(150, self._poll)
        self.root.mainloop()

    # ---------------- UI ----------------
    def _build_ui(self):
        self.root = tk.Tk()
        self.root.title(PANEL_TITLE)
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)
        w, h = 760, 66
        x = SW - w - 8
        y = SH - h - 2
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.root.configure(bg="#1f2430")
        self.root.update_idletasks()
        try:
            PANEL_HWND[0] = user32.GetAncestor(self.root.winfo_id(), 2)
        except Exception:
            PANEL_HWND[0] = 0

        self.btn = tk.Button(self.root, text="▶ 开始抓题", command=self.toggle,
                             font=("Microsoft YaHei UI", 15, "bold"),
                             bg="#2ecc71", fg="white", activebackground="#27ae60",
                             relief="flat", bd=0, cursor="hand2")
        self.btn.place(x=8, y=8, width=210, height=50)

        self.l1 = tk.Label(self.root, text="● 待机中  已存 0 张", anchor="w",
                           font=("Microsoft YaHei UI", 10, "bold"),
                           bg="#1f2430", fg="#e8ecf4")
        self.l1.place(x=230, y=9, width=380, height=22)
        self.l2 = tk.Label(self.root, text="点左边按钮或按 F9 开始 / 停止", anchor="w",
                           font=("Microsoft YaHei UI", 9),
                           bg="#1f2430", fg="#9aa4b8")
        self.l2.place(x=230, y=34, width=380, height=22)

        for txt, cmd, col, bx, bw in (("文件夹", self.open_dir, "#3a4152", 606, 60),
                                      ("清空", self.clear_all, "#3a4152", 670, 48),
                                      ("×", self.quit_app, "#c0392b", 722, 34)):
            b = tk.Button(self.root, text=txt, command=cmd,
                          font=("Microsoft YaHei UI", 10), bg=col, fg="white",
                          relief="flat", bd=0, cursor="hand2")
            b.place(x=bx, y=17, width=bw, height=32)

        # 拖动
        self._dragging = False
        for wgt in (self.root, self.l1, self.l2):
            wgt.bind("<Button-1>", self._drag_start)
            wgt.bind("<B1-Motion>", self._drag_move)
            wgt.bind("<ButtonRelease-1>", self._drag_end)
        self.root.after(2000, self._keep_top)

    def _drag_start(self, e):
        self._dragging = True
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e):
        self.root.geometry("+%d+%d" % (e.x_root - self._dx, e.y_root - self._dy))

    def _drag_end(self, e):
        self._dragging = False

    def _keep_top(self):
        """定时把自己重新置顶，防止被任务栏之类的顶层窗口盖住。"""
        if not self._dragging and PANEL_HWND[0]:
            user32.SetWindowPos(PANEL_HWND[0], -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        self.root.after(2000, self._keep_top)

    def _poll(self):
        while not self.msgq.empty():
            kind, val = self.msgq.get()
            if kind == "status":
                self.l2.config(text=val)
            elif kind == "count":
                state = "● 抓取中" if self.running else "● 待机中"
                self.l1.config(text="%s  已存 %d 张  最近: %s" % (state, val, self.last_file))
        self.root.after(150, self._poll)

    # ---------------- 动作 ----------------
    def toggle(self):
        if self.running:
            self.stop()
        else:
            self.start()

    def start(self):
        if self.running:
            return
        self.running = True
        self.btn.config(text="■ 停止抓题", bg="#e74c3c", activebackground="#c0392b")
        self.l1.config(text="● 抓取中  已存 %d 张" % self.count)
        self.msgq.put(("status", "正在找练习窗口…"))
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self.running = False
        self.btn.config(text="▶ 开始抓题", bg="#2ecc71", activebackground="#27ae60")
        self.l1.config(text="● 已停止  本次共 %d 张" % self.count)
        self.msgq.put(("status", "已停止。点按钮或按 F9 重新开始"))

    def open_dir(self):
        os.makedirs(OUT, exist_ok=True)
        os.startfile(OUT)

    def clear_all(self):
        if not tk.messagebox.askyesno("清空截图", "确定删除 snaps3 里本次的全部截图？"):
            return
        for f in os.listdir(OUT):
            if f.lower().endswith((".jpg", ".csv")):
                try:
                    os.remove(os.path.join(OUT, f))
                except Exception:
                    pass
        self.count = 0
        self.last_file = "-"
        self.l1.config(text="● 已清空  已存 0 张")

    def quit_app(self):
        self.running = False
        self.root.destroy()

    # ---------------- 热键 ----------------
    def _hotkey_thread(self):
        def run():
            prev = False
            while True:
                f9 = user32.GetAsyncKeyState(VK_F9) & 0x8000
                combo = (user32.GetAsyncKeyState(VK_S) & 0x8000) and \
                        (user32.GetAsyncKeyState(VK_CONTROL) & 0x8000) and \
                        (user32.GetAsyncKeyState(VK_SHIFT) & 0x8000)
                now = bool(f9 or combo)
                if now and not prev:
                    self.root.after(0, self.toggle)
                prev = now
                time.sleep(0.06)
        threading.Thread(target=run, daemon=True).start()

    # ---------------- 抓取主循环 ----------------
    def _loop(self):
        os.makedirs(OUT, exist_ok=True)
        if not os.path.exists(INDEX):
            with open(INDEX, "w", encoding="utf-8") as f:
                f.write("time,title,file\n")
        grab = Grabber()
        det = Detector()
        last_title = ""
        exam = None
        last_find = 0.0

        while self.running:
            t0 = time.time()
            try:
                # 每 0.5 秒重新找一次窗口，其余时间复用，省时间给抓帧
                if exam is None or (t0 - last_find) > 0.5:
                    exam = find_exam()
                    last_find = t0
                if not exam:
                    self.msgq.put(("status", "没找到练习窗口（请先打开练习软件）"))
                    det.reset()
                    time.sleep(0.3)
                    continue
                hwnd, title, rect = exam
                if title != last_title:
                    last_title = title
                    self.msgq.put(("status", "正在抓：%s" % title[:28]))

                if not is_visible(hwnd, rect):
                    self.msgq.put(("status", "练习窗口被挡住了，暂停抓取"))
                    det.reset()
                    time.sleep(0.2)
                    continue

                mask = panel_rect()
                grab.grab()
                sig = grab.signature(rect, mask)
                w, h = rect[2] - rect[0], rect[3] - rect[1]
                for c in det.feed(sig, lambda: grab.copy_rect(rect), w, h):
                    self._save(c, rect, mask, title)
            except Exception as e:
                print("loop err", e, flush=True)
            dt = time.time() - t0
            if dt < SAMPLE_SLEEP:
                time.sleep(SAMPLE_SLEEP - dt)

    def _save(self, c, rect, mask, title):
        raw, w, h = c["raw"], c["w"], c["h"]
        self.count += 1
        ts = time.strftime("%H%M%S")
        fn = "%03d_%s.jpg" % (self.count, ts)
        path = os.path.join(OUT, fn)
        m = None
        if mask:
            m = (mask[0] - rect[0], mask[1] - rect[1], mask[2] - rect[0], mask[3] - rect[1])
            if m[2] <= 0 or m[3] <= 0:
                m = None
        self.saver.put(raw.tobytes(), w, h, path, m)
        with open(INDEX, "a", encoding="utf-8") as f:
            f.write("%s,%s,%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), title.replace(",", " "), fn))
        self.last_file = fn
        self.msgq.put(("count", self.count))
        print("SNAP", fn, flush=True)


if __name__ == "__main__":
    App()
