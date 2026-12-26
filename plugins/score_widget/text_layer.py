"""Windows 透明文字层，使用字形覆盖率作为每个像素的透明度。"""
import ctypes as c
from ctypes import wintypes as w
import struct

user = c.WinDLL("user32")
gdi = c.WinDLL("gdi32")
user.CreateWindowExW.restype = w.HWND
gdi.CreateCompatibleDC.restype = w.HDC
gdi.CreateDIBSection.restype = w.HBITMAP
gdi.CreateFontW.restype = w.HFONT
gdi.SelectObject.restype = w.HANDLE


class TextLayer:
    def __init__(self):
        # 置顶工具窗口，不抢焦点，鼠标事件交给下方窗口。
        self.handle = w.HWND(user.CreateWindowExW(
            0x080800A8, "STATIC", "", 0x80000000, 0, 0, 1, 1, None, None, None, None))
        if not self.handle:
            raise OSError("无法创建透明文字层")

    def close(self):
        user.DestroyWindow(self.handle)

    def hide(self):
        user.ShowWindow(self.handle, 0)

    def draw(self, x, y, width, height, face, size, rows, margin=11):
        dc = w.HDC(gdi.CreateCompatibleDC(None))
        info = struct.pack("<IiiHH6I", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = c.c_void_p()
        bitmap = w.HBITMAP(gdi.CreateDIBSection(dc, info, 0, c.byref(bits), None, 0))
        if not bitmap:
            gdi.DeleteDC(dc)
            return False
        previous = w.HANDLE(gdi.SelectObject(dc, bitmap))
        try:
            c.memset(bits, 0, width * height * 4)
            gdi.SetTextColor(dc, 0xffffff)
            gdi.SetBkMode(dc, 1)
            for column, weight in enumerate((400, 600)):
                font = w.HFONT(gdi.CreateFontW(-size, 0, 0, 0, weight, 0, 0, 0, 1,
                                               0, 0, 4, 0, face))
                old = w.HANDLE(gdi.SelectObject(dc, font))
                try:
                    gdi.SetTextAlign(dc, 2 if column else 0)
                    for cy, title, value, _, _ in rows:
                        text = value if column else title
                        extent = w.SIZE()
                        gdi.GetTextExtentPoint32W(dc, text, len(text), c.byref(extent))
                        gdi.TextOutW(dc, width - margin if column else margin,
                                     cy - extent.cy // 2, text, len(text))
                finally:
                    gdi.SelectObject(dc, old)
                    gdi.DeleteObject(font)
            gdi.GdiFlush()
            # 单色抗锯齿蒙版转为预乘 BGRA，透明边缘与桌面实时混合。
            data = bytearray(c.string_at(bits, width * height * 4))
            data[3::4] = data[1::4]
            for index, (cy, _, _, ink, highlight) in enumerate(rows):
                start = (rows[index - 1][0] + cy) // 2 if index else 0
                end = (rows[index + 1][0] + cy) // 2 if index + 1 < len(rows) else height
                if ink == "black":
                    for channel in range(3):
                        data[start*width*4+channel:end*width*4:4] = bytes((end-start)*width)
                if highlight:
                    colors = (0, 84, 153) if ink == "black" else (114, 218, 255)
                    for channel, intensity in enumerate(colors):
                        lut = bytes(i * intensity // 255 for i in range(256))
                        for line in range(start, end):
                            a = (line * width + width // 2) * 4
                            b = (line + 1) * width * 4
                            data[a+channel:b:4] = data[a+3:b:4].translate(lut)
            c.memmove(bits, bytes(data), len(data))
            blend = c.c_uint32(0x01ff0000)
            ok = user.UpdateLayeredWindow(self.handle, None, c.byref(w.POINT(x, y)),
                c.byref(w.SIZE(width, height)), dc, c.byref(w.POINT()), 0, c.byref(blend), 2)
            if ok:
                user.ShowWindow(self.handle, 8)
            return bool(ok)
        finally:
            gdi.SelectObject(dc, previous)
            gdi.DeleteObject(bitmap)
            gdi.DeleteDC(dc)
