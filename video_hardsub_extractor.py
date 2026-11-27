# -*- coding: utf-8 -*-
"""
视频硬字幕提取

把烧录进画面里的字幕用 OCR 认出来，按视频导出成 txt 或者 srt。

依赖：
    pip install opencv-python pillow rapidocr_onnxruntime

用法：
    python video_hardsub_extractor.py
"""

import os
import re
import sys
import time
import queue
import threading
import subprocess
from difflib import SequenceMatcher

import cv2
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from PIL import Image, ImageTk

try:
    from rapidocr_onnxruntime import RapidOCR
except ImportError:
    RapidOCR = None


# ---------------------------------------------------------------- 常量

VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".flv", ".ts",
              ".wmv", ".webm", ".m4v", ".mpg", ".mpeg")

OUTPUT_MODES = [("纯文本 (.txt)", "plain"),
                ("带时间码 (.txt)", "time"),
                ("字幕文件 (.srt)", "srt")]

# 调外部程序时不弹黑框
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 字幕里常混进来的零宽字符/全角空格
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u3000"), None)


# ---------------------------------------------------------------- 隐藏黑窗口

def _console_handle():
    if os.name != "nt":
        return None
    try:
        import ctypes
        return ctypes.windll.kernel32.GetConsoleWindow() or None
    except Exception:
        return None


def _console_pids():
    if os.name != "nt":
        return []
    try:
        import ctypes
        buf = (ctypes.c_ulong * 64)()
        n = ctypes.windll.kernel32.GetConsoleProcessList(buf, 64)
        return [int(p) for p in buf[:n]]
    except Exception:
        return []


def _process_image_name(pid):
    if os.name != "nt" or not pid:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
            return ""
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return ""


_SHELL_NAMES = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe", "zsh.exe",
    "wt.exe", "windowsterminal.exe", "mintty.exe", "conemu64.exe", "conhost.exe",
}
_PYTHON_NAMES = {"python.exe", "pythonw.exe", "py.exe"}


def _console_is_ours():
    """
    判断这个控制台是不是"为了启动我们才建的"。

    双击 .py 时系统走 py.exe 启动器，控制台里有 py.exe 和 python.exe 两个进程，
    所以不能只数个数：出现 cmd/pwsh 这类终端就是用户自己的窗口，一律不动。
    """
    if os.name != "nt":
        return False
    names = []
    for pid in _console_pids():
        name = _process_image_name(pid)
        if name:
            names.append(name.lower())
    if not names:
        return False
    if any(n in _SHELL_NAMES for n in names):
        return False
    return all(n in _PYTHON_NAMES for n in names)


def hide_own_console():
    hwnd = _console_handle()
    if not hwnd or not _console_is_ours():
        return False
    try:
        import ctypes
        ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
        return True
    except Exception:
        return False


def relaunch_without_console():
    """双击启动时用 pythonw.exe 重启自己，黑窗口连出现都不会出现。"""
    if os.name != "nt" or getattr(sys, "frozen", False):
        return False
    if os.environ.get("HS_NO_RELAUNCH"):
        return False
    if not _console_handle() or not _console_is_ours():
        return False
    if not sys.argv or not sys.argv[0]:
        return False

    exe = sys.executable or ""
    if exe.lower().endswith("pythonw.exe"):
        return False
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if not os.path.isfile(pythonw):
        return False

    env = dict(os.environ)
    env["HS_NO_RELAUNCH"] = "1"
    try:
        subprocess.Popen([pythonw, os.path.abspath(sys.argv[0])] + sys.argv[1:],
                         env=env, close_fds=True)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 纯逻辑（可单测）

def clean_text(text):
    """去掉 OCR 常见噪声：零宽字符、多余空白。"""
    if not text:
        return ""
    text = text.translate(_INVISIBLE)
    return re.sub(r"\s+", " ", text).strip()


