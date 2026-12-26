"""Windows notification icon using the monitor's existing window procedure."""
import ctypes
from ctypes import wintypes as w


class IconData(ctypes.Structure):
    # NOTIFYICONDATAW, version 2 (through dwInfoFlags).
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT),
        ("uFlags", w.UINT), ("uCallbackMessage", w.UINT), ("hIcon", w.HICON),
        ("szTip", w.WCHAR * 128), ("dwState", w.DWORD), ("dwStateMask", w.DWORD),
        ("szInfo", w.WCHAR * 256), ("uTimeout", w.UINT),
        ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
    ]


class TrayIcon:
    MESSAGE = 0x8000 + 73  # WM_APP

    def __init__(self, hwnd, icon_path, events):
        self.events = events
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.user.LoadImageW.argtypes = [w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT]
        self.user.LoadImageW.restype = w.HICON
        self.user.DestroyIcon.argtypes = [w.HICON]
        self.restart = self.user.RegisterWindowMessageW("TaskbarCreated")
        self.notify = ctypes.WinDLL("shell32").Shell_NotifyIconW
        self.notify.argtypes = [w.DWORD, ctypes.POINTER(IconData)]
        size = self.user.GetSystemMetrics(49)  # SM_CXSMICON
        icon = self.user.LoadImageW(None, icon_path, 1, size, size, 0x10)
        if not icon:
            raise ctypes.WinError(ctypes.get_last_error())
        self.data = IconData(ctypes.sizeof(IconData), hwnd, 1, 7, self.MESSAGE, icon,
                             "PBB · 左键显示挂件，右键打开面板")
        if not self.notify(0, ctypes.byref(self.data)):  # NIM_ADD
            self.user.DestroyIcon(icon)
            raise OSError("无法添加通知区域图标")

    def handle(self, message, event):
        if self.restart and message == self.restart:
            self.notify(0, ctypes.byref(self.data))
        if message != self.MESSAGE:
            return False
        if event in (0x202, 0x205):  # WM_LBUTTONUP, WM_RBUTTONUP
            self.events.put(("tray", "widget" if event == 0x202 else "panel"))
        return True

    def close(self):
        self.notify(2, ctypes.byref(self.data))  # NIM_DELETE
        self.user.DestroyIcon(self.data.hIcon)

class TrayWindow:
    """Own the icon on a hidden local window. Leave both monitor windows untouched."""
    def __init__(self, root, title, icon, events):
        import tkinter as tk
        self.window = tk.Toplevel(root)
        self.window.attributes("-alpha", 0.0)
        self.window.title(title)
        self.window.update_idletasks()
        self.window.withdraw()
        self.hwnd = ctypes.windll.user32.GetAncestor(self.window.winfo_id(), 2)
        self.api = ctypes.WinDLL("comctl32")
        proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM,
                                  ctypes.c_size_t, ctypes.c_size_t)
        self.api.DefSubclassProc.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self.api.DefSubclassProc.restype = ctypes.c_ssize_t
        self.api.SetWindowSubclass.argtypes = [w.HWND, proc, ctypes.c_size_t, ctypes.c_size_t]
        self.api.RemoveWindowSubclass.argtypes = [w.HWND, proc, ctypes.c_size_t]
        self.icon = None
        try:
            self.icon = TrayIcon(self.hwnd, str(icon), events)
        except OSError:
            # Some portable runtimes cannot add notification icons. Use a
            # minimized taskbar window as the restore button in that case.
            self.window.iconbitmap(str(icon))
            self.window.bind("<Map>", self.restore)
            self.events = events

        @proc
        def dispatch(hwnd, msg, wp, lp, uid, ref):
            if self.icon and self.icon.handle(msg, lp):
                return 0
            if not self.icon and msg == TrayIcon.MESSAGE:
                events.put(("tray", "widget"))
                return 0
            return self.api.DefSubclassProc(hwnd, msg, wp, lp)

        self.proc = dispatch
        if not self.api.SetWindowSubclass(self.hwnd, self.proc, 1, 0):
            if self.icon:
                self.icon.close()
            raise OSError("无法初始化挂件托盘")
        self.window.bind("<Destroy>", self.close)

    def restore(self, event):
        if self.window.state() == "normal":
            self.window.withdraw()
            self.events.put(("tray", "widget"))

    def close(self, event):
        self.api.RemoveWindowSubclass(self.hwnd, self.proc, 1)
        if self.icon:
            self.icon.close()
