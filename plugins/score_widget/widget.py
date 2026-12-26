"""Compact always-on-top view of the monitor's current session."""
import tkinter as tk
import sys
import time
from tkinter import messagebox
from tkinter.font import Font

BG = "#101923"
FG = "#f1f6fc"
MUTED = "#b9c8d8"
ACCENT = "#6de5c3"
CHANGED = "#ffda72"
HIGHLIGHT_MIN_T = 0.1
KEY = "#808081"


def row_lightness(x, y, width, height, centers):
    """一次复制挂件下方的小片区域，只取每行留白处的亮度，不保存图像。"""
    import ctypes as c
    from ctypes import wintypes as w
    user, gdi = c.WinDLL("user32"), c.WinDLL("gdi32")
    user.GetDC.restype = w.HDC
    screen = user.GetDC(None)
    if not screen:
        return []
    mem = bitmap = old = None
    try:
        gdi.CreateCompatibleDC.restype = w.HDC
        gdi.CreateCompatibleBitmap.restype = w.HBITMAP
        gdi.SelectObject.restype = w.HANDLE
        mem = w.HDC(gdi.CreateCompatibleDC(w.HDC(screen)))
        bitmap = w.HBITMAP(gdi.CreateCompatibleBitmap(w.HDC(screen), width, height))
        if not mem or not bitmap:
            return []
        old = gdi.SelectObject(mem, bitmap)
        if not old or not gdi.BitBlt(mem, 0, 0, width, height, w.HDC(screen), x, y, 0xCC0020):
            return []
        values = []
        for cy in centers:
            levels = []
            # 最小缩放下仍有 7px 边距。不能采到透明层自己绘制的数字。
            for cx in (2, 4, width - 5, width - 3):
                for dy in (-5, 0, 5):
                    rgb = gdi.GetPixel(mem, cx, cy + dy)
                    if rgb != -1:
                        levels.append((54 * (rgb & 255) + 183 * ((rgb >> 8) & 255)
                                       + 19 * ((rgb >> 16) & 255)) // 256)
            levels.sort()
            middle = len(levels) // 2
            values.append((levels[middle] + levels[(len(levels)-1)//2]) // 2 if levels else 128)
        return values
    finally:
        if old:
            gdi.SelectObject(mem, w.HANDLE(old))
        if bitmap:
            gdi.DeleteObject(bitmap)
        if mem:
            gdi.DeleteDC(mem)
        user.ReleaseDC(None, w.HDC(screen))


class ScoreWidget(tk.Toplevel):
    def __init__(self, monitor, font, families, selected, save, open_panel):
        super().__init__(monitor, bg=BG, padx=10, pady=7)
        self.withdraw()
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.88)
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.font = font
        self.scale = 1.0
        self.resizing = None
        self.fonts = [Font(self, family=font, weight=weight, size=pt)
                      for weight, pt in (("normal", 10), ("bold", 10), ("normal", 9))]
        self.selected = [key for key in families if key in selected]
        self.options = {key: tk.BooleanVar(self, key in selected) for key in families}
        self.save = save
        self.rows = {}
        self.last_scores = {}
        self.changed = set()
        for i, (title, key) in enumerate((("实时速度", "realtime"), ("总测号量", "count"))):
            self.rowconfigure(i, weight=1)
            self.label(self, title, MUTED).grid(row=i, column=0, sticky="w")
            value = self.label(self, "", ACCENT if i == 0 else FG, bold=True)
            value.configure(textvariable=monitor.stat_vars[key], anchor="e")
            value.grid(row=i, column=1, sticky="ew")
        self.columnconfigure(1, weight=1)
        self.rule = tk.Frame(self, height=1, bg="#394858")
        self.rule.grid(row=2, columnspan=2, sticky="ew", pady=5)
        self.table = tk.Frame(self, bg=BG)
        self.table.grid(row=3, columnspan=2, sticky="nsew")
        self.table.columnconfigure(1, weight=1)
        bar = self.bar = tk.Frame(self, bg=BG)
        bar.grid(row=4, columnspan=2, sticky="ew", pady=(5, 0))
        for i, (title, command) in enumerate((("打开面板", open_panel),
                                             ("选分", self.edit), ("隐藏挂件", self.withdraw))):
            bar.columnconfigure(i, weight=1)
            button = tk.Button(bar, text=title, command=command, font=self.fonts[2],
                               bg="#223244", fg=FG, activebackground="#345067",
                               activeforeground=ACCENT, relief="flat", bd=0,
                               cursor="hand2", padx=5, pady=3, highlightthickness=0)
            button.grid(row=0, column=i, sticky="ew", padx=1)
            if i == 1:
                self.edit_button = button
        self.editor = tk.Frame(self, bg=BG)
        for i, (key, var) in enumerate(self.options.items()):
            tk.Checkbutton(self.editor, text=key.upper(), variable=var, font=self.fonts[0],
                           bg=BG, fg=FG, selectcolor=BG, activebackground=BG,
                           activeforeground=ACCENT).grid(row=i // 3, column=i % 3, sticky="w")
        self.bind("<ButtonPress-1>", self.start_drag)
        self.bind("<B1-Motion>", self.drag)
        self.offset = None
        self.bind("<ButtonRelease-1>", self.stop_drag)
        self.hover = True
        self.last_sample = 0
        self.inks = {}
        self.contrast_votes = {}
        self.drawn = None
        self.layer = None
        if sys.platform == "win32":
            from .text_layer import TextLayer
            try:
                self.layer = TextLayer()
            except OSError:
                pass
            self.bind("<Unmap>", self.hide_layer, add="+")
            self.hud = tk.Canvas(self, bg=KEY, highlightthickness=0, bd=0, cursor="fleur")
            self.attributes("-transparentcolor", KEY)
            self.pointer_timer = self.after(80, self.poll_pointer)
        self.handles = {}
        for edge, cursor in (("n", "sb_v_double_arrow"), ("s", "sb_v_double_arrow"),
                             ("w", "sb_h_double_arrow"), ("e", "sb_h_double_arrow"),
                             ("nw", "size_nw_se"), ("se", "size_nw_se"),
                             ("ne", "size_ne_sw"), ("sw", "size_ne_sw")):
            if sys.platform != "win32" and len(edge) == 2:
                cursor = "sizing"
            handle = tk.Frame(self, bg=BG, cursor=cursor)
            self.handles[handle] = edge
            horizontal, vertical = edge in ("n", "s"), edge in ("w", "e")
            size = 6 if len(edge) == 1 else 10
            anchor = edge if len(edge) == 2 else ("se" if edge in "es" else "nw")
            position = dict(anchor=anchor, relx=int("e" in anchor), rely=int("s" in anchor),
                            relwidth=int(horizontal), relheight=int(vertical))
            handle.place(**position, width=0 if horizontal else size,
                         height=0 if vertical else size, bordermode="outside")
            line = tk.Frame(handle, bg="#516779" if len(edge) == 1 else ACCENT)
            thickness = 1 if len(edge) == 1 else 3
            line.place(**position, width=0 if horizontal else thickness,
                       height=0 if vertical else thickness)
            self.handles[line] = edge
        self.refresh()
        from pbb.ui import load_ui_settings
        scale = load_ui_settings().get("widget_scale", 1)
        self.apply_scale(1)
        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        if isinstance(scale, (int, float)) and 0.65 <= scale <= 2.5 and scale != 1:
            self.apply_scale(min(scale, (self.winfo_screenheight() - 96) / height))
            width, height = round(width * self.scale), round(height * self.scale)
            self.geometry(f"{width}x{height}")
        self.geometry(f"+{max(0, self.winfo_screenwidth() - width - 24)}+48")

    def poll_pointer(self):
        # 透明区域会穿透鼠标，单靠 Enter/Leave 事件无法可靠唤起按钮。
        if self.winfo_viewable():
            px, py = self.winfo_pointerxy()
            x, y = self.winfo_rootx(), self.winfo_rooty()
            width, height = self.winfo_width(), self.winfo_height()
            inside = (0 <= px - x < width and 0 <= py - y < height)
            hover = inside or bool(self.offset or self.resizing or self.editor.winfo_manager())
            if hover != self.hover:
                self.hover = hover
                if hover:
                    self.hide_layer()
                    self.hud.place_forget()
                    self.attributes("-alpha", 0.88)
                else:
                    self.attributes("-alpha", 0.99)
                    self.hud.place(x=0, y=0, relwidth=1, relheight=1, bordermode="outside")
                    self.hud.tk.call("raise", self.hud._w)
                    self.last_sample = 0
            if not hover:
                self.draw_hud(x, y, width, height)
        self.pointer_timer = self.after(90 if self.winfo_viewable() else 400, self.poll_pointer)

    def hide_layer(self, event=None):
        if self.layer and (event is None or event.widget is self):
            self.layer.hide()
            self.drawn = None

    def destroy(self):
        if self.layer:
            self.layer.close()
            self.layer = None
        if hasattr(self, "pointer_timer"):
            self.after_cancel(self.pointer_timer)
        super().destroy()

    def stop_drag(self, event):
        self.offset = None
        if self.resizing:
            from pbb.ui import load_ui_settings, save_ui_settings
            initial = self.resizing[-1]
            self.resizing = None
            if initial != self.scale:
                settings = load_ui_settings()
                settings["widget_scale"] = self.scale
                try:
                    save_ui_settings(settings)
                except OSError as exc:
                    messagebox.showerror("无法保存挂件大小", str(exc), parent=self)

    def apply_scale(self, scale):
        self.scale = scale
        self.drawn = None
        px = lambda n: max(1, round(n * scale))
        for font, pt in zip(self.fonts, (10, 10, 9)):
            font.configure(size=-round(self.winfo_fpixels(f"{pt}p") * scale))
        self.configure(padx=max(7, px(10)), pady=max(6, px(7)))
        self.rule.grid_configure(pady=px(5))
        self.bar.grid_configure(pady=(px(5), 0))
        for button in self.bar.winfo_children():
            button.configure(padx=px(5), pady=px(3))
            button.grid_configure(padx=px(1))
        for label in self.winfo_children() + self.table.winfo_children():
            if isinstance(label, tk.Label):
                label.configure(pady=px(1), padx=px(1))

    def draw_hud(self, x, y, width, height):
        lines = [("realtime", "实时速度", self.master.stat_vars["realtime"].get()),
                 ("count", "总测号量", self.master.stat_vars["count"].get())]
        lines.extend((k, k.upper(), label["text"]) for k, label in self.rows.items())
        centers = [self.grid_bbox(0, i)[1] + self.grid_bbox(0, i)[3] // 2 for i in (0, 1)]
        centers.extend(label.winfo_rooty() - y + label.winfo_height() // 2
                       for label in self.rows.values())
        now = time.monotonic()
        if now - self.last_sample >= 0.5:
            self.last_sample = now
            for (key, _, _), level in zip(lines, row_lightness(x, y, width, height, centers)):
                # 首次立即选色，之后连续三次越过阈值才切换。
                current = self.inks.setdefault(key, "black" if level >= 128 else "white")
                switch = level < 96 if current == "black" else level > 160
                votes = self.contrast_votes.get(key, 0) + 1 if switch else 0
                if votes >= 3:
                    self.inks[key] = "white" if current == "black" else "black"
                    votes = 0
                self.contrast_votes[key] = votes
        state = (lines, centers, x, y, width, height, dict(self.inks), set(self.changed))
        if state == self.drawn:
            return
        self.drawn = state
        self.hud.delete("all")
        if self.layer and all(0 < cy < height for cy in centers) and centers == sorted(centers):
            rows = [(cy, title, value, self.inks.get(key, "white"), key in self.changed)
                    for (key, title, value), cy in zip(lines, centers)]
            if self.layer.draw(x, y, width, height, self.font, -self.fonts[0]["size"], rows,
                               round(11 * self.scale)):
                return
        if self.layer:
            self.layer.hide()
        for (key, title, value), cy in zip(lines, centers):
            ink = self.inks.get(key, "white")
            pad = round(10 * self.scale)
            for cx, anchor, text in ((pad, "w", title), (width - pad, "e", value)):
                color = CHANGED if anchor == "e" and key in self.changed else ink
                if color == CHANGED and ink == "black":
                    color = "#995400"
                self.hud.create_text(cx, cy, fill=color, text=text, anchor=anchor,
                                     font=self.fonts[int(anchor == "e")])

    def label(self, parent, text, color, bold=False):
        return tk.Label(parent, text=text, bg=BG, fg=color, cursor="fleur",
                        font=self.fonts[int(bold)], pady=max(1, round(self.scale)))

    def start_drag(self, event):
        self.offset = None
        if event.widget in self.handles:
            self.resizing = (self.handles[event.widget], event.x_root, event.y_root,
                             self.winfo_x(), self.winfo_y(), self.winfo_width(),
                             self.winfo_height(), self.scale)
        elif isinstance(event.widget, (tk.Label, tk.Frame, tk.Toplevel, tk.Canvas)):
            self.offset = event.x_root - self.winfo_x(), event.y_root - self.winfo_y()

    def drag(self, event):
        if self.resizing:
            edge, sx, sy, x, y, width, height, scale = self.resizing
            # 将鼠标位移投影到缩放方向，固定对侧边或对角。
            vx = width * (("e" in edge) - ("w" in edge))
            vy = height * (("s" in edge) - ("n" in edge))
            ratio = 1 + ((event.x_root - sx) * vx + (event.y_root - sy) * vy) / (vx*vx + vy*vy)
            limit = min(2.5, scale * (self.winfo_screenheight() - 48) / height,
                        scale * self.winfo_screenwidth() / width)
            target = round(max(0.65, min(limit, scale * ratio)), 3)
            if target == self.scale:
                return
            self.apply_scale(target)
            w, h = round(width * target / scale), round(height * target / scale)
            x += (width - w) * (1 if vx < 0 else 0 if vx else 0.5)
            y += (height - h) * (1 if vy < 0 else 0 if vy else 0.5)
            if 0 <= self.resizing[3] < self.winfo_screenwidth():
                x = max(0, min(x, self.winfo_screenwidth() - w))
            if 0 <= self.resizing[4] < self.winfo_screenheight():
                y = max(0, min(y, self.winfo_screenheight() - h - 48))
            self.geometry(f"{w}x{h}+{round(x)}+{round(y)}")
            return
        if self.offset:
            x = event.x_root - self.offset[0]
            y = event.y_root - self.offset[1]
            self.geometry(f"+{x}+{y}")

    def show(self):
        self.refresh()
        self.deiconify()
        self.lift()

    def edit(self):
        self.geometry("")
        if not self.editor.winfo_manager():
            self.editor.grid(row=5, columnspan=2, pady=(5, 0))
            self.edit_button.configure(text="保存")
            self.update_idletasks()
            y = self.winfo_screenheight() - self.winfo_reqheight() - 48
            if self.winfo_y() > y:
                self.geometry(f"+{self.winfo_x()}+{max(0, y)}")
            return
        selected = [key for key, var in self.options.items() if var.get()]
        try:
            self.save(selected)
        except OSError as exc:
            messagebox.showerror("无法保存挂件设置", str(exc), parent=self)
            return
        self.selected = selected
        self.editor.grid_remove()
        self.edit_button.configure(text="选分")
        self.refresh()

    def acknowledge(self):
        self.changed.clear()
        for label in self.rows.values():
            label.configure(fg=FG, bg=BG)

    def refresh(self):
        # 按本轮面板显示的总量判断。预热期间仍更新基准分，过线后不补亮。
        count = self.master.stat_vars["count"].get()
        try:
            enabled = count.endswith("T") and float(count[:-1]) >= HIGHLIGHT_MIN_T
        except ValueError:
            enabled = False
        if not enabled:
            self.changed.clear()
        for key, entries in self.master.boards.items():
            if entries:
                score = entries[0][0]
                if enabled and key in self.last_scores and score != self.last_scores[key]:
                    self.changed.add(key)
                self.last_scores[key] = score
        keys = [key for key in self.master.families if key in self.selected]
        if keys != list(self.rows):
            self.geometry("")
            self.rowconfigure(3, weight=len(keys))
            for i in range(max(len(self.rows), len(keys))):
                self.table.rowconfigure(i, weight=int(i < len(keys)))
            for child in self.table.winfo_children():
                child.destroy()
            self.rows.clear()
            for i, key in enumerate(keys):
                self.label(self.table, key.upper(), MUTED).grid(row=i, column=0, sticky="w")
                score = self.label(self.table, "—", FG, bold=True)
                score.grid(row=i, column=1, sticky="e")
                self.rows[key] = score
        for key, label in self.rows.items():
            entries = self.master.boards.get(key)
            value = str(entries[0][0]) if entries else "—"
            highlight = key in self.changed and bool(entries)
            color = CHANGED if highlight else FG
            if label["text"] != value or label["fg"] != color:
                label.configure(text=value, fg=color, bg="#503c17" if highlight else BG)