def merge_result(result, min_conf):
    """
    把一帧里 OCR 到的多段文字合成一行。

    按 y 坐标从上到下排，多段之间用中文逗号连接；
    低于置信度阈值、纯标点、空字符串的都丢掉。
    """
    if not result:
        return ""
    items = []
    for box, text, score in result:
        try:
            if float(score) < float(min_conf):
                continue
        except (TypeError, ValueError):
            continue
        text = clean_text(text)
        if not text:
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text):
            continue
        try:
            yc = sum(float(p[1]) for p in box) / 4.0
        except Exception:
            yc = 0.0
        items.append((yc, text))

    if not items:
        return ""
    items.sort(key=lambda x: x[0])
    return "，".join(t for _, t in items)


def dedup_lines(items, sim_th):
    """
    items: [(frame_index, seconds, text)]

    相邻两帧文字很像就认为是同一句字幕，只留一条；
    同一句出现多个版本时留字数最多的那个（OCR 常常越认越全）。
    返回 [(seconds, text)]
    """
    lines = []
    last_text = ""
    for _, t, text in sorted(items, key=lambda x: x[0]):
        if not last_text or SequenceMatcher(None, text, last_text).ratio() < sim_th:
            lines.append([t, text])
            last_text = text
        elif len(text) > len(last_text):
            lines[-1][1] = text
            last_text = text
    return [(t, s) for t, s in lines]


