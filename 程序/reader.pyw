# -*- coding: utf-8 -*-
"""阅稿：左边改 LaTeX 源码，右边读真实编译的 PDF。"""
import ctypes
import gc
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from difflib import unified_diff
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = HERE.parent
sys.path.insert(0, str(HERE))
NAME = "阅稿"


def fatal(text):
    ctypes.windll.user32.MessageBoxW(None, text, NAME, 0x10)
    sys.exit(1)


try:
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, ttk
    from PIL import Image, ImageDraw, ImageTk
    import core
    import editing
except ImportError as e:
    fatal(f"运行环境缺少组件：{e.name or e}\n\n当前使用的 Python：\n{sys.executable}\n\n"
          "需要带有 Tkinter、Pillow 和 pypdfium2 的 Python。请检查 Codex 自带的运行环境是否完整。")

BAR, LINE, INK, MUTED = "#f4f4f2", "#d9d9d5", "#22252a", "#6b6f76"
ACCENT, AMBER, RED = "#1f5fae", "#9a5b00", "#b3261e"
SIDE = "#f7f7f5"  # 侧栏底色
DESK = "#c9ccd1"  # PDF 页面后面的底色
MISSING, EMPTY, CHANGED = "找不到原文件", "磁盘上的文件目前是空的", "文件刚被其他程序改过，正在合并"


# ---------------------------------------------------------------- 配置

def load_config():
    file = HOME / "配置.json"
    try:
        cfg = json.loads(file.read_text("utf-8-sig"))
    except (OSError, ValueError) as e:
        fatal(f"无法读取配置文件：\n{file}\n\n{e}")
    base = Path(os.path.expandvars(cfg["项目目录"]))
    if not base.is_dir():  # 换了电脑、OneDrive 位置不同时，按交付目录 outputs\阅稿 反推
        base = next((p for p in HOME.parents if (p / cfg["编译器"]).exists()), base)
    return {k: base / os.path.expandvars(cfg[k]) for k in ("默认主稿", "编译器", "资源缓存")}


class Settings(dict):
    """窗口大小、分隔条、缩放、上次读到的位置。只存在本机。"""

    def __init__(self, folder):
        super().__init__()
        self.file = Path(folder) / "settings.json"
        try:
            self.update(json.loads(self.file.read_text("utf-8")))
        except (OSError, ValueError):
            pass

    def save(self):
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.file.write_text(json.dumps(self, ensure_ascii=False, indent=1), "utf-8")
        except OSError:
            pass


# ---------------------------------------------------------------- PDF 阅读区

class Renderer(threading.Thread):
    """后台逐页渲染。只保留最近一次想要的页面清单，滚过去的页不会白白渲染。"""

    def __init__(self, post):
        super().__init__(daemon=True)
        self.post, self.cond, self.wanted, self.busy, self.closing = post, threading.Condition(), [], None, False

    def want(self, items):
        with self.cond:
            self.wanted = [i for i in items if i != self.busy]
            self.cond.notify()

    def close(self):
        with self.cond:
            self.closing, self.wanted = True, []
            self.cond.notify()
        if self.is_alive():
            self.join(5)

    def run(self):
        while True:
            with self.cond:
                self.busy = None
                while not self.wanted and not self.closing:
                    self.cond.wait()
                if self.closing:
                    return
                self.busy = doc, page, scale = self.wanted.pop(0)
            try:
                image = doc.render(page, scale)
                digest = image and hashlib.blake2b(image.tobytes()).digest()
            except Exception:
                image = None
            if image:
                self.post("image", doc, page, scale, image, digest)


