"""主面板内的挂件控制器。直接消费 Tk 变量与排行榜，和面板布局无关。"""
import queue
import sys

from .widget import ScoreWidget


class NativeWidget:
    def __init__(self, monitor, font, families, selected, save, icon, title):
        self.root = monitor
        self.widget = ScoreWidget(monitor, font, families, selected, save, self.open_panel)
        self.events = queue.SimpleQueue()
        self.tray = None
        if sys.platform == "win32":
            from .tray import TrayWindow
            try:
                self.tray = TrayWindow(monitor, title, icon, self.events)
            except OSError as exc:
                monitor.status_var.set(f"托盘不可用，请从面板打开挂件：{exc}")
            if self.tray and not self.tray.icon:
                self.widget.bind("<Unmap>", self.hide, add="+")
                self.widget.bind("<Map>", lambda event: self.tray.window.withdraw())
        # 子控件间切换焦点不算重新打开面板。
        monitor.bind("<FocusIn>", self.focus, add="+")
        monitor.bind("<Map>", self.focus, add="+")

    def focus(self, event):
        if event.widget is self.root:
            self.widget.acknowledge()

    def hide(self, event):
        if event.widget is self.widget and self.widget.state() == "withdrawn":
            self.tray.window.iconify()

    def open_panel(self):
        self.widget.acknowledge()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def drain(self):
        while not self.events.empty():
            _, action = self.events.get()
            if action == "widget":
                self.widget.show()
            else:
                self.open_panel()

    def reset(self):
        self.widget.last_scores.clear()
        self.widget.acknowledge()
        self.widget.refresh()
