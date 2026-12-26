"""Exercise the actual Tk widget without starting the search engine."""
import ctypes
import os
import tempfile
import unittest
from unittest.mock import patch

from pbb import ui


@unittest.skipUnless(os.name == "nt", "Windows desktop integration")
class WidgetTests(unittest.TestCase):
    def test_session_and_tray(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ui, "SETTINGS_DIR", folder):
            ui.save_ui_settings({"widget_scores": ["qp", "qd"], "other": 1})
            from plugins.score_widget.tray import TrayIcon
            monitor = ui.Monitor()
            try:
                monitor.update()
                monitor._show_widget()
                plugin = monitor.desktop_widget
                monitor.update()
                widget = plugin.widget
                self.assertTrue(widget.attributes("-topmost"))
                self.assertLess(widget.attributes("-alpha"), 1)
                monitor.iconify()
                monitor.update()
                self.assertTrue(widget.winfo_viewable())
                for line in ("count:0.001T cur_speed:2.3T/d", "UI_TOP_BEGIN",
                             "UI_TOP\tqp\t6073\t61", "UI_TOP\tqp\t6000\t62", "UI_TOP_END"):
                    monitor._handle_line(line)
                monitor._refresh_boards()
                self.assertEqual(widget.rows["qp"]["text"], "6073")
                from plugins.score_widget.widget import CHANGED, FG
                self.assertEqual(widget.rows["qp"]["fg"], FG)
                monitor.stat_vars["count"].set("0.099999T")
                monitor.boards["qp"] = [(6100, "a")]
                monitor._refresh_boards()
                self.assertEqual(widget.rows["qp"]["text"], "6100")
                self.assertEqual(widget.rows["qp"]["fg"], FG)
                monitor.stat_vars["count"].set("0.100000T")
                monitor._refresh_boards()
                self.assertEqual(widget.rows["qp"]["fg"], FG)
                monitor.boards["qp"] = [(6124, "a"), (6000, "b")]
                monitor._refresh_boards()
                self.assertEqual(widget.rows["qp"]["fg"], CHANGED)
                monitor._toggle_family("qp")
                monitor._toggle_family("qp")
                self.assertEqual(widget.rows["qp"]["fg"], CHANGED)
                self.assertEqual(monitor.stat_vars["count"].get(), "0.100000T")
                self.assertEqual(monitor.stat_vars["realtime"].get(), "2.3T/d")
                with patch.object(widget, "winfo_pointerxy", return_value=(-1000, -1000)) as pointer:
                    widget.after_cancel(widget.pointer_timer)
                    widget.poll_pointer()
                    monitor.update_idletasks()
                    self.assertTrue(widget.hud.winfo_ismapped())
                    from plugins.score_widget.text_layer import user as layer_user
                    self.assertTrue(layer_user.IsWindowVisible(widget.layer.handle))
                    self.assertFalse(widget.hud.find_all())
                    self.assertTrue(widget.attributes("-transparentcolor"))
                    widget.inks.clear()
                    widget.contrast_votes.clear()
                    with patch("plugins.score_widget.widget.row_lightness",
                               side_effect=[[240, 20, 14, 250], [127] * 4, [10]*4, [225, 0, 0, 0],
                                            [10]*4, [10]*4, [10]*4]):
                        for i in range(7):
                            widget.last_sample = 0
                            widget.draw_hud(0, 0, widget.winfo_width(), widget.winfo_height())
                            self.assertEqual(widget.inks["realtime"], "black" if i < 6 else "white")
                            self.assertEqual(widget.inks["count"], "white")
                    pointer.return_value = (widget.winfo_rootx() + 5, widget.winfo_rooty() + 5)
                    widget.after_cancel(widget.pointer_timer)
                    widget.poll_pointer()
                    monitor.update_idletasks()
                    self.assertFalse(widget.hud.winfo_ismapped())
                    self.assertFalse(layer_user.IsWindowVisible(widget.layer.handle))
                widget.edit()
                widget.options["qd"].set(False)
                widget.edit()
                self.assertEqual(list(widget.rows), ["qp"])
                self.assertEqual(ui.load_ui_settings(), {"widget_scores": ["qp"], "other": 1})
                monitor.update_idletasks()
                from types import SimpleNamespace
                width, height = widget.winfo_width(), widget.winfo_height()
                for edge in ("se", "w", "n"):
                    handle = next(h for h, direction in widget.handles.items() if direction == edge)
                    widget.start_drag(SimpleNamespace(widget=handle, x_root=0, y_root=0))
                    widget.drag(SimpleNamespace(x_root=width // 4, y_root=height // 4))
                    monitor.update_idletasks()
                    self.assertAlmostEqual(widget.winfo_width() / widget.winfo_height(),
                                           width / height, delta=0.02)
                    self.assertLessEqual(widget.bar.winfo_y() + widget.bar.winfo_height(),
                                         widget.winfo_height())
                    widget.stop_drag(None)
                    self.assertEqual(ui.load_ui_settings()["widget_scale"], widget.scale)
                widget.withdraw()
                guard = plugin.tray

                for event, window in ((0x202, widget), (0x205, monitor)):
                    if guard.icon:
                        ctypes.windll.user32.SendMessageW(ctypes.c_void_p(guard.hwnd), TrayIcon.MESSAGE, 1, event)
                    elif window is widget:
                        monitor.update()
                        self.assertEqual(guard.window.state(), "iconic")
                        guard.window.deiconify()
                        monitor.update()
                    else:
                        plugin.open_panel()
                    plugin.drain()
                    monitor.update()
                    self.assertTrue(window.winfo_viewable())
                self.assertEqual(widget.rows["qp"]["fg"], FG)

                from plugins.score_widget.legacy import PanelReader, user
                reader = PanelReader(monitor, ui.UI_FONT)
                hwnd = user.GetAncestor(monitor.winfo_id(), 2)
                for dark in (False, True):
                    monitor._set_theme(dark)
                    for _ in range(2):
                        monitor._toggle_family("qp")
                        monitor.update()
                        speed, count, scores = reader.snapshot(hwnd)
                        self.assertEqual(scores["qp"], [(6124, "")])
                        self.assertEqual((speed, count), ("2.3T/d", "0.100000T"))

                monitor.families = ["qd"]
                widget.refresh()
                self.assertFalse(widget.rows)
            finally:
                monitor._close()
