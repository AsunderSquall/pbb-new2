"""Read only the numeric fields of an already running Windows PBB 7.1.1 panel."""
import ctypes as c
from ctypes import wintypes as w
import tkinter as tk
from tkinter.font import Font

user = c.WinDLL("user32")
gdi = c.WinDLL("gdi32")
user.GetDC.restype = w.HDC
gdi.CreateCompatibleDC.restype = w.HDC
gdi.CreateCompatibleBitmap.restype = w.HBITMAP
gdi.SelectObject.restype = w.HANDLE
gdi.SelectObject.argtypes = [w.HDC, w.HANDLE]
gdi.CreateCompatibleDC.argtypes = [w.HDC]
gdi.CreateCompatibleBitmap.argtypes = [w.HDC, c.c_int, c.c_int]
gdi.BitBlt.argtypes = [w.HDC, c.c_int, c.c_int, c.c_int, c.c_int, w.HDC, c.c_int, c.c_int, w.DWORD]
gdi.GetBitmapBits.argtypes = [w.HBITMAP, w.LONG, c.c_void_p]
gdi.DeleteObject.argtypes = [w.HANDLE]
gdi.DeleteDC.argtypes = [w.HDC]
user.ReleaseDC.argtypes = [w.HWND, w.HDC]


def children(hwnd):
    child = user.GetWindow(hwnd, 5)  # GW_CHILD
    while child:
        yield child
        child = user.GetWindow(child, 2)  # GW_HWNDNEXT


def rect(hwnd):
    r = w.RECT()
    user.GetWindowRect(hwnd, c.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def pixels(hwnd, limit, height=None):
    _, _, width, h = rect(hwnd)
    width, h = min(width, limit), min(h, height or h)
    if width <= 1 or h <= 1:
        return []
    dc = user.GetDC(hwnd)
    if not dc:
        return []
    mem = gdi.CreateCompatibleDC(dc)
    bmp = gdi.CreateCompatibleBitmap(dc, width, h)
    prev = gdi.SelectObject(mem, bmp)
    try:
        data = c.create_string_buffer(width * h * 4)
        if not gdi.BitBlt(mem, 0, 0, width, h, dc, 0, 0, 0xcc0020):
            return []
        if gdi.GetBitmapBits(bmp, len(data), data) != len(data):
            return []
        green = data.raw[1::4]
        # Top 5 has a dark one-pixel border, so the corner is not the background.
        dark = sum(green) < 128 * len(green)
        mask = green.translate(bytes(int((v < 128) != dark) for v in range(256)))
        return [mask[i:i + width] for i in range(0, len(mask), width)]
    finally:
        gdi.SelectObject(mem, prev)
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(mem)
        user.ReleaseDC(hwnd, dc)


def signature(rows, start, width):
    return b"".join(row[start:start + width] for row in rows).strip(b"\0")


class Alphabet:
    def __init__(self, parent, font, alphabet, palettes):
        self.font = Font(parent, font=font)
        self.width = self.font.measure("0")
        self.letters = alphabet
        self.samples = []
        for bg, fg in palettes:
            sample = tk.Label(parent, font=self.font, text=alphabet, bg=bg, fg=fg,
                              borderwidth=0, highlightthickness=0, padx=0, pady=0)
            sample.pack(anchor="w")
            self.samples.append(sample)

    def learn(self):
        self.glyphs = {}
        for sample in self.samples:
            rows = pixels(sample.winfo_id(), 1024)
            for i, letter in enumerate(self.letters):
                self.glyphs[signature(rows, i * self.width, self.width)] = letter
        self.glyphs[b""] = " "

    def read(self, hwnd, offset, length, top=0):
        width = self.width
        rows = pixels(hwnd, offset + length * width, top + self.font.metrics("linespace"))[top:]
        if not rows:
            return ""
        return "".join(self.glyphs.get(signature(rows, x, width), "?")
                       for x in range(offset, len(rows[0]) - width + 1, width)).strip()


class PanelReader:
    def __init__(self, root, face):
        sample = tk.Toplevel(root)
        sample.overrideredirect(True)
        sample.geometry("+0+0")
        sample.attributes("-alpha", 0.01)
        light = ("#f7f7f7", "#171717")
        dark = ("#101510", "#eaf3ea")
        self.stat = Alphabet(sample, (face, 15, "bold"), "0123456789.T/d",
                             [light, ("#101510", "#74d88d")])
        self.family = Alphabet(sample, (face, 12, "bold"), "QPDFCJWS", [light, dark])
        self.score = Alphabet(sample, (face, 11), "0123456789.",
                              [light, dark, ("#ffffff", "#171717"), ("#0d120d", "#eaf3ea")])
        sample.update()
        for alphabet in (self.stat, self.family, self.score):
            alphabet.learn()
        sample.destroy()


    def snapshot(self, hwnd):
        import re
        # Follow the 7.1.1 Tk hierarchy, ordering by position rather than HWND.
        body = next(children(next(children(hwnd))))
        side, right = sorted(children(body), key=rect)
        header = next(h for h in children(side) if len(list(children(h))) == 7)
        blocks = sorted((h for h in children(header) if any(children(h))),
                        key=lambda h: rect(h)[1::-1])
        values = [max(children(blocks[i]), key=lambda h: rect(h)[1]) for i in (0, 3)]
        speed, count = [self.stat.read(h, 2, 20) for h in values]
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?T/d", speed):
            speed = "--"
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?T|0", count):
            count = "--"
        frame = max(children(right), key=lambda h: rect(h)[3])
        canvas = next(h for h in children(frame) if any(children(h)))
        area = next(children(canvas))
        scores = {}
        for panel in sorted(children(area), key=lambda h: rect(h)[1]):
            parts = sorted(children(panel), key=lambda h: rect(h)[1])
            fields = sorted(children(parts[0]), key=rect)
            if not fields:
                continue
            key = self.family.read(fields[0], 2, 3).lower()
            if len(parts) == 1 and len(fields) == 4:
                value = self.score.read(fields[1], 0, 6)
            elif len(parts) == 2:
                # Tk Text has 8x6 padding, a 1px border and no focus ring on Windows.
                # Check rank as well, so scrolling never promotes a lower score.
                line = self.score.read(parts[1], 9, 9, 7)
                value = line[3:].strip() if line.startswith("1. ") else ""
            else:
                continue
            if re.fullmatch("[a-z]{2,3}", key):
                scores[key] = [(int(value), "")] if value.isdigit() else []
        return speed, count, scores


def find_monitor(executable):
    """Only attach to a frozen monitor in this exact installation."""
    from pathlib import Path
    kernel = c.WinDLL("kernel32")
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    hwnd = 0
    while True:
        hwnd = user.FindWindowExW(None, hwnd, "TkTopLevel", "PBB 测号监控")
        if not hwnd:
            return None
        pid = w.DWORD()
        user.GetWindowThreadProcessId(hwnd, c.byref(pid))
        handle = kernel.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        if handle:
            try:
                buf = c.create_unicode_buffer(32768)
                size = w.DWORD(len(buf))
                if (kernel.QueryFullProcessImageNameW(handle, 0, buf, c.byref(size))
                        and Path(buf.value) == executable):
                    return hwnd
            finally:
                kernel.CloseHandle(handle)