class PdfView(tk.Frame):
    GAP = 14

    def __init__(self, master, app):
        super().__init__(master, bg=DESK)
        self.app, self.doc = app, None
        self.zoom, self.fit = 1.0, True
        self.scale, self.tops, self.images, self.items = 1.0, [], {}, {}
        self.marks, self.mark_timer, self.pending = [], None, None
        self.canvas = c = tk.Canvas(self, bg=DESK, highlightthickness=0, xscrollincrement=1, yscrollincrement=1, takefocus=1)
        self.vbar = tk.Scrollbar(self, orient="vertical", command=self.on_vbar)
        self.hbar = tk.Scrollbar(self, orient="horizontal", command=c.xview)
        c.configure(yscrollcommand=self.on_yview, xscrollcommand=self.hbar.set)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        c.grid(row=0, column=0, sticky="nsew")
        self.vbar.grid(row=0, column=1, sticky="ns")
        c.bind("<Configure>", self.on_resize)
        c.bind("<MouseWheel>", self.on_wheel)
        c.bind("<Shift-MouseWheel>", lambda e: c.xview_scroll(int(-e.delta * 0.6), "units"))
        c.bind("<Control-MouseWheel>", lambda e: self.zoom_by(1.1 if e.delta > 0 else 1 / 1.1, e.x, e.y))
        c.bind("<Button-1>", lambda e: c.focus_set())
        c.bind("<Double-Button-1>", self.on_double)
        page = lambda sign: self.scroll(sign * int(c.winfo_height() * 0.9))
        step = lambda sign: self.scroll(sign * int(60 * app.dpi / 96))
        for key, act in {"<Next>": lambda: page(1), "<space>": lambda: page(1), "<Prior>": lambda: page(-1),
                         "<Down>": lambda: step(1), "<Up>": lambda: step(-1),
                         "<Home>": lambda: self.go(0), "<End>": lambda: self.go(len(self.tops) - 1)}.items():
            c.bind(key, lambda e, act=act: (act(), "break")[1])

    # ---- 版面与位置

    def layout(self):
        if not self.doc:
            return
        width = max(self.canvas.winfo_width(), 50)
        margin = int(10 * self.app.dpi / 96)
        widest = max(w for w, _ in self.doc.sizes)
        if self.fit:
            self.zoom = min(4.0, max(0.2, (width - 2 * margin) / (widest * self.app.dpi / 72)))
        self.scale = self.zoom * self.app.dpi / 72
        self.tops, y = [], self.GAP
        for _, h in self.doc.sizes:
            self.tops.append(y)
            y += round(h * self.scale) + self.GAP
        self.width = max(width, round(widest * self.scale) + 2 * margin)
        self.canvas.configure(scrollregion=(0, 0, self.width, max(y, self.canvas.winfo_height())))
        if self.width > width + 1:
            self.hbar.grid(row=1, column=0, sticky="ew")
        else:
            self.hbar.grid_remove()

    def left(self, page):
        return (self.width - round(self.doc.sizes[page][0] * self.scale)) // 2

    def locate(self, x, y):
        """画布坐标 → (页序号, 页内 x, 页内 y)，单位为 PDF 点。"""
        page = max(0, sum(1 for t in self.tops if t <= y) - 1)
        return page, (x - self.left(page)) / self.scale, (y - self.tops[page]) / self.scale

    def position(self, at=0.0):
        if not self.doc or not self.tops:
            return None
        page, _, y = self.locate(0, self.canvas.canvasy(0) + at * self.canvas.winfo_height())
        return page, y

    def restore(self, position, at=0.0):
        if not position or not self.tops:
            return
        page = min(position[0], len(self.tops) - 1)
        y = position[1] if page == position[0] else 0
        self.scroll_to(self.tops[page] + y * self.scale - at * self.canvas.winfo_height())

    def scroll_to(self, y):
        self.canvas.yview_scroll(round(y - self.canvas.canvasy(0)), "units")
        self.refresh()

    def scroll(self, dy):
        self.canvas.yview_scroll(int(dy), "units")

    def go(self, page):
        if self.tops:
            self.scroll_to(self.tops[max(0, min(page, len(self.tops) - 1))] - self.GAP // 2)

    def current_page(self):
        p = self.position(0.35)
        return p[0] + 1 if p else 0

    # ---- 事件

    def on_vbar(self, *args):
        self.canvas.yview(*args)

    def on_yview(self, a, b):
        self.vbar.set(a, b)
        if self.pending is None:
            self.pending = self.after_idle(self.refresh)

    def on_wheel(self, e):
        self.scroll(-e.delta * 0.9 * self.app.dpi / 96)

    def on_resize(self, _):
        keep = self.position()
        self.layout()
        self.restore(keep)
        self.refresh()

    def on_double(self, e):
        if self.doc:
            page, x, y = self.locate(self.canvas.canvasx(e.x), self.canvas.canvasy(e.y))
            w, h = self.doc.sizes[page]
            if 0 <= x <= w and 0 <= y <= h:
                self.app.pdf_to_source(page + 1, x, y)
        return "break"

    def set_zoom(self, zoom=None, x=None, y=None):
        """zoom 为 None 表示适宽。缩放时保持指针（或视野中央）下的内容不动。"""
        if not self.doc:
            return
        height = max(1, self.canvas.winfo_height())
        at = 0.0 if zoom is None else 0.4 if y is None else y / height
        keep = self.position(at)
        self.fit = zoom is None
        if zoom:
            self.zoom = min(3.0, max(0.3, zoom))
        px = self.canvas.winfo_width() / 2 if x is None else x
        fx = self.canvas.canvasx(px) / max(1, self.width)
        self.layout()
        self.restore(keep, at)
        self.canvas.xview_scroll(round(fx * self.width - px - self.canvas.canvasx(0)), "units")
        self.app.show_page()

    def zoom_by(self, factor, x=None, y=None):
        self.set_zoom(self.zoom * factor, x, y)
        return "break"

    # ---- 文档与渲染

    def set_doc(self, doc, position=None):
        """换上新编译的 PDF。旧页图像留到新图像画好再撤，避免闪白。"""
        keep = position or self.position()
        self.doc = doc
        self.clear_marks()
        if doc is None:
            self.canvas.delete("all")
            self.images, self.items, self.tops = {}, {}, []
        else:
            self.layout()
            self.restore(keep)
            self.refresh()

    def refresh(self):
        """只为视野内及相邻一页保留图像。"""
        self.pending = None
        if not self.doc:
            return
        c = self.canvas
        top, bottom = c.canvasy(0), c.canvasy(0) + c.winfo_height()
        visible = [i for i, t in enumerate(self.tops)
                   if t < bottom and t + self.doc.sizes[i][1] * self.scale > top] or [0]
        near = visible + [i for i in (visible[-1] + 1, visible[0] - 1) if 0 <= i < len(self.tops)]
        for i in [i for i in self.items if i not in near]:
            c.delete(f"p{i}")
            del self.items[i]
            self.images.pop(i, None)
        for i in near:
            w, h = (round(v * self.scale) for v in self.doc.sizes[i])
            place = (self.left(i), self.tops[i], w, h)
            if self.items.get(i) != place:
                x, y = place[:2]
                c.delete(f"p{i}")
                c.create_rectangle(x - 1, y - 1, x + w, y + h, fill="white", outline="#aeb2b8", tags=(f"p{i}", "page"))
                held = self.images.get(i)
                if held and (held[2].width(), held[2].height()) == (w, h):
                    c.create_image(x, y, image=held[2], anchor="nw", tags=(f"p{i}", f"i{i}", "page"))
                else:
                    self.images.pop(i, None)
                self.items[i] = place
        c.tag_raise("mark")
        self.app.renderer.want([(self.doc, i, self.scale) for i in near
                                if self.images.get(i, (None, 0))[:2] != (self.doc, self.scale)])
        self.app.show_page()

    def on_image(self, doc, page, scale, image, digest):
        if doc is not self.doc or scale != self.scale or page not in self.items:
            return
        x, y, w, h = self.items[page]
        held = self.images.get(page)
        if held and held[3] == digest and self.canvas.find_withtag(f"i{page}"):  # 这一页没有变化，不必重画
            self.images[page] = (doc, scale, held[2], digest)
            return
        photo = ImageTk.PhotoImage(image if image.size == (w, h) else image.crop((0, 0, w, h)))
        self.canvas.delete(f"i{page}")
        self.canvas.create_image(x, y, image=photo, anchor="nw", tags=(f"p{page}", f"i{page}", "page"))
        self.images[page] = (doc, scale, photo, digest)
        self.canvas.tag_raise("mark")

    # ---- 高亮

    def clear_marks(self):
        self.canvas.delete("mark")
        self.marks = []
        if self.mark_timer:
            self.after_cancel(self.mark_timer)
            self.mark_timer = None

    def highlight(self, hit, at_top=False):
        """hit 为 core.PdfHit：淡色标出整行，深色标出词。at_top 为真时把它放到靠近顶部的位置。"""
        self.clear_marks()
        boxes = [(r[0], r[1:], (255, 214, 70, 85)) for r in hit.rows] + [(hit.page, r, (255, 140, 0, 120)) for r in hit.rects]
        focus = [b for b in boxes if b[0] == hit.page]
        focus = focus[len(focus) - len(hit.rects):] if hit.rects else focus[:1]
        for page, (x0, y0, x1, y1), color in boxes:
            pad = 1.5
            x, y = self.left(page - 1) + (x0 - pad) * self.scale, self.tops[page - 1] + (y0 - pad) * self.scale
            size = (max(3, round((x1 - x0 + 2 * pad) * self.scale)), max(3, round((y1 - y0 + 2 * pad) * self.scale)))
            photo = ImageTk.PhotoImage(Image.new("RGBA", size, color))
            self.marks.append(photo)
            self.canvas.create_image(round(x), round(y), image=photo, anchor="nw", tags="mark")
        y = self.tops[hit.page - 1] + focus[0][1][1] * self.scale
        x = self.left(hit.page - 1) + focus[0][1][0] * self.scale
        top, height = self.canvas.canvasy(0), self.canvas.winfo_height()
        if at_top:
            self.scroll_to(y - height * 0.08)
        elif not top + height * 0.08 < y < top + height * 0.85:
            self.scroll_to(y - height * 0.35)
        left, width = self.canvas.canvasx(0), self.canvas.winfo_width()
        if not left < x < left + width - 40:
            self.canvas.xview_scroll(round(x - width * 0.3 - left), "units")
        self.mark_timer = self.after(3000, self.clear_marks)


# ---------------------------------------------------------------- 主窗口

class App:
    def __init__(self, cfg, path, backup_dir=None, settings_dir=None):
        self.cfg = cfg
        self.backup_dir = Path(backup_dir or HOME / "备份")
        self.settings = Settings(settings_dir or Path(os.environ.get("LOCALAPPDATA", HOME)) / NAME)
        self.queue = queue.SimpleQueue()
        post = lambda *a: self.queue.put(a)
        self.path = self.disk = self.preview = None
        self.main, self.main_text = None, ""   # 编译的主文件；正在编辑的 path 可以是它引入的子文件
        self.home, self.files = None, []       # 侧栏显示的项目目录和其中的文件
        self.pages = {}                        # 打开过的文件：{路径: (编辑框, 外部修改记录)}，切回来时光标和撤销都还在
        self.shelf = {}                        # 最近看过的其他主文件的预览，切回来立即显示
        self.bell = core.Bell()                # 别处再次打开同一个文件时会响
        self.goal = None                       # 文件打开后要做的事，例如跳到某一行
        self.heads, self.outline_shape, self.outline_timer = [], None, None
        self.numbers = None                    # 已画出的行号
        self.opening, self.resume = None, False
        self.save_timer = self.typing_since = self.stuck = None
        self.dropped = False               # 用户已选择放弃改动，不再自动保存
        self.recent = []                   # 刚被自动保存换下的版本：(文本, 换下的时间)
        self.outside = set()               # 外部修改的前后内容，撤销到它时要说明
        self.author, self.kept_at = None, 0.0  # 磁盘上的版本是谁写的，上次留底的时间
        self.clash = None                  # 同一处两边都改过：(用我的写法, 用对方的写法, 行号)
        self.gen = 0
        self.asked = self.shown = None     # 最近一次编译、当前预览所对应的 (文件, 内容)
        self.errors, self.compiling = [], False
        self.compile_timer = self.hint_timer = self.tidy_timer = self.flash_timer = None
        self.loading, self.last_key = False, 0.0
        self.closed = False
        gc.disable()  # Tk 对象只能在界面线程释放，所以不让后台线程触发回收，改为编译后趁空闲在界面线程回收
        sys.setswitchinterval(0.0005)  # 后台解析编译结果时，界面线程能马上拿回执行权，打字不顿

        self.root = root = tk.Tk()
        root.withdraw()
        root.report_callback_exception = self.on_exception
        self.dpi = self.window_dpi()
        self.fonts = {
            "ui": (tkfont.Font(root, family="Microsoft YaHei UI"), 9), "uib": (tkfont.Font(root, family="Microsoft YaHei UI", weight="bold"), 9),
            "code": (tkfont.Font(root, family="Consolas"), self.settings.get("字号", 11)), "small": (tkfont.Font(root, family="Consolas"), 9)}
        self.apply_dpi()
        self.build()
        self.renderer = Renderer(post)
        self.renderer.start()
        self.watcher = core.Watcher(post)
        self.watcher.start()
        self.compiler = None
        missing = [f"{k}：{cfg[k]}" for k in ("编译器", "资源缓存") if not cfg[k].exists()]
        if missing:
            self.trouble = "找不到" + "；".join(missing) + "。仍可编辑和保存，但无法预览。位置可在“配置.json”里修改。"
        else:
            self.trouble = None
            self.compiler = core.Compiler(cfg["编译器"], cfg["资源缓存"], post)
            self.compiler.start()
        root.deiconify()
        root.after(10, self.pump)
        root.after(50, lambda: self.start(path))

    def start(self, path):
        if Path(path).is_file():
            self.open(path)
        else:
            self.say(f"找不到文稿 {path}。请点“打开”选择主文件。", RED, 0)

    # ---- 界面

    def window_dpi(self):
        try:
            return ctypes.windll.user32.GetDpiForWindow(int(self.root.frame(), 16)) or 96
        except (AttributeError, OSError, ValueError, tk.TclError):
            return 96

    def apply_dpi(self):
        for f, size in self.fonts.values():
            f.configure(size=-max(8, round(size * self.dpi / 72)))
        if self.path:  # 换了显示器
            self.style_trees()
            self.fill_tree()

    def px(self, n):
        return round(n * self.dpi / 96)

    def button(self, master, text, command, **kw):
        kw = {"bg": BAR, "fg": INK, "activebackground": "#e3e3df", "relief": "flat", "bd": 0, "padx": self.px(9),
              "pady": self.px(3), "font": self.fonts["ui"][0], "takefocus": 0, "cursor": "hand2", **kw}
        return tk.Button(master, text=text, command=command, **kw)

    def build(self):
        root, ui = self.root, self.fonts["ui"][0]
        root.title(NAME)
        root.configure(bg=BAR)
        icon = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(icon)
        d.rounded_rectangle((8, 4, 56, 60), 6, fill="#ffffff", outline=ACCENT, width=4)
        for y, w in ((18, 32), (28, 32), (48, 20)):
            d.line((16, y, 16 + w, y), fill="#8a9099", width=4)
        d.line((16, 38, 48, 38), fill="#ff9d1c", width=8)
        self.icon = ImageTk.PhotoImage(icon)
        root.iconphoto(True, self.icon)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(self.settings.get("窗口") or f"{int(sw * .86)}x{int(sh * .84)}+{int(sw * .07)}+{int(sh * .05)}")
        root.minsize(self.px(720), self.px(420))
        if self.settings.get("最大化"):
            root.state("zoomed")

        bar = tk.Frame(root, bg=BAR)
        bar.pack(fill="x")
        self.button(bar, "☰", self.toggle_all).pack(side="left", padx=(4, 0), pady=2)
        self.side_buttons = {n: self.button(bar, n, lambda n=n: self.toggle(n)) for n in ("文件", "结构")}
        for b in self.side_buttons.values():
            b.pack(side="left", padx=(0, 2), pady=3)
        tk.Frame(bar, bg=LINE, width=1).pack(side="left", fill="y", padx=self.px(6), pady=self.px(6))
        self.button(bar, "打开", self.choose).pack(side="left", pady=2)
        self.button(bar, "查找", self.show_find).pack(side="left")
        self.button(bar, "刷新", self.reload).pack(side="left")
        self.button(bar, "备份", self.open_backups).pack(side="left")
        self.locate_button = self.button(bar, "在 PDF 中定位 →", self.source_to_pdf, bg=ACCENT, fg="white",
                                         activebackground="#184b8a", activeforeground="white")
        self.locate_button.pack(side="left", padx=(self.px(8), 0), pady=3)
        self.button(bar, "适宽", lambda: self.pdf.set_zoom(None)).pack(side="right", padx=(0, 6))
        self.button(bar, "＋", lambda: self.pdf.zoom_by(1.15), padx=6).pack(side="right")
        self.zoom_label = tk.Label(bar, bg=BAR, fg=MUTED, font=ui, width=5)
        self.zoom_label.pack(side="right")
        self.button(bar, "－", lambda: self.pdf.zoom_by(1 / 1.15), padx=6).pack(side="right")
        self.total = tk.Label(bar, bg=BAR, fg=MUTED, font=ui, text="/ –")
        self.total.pack(side="right", padx=(2, 12))
        self.page_box = tk.Entry(bar, width=4, justify="right", font=ui, relief="solid", bd=1)
        self.page_box.pack(side="right")
        self.page_box.bind("<Return>", self.jump_page)
        self.page_box.bind("<FocusIn>", lambda e: self.page_box.after_idle(self.page_box.select_range, 0, "end"))
        self.page_box.bind("<FocusOut>", lambda e: self.show_page())
        tk.Label(bar, text="页", bg=BAR, fg=MUTED, font=ui).pack(side="right", padx=(0, 4))
        self.state = tk.Label(bar, bg=BAR, fg=MUTED, font=ui)
        self.state.pack(side="right", padx=(0, 16))
        self.title = tk.Label(bar, bg=BAR, fg=INK, font=self.fonts["uib"][0], anchor="w")
        self.title.pack(side="left", padx=(self.px(12), 0))  # 最后放，窗口很窄时先让出文件名

        self.banner = tk.Frame(root, bg="#fdecc8")
        self.banner_text = tk.Label(self.banner, bg="#fdecc8", fg="#5f3a00", font=self.fonts["uib"][0], anchor="w", justify="left")
        self.banner_text.pack(side="left", padx=10, pady=5, fill="x", expand=True)
        self.banner_buttons = {}
        for text, act in (("知道了", self.dismiss), ("改用对方的写法", self.use_theirs), ("查看差异", self.show_diff)):
            b = self.button(self.banner, text, act, bg="#fff7e6", relief="solid", bd=1)
            b.pack(side="right", padx=(0, 8), pady=4)
            self.banner_buttons[text] = b
        self.banner.bind("<Configure>", self.wrap_banner)

        foot = tk.Frame(root, bg=BAR)
        foot.pack(side="bottom", fill="x")
        self.hint = tk.Label(foot, bg=BAR, fg=MUTED, font=ui, anchor="w")
        self.hint.pack(side="left", fill="x", expand=True, padx=8, pady=1)
        self.where = tk.Label(foot, bg=BAR, fg=MUTED, font=ui)
        self.where.pack(side="right", padx=8)

        pane = lambda master, orient: tk.PanedWindow(master, orient=orient, sashwidth=self.px(6), bd=0, bg=LINE, sashrelief="flat", opaqueresize=True)
        self.outer = pane(root, "horizontal")  # 侧栏 | (源码 | PDF)
        self.outer.pack(fill="both", expand=True)
        self.panes = pane(self.outer, "horizontal")
        self.outer.add(self.panes, minsize=self.px(530), stretch="always")
        self.ratio = self.settings.get("分隔", 0.45)  # 源码占的宽度比例；窗口大小变化、侧栏开关后都按它摆放
        self.panes.bind("<Configure>", lambda e: root.after_idle(self.split_panes))
        self.panes.bind("<ButtonRelease-1>", lambda e: root.after_idle(self.keep_panes))
        self.build_side(pane(self.outer, "vertical"))
        left = tk.Frame(self.panes, bg="white")
        self.pdf = PdfView(self.panes, self)
        self.panes.add(left, minsize=self.px(260), stretch="always")
        self.panes.add(self.pdf, minsize=self.px(260), stretch="always")

        self.error_box = tk.Label(left, bg="#fbe9e7", fg=RED, font=ui, anchor="w", justify="left", padx=10, pady=5, cursor="hand2")
        self.error_box.bind("<Button-1>", lambda e: self.go_error())
        self.error_box.bind("<Configure>", lambda e: self.error_box.configure(wraplength=max(100, e.width - 24)))
        self.find_bar = tk.Frame(left, bg=BAR)
        self.find_text = tk.Entry(self.find_bar, font=ui, relief="solid", bd=1)
        self.replace_row = tk.Frame(self.find_bar, bg=BAR)  # 第二行，按 Ctrl+H 才出现
        self.replace_text = tk.Entry(self.replace_row, font=ui, relief="solid", bd=1)
        self.replace_text.pack(side="left", fill="x", expand=True, padx=(8, 4), pady=(0, 4))
        self.button(self.replace_row, "替换", self.replace_one).pack(side="left", pady=(0, 4))
        self.button(self.replace_row, "全部替换", self.replace_all).pack(side="left", padx=(0, 4), pady=(0, 4))
        self.find_text.pack(side="left", fill="x", expand=True, padx=(8, 4), pady=4)
        self.find_count = tk.Label(self.find_bar, bg=BAR, fg=MUTED, font=ui)
        self.find_count.pack(side="left", padx=4)
        self.find_case = False  # 是否区分大小写
        self.case_button = self.button(self.find_bar, "Aa", lambda: self.set_case(not self.find_case))
        self.case_button.pack(side="left")
        self.case_button.bind("<Enter>", lambda e: self.show_tip("区分大小写", e.x_root, e.y_root), add="+")
        self.case_button.bind("<Leave>", lambda e: self.hide_tip(), add="+")
        self.button(self.find_bar, "上一个", lambda: self.find_next(-1)).pack(side="left")
        self.button(self.find_bar, "下一个", lambda: self.find_next(1)).pack(side="left")
        self.button(self.find_bar, "✕", self.hide_find).pack(side="left", padx=(0, 4))
        self.find_text.bind("<KeyRelease>", self.on_find_key)
        self.find_text.bind("<Return>", lambda e: self.find_next(1))
        self.find_text.bind("<Shift-Return>", lambda e: self.find_next(-1))
        self.replace_text.bind("<Return>", lambda e: self.replace_one())
        self.goto_bar = tk.Frame(left, bg=BAR)
        tk.Label(self.goto_bar, text="跳到第", bg=BAR, fg=INK, font=ui).pack(side="left", padx=(8, 4), pady=4)
        self.goto_text = tk.Entry(self.goto_bar, font=ui, relief="solid", bd=1, width=7, justify="right")
        self.goto_text.pack(side="left")
        self.goto_count = tk.Label(self.goto_bar, bg=BAR, fg=MUTED, font=ui)
        self.goto_count.pack(side="left", padx=4)
        self.button(self.goto_bar, "✕", self.hide_goto).pack(side="right", padx=(0, 4))
        self.goto_text.bind("<Return>", lambda e: self.goto_line())
        for box, hide in ((self.find_text, self.hide_find), (self.replace_text, self.hide_find), (self.goto_text, self.hide_goto)):
            box.bind("<Escape>", lambda e, hide=hide: hide())
            for seq, way in (("<Control-BackSpace>", -1), ("<Control-Delete>", 1)):
                box.bind(seq, lambda e, way=way: self.delete_word_in(e.widget, way))
            self.shortcuts(box)
        self.found, self.found_at = [], -1

        self.body = body = tk.Frame(left, bg="white")
        body.pack(fill="both", expand=True)
        self.gutter = tk.Canvas(body, bg="#fafaf8", highlightthickness=0, width=self.px(44))
        self.gutter.pack(side="left", fill="y")
        self.gutter.bind("<Button-1>", lambda e: self.on_gutter(e, True))
        self.gutter.bind("<B1-Motion>", lambda e: self.on_gutter(e, False))
        self.scroll = tk.Scrollbar(body, orient="vertical", command=lambda *a: self.text.yview(*a))
        self.scroll.pack(side="right", fill="y")
        self.menu = tk.Menu(root, tearoff=0, font=ui)
        for label, act in (("剪切\tCtrl+X", "<<Cut>>"), ("复制\tCtrl+C", "<<Copy>>"), ("粘贴\tCtrl+V", "<<Paste>>"), (None, None),
                           ("在 PDF 中显示\tCtrl+J", self.source_to_pdf)):
            if label is None:
                self.menu.add_separator()
            else:
                self.menu.add_command(label=label, command=act if callable(act) else lambda a=act: self.text.event_generate(a))
        self.text = None
        self.typing = editing.Typing(self)
        self.text = self.new_text()
        self.show_text(self.text)
        self.shortcuts(root)
        root.bind("<Configure>", self.on_configure)
        root.bind("<FocusOut>", lambda e: self.autosave())            # 切到别的程序之前先写盘，对方看到的总是最新内容
        root.bind("<FocusIn>", lambda e: self.watcher.wake.set())     # 切回来时立即核对磁盘
        root.protocol("WM_DELETE_WINDOW", self.quit)

    def new_text(self):
        """新建一个编辑框。每个打开的文件各用一个，所以撤销记录互不影响。"""
        t = tk.Text(self.body, wrap="word", undo=True, maxundo=0, autoseparators=True, font=self.fonts["code"][0],
                    bg="white", fg=INK, insertwidth=2, relief="flat", bd=0, padx=self.px(6), pady=4,
                    spacing1=1, spacing2=2, spacing3=2, selectbackground="#b8d4f5", inactiveselectbackground="#d5dbe3")
        for tag, opts in (("comment", {"foreground": "#7d8a80"}), ("command", {"foreground": ACCENT}), ("env", {"foreground": "#1d7a4c"}),
                          ("math", {"foreground": "#a0349b"}), ("error", {"background": "#fbdcd8"}),
                          ("find", {"background": "#fff0a8"}), ("findcur", {"background": "#ffb84d"}),
                          ("hitline", {"background": "#fff3c4"}), ("hit", {"background": "#ffb84d"})):
            t.tag_configure(tag, **opts)
        t.tag_raise("sel")
        t.bind("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))
        t.bind("<<Modified>>", self.on_modified)
        t.bind("<ButtonRelease-1>", lambda e: self.show_where())
        t.bind("<KeyRelease>", lambda e: self.show_where())
        t.bind("<Control-Button-1>", self.on_ctrl_click)
        t.bind("<Control-ButtonRelease-1>", lambda e: "break")
        t.bind("<Control-B1-Motion>", lambda e: "break")
        t.bind("<MouseWheel>", lambda e: (t.yview_scroll(int(-e.delta * 0.9 * self.dpi / 96), "pixels"), "break")[1])
        t.bind("<Control-MouseWheel>", lambda e: self.font_size(1 if e.delta > 0 else -1))
        for key in "dkothienpb":  # 去掉 Tk 自带的 Emacs 式快捷键，免得误删文字
            for k in (key, key.upper()):
                t.bind(f"<Control-{k}>", lambda e: "break")
        self.shortcuts(t)
        for seq in ("<Control-Shift-Z>", "<Control-Shift-z>", "<Control-y>", "<Control-Y>"):
            t.bind(seq, lambda e: self.undo("edit_redo"))
        for seq in ("<Control-z>", "<Control-Z>"):
            t.bind(seq, lambda e: self.undo("edit_undo"))
        self.typing.attach(t)
        return t

    def show_text(self, t):
        """把编辑区换成 t。"""
        self.typing.reset()
        old, self.text = self.text, t
        if old is not t:
            old.pack_forget()
            old.configure(yscrollcommand="")
            for tag in ("hitline", "hit", "find", "findcur", "error"):
                old.tag_remove(tag, "1.0", "end")
        t.configure(yscrollcommand=lambda a, b: (self.scroll.set(a, b), self.tidy_soon()))
        t.pack(side="left", fill="both", expand=True)

    def shortcuts(self, w):
        for key, act in (("s", self.save_now), ("f", self.show_find), ("o", self.choose), ("j", self.source_to_pdf),
                         ("h", self.show_replace), ("g", self.show_goto)):
            for k in (key, key.upper()):
                w.bind(f"<Control-{k}>", lambda e, act=act: (act(), "break")[1])
        w.bind("<F3>", lambda e: self.find_next(1))
        w.bind("<Shift-F3>", lambda e: self.find_next(-1))
        w.bind("<F5>", lambda e: (self.reload(), "break")[1])

    def on_configure(self, e):
        if e.widget is self.root and self.window_dpi() != self.dpi:  # 拖到缩放比例不同的显示器
            self.dpi = self.window_dpi()
            self.apply_dpi()
            self.pdf.on_resize(None)
            self.tidy_soon()

    def on_exception(self, *exc):
        detail = "".join(traceback.format_exception(*exc))
        try:
            log = self.settings.file.with_name("error.log")
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as f:
                f.write(time.strftime("%F %T\n") + detail + "\n")
        except OSError:
            pass
        self.say(f"程序内部出错：{exc[1]}。编辑内容仍在，会继续自动保存。", RED, 0)

    def say(self, text, color=MUTED, seconds=8):
        """底部提示。seconds 为 0 时一直保留。"""
        if self.hint_timer:
            self.root.after_cancel(self.hint_timer)
        self.hint.configure(text=text, fg=color)
        self.hint_timer = self.root.after(seconds * 1000, lambda: self.hint.configure(text="")) if seconds else None

    def ask(self, title, text, buttons):
        """模态对话框，返回被点按钮的值；关闭或 Esc 返回 None。"""
        win = tk.Toplevel(self.root, bg="white", padx=self.px(20), pady=self.px(16))
        win.withdraw()
        win.title(title)
        win.transient(self.root)
        win.resizable(False, False)
        answer = []
        tk.Label(win, text=text, bg="white", fg=INK, font=self.fonts["ui"][0], justify="left", wraplength=self.px(460)).pack(anchor="w")
        row = tk.Frame(win, bg="white")
        row.pack(anchor="e", pady=(self.px(16), 0))
        for i, (label, value) in enumerate(buttons):
            b = self.button(row, label, lambda v=value: (answer.append(v), win.destroy()), takefocus=1, relief="solid", bd=1,
                            **({"bg": ACCENT, "fg": "white", "activebackground": "#184b8a", "activeforeground": "white"} if i == 0 else {}))
            b.pack(side="left", padx=(self.px(8), 0))
            if i == 0:
                b.focus_set()
                win.bind("<Return>", lambda e, b=b: b.invoke())
        win.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        win.deiconify()
        win.grab_set()
        self.dialog = win
        self.root.wait_window(win)
        self.dialog = None
        return answer[0] if answer else None

    # ---- 侧栏：上面是文件，下面是文章结构

    def build_side(self, side):
        self.side, self.trees, self.panels, self.tips = side, {}, {}, {}  # tips：每一行的完整文字
        for name, title, click in (("文件", "文件", self.on_file_click), ("结构", "文章结构", self.on_outline_click)):
            box = tk.Frame(side, bg=SIDE)
            head = tk.Frame(box, bg=SIDE)
            head.pack(fill="x")
            label = tk.Label(head, text=title, bg=SIDE, fg=INK, font=self.fonts["uib"][0], anchor="w")
            label.pack(side="left", fill="x", expand=True, padx=(self.px(10), 0), pady=self.px(4))
            self.button(head, "✕", lambda n=name: self.toggle(n), bg=SIDE, fg=MUTED, padx=self.px(8)).pack(side="right")
            tree = ttk.Treeview(box, show="tree", selectmode="browse", takefocus=0, cursor="hand2")
            bar = tk.Scrollbar(box, orient="vertical", command=tree.yview)
            tree.pack(side="left", fill="both", expand=True)

            def fit(a, b, bar=bar, tree=tree):  # 放得下就不显示滚动条
                bar.set(a, b)
                if float(a) <= 0 and float(b) >= 1:
                    bar.pack_forget()
                elif not bar.winfo_manager():
                    bar.pack(side="right", fill="y", before=tree)

            tree.configure(yscrollcommand=fit)
            tree.bind("<Button-1>", lambda e, t=tree: self.on_tree_press(e, t))
            tree.bind("<ButtonRelease-1>", lambda e, act=click: act(e))
            tree.bind("<Motion>", self.on_hover)
            tree.bind("<Leave>", lambda e: self.hide_tip())
            self.trees[name], self.panels[name] = tree, box
        self.trees["文件"].bind("<Double-Button-1>", self.on_file_double)
        self.tip = self.tip_timer = self.tip_for = self.pressed = None
        side.bind("<Configure>", lambda e: self.root.after_idle(self.split_side))  # 窗口变高变矮、重新布局之后保持上下比例
        side.bind("<ButtonRelease-1>", lambda e: self.keep_side())
        self.style_trees()
        self.shown_side = {**{"文件": True, "结构": True}, **self.settings.get("侧栏", {})}
        self.show_side()

    def style_trees(self):
        """行高、缩进、箭头和图标都按当前显示器的缩放绘制。"""
        name, st = f"Side{self.dpi}.Treeview", ttk.Style(self.root)
        st.configure(name, font=self.fonts["ui"][0], rowheight=self.px(24), indent=self.px(14), background=SIDE, fieldbackground=SIDE,
                     foreground=INK, borderwidth=0)
        st.map(name, background=[("selected", "#d6e4f7")], foreground=[("selected", INK)])
        if not hasattr(self, "arrows"):
            self.arrows, self.icons = {}, {}
        if self.dpi not in self.arrows:
            n = self.px(14)
            shapes = {"shut": ((.36, .22), (.64, .5), (.36, .78)), "open": ((.22, .36), (.5, .64), (.78, .36)), "leaf": None}
            made = {}
            for key, points in shapes.items():
                im = Image.new("RGBA", (n * 4, n * 4), (0, 0, 0, 0))
                if points:
                    ImageDraw.Draw(im).line([(x * n * 4, y * n * 4) for x, y in points], fill="#6b6f76", width=max(4, n // 3), joint="curve")
                made[key] = ImageTk.PhotoImage(im.resize((n, n), Image.LANCZOS))
            self.arrows[self.dpi] = made
            # 自带箭头在高分屏上太小；user1 表示已展开，user2 表示没有下级
            st.element_create(f"Side{self.dpi}.arrow", "image", made["shut"], ("user2", made["leaf"]), ("user1", made["open"]), sticky="w")
            st.layout(name, [("Treeview.treearea", {"sticky": "nswe"})])
            st.layout(name + ".Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
                (f"Side{self.dpi}.arrow", {"side": "left", "sticky": ""}), ("Treeitem.image", {"side": "left", "sticky": ""}),
                ("Treeitem.text", {"side": "left", "sticky": ""})]})])
        for tree in self.trees.values():
            tree.configure(style=name)
            tree.column("#0", minwidth=self.px(60), width=self.px(200), stretch=True)
            tree.tag_configure("main", font=self.fonts["uib"][0])
            tree.tag_configure("muted", foreground=MUTED)

    def icon_for(self, kind):
        """文件夹、源文件、图片的小图标。"""
        if (kind, self.dpi) not in self.icons:
            n = self.px(18)
            k, im = n * 4 / 18, Image.new("RGBA", (n * 4, n * 4), (0, 0, 0, 0))
            d, w = ImageDraw.Draw(im), max(3, round(1.2 * n * 4 / 18))
            box = lambda *v: [x * k for x in v]
            if kind == "folder":
                d.rounded_rectangle(box(1, 3, 8, 8), 1.2 * k, fill="#d9a441")
                d.rounded_rectangle(box(1, 5, 15, 14.5), 1.2 * k, fill="#ecbd5f")
            elif kind == "image":
                d.rounded_rectangle(box(1.5, 3, 14.5, 14), 1.2 * k, outline="#8a9099", width=w)
                d.polygon(box(3.5, 12, 7, 7, 9.2, 10, 10.6, 8.4, 13, 12), fill="#9fb7a6")
            else:
                d.rounded_rectangle(box(3, 1.5, 13, 15.5), 1.2 * k, fill="white", outline=ACCENT if kind == "tex" else "#8a9099", width=w)
                for y, x in ((5.5, 10.5), (8.5, 10.5), (11.5, 8.5)):
                    d.line(box(5.5, y, x, y), fill="#8a9099", width=w)
            self.icons[kind, self.dpi] = ImageTk.PhotoImage(im.resize((n, n), Image.LANCZOS))
        return self.icons[kind, self.dpi]

    def toggle(self, name):
        self.keep_side()
        self.shown_side[name] = not self.shown_side[name]
        self.show_side()

    def toggle_all(self):
        """只要有一块开着就全部关掉，否则全部打开。"""
        self.keep_side()
        on = not (self.shown_side["文件"] or self.shown_side["结构"])
        self.shown_side.update({"文件": on, "结构": on})
        self.show_side()

    def keep_side(self):
        """记下侧栏的宽度和上下比例。"""
        if self.side.winfo_ismapped():
            self.shown_side["宽"] = round(self.side.winfo_width() * 96 / self.dpi)
            if len(self.side.panes()) == 2:
                self.shown_side["上"] = round(self.side.sash_coord(0)[1] / max(1, self.side.winfo_height()), 3)

    def show_side(self):
        """按开关摆放两块侧栏。都关掉时整条收起，把宽度让给源码和 PDF。"""
        for name in ("文件", "结构"):
            panel, on = self.panels[name], self.shown_side[name]
            if on and str(panel) not in map(str, self.side.panes()):
                other = self.panels["结构"]
                place = {"before": other} if name == "文件" and str(other) in map(str, self.side.panes()) else {}
                self.side.add(panel, minsize=self.px(70), stretch="always", **place)
            elif not on:
                self.side.forget(panel)
            self.side_buttons[name].configure(bg="#d6e4f7" if on else BAR, fg=INK if on else MUTED)
        placed = str(self.side) in map(str, self.outer.panes())
        if self.shown_side["文件"] or self.shown_side["结构"]:
            if not placed:
                self.outer.add(self.side, before=self.panes, minsize=self.px(120), width=self.px(self.shown_side.get("宽", 240)), stretch="never")
        elif placed:
            self.outer.forget(self.side)
            self.hide_tip()
        self.root.after_idle(self.split_side)
        self.fill_tree()
        self.refresh_outline()

    def split_panes(self):
        width = self.panes.winfo_width()
        if len(self.panes.panes()) == 2 and width > 1 and abs(self.panes.sash_coord(0)[0] - int(width * self.ratio)) > 1:
            self.panes.sash_place(0, int(width * self.ratio), 0)

    def keep_panes(self):
        self.ratio = round(self.panes.sash_coord(0)[0] / max(1, self.panes.winfo_width()), 3)

    def split_side(self):
        if len(self.side.panes()) == 2 and self.side.winfo_height() > 1:
            self.side.sash_place(0, 0, int(self.side.winfo_height() * self.shown_side.get("上", 0.35)))

    def on_tree_press(self, e, tree):
        """点箭头只展开收起；点别处由松开鼠标时处理，选中状态始终表示“当前所在”。"""
        self.hide_tip()
        self.pressed = tree.identify_row(e.y)
        if "arrow" in str(tree.identify_element(e.x, e.y)) and tree.get_children(self.pressed):
            tree.item(self.pressed, open=not tree.item(self.pressed, "open"))
            self.pressed = None
            if tree is self.trees["结构"]:
                self.mark_section()
        return "break"

    def on_hover(self, e):
        """文字被截断时，停留片刻显示全文。"""
        tree, row = e.widget, e.widget.identify_row(e.y)
        if (tree, row) == self.tip_for:
            return
        self.hide_tip()
        self.tip_for = tree, row
        box = tree.bbox(row) if row else None
        if box and row in self.tips:
            text, depth = self.tips[row], 1
            while tree.parent(row):
                row, depth = tree.parent(row), depth + 1
            if self.fonts["ui"][0].measure(text) + depth * self.px(14) + self.px(26) > tree.winfo_width():
                at = tree.winfo_rootx() + self.px(12), tree.winfo_rooty() + box[1] + box[3]
                self.tip_timer = self.root.after(500, lambda: self.show_tip(text, *at))

    def show_tip(self, text, x, y):
        self.tip = tk.Toplevel(self.root)
        self.tip.wm_overrideredirect(True)
        tk.Label(self.tip, text=text, bg="#fffdf2", fg=INK, font=self.fonts["ui"][0], relief="solid", bd=1, padx=6, pady=3,
                 justify="left", wraplength=self.px(420)).pack()
        self.tip.geometry(f"+{x}+{y}")

    def hide_tip(self):
        if self.tip_timer:
            self.root.after_cancel(self.tip_timer)
        if self.tip:
            self.tip.destroy()
        self.tip = self.tip_timer = self.tip_for = None

    # 文件

    def on_tree(self, home, files):
        if self.home and home == str(self.home):
            self.files = files
            self.fill_tree()

    def fill_tree(self):
        if not self.shown_side["文件"]:
            return
        tree, home = self.trees["文件"], self.home
        opened = {i for i in self.all_rows(tree) if tree.item(i, "open")}
        top = tree.yview()[0]
        tree.delete(*tree.get_children())
        self.tips = {k: v for k, v in self.tips.items() if k.startswith("h")}
        if not home:
            return
        folders = {str(home): ""}

        def folder(path):
            if path not in folders:
                parent = folder(os.path.dirname(path))
                folders[path] = tree.insert(parent, "end", iid=path, text=" " + os.path.basename(path), image=self.icon_for("folder"),
                                            open=path in opened or str(self.path or "").startswith(path + os.sep))
                self.tips[path] = os.path.basename(path)
            return folders[path]

        # 同一层里文件夹在前，再按名字排
        for f in sorted(self.files, key=lambda f: [(0 if i < n else 1, x.lower()) for n in [f.count(os.sep)] for i, x in enumerate(f.split(os.sep))]):
            ext = os.path.splitext(f)[1].lower()
            editable = ext in core.EDITABLE
            tags = ("main",) if core.same_file(f, self.main) else () if editable else ("muted",)
            tree.insert(folder(os.path.dirname(f)), "end", iid=f, text=" " + os.path.basename(f), tags=tags,
                        image=self.icon_for("tex" if ext in (".tex", ".ltx") else "other" if editable else "image"))
            self.tips[f] = os.path.basename(f)
        self.mark_file()
        tree.yview_moveto(top)

    @staticmethod
    def all_rows(tree, parent=""):
        for i in tree.get_children(parent):
            yield i
            yield from App.all_rows(tree, i)

    def mark_file(self):
        tree = self.trees["文件"]
        row = next((f for f in self.files if core.same_file(f, self.path) and tree.exists(f)), None)
        tree.selection_set([row] if row else [])

    def on_file_click(self, e):
        tree = self.trees["文件"]
        row, self.pressed = self.pressed, None
        if not row or row != tree.identify_row(e.y):
            return
        ext = os.path.splitext(row)[1].lower()
        if tree.get_children(row):
            tree.item(row, open=not tree.item(row, "open"))
        elif ext in core.EDITABLE:
            self.switch(row)
        elif ext in core.VIEWABLE:
            self.say(f"双击可以用系统默认程序打开 {os.path.basename(row)}", seconds=4)

    def on_file_double(self, e):
        row = self.trees["文件"].identify_row(e.y)
        if os.path.splitext(row)[1].lower() in core.VIEWABLE and os.path.isfile(row):  # 只限图片和 PDF
            os.startfile(row)
        return "break"

    def switch(self, path, goal=None):
        """在编辑区打开 path，打开后执行 goal。当前文件的改动先写盘。"""
        if core.same_file(path, self.path):
            if goal:
                goal()
        elif self.settle():
            self.open(path)
            self.goal = goal

    # 文章结构

    def outline_soon(self):
        if self.outline_timer:
            self.root.after_cancel(self.outline_timer)
        self.outline_timer = self.root.after(300, self.refresh_outline)

    def refresh_outline(self):
        if self.outline_timer:
            self.root.after_cancel(self.outline_timer)
            self.outline_timer = None
        if not self.shown_side["结构"]:
            return
        tree = self.trees["结构"]
        self.heads = core.headings(self.content()) if self.path and self.path.suffix.lower() in (".tex", ".ltx") else []
        shape = str(self.path), [(h.level, h.title) for h in self.heads]
        if shape != self.outline_shape:  # 只是行号变了就不用重画
            same = self.outline_shape and self.outline_shape[0] == shape[0]
            shut = {self.tips.get(i) for i in self.all_rows(tree) if tree.get_children(i) and not tree.item(i, "open")} if same else set()
            top = tree.yview()[0] if same else 0
            self.outline_shape = shape
            tree.delete(*tree.get_children())
            self.tips = {k: v for k, v in self.tips.items() if not k.startswith("h")}
            above = []
            for n, h in enumerate(self.heads):
                while above and above[-1][0] >= h.level:
                    above.pop()
                row = tree.insert(above[-1][1] if above else "", "end", iid=f"h{n}", text=" " + h.title, open=h.title not in shut)
                self.tips[row] = h.title
                above.append((h.level, row))
            if not self.heads and self.path:
                tree.insert("", "end", iid="none", text=" 这个文件里没有标题", tags=("muted",))
            tree.yview_moveto(top)
        self.mark_section()

    def mark_section(self):
        """标出现在所在的一节：光标看得见时以光标为准，否则以正在看的地方为准。"""
        if not self.shown_side["结构"] or not self.heads:
            return
        t, tree = self.text, self.trees["结构"]
        at = "insert" if t.dlineinfo("insert") else f"@0,{int(t.winfo_height() * 0.2)}"
        line = int(t.index(at).split(".")[0])
        n = sum(1 for h in self.heads if h.line <= line) - 1
        row = f"h{n}" if n >= 0 and tree.exists(f"h{n}") else ""
        up = tree.parent(row) if row else ""
        while up:  # 上级收起时标在上级
            row, up = (up if not tree.item(up, "open") else row), tree.parent(up)
        if tuple(tree.selection()) != ((row,) if row else ()):
            tree.selection_set([row] if row else [])
            if row:
                tree.see(row)

    def on_outline_click(self, e):
        row, self.pressed = self.pressed, None
        if not row or row != self.trees["结构"].identify_row(e.y) or not row.startswith("h"):
            return
        self.refresh_outline()  # 行号可能刚变过
        if int(row[1:]) < len(self.heads):
            self.go_heading(self.heads[int(row[1:])])

    def go_heading(self, h):
        """源码和 PDF 一起跳到这个标题。"""
        t = self.text
        t.tag_remove("sel", "1.0", "end")
        t.mark_set("insert", f"{h.line}.0+{h.col}c")
        t.yview(f"{max(1, h.line - 2)}.0")
        t.update_idletasks()
        self.flash([("hitline", f"{h.line}.0", f"{h.line}.end")])
        t.focus_set()
        self.show_where()
        if self.preview and self.preview.source_of(self.path, self.main):
            self.source_to_pdf(at_top=True)

    # ---- 后台消息

    def pump(self):
        if self.closed:
            return
        try:
            while True:
                kind, *args = self.queue.get_nowait()
                getattr(self, "on_" + kind)(*args)
                if kind == "image":  # 换上一页大图要几十毫秒，每次只换一页，中间让出时间响应按键
                    break
        except queue.Empty:
            pass
        except Exception:
            self.on_exception(*sys.exc_info())
        if self.bell.rang():
            self.come_forward()
        self.root.after(20, self.pump)

    def come_forward(self):
        hwnd, user32 = int(self.root.frame(), 16), ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # 从最小化恢复，原来是最大化的仍最大化
        user32.SetForegroundWindow(hwnd)
        self.text.focus_set()

    def on_image(self, *args):
        self.pdf.on_image(*args)

    # ---- 打开与编辑

    def content(self):
        return self.text.get("1.0", "end-1c")

    def dirty(self):
        return self.disk is not None and self.content() != self.disk.text

    def choose(self):
        if not self.settle():
            return
        start = self.path or self.cfg["默认主稿"]
        name = filedialog.askopenfilename(parent=self.root, title="选择 LaTeX 主文件", initialdir=str(Path(start).parent),
                                          filetypes=[("LaTeX 主文件", "*.tex"), ("所有文件", "*.*")])
        if name:
            self.open(name)

    def open(self, path):
        self.remember()
        self.opening = Path(os.path.abspath(path))
        self.say(f"正在读取 {self.opening} …", seconds=0)
        self.watcher.open(self.opening)

    def on_open_failed(self, serial, problem):
        if serial == self.watcher.serial:
            self.goal = None
            self.say(f"打不开 {self.opening}：{problem}", RED, 0)
            if self.path:  # 回到原来的文件继续监视
                self.opening, self.resume, self.dropped = self.path, True, False
                self.watcher.open(self.path)

    def on_opened(self, serial, disk):
        if serial != self.watcher.serial:
            return
        resume, self.resume = self.resume, False
        if resume:  # 打开别的文件失败，回到原来的文件，编辑内容不动
            self.on_disk(serial, disk, self.watcher.signature(self.path))
            return
        if self.disk and not self.dropped:  # 等待读取的这一小会儿里又敲了字
            self.write()
        if self.save_timer:
            self.root.after_cancel(self.save_timer)
        before = self.current()
        if self.path:
            self.pages[self.key(self.path)] = self.text, self.outside
        self.path, self.disk, self.clash = self.opening, None, None
        self.save_timer = self.typing_since = self.stuck = self.author = None
        self.dropped, self.recent, self.kept_at = False, [], 0.0
        spots = self.settings.get("位置", {})
        page = self.pages.pop(self.key(self.path), None)
        if page:  # 切回打开过的文件：编辑框原样拿回来，期间外部有改动就并进去
            t, self.outside = page
            self.show_text(t)
            t.configure(state="normal")
            old = self.content()
            self.put(disk.text)
            self.outside.add((hash(old), hash(disk.text)))
        else:
            self.outside = set()
            t = self.text if before is None else self.new_text()  # 启动时那个空白编辑框直接用
            self.show_text(t)
            t.insert("1.0", disk.text)
            t.edit_reset()
            t.mark_set("insert", f"{spots.get(str(self.path), {}).get('行', 1)}.0")
            self.see_middle(int(t.index("insert").split(".")[0]))
        t.edit_modified(False)
        self.disk = disk
        self.bell.hang(self.path)
        while len(self.pages) > 8:
            self.pages.pop(next(iter(self.pages)))[0].destroy()
        t.focus_set()
        broken = self.lossy(disk.text)
        self.set_project(self.find_main(self.path, disk.text), before)
        self.title.configure(text=self.path.name + (f"　（PDF：{self.main.name}）" if self.main and not self.editing_main() else ""))
        self.root.title(f"{self.path.name} - {NAME}")
        self.show_banner()
        self.show_errors(self.errors)
        self.fill_tree()
        self.refresh_outline()
        self.show_where()
        self.tidy_soon()
        self.found_for = None
        if self.find_bar.winfo_ismapped():
            self.find_all(move=False)
        if broken:
            pass
        elif self.trouble:
            self.say(self.trouble, RED, 0)
        elif before is None:
            self.say("双击 PDF 定位源码 · 光标放在源码里，点“在 PDF 中定位”找到对应位置 · 修改会自动保存", seconds=15)
        else:
            self.say("")
        goal, self.goal = self.goal, None
        if goal:
            goal()

    @staticmethod
    def key(path):
        return os.path.normcase(str(path))

    def editing_main(self):
        return core.same_file(self.path, self.main)

    def current(self):
        """正在编辑的 (文件, 内容)，用来判断预览是不是最新。不影响排版的文件，内容记为 None。"""
        if not self.path or not self.disk:
            return None
        relevant = self.editing_main() or core.matters(str(self.path), self.main and str(self.main), self.main_text, self.watcher.inputs)
        return self.key(self.path), self.content() if relevant else None

    def find_main(self, path, text):
        """path 属于哪个主文件。自己有 \\documentclass 就是它自己；否则沿用正在看的主文件，再不行到附近找。"""
        if path.suffix.lower() in (".tex", ".ltx") and core.is_main(text):
            return path
        said = re.search(r"^%\s*!\s*TeX\s+root\s*=\s*(.+?)\s*$", text[:2000], re.I | re.M)
        if said and (path.parent / said[1]).is_file():
            return Path(os.path.abspath(path.parent / said[1]))
        if self.main and (self.main.parent in path.parents or self.home and self.home in path.parents):
            return self.main
        found = []
        for folder in list(path.parents)[:3]:
            for f in sorted(folder.glob("*.tex"))[:60]:
                try:
                    other = f.read_text("utf-8-sig")
                    if core.is_main(other):
                        found.append((path.stem in other, f.stat().st_mtime, f))
                except (OSError, UnicodeDecodeError):
                    pass
            if found:
                return max(found)[2]
        return None

    def set_project(self, main, before):
        """换到 main 的预览。主文件没变时预览原样保留，不必重新编译。"""
        after = self.path
        if not (self.home and self.home in after.parents):
            self.home, self.files = (main.parent if main and main.parent in after.parents else after.parent), []
        if self.main and core.same_file(main, self.main):
            now = self.current()
            pending = before not in (self.asked, self.shown) and before is not None and before[1] is not None
            if before == self.shown:
                self.shown = now
            if before == self.asked:
                self.asked = now
            self.watcher.home = str(self.home)
            if pending or self.compile_timer:
                self.compile_now(force=True)
            else:
                self.show_state()
            return
        if self.preview:
            self.shelf[self.key(self.main)] = self.preview
            self.preview = None
        self.main, self.main_text = main, self.content() if core.same_file(main, after) else ""
        self.gen += 1
        if self.compiler:
            self.compiler.cancel(self.gen)
        self.asked = self.shown = None
        self.compiling, self.errors = False, []
        self.watcher.home, self.watcher.main = str(self.home), main and str(main)
        self.watcher.text, self.watcher.inputs = self.main_text, ()
        self.watcher.wake.set()
        self.preview = self.shelf.pop(self.key(main), None) if main else None
        while len(self.shelf) > 2:
            self.retire(self.shelf.pop(next(iter(self.shelf))))
        self.pdf.set_doc(self.preview, self.saved_spot())
        self.compile_now(force=True)

    def saved_spot(self):
        saved = self.settings.get("位置", {}).get(str(self.main), {})
        return saved.get("页", 0), saved.get("偏移", -5)

    @staticmethod
    def retire(preview):
        """关闭不再用的预览。可能要等后台画完手头那一页，不占用界面线程。"""
        if preview:
            threading.Thread(target=preview.close, daemon=True).start()

    def lossy(self, text):
        """极少见的特殊字符，编辑框无法原样保留时宁可只读，免得自动保存写坏文件。"""
        if self.content() == text:
            return False
        self.text.configure(state="disabled")
        self.say("文件含有编辑框无法原样保留的字符，为避免损坏已设为只读。", RED, 0)
        return True

    def reload(self):
        """手动刷新：先写盘，再重读文件、重新编译。"""
        if self.disk:
            self.autosave()
            self.watcher.recheck()
            self.compile_now(force=True)
            self.say("正在重新读取文件并编译…", seconds=3)

    def on_key(self, e):
        """让撤销按词句分段，而不是一次撤掉一大段。"""
        now = time.monotonic()
        if now - self.last_key > 1.0 or e.keysym in ("space", "Return", "Tab"):
            self.text.edit_separator()
        self.last_key = now

    def undo(self, what):
        before = self.content()
        try:
            getattr(self.text, what)()
        except tk.TclError:
            self.say("没有可撤销的操作了" if what == "edit_undo" else "没有可重做的操作了", seconds=3)
            return "break"
        self.text.see("insert")
        after = self.content()
        if what == "edit_undo" and (hash(after), hash(before)) in self.outside:
            self.say(f"刚才撤销的是外部程序的修改（{self.where_changed(before, after)}），按 Ctrl+Y 可以恢复。", AMBER, 12)
        return "break"

    @staticmethod
    def where_changed(old, new):
        spots = [f"{j1 + 1}" if j2 - j1 <= 1 else f"{j1 + 1}–{j2}"
                 for tag, _, _, j1, j2 in core.opcodes(old.split("\n"), new.split("\n")) if tag != "equal"]
        return f"第 {'、'.join(spots[:4])}{' 等' if len(spots) > 4 else ''} 行"

    def on_modified(self, e):
        if not e.widget.edit_modified():
            return
        e.widget.edit_modified(False)
        if e.widget is not self.text:
            return
        if self.disk is None:
            return
        self.text.tag_remove("error", "1.0", "end")
        self.text.tag_remove("done", "1.0", "end")  # 改动处要重新着色
        self.dropped = False
        self.save_soon()
        self.show_state()
        self.tidy_soon()
        self.typing.look_soon()
        self.outline_soon()
        if self.compile_timer:
            self.root.after_cancel(self.compile_timer)
        self.compile_timer = self.root.after(1000, self.compile_now)

    def font_size(self, step):
        f, size = self.fonts["code"]
        self.fonts["code"] = f, max(7, min(24, size + step))
        self.apply_dpi()
        self.tidy_soon()
        return "break"

    # ---- 行号与着色，只处理看得见的部分

    def tidy_soon(self):
        if self.tidy_timer is None:
            self.tidy_timer = self.root.after(15, self.tidy)

    def tidy(self):
        self.tidy_timer = None
        t, g = self.text, self.gutter
        first, last = int(t.index("@0,0").split(".")[0]), int(t.index(f"@0,{t.winfo_height()}").split(".")[0])
        width = self.fonts["small"][0].measure("0" * max(3, len(t.index("end-1c").split(".")[0]))) + self.px(12)
        if int(g["width"]) != width:
            g.configure(width=width)
        numbers = [(info[1] + info[4], n) for n in range(first, last + 1) if (info := t.dlineinfo(f"{n}.0"))]
        here = int(t.index("insert").split(".")[0])
        if (numbers, width, here) != self.numbers:
            self.numbers = numbers, width, here
            g.delete("all")
            for y, n in numbers:
                g.create_text(width - self.px(6), y, text=str(n), anchor="se", fill=INK if n == here else "#a3a7ad", font=self.fonts["small"][0])
        # 着色会让编辑框重算行高，又触发一次滚动回调，所以着过色的行（done）不再重复处理，否则会来回好几轮
        for n in range(first, last + 1):
            if "done" in t.tag_names(f"{n}.0"):
                continue
            for tag in ("comment", "command", "env", "math"):
                t.tag_remove(tag, f"{n}.0", f"{n}.end")
            for m in _SYNTAX.finditer(t.get(f"{n}.0", f"{n}.end")):
                t.tag_add(m.lastgroup, f"{n}.0+{m.start()}c", f"{n}.0+{m.end()}c")
            t.tag_add("done", f"{n}.0", f"{n}.end")
        self.typing.follow()
        self.mark_section()

    def on_gutter(self, e, first):
        """点行号选中整行，按住拖动选中多行。"""
        t = self.text
        line = int(t.index(f"@0,{e.y}").split(".")[0])
        if first:
            self.gutter_from = line
        a, b = sorted((self.gutter_from, line))
        self.typing.select(f"{a}.0", f"{b + 1}.0", f"{line}.0")
        t.focus_set()
        self.show_where()

    def show_where(self):
        line, col = self.text.index("insert").split(".")
        self.where.configure(text=f"第 {line} 行")
        self.typing.look_soon()
        self.mark_section()

    # ---- 编译与预览状态

    def compile_now(self, force=False):
        if self.compile_timer:
            self.root.after_cancel(self.compile_timer)
            self.compile_timer = None
        if not self.path or not self.disk:
            return
        if not self.compiler or not self.main:
            self.show_state()
            return
        now = self.current()
        if not force:
            if now[1] is None or self.compiling and now == self.asked:
                return
            if self.preview and now == self.shown:  # 改回了预览对应的内容
                self.gen += 1
                self.compiler.cancel(self.gen)
                self.asked, self.compiling = now, False
                self.show_errors([])
                self.show_state()
                return
            if now == self.asked and self.errors:
                self.show_errors(self.errors)
                self.show_state()
                return
        if self.editing_main():
            self.main_text = now[1]
        else:  # 编辑的是子文件：先写盘，编译器从磁盘读它
            if self.write():
                self.compile_timer = self.root.after(1000, lambda: self.compile_now(force))
                return
            try:
                self.main_text = core.DiskText(self.main.read_bytes()).text
            except (OSError, UnicodeDecodeError) as e:
                self.show_errors([core.TexError(None, f"读不到主文件 {self.main.name}（{e}）", None)])
                return
            now = self.current()  # 主文件可能刚刚开始引用这个文件
        self.watcher.text = self.main_text
        self.gen += 1
        self.asked, self.compiling = now, True
        self.compiler.request(self.gen, self.main_text, self.main.parent)
        self.show_state()

    def on_compiled(self, gen, preview):
        if gen != self.gen or not self.path:
            preview.close()
            return
        self.compiling = False
        position = None
        if self.preview is None:
            position = self.saved_spot()
            if self.settings.get("缩放"):
                self.pdf.fit, self.pdf.zoom = False, self.settings["缩放"]
        old, self.preview, self.shown = self.preview, preview, self.asked
        latest = self.current() == self.asked
        self.watcher.inputs = tuple(f for f in preview.sources if f)
        if latest:
            self.asked = self.shown = self.current()
        self.pdf.set_doc(preview, position)
        self.retire(old)
        self.root.after(1000, self.collect)
        self.show_errors([])
        self.show_state()

    def collect(self):
        """回收旧预览占用的内存。正在打字就等一等。"""
        if time.monotonic() - self.last_key < 2:
            self.root.after(1000, self.collect)
        else:
            gc.collect()

    def on_failed(self, gen, errors):
        if gen == self.gen and self.path:
            self.compiling = False
            self.show_errors(errors)
            self.show_state()

    def show_errors(self, errors):
        self.errors = errors
        self.text.tag_remove("error", "1.0", "end")
        if not errors:
            self.error_box.pack_forget()
            return
        e, target = errors[0], self.error_file(errors[0])
        here = core.same_file(target, self.path)
        name = "" if here else f"{target.name if target else os.path.basename(e.file or '')} "
        place = f"{name}第 {e.line} 行" if e.line else name.strip() or "位置未知"
        self.error_box.configure(text=f"编译失败 · {place}：{e.message}" + ("　（点击跳到该行）" if e.line and target else ""))
        self.error_box.pack(side="bottom", fill="x", before=self.body)
        if e.line and here:
            self.text.tag_add("error", f"{e.line}.0", f"{e.line + 1}.0")
            self.text.mark_set("errorline", f"{e.line}.0")  # 标记会随编辑移动，之后点击仍能跳对

    def error_file(self, e):
        """出错的文件。宏包内部的错误等无法打开的情况返回 None。"""
        if not e.file:
            return self.main if e.line else None
        for name in (e.file, e.file + ".tex"):
            f = Path(os.path.abspath(self.main.parent / name))
            if f.is_file() and f.suffix.lower() in core.EDITABLE:
                return f
        return None

    def go_error(self):
        if self.errors and self.errors[0].line and self.error_file(self.errors[0]):
            self.switch(self.error_file(self.errors[0]), self.show_error_line)

    def show_error_line(self):
        if "errorline" in self.text.mark_names():
            self.text.mark_set("insert", "errorline")
            self.text.see("insert")
            self.text.focus_set()

    def show_state(self):
        now = self.current()
        if not self.compiler:
            text, color = "无法预览", RED
        elif not self.main:
            text, color = "附近没有找到主文件，无法预览", MUTED
        elif self.errors and not self.compiling and now == self.asked:
            text, color = "预览已过期（编译失败，显示上次成功的版本）" if self.preview else "编译失败", RED
        elif not self.compiling and self.preview and now == self.shown:
            text, color = "", MUTED  # 一切正常时不显示
        else:
            text, color = "更新中…", MUTED
        self.state.configure(text=text, fg=color)

    def show_page(self):
        total = len(self.pdf.tops)
        self.total.configure(text=f"/ {total or '–'}")
        self.zoom_label.configure(text=f"{self.pdf.zoom * 100:.0f}%")
        if self.root.focus_get() is not self.page_box:
            self.page_box.delete(0, "end")
            self.page_box.insert(0, str(self.pdf.current_page() or ""))

    def jump_page(self, _):
        value = self.page_box.get().strip()
        if value.isdigit() and self.pdf.tops:
            self.pdf.go(int(value) - 1)
        self.pdf.canvas.focus_set()
        self.show_page()

    # ---- 双向定位

    def pdf_to_source(self, page, x, y):
        hit = self.preview.locate_source(page, x, y)
        if hit is None:
            self.say("这里没有对应的源码（页码、页眉或空白处）。")
            return
        if isinstance(hit, str):
            self.say(f"这部分内容来自 {os.path.basename(hit)}，现在读不到这个文件。", AMBER)
            return
        self.switch(hit.file or self.main, lambda: self.reveal(hit))

    def reveal(self, hit):
        """在当前文件里跳到 hit 并高亮。"""
        source = self.preview and self.preview.sources.get(hit.file)
        if not source:
            return
        line, same = hit.line, True
        now = self.content()
        if now != source.text:
            line, same = core.LineMap(source.lines, now.split("\n"))(hit.line)
        t = self.text
        start, end = f"{line}.0", f"{line}.end"
        t.mark_set("insert", f"{line}.0+{hit.col}c" if same else start)
        t.tag_remove("sel", "1.0", "end")
        self.see_middle(line)
        self.flash([("hitline", start, end)] + ([("hit", f"{start}+{hit.col}c", f"{start}+{hit.col + hit.length}c")] if same and hit.length else []))
        t.focus_set()
        self.show_where()
        if not same:
            self.say(f"第 {line} 行附近：这一处在预览之后已经改过，位置是近似的。", AMBER)
        else:
            self.say(f"已定位到第 {line} 行" + ("" if hit.quality == "word" else "附近（公式或宏生成的内容按行定位）"))

    def see_middle(self, line):
        self.text.see(f"{line}.0")
        self.text.update_idletasks()
        info = self.text.dlineinfo(f"{line}.0")
        height = self.text.winfo_height()
        if not info or not height * 0.12 < info[1] < height * 0.8:
            self.text.yview(f"{line}.0")
            self.text.update_idletasks()
            self.text.yview_scroll(-int(height * 0.35), "pixels")

    def flash(self, spans, seconds=3):
        """短暂高亮若干区段。"""
        if self.flash_timer:
            self.root.after_cancel(self.flash_timer)
        clear = lambda: [self.text.tag_remove(tag, "1.0", "end") for tag in ("hitline", "hit")]
        clear()
        for tag, a, b in spans:
            self.text.tag_add(tag, a, b)
        self.flash_timer = self.root.after(seconds * 1000, clear)

    def on_ctrl_click(self, e):
        self.text.focus_set()
        self.text.mark_set("insert", f"@{e.x},{e.y}")
        self.text.tag_remove("sel", "1.0", "end")
        self.source_to_pdf()
        return "break"

    def source_to_pdf(self, at_top=False):
        source = self.preview and self.preview.source_of(self.path, self.main)
        if not source:
            self.say(f"{self.path.name} 没有出现在 {self.main.name} 的 PDF 里。" if self.preview else "还没有可用的预览。")
            return
        t, at = self.text, "insert"
        if t.tag_ranges("sel"):  # 选中了一段文字时，以选区里第一个字为准
            chosen = t.get("sel.first", "sel.last")
            at = t.index(f"sel.first+{len(chosen) - len(chosen.lstrip())}c") if chosen.strip() else "insert"
        line = int(t.index(at).split(".")[0])
        col = len(t.get(f"{line}.0", at))
        same = True
        now = self.content()
        if now != source.text:
            line, same = core.LineMap(now.split("\n"), source.lines)(line)
        hit = self.preview.locate_pdf(line, col, source)
        if not hit:
            self.say("这一行在 PDF 中没有对应内容（注释、定义或空行）。")
            return
        self.pdf.highlight(hit, at_top)
        if not same:
            self.say(f"PDF 第 {hit.page} 页附近：这一行还没有编译进预览，位置是近似的。", AMBER)
        else:
            self.say(f"PDF 第 {hit.page} 页" + ("" if hit.quality == "word" else "，按所在行或公式高亮"))

    # ---- 查找

    def show_find(self):
        self.goto_bar.pack_forget()
        self.find_bar.pack(side="top", fill="x", before=self.body)
        if self.text.tag_ranges("sel"):
            chosen = self.text.get("sel.first", "sel.last")
            if chosen and "\n" not in chosen:
                self.find_text.delete(0, "end")
                self.find_text.insert(0, chosen)
        self.find_text.focus_set()
        self.find_text.select_range(0, "end")
        self.find_all()

    def show_replace(self):
        """查找框下面多出一行替换。替换时大小写要紧（\\phi 和 \\Phi 不同），所以自动区分大小写。"""
        self.replace_row.pack(side="bottom", fill="x", before=self.find_text)
        self.set_case(True)
        self.show_find()

    def set_case(self, on):
        self.find_case = on
        self.case_button.configure(bg="#cfdcec" if on else BAR)
        if self.find_bar.winfo_ismapped():
            self.find_all()

    def replace_one(self):
        """替换当前这一处，跳到下一处。"""
        if (self.find_text.get(), self.content()) != self.found_for or self.found_at < 0:
            self.find_all()
        elif str(self.text["state"]) != "disabled":
            a, b = (self.text.index(i) for i in self.found[self.found_at])
            with self.typing.step() as t:
                t.delete(a, b)
                t.insert(a, self.replace_text.get(), "")
                t.mark_set("insert", f"{a}+{editing.Typing.width(self.replace_text.get())}c")
            self.find_all()
        return "break"

    def replace_all(self):
        if (self.find_text.get(), self.content()) != self.found_for:
            self.find_all(move=False)
        count = len(self.found)
        if count and str(self.text["state"]) != "disabled":
            new = self.replace_text.get()
            with self.typing.step() as t:
                for a, b in reversed(self.found):
                    a, b = t.index(a), t.index(b)
                    t.delete(a, b)
                    t.insert(a, new, "")
            self.find_all(move=False)
            self.show_where()
            self.say(f"已替换 {count} 处，按 Ctrl+Z 可以一次全部撤销。")

    @staticmethod
    def delete_word_in(box, way):
        """查找框等单行输入框里的 Ctrl+退格、Ctrl+Delete。"""
        if box.selection_present():
            box.delete("sel.first", "sel.last")
        else:
            s, at = box.get(), box.index("insert")
            box.delete(*((editing.before_word(s, at), at) if way < 0 else (at, editing.after_word(s, at, True))))
        return "break"

    def show_goto(self):
        self.hide_find()
        self.goto_bar.pack(side="top", fill="x", before=self.body)
        self.goto_count.configure(text=f"行，共 {self.text.index('end-1c').split('.')[0]} 行")
        self.goto_text.delete(0, "end")
        self.goto_text.focus_set()

    def hide_goto(self):
        self.goto_bar.pack_forget()
        self.text.focus_set()

    def goto_line(self):
        said = self.goto_text.get().strip()
        self.hide_goto()
        if said.isdecimal():
            line = min(max(1, int(said)), int(self.text.index("end-1c").split(".")[0]))
            self.typing.go(f"{line}.0")
            self.see_middle(line)
            self.show_where()
        return "break"

    def hide_find(self):
        self.find_bar.pack_forget()
        self.replace_row.pack_forget()
        self.set_case(False)
        self.text.tag_remove("find", "1.0", "end")
        self.text.tag_remove("findcur", "1.0", "end")
        self.text.focus_set()

    def on_find_key(self, e):
        if (self.find_text.get(), self.content()) != self.found_for and e.keysym not in ("Return", "Escape"):
            self.find_all()

    def find_all(self, move=True):
        t, q = self.text, self.find_text.get()
        t.tag_remove("find", "1.0", "end")
        t.tag_remove("findcur", "1.0", "end")
        self.found, self.found_for = [], (q, self.content())
        if q:
            pattern = re.compile(re.escape(q), 0 if self.find_case else re.I)
            for n, s in enumerate(self.found_for[1].split("\n"), 1):
                for m in pattern.finditer(s):
                    self.found.append(tuple(f"{n}.{editing.Typing.width(s[:k])}" for k in m.span()))
            for a, b in self.found:
                t.tag_add("find", a, b)
        self.found_at = -1
        if self.found and move:
            self.found_at = next((i for i, (a, _) in enumerate(self.found) if t.compare(a, ">=", "insert")), 0)
            self.show_found()
        else:
            self.find_count.configure(text="没有找到" if q and not self.found else "")

    def find_next(self, step):
        if not self.find_bar.winfo_ismapped():
            self.show_find()
            return "break"
        if (self.find_text.get(), self.content()) != self.found_for:
            self.find_all()
        elif self.found:
            self.found_at = (self.found_at + step) % len(self.found)
            self.show_found()
        return "break"

    def show_found(self):
        a, b = self.found[self.found_at]
        self.text.tag_remove("findcur", "1.0", "end")
        self.text.tag_add("findcur", a, b)
        self.text.mark_set("insert", a)
        self.text.see(b)
        self.text.see(a)
        self.show_where()
        self.find_count.configure(text=f"{self.found_at + 1} / {len(self.found)}")

    # ---- 外部修改

    def on_disk(self, serial, disk, signature):
        """监视线程读到了稳定的新内容。"""
        if serial != self.watcher.serial or not self.disk:
            return
        if signature != self.watcher.signature(self.path):  # 读完之后文件又变了，等下一次读取
            return
        if disk.raw != self.disk.raw:
            self.take_in(disk, signature[0] / 1e9)
        elif self.hint.cget("text").startswith("磁盘文件"):
            self.say("")

    def on_disk_problem(self, serial, problem):
        if serial == self.watcher.serial and self.disk:
            self.say(f"磁盘文件读不到有效内容：{problem}。编辑器里的内容保持不变，恢复后会自动重新检查。", RED, 0)

    def on_around(self, serial):
        """样式、图片等周边文件变了。"""
        if serial == self.watcher.serial and self.disk:
            self.compile_now(force=True)

    def take_in(self, disk, written):
        """别的程序写了新版本：并进编辑器，我正在输入的内容也保留。written 为对方写入的时间。"""
        mine = self.content()
        merged, other, spots = core.merge(self.ancestor(disk.text, written), mine, disk.text)
        try:
            self.keep("other", self.disk.raw, "外部修改前")
            if spots:
                core.keep_copy(self.backup_dir, self.path, disk.raw, "同处修改时的外部版本")
        except OSError:
            self.on_exception(*sys.exc_info())
        self.disk, self.recent = disk, []
        self.text.configure(state="normal")
        self.put(merged)
        if self.lossy(merged):
            return
        self.outside.add((hash(mine), hash(merged)))
        if spots:
            self.clash = merged, other, spots
        self.show_banner()
        self.show_where()
        if mine != merged:
            self.say(f"已同步外部修改：{self.where_changed(mine, merged)}")
        self.compile_now()
        if self.dirty():
            self.save_soon()

    def ancestor(self, text, written):
        """对方是在哪个版本上改的。通常就是磁盘上的当前版本；但对方可能刚好在我自动保存的前一瞬间读了文件，
        又在之后写回，这时按它真正的出发点来合并，刚保存的那几个字才不会被当成“对方删掉了”。"""
        best = self.disk.text
        near = [v for v, until in self.recent if until > written - 2 and time.time() - until < 10]
        if text not in near:  # 与某个旧版本完全相同，说明是有意恢复
            for v in reversed(near):
                if core.distance(v, text) < core.distance(best, text):
                    best = v
        return best

    def put(self, new_text):
        """把编辑器内容换成 new_text。只动有差异的地方，光标和滚动位置自然保持；整体算撤销里的一步。"""
        t = self.text
        self.typing.close()
        old, new = self.content().split("\n"), new_text.split("\n")
        ops = [o for o in core.opcodes(old, new) if o[0] != "equal"]
        if not ops:
            return
        t.mark_set("viewtop", "@0,0")
        t.mark_gravity("viewtop", "left")
        shift = t.dlineinfo("viewtop")
        t.edit_separator()
        t.configure(autoseparators=False)
        for tag, i1, i2, j1, j2 in reversed(ops):
            part = "\n".join(new[j1:j2])
            if tag == "insert":
                if i1 < len(old):
                    t.insert(f"{i1 + 1}.0", part + "\n")
                else:
                    t.insert("end-1c", "\n" + part)
            elif tag == "delete":
                if i2 < len(old):
                    t.delete(f"{i1 + 1}.0", f"{i2 + 1}.0")
                else:
                    t.delete(f"{i1 + 1}.0 - 1c" if i1 else "1.0", "end-1c")
            else:
                self.replace_lines(i1, old[i1:i2], new[j1:j2])
        t.edit_separator()
        t.configure(autoseparators=True)
        t.yview("viewtop")
        if shift and shift[1] < 0:
            t.yview_scroll(-shift[1], "pixels")

    def replace_lines(self, at, old, new):
        """替换若干行，只动真正不同的词，这样落在同一行里的光标也不会跳走。"""
        a, b = core.words("\n".join(old)), core.words("\n".join(new))
        starts = [0]
        for w in a:
            starts.append(starts[-1] + len(w))
        for tag, i1, i2, j1, j2 in reversed(core.opcodes(a, b) if max(len(a), len(b)) <= 4000 else [("replace", 0, len(a), 0, len(b))]):
            if tag != "equal":
                where = f"{at + 1}.0+{starts[i1]}c"
                self.text.delete(where, f"{at + 1}.0+{starts[i2]}c")
                self.text.insert(where, "".join(b[j1:j2]))

    def wrap_banner(self, _=None):
        """窄窗口下说明文字换行，不把按钮挤出去。"""
        buttons = sum(b.winfo_reqwidth() + 8 for b in self.banner_buttons.values())
        self.banner_text.configure(wraplength=max(self.px(160), self.banner.winfo_width() - buttons - 30))

    def show_banner(self):
        """只在两边同时改了同样的词时出现，不挡编辑，也不影响自动保存。"""
        if not self.clash:
            self.banner.pack_forget()
            return
        lines = "、".join(str(n) for n in self.clash[2][:4])
        self.banner_text.configure(text=f"第 {lines} 行，你和外部程序同时改了同一处。现在用的是你的写法，对方的整份版本已存进备份。")
        self.banner.pack(fill="x", before=self.outer)

    def dismiss(self):
        self.clash = None
        self.show_banner()

    def use_theirs(self):
        """只把冲突的那几处换成对方的写法，之后的编辑保留；可以用 Ctrl+Z 撤回。"""
        if self.clash:
            mine, other, _ = self.clash
            self.put(core.merge(mine, self.content(), other)[1])
            self.dismiss()

    def show_diff(self):
        if not self.clash:
            return
        win = tk.Toplevel(self.root)
        win.title("差异：红色为对方的写法，绿色为我的写法")
        win.geometry(f"{self.px(900)}x{self.px(560)}")
        box = tk.Text(win, wrap="word", font=self.fonts["code"][0], bd=0, padx=10, pady=8)
        bar = tk.Scrollbar(win, command=box.yview)
        box.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        box.pack(fill="both", expand=True)
        box.tag_configure("-", background="#fbdcd8")
        box.tag_configure("+", background="#dff3e3")
        box.tag_configure("@", foreground=MUTED)
        for s in list(unified_diff(self.clash[1].split("\n"), self.clash[0].split("\n"), lineterm="", n=2))[2:]:
            box.insert("end", s + "\n", s[:1] if s[:1] in "+-@" else "")
        box.configure(state="disabled")
        win.bind("<Escape>", lambda e: win.destroy())
        self.diff_window = win

    # ---- 自动保存

    def save_soon(self):
        """停顿 0.6 秒就写盘；一直不停地输入时，最多隔 4 秒也写一次。"""
        now = time.monotonic()
        self.typing_since = self.typing_since or now
        if self.save_timer:
            self.root.after_cancel(self.save_timer)
        self.save_timer = self.root.after(int(1000 * min(0.6, max(0, self.typing_since + 4 - now))), self.autosave)

    def autosave(self):
        if self.save_timer:
            self.root.after_cancel(self.save_timer)
        self.save_timer = self.typing_since = None
        if not self.disk or self.dropped or self.closed:
            return
        problem = self.write()
        if not problem:
            if self.stuck and self.hint.cget("text").startswith("还没能保存"):
                self.say("")
            self.stuck = None
            return
        self.stuck = self.stuck or time.monotonic()  # 文件被占用等情况大多很快过去，持续几秒才提示
        if time.monotonic() - self.stuck > 5:
            self.say(f"还没能保存：{problem}。内容都在编辑器里，会自动重试。", RED, 0)
        self.save_timer = self.root.after(1000, self.autosave)

    def write(self):
        """磁盘仍是上次见到的版本时，写入编辑器内容。成功返回 None，否则返回原因。"""
        text, old = self.content(), self.disk
        if text == old.text or str(self.text["state"]) == "disabled":
            return None
        try:
            new = old.encode(text)
            core.write_checked(self.path, old.raw, new, lambda raw: self.keep("me", raw, "保存前"))
        except core.DiskChanged as e:
            self.watcher.recheck()  # 由监视线程等文件写完整后读回来合并
            return CHANGED if e.raw.strip(core.BOM + b"\0") else EMPTY
        except FileNotFoundError:
            return MISSING
        except (OSError, UnicodeEncodeError) as e:
            return getattr(e, "strerror", None) or str(e)
        now = time.time()
        self.recent = [r for r in self.recent if now - r[1] < 10] + [(old.text, now)]
        self.disk = core.DiskText(new)
        return None

    def keep(self, by, raw, label):
        """磁盘上的旧版本被换掉前留底。连续自动保存不必次次都留：换了改动的一方，或距上次留底超过五分钟才留。"""
        now = time.time()
        if by != self.author or now - self.kept_at > 300:
            core.keep_copy(self.backup_dir, self.path, raw, label)
            self.kept_at = now
        self.author = by

    def save(self):
        """立刻写盘，必要时稍等或先合并外部修改。返回是否成功，原因放在 self.problem。"""
        self.problem = None
        if not self.disk:
            return True
        for _ in range(8):
            self.problem = self.write()
            if not self.problem:
                return True
            if self.problem == CHANGED:
                try:
                    disk = core.read_stable(self.path, "\\end{document}" in self.disk.text, tries=20, pause=0.1)
                    self.take_in(disk, os.stat(self.path).st_mtime)
                    continue
                except (core.DiskProblem, OSError) as e:
                    self.problem = str(e)
            time.sleep(0.15)
        return False

    def recreate(self):
        """原文件不见了或变空了，用编辑器里的内容重新写出来。返回是否成功。"""
        try:
            new = self.disk.encode(self.content())
            if self.problem == MISSING:
                with open(self.path, "xb") as f:
                    f.write(new)
            else:
                raw = self.path.read_bytes()
                if raw.strip(core.BOM + b"\0"):
                    return self.save()  # 刚刚又有内容了，走正常合并
                core.write_checked(self.path, raw, new, lambda _: None)
            self.disk, self.problem = core.DiskText(new), None
            return True
        except (OSError, core.DiskChanged) as e:
            self.problem = str(e)
            return False

    def save_now(self):
        done = self.save()
        if not done and self.problem in (MISSING, EMPTY):
            done = self.ask("原文件有问题", f"{self.problem}：\n{self.path}\n\n要用编辑器里的内容恢复这个文件吗？",
                            [("恢复原文件", True), ("取消", None)]) and self.recreate()
        if done:
            self.say("已保存（平时会自动保存）", seconds=3)
        else:
            self.say(f"还没能保存：{self.problem}。内容都在编辑器里，会自动重试。", RED, 0)
            self.save_soon()

    def save_draft(self):
        """把编辑器内容另存为别的文件，不影响原稿。返回是否成功。"""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        name = filedialog.asksaveasfilename(
            parent=self.root, title="另存一份", initialdir=str(self.backup_dir), defaultextension=self.path.suffix,
            initialfile=f"{self.path.stem}-我的草稿-{time.strftime('%Y%m%d-%H%M%S')}{self.path.suffix}", filetypes=[("LaTeX", "*.tex")])
        return bool(name) and self.write_draft(name)

    def write_draft(self, name):
        if os.path.normcase(os.path.abspath(name)) == os.path.normcase(str(self.path)):
            self.say("不能覆盖原稿，请换一个文件名。", RED)
            return False
        try:
            Path(name).write_bytes(self.disk.encode(self.content()))
        except OSError as e:
            self.say(f"没有另存成功：{e.strerror}", RED, 0)
            return False
        return True

    def open_backups(self):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(self.backup_dir)

    # ---- 离开

    def settle(self):
        """离开当前文件前把内容写进原稿。平时不会有任何提示，写不进去才问。返回能否继续。"""
        while not self.save():
            lost = self.problem in (MISSING, EMPTY)
            choice = self.ask("还没能保存", f"{self.problem}。\n\n最近的改动还没有写进\n{self.path}",
                              [("恢复原文件", "recreate") if lost else ("再试一次", "retry"),
                               ("另存一份后继续", "draft"), ("放弃改动", "drop"), ("取消", None)])
            if choice == "recreate" and self.recreate():
                break
            if choice == "drop" or choice == "draft" and self.save_draft():
                self.dropped = True
                break
            if not choice:
                self.save_soon()
                return False
        return True

    def remember(self):
        s = self.settings
        spots = s.setdefault("位置", {})
        if self.path:
            spots.setdefault(str(self.path), {})["行"] = int(self.text.index("insert").split(".")[0])
        if self.preview:
            page, offset = self.pdf.position()
            spots.setdefault(str(self.main), {}).update({"页": page, "偏移": round(offset, 1)})
            s["缩放"] = None if self.pdf.fit else round(self.pdf.zoom, 3)
        s["字号"] = self.fonts["code"][1]

    def quit(self):
        if self.dialog_open() or not self.settle():
            return
        self.remember()
        s, zoomed = self.settings, self.root.state() == "zoomed"
        s["最大化"] = zoomed
        if not zoomed and self.root.state() == "normal":
            s["窗口"] = self.root.geometry()
        self.keep_side()
        s["侧栏"] = self.shown_side
        s["分隔"] = self.ratio
        s.save()
        self.closed = True
        self.bell.close()
        self.root.withdraw()
        self.watcher.close()
        if self.compiler:
            self.compiler.close()
        self.renderer.close()
        self.pdf.doc = None
        for preview in (self.preview, *self.shelf.values()):
            if preview:
                preview.close()
        for job in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.tk.call("after", "cancel", job)
        self.root.destroy()

    def dialog_open(self):
        return getattr(self, "dialog", None) is not None


_SYNTAX = re.compile(r"""
    (?P<env>\\(?:begin|end)\{[^}]*\})
  | (?P<math>\\[\[\]()]|(?<!\\)\$)
  | (?P<command>\\(?:[A-Za-z@]+\*?|.))
  | (?P<comment>%.*)
""", re.X)


def main():
    cfg = load_config()
    path = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else cfg["默认主稿"]
    if core.Bell.ring(path):  # 这个文件已经开着，切到那个窗口就行
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("local.ptex.reader")
    except (AttributeError, OSError):
        pass
    core.remove_stale_temp()
    App(cfg, path).root.mainloop()


if __name__ == "__main__":
    main()
