"""Optional monitor launcher and adapter for an existing Windows release."""
from pathlib import Path
import queue
import sys
import tkinter as tk
from tkinter import messagebox

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "source" if (ROOT / "source/pbb").is_dir() else ROOT
sys.path.insert(0, str(SOURCE))
from pbb import ui
from .legacy import PanelReader, find_monitor, user
from .tray import TrayIcon, TrayWindow
from .widget import ScoreWidget

TITLE = f"PBB Score Widget | {ROOT}"
EXE = ROOT / "PBBMonitor/PBBMonitor.exe"
ASSETS = ROOT / "PBBMonitor/_internal/assets"


def save_selection(keys):
    settings = ui.load_ui_settings()
    settings["widget_scores"] = keys
    ui.save_ui_settings(settings)


class Plugin:
    def __init__(self, root, hwnd=None):
        self.root = root
        self.hwnd = hwnd
        self.panel = hwnd or user.GetAncestor(root.winfo_id(), 2)
        self.was_active = False
        self.events = queue.SimpleQueue()
        if hwnd:
            self.reader = PanelReader(root, ui.UI_FONT)
            root.stat_vars = {k: tk.StringVar(root, "--") for k in ("realtime", "count")}
            root.boards = {}
            root.families = list(ui.FAMILIES)
        selected = ui.load_ui_settings().get("widget_scores")
        self.widget = ScoreWidget(root, ui.UI_FONT, ui.FAMILIES,
                                  selected if isinstance(selected, list) else ui.FAMILIES,
                                  save_selection, self.open_panel)
        self.tray = TrayWindow(root, TITLE, ui.ICON_FILE, self.events)
        if not self.tray.icon:
            self.widget.bind("<Unmap>", self.hide, add="+")
            self.widget.bind("<Map>", lambda event: self.tray.window.withdraw())
        self.widget.show()
        if hwnd:
            self.widget.bind("<Button-3>", self.menu)
        self.remaining = 0
        self.tick()

    def hide(self, event):
        if event.widget is self.widget and self.widget.state() == "withdrawn":
            self.tray.window.iconify()

    def menu(self, event):
        menu = tk.Menu(self.widget, tearoff=False)
        menu.add_command(label="退出挂件", command=self.root.destroy)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.destroy()

    def open_panel(self):
        self.widget.acknowledge()
        if self.hwnd:
            if user.IsIconic(self.hwnd):
                user.ShowWindowAsync(self.hwnd, 9)
            user.SetForegroundWindow(self.hwnd)
        else:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()

    def read_panel(self):
        root = self.root
        if user.IsIconic(self.hwnd):
            root.stat_vars["realtime"].set("已暂停读取")
            return
        try:
            speed, count, boards = self.reader.snapshot(self.hwnd)
        except (IndexError, ValueError, StopIteration, OSError):
            root.stat_vars["realtime"].set("等待读取")
            return
        root.stat_vars["realtime"].set(speed)
        root.stat_vars["count"].set(count)
        root.families = [k for k in boards if k in ui.FAMILIES]
        root.boards = boards

    def tick(self):
        if self.hwnd and not user.IsWindow(self.hwnd):
            self.root.destroy()
            return
        while not self.events.empty():
            _, action = self.events.get()
            if action == "widget":
                self.widget.show()
                self.remaining = 0
            else:
                self.open_panel()
        active = user.GetForegroundWindow() == self.panel
        opened = active and not self.was_active
        self.was_active = active
        if self.remaining <= 0 or opened:
            if self.hwnd:
                self.read_panel()
            elif not any(self.root.boards.values()):
                self.widget.last_scores.clear()
                self.widget.acknowledge()
            self.widget.refresh()
            self.remaining = 10 if self.hwnd else 3
        if opened:
            self.widget.acknowledge()
        self.remaining -= 1
        self.root.after(100, self.tick)


def main():
    ui.enable_windows_dpi_awareness()
    existing = user.FindWindowW("TkTopLevel", TITLE)
    if existing:
        user.PostMessageW(existing, TrayIcon.MESSAGE, 1, 0x202)
        return
    if ASSETS.is_dir():
        ui.ICON_FILE = str(ASSETS / "icon.ico")
        ui.ICON_PNG_FILE = str(ASSETS / "icon_taskbar.png")
    hwnd = find_monitor(EXE)
    if hwnd:
        ui.load_ui_font()
        root = tk.Tk()
        root.withdraw()
    else:
        root = ui.Monitor()
    try:
        if not hwnd and hasattr(root, "_show_widget"):
            root._show_widget()
        else:
            plugin = Plugin(root, hwnd)
    except Exception as exc:
        messagebox.showerror("挂件启动失败", str(exc), parent=root)
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