def format_srt_time(seconds):
    """83.456 -> '00:01:23,456'"""
    total_ms = int(round(max(0.0, float(seconds)) * 1000))
    h, total_ms = divmod(total_ms, 3600000)
    m, total_ms = divmod(total_ms, 60000)
    s, ms = divmod(total_ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def build_srt(lines, min_dur=0.5, tail=2.0):
    """
    lines: [(seconds, text)] -> srt 正文

    一条字幕的结束时间取下一句的开始时间（不重叠）；
    最后一句没有下一句，就往后延 tail 秒。
    实在贴得太近（短于 min_dur）再补一点，免得一闪而过。
    """
    out = []
    for i, (t, text) in enumerate(lines, 1):
        start = float(t)
        end = float(lines[i][0]) if i < len(lines) else start + tail
        if end - start < min_dur:
            end = start + min_dur
        out.append("%d\n%s --> %s\n%s\n" % (
            i, format_srt_time(start), format_srt_time(end), text))
    return "\n".join(out)


def render_output(lines, mode):
    """按输出模式渲染成最终文本。"""
    if mode == "srt":
        return build_srt(lines)
    if mode == "time":
        return "\n".join("[%.2f] %s" % (t, text) for t, text in lines) + "\n"
    return "\n".join(text for _, text in lines) + "\n"


def write_text(path, content):
    """
    写字幕文件。

    Windows 上用 utf-8-sig：Win7 的记事本不认无 BOM 的 UTF-8，中文会变乱码；
    其他平台用普通 utf-8。
    """
    encoding = "utf-8-sig" if os.name == "nt" else "utf-8"
    with open(path, "w", encoding=encoding, newline="\n") as f:
        f.write(content)


def output_path_for(video_path, out_dir, mode):
    name = os.path.splitext(os.path.basename(video_path))[0]
    ext = ".srt" if mode == "srt" else ".txt"
    if out_dir:
        return os.path.join(out_dir, name + ext)
    return os.path.join(os.path.dirname(os.path.abspath(video_path)), name + ext)


# ---------------------------------------------------------------- 提取流程

def extract_lines(video_path, ocr, roi, sample_seconds, min_conf, sim_th,
                  num_workers, progress_cb=None, stop_event=None, log=None):
    """
    从一个视频里抽字幕。返回 [(seconds, text)]。

    流程：读帧线程按间隔抓帧 -> 只裁字幕区域 -> 丢给若干 OCR 线程 -> 汇总去重。
    """
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise RuntimeError("打不开视频（编码不支持或者文件损坏）")

    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
        if width <= 0 or height <= 0:
            raise RuntimeError("读不到画面尺寸")

        step = max(1, int(round(fps * max(0.02, float(sample_seconds)))))

        x1 = max(0, min(width, int(width * roi[0])))
        y1 = max(0, min(height, int(height * roi[1])))
        x2 = max(0, min(width, int(width * roi[2])))
        y2 = max(0, min(height, int(height * roi[3])))
        if x2 - x1 < 8 or y2 - y1 < 8:
            raise RuntimeError("框选的字幕区域太小，重新拖一个")

        task_q = queue.Queue(maxsize=64)
        results = []
        lock = threading.Lock()

        def reader():
            idx = 0
            try:
                while not (stop_event and stop_event.is_set()):
                    if not cap.grab():
                        break
                    ok, frame = cap.retrieve()
                    if not ok:
                        break
                    roi_img = frame[y1:y2, x1:x2]
                    if roi_img.size:
                        # 队列满了就等，但要能响应"停止"
                        while True:
                            try:
                                task_q.put((idx, idx / fps, roi_img), timeout=0.2)
                                break
                            except queue.Full:
                                if stop_event and stop_event.is_set():
                                    return
                    idx += step
                    for _ in range(step - 1):
                        if not cap.grab():
                            return
                    if progress_cb is not None and total > 0:
                        progress_cb(min(1.0, idx / float(total)))
            finally:
                for _ in range(num_workers):
                    try:
                        task_q.put(None, timeout=1.0)
                    except queue.Full:
                        pass

        def worker():
            while True:
                item = task_q.get()
                if item is None:
                    return
                try:
                    result, _ = ocr(item[2])
                except Exception as exc:            # 单帧失败不该拖垮整个视频
                    if log is not None:
                        log("  第 %d 帧 OCR 出错：%s" % (item[0], exc))
                    continue
                text = merge_result(result, min_conf)
                if text:
                    with lock:
                        results.append((item[0], item[1], text))

        reader_t = threading.Thread(target=reader, daemon=True)
        reader_t.start()
        workers = [threading.Thread(target=worker, daemon=True)
                   for _ in range(num_workers)]
        for w in workers:
            w.start()

        reader_t.join()
        for w in workers:
            w.join()

        if progress_cb is not None and not (stop_event and stop_event.is_set()):
            progress_cb(1.0)

        return dedup_lines(results, sim_th)
    finally:
        cap.release()


# ---------------------------------------------------------------- 界面

class HardSubGUI:
    def __init__(self, root):
        self.root = root
        root.title("视频硬字幕提取")
        self._center(1180, 800)

        self.video_paths = []
        self.output_dir = tk.StringVar()
        self.sample = tk.DoubleVar(value=0.5)
        self.min_conf = tk.DoubleVar(value=0.5)
        self.sim = tk.DoubleVar(value=0.85)
        self.num_workers = tk.IntVar(value=3)
        self.mode = tk.StringVar(value="纯文本 (.txt)")

        self.roi = [0.0, 0.75, 1.0, 1.0]

        self.cap = None
        self.frame = None
        self.photo = None
        self.preview_offset = (0, 0)
        self.preview_size = (1, 1)
        self.drag_start = None
        self.rect_id = None
        self.total_frames = 1
        self._pos_after = None
        self._pending_pos = 0

        self.stop_event = threading.Event()
        self.processing = False
        self.ocr = None

        self._video_progress = 0.0
        self._current_index = 0
        self._total_videos = 0

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------------- 框架 ----------------

    def _center(self, width, height):
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        width = min(width, sw - 40)
        height = min(height, sh - 100)
        x = max(0, (sw - width) // 2)
        y = max(0, (sh - height) // 2 - 20)
        self.root.geometry("%dx%d+%d+%d" % (width, height, x, y))
        self.root.minsize(900, 600)

    def _build_ui(self):
        pad = {"padx": 8, "pady": 5}

        top = ttk.Frame(self.root)
        top.pack(side="top", fill="x", **pad)

        ttk.Button(top, text="选择视频...", command=self.choose_videos).pack(side="left")
        ttk.Button(top, text="清空列表", command=self.clear_videos).pack(side="left", padx=4)
        ttk.Label(top, text="输出目录：").pack(side="left", padx=(12, 0))
        ttk.Entry(top, textvariable=self.output_dir).pack(side="left", fill="x",
                                                          expand=True, padx=4)
        ttk.Button(top, text="选择目录", command=self.choose_output_dir).pack(side="left")

        list_frame = ttk.LabelFrame(self.root, text="待处理视频（双击预览）")
        list_frame.pack(side="top", fill="x", padx=8, pady=5)
        self.video_listbox = tk.Listbox(list_frame, height=4, selectmode=tk.EXTENDED)
        self.video_listbox.pack(side="left", fill="x", expand=True, padx=4, pady=4)
        sb = ttk.Scrollbar(list_frame, orient="vertical",
                           command=self.video_listbox.yview)
        sb.pack(side="right", fill="y", pady=4)
        self.video_listbox.config(yscrollcommand=sb.set)
        self.video_listbox.bind("<Double-Button-1>", self.on_list_double_click)

        # ---- 底部先打包，避免窗口被撑出屏幕 ----
        log_frame = ttk.LabelFrame(self.root, text="日志")
        log_frame.pack(side="bottom", fill="x", padx=8, pady=(0, 6))
        self.log_text = tk.Text(log_frame, height=6, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=4, pady=4)

        btn_row = ttk.Frame(self.root)
        btn_row.pack(side="bottom", fill="x", padx=8, pady=(0, 4))

        self.start_btn = ttk.Button(btn_row, text="开始批量提取", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(btn_row, text="停止", command=self.stop,
                                   state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(btn_row, text="打开输出目录",
                   command=self.open_output).pack(side="left")
        self.status_label = ttk.Label(btn_row, text="就绪", foreground="#666")
        self.status_label.pack(side="right", padx=8)

        self.progress = ttk.Progressbar(self.root, mode="determinate", maximum=100)
        self.progress.pack(side="bottom", fill="x", padx=10, pady=(0, 6))

        # ---- 主体 ----
        body = ttk.Frame(self.root)
        body.pack(side="top", fill="both", expand=True, padx=8, pady=5)

        right = ttk.LabelFrame(body, text="参数")
        right.pack(side="right", fill="y", padx=(10, 0), ipadx=8, ipady=6)
        right.columnconfigure(1, weight=1)

        ttk.Label(right, text="抽帧间隔（秒）").grid(row=0, column=0, sticky="w", pady=5)
        ttk.Spinbox(right, from_=0.05, to=10.0, increment=0.05,
                    textvariable=self.sample, width=10).grid(
            row=0, column=1, sticky="ew", pady=5)

        ttk.Label(right, text="OCR 置信度").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Spinbox(right, from_=0.0, to=1.0, increment=0.05,
                    textvariable=self.min_conf, width=10).grid(
            row=1, column=1, sticky="ew", pady=5)

        ttk.Label(right, text="相似度阈值").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Spinbox(right, from_=0.0, to=1.0, increment=0.05,
                    textvariable=self.sim, width=10).grid(
            row=2, column=1, sticky="ew", pady=5)

        ttk.Label(right, text="OCR 线程数").grid(row=3, column=0, sticky="w", pady=5)
        ttk.Spinbox(right, from_=1, to=8, increment=1,
                    textvariable=self.num_workers, width=10).grid(
            row=3, column=1, sticky="ew", pady=5)

        ttk.Label(right, text="输出格式").grid(row=4, column=0, sticky="w", pady=5)
        ttk.Combobox(right, textvariable=self.mode, state="readonly", width=14,
                     values=[n for n, _ in OUTPUT_MODES]).grid(
            row=4, column=1, sticky="ew", pady=5)

        ttk.Separator(right, orient="horizontal").grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=8)

        self.roi_label = ttk.Label(right, text="", justify="left", foreground="#555")
        self.roi_label.grid(row=6, column=0, columnspan=2, sticky="w")
        self.update_roi_label()

        ttk.Label(
            right,
            text=("· 线程 3~4 一般最快\n"
                  "· 间隔调到 1.0 会更快，\n"
                  "  但极短字幕可能漏\n"
                  "· 框选越小越快\n"
                  "· 同帧多行用「，」拼"),
            justify="left", foreground="#888").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(10, 0))

        left = ttk.LabelFrame(body, text="预览（按住左键拖动，框出字幕区域）")
        left.pack(side="left", fill="both", expand=True)

        self.canvas = tk.Canvas(left, bg="#1e1e1e", highlightthickness=0,
                                cursor="cross")
        self.canvas.pack(fill="both", expand=True, padx=4, pady=(4, 0))
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Configure>", lambda e: self.render_preview())

        slider_row = ttk.Frame(left)
        slider_row.pack(fill="x", padx=4, pady=(0, 6))
        ttk.Label(slider_row, text="选帧：").pack(side="left")
        self.pos_scale = ttk.Scale(slider_row, from_=0, to=1000,
                                   orient="horizontal", command=self.on_pos_change)
        self.pos_scale.pack(side="left", fill="x", expand=True, padx=4)
        self.pos_label = ttk.Label(slider_row, text="0.00s", width=9)
        self.pos_label.pack(side="left")

    # ---------------- 文件 ----------------

    def choose_videos(self):
        if self.processing:
            return
        paths = filedialog.askopenfilenames(
            title="选择视频（可多选）",
            filetypes=[("视频文件", " ".join("*" + e for e in VIDEO_EXTS)),
                       ("所有文件", "*.*")])
        if not paths:
            return
        added = 0
        for p in paths:
            if p not in self.video_paths:
                self.video_paths.append(p)
                self.video_listbox.insert(tk.END, os.path.basename(p))
                added += 1
        if added:
            self.log("已添加 %d 个视频，当前共 %d 个" % (added, len(self.video_paths)))
        if self.video_paths and self.frame is None:
            self.load_video_preview(self.video_paths[0])

    def on_list_double_click(self, _event):
        sel = self.video_listbox.curselection()
        if sel and sel[0] < len(self.video_paths):
            self.load_video_preview(self.video_paths[sel[0]])

    def clear_videos(self):
        if self.processing:
            messagebox.showwarning("提示", "正在处理中，先停止再清空")
            return
        self.video_paths.clear()
        self.video_listbox.delete(0, tk.END)
        if self.cap:
            self.cap.release()
            self.cap = None
        self.frame = None
        self.canvas.delete("all")
        self.log("已清空视频列表")

    def choose_output_dir(self):
        d = filedialog.askdirectory(title="选择输出目录")
        if d:
            self.output_dir.set(d)

    # ---------------- 预览 ----------------

    def load_video_preview(self, path):
        if self.cap:
            self.cap.release()
            self.cap = None
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            messagebox.showerror("错误", "无法打开视频：\n%s" % path)
            return
        self.cap = cap
        self.total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
        ret, frame = cap.read()
        if not ret:
            self.log("读不到画面，可能文件损坏")
            return
        self.frame = frame
        self.pos_scale.set(0)
        self.pos_label.config(text="0.00s")
        self.render_preview()
        self.log("已加载预览：%s" % os.path.basename(path))

    def render_preview(self):
        if self.frame is None:
            return
        cw = self.canvas.winfo_width()
        ch = self.canvas.winfo_height()
        if cw < 20 or ch < 20:
            return
        h, w = self.frame.shape[:2]
        scale = min(cw / float(w), ch / float(h))
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        resized = cv2.resize(self.frame, (nw, nh), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        self.photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        ox, oy = (cw - nw) // 2, (ch - nh) // 2
        self.preview_offset = (ox, oy)
        self.preview_size = (nw, nh)
        self.canvas.delete("all")
        self.canvas.create_image(ox, oy, anchor="nw", image=self.photo)
        x1, y1, x2, y2 = self.roi
        self.rect_id = self.canvas.create_rectangle(
            ox + x1 * nw, oy + y1 * nh, ox + x2 * nw, oy + y2 * nh,
            outline="#ff3b30", width=2)

    def on_press(self, e):
        if self.frame is None:
            return
        ox, oy = self.preview_offset
        nw, nh = self.preview_size
        if not (ox <= e.x <= ox + nw and oy <= e.y <= oy + nh):
            return
        self.drag_start = (e.x, e.y)
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(e.x, e.y, e.x, e.y,
                                                    outline="#ff3b30", width=2)

    def on_drag(self, e):
        if self.drag_start is None:
            return
        x0, y0 = self.drag_start
        self.canvas.coords(self.rect_id, x0, y0, e.x, e.y)

    def on_release(self, e):
        if self.drag_start is None:
            return
        x0, y0 = self.drag_start
        x1, y1 = e.x, e.y
        self.drag_start = None
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0

        ox, oy = self.preview_offset
        nw, nh = self.preview_size
        x0 = max(ox, min(x0, ox + nw))
        x1 = max(ox, min(x1, ox + nw))
        y0 = max(oy, min(y0, oy + nh))
        y1 = max(oy, min(y1, oy + nh))
        if x1 - x0 < 5 or y1 - y0 < 5:
            self.render_preview()
            return
        self.roi = [(x0 - ox) / float(nw), (y0 - oy) / float(nh),
                    (x1 - ox) / float(nw), (y1 - oy) / float(nh)]
        self.update_roi_label()
        self.render_preview()

    def update_roi_label(self):
        x1, y1, x2, y2 = self.roi
        self.roi_label.config(text="字幕区域：\nX %.3f ~ %.3f\nY %.3f ~ %.3f"
                                   % (x1, x2, y1, y2))

    def on_pos_change(self, val):
        if not self.cap:
            return
        self._pending_pos = float(val)
        if self._pos_after:
            self.root.after_cancel(self._pos_after)
        self._pos_after = self.root.after(120, self._apply_pos)

    def _apply_pos(self):
        self._pos_after = None
        if not self.cap:
            return
        target = int(self._pending_pos / 1000.0 * self.total_frames)
        self.cap.set(cv2.CAP_PROP_POS_FRAMES, target)
        ret, frame = self.cap.read()
        if ret:
            self.frame = frame
            fps = self.cap.get(cv2.CAP_PROP_FPS) or 25
            self.pos_label.config(text="%.2fs" % (target / fps))
            self.render_preview()

    # ---------------- 日志/状态 ----------------

    def log(self, msg):
        self.root.after(0, self._log_ui, msg)

    def _log_ui(self, msg):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def set_status(self, text):
        self.root.after(0, lambda: self.status_label.config(text=text))

    def set_progress(self, value):
        self.root.after(0, lambda: self.progress.configure(value=value))

    # ---------------- 参数 ----------------

    def _read_options(self):
        """在主线程把界面参数读出来，工作线程只碰这份快照。

        直接在工作线程里 get() Tk 变量会偶发崩溃，这是原版的一个坑。
        """
        try:
            sample = float(self.sample.get())
            min_conf = float(self.min_conf.get())
            sim = float(self.sim.get())
            workers = int(float(self.num_workers.get()))
        except (ValueError, tk.TclError):
            raise ValueError("参数里有填错的数字，检查一下抽帧间隔/阈值/线程数")

        if sample <= 0:
            raise ValueError("抽帧间隔必须大于 0")
        if not (0.0 <= min_conf <= 1.0):
            raise ValueError("OCR 置信度要在 0~1 之间")
        if not (0.0 <= sim <= 1.0):
            raise ValueError("相似度阈值要在 0~1 之间")
        workers = max(1, min(8, workers))

        mode = dict(OUTPUT_MODES).get(self.mode.get(), "plain")
        out_dir = self.output_dir.get().strip()
        if out_dir and not os.path.isdir(out_dir):
            raise ValueError("输出目录不存在：%s" % out_dir)

        return {
            "sample": sample,
            "min_conf": min_conf,
            "sim": sim,
            "workers": workers,
            "mode": mode,
            "out_dir": out_dir,
            "roi": list(self.roi),
            "videos": list(self.video_paths),
        }

    # ---------------- 开始/停止 ----------------

    def start(self):
        if self.processing:
            return
        if not self.video_paths:
            messagebox.showwarning("提示", "先选视频文件")
            return
        if RapidOCR is None:
            messagebox.showerror(
                "缺少依赖",
                "没装 RapidOCR，OCR 跑不起来。\n\n"
                "在命令行执行：\n\n"
                "pip install rapidocr_onnxruntime\n\n"
                "装完重开本程序即可。")
            return
        try:
            opts = self._read_options()
        except ValueError as exc:
            messagebox.showerror("参数有误", str(exc))
            return

        self.processing = True
        self.stop_event.clear()
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.progress.configure(value=0)
        self.set_status("处理中…")
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

        threading.Thread(target=self._run, args=(opts,), daemon=True).start()

    def stop(self):
        if self.processing:
            self.stop_event.set()
            self.log("已请求停止，正在收尾…")

    def get_ocr(self):
        if self.ocr is None:
            self.ocr = RapidOCR()
        return self.ocr

    def _run(self, opts):
        try:
            videos = opts["videos"]
            total_videos = len(videos)
            self._total_videos = total_videos

            self.log("共 %d 个视频，线程 %d，模式 %s"
                     % (total_videos, opts["workers"], opts["mode"]))
            self.log("正在加载 OCR 模型（首次较慢）…")
            try:
                ocr = self.get_ocr()
            except Exception as exc:
                self.log("OCR 初始化失败：%s" % exc)
                self.set_status("OCR 初始化失败")
                return
            self.log("OCR 就绪\n")

            started = time.time()
            done = 0
            for idx, video in enumerate(videos):
                if self.stop_event.is_set():
                    self.log("已停止，剩余视频不再处理")
                    break

                self._current_index = idx
                self._video_progress = 0.0

                name = os.path.basename(video)
                self.log("[%d/%d] %s" % (idx + 1, total_videos, name))
                t0 = time.time()

                def on_progress(frac, i=idx):
                    self._video_progress = frac
                    overall = (i + frac) / float(total_videos) * 100.0
                    self.set_progress(max(0.0, min(100.0, overall)))
                    self.set_status("处理中 %d/%d · 当前 %.0f%%"
                                    % (i + 1, total_videos, frac * 100))

                try:
                    lines = extract_lines(
                        video, ocr, opts["roi"], opts["sample"],
                        opts["min_conf"], opts["sim"], opts["workers"],
                        progress_cb=on_progress, stop_event=self.stop_event,
                        log=self.log)
                except Exception as exc:
                    self.log("  失败：%s" % exc)
                    continue

                out_path = output_path_for(video, opts["out_dir"], opts["mode"])
                try:
                    write_text(out_path, render_output(lines, opts["mode"]))
                except Exception as exc:
                    self.log("  写文件失败：%s" % exc)
                    continue

                done += 1
                self.log("  -> %d 条，用时 %.1fs，已存 %s"
                         % (len(lines), time.time() - t0, os.path.basename(out_path)))

            self.set_progress(100 if not self.stop_event.is_set() else 0)
            self.set_status("完成 %d/%d" % (done, total_videos))
            self.log("\n结束：完成 %d 个，总用时 %.1fs"
                     % (done, time.time() - started))
        except Exception as exc:
            import traceback
            self.log("出错：%s" % exc)
            self.log(traceback.format_exc())
            self.set_status("出错")
        finally:
            self.processing = False
            self.root.after(0, lambda: (self.start_btn.config(state="normal"),
                                        self.stop_btn.config(state="disabled")))

    # ---------------- 其他 ----------------

    def open_output(self):
        target = self.output_dir.get().strip()
        if not target and self.video_paths:
            target = os.path.dirname(self.video_paths[0])
        if not target or not os.path.isdir(target):
            messagebox.showinfo("提示", "还没有输出目录")
            return
        try:
            if os.name == "nt":
                os.startfile(target)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except Exception as exc:
            messagebox.showerror("错误", str(exc))

    def on_close(self):
        if self.processing:
            if not messagebox.askyesno("还在处理",
                                       "现在退出会中断当前视频（已完成的文件不受影响）。确定退出？"):
                return
            self.stop_event.set()
        if self.cap:
            self.cap.release()
            self.cap = None
        self.root.destroy()


def main():
    if relaunch_without_console():
        return
    hide_own_console()

    root = tk.Tk()
    try:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        elif "clam" in style.theme_names():
            style.theme_use("clam")
    except Exception:
        pass
    HardSubGUI(root)
    root.after(300, hide_own_console)
    root.mainloop()


if __name__ == "__main__":
    main()
