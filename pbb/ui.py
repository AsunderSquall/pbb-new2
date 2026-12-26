"""PBB 图形监控器：编排普通测号引擎并向用户呈现进度、速度与排行榜。

与 CLI（main.py）的关系：
  - 共用 main.py 的配置校验与任务组装（_validate_config、_build_task_config），
    共用 engine.py 的参数构建与输出解析；
  - 差别在于监控器编译并使用 pbb_ui_engine.exe（PBB_UI_ENGINE=1），只有它维护
    并上报 Top 5 排行榜。

排行榜的数据来源是引擎在 stderr 上发出的 UI_TOP 事件（见 src/engine.hpp），
**不是**读取结果文件，也不要求把 output_xp 打开。

界面与引擎之间的并发约定：工作线程只向 self.events 队列投递消息，
所有控件操作都在 Tk 主线程的 _drain_events() 里完成。
"""
import copy
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import autostart, build_settings, config_file, engine as engine_runner, paths, sequential
from ._build import _compile_engine, _binary_is_current, ensure_core
from .main import _build_task_config, _config_warnings, _resolve_result_file, _validate_config
from .threading_config import available_threads, resolve_threads


# 数据根：开发仓库里是仓库根，PyInstaller 冻结后是 _internal/。
# 字体、图标、build/ 都在它下面（config/ 走 build_settings.config_root）。
ROOT = str(paths.DATA_ROOT)
CONFIG_DIR = str(build_settings.config_root(ROOT))
# 应用设置（ui_settings.json、build_config.json）与测号配置分开放（见 build_settings 模块说明）。
SETTINGS_DIR = str(build_settings.settings_root(ROOT))
# 测号输出落在**包根的 out/**（见 paths.OUT_DIR）：发布包里就是 PBB/out/，
# 不再埋在 source/out 或 PBBMonitor/_internal/out。引擎会自己拼 "out/<结果文件>"，
# 所以交给引擎的工作目录是它的上一级（RESULT_ROOT）。
OUT_DIR = str(paths.OUT_DIR)
RESULT_ROOT = str(paths.PACKAGE_ROOT)
UI_FONT = "等距更纱黑体 SC"
# 字体与图标的绝对路径统一由 pbb/paths.py 给出，PyInstaller 打包后同样解析到 _internal/ 下。
UI_FONT_FILE = str(paths.FONT_FILE)
ICON_FILE = str(paths.ICON_FILE)
ICON_PNG_FILE = str(paths.ICON_PNG_FILE)
APP_USER_MODEL_ID = "pbb.name.search.monitor.v3"
FAMILIES = ("qp", "qd", "pp", "pd", "cqd", "cp", "fp", "wc", "fs", "pj")
# score_list 里允许出现的别名：rh（人海）等价于 fs。归一逻辑集中在 _normalize_score_list，
# 避免"编辑器的归一"和"排行榜的归一"各写一套而漂移。
_FAMILY_ALIASES = {"rh": "fs"}
ENUMERATION_MODES = {
    "顺序枚举": 1,
    "随机区间": 2,
    "随机逐位": 3,
    "随机区间并配对前后缀": 4,
}
PREFIX_ORDERS = {
    "打乱前缀": "random",
    "按顺序逐前缀": "sequential",
}
SCORE_MODES = {"全部评分后判断": "all", "任一达标即停止后续评分": "any"}
COLLECT_MODES = {"不收集特殊号": 0, "收集预设阈值特殊号": 1}
OUTPUT_SCORE_MODES = {"仅输出名字": 0, "输出名字和评分": 1}
# 结果文件名模式 (对应 output.result_file 的三种写法, 见 main._resolve_result_file):
#   "+" = 随机名 (result_<8位hex>.txt), "-" = 时间戳 (result_<YYYYMMDD_HHMMSS>.txt),
#   其他 = 自定义文件名。两个符号是跨语言契约 (CLI 的 -o 也用同一套), 不要改含义。
RESULT_FILE_MODES = {"随机名": "+", "时间戳": "-", "自定义": ""}
CHARSET_TYPES = {
    1: {
        "数字": 1,
        "小写英文字母": 2,
        "大写英文字母": 3,
        "自定义字符": 4,
        "自定义字符（兼容类型 5）": 5,
    },
    2: {"希腊小写": 1, "希腊大写": 2, "俄文小写": 3, "俄文大写": 4, "拉丁小写": 5, "拉丁大写": 6, "自定义字符": 7, "Unicode 区间": 8},
    3: {"全部基础汉字": 1, "常用汉字": 2, "平假名": 3, "片假名": 4, "盲文": 5, "扩展汉字": 6, "自定义字符": 7, "Unicode 区间": 8},
    4: {"扩展汉字": 1, "自定义字符": 2, "Unicode 区间": 3},
}
PROGRESS_RE = re.compile(
    r"tot=(\d+), \([^)]*\),time: ([0-9.]+)s, speed: ([0-9.]+)T/d,time left:([^\s]+)"
)
COUNT_RE = re.compile(r"count:([0-9.]+)T")
CURRENT_RE = re.compile(r"cur_speed:([0-9.]+)T/d")


def _blend_colors(base: str, tint: str, ratio: float) -> str:
    """把 ``tint`` 按比例混进 ``base``（两个 ``#rrggbb``），用于生成主题自适应的底色。

    配置选择器里给"默认配置"整行加高亮：浅色主题要变浅、深色主题要变暗，直接写死一种
    颜色在另一主题下要么看不见、要么刺眼，所以按当前主题的两个颜色算。
    """
    try:
        ratio = max(0.0, min(1.0, float(ratio)))
        left = [int(base[i:i + 2], 16) for i in (1, 3, 5)]
        right = [int(tint[i:i + 2], 16) for i in (1, 3, 5)]
    except (TypeError, ValueError):
        return base
    mixed = [round(a + (b - a) * ratio) for a, b in zip(left, right)]
    return "#" + "".join(f"{value:02x}" for value in mixed)


def blank_config() -> dict:
    """构造一份「空白但合法」的配置，供「编辑新配置」使用。

    来自 CONFIG_MAP 的字段直接用其默认值（那里是 config→engine 的唯一真源）；
    CONFIG_MAP 不覆盖的嵌套结构（character_set / enumeration.ranges / prefixes /
    suffixes）在这里补最小可用取值。目标不是"一份好配置"，而是**能通过
    _validate_config 并打开编辑器**，让用户从空白开始填。

    **评分阈值来自界面设置**：settings/ui_settings.json 的 ``collection`` 段就是
    "新配置的默认阈值"，初始值等于 config_football.toml 的 collection。用户想改默认
    阈值就改这个文件；缺这段时退回 CONFIG_MAP 的默认值。

    关键取舍：
      - 字符集默认用数字，自定义字符留空，示例由编辑器的灰字提示显示，避免误存为内容；
      - 前缀/后缀各留一个空前缀、空后缀（配置语义里 "+" 就是空串）；
      - team_name 必须非空，否则校验直接失败，所以给一个占位名提醒用户去改。
    """
    from .config_schema import CONFIG_MAP
    cfg: dict = {}
    for fd in CONFIG_MAP:
        if fd.default is None:
            continue                      # required 且无默认值的字段在下面手工给
        parts = fd.config_path.split(".")
        node = cfg
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = fd.default

    # 默认评分阈值：settings/ui_settings.json 的 collection 段（初始值 = 足球配置）。
    defaults = load_ui_settings().get("collection")
    if isinstance(defaults, dict):
        cfg.setdefault("collection", {}).update(
            {key: value for key, value in defaults.items() if isinstance(key, str)})
        cfg['collection'].pop('special_thresholds', None)
        if cfg['collection']['collect_mode'] == 2:
            cfg['collection']['collect_mode'] = 0

    # team_name 必须非空（校验会拒绝空值），给一个占位名提醒用户去改
    cfg["team_name"] = "请填写队伍名"
    cfg["character_set"] = {
        "single_char_length": 1,
        "types": [1],
        "custom_values": "",
        "unicode_ranges": [],
        "output_charset": 1,
    }
    cfg["enumeration"] = {
        "mode": 2,
        "variable_length": 6,
        "ranges": [{"start": 0, "end": -1}],
    }
    cfg["prefixes"] = [{"name": ""}]
    cfg["suffixes"] = [{"name": ""}]
    return cfg


def _normalize_score_list(raw) -> list[str]:
    """把 score_list 归一成有序的族名列表，处理别名、重复项和无效项。"""
    if isinstance(raw, (list, tuple)):
        raw = ",".join(str(item) for item in raw)
    result: list[str] = []
    for part in str(raw or "").split(","):
        name = part.strip().lower()
        name = _FAMILY_ALIASES.get(name, name)
        if name in FAMILIES and name not in result:
            result.append(name)
    return result


def load_config(path: str) -> dict:
    """默认读取 TOML，已有配置按扩展名读取。

    相对路径一律相对 CONFIG_DIR（由 build_settings.config_root 推出，见文件头），
    因此 UI 里选择的文件名可以只是一个裸文件名。实现在 ``pbb/config_file.py``，
    与命令行共用（那边不能 import 界面模块，否则会拉起 Tk）。
    """
    return config_file.load_config(path, CONFIG_DIR)


def save_config(path, cfg):
    """保存配置到指定文件，保留已有文件的格式。

    实现在 ``pbb/config_file.py``：TOML 用最小序列化器 + 自校验，三种格式都走
    「写 .tmp 再原子替换」，测号中途写 start 时同样安全。
    """
    return config_file.save_config(path, cfg)


# 界面自己的设置（与测号配置分开：它不是测号参数，也不该出现在配置选择器的表格里）。
# 和 build_config.json 一起放在 settings/ 下（见 build_settings 模块说明）。
# 现在只存「启动时默认加载哪个配置」，以后加界面偏好也放这里。
UI_SETTINGS_NAME = "ui_settings.json"


def ui_settings_path() -> str:
    """界面设置文件路径（settings/ 下，和 build_config.json 同一目录）。"""
    return os.path.join(SETTINGS_DIR, UI_SETTINGS_NAME)


def load_ui_settings() -> dict:
    """读取界面设置；文件缺失或损坏时返回空字典（不影响界面启动）。"""
    path = ui_settings_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = json.load(fh)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_ui_settings(values: dict) -> None:
    """原子写入界面设置（先 .tmp 再替换，避免半截文件让下次启动读不出来）。"""
    path = ui_settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as fh:
            json.dump(values, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def default_config_path() -> str:
    """与 CLI 共用启动配置，未找到可用文件时为新配置预填 TOML 路径。"""
    selected = build_settings.find_startup_config(CONFIG_DIR, load_ui_settings().get("default_config"))
    return str(selected or Path(CONFIG_DIR) / "config.toml")


def enable_windows_dpi_awareness() -> None:
    """声明本进程为 DPI 感知，避免窗口被 Windows 当位图拉伸而发虚。

    **不做会怎样**：``python.exe`` 与 PyInstaller 生成的 exe 都没有 DPI 感知声明，
    Windows 于是按 96 DPI 渲染整个窗口、再放大到实际显示器缩放比例。在 150% 缩放的
    2560x1600 屏上，Tk 看到的屏幕是 1707x1067（虚拟坐标）、11pt 文字的行高只有 20px，
    随后被整体拉伸 1.5 倍 —— 结果是整窗发虚，而且硬编码的 1100x820 只相当于
    733x547 逻辑像素，窗口显得又小又糊。

    声明之后：Tk 拿到真实坐标（2560x1600）、文字按真实 DPI 绘制（11pt 行高 30px），
    清晰度与物理尺寸都正确。相应地，窗口几何必须改用逻辑像素（见 ``_scaled_geometry``）。

    **必须在 import tkinter / 创建 Tk 根窗口之前调用**：Tk 初始化时会读取当前进程的
    DPI 感知状态并据此算出 ``tk scaling``，之后再改就晚了。
    `pbb/gui.py`（冻结入口）与 `main.py`（源码入口）都在导入 GUI 之前调它。

    调用顺序是实测出来的：``SetProcessDPIAware``（user32，始终可用）与
    ``SetProcessDpiAwareness(2)``（shcore）在本机都能生效；而
    ``SetProcessDpiAwarenessContext(-4)`` 会静默失败（屏宽仍为 1707 虚拟坐标），
    所以不把它当首选。DLL 加载时机也会影响结果，因此让 user32 那条先跑。
    """
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # 2 = PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        pass


# 量 DPI 需要一个已存在的 Tk 解释器（winfo_fpixels 是 interpreter 上的命令）。
# 这里复用一个隐藏的根窗口，避免为了量一次 DPI 而多起 Tk 实例。
_DPI_PROBE_ROOT = None


def _dpi_probe_root():
    """返回用于查询 DPI / 屏幕尺寸的隐藏 Tk 根窗口（按需创建并复用）。"""
    global _DPI_PROBE_ROOT
    if _DPI_PROBE_ROOT is None:
        _DPI_PROBE_ROOT = tk.Tk()
        _DPI_PROBE_ROOT.withdraw()
    return _DPI_PROBE_ROOT


def windows_dpi_scale() -> float:
    """返回系统 DPI 相对 96 的缩放系数（例如 150% → 1.5）。

    问 Tk（``winfo_fpixels('1i')`` 是 Tk 眼中的每英寸像素数）：它已经反映了本进程的
    DPI 感知状态与所在显示器。查询失败时兜底 1.0，让界面退化成旧行为而不是崩掉。
    非 Windows 上这个值在多数平台同样正确，所以不做平台分支。
    """
    try:
        pixels_per_inch = float(_dpi_probe_root().winfo_fpixels("1i"))
        if pixels_per_inch > 0:
            return pixels_per_inch / 96.0
    except Exception:
        pass
    return 1.0


def scaled_geometry(logical_width: int, logical_height: int,
                    max_fraction: tuple[float, float] = (0.96, 0.92)) -> str:
    """把逻辑像素尺寸换算成当前 DPI 下的物理像素 ``"WxH"``，并限制在屏幕内。

    ``logical_width/height`` 按 96 DPI 的设计尺寸书写（例如 1100x820）；在 150% 缩放下
    会得到 1650x1230。``max_fraction`` 是对屏幕宽/高的占用上限 —— 高分屏上物理像素会
    成比例变大，超出屏幕就等于窗口开不出来，所以必须夹一下（高度留更多余量给标题栏
    与任务栏）。
    """
    try:
        root = _dpi_probe_root()
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    except Exception:
        screen_w, screen_h = 1920, 1080
    scale = windows_dpi_scale()
    width = min(int(round(logical_width * scale)), int(screen_w * max_fraction[0]))
    height = min(int(round(logical_height * scale)), int(screen_h * max_fraction[1]))
    return f"{max(width, 640)}x{max(height, 480)}"


def _default_window_height(logical_height: int = 820) -> int:
    """主窗口/编辑器的默认**逻辑**高度：设计值 820，小屏按可用高度收窄。

    1366x768、100% 缩放时物理可用高度约 728（扣掉标题栏与任务栏）；``scaled_geometry``
    只夹到屏幕的 92%，剩下的部分仍可能让 Tk 把窗口底边压到屏幕外/任务栏下。这里先把
    可用的**逻辑**高度算出来，让窗口整体落在屏幕内（侧栏另有滚动区兜底）。
    """
    try:
        screen_h = _dpi_probe_root().winfo_screenheight()
        scale = max(1.0, windows_dpi_scale())
        available = int((screen_h * 0.92 - 60) / scale)
    except Exception:
        available = logical_height
    return max(560, min(logical_height, available))


def _scaled_min_size(logical_width: int, logical_height: int) -> tuple[int, int]:
    """把逻辑像素的最小尺寸换算成物理像素，供 ``minsize()`` 使用。

    与 ``scaled_geometry`` 不同，这里不保证能塞进屏幕：最小尺寸是"用户手动拖拽的下限"，
    把它夹到屏幕以内会让高分屏上的窗口能被拖到过小。只对高度留一点余量（标题栏 + 任务栏）。
    """
    try:
        screen_h = _dpi_probe_root().winfo_screenheight()
    except Exception:
        screen_h = 1080
    scale = windows_dpi_scale()
    width = int(round(logical_width * scale))
    height = min(int(round(logical_height * scale)), int(screen_h * 0.95))
    return max(width, 480), max(height, 360)


def pixels(logical: int) -> int:
    """把「96 DPI 下的逻辑像素」换算成当前 DPI 的物理像素，用于 Tk 的像素类参数。

    **为什么需要**：Tk 里 ``width=`` / ``height=`` 在不同控件上单位不同 ——
    Entry/Label/Text 等按**字符数**计（与 DPI 无关，不需要换算），
    而 Frame 的 ``width``、Label 的 ``wraplength``、Canvas 的 ``height`` 按**像素**计。
    这类像素参数如果写死，在 150% 缩放下就会偏小（例如侧栏 390 只相当于 260 逻辑像素），
    表现为布局被挤扁、文字换行位置莫名其妙。

    因此：控件尺寸写逻辑像素时一律经本函数换算，不要直接写物理像素。
    """
    return max(1, int(round(logical * windows_dpi_scale())))


def load_ui_font():
    """把随包字体注册到本进程，供 Tk 使用「等距更纱黑体 SC」而不必系统安装。

    AddFontResourceExW 的 0x10 = FR_PRIVATE：字体只对当前进程可见，不污染系统字体表。
    非 Windows 或字体缺失时静默返回，Tk 会回退到默认等宽字体。
    """
    if sys.platform != "win32" or not os.path.exists(UI_FONT_FILE):
        return
    import ctypes
    ctypes.windll.gdi32.AddFontResourceExW(UI_FONT_FILE, 0x10, None)


def configure_windows_identity():
    """声明 AppUserModelID，让任务栏把监控器与自己的图标、窗口归为同一应用。

    不设置时 Windows 会用 python.exe（源码运行）或宿主的 ID，导致任务栏图标错乱。
    """
    if sys.platform != "win32":
        return
    import ctypes
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)


def _top_level_hwnd(window) -> int:
    """返回承载窗口图标与任务栏按钮的**顶层** HWND。

    **为什么不能直接用 winfo_id()**：Tk 的 ``winfo_id()`` 返回的是 toplevel 内部的
    子窗口，而 Windows 的任务栏与标题栏读的是它外面那层 wrapper（``GetParent``）。
    实测：图标设在 ``winfo_id()`` 上时，wrapper 的 ``WM_GETICON`` 两个槽位仍是旧句柄，
    任务栏因此继续显示旧图标。所以必须一路向上取到没有父窗口的那一层。
    """
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = window.winfo_id()
    while True:
        parent = user32.GetParent(hwnd)
        if not parent:
            return hwnd
        hwnd = parent


def apply_windows_window_icon(window):
    """把随包 .ico 设到窗口的**顶层 HWND**，让标题栏与任务栏图标一致。

    Tk 的 ``iconphoto`` 不保证传到 Windows 任务栏，所以直接在 HWND 上设 WM_SETICON。
    两个槽位分别使用各自的标准尺寸，否则会被系统缩放而发糊：

      * ``ICON_SMALL`` —— 任务栏/标题栏小图标，尺寸取 ``SM_CXSMICON``（本机 24px）；
      * ``ICON_BIG``   —— Alt+Tab / 任务切换大图标，尺寸取 ``SM_CXICON``（本机 48px）。

    早期实现把 ``SM_CXICON``(48) 同时塞进两个槽位，小图标槽位被从 48 缩到 24，
    是"任务栏图标不对"的原因之一；另一个原因是设在了子窗口上（见 _top_level_hwnd）。

    句柄缓存在 ``window._native_icon_handles`` 上，避免被 GC 回收导致图标回落默认值。
    """
    if sys.platform != "win32" or not os.path.exists(ICON_FILE):
        return
    import ctypes
    image_icon = 1           # IMAGE_ICON
    load_from_file = 0x0010  # LR_LOADFROMFILE
    wm_seticon = 0x0080      # WM_SETICON
    user32 = ctypes.windll.user32

    small_size = user32.GetSystemMetrics(49)   # SM_CXSMICON
    large_size = user32.GetSystemMetrics(11)   # SM_CXICON
    small = user32.LoadImageW(None, ICON_FILE, image_icon, small_size, small_size, load_from_file)
    large = user32.LoadImageW(None, ICON_FILE, image_icon, large_size, large_size, load_from_file)

    target = _top_level_hwnd(window)
    if small:
        user32.SendMessageW(target, wm_seticon, 0, small)
    if large:
        user32.SendMessageW(target, wm_seticon, 1, large)

    # 类图标也要换：部分外壳（含任务栏缩略图）优先读类图标，只设 WM_SETICON 时
    # 仍可能显示旧图标。
    try:
        gdi32 = ctypes.windll.gdi32
        if large:
            gdi32.SetClassLongPtrW(target, -14, large)   # GCLP_HICON
        if small:
            gdi32.SetClassLongPtrW(target, -34, small)   # GCLP_HICONSM
    except Exception:
        pass

    window._native_icon_handles = (small, large, target)


class SimpleTextValue:
    """把 ``tk.Text`` 包成与 ``tk.StringVar`` 同形的取值对象（只有 ``get``/``set``）。

    为什么需要：编辑器里的字段统一按 ``editor_vars[key].get()`` 取值，
    这样 ``_editor_config()`` 不必区分"这个字段是 Entry 还是多行 Text"。
    ``tk.Text.get`` 必须带起止参数，直接塞进 editor_vars 就会在调用处炸掉，
    所以这里适配一层。
    """

    def __init__(self, widget):
        self.widget = widget

    def get(self) -> str:
        return self.widget.get("1.0", "end-1c")

    def set(self, value) -> None:
        self.widget.delete("1.0", "end")
        if value:
            self.widget.insert("1.0", str(value))


def _text_placeholder(widget, text, color):
    # 独立标签覆盖空文本框，提示永远不进入 Text 内容或撤销历史。
    hint = tk.Label(widget, text=text, fg=color, bg=widget.cget('bg'),
                    font=widget.cget('font'), justify='left', anchor='nw', cursor='xterm')

    def refresh(_event=None):
        if widget.edit_modified():
            widget.edit_modified(False)
        hint.configure(wraplength=max(1, widget.winfo_width() - 16))
        if widget.get('1.0', 'end-1c'):
            hint.place_forget()
        else:
            hint.place(x=7, y=5, relwidth=1, width=-14)

    widget.bind('<<Modified>>', refresh, add='+')
    widget.bind('<Configure>', refresh, add='+')
    hint.bind('<Button-1>', lambda _event: widget.focus_set())
    refresh()
    return hint


def _parse_charset_width(raw):
    if not re.fullmatch(r'[0-9]+', raw) or not 1 <= int(raw) <= 64:
        raise ValueError('单字符字节数必须为 1~64 的整数。')
    return int(raw)


def _parse_unicode_endpoint(token: str) -> int:
    prefix = token[:2].lower()
    if prefix == '0x':
        digits = token[2:]
        if re.fullmatch(r'(?:[0-9A-Fa-f]{2}){1,4}', digits):
            try:
                char = bytes.fromhex(digits).decode('utf-8')
                if len(char) == 1:
                    return ord(char)
            except UnicodeDecodeError:
                pass
        raise ValueError(f'{token} 须为一个字符的 UTF-8 字节，每字节写两位十六进制，如 0xF090BDB0。'
                         '填写码点时请用 U+，如 U+10F70。')

    try:
        codepoint = int(token[2:], 16) if prefix == 'u+' else int(token, 0)
    except ValueError:
        raise ValueError(f'{token!r} 无法识别，请用 U+10F70 或 0xF090BDB0。') from None
    if not 0 <= codepoint <= 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        raise ValueError(f'{token} 须为 U+0000 到 U+10FFFF 的有效码点（排除代理码点）。')
    return codepoint


def _valid_charset_width_input(raw):
    # 删除时允许暂时留空；保存时仍由 _parse_charset_width 拒绝空值。
    if not raw:
        return True
    try:
        _parse_charset_width(raw)
    except ValueError:
        return False
    return True


def _show_config_warnings(cfg, parent=None):
    messages = _config_warnings(cfg)
    if messages:
        messagebox.showwarning('配置提示', '\n\n'.join(messages), parent=parent)


# 单行输入里不该出现、而且肉眼完全看不见的字符。粘贴多行文本时 Tk 的 Entry 会把这些
# 字符原样塞进 StringVar（界面上看不出来），落盘后会破坏结果文件的行结构。
# 所以单行输入框一律"写入即清洗"：按回车或粘贴多行都直接丢掉换行。
_INVISIBLE_CHARS = ('\r', '\n', '\t', '\0')


def single_line_text(value):
    """去掉单行输入里不该出现的控制字符（换行/回车/制表符/NUL）。"""
    if not isinstance(value, str):
        return value
    for char in _INVISIBLE_CHARS:
        value = value.replace(char, '')
    return value


def sanitize_single_line(var) -> None:
    """给 StringVar 挂上"写入即清洗"：粘贴进来的换行不会留在框里。

    用 trace 而不是校验回调，是因为粘贴（<<Paste>>）不走 validatecommand；trace 在
    变量层面兜住所有写入路径（键入、粘贴、代码赋值）。
    """
    def clean(*_args):
        try:
            raw = var.get()
        except tk.TclError:
            return
        cleaned = single_line_text(raw)
        if cleaned != raw:
            var.set(cleaned)

    var.trace_add('write', clean)


def ask_continue_editing(parent, filename: str) -> bool:
    """保存成功后的确认框：两个按钮「继续编辑」「退出编辑」。

    为什么不用 messagebox：Tk 内置对话框的按钮文字是固定的（是/否、确定/取消），
    改不了标签；这里要的就是这两个按钮名，所以自己搭一个小模态窗。
    返回 True = 继续编辑，False = 退出编辑。关闭窗口或按 Esc 视为继续编辑，
    避免一次误触就把还没看过效果的编辑现场关掉。
    """
    dialog = tk.Toplevel(parent)
    dialog.title("已保存")
    dialog.resizable(False, False)
    try:
        dialog.transient(parent)
    except tk.TclError:
        pass
    try:
        if parent is not None:
            dialog.configure(bg=parent.cget("bg"))
    except tk.TclError:
        pass
    ttk.Label(dialog, text=f"已保存 {filename}",
              font=(UI_FONT, 12, "bold")).pack(anchor="w", padx=22, pady=(18, 4))
    ttk.Label(dialog, text="接下来要做什么？").pack(anchor="w", padx=22, pady=(0, 14))
    buttons = ttk.Frame(dialog)
    buttons.pack(fill="x", padx=22, pady=(0, 18))
    result = {"keep": True}

    def choose(keep: bool):
        result["keep"] = keep
        dialog.destroy()

    ttk.Button(buttons, text="继续编辑", command=lambda: choose(True)).pack(side="left")
    ttk.Button(buttons, text="退出编辑", command=lambda: choose(False)).pack(side="left", padx=(8, 0))
    dialog.protocol("WM_DELETE_WINDOW", lambda: choose(True))
    dialog.bind("<Escape>", lambda _event: choose(True))
    dialog.bind("<Return>", lambda _event: choose(True))
    # 居中到父窗口的偏上位置，避免弹到屏幕角上
    dialog.update_idletasks()
    try:
        left = parent.winfo_rootx() + max(0, (parent.winfo_width() - dialog.winfo_width()) // 2)
        top = parent.winfo_rooty() + max(0, (parent.winfo_height() - dialog.winfo_height()) // 3)
        dialog.geometry(f"+{left}+{top}")
    except tk.TclError:
        pass
    dialog.grab_set()
    try:
        dialog.focus_set()
        dialog.wait_window()
    finally:
        try:
            dialog.grab_release()
        except tk.TclError:
            pass
    return result["keep"]


class ConfigSelector(tk.Toplevel):
    """配置选择窗口：列出 config/ 下的配置文件，供选择、编辑、删除或新建。

    为什么做成窗口而不是文件对话框：用户日常在几个固定配置之间切换（足球/篮球/自用…），
    每次走系统文件对话框既慢又容易挑错目录。这里把 config/ 下的配置连同关键参数
    （前缀数、变量长度、字符宽度、字符集大小）一起摊开，一眼就能认出要哪个。

    表格用 ttk.Treeview：它自带行选择与滚动，比手工拼一堆 Label+Button 更省事，
    也不会随配置数量增长而变慢。操作按钮放在底部，作用于当前选中行。
    """

    COLUMNS = (
        ("name", "文件名", 320),
        ("prefixes", "前缀数量", 100),
        ("variable_length", "变量长度", 100),
        ("single_char_length", "单字符字节数", 130),
        ("charset_size", "字符集大小", 110),
        ("tested", "已测数量", 110),
        ("default", "默认", 70),
    )

    @staticmethod
    def _format_tested(value: float) -> str:
        """把「已测数量」格式化成 ``1.23T`` 这样带单位的值（3 位有效数字）。

        单位 T = 10^12 **写在单元格里**而不是列标题里 —— 一眼就能连单位读出来，
        不必来回对照表头。``%.3g`` 即"至多 3 位有效数字"（不补尾零）：
        1.0 -> "1T"、2.5 -> "2.5T"、1.234 -> "1.23T"、12.34 -> "12.3T"、
        123.4 -> "123T"、1234 -> "1.23e+03T"。
        注意别指望 ``%.3g`` 输出 "1.00" —— 1.0 只有 1 位有效数字。
        """
        try:
            number = float(value)
        except (TypeError, ValueError):
            return "-"
        if number == 0:
            return "0"
        return f"{number:.3g}T"

    def __init__(self, master: "Monitor"):
        super().__init__(master)
        self.monitor = master
        self.title("选择配置")
        self.configure(bg=master.colors["bg"])
        # 列宽合计已接近 900 逻辑像素（字体放大后还要更宽），窗口必须相应放大，
        # 否则右侧的「已测数量」列会被挤掉。高一点是为了多看几行配置。
        self.geometry(scaled_geometry(1000, 620))
        self.minsize(*_scaled_min_size(760, 420))
        self.transient(master)
        # 抓取输入让选择器成为模态：否则主窗口仍可点击，用户能再按一次「选择」
        # 叠出第二个选择器。注意**不要**在这里 lift/focus_force ——
        # 选择器里可以再打开配置编辑器，强行置顶会把编辑器压在下面、操作不了。
        # 主窗口的「选择」按钮另外会被禁用（见 Monitor._open_config_selector），双保险。
        self.after_idle(lambda: apply_windows_window_icon(self))
        self.after_idle(self._grab_input)
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        body = ttk.Frame(self, padding=(18, 16))
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="config/ 下的配置文件", font=(UI_FONT, 13, "bold")).pack(anchor="w", pady=(0, 8))

        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        # 表格字号放大：默认 ttk 字号偏小，配置名与参数不易扫读。
        # 同时抬高行高，否则放大的字会被行剪裁。
        table_style = ttk.Style(self)
        table_style.configure("Config.Treeview", font=(UI_FONT, 12), rowheight=pixels(30))
        table_style.configure("Config.Treeview.Heading", font=(UI_FONT, 12, "bold"))
        self.tree = ttk.Treeview(
            table, columns=[c[0] for c in self.COLUMNS], show="headings", selectmode="browse",
            style="Config.Treeview")
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            # 列宽也是像素，按 DPI 换算，否则高 DPI 下标题会被截断
            self.tree.column(key, width=pixels(width), anchor="w", stretch=(key == "name"))
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _e: self._select())

        # 底部操作按钮：作用于当前选中行
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(12, 0))
        ttk.Button(actions, text="选择", command=self._select).pack(side="left")
        ttk.Button(actions, text="编辑", command=self._edit).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="删除", command=self._delete).pack(side="left", padx=(6, 0))
        # 启动默认配置：写进 settings/ui_settings.json，下次打开 UI 直接加载它。
        ttk.Button(actions, text="设为启动默认", command=self._set_default).pack(side="left", padx=(18, 0))
        # 用户明确要求这两个也在本窗口内
        ttk.Button(actions, text="编辑新配置", command=self._new_config).pack(side="right")
        ttk.Button(actions, text="从文件导入", command=self._import_from_file).pack(side="right", padx=(0, 6))

        self.refresh()

    # ---- 数据 ----

    # 测号配置必备的顶层键（用于把 build 清单之类的"非测号配置"挡在选择范围外）
    _CONFIG_SECTIONS = ("character_set", "prefixes", "suffixes", "enumeration", "collection")

    @classmethod
    def is_search_config(cls, cfg) -> bool:
        """判断一份文件是不是「测号配置」。

        为什么需要：即使已经把应用设置挪到 settings/（build_config.json、
        ui_settings.json），用户仍可能把编译选项清单之类的东西放进 config/ —— 那是
        （version/options/source_hashes/machine/compiler/result）的**编译清单**，
        根本不是测号配置，却因为同样是 .json 而被列进选择框，白占一行还可能被误选。

        判据用**结构特征而不是文件名**：测号配置必然有 character_set / prefixes /
        suffixes / enumeration / collection 这几个 section，而编译清单一个都没有。
        这样以后清单改名或新增清单也能挡住，不必维护文件名黑名单。
        """
        if not isinstance(cfg, dict):
            return False
        if 'format' in cfg or 'character_sets' in cfg:
            return all(key in cfg for key in ('format', 'character_sets', 'enumeration', 'collection'))
        return all(key in cfg for key in cls._CONFIG_SECTIONS)

    def _config_files(self) -> list[str]:
        """config/ 下所有可读**测号配置**的完整路径（TOML 优先，组内按文件名排序）。

        解析失败或结构不像测号配置的一律跳过：前者无法使用，后者不是这个用途的文件。
        不再把它们列进表格 —— 列出来既占位置，又会在「选择」时报错。
        """
        names = []
        for name in os.listdir(CONFIG_DIR):
            path = os.path.join(CONFIG_DIR, name)
            if not os.path.isfile(path):
                continue
            if os.path.splitext(name)[1].lower() not in (".toml", ".json", ".yaml", ".yml"):
                continue
            try:
                if not self.is_search_config(load_config(path)):
                    continue
            except Exception:
                continue
            names.append(path)
        return sorted(names, key=lambda p: (Path(p).suffix.lower() != ".toml", Path(p).name.casefold()))

    def _current_path(self) -> str | None:
        """当前在表格里选中的配置文件路径（未选中返回 None）。"""
        selection = self.tree.selection()
        if not selection:
            return None
        name = self.tree.item(selection[0], "values")[0]
        return os.path.join(CONFIG_DIR, name)

    def refresh(self):
        """重新扫描 config/ 并重建表格，尽量保持原选中项。

        界面设置里记着的默认配置（`settings/ui_settings.json` 的 `default_config`）
        额外用 ★ 标记 + 整行高亮，一眼能认出"下次打开界面会加载哪一个"。
        """
        keep = None
        if self.tree.selection():
            keep = self.tree.item(self.tree.selection()[0], "values")[0]
        default_name = str(load_ui_settings().get("default_config") or "")
        colors = self.monitor.colors
        # 高亮用「底色向强调色混一点」：浅色主题是浅灰绿、深色主题是深绿，两种主题下
        # 都能跟普通行区分开，又不会和"选中行"（强调色底）混淆。
        self.tree.tag_configure("default_config",
                                background=_blend_colors(colors["field"], colors["accent"], 0.18),
                                foreground=colors["text"])
        self.tree.delete(*self.tree.get_children())
        for path in self._config_files():
            name = os.path.basename(path)
            is_default = bool(default_name) and os.path.basename(default_name) == name
            try:
                summary = self.monitor._config_summary(load_config(path))
                values = (name, summary["prefixes"], summary["variable_length"],
                          summary["single_char_length"], summary["charset_size"],
                          self._format_tested(summary["tested"]),
                          "★ 默认" if is_default else "")
            except Exception:
                # 读不出来的配置也要列出来（否则用户不知道它坏了），只把参数留空
                values = (name, "-", "-", "-", "-", "-", "★ 默认" if is_default else "")
            self.tree.insert("", "end", values=values,
                             tags=("default_config",) if is_default else ())
        if keep:
            for item in self.tree.get_children():
                if self.tree.item(item, "values")[0] == keep:
                    self.tree.selection_set(item)
                    break

    def _require_selection(self) -> str | None:
        path = self._current_path()
        if path is None:
            messagebox.showinfo("未选择配置", "请先在表格里选择一个配置文件。", parent=self)
        return path

    # ---- 操作 ----

    def _grab_input(self):
        """抓取输入，使本窗口成为模态（不置顶、不抢焦点）。"""
        try:
            self.grab_set()
        except Exception:
            pass

    def _release_grab(self):
        """临时释放抓取：本窗口内还要再开子窗口（配置编辑器）时用它让路。

        抓取是"独占输入"，被抓住时子窗口虽然能显示，键盘输入却会落到选择器上 ——
        表现就是"配置编辑框根本操作不了"。所以打开编辑器前先释放，关掉编辑器后再抓回来。
        """
        try:
            self.grab_release()
        except Exception:
            pass

    def _select(self):
        """选中当前高亮的配置作为主窗口当前配置，然后关闭本窗口。"""
        path = self._require_selection()
        if path is None:
            return
        try:
            cfg = load_config(path)
            _validate_config(cfg)
        except Exception as exc:
            messagebox.showerror("无法使用该配置", str(exc), parent=self)
            return
        self.monitor._set_config_path(path)
        self.monitor._sync_config_controls(cfg)
        self.monitor.status_var.set(f"已选择 {os.path.basename(path)}")
        self.destroy()

    def _open_editor_with_grab_handoff(self, path: str):
        """打开配置编辑器，并临时让出手部抓取（否则编辑器无法操作）。

        打开前释放 grab、编辑器关闭后重新抓取，使选择器在编辑器期间"退居二线"：
        编辑器可以正常输入，编辑完选择器恢复模态。
        """
        self._release_grab()
        # 每次开新编辑器都重置「已收尾」标记，否则第二次打开后不再收尾（见 _on_editor_closed）。
        self._closed_editor = None
        self.monitor._open_editor_for(path)
        if self.monitor.editor is not None:
            self.monitor.editor.bind("<Destroy>", self._on_editor_closed, add="+")

    def _edit(self):
        """在当前配置上打开编辑器；关闭编辑器后刷新表格（参数可能已变）。"""
        path = self._require_selection()
        if path is None:
            return
        self._open_editor_with_grab_handoff(path)

    def _on_editor_closed(self, event=None):
        """编辑器关闭后的收尾：把模态抓回选择器并刷新表格（**只做一次**）。

        `<Destroy>` 会沿 bindtags 冒泡到 Toplevel —— 编辑器里**每一个子控件**销毁都会
        触发一次本回调（实测 5 个子控件 → 5 次；编辑器有几百个控件）。旧代码每次都
        `after(50, grab)` + `after(50, refresh)`，于是关掉编辑器后要排几百次 `grab_set`
        和几百次整表重建（每次都要重新读取并解析 config/ 下所有配置、再算字符集大小），
        表现就是"卡死几秒 → 把期间的点击一次性重放"，偶发还会崩溃。
        这里只认编辑器顶层本身，且同一编辑器只处理一次。
        """
        editor = self.monitor.editor
        if event is not None and event.widget is not editor:
            return
        if editor is not None and getattr(self, "_closed_editor", None) is editor:
            return
        self._closed_editor = editor
        self.after(50, self._reopen_grab_and_refresh)

    def _reopen_grab_and_refresh(self):
        """编辑器关闭后的延迟收尾：选择器可能已一并关闭，先确认它还在。"""
        if not self.winfo_exists():
            return
        self._grab_input()
        self.refresh()

    def _set_default(self):
        """把选中配置记成「启动时默认加载」，写入 settings/ui_settings.json。

        存文件名而不是绝对路径：配置目录随发布包搬家后仍然有效（见 default_config_path）。
        """
        path = self._require_selection()
        if path is None:
            return
        name = os.path.basename(path)
        settings = load_ui_settings()
        settings["default_config"] = name
        try:
            save_ui_settings(settings)
        except OSError as exc:
            messagebox.showerror("无法保存界面设置", str(exc), parent=self)
            return
        self.monitor.status_var.set(f"启动默认配置：{name}")
        messagebox.showinfo("已设为启动默认",
                            f"以后打开界面会默认加载「{name}」。\n\n"
                            f"设置在 config/{UI_SETTINGS_NAME} 里，可以手工改回。", parent=self)

    def _delete(self):
        """删除当前配置（需确认）。"""
        path = self._require_selection()
        if path is None:
            return
        name = os.path.basename(path)
        if not messagebox.askyesno("确认删除", f"确定删除配置「{name}」吗？\n此操作不可撤销。", parent=self):
            return
        try:
            os.remove(path)
        except OSError as exc:
            messagebox.showerror("无法删除", str(exc), parent=self)
            return
        # 删掉的正好是主窗口当前配置时，回退到一个仍存在的配置，避免主窗口指向不存在的文件
        if os.path.abspath(self.monitor._config_path()) == os.path.abspath(path):
            remaining = self._config_files()
            self.monitor._set_config_path(remaining[0] if remaining else "")
            if remaining:
                try:
                    self.monitor._sync_config_controls(load_config(remaining[0]))
                except Exception as exc:
                    self.monitor._set_config_path("")
                    messagebox.showwarning("请重新选择配置", str(exc), parent=self)
        self.monitor.status_var.set(f"已删除 {name}")
        self.refresh()

    def _import_from_file(self):
        """从磁盘任意位置导入一个配置文件到 config/。

        导入后把编辑器打开在它上面，用户可以立刻改参数；保存即写入 config/。
        导入旧格式和无扩展名文件时转为 TOML，重名时自动加序号，避免覆盖已有配置。
        """
        source = filedialog.askopenfilename(
            parent=self, title="选择要导入的配置文件",
            filetypes=[("TOML 配置（推荐）", "*.toml"), ("所有配置", "*.toml *.json *.yaml *.yml"), ("全部文件", "*.*")])
        if not source:
            return
        name = os.path.basename(source)
        stem, suffix = os.path.splitext(name)
        if suffix.lower() in ("", ".yaml", ".yml"):
            name = stem + ".toml"
        try:
            cfg = load_config(source)          # 先校验能读，再决定落盘位置
            _validate_config(cfg)
        except Exception as exc:
            messagebox.showerror("无法导入配置", str(exc), parent=self)
            return
        target = os.path.join(CONFIG_DIR, name)
        if os.path.exists(target) and os.path.abspath(target) != os.path.abspath(source):
            stem, ext = os.path.splitext(name)
            index = 2
            while os.path.exists(os.path.join(CONFIG_DIR, f"{stem}_{index}{ext}")):
                index += 1
            target = os.path.join(CONFIG_DIR, f"{stem}_{index}{ext}")
        # 导入只载入编辑器草稿，不直接写入 config/；用户点击保存时才落盘。
        self.monitor._pending_editor_cfg = cfg
        self.monitor.status_var.set(f"已载入 {os.path.basename(target)}（未保存）")
        self._open_editor_with_grab_handoff(target)

    def _new_config(self):
        """打开一个**空白**的配置编辑页；点「保存」后才写入 config/ 并出现在表格里。

        与旧行为的区别：以前是「先复制一份现有配置落盘，再打开编辑器」，于是表格里会立刻
        多出一行 —— 用户还没开始编辑就已经产生了文件，取消编辑还会留下垃圾。
        现在只在内存里准备一份空白配置交给编辑器，**不落盘**；文件名也预先填好一个
        不重名的建议值，用户改完点保存即可。
        """
        cfg = blank_config()
        stem = "新配置"
        target = os.path.join(CONFIG_DIR, f"{stem}.toml")
        index = 2
        while os.path.exists(target):
            target = os.path.join(CONFIG_DIR, f"{stem}_{index}.toml")
            index += 1
        self.monitor._pending_editor_cfg = cfg
        # 编辑器保留建议文件名；保存后 _on_editor_closed 会刷新表格（那时才新增一行）
        self._open_editor_with_grab_handoff(target)


class Monitor(tk.Tk):
    """监控器主窗口：负责界面、任务启停、进度解析与排行榜展示。

    运行状态机（self.running / self.stop_requested）：
      未运行 → _start() 校验并锁定参数 → 后台线程 _launch() 编译+启动引擎
      → 引擎 stderr 逐行进入 self.events → 主线程 _drain_events() 消费
      → 正常结束或 _stop() 请求停止 → _set_finished() 解锁界面。

    跨线程规则：只有主线程可以碰控件；工作线程一律通过 self.events 队列通信。
    """

    def __init__(self):
        """建立窗口、加载图标与字体，并初始化运行期状态字段。

        状态字段的含义（后面多处依赖）：
          running            是否处于一次运行中（拦截重复启动、决定控件可用性）
          stop_requested     用户已请求停止，工作线程在若干检查点据此提前收尾
          rebuild_requested  本次启动前是否强制重编 UI 引擎
          runtime_thread_limit / runtime_active_threads
                             本次启动的线程上限，以及当前实际生效的线程数
                             （后者可在运行中通过 out/.threads 调整，见 _apply_runtime_threads）
          boards / boards_dirty / last_board_refresh
                             排行榜数据、是否需要重绘、以及限流用的时间戳
        """
        load_ui_font()
        configure_windows_identity()
        super().__init__()
        self.title("PBB 测号监控")
        self._icon_image = None
        if os.path.exists(ICON_FILE):
            self.iconbitmap(ICON_FILE)
        if os.path.exists(ICON_PNG_FILE):
            self._icon_image = tk.PhotoImage(file=ICON_PNG_FILE)
            self.iconphoto(True, self._icon_image)
        self.after_idle(lambda: apply_windows_window_icon(self))
        # 尺寸按"96 DPI 下的逻辑像素"书写，由 scaled_geometry 换算到当前 DPI 的物理像素。
        # 直接写死物理像素在 150% 缩放下会显得很小（1100 物理像素只相当于 733 逻辑像素）。
        # 高度还要按屏幕夹一下：1366x768 / 100% 时 Tk 会把 820 高的窗口底边推到屏幕外，
        # 连标题栏都可能看不到（实测反馈）。夹到"屏幕高度 - 留白"后窗口整体可见。
        self.geometry(scaled_geometry(1100, _default_window_height()))
        self.minsize(*_scaled_min_size(880, 560))
        self.events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.proc: subprocess.Popen | None = None
        self.engine_bin: str | None = None
        self.pbb_core_initialized = False
        self.running = False
        self.stop_requested = False
        self.dark_mode = False
        self.colors = {"bg": "#f7f7f7", "panel": "#ffffff", "field": "#ffffff", "text": "#171717", "accent": "#171717"}
        self._theme_checkbuttons: list[tk.Checkbutton] = []
        # 滚轮绑定去重表: canvas id -> 已绑定的控件 id 集合（见 _bind_wheel 的幂等说明）
        self._wheel_bound: dict[str, set[str]] = {}
        # canvas -> 它的滚动条（见 _setup_scrollbar / _sync_scrollbar）
        self._scrollbars: dict[str, tk.Scrollbar] = {}
        # 行容器 -> 承载它的 canvas（见 _canvas_of）
        self._scroll_canvases: dict[str, tk.Canvas] = {}
        self._editor_canvases: list[tk.Canvas] = []
        self.families: list[str] = list(FAMILIES)
        self.boards: dict[str, list[tuple[int, str]]] = {}
        self.score_views: dict[str, tk.Widget] = {}
        self.expanded_families: set[str] = set()
        self.boards_dirty = False
        self.last_board_refresh = 0.0
        self.stats = {"realtime": "--", "overall": "--", "elapsed": "--", "count": "0", "found": "0", "left": "--"}
        self.stat_vars = {key: tk.StringVar(value=value) for key, value in self.stats.items()}
        # 启动配置：settings/ui_settings.json 的 default_config 优先（见 default_config_path）。
        default_config = default_config_path()
        # config_var 保存**完整路径**（内部使用）；config_name_var 是界面上那一格，
        # 只显示文件名。两者通过 _config_path() 保持一致。
        self.config_var = tk.StringVar(value=default_config)
        self.config_name_var = tk.StringVar(value=os.path.basename(default_config))
        self.threads_var = tk.StringVar(value=str(available_threads()))
        self.runtime_threads_var = tk.StringVar(value=self.threads_var.get())
        self.runtime_thread_limit = 0
        self.runtime_active_threads = 0
        self.range_var = tk.StringVar(value="-1")
        # 结果文件：模式（随机名/时间戳/自定义）+ 自定义名。
        # 用两个变量而不是一个裸输入框，避免用户直接填 "+"/"-" 时被当成字面文件名。
        self.result_mode_var = tk.StringVar(value="时间戳")
        self.result_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="准备就绪")
        self.editor: tk.Toplevel | None = None
        self.editor_cfg: dict | None = None
        self.editor_vars: dict[str, tk.Variable] = {}
        self.rebuild_requested = False
        self.resume_var = tk.BooleanVar(value=False)
        self.rebuild_var = tk.BooleanVar(value=False)
        # 「自动更新 start」默认勾选：每次测号结束时把配置里的 start 推进本次已跑的候选数。
        self.auto_start_var = tk.BooleanVar(value=True)
        # 本次运行用于回写 start 的账
        self._run_origin: dict | None = None
        # 本次**实际起步**位置：未续测=配置 start，续测=续测后的 start。
        # 回写时以它为基准（见 _advance_config_start），否则续测过的会话会漏记一段。
        self._run_effective_start: int = 0
        # 「编辑新配置」预置的空白配置：非 None 时编辑器用它而不是读文件
        self._pending_editor_cfg: dict | None = None
        # 模态窗口句柄先建好：_apply_theme / _open_config_selector 可能在编辑器或
        # 选择器还没创建时就要读它们（见 _apply_theme 的 getattr 兜底说明）。
        self.editor: tk.Toplevel | None = None
        self._config_selector: ConfigSelector | None = None
        self._run_processed: int = 0
        self._run_config_path: str | None = None
        self._run_start_updated = False
        # 关闭状态与 after 记账表必须在 _build_layout() 之前初始化：
        # 布局构建过程里就会调用 _schedule_after（例如排行榜的换行绑定）。
        self._closing = False
        self._after_ids: set[str] = set()
        self.desktop_widget = None
        self._build_layout()
        self._apply_theme()
        self._schedule_after(150, self._drain_events)
        self.protocol("WM_DELETE_WINDOW", self._close)
        from .session_guard import SessionGuard
        try:
            self._session_guard = SessionGuard(self, self._save_session_progress)
        except OSError as exc:
            self._session_guard = None
            self.status_var.set(f'关机通知保护不可用，定期保存仍可用：{exc}')
        self._next_progress_save = time.monotonic() + 30

    def _show_widget(self):
        """挂件直接共享本次会话的统计与榜单，不依赖 Top 1 / Top 5 的排版。"""
        if self.desktop_widget is None:
            from plugins.score_widget.native import NativeWidget

            def save_selection(keys):
                settings = load_ui_settings()
                settings["widget_scores"] = keys
                save_ui_settings(settings)

            selected = load_ui_settings().get("widget_scores")
            self.desktop_widget = NativeWidget(
                self, UI_FONT, FAMILIES, selected if isinstance(selected, list) else FAMILIES,
                save_selection, ICON_FILE, f"PBB Score Widget | {paths.PACKAGE_ROOT}")
        self.desktop_widget.widget.show()

    def _build_layout(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TButton", font=(UI_FONT, 10), padding=(10, 6))

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        # 侧栏宽度按逻辑像素给出后再换算：Frame 的 width 是物理像素，写死会在高 DPI 下发窄
        # （150% 下 390 只相当于 260 逻辑像素，多出来的宽度全被右栏吃掉）。
        sidebar = ttk.Frame(body, width=pixels(390))
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        right = ttk.Frame(body, padding=(14, 12, 18, 12))
        right.pack(side="left", fill="both", expand=True)

        header = ttk.Frame(sidebar, style="Header.TFrame", padding=(22, 24))
        header.pack(fill="x")
        ttk.Label(header, text="PBB 测号监控", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 24)
        )
        stat_spec = (("实时速度", "realtime"), ("总体速度", "overall"), ("总时间", "elapsed"),
                     ("总测号量", "count"), ("已找到", "found"), ("剩余时间", "left"))
        for index, (label, key) in enumerate(stat_spec):
            block = ttk.Frame(header, style="Header.TFrame")
            block.grid(row=index // 2 + 1, column=index % 2, sticky="ew", padx=(0, 18), pady=4)
            ttk.Label(block, text=label, style="Header.TLabel").pack(anchor="w")
            ttk.Label(block, textvariable=self.stat_vars[key], style="StatValue.TLabel").pack(anchor="w")
        header.columnconfigure(0, weight=1)
        header.columnconfigure(1, weight=1)

        theme_bar = ttk.Frame(sidebar, padding=(22, 14, 22, 0))
        theme_bar.pack(fill="x")
        ttk.Label(theme_bar, text="显示模式").pack(side="left")
        ttk.Button(theme_bar, text="亮色", command=lambda: self._set_theme(False)).pack(side="right")
        ttk.Button(theme_bar, text="暗色", command=lambda: self._set_theme(True)).pack(side="right", padx=(0, 6))

        # ── 底部启动区：固定在侧栏底部，任何窗口高度下都看得见 ──
        # 1366x768 / 100% 缩放时，窗口可用高度只有 ~700 逻辑像素；旧布局把「开始」按钮
        # 放在侧栏最底部、侧栏又不可滚动，按钮直接被挤出屏幕（截图反馈）。现在启动区
        # 用 side="bottom" 先占位，中段控件放进可滚动区域。
        launch_bar = ttk.Frame(sidebar, style="Header.TFrame", padding=(22, 8, 22, 12))
        launch_bar.pack(side="bottom", fill="x")
        launch_options = ttk.Frame(launch_bar, style="Header.TFrame")
        launch_options.pack(fill="x")
        launch_options.columnconfigure(0, weight=1)
        launch_options.columnconfigure(1, weight=1)
        # 三个复选框不再挤在一行：挤在一起时「自动更新 start」会被侧栏右边缘截断。
        self.resume_checkbutton = self._checkbutton(launch_options, "读入文件并续测", self.resume_var)
        self.resume_checkbutton.grid(row=0, column=0, sticky="w")
        self.rebuild_checkbutton = self._checkbutton(launch_options, "Rebuild 引擎", self.rebuild_var)
        self.rebuild_checkbutton.grid(row=0, column=1, sticky="w", padx=(12, 0))
        # 结束时把配置里的 start 往前推（默认勾选）—— 这样下次不需要续测也能接着算。
        self.auto_start_checkbutton = self._checkbutton(
            launch_options, "自动更新 start", self.auto_start_var)
        self.auto_start_checkbutton.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        launch_buttons = ttk.Frame(launch_bar, style="Header.TFrame")
        launch_buttons.pack(fill="x", pady=(8, 0))
        self.start_button = ttk.Button(launch_buttons, text="开始", command=self._start)
        self.start_button.pack(side="left", fill="x", expand=True)
        self.stop_button = ttk.Button(launch_buttons, text="停止", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", fill="x", expand=True, padx=(6, 0))
        ttk.Button(launch_buttons, text="编辑配置", command=self._open_editor).pack(
            side="left", fill="x", expand=True, padx=(6, 0))

        # ── 中段：配置/线程/预计总量/结果文件，装不下时可滚动 ──
        scroll_host = ttk.Frame(sidebar)
        scroll_host.pack(side="top", fill="both", expand=True)
        sidebar_canvas = tk.Canvas(scroll_host, highlightthickness=0, borderwidth=0,
                                   bg=self.colors["bg"])
        sidebar_scrollbar = ttk.Scrollbar(scroll_host, orient="vertical", command=sidebar_canvas.yview)
        sidebar_canvas.configure(yscrollcommand=sidebar_scrollbar.set)
        sidebar_canvas.pack(side="left", fill="both", expand=True)
        sidebar_scrollbar.pack(side="right", fill="y")
        controls = ttk.Frame(sidebar_canvas, padding=(22, 6, 22, 10))
        controls_window = sidebar_canvas.create_window((0, 0), window=controls, anchor="nw")
        controls.bind("<Configure>", lambda _event: (
            sidebar_canvas.configure(scrollregion=sidebar_canvas.bbox("all")),
            self._sync_scrollbar(sidebar_canvas)))
        sidebar_canvas.bind("<Configure>",
                            lambda event: sidebar_canvas.itemconfigure(controls_window, width=event.width))
        self._scrollbars[str(sidebar_canvas)] = sidebar_scrollbar
        self._setup_scrollbar(sidebar_canvas, sidebar_scrollbar)
        self._bind_wheel(sidebar_canvas, controls)
        self.sidebar_canvas = sidebar_canvas
        ttk.Label(controls, text="配置文件").grid(row=0, column=0, sticky="w")
        # 输入框里只放**文件名**（不含目录），目录固定为 config/（见 build_settings.config_root）。
        # 点右侧「选择」会打开配置选择器（表格列出 config/ 下的全部配置）。
        ttk.Entry(controls, textvariable=self.config_name_var).grid(row=1, column=0, sticky="ew", pady=(4, 6))
        self.config_select_button = ttk.Button(controls, text="选择", command=self._open_config_selector)
        self.config_select_button.grid(row=1, column=1, padx=(6, 0))
        ttk.Label(controls, text="启动线程").grid(row=2, column=0, sticky="w", pady=(8, 2))
        self.start_threads_spinbox = ttk.Spinbox(
            controls, from_=1, to=256, textvariable=self.threads_var, width=8,
        )
        self.start_threads_spinbox.grid(row=3, column=0, sticky="w")
        ttk.Label(controls, text="活跃线程").grid(row=4, column=0, sticky="w", pady=(10, 2))
        # 下限是 0：0 表示暂停计算（引擎侧把它当作"所有 worker 都睡"），
        # 不是"非法值"。负数由 Spinbox 与 _apply_runtime_threads 双重拦下。
        self.runtime_threads_spinbox = ttk.Spinbox(
            controls, from_=0, to=0, textvariable=self.runtime_threads_var,
            width=8, command=self._apply_runtime_threads, state="disabled",
        )
        self.runtime_threads_spinbox.grid(row=5, column=0, sticky="w")
        self.runtime_threads_spinbox.bind("<Return>", self._apply_runtime_threads)
        self.runtime_threads_spinbox.bind("<FocusOut>", self._apply_runtime_threads)
        # 手动输入数字后需要回车才生效，而界面没有任何提示；这里补一个显式的应用按钮，
        # 并在下面加一行小字说明取值含义与生效方式（避免"为什么打了数字没反应"）。
        self.apply_threads_button = ttk.Button(
            controls, text="应用", command=self._apply_runtime_threads, state="disabled",
        )
        self.apply_threads_button.grid(row=5, column=1, sticky="ew", padx=(6, 0))
        ttk.Label(controls, text="0 = 暂停计算；回车或点“应用”生效",
                  font=(UI_FONT, 9)).grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Label(controls, text="预计总量").grid(row=7, column=0, sticky="w", pady=(10, 2))
        ttk.Entry(controls, textvariable=self.range_var).grid(row=8, column=0, columnspan=2, sticky="ew")
        ttk.Label(controls, text="结果文件").grid(row=9, column=0, sticky="w", pady=(10, 2))
        self._build_main_result_file(controls)
        controls.columnconfigure(0, weight=1)

        # 提示文字：wraplength 是像素，写死会带来两个问题 ——
        #   1. 高 DPI 下过窄，文字比可用宽度更早断行；
        #   2. 窗口拉宽后仍按旧宽度断行，右边留一大片空白。
        # 改用"跟随父容器宽度"的绑定（见 _wrap_label）。
        #
        # 同时**不再在正文里写 '\n' 硬换行**：硬换行会让断行点固定在句子中间，
        # 与容器实际宽度无关，看起来就是"换行位置莫名其妙"。现在交给 wraplength
        # 按容器宽度自然断行。
        ttk.Label(
            right, text="重要启动选项：读入文件并续测 / Rebuild 引擎 / 自动更新 start", style="LaunchNotice.TLabel",
        ).pack(anchor="w", pady=(0, 4))
        self._wrap_label(ttk.Label(
            right,
            text=("接着上次进度测号请勾选 Resume。推荐暂停测号后运行外层 tune_full.bat"
                  "（推荐 20 分钟），自动选择本机优化。测试完成后仍须勾选 Rebuild 引擎"
                  "重建一次；重建前实际引擎尚未应用测试选择。"),
            style="LaunchNotice.TLabel", justify="left",
        )).pack(anchor="w", fill="x", pady=(0, 12))
        score_header = ttk.Frame(right)
        score_header.pack(fill="x", pady=(0, 6))
        ttk.Label(score_header, text="评分排行榜", font=(UI_FONT, 14, "bold")).pack(side="left")
        ttk.Button(score_header, text="桌面挂件", command=self._show_widget).pack(side="left", padx=8)
        ttk.Button(score_header, text="全部收起为 Top 1", command=self._collapse_top5).pack(side="right")
        ttk.Button(score_header, text="全部展开 Top 5", command=self._expand_top5).pack(side="right", padx=(0, 6))
        score_view = ttk.Frame(right)
        score_view.pack(fill="both", expand=True)
        self.score_canvas = tk.Canvas(score_view, highlightthickness=0)
        score_scrollbar = ttk.Scrollbar(score_view, orient="vertical", command=self.score_canvas.yview)
        self.score_canvas.pack(side="left", fill="both", expand=True)
        score_scrollbar.pack(side="right", fill="y")
        # 内容不足一屏时自动隐藏滚动条（见 _setup_scrollbar）
        self._scrollbars[str(self.score_canvas)] = score_scrollbar
        self._setup_scrollbar(self.score_canvas, score_scrollbar)
        self.score_area = ttk.Frame(self.score_canvas)
        self.score_window = self.score_canvas.create_window((0, 0), window=self.score_area, anchor="nw")
        self.score_area.bind("<Configure>", self._sync_score_scroll)
        self.score_canvas.bind("<Configure>", self._resize_score_area)
        # 排行榜也要支持滚轮。原来这里没有任何滚轮绑定，只能拖滚动条。
        self._bind_wheel(self.score_canvas, self.score_area)
        self._render_score_boxes(self.families)

        footer = ttk.Frame(sidebar, padding=(22, 8))
        footer.pack(side="bottom", fill="x")
        ttk.Separator(footer).pack(fill="x", pady=(0, 8))
        ttk.Label(footer, textvariable=self.status_var).pack(anchor="w")

    def _set_theme(self, dark_mode: bool):
        self.dark_mode = dark_mode
        self._apply_theme()

    def _apply_theme(self):
        if self.dark_mode:
            colors = {"bg": "#101510", "panel": "#161d16", "field": "#0d120d", "text": "#eaf3ea", "accent": "#74d88d"}
        else:
            colors = {"bg": "#f7f7f7", "panel": "#ffffff", "field": "#ffffff", "text": "#171717", "accent": "#171717"}
        style = ttk.Style(self)
        self.colors = colors
        self.configure(bg=colors["bg"])
        style.configure("TFrame", background=colors["bg"])
        style.configure("Header.TFrame", background=colors["bg"])
        style.configure("TLabel", background=colors["bg"], foreground=colors["text"], font=(UI_FONT, 11))
        style.configure("Header.TLabel", background=colors["bg"], foreground=colors["text"], font=(UI_FONT, 11))
        style.configure("Title.TLabel", background=colors["bg"], foreground=colors["text"], font=(UI_FONT, 22, "bold"))
        style.configure("StatValue.TLabel", background=colors["bg"], foreground=colors["accent"], font=(UI_FONT, 15, "bold"))
        style.configure("Score.TLabel", background=colors["bg"], foreground=colors["text"], font=(UI_FONT, 11))
        launch_red = "#ff8585" if self.dark_mode else "#b91c1c"
        style.configure("LaunchNotice.TLabel", background=colors["bg"], foreground=launch_red,
                        font=(UI_FONT, 12, "bold"))
        style.configure("TButton", background=colors["panel"], foreground=colors["text"], font=(UI_FONT, 11))
        style.configure("ScoreAction.TButton", font=(UI_FONT, 10), padding=(5, 2))
        style.map("TButton", background=[("active", colors["field"])], foreground=[("disabled", "#808080")])
        style.configure("TEntry", fieldbackground=colors["field"], foreground=colors["text"], insertcolor=colors["text"], font=(UI_FONT, 11))
        style.configure("TSpinbox", fieldbackground=colors["field"], foreground=colors["text"], insertcolor=colors["text"], font=(UI_FONT, 11))
        style.configure("TCombobox", fieldbackground=colors["field"], background=colors["panel"], foreground=colors["text"], font=(UI_FONT, 11))
        style.map("TCombobox", fieldbackground=[("readonly", colors["field"])], foreground=[("readonly", colors["text"])])
        # ttk.Treeview 不跟随 TFrame/TLabel：clam 主题下它固定用白底，深色模式里配置
        # 选择器的表格会白得刺眼。表格、表头、选中行都要单独上色。
        for name in ("Treeview", "Config.Treeview"):
            style.configure(name, background=colors["field"], fieldbackground=colors["field"],
                            foreground=colors["text"], font=(UI_FONT, 11))
            style.map(name,
                      background=[("selected", colors["accent"])],
                      foreground=[("selected", colors["bg"])])
            style.configure(name + ".Heading", background=colors["panel"],
                            foreground=colors["text"], font=(UI_FONT, 12, "bold"))
            style.map(name + ".Heading", background=[("active", colors["field"])])
        # 已经打开的模态窗口（选择器 / 编辑器）也要跟着换底色：ttk 子控件走样式，
        # 但 Toplevel 自己的背景要显式设置。两者在首次 _apply_theme 时可能还不存在，
        # 所以用 getattr 兜底（曾经这里用 self.editor 直接取，__init__ 阶段就抛
        # AttributeError，导致上一个 Tk 根泄漏、后续窗口 iconphoto 全部失败）。
        for window in (getattr(self, "_config_selector", None), getattr(self, "editor", None)):
            if window is not None and window.winfo_exists():
                window.configure(bg=colors["bg"])
        self.score_canvas.configure(bg=colors["bg"])
        # 侧栏中段的滚动区也用同一底色，否则切换主题后那块会留着旧主题的颜色。
        sidebar_canvas = getattr(self, "sidebar_canvas", None)
        if sidebar_canvas is not None and sidebar_canvas.winfo_exists():
            sidebar_canvas.configure(bg=colors["bg"])
        for canvas in getattr(self, "_editor_canvases", []):
            if canvas.winfo_exists():
                canvas.configure(bg=colors["panel"])
        for checkbox in self._theme_checkbuttons:
            if checkbox.winfo_exists():
                checkbox.configure(
                    background=colors["bg"], foreground=colors["text"],
                    activebackground=colors["bg"], activeforeground=colors["text"],
                    selectcolor=colors["field"], font=(UI_FONT, 11),
                )
        # 三个「启动选项」复选框统一样式：红色 + 粗体，与右上角的启用提示同一格式。
        # 新增复选框时必须一并加入这里，否则会退化成黑色常规体（曾经漏掉「自动更新 start」）。
        for checkbox in (self.resume_checkbutton, self.rebuild_checkbutton,
                         self.auto_start_checkbutton):
            checkbox.configure(foreground=launch_red, activeforeground=launch_red,
                               disabledforeground=launch_red, font=(UI_FONT, 11, "bold"))
        for family, view in self.score_views.items():
            if isinstance(view, tk.Text):
                background = colors["field"] if family in self.expanded_families else colors["bg"]
                view.configure(bg=background, fg=colors["text"], font=(UI_FONT, 11))

    def _build_main_result_file(self, controls):
        """主窗口「结果文件」行：模式下拉框 + （仅自定义时可见的）文件名输入框。

        与编辑器输出页共用同一套语义（见 RESULT_FILE_MODES 与 main._resolve_result_file）。
        初始为「时间戳」，与历史行为一致（以前默认填 ui_<时间戳>.txt）。
        """
        holder = ttk.Frame(controls)
        holder.grid(row=10, column=0, columnspan=2, sticky="ew")
        holder.columnconfigure(0, weight=1)
        holder.columnconfigure(1, weight=1)

        self.result_mode_box = ttk.Combobox(
            holder, textvariable=self.result_mode_var, values=tuple(RESULT_FILE_MODES),
            state="readonly", width=8)
        self.result_mode_box.grid(row=0, column=0, sticky="ew")
        self.result_name_entry = ttk.Entry(holder, textvariable=self.result_var)
        self.result_name_entry.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        def sync_mode(*_args):
            """只有「自定义」显示输入框；其余模式隐藏（不覆盖 result_var，
            因为 _launch 会按模式决定实际取值，而 _resolve_result_file 以 "-" 为时间戳）。"""
            if self.result_mode_var.get() == "自定义":
                self.result_name_entry.grid()
            else:
                self.result_name_entry.grid_remove()
        self.result_mode_var.trace_add("write", sync_mode)
        sync_mode()

    def _apply_result_file_setting(self, value):
        """把配置里的 output.result_file 反映到主窗口的模式下拉框（导入配置时调用）。"""
        raw = str(value or "").strip()
        if raw == "+":
            self.result_mode_var.set("随机名")
        elif raw in ("-", ""):
            self.result_mode_var.set("时间戳")
        else:
            self.result_mode_var.set("自定义")
            self.result_var.set(raw)

    def _selected_result_file(self) -> str:
        """按当前模式给出交给 _resolve_result_file 的取值（"+"/"-"/自定义名）。"""
        mode = self.result_mode_var.get()
        if mode == "自定义":
            return self.result_var.get().strip()
        return RESULT_FILE_MODES.get(mode, "-")

    def _render_score_boxes(self, families: list[str]):
        for child in self.score_area.winfo_children():
            child.destroy()
        self.score_views.clear()
        self.score_copy_buttons = {}
        if not families:
            ttk.Label(self.score_area, text="暂无评分族。可在配置的「评分」页选择评分族。", font=(UI_FONT, 12)).pack(anchor="center", pady=80)
            self._bind_wheel(self.score_canvas, self.score_area)
            return
        for index, family in enumerate(families):
            panel = ttk.Frame(self.score_area, padding=8)
            panel.grid(row=index, column=0, sticky="ew", pady=4)
            is_expanded = family in self.expanded_families
            label = "Top 5" if is_expanded else "Top 1"
            panel_header = ttk.Frame(panel)
            panel_header.pack(fill="x", pady=(0, 5))
            family_label = f"{family.upper():<3}"
            ttk.Label(panel_header, text=f"{family_label} {label}", font=(UI_FONT, 12, "bold")).pack(side="left")
            ttk.Button(
                panel_header, text="收起" if is_expanded else "展开",
                style="ScoreAction.TButton", width=5,
                command=lambda name=family: self._toggle_family(name),
            ).pack(side="right")
            if is_expanded:
                view = tk.Text(panel, height=6, wrap="none", state="disabled", font=(UI_FONT, 11),
                               bg=self.colors["field"], fg=self.colors["text"], relief="solid", borderwidth=1, padx=8, pady=6)
                view.pack(fill="both", expand=True)
            else:
                button = ttk.Button(panel_header, text="复制",
                    style="ScoreAction.TButton", width=5,
                    command=lambda name=family: self._copy_top1(name),
                    state="normal" if self.boards.get(family) else "disabled")
                button.pack(side="right", padx=(0, 6))
                self.score_copy_buttons[family] = button
                # 外观与原标签一致，但可划选、Ctrl+C；无边框或输入框背景。
                view = tk.Text(panel_header, height=1, width=1, wrap="none", state="disabled",
                               font=(UI_FONT, 11), bg=self.colors["bg"], fg=self.colors["text"],
                               relief="flat", borderwidth=0, highlightthickness=0,
                               padx=0, pady=0, exportselection=False, cursor="xterm")
                view.bind("<Button-1>", lambda event: event.widget.focus_set(), add="+")
                view.bind("<Control-a>", self._select_score_text)
                view.pack(side="left", fill="x", expand=True, padx=(18, 0))
            self.score_views[family] = view
        self.score_area.columnconfigure(0, weight=1)
        # 面板建完之后才绑滚轮：_bind_wheel 只遍历"当前已存在"的控件，
        # 放在建面板之前会漏掉全部面板（只剩 score_area 自己绑上）。
        self._bind_wheel(self.score_canvas, self.score_area)

    def _copy_top1(self, family: str):
        """复制点击时该族第一名的完整名字@队伍，不附加评分。"""
        entries = self.boards.get(family, [])
        if entries:
            self.clipboard_clear()
            self.clipboard_append(entries[0][1])

    @staticmethod
    def _select_score_text(event):
        """只读Top1文字支持Ctrl+A全选，Ctrl+C沿用Tk文本控件复制。"""
        event.widget.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _expand_top5(self):
        self.expanded_families = set(self.families)
        self._render_score_boxes(self.families)
        self._refresh_boards()

    def _collapse_top5(self):
        self.expanded_families.clear()
        self._render_score_boxes(self.families)
        self._refresh_boards()

    def _toggle_family(self, family: str):
        if family in self.expanded_families:
            self.expanded_families.remove(family)
        else:
            self.expanded_families.add(family)
        self._render_score_boxes(self.families)
        self._refresh_boards()

    def _sync_score_scroll(self, _event=None):
        self.score_canvas.configure(scrollregion=self.score_canvas.bbox("all"))

    def _resize_score_area(self, event):
        self.score_canvas.itemconfigure(self.score_window, width=event.width)

    def _choose_config(self, edit=False):
        parent = self.editor if self.editor and self.editor.winfo_exists() else self
        path = filedialog.askopenfilename(
            parent=parent, initialdir=CONFIG_DIR,
            filetypes=[("TOML 配置（推荐）", "*.toml"), ("所有配置", "*.toml *.json *.yaml *.yml")],
        )
        if not path:
            return
        try:
            cfg = load_config(path)
            _validate_config(cfg)
        except Exception as exc:
            messagebox.showerror("无法导入配置", str(exc), parent=parent)
            return
        self.config_var.set(path)
        self._sync_config_controls(cfg)
        self.status_var.set("配置已导入")
        if not edit:
            edit = messagebox.askyesno("配置已导入", "是否打开配置编辑器进行修改？", parent=parent)
        self._close_editor()
        if edit:
            self._open_editor()

    def _sync_config_controls(self, cfg):
        if not self.running:
            threads = self._cfg_value(cfg, "threads.worker_threads", -1)
            self.threads_var.set(str(resolve_threads(threads)))
            families = self._families_from_task(cfg.get("collection", {}))
            if families != self.families:
                self.families = families
                self.boards = {family: [] for family in families}
                self.expanded_families.intersection_update(families)
                self._render_score_boxes(families)
                self._refresh_boards()
        ranges = cfg.get("enumeration", {}).get("ranges", [])
        self.range_var.set(str(ranges[0].get("end", -1) if ranges else -1))
        self._apply_result_file_setting(cfg.get("output", {}).get("result_file", "-"))

    @staticmethod
    def _cfg_value(cfg: dict, path: str, default=""):
        value = cfg
        for part in path.split("."):
            if not isinstance(value, dict):
                return default
            value = value.get(part, default)
        return value

    @staticmethod
    def _set_cfg_value(cfg: dict, path: str, value):
        parts = path.split(".")
        current = cfg
        for part in parts[:-1]:
            current = current.setdefault(part, {})
        current[parts[-1]] = value

    @staticmethod
    def _prefix_ranges_for_editor(enumeration: dict, prefix_count: int) -> list[tuple[int, int]]:
        """Expand compact prefix_ranges into one range per visible prefix row."""
        fallback = enumeration.get("ranges", [{}])[0]
        default = (fallback.get("start", 0), fallback.get("end", -1))
        ranges = [default] * prefix_count
        index = 0
        for item in enumeration.get("prefix_ranges") or []:
            start = item.get("start", 0)
            end = item.get("end", -1)
            for _ in range(item.get("count", 1)):
                if index >= prefix_count:
                    return ranges
                ranges[index] = (start, end)
                index += 1
        return ranges

    def _sync_all_scrollbars(self, _event=None):
        """重新判断所有已登记的 canvas 是否需要滚动条。

        两个触发时机缺一不可：
          * 切换 Notebook 标签页（``<<NotebookTabChanged>>``）—— Tk 不映射非当前页里的
            控件，此时 winfo_height() 为 1，判断结果不可信；切回来必须重算。
          * canvas 被映射（``<Map>``）。
        """
        for canvas in list(self._scroll_canvases.values()) + [self.score_canvas]:
            try:
                if canvas.winfo_exists():
                    self._sync_scrollbar(canvas)
            except Exception:
                pass

    def _setup_scrollbar(self, canvas, scrollbar):
        """登记 canvas↔scrollbar，并让滚动条在「内容不足一屏」时自动隐藏。

        **为什么需要**：canvas 的滚动条常驻时，即使内容只有两三行也会显示一条（且拖不动、
        滚轮也没反应），看起来像界面出了问题。惯例做法是内容放不下才显示。

        ``yscrollcommand`` 必须走 ``_on_canvas_scrolled``：它先让 Tk 更新滑块位置
        （``scrollbar.set``），再判断是否需要隐藏。顺序不能反 —— 隐藏/显示会改变
        canvas 宽度，进而可能触发重排，必须放在位置更新之后。

        隐藏用 ``pack_forget`` 而不是 ``grid_remove``：三处滚动条都是用 pack 放进
        viewport 的，重新显示时要插回 canvas 之后（用 ``after=canvas`` 保证仍在右侧）。
        """
        canvas.configure(yscrollcommand=lambda first, last: self._on_canvas_scrolled(
            canvas, scrollbar, first, last))
        # 尺寸变化与被映射时都要重算（<Map> 覆盖"切到该标签页/窗口首次显示"）
        canvas.bind("<Configure>", lambda _e, c=canvas: self._sync_scrollbar(c), add="+")
        canvas.bind("<Map>", lambda _e, c=canvas: self._sync_scrollbar(c), add="+")
        scrollbar.bind("<Configure>", lambda _e, c=canvas: self._sync_scrollbar(c), add="+")

    def _canvas_can_scroll(self, canvas) -> bool:
        """内容是否超出可视高度（超出才需要滚动条/滚轮）。"""
        try:
            region = canvas.bbox("all")
            if not region:
                return False
            return (region[3] - region[1]) > canvas.winfo_height()
        except Exception:
            return False

    def _sync_scrollbar(self, canvas):
        """按「内容是否放得下」显示或隐藏该 canvas 的滚动条。

        判据用 ``winfo_manager()`` 而不是 ``winfo_ismapped()``：后者在窗口**未映射**时
        恒为假（例如窗口最小化、或在 Notebook 的非当前页里），会让"隐藏"分支永远不执行，
        滚动条就一直留着 —— 这正是"内容没占满也有滚动条"的原因之一。
        ``winfo_manager()`` 直接反映当前由哪个几何管理器管理（``""`` 表示已 forget），
        与是否可见无关。
        """
        scrollbar = self._scrollbars.get(str(canvas))
        if scrollbar is None or not scrollbar.winfo_exists():
            return
        packed = bool(scrollbar.winfo_manager())
        if self._canvas_can_scroll(canvas):
            if not packed:
                scrollbar.pack(side="right", fill="y", after=canvas)
        else:
            if packed:
                scrollbar.pack_forget()

    def _on_canvas_scrolled(self, canvas, scrollbar, first, last):
        """canvas 的 yscrollcommand：先更新滑块，再决定滚动条是否显示。"""
        try:
            scrollbar.set(first, last)
        except Exception:
            return
        self._sync_scrollbar(canvas)

    def _create_scrollable_editor_section(self, parent, title: str, height: int = 230):
        section = ttk.LabelFrame(parent, text=title, padding=10)
        viewport = ttk.Frame(section)
        viewport.pack(fill="both", expand=True)
        canvas = tk.Canvas(viewport, height=height, highlightthickness=0, bg=self.colors["panel"])
        scrollbar = ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
        rows = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=rows, anchor="nw")
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self._scrollbars[str(canvas)] = scrollbar
        self._setup_scrollbar(canvas, scrollbar)
        # scrollregion 变化后也要重算滚动条可见性（内容增删就走这条路径）
        rows.bind("<Configure>", lambda _event: (
            canvas.configure(scrollregion=canvas.bbox("all")), self._sync_scrollbar(canvas)))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        self._editor_canvases.append(canvas)
        # 登记 rows→canvas 映射，供新增行后重绑滚轮（_canvas_of）
        self._scroll_canvases[str(rows)] = canvas
        # 滚轮绑定交给 _bind_wheel（它会覆盖整个子树，且新建行后需再次调用）。
        # 这里先绑一次，覆盖"打开编辑器时还没有任何行"的情况。
        self._bind_wheel(canvas, rows)
        return section, rows, viewport

    def _scrollable_page(self, notebook, title: str, padding: int = 18):
        """给 notebook 加一页并按纵向滚动承载内容，返回可往里放控件的容器。

        小屏（1366x768、100% 缩放）上编辑器 notebook 的可视高度只有 ~510，而「评分」
        页要 515、「多字符集格式」页要 587 —— 不滚动就会把底部的按钮/字段裁掉。
        自动滚动条由 ``_setup_scrollbar`` 控制（内容装得下时自动隐藏）。
        """
        host = ttk.Frame(notebook)
        notebook.add(host, text=title)
        canvas = tk.Canvas(host, highlightthickness=0, borderwidth=0, bg=self.colors["panel"])
        scrollbar = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        inner = ttk.Frame(canvas, padding=padding)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _event: (
            canvas.configure(scrollregion=canvas.bbox("all")), self._sync_scrollbar(canvas)))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        self._scrollbars[str(canvas)] = scrollbar
        self._setup_scrollbar(canvas, scrollbar)
        self._bind_wheel(canvas, inner)
        self._editor_canvases.append(canvas)
        # 登记 rows→canvas 映射：切页后 Tk 才会真正布局，届时需要重算滚动条。
        self._scroll_canvases[str(inner)] = canvas
        return inner

    def _wrap_label(self, label, margin: int = 8):
        """让一个多行 Label 的换行宽度跟随父容器实际宽度（而不是写死 wraplength）。

        **为什么需要**：Tk 的 ``wraplength`` 单位是像素，写死会带来两个问题 ——
          1. 高 DPI 下偏窄，文字比可用宽度更早断行，出现莫名其妙的换行位置；
          2. 窗口拉宽后文字仍按旧宽度断行，右边留一大片空白。
        改为在父容器 ``<Configure>`` 时把 ``wraplength`` 设为「父容器宽度 - margin」，
        文字就能始终铺满可用宽度，且随窗口缩放自适应。

        ``margin`` 用来给父容器的内边距留出余量，避免贴边。

        注意：调用方需要让该 Label ``fill="x"``，否则 Label 自身宽度不会随之增长。
        """
        parent = label.master

        def resize(event=None):
            try:
                width = (event.width if event is not None else parent.winfo_width())
            except Exception:
                return
            if width > 1:
                label.configure(wraplength=max(width - margin, 80))

        parent.bind("<Configure>", resize, add="+")
        # 父容器尺寸确定前先给一个初始值，避免首帧出现超长单行
        resize()
        return label

    def _canvas_of(self, container):
        """找出承载 ``container`` 的那个可滚动 canvas（没有则返回 None）。

        编辑器里的行容器（prefix_rows_frame 等）是 canvas.create_window 放进 canvas 的，
        两者之间没有父子关系（Tk 里 window item 不在 canvas 的控件树中），所以没法直接
        取到。这里按 create_window 登记的映射查，供"新增行后重绑滚轮"使用。
        """
        return self._scroll_canvases.get(str(container))

    def _bind_wheel(self, canvas, container):
        """让鼠标滚轮在整个可滚动区域内生效（含所有子控件，且适配动态新增的行）。

        **为什么不能只绑 canvas**：Tk 的鼠标事件只发给**光标下的那个控件**，不会冒泡到
        父级。原来只写了 ``canvas.bind("<MouseWheel>", ...)``，于是只有把鼠标精确移到
        canvas 自身的空白处才能滚，移到里面的标签/输入框上就完全没反应 —— 表现为
        "滚轮失效，只能拖滚动条"。

        做法：遍历 ``container`` 的整棵控件树，逐个绑定滚轮，统一驱动该 canvas 的
        yview_scroll。新建行之后需要再调用一次（见 _add_prefix_row 等）。

        幂等：同一个控件只绑一次（用 ``_wheel_bound`` 记录），避免重复调用把回调叠加
        多次 —— 那会让一次滚轮滚动多倍距离。

        设计要点（都来自实测，不要"简化"）：

        * **Tk 事件不冒泡**。鼠标事件只发给光标下的那个控件，所以必须在整个子树上逐个
          绑定；也正因如此，"滚不动就让事件传给父级"是不成立的 —— 事件会直接消失。
          因此文本控件滚不动时必须**显式调用**外层 canvas 的滚动，而不是 return None。
        * ``tk.Text`` 优先滚自己（编辑器里的多行输入框），滚到头再滚外层。
        * ``ttk.Combobox`` 的滚轮用于切换选项，交给它自己，不接管。
        * ``state="disabled"`` 的 ``tk.Text``（例如排行榜里的 Top 5 只读框）纵向本来
          就不滚，应当把滚轮完全让给外层 —— 这也是"鼠标放进文字框滚轮就失效"的根因。
        * **外层滚不动时不接管滚轮**（返回 ``None``）：内容不足一屏时滚动条已隐藏，
          此时继续"吃掉"滚轮事件会让人以为界面卡住；交给更外层（若有）更自然。
        """
        def scroll_units(event):
            """把 Windows 的 wheel delta 换算成滚动行数（delta=120 即一行）。"""
            steps = int(event.delta / 120)
            return -steps if steps else (-1 if event.delta < 0 else 1)

        def scroll_outer(event):
            """滚动外层 canvas；滚不动就不接管，让事件继续传给更外层。"""
            if not self._canvas_can_scroll(canvas):
                return None
            canvas.yview_scroll(scroll_units(event), "units")
            return "break"

        def on_wheel(event):
            return scroll_outer(event)

        def on_text_wheel(event, text):
            """文本控件优先滚自己；滚不动则显式滚外层。

            disabled 的 Text 直接跳到自己那步（它纵向不可滚，滚它会报错或被忽略），
            让滚轮完全用于外层列表。
            """
            if str(text.cget("state")) != "disabled":
                first, last = text.yview()
                can_scroll = (event.delta < 0 and last < 1.0) or (event.delta > 0 and first > 0.0)
                if can_scroll:
                    text.yview_scroll(scroll_units(event), "units")
                    return "break"
            # 自己滚不动（或本来不可滚）→ 显式交给外层
            return scroll_outer(event)

        bound = self._wheel_bound.setdefault(str(canvas), set())

        def walk(widget):
            key = str(widget)
            if key not in bound:
                bound.add(key)
                if isinstance(widget, ttk.Combobox):
                    pass
                elif isinstance(widget, tk.Text):
                    widget.bind("<MouseWheel>", lambda event, text=widget: on_text_wheel(event, text), add="+")
                else:
                    widget.bind("<MouseWheel>", on_wheel, add="+")
            for child in widget.winfo_children():
                walk(child)

        walk(container)
        # 区域本身也要能滚（鼠标停在 padding 空白上时）
        canvas.bind("<MouseWheel>", on_wheel, add="+")

    def _checkbutton(self, parent, text: str, variable):
        """Use the native check indicator; clam renders a selected state as a cross."""
        checkbox = tk.Checkbutton(parent, text=text, variable=variable, anchor="w", relief="flat", borderwidth=0,
                                  highlightthickness=0, takefocus=True)
        self._theme_checkbuttons.append(checkbox)
        checkbox.configure(
            background=self.colors["bg"], foreground=self.colors["text"],
            activebackground=self.colors["bg"], activeforeground=self.colors["text"],
            selectcolor=self.colors["field"], font=(UI_FONT, 11),
        )
        return checkbox

    def _bind_row_drag(self, row, kind: str):
        frame = row["frame"]
        widgets = [frame]
        while widgets:
            widget = widgets.pop()
            if isinstance(widget, ttk.Entry):
                continue
            widgets.extend(widget.winfo_children())
            if not isinstance(widget, ttk.Button):
                widget.configure(cursor="fleur")
            widget.bind("<ButtonPress-1>", lambda event: self._start_row_drag(event, row, kind), add="+")
            widget.bind("<B1-Motion>", lambda event: self._drag_row(event, kind), add="+")
            widget.bind("<ButtonRelease-1>", lambda event: self._finish_row_drag(event, kind), add="+")

    def _start_row_drag(self, event, row, kind: str):
        self._drag_state = {"row": row, "kind": kind, "origin": (event.x_root, event.y_root), "moved": False}

    def _drag_row(self, event, kind: str):
        state = getattr(self, "_drag_state", None)
        if not state or state["kind"] != kind:
            return
        if not state["moved"]:
            x, y = state["origin"]
            if max(abs(event.x_root - x), abs(event.y_root - y)) < 5:
                return
            state["moved"] = True
        rows = self.prefix_rows if kind == "prefix" else self.suffix_rows if kind == "suffix" else self.pair_rows
        row = state["row"]
        if row not in rows:
            return
        target_index = len(rows)
        for index, item in enumerate(rows):
            midpoint = item["frame"].winfo_rooty() + item["frame"].winfo_height() / 2
            if event.y_root < midpoint:
                target_index = index
                break
        source_index = rows.index(row)
        if target_index > source_index:
            target_index -= 1
        if target_index == source_index:
            return "break"
        rows.pop(source_index)
        rows.insert(target_index, row)
        for item in rows:
            item["frame"].pack_forget()
        for item in rows:
            item["frame"].pack(fill="x", pady=3)
        if kind == "prefix":
            self._reindex_prefix_rows()
        elif kind == "suffix":
            self._reindex_suffix_rows()
        else:
            self._reindex_pair_rows()
        return "break"

    def _finish_row_drag(self, event, kind: str):
        state = getattr(self, "_drag_state", None)
        if state and state["kind"] == kind:
            self._drag_state = None
            if state["moved"]:
                # Suppress the button's click action after a reorder gesture.
                if isinstance(event.widget, ttk.Button):
                    event.widget.state(["!pressed"])
                return "break"

    def _reindex_prefix_rows(self):
        for index, row in enumerate(self.prefix_rows, start=1):
            row["index"].configure(text=str(index))

    def _reindex_suffix_rows(self):
        for index, row in enumerate(self.suffix_rows, start=1):
            row["index"].configure(text=str(index))

    def _add_prefix_row(self, name="+", start=0, end=-1):
        row_frame = ttk.Frame(self.prefix_rows_frame)
        row_frame.pack(fill="x", pady=3)
        drag = ttk.Label(row_frame, text="≡", width=3, anchor="center", cursor="fleur")
        drag.grid(row=0, column=0, padx=(0, 4))
        index = ttk.Label(row_frame, width=3, anchor="e")
        index.grid(row=0, column=1, padx=(0, 8))
        name_var = tk.StringVar(value=single_line_text("" if name == "+" else str(name)))
        sanitize_single_line(name_var)
        start_var = tk.StringVar(value=str(start))
        end_var = tk.StringVar(value=str(end))
        index_entry = ttk.Entry(row_frame, textvariable=name_var, width=12)
        range_bar = ttk.Frame(row_frame)
        range_bar.grid(row=1, column=2, columnspan=2, sticky="ew", pady=(4, 0))
        ttk.Label(range_bar, text="开始").grid(row=0, column=0, padx=(0, 4))
        start_entry = ttk.Entry(range_bar, textvariable=start_var, width=8)
        ttk.Label(range_bar, text="结束").grid(row=0, column=2, padx=(6, 4))
        end_entry = ttk.Entry(range_bar, textvariable=end_var, width=8)
        index_entry.grid(row=0, column=2, sticky="ew", padx=(0, 8))
        start_entry.grid(row=0, column=1, sticky="ew")
        end_entry.grid(row=0, column=3, sticky="ew")
        range_bar.columnconfigure(1, weight=1)
        range_bar.columnconfigure(3, weight=1)
        row = {"frame": row_frame, "index": index, "name": name_var, "start": start_var, "end": end_var,
               "range_widgets": (start_entry, end_entry)}
        ttk.Button(row_frame, text="删除", command=lambda: self._remove_prefix_row(row)).grid(row=0, column=3)
        self._bind_row_drag(row, "prefix")
        row_frame.columnconfigure(2, weight=1)
        self.prefix_rows.append(row)
        self._reindex_prefix_rows()
        self._refresh_prefix_range_state()
        # 新行也要能滚（_bind_wheel 幂等，只绑新控件）
        self._bind_wheel(self._canvas_of(self.prefix_rows_frame), self.prefix_rows_frame)

    def _remove_prefix_row(self, row):
        self.prefix_rows.remove(row)
        row["frame"].destroy()
        self._reindex_prefix_rows()

    def _add_suffix_row(self, name="+"):
        row_frame = ttk.Frame(self.suffix_rows_frame)
        row_frame.pack(fill="x", pady=3)
        drag = ttk.Label(row_frame, text="≡", width=4, anchor="center", cursor="fleur")
        drag.grid(row=0, column=0, padx=(0, 4))
        index = ttk.Label(row_frame, width=4, anchor="e")
        index.grid(row=0, column=1, padx=(0, 8))
        name_var = tk.StringVar(value=single_line_text("" if name == "+" else str(name)))
        sanitize_single_line(name_var)
        ttk.Entry(row_frame, textvariable=name_var, width=12).grid(row=0, column=2, sticky="ew", padx=(0, 8))
        row = {"frame": row_frame, "index": index, "name": name_var}
        ttk.Button(row_frame, text="删除", command=lambda: self._remove_suffix_row(row)).grid(row=0, column=3)
        self._bind_row_drag(row, "suffix")
        row_frame.columnconfigure(2, weight=1)
        self.suffix_rows.append(row)
        self._reindex_suffix_rows()
        # 新行也要能滚（_bind_wheel 幂等，只绑新控件）
        self._bind_wheel(self._canvas_of(self.suffix_rows_frame), self.suffix_rows_frame)

    def _remove_suffix_row(self, row):
        self.suffix_rows.remove(row)
        row["frame"].destroy()
        self._reindex_suffix_rows()

    def _affix_editor_data(self):
        """从当前前后缀编辑视图读回 (prefixes, suffixes)，供切换视图与写配置共用。

        一一对应视图有个关键约束（有单测守护）：**尾部缺失的条目保持缺失，中间的空洞
        必须保留其下标**。所以这里用「最后一个非空行的下标 + 1」求长度，而不是取
        非空计数 —— 否则中间留空会把后面的前缀整体前移，改变与后缀的配对关系。
        "+" 表示空串（README.md 有说明）。
        """
        if self.affix_view == "一一对应编辑":
            # Missing trailing entries stay absent; interior gaps must keep their index.
            prefix_count = max((i + 1 for i, row in enumerate(self.pair_rows)
                                if row["prefix_exists"] or row["prefix"].get()), default=0)
            suffix_count = max((i + 1 for i, row in enumerate(self.pair_rows)
                                if row["suffix_exists"] or row["suffix"].get()), default=0)
            prefixes = [(row["prefix"].get() or "+", row["start"].get(), row["end"].get())
                        for row in self.pair_rows[:prefix_count]]
            suffixes = [row["suffix"].get() or "+" for row in self.pair_rows[:suffix_count]]
        else:
            prefixes = [(row["name"].get() or "+", row["start"].get(), row["end"].get())
                        for row in self.prefix_rows]
            suffixes = [row["name"].get() or "+" for row in self.suffix_rows]
        return prefixes, suffixes

    def _switch_affix_view(self, _event=None):
        """在「分开编辑」与「一一对应编辑」两个视图之间切换，并搬运已填内容。

        切换是有损的：先把当前视图读成 (prefixes, suffixes)，再按新视图重建行。
        一一对应视图的行数取前后缀的**较大值**，较短的一侧以 None 补位（显示为"缺x"），
        这样用户能直观看到哪几条没有配对项，而不是被静默丢弃。
        """
        selected = self.affix_view_var.get()
        if selected == self.affix_view:
            return
        prefixes, suffixes = self._affix_editor_data()
        if selected == "一一对应编辑":
            for row in self.pair_rows:
                row["frame"].destroy()
            self.pair_rows.clear()
            for i in range(max(len(prefixes), len(suffixes))):
                self._add_pair_row(prefixes[i] if i < len(prefixes) else None,
                                   suffixes[i] if i < len(suffixes) else None)
            self.separate_affix_sections.pack_forget()
            self.pair_section.pack(fill="both", expand=True)
        else:
            for row in self.prefix_rows + self.suffix_rows:
                row["frame"].destroy()
            self.prefix_rows.clear()
            self.suffix_rows.clear()
            for name, start, end in prefixes:
                self._add_prefix_row(name, start, end)
            for name in suffixes:
                self._add_suffix_row(name)
            self.pair_section.pack_forget()
            self.separate_affix_sections.pack(fill="both", expand=True)
        self.affix_view = selected
        self._refresh_prefix_range_state()
        # 切换视图会重建全部行，新控件需要补绑滚轮（_bind_wheel 幂等）
        for rows_frame in (self.prefix_rows_frame, self.suffix_rows_frame, self.pair_rows_frame):
            canvas = self._canvas_of(rows_frame)
            if canvas is not None:
                self._bind_wheel(canvas, rows_frame)

    def _add_pair_row(self, prefix=("+", "0", "-1"), suffix="+"):
        """在一一对应视图里加一行「前缀 + 区间 + 后缀」组合。

        prefix/suffix 传 None 表示**这一侧本来就没有条目**（区别于空串 ""）：
        prefix_exists / suffix_exists 记录这个区别，_affix_editor_data() 依赖它判断
        尾部缺失，界面上也据此显示"缺前缀"/"缺后缀"提示。
        区间默认 ("+", "0", "-1")，即空名 + 全范围，与配置文件默认值一致。
        """
        frame = ttk.Frame(self.pair_rows_frame)
        frame.pack(fill="x", pady=3)
        ttk.Label(frame, text="≡", width=3, anchor="center").grid(row=0, column=0)
        index = ttk.Label(frame, width=3, anchor="e")
        index.grid(row=0, column=1, padx=(0, 6))
        name, start, end = prefix if prefix is not None else ("+", "0", "-1")
        row = {"frame": frame, "index": index, "prefix_exists": prefix is not None,
               "suffix_exists": suffix is not None,
               "prefix": tk.StringVar(value=single_line_text("" if name == "+" else name)),
               "suffix": tk.StringVar(value=single_line_text("" if suffix in (None, "+") else suffix)),
               "start": tk.StringVar(value=start), "end": tk.StringVar(value=end)}
        for column, key in ((2, "prefix"), (3, "suffix")):
            sanitize_single_line(row[key])
            ttk.Entry(frame, textvariable=row[key], width=18).grid(row=0, column=column, sticky="ew", padx=(0, 6))
        range_widgets = []
        for column, key in ((4, "start"), (5, "end")):
            entry = ttk.Entry(frame, textvariable=row[key], width=10)
            entry.grid(row=0, column=column, sticky="ew", padx=(0, 6))
            range_widgets.append(entry)
        row["range_widgets"] = range_widgets
        note = ttk.Label(frame, width=6)
        note.grid(row=0, column=6)
        def update_note(*_args):
            missing_prefix = not row["prefix_exists"] and not row["prefix"].get()
            missing_suffix = not row["suffix_exists"] and not row["suffix"].get()
            note.configure(text="缺前缀" if missing_prefix else "缺后缀" if missing_suffix else "")
        row["prefix"].trace_add("write", update_note)
        row["suffix"].trace_add("write", update_note)
        update_note()
        ttk.Button(frame, text="删除", command=lambda: self._remove_pair_row(row)).grid(row=0, column=7)
        frame.columnconfigure(2, weight=1)
        frame.columnconfigure(3, weight=1)
        self._bind_row_drag(row, "pair")
        self.pair_rows.append(row)
        self._reindex_pair_rows()
        self._refresh_prefix_range_state()
        # 新行也要能滚（_bind_wheel 幂等，只绑新控件）
        self._bind_wheel(self._canvas_of(self.pair_rows_frame), self.pair_rows_frame)

    def _reindex_pair_rows(self):
        for index, row in enumerate(self.pair_rows, start=1):
            row["index"].configure(text=str(index))

    def _remove_pair_row(self, row):
        self.pair_rows.remove(row)
        row["frame"].destroy()
        self._reindex_pair_rows()

    def _apply_prefix_range_batch(self):
        start = self.prefix_batch_start_var.get().strip()
        end = self.prefix_batch_end_var.get().strip()
        for row in self.pair_rows if self.affix_view == "一一对应编辑" else self.prefix_rows:
            row["start"].set(start)
            row["end"].set(end)

    def _refresh_prefix_range_state(self, _event=None):
        """按枚举模式与前缀顺序启用/禁用单前缀区间输入框。

        顺序枚举（mode=1）固定按前缀顺序遍历；随机模式（2/3/4）可切换「打乱前缀」
        或「按顺序逐前缀」。按前缀顺序遍历时**全局区间是总控制器**，且允许编辑单前缀
        区间（程序不会改写它）；打乱前缀时禁掉单前缀区间。
        """
        mode = self.editor_choice_maps["enumeration.mode"][self.editor_vars["enumeration.mode"].get()]
        if mode == 1:
            seq_label = next(label for label, code in PREFIX_ORDERS.items() if code == "sequential")
            self.editor_vars["enumeration.prefix_order"].set(seq_label)
            is_prefix_sequential = True
        else:
            order = self.editor_choice_maps["enumeration.prefix_order"][self.editor_vars["enumeration.prefix_order"].get()]
            is_prefix_sequential = order == "sequential"
        for widget in self.prefix_order_widgets:
            widget.state(["disabled"] if mode == 1 else ["!disabled"])
        # 全局区间在任何模式下都生效（按前缀顺序遍历时更是唯一的总控制器），永远可编辑。
        for widget in self.global_range_widgets:
            widget.state(["!disabled"])
        for widget in self.prefix_batch_widgets:
            widget.state(["!disabled"] if is_prefix_sequential else ["disabled"])
        for row in self.prefix_rows + self.pair_rows:
            for widget in row["range_widgets"]:
                widget.state(["!disabled"] if is_prefix_sequential else ["disabled"])
        self.global_range_section.configure(
            text="全局区间（总控制器）" if is_prefix_sequential else "全局区间")

    def _open_editor(self, draft_path=None):
        """打开配置编辑器窗口（同一个实例只开一个，重复点击只是置顶）。

        打开时先 load_config + _validate_config 并把结果深拷进 self.editor_cfg：
        编辑期内所有改动都写在副本与 editor_vars 上，只有点保存才落盘，
        所以直接关窗不会污染磁盘上的配置文件。
        各输入控件把值写进 self.editor_vars（键名即 config_schema 的 config_path），
        _editor_config() 再按这些键回填成完整配置。
        """
        if self.editor and self.editor.winfo_exists():
            self.editor.lift()
            return
        # 新建配置时由调用方预置一份空白配置（见 _start_new_config），
        # 此时没有文件可读，也**不写盘** —— 只有点「保存」才落盘并进入表格。
        pending = self._pending_editor_cfg
        self._pending_editor_cfg = None
        if pending is not None:
            cfg = copy.deepcopy(pending)
            self._editor_save_path = None
        else:
            try:
                self._editor_save_path = self._config_path()
                cfg = load_config(self._editor_save_path)
                _validate_config(cfg)
            except Exception as exc:
                messagebox.showerror("无法导入配置", str(exc), parent=self)
                return
        from .flex import normalize_config
        cfg = normalize_config(cfg)
        self.editor_cfg = copy.deepcopy(cfg)
        editor = tk.Toplevel(self)
        self.editor = editor
        editor.title("PBB 配置编辑")
        if os.path.exists(ICON_FILE):
            editor.iconbitmap(ICON_FILE)
        if self._icon_image is not None:
            editor.iconphoto(True, self._icon_image)
        editor.after_idle(lambda: apply_windows_window_icon(editor))
        # 与主窗口同样按屏幕高度夹一下：1366x768 下 820 逻辑像素会被推到屏幕外。
        editor.geometry(scaled_geometry(980, _default_window_height()))
        editor.minsize(*_scaled_min_size(820, 560))
        editor.configure(bg=self.colors["bg"])
        editor.transient(self)
        editor.protocol("WM_DELETE_WINDOW", self._close_editor)

        top = ttk.Frame(editor, padding=(22, 18))
        top.pack(fill="x")
        ttk.Label(top, text="配置编辑", font=(UI_FONT, 18, "bold")).pack(side="left")
        actions = ttk.Frame(top)
        actions.pack(side="right")
        # 导入与新建从配置选择器发起，保存目标由文件名输入框决定。
        self.editor_name_var = tk.StringVar(value=os.path.basename(draft_path or self.config_var.get()))
        ttk.Label(actions, text="文件名").pack(side="left", padx=(0, 6))
        ttk.Entry(actions, textvariable=self.editor_name_var, width=24).pack(side="left")
        ttk.Button(actions, text="保存", command=self._save_editor).pack(side="left", padx=(8, 0))
        # 「使用默认评分 / 设为默认评分」放在「评分」页里（见下面的 scores 页），
        # 因为它们只作用于评分阈值；放在窗口顶部容易被误当成"整份配置"的操作。
        recommendation = ttk.Frame(editor, padding=(22, 0, 22, 10))
        recommendation.pack(fill="x")
        self._wrap_label(ttk.Label(
            recommendation, text="推荐运行外层 tune_full.bat 自动优化（推荐 20 分钟）。测试后必须再 Rebuild 一遍，才能应用测试选择。",
            style="LaunchNotice.TLabel", justify="left")).pack(anchor="w", fill="x")
        notebook = ttk.Notebook(editor)
        notebook.pack(fill="both", expand=True, padx=22, pady=(0, 12))
        # 每一页都套一层纵向滚动：1366x768 下 notebook 只有 ~510 高，而「评分」页需要
        # 515、「多字符集格式」页需要 587，不滚动就会把底部的按钮/字段裁掉（和主窗口
        # 启动键被挤出屏幕是同一类问题）。
        basic = self._scrollable_page(notebook, "基础")
        affixes = self._scrollable_page(notebook, "前后缀")
        scores = self._scrollable_page(notebook, "评分")
        output = self._scrollable_page(notebook, "输出")
        # 切页后要重算滚动条：Tk 不会映射非当前页里的控件（winfo_height() 为 1），
        # 仅靠 <Configure> 不足以保证切回来时状态正确。
        notebook.bind("<<NotebookTabChanged>>", self._sync_all_scrollbars)
        self.editor_vars = {}
        self.editor_choice_maps = {}
        self._editor_canvases = []
        # 上一次编辑器窗口的 canvas/控件已随窗口销毁，相关映射必须清空，否则会持有
        # 失效控件引用。但主窗口排行榜的登记要保留 —— 它仍然活着。
        score_id = str(getattr(self, "score_canvas", ""))
        self._scroll_canvases = {k: v for k, v in self._scroll_canvases.items() if k == score_id}
        self._scrollbars = {k: v for k, v in self._scrollbars.items() if k == score_id}
        self._wheel_bound = {k: v for k, v in self._wheel_bound.items() if k == score_id}
        self.prefix_rows = []
        self.suffix_rows = []
        self.pair_rows = []
        self.affix_view = "分开编辑"
        self.affix_view_var = tk.StringVar(value=self.affix_view)

        def field(parent, row, label, key, value, column=0, width=26, sanitize=True):
            ttk.Label(parent, text=label).grid(row=row, column=column * 2, sticky="w", padx=(0, 8), pady=6)
            var = tk.StringVar(value=single_line_text(str(value)))
            # 单行输入：粘贴进的换行/制表符直接丢掉，不留在框里（见 sanitize_single_line）
            if sanitize:
                sanitize_single_line(var)
            self.editor_vars[key] = var
            entry = ttk.Entry(parent, textvariable=var, width=width)
            entry.grid(row=row, column=column * 2 + 1, sticky="ew", pady=6)
            return entry

        def choice(parent, row, label, key, value, options, column=0, width=26):
            ttk.Label(parent, text=label).grid(row=row, column=column * 2, sticky="w", padx=(0, 8), pady=6)
            selected = next((name for name, code in options.items() if code == value), next(iter(options)))
            var = tk.StringVar(value=selected)
            self.editor_vars[key] = var
            self.editor_choice_maps[key] = options
            box = ttk.Combobox(parent, textvariable=var, values=tuple(options), state="readonly", width=width)
            box.grid(row=row, column=column * 2 + 1, sticky="ew", pady=6)
            return box

        def _multiline_field(parent, row, label, key, value, column=0, height_lines=6):
            """多行自动换行输入框（用于可能很长的文本字段，如自定义字符表）。

            与 field() 的区别：值是 ``tk.Text`` 的全文而不是 StringVar ——
            这样长内容会自动折行铺满宽度，而不是像单行 Entry 那样挤成一长条。
            ``_editor_config()`` 统一用 ``.get()`` 取值，Text 的 ``get`` 需要参数，
            所以这里包一层无参 get 存进 editor_vars，调用方不必区分控件类型。
            """
            ttk.Label(parent, text=label).grid(
                row=row, column=column * 2, sticky="nw", padx=(0, 8), pady=6)
            text = tk.Text(parent, height=height_lines, wrap="char", undo=True,
                           font=(UI_FONT, 11), bg=self.colors["field"], fg=self.colors["text"],
                           insertbackground=self.colors["text"], relief="solid",
                           borderwidth=1, padx=6, pady=4)
            text.grid(row=row, column=column * 2 + 1, sticky="ew", pady=6)
            if value:
                text.insert("1.0", str(value))
            # 暴露成"无参 .get()"接口，与 StringVar 用法一致：
            # _editor_config() 里统一走 .get()，不必区分控件类型。
            self.editor_vars[key] = SimpleTextValue(text)
            return text

        cs = cfg["character_set"]
        rng = cfg["enumeration"].get("ranges", [{}])[0]
        basic_fields = (
            (0, "战队", "team_name", cfg.get("team_name", "")),
            (1, "线程", "threads.worker_threads", self._cfg_value(cfg, "threads.worker_threads", -1)),
            (3, "变量长度", "enumeration.variable_length", self._cfg_value(cfg, "enumeration.variable_length", 1)),
        )
        for row, label, key, value in basic_fields:
            field(basic, row, label, key, value)
        mode_box = choice(basic, 2, "枚举模式", "enumeration.mode", self._cfg_value(cfg, "enumeration.mode", 2), ENUMERATION_MODES)
        prefix_order_box = choice(basic, 4, "前缀顺序", "enumeration.prefix_order", sequential.prefix_order(cfg), PREFIX_ORDERS)
        self.charset_byte_entry = field(basic, 5, "单字符字节数", "character_set.single_char_length",
                                        cs.get("single_char_length", 1), sanitize=False)
        self.charset_byte_entry.configure(
            validate='key',
            validatecommand=(self.charset_byte_entry.register(_valid_charset_width_input), '%P'),
            invalidcommand=self.charset_byte_entry.register(lambda: self.editor.after_idle(
                lambda: messagebox.showerror('单字符字节数无效', '单字符字节数必须为 1~64 的整数。', parent=self.editor))))
        type_row = 6
        ttk.Label(basic, text="字符类型").grid(row=type_row, column=0, sticky="w", padx=(0, 8), pady=6)
        self.charset_types_frame = ttk.Frame(basic)
        self.charset_types_frame.grid(row=type_row, column=1, sticky="ew", pady=6)
        self.charset_type_vars = {}
        self.charset_type_order = list(cs.get("types", [1]))
        self.charset_width = int(cs.get("single_char_length", 1))
        self.charset_selections = {self.charset_width:self.charset_type_order.copy()}
        self.charset_custom_frame = ttk.Frame(basic)
        self.charset_custom_frame.grid(row=7,column=0,columnspan=2,sticky="ew")
        self.charset_custom_original = copy.deepcopy(cs.get("custom_values", ""))
        custom_text = (json.dumps(self.charset_custom_original,ensure_ascii=False)
                       if isinstance(self.charset_custom_original,list) else str(self.charset_custom_original))
        self.charset_custom_initial = custom_text
        # 自定义字符可能很长，用多行自动换行的文本框而不是单行输入框：
        # 单行会把内容挤成一长条，既看不全也难编辑。
        self.charset_custom_text = _multiline_field(
            self.charset_custom_frame, 0,
            "自定义字符 / JSON 字节列表", "character_set.custom_values",
            custom_text, height_lines=6)
        self.charset_custom_hint = _text_placeholder(
            self.charset_custom_text,
            '单字符字节数为 3 时用中文 ("你好世界"), 为4 时用 emoji ("🐒🐵")',
            _blend_colors(self.colors['field'], self.colors['text'], 0.5))
        self.charset_custom_frame.columnconfigure(1,weight=1)
        self.charset_unicode_frame = ttk.Frame(basic)
        self.charset_unicode_frame.grid(row=8,column=0,columnspan=2,sticky="ew",pady=6)
        ttk.Label(self.charset_unicode_frame, justify='left', text=(
            'Unicode 区间（每行一段，包含两个端点）\n'
            'U+ 表示码点，例如 U+10F70-U+10FAF\n'
            '0x 表示 UTF-8 字节，例如 0xF090BDB0-0xF090BEAF'
        )).pack(anchor='w')
        self.charset_unicode_text = tk.Text(self.charset_unicode_frame,height=3,width=44)
        self.charset_unicode_text.pack(fill="x")
        self.charset_unicode_text.insert('1.0', '\n'.join(
            f"U+{r['start']:04X}-U+{r['end']:04X}" for r in cs.get('unicode_ranges', [])
        ))
        self.editor_vars['character_set.single_char_length'].trace_add('write', lambda *_: self._refresh_charset_types())
        self._refresh_charset_types()
        basic.columnconfigure(1, weight=1)

        # 格式配置和旧字符集编辑独立；保存时只有启用的方式生效。
        flex_page = self._scrollable_page(notebook, "多字符集格式")
        self.flex_enabled_var = tk.BooleanVar(value='format' in cfg)
        self._checkbutton(flex_page, "启用具名字符集与格式列表", self.flex_enabled_var).grid(row=0, column=0, columnspan=2, sticky='w')
        ttk.Label(flex_page, text='格式字符串为固定内容；{"charset": "族名"} 表示一个可变位置。\n各族沿用基础页的字符集字段；族内每个枚举单元须等宽。', justify='left').grid(row=1, column=0, columnspan=2, sticky='w', pady=8)
        _multiline_field(flex_page, 2, '字符集族（JSON）', 'flex.character_sets',
                         json.dumps(cfg.get('character_sets', {'默认': cfg['character_set']}), ensure_ascii=False, indent=2), height_lines=12)
        _multiline_field(flex_page, 3, '格式列表（JSON）', 'flex.format',
                         json.dumps(cfg.get('format', [{'charset': '默认'}]), ensure_ascii=False, indent=2), height_lines=6)
        flex_page.columnconfigure(1, weight=1)
        ttk.Button(flex_page, text='从文件导入字符集（每行一个单元）', command=self._import_flex_file).grid(row=4, column=1, sticky='w', pady=8)
        ttk.Button(flex_page, text='从文件导入字符集（逐字符）', command=lambda: self._import_flex_file('text')).grid(row=5, column=1, sticky='w', pady=8)

        affix_toolbar = ttk.Frame(affixes)
        affix_toolbar.pack(fill="x", pady=(0, 10))
        ttk.Label(affix_toolbar, text="枚举 / 匹配模式").pack(side="left", padx=(0, 8))
        affix_mode_box = ttk.Combobox(
            affix_toolbar, textvariable=self.editor_vars["enumeration.mode"],
            values=tuple(ENUMERATION_MODES), state="readonly", width=20,
        )
        affix_mode_box.pack(side="left")
        ttk.Label(affix_toolbar, text="前缀顺序").pack(side="left", padx=(18, 8))
        affix_prefix_order_box = ttk.Combobox(
            affix_toolbar, textvariable=self.editor_vars["enumeration.prefix_order"],
            values=tuple(PREFIX_ORDERS), state="readonly", width=14,
        )
        affix_prefix_order_box.pack(side="left")
        self.prefix_order_widgets = (prefix_order_box, affix_prefix_order_box)
        ttk.Label(affix_toolbar, text="编辑视图").pack(side="left", padx=(18, 8))
        view_box = ttk.Combobox(affix_toolbar, textvariable=self.affix_view_var,
                               values=("分开编辑", "一一对应编辑"), state="readonly", width=18)
        view_box.pack(side="left")
        view_box.bind("<<ComboboxSelected>>", self._switch_affix_view)
        self.global_range_section = ttk.LabelFrame(affixes, padding=10)
        self.global_range_section.pack(fill="x", pady=(0, 12))
        global_start = field(self.global_range_section, 0, "已测数量", "range.start", rng.get("start", 0), width=18)
        global_end = field(self.global_range_section, 0, "预计总量", "range.end", rng.get("end", -1), column=1, width=18)
        self.global_range_widgets = (global_start, global_end)
        # 一行说明，避免"已测数量/预计总量"被当成随机模式的编号区间：
        # 顺序模式下它们是**全局坐标**（所有前缀累加），-1 = 全部前缀的总量。
        ttk.Label(self.global_range_section,
                  text="已测数量 = 总量里已经测过多少、从哪开始；预计总量 = 总量上界（-1 = 所有前缀总量之和）。"
                       "前缀区间只是布局，程序不会改它。",
                  font=(UI_FONT, 9), justify="left", wraplength=pixels(760)
                  ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))

        self.separate_affix_sections = ttk.Frame(affixes)
        self.separate_affix_sections.pack(fill="both", expand=True)
        self.separate_affix_sections.columnconfigure(0, weight=1, uniform="affixes")
        self.separate_affix_sections.columnconfigure(1, weight=1, uniform="affixes")
        self.separate_affix_sections.rowconfigure(0, weight=1)
        prefix_section, self.prefix_rows_frame, prefix_viewport = self._create_scrollable_editor_section(self.separate_affix_sections, "前缀", height=420)
        self.prefix_section = prefix_section
        prefix_section.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        prefix_toolbar = ttk.Frame(prefix_section)
        prefix_toolbar.pack(fill="x", pady=(0, 8), before=prefix_viewport)
        ttk.Button(prefix_toolbar, text="新增前缀", command=self._add_prefix_row).pack(anchor="w")
        batch_bar = ttk.Frame(prefix_toolbar)
        batch_bar.pack(fill="x", pady=(8, 0))
        ttk.Label(batch_bar, text="批量区间").grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.prefix_batch_start_var = tk.StringVar(value="0")
        self.prefix_batch_end_var = tk.StringVar(value="-1")
        batch_start = ttk.Entry(batch_bar, textvariable=self.prefix_batch_start_var, width=8)
        batch_end = ttk.Entry(batch_bar, textvariable=self.prefix_batch_end_var, width=8)
        batch_start.grid(row=1, column=0, sticky="ew")
        ttk.Label(batch_bar, text="至").grid(row=1, column=1, padx=4)
        batch_end.grid(row=1, column=2, sticky="ew")
        batch_apply = ttk.Button(batch_bar, text="应用全部", command=self._apply_prefix_range_batch)
        batch_apply.grid(row=1, column=3, padx=(6, 0))
        batch_bar.columnconfigure(0, weight=1)
        batch_bar.columnconfigure(2, weight=1)
        self.prefix_batch_widgets = (batch_start, batch_end, batch_apply)
        prefix_headers = ttk.Frame(self.prefix_rows_frame)
        prefix_headers.pack(fill="x", pady=(0, 3))
        for column, (label, width) in enumerate((("拖动", 3), ("#", 3), ("前缀", 12))):
            ttk.Label(prefix_headers, text=label, width=width).grid(row=0, column=column, padx=(0, 8), sticky="w")
        prefix_headers.columnconfigure(2, weight=1)
        prefix_ranges = self._prefix_ranges_for_editor(cfg["enumeration"], len(cfg.get("prefixes", [])))
        for index, item in enumerate(cfg.get("prefixes", [])):
            start, end = prefix_ranges[index]
            self._add_prefix_row(item.get("name", "+"), start, end)

        suffix_section, self.suffix_rows_frame, suffix_viewport = self._create_scrollable_editor_section(self.separate_affix_sections, "后缀", height=420)
        self.suffix_section = suffix_section
        suffix_section.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        suffix_toolbar = ttk.Frame(suffix_section)
        suffix_toolbar.pack(fill="x", pady=(0, 8), before=suffix_viewport)
        ttk.Button(suffix_toolbar, text="新增后缀", command=self._add_suffix_row).pack(side="left")
        suffix_headers = ttk.Frame(self.suffix_rows_frame)
        suffix_headers.pack(fill="x", pady=(0, 3))
        ttk.Label(suffix_headers, text="拖动", width=4).grid(row=0, column=0, padx=(0, 8), sticky="w")
        ttk.Label(suffix_headers, text="#", width=4).grid(row=0, column=1, padx=(0, 8), sticky="w")
        ttk.Label(suffix_headers, text="后缀", width=12).grid(row=0, column=2, padx=(0, 8), sticky="w")
        suffix_headers.columnconfigure(2, weight=1)
        for item in cfg.get("suffixes", []):
            self._add_suffix_row(item.get("name", "+"))
        self.pair_section, self.pair_rows_frame, pair_viewport = self._create_scrollable_editor_section(
            affixes, "前后缀条目", height=420,
        )
        pair_toolbar = ttk.Frame(self.pair_section)
        pair_toolbar.pack(fill="x", pady=(0, 8), before=pair_viewport)
        ttk.Button(pair_toolbar, text="新增配对", command=self._add_pair_row).pack(side="left")
        ttk.Label(pair_toolbar, text="批量区间").pack(side="left", padx=(18, 6))
        for variable in (self.prefix_batch_start_var, self.prefix_batch_end_var):
            entry = ttk.Entry(pair_toolbar, textvariable=variable, width=10)
            entry.pack(side="left", padx=(0, 6))
            self.prefix_batch_widgets += (entry,)
        pair_apply = ttk.Button(pair_toolbar, text="应用到全部前缀", command=self._apply_prefix_range_batch)
        pair_apply.pack(side="left")
        self.prefix_batch_widgets += (pair_apply,)
        pair_headers = ttk.Frame(self.pair_rows_frame)
        pair_headers.pack(fill="x", pady=(0, 3))
        for column, (label, width) in enumerate((("拖动", 3), ("#", 3), ("前缀", 18), ("后缀", 18),
                                               ("开始", 10), ("结束", 10))):
            ttk.Label(pair_headers, text=label, width=width).grid(row=0, column=column, sticky="w", padx=(0, 6))
        pair_headers.columnconfigure(2, weight=1)
        pair_headers.columnconfigure(3, weight=1)
        mode_box.bind("<<ComboboxSelected>>", self._refresh_prefix_range_state)
        affix_mode_box.bind("<<ComboboxSelected>>", self._refresh_prefix_range_state)
        prefix_order_box.bind("<<ComboboxSelected>>", self._refresh_prefix_range_state)
        affix_prefix_order_box.bind("<<ComboboxSelected>>", self._refresh_prefix_range_state)
        self._refresh_prefix_range_state()
        if cfg["enumeration"].get("mode") == 4:
            self.affix_view_var.set("一一对应编辑")
            self._switch_affix_view()

        collection = cfg.get("collection", {})
        score_list = collection.get('score_list', '')
        if isinstance(score_list, list):
            score_list = ','.join(score_list)
        field(scores, 0, "评分族", "collection.score_list", score_list, width=45)
        choice(scores, 1, "评分模式", "collection.score_mode", collection.get("score_mode", "all"), SCORE_MODES)
        choice(scores, 2, "收集模式", "collection.collect_mode", collection.get("collect_mode", 0), COLLECT_MODES)
        for index, family in enumerate(FAMILIES):
            field(scores, 3 + index // 2, f"最低 {family.upper()}", f"collection.min_{family}", collection.get(f"min_{family}", 0), index % 2, 14)
        for index, family in enumerate(("cp", "fp", "wc", "fs", "pj")):
            field(scores, 8 + index // 2, f"PTT {family.upper()}", f"collection.ptt_{family}", collection.get(f"ptt_{family}", 0), index % 2, 14)
        scores.columnconfigure(1, weight=1)
        scores.columnconfigure(3, weight=1)
        # 默认评分阈值：只作用于本页（collection），所以按钮就放在本页底部。
        default_actions = ttk.Frame(scores)
        default_actions.grid(row=11, column=0, columnspan=4, sticky="w", pady=(16, 0))
        ttk.Button(default_actions, text="使用默认评分",
                   command=self._use_default_scores).pack(side="left")
        ttk.Button(default_actions, text="设为默认评分",
                   command=self._save_as_default_scores).pack(side="left", padx=(8, 0))
        ttk.Label(scores, text="默认评分来自 settings/ui_settings.json 的 collection 段；"
                               "「使用默认评分」只覆盖本页阈值（点保存才生效），"
                               "「设为默认评分」把本页阈值记为默认值。",
                  font=(UI_FONT, 9), justify="left", wraplength=pixels(680)
                  ).grid(row=12, column=0, columnspan=4, sticky="w", pady=(8, 0))

        out = cfg.get("output", {})
        self._build_result_file_row(output, str(out.get("result_file", "+")))
        choice(output, 1, "输出模式", "output.output_xp", out.get("output_xp", 0), OUTPUT_SCORE_MODES)
        for row, (label, key, default) in enumerate((("记录日志", "output.log_output", 1), ("记录速度", "output.speed_output", 1)), start=2):
            var = tk.BooleanVar(value=bool(out.get(key.split(".")[-1], default)))
            self.editor_vars[key] = var
            self._checkbutton(output, label, var).grid(row=row, column=0, sticky="w", pady=8)


    def _build_result_file_row(self, parent, value: str):
        """在「输出」页建一行「结果文件」选择器：随机名 / 时间戳 / 自定义。

        背景：``output.result_file`` 支持三种写法（见 main._resolve_result_file）——
        ``+`` 随机名、``-`` 时间戳、其他为自定义文件名。以前界面上是一个裸输入框，
        用户看不出 ``+``/``-`` 有特殊含义；更糟的是写成 ``-`` 时**字面量**会被当成文件名，
        结果在 out/ 下产生一个名为 ``-`` 的文件（引擎只认字面量，解析发生在 Python 侧）。

        这里把三种模式做成下拉框，选「自定义」时才显示输入框，避免用户误填符号。
        """
        ttk.Label(parent, text="结果文件").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=6)
        holder = ttk.Frame(parent)
        holder.grid(row=0, column=1, sticky="ew", pady=6)
        holder.columnconfigure(0, weight=1)
        holder.columnconfigure(1, weight=1)

        # 已有取值 -> 模式：+ 随机、- 或空 时间戳、其他 自定义（沿用其自定义名）
        raw = (value or "").strip()
        if raw == "+":
            initial = "随机名"
        elif raw in ("-", ""):
            initial = "时间戳"
        else:
            initial = "自定义"

        mode_var = tk.StringVar(value=initial)
        self.editor_vars["output.result_file.mode"] = mode_var
        self.editor_choice_maps["output.result_file.mode"] = RESULT_FILE_MODES
        box = ttk.Combobox(holder, textvariable=mode_var, values=tuple(RESULT_FILE_MODES),
                           state="readonly", width=12)
        box.grid(row=0, column=0, sticky="ew")

        name_var = tk.StringVar(value=single_line_text("" if raw in ("+", "-") else raw))
        sanitize_single_line(name_var)
        self.editor_vars["output.result_file.name"] = name_var
        entry = ttk.Entry(holder, textvariable=name_var, width=30)
        entry.grid(row=0, column=1, sticky="ew", padx=(8, 0))

        def sync_mode(*_args):
            """只有「自定义」才显示文件名输入框；其余模式隐藏并清空该框。

            清空是为了让保存逻辑只依赖模式（见 _editor_config）：避免用户先填了名字、
            又切回随机名之后，那个残留名字被误当作生效值。
            """
            if mode_var.get() == "自定义":
                entry.grid()
            else:
                entry.grid_remove()
                name_var.set("")
        mode_var.trace_add("write", sync_mode)
        sync_mode()
        return box

    def _selected_charset_types(self):
        selected={code for code,var in self.charset_type_vars.items() if var.get()}
        # Preserve imported order and duplicate entries: charset order affects enumeration.
        return [code for code in self.charset_type_order if code in selected]+[
            code for code in self.charset_type_vars if code in selected and code not in self.charset_type_order]

    def _refresh_charset_types(self, _event=None):
        try:
            scl = _parse_charset_width(self.editor_vars['character_set.single_char_length'].get())
        except ValueError:
            return
        if self.charset_type_vars and scl == self.charset_width:
            return
        if self.charset_type_vars:
            self.charset_selections[self.charset_width]=self._selected_charset_types()
        options=CHARSET_TYPES.get(scl, {'自定义字符':1,'Unicode 区间':2})
        self.charset_width=scl
        self.charset_type_order=list(self.charset_selections.get(scl,[next(iter(options.values()))]))
        for widget in self.charset_types_frame.winfo_children():widget.destroy()
        self.charset_type_vars={}
        for index,(label,code) in enumerate(options.items()):
            variable=tk.BooleanVar(value=code in self.charset_type_order)
            self.charset_type_vars[code]=variable
            self._checkbutton(self.charset_types_frame,label,variable).grid(row=index//2,column=index%2,sticky='w',padx=(0,12),pady=3)
            variable.trace_add('write',lambda *_:self._refresh_charset_inputs())
        self._refresh_charset_inputs()

    def _refresh_charset_inputs(self):
        options=CHARSET_TYPES.get(self.charset_width, {'自定义字符':1,'Unicode 区间':2})
        selected=set(self._selected_charset_types())
        custom=any(code in selected and label.startswith('自定义') for label,code in options.items())
        unicode=any(code in selected and label=='Unicode 区间' for label,code in options.items())
        self.charset_custom_frame.grid() if custom else self.charset_custom_frame.grid_remove()
        self.charset_unicode_frame.grid() if unicode else self.charset_unicode_frame.grid_remove()

    def _import_flex_file(self, mode='lines'):
        path = filedialog.askopenfilename(parent=self.editor, title='选择 UTF-8 字符集文件',
            filetypes=[('文本文件', '*.txt'), ('所有文件', '*.*')])
        if not path:
            return
        try:
            from .flex import file_bytes
            text = Path(path).read_text(encoding='utf-8-sig')
            entries = text.splitlines() if mode == 'lines' else list(text.replace('\r', '').replace('\n', ''))
            if not entries or not entries[0]:
                raise ValueError('文件必须每行一个非空、等字节长度的单元')
            cs = {'single_char_length': len(entries[0].encode('utf8')), 'file': str(Path(path).resolve()), 'file_format': mode}
            file_bytes(cs)
            families = json.loads(self.editor_vars['flex.character_sets'].get())
            name = simpledialog.askstring('字符集族名字', '在格式中引用的名字：', initialvalue=Path(path).stem, parent=self.editor)
            if not name:
                return
            if name in families:
                raise ValueError('该族名已存在，请使用新的名字')
            families[name] = cs
            self.editor_vars['flex.character_sets'].set(json.dumps(families, ensure_ascii=False, indent=2))
            self.flex_enabled_var.set(True)
        except Exception as exc:
            messagebox.showerror('无法导入字符集', str(exc), parent=self.editor)

    def _editor_config(self) -> dict:
        """把编辑器界面上的所有输入汇总成一份完整配置（不落盘）。

        以打开编辑器时的副本 self.editor_cfg 为基底（保留 UI 不管理的字段），
        只覆盖界面上真正编辑过的项：
          - 标量字段经 self.editor_vars 读取，键名就是 config_schema 的 config_path；
          - 枚举模式等下拉框走 editor_choice_maps 映射回数值/字符串；
          - 前后缀由 _affix_editor_data() 统一读回；
          - mode=1（顺序枚举）时把每个前缀的区间写成 prefix_ranges（count 恒为 1），
            其它模式则移除该键，避免残留旧的按前缀区间影响引擎行为；
          - 自定义字符内容若用户没改过（仍等于打开时的初值），直接沿用原始对象，
            这样数字列表等非字符串写法不会被文本框转成字符串而丢失类型。
        """
        cfg = copy.deepcopy(self.editor_cfg)
        def integer(key):
            return int(self.editor_vars[key].get().strip())
        # 原样保存首尾空格（游戏里确实可能带空格）；看不见的控制字符在控件写入时就已经
        # 丢掉，这里再兜一次，保证落盘的值干净。
        self._set_cfg_value(cfg, "team_name", single_line_text(self.editor_vars["team_name"].get()))
        for key in ("threads.worker_threads", "enumeration.variable_length"):
            self._set_cfg_value(cfg, key, integer(key))
        mode = self.editor_choice_maps["enumeration.mode"][self.editor_vars["enumeration.mode"].get()]
        self._set_cfg_value(cfg, "enumeration.mode", mode)
        prefix_order = "sequential" if mode == 1 else self.editor_choice_maps["enumeration.prefix_order"][self.editor_vars["enumeration.prefix_order"].get()]
        cfg["enumeration"]["ranges"] = [{"start": integer("range.start"), "end": integer("range.end")}]
        prefixes, suffixes = self._affix_editor_data()
        # 兜底：即使有路径绕过控件的写入清洗（旧配置、代码赋值），落盘前也不留看不见的
        # 控制字符 —— 它们是引擎参数协议与结果文件的分隔符（见 main._check_name_text）。
        cfg["prefixes"] = [{"name": single_line_text(name)} for name, _, _ in prefixes]
        cfg["suffixes"] = [{"name": single_line_text(name)} for name in suffixes] or [{"name": "+"}]
        if mode == 1:
            cfg["enumeration"].pop("prefix_order", None)
        else:
            cfg["enumeration"]["prefix_order"] = prefix_order
        if prefix_order == "sequential":
            # 按前缀顺序遍历：全局区间（上面 ranges 那两格）是总控制器，前缀区间只是布局。
            # 用户填什么就存什么，程序不替用户改写 start/end，也不因为"都填一样"就
            # 偷偷收进全局区间（见 pbb/sequential.py 的约定）。
            cfg["enumeration"]["prefix_ranges"] = [
                {"count": 1, "start": int(str(start).strip()), "end": int(str(end).strip())}
                for _, start, end in prefixes
            ]
        else:
            cfg["enumeration"].pop("prefix_ranges", None)
        cs = cfg["character_set"]
        cs["single_char_length"] = _parse_charset_width(self.editor_vars["character_set.single_char_length"].get())
        cs["types"] = self._selected_charset_types()
        if not cs["types"]:raise ValueError('请至少选择一种字符类型。')
        custom_text=self.editor_vars["character_set.custom_values"].get()
        if custom_text==self.charset_custom_initial:
            cs['custom_values']=copy.deepcopy(self.charset_custom_original)
        else:
            cs['custom_values']=json.loads(custom_text) if custom_text.strip().startswith('[') else custom_text
        options=CHARSET_TYPES.get(cs['single_char_length'], {'自定义字符':1,'Unicode 区间':2})
        unicode_code=options.get('Unicode 区间')
        if unicode_code in cs['types']:
            ranges = []
            for line_no, line in enumerate(self.charset_unicode_text.get('1.0', 'end').splitlines(), 1):
                if not line.strip():
                    continue
                where = f'Unicode 区间第 {line_no} 行'
                tokens = line.split('-')
                if len(tokens) != 2 or not all(token.strip() for token in tokens):
                    raise ValueError(f'{where}应为「开始-结束」。')
                try:
                    start, end = (_parse_unicode_endpoint(token.strip()) for token in tokens)
                except ValueError as exc:
                    raise ValueError(f'{where}：{exc}') from exc
                if start > end:
                    raise ValueError(f'{where}的起始码点不能大于结束码点。')
                if start <= 0xDFFF and end >= 0xD800:
                    raise ValueError(f'{where}不能包含代理码点 U+D800 至 U+DFFF。')
                ranges.append({'start': start, 'end': end})
            if not ranges:
                raise ValueError('请选择至少一段 Unicode 区间。')
            cs['unicode_ranges'] = ranges
        for family in FAMILIES:
            cfg["collection"][f"min_{family}"] = integer(f"collection.min_{family}")
        for family in ("cp", "fp", "wc", "fs", "pj"):
            cfg["collection"][f"ptt_{family}"] = integer(f"collection.ptt_{family}")
        # score_list 由界面自动维护（见 _effective_score_list）：用户在某族上填了正阈值，
        # 就说明该族要被计算，不必再去手改这一串族名。同步回输入框，让界面显示真实结果。
        cfg["collection"]["score_list"] = self._effective_score_list(cfg)
        self.editor_vars["collection.score_list"].set(cfg["collection"]["score_list"])
        cfg["collection"]["score_mode"] = self.editor_choice_maps["collection.score_mode"][self.editor_vars["collection.score_mode"].get()]
        cfg["collection"]["collect_mode"] = self.editor_choice_maps["collection.collect_mode"][self.editor_vars["collection.collect_mode"].get()]
        cfg['collection'].pop('special_thresholds', None)
        # 结果文件：模式决定写 "+"/"-"，自定义模式写用户填的文件名。
        # 注意这里**不做** _resolve_result_file 展开 —— 展开发生在运行/保存时，
        # 这样配置文件里保留的是"+"/"-"这种意图，而不是某一次随机出来的具体文件名
        # （否则每次保存都会把配置改写成新的时间戳，且 resume 会找不到上次的文件）。
        result_mode = self.editor_vars["output.result_file.mode"].get()
        if result_mode == "自定义":
            custom = self.editor_vars["output.result_file.name"].get().strip()
            cfg["output"]["result_file"] = custom or "-"   # 没填就退回时间戳，避免产生空文件名
        else:
            cfg["output"]["result_file"] = self.editor_choice_maps["output.result_file.mode"][result_mode]
        cfg["output"]["output_xp"] = self.editor_choice_maps["output.output_xp"][self.editor_vars["output.output_xp"].get()]
        cfg["output"]["log_output"] = int(self.editor_vars["output.log_output"].get())
        cfg["output"]["speed_output"] = int(self.editor_vars["output.speed_output"].get())
        if getattr(self, 'flex_enabled_var', None) is not None:
            if self.flex_enabled_var.get():
                from .flex import normalize_config
                cfg['character_sets'] = json.loads(self.editor_vars['flex.character_sets'].get())
                cfg['format'] = json.loads(self.editor_vars['flex.format'].get())
                cfg = normalize_config(cfg)
                cfg.pop('character_set', None)
            else:
                cfg.pop('format', None)
                cfg.pop('character_sets', None)
        return cfg

    def _effective_score_list(self, cfg: dict) -> str:
        """返回评分族列表；用户清空该栏时保留空值，否则补全有正阈值的族。

        **为什么要在界面层做这件事**：编辑器上每一族都有「最低 XX」输入框，用户在某族上
        填了非零阈值，意思就是"我要算这一族"。但校验规则要求「阈值 >0 ⇒ 该族必须在
        score_list 里」（否则设了阈值却不计算，门控形同虚设），于是用户会被一个看不见的
        内部约束拦住 —— 还得自己去手改 ``score_list`` 那串族名。这是把内部一致性的负担
        推给了用户，所以改由界面维护。

        规则：
          - 用户已写的族名做归一（``rh`` → ``fs``、丢弃无法识别的项、去重）；
          - 再把「正阈值（``min_*`` 或 ``ptt_*``）却没在列表里的族」补进来；
          - 结果统一按 FAMILIES 的规范顺序排列 —— 与引擎的输出列序一致，便于阅读比对，
            也不影响计算（引擎本来就不看这串名字的顺序）；
          - 要真正停算某族，把它的阈值改回 0 再把它从这串里删掉即可。
        """
        collection = cfg.get("collection", {})
        normalized = _normalize_score_list(self.editor_vars["collection.score_list"].get())
        if not normalized:
            return ''
        for family in FAMILIES:
            thresholds = (collection.get(f"min_{family}", 0), collection.get(f"ptt_{family}", 0))
            if any(isinstance(value, int) and value > 0 for value in thresholds):
                if family not in normalized:
                    normalized.append(family)
        return ",".join(family for family in FAMILIES if family in normalized)

    def _use_default_scores(self):
        """「使用默认评分」：把界面设置里的默认评分阈值填回「评分」页。

        只覆盖**评分阈值**（`collection`），字符集/前缀/枚举范围这些"这份配置自己的
        东西"保持不动。填完仍需点「保存」才落盘。
        """
        defaults = load_ui_settings().get("collection")
        if not isinstance(defaults, dict) or not defaults:
            messagebox.showinfo(
                "没有默认评分",
                f"settings/{UI_SETTINGS_NAME} 里没有记录默认评分阈值。\n"
                "先在「评分」页设好阈值，再点「设为默认评分」。",
                parent=self.editor)
            return
        applied = []
        for key, value in defaults.items():
            config_key = f"collection.{key}"
            var = self.editor_vars.get(config_key)
            if var is None:
                continue
            if key == 'collect_mode' and value == 2:
                value = 0
            if key == 'score_list' and isinstance(value, list):
                value = ','.join(map(str, value))
            options = self.editor_choice_maps.get(config_key)
            if options is not None:
                # 下拉框（评分模式/收集模式）里存的是**显示文案**，不能直接塞原值：
                # 旧写法 var.set("all") 会让框里显示成 "all"，保存时又反查不到选项
                # （_editor_config 用 editor_choice_maps[显示文案] 取回数值）。
                label = next((name for name, code in options.items() if str(code) == str(value)), None)
                if label is None:
                    continue
                var.set(label)
            else:
                var.set(str(value))
            applied.append(key)
        self.status_var.set(f"已把默认评分填回「评分」页（{len(applied)} 项）；点「保存」后生效")

    def _save_as_default_scores(self):
        """「设为默认评分」：把「评分」页的阈值记为默认值。

        只写 `settings/ui_settings.json` 的 ``collection``（新配置的默认评分阈值）；
        「打开界面默认加载哪个文件」由选择器的「设为启动默认」负责，两者互不影响。
        """
        try:
            cfg = self._editor_config()
            _validate_config(cfg)
        except Exception as exc:
            messagebox.showerror("无法设为默认评分", str(exc), parent=self.editor)
            return
        if not messagebox.askyesno(
                "设为默认评分",
                "把当前「评分」页的阈值记为默认值？\n\n"
                "以后「编辑新配置」会用这套阈值，「使用默认评分」也读它。",
                parent=self.editor):
            return
        settings = load_ui_settings()
        settings["collection"] = dict(cfg.get("collection") or {})
        try:
            save_ui_settings(settings)
        except OSError as exc:
            messagebox.showerror("无法保存界面设置", str(exc), parent=self.editor)
            return
        self.status_var.set("已记为默认评分（新配置与「使用默认评分」都读它）")

    def _save_editor(self, start=False, name: str | None = None):
        """保存编辑器内容到 **一个** 目标文件。

        目标名的确定顺序：
          1. 显式传入的 ``name``（配置选择器/主窗口输入框给的）——缺扩展名时补 .toml，
             只取文件名部分，目录固定为 config/；
          2. 否则用编辑器顶部输入框里的名字；
          3. 再否则保留当前配置文件的文件名。

        保存前统一走 _validate_config；一一对应模式（mode 4）下前后缀数量不等时先弹确认框
        （_confirm_affix_mismatch），因为缺口会被取模循环或多出的后缀静默吞掉。
        任何失败都只弹窗不改状态，保证编辑器里的未保存内容不丢。
        """
        try:
            cfg = self._editor_config()
            if not start:
                _show_config_warnings(cfg, self.editor)
            _validate_config(cfg)
            if not self._confirm_affix_mismatch(cfg):
                return
            raw = (name if name is not None else self.editor_name_var.get()).strip()
            if not raw:
                raw = os.path.basename(self.config_var.get().strip())
            raw = os.path.basename(raw.replace("\\", "/"))
            if not raw:
                raise ValueError("请先填写配置文件名。")
            if not os.path.splitext(raw)[1]:
                raw += ".toml"
            target = os.path.join(CONFIG_DIR, raw)
            previous = getattr(self, '_editor_save_path', None)
            same_file = previous is not None and os.path.normcase(os.path.abspath(previous)) == os.path.normcase(os.path.abspath(target))
            if os.path.exists(target) and not same_file:
                if not messagebox.askyesno('确认覆盖配置', f'「{raw}」已存在，是否覆盖？', parent=self.editor):
                    return
            save_config(target, cfg)
        except Exception as exc:
            messagebox.showerror("无法保存配置", str(exc), parent=self.editor)
            return
        self._set_config_path(target)
        self._editor_save_path = target
        self.editor_name_var.set(os.path.basename(target))
        self.editor_cfg = cfg
        self._sync_config_controls(cfg)
        self.status_var.set(f"已保存 {os.path.basename(target)}")
        if start:
            self._close_editor()
            self._start()
            return
        # 保存成功后给出明确反馈并让用户选去向（继续编辑 / 退出编辑）。
        # 只有确实存在一个活着的编辑器窗口时才弹（单测会直接调本方法，没有真窗口）。
        if self.editor is not None and self.editor.winfo_exists():
            if not ask_continue_editing(self.editor, os.path.basename(target)):
                self._close_editor()

    def _confirm_affix_mismatch(self, cfg, *, start=False):
        if cfg.get("enumeration", {}).get("mode") != 4:
            return True
        np = len(cfg.get("prefixes", ['+']))
        ns = len(cfg.get("suffixes", ['+']))
        if np == ns:
            return True
        detail = "后缀不足，将按下标取模循环使用后缀。" if ns < np else "后缀多于前缀，多出的后缀不会参与配对。"
        action = '启动' if start else '保存'
        return messagebox.askyesno(
            "一一对应：前后缀数量不匹配",
            f"前缀 {np} 条，后缀 {ns} 条。\n配对以 {np} 条前缀为准。\n{detail}\n\n仍要继续{action}吗？",
            parent=self if start else self.editor,
        )

    def _config_path(self) -> str:
        """由界面上的文件名解析出完整路径（目录固定为 CONFIG_DIR）。

        输入框允许用户直接手打文件名，所以这里做两件事：
          - 只取文件名部分，避免用户粘进整条路径后拼出奇怪的结果；
          - 缺扩展名时补上默认的 ``.toml``，与新建配置的保存格式一致。
        """
        raw = self.config_name_var.get().strip()
        name = os.path.basename(raw.replace("\\", "/")) if raw else ""
        if not name:
            return ""
        if not os.path.splitext(name)[1]:
            name += ".toml"
        return os.path.join(CONFIG_DIR, name)

    def _set_config_path(self, path: str):
        """同时更新内部路径与界面文件名。"""
        self.config_var.set(path)
        self.config_name_var.set(os.path.basename(path))

    @staticmethod
    def _charset_size(cs: dict) -> int:
        """字符集大小 = **枚举基数**，按 ``types`` 逐个累加（与引擎口径一致）。

        **为什么不能按 custom_values 的字节数算**：``types`` 里除「自定义字符」以外的
        类型各自带自己的字符表 —— 1 字节下 type 1/2/3 分别是数字 / 小写英文 / 大写英文，
        与 custom_values 毫无关系。曾经只用 custom_values 的字节长度估算，
        于是 ``types=[1,2,3]``（数字+小写+大写 = 62）被算成了 custom_values 里
        30 个汉字对应的字节数（92），完全算错了对象。

        口径与 engine.py 的 _build_charset 一致：同一 scl 下各类型依次拼接、不去重。
        类型码含义见 engine.py 的 docstring（1 字节: 1数字/2小写/3大写/4,5自定义）。
        内置多字节表与 Unicode 区间直接复用引擎构建，避免漏算或维护两套表；
        简单字符集仍在本地计算，未构建原生扩展时也能显示。
        """
        scl = int(cs.get("single_char_length", 0) or 0)
        if scl < 1:
            return 0
        if 'file' in cs:
            from .flex import file_bytes
            return len(file_bytes(cs)) // scl
        local_types = {1: (1, 2, 3, 4, 5), 2: (7,), 3: (7,), 4: (2,)}.get(scl, (1,))
        if any(t not in local_types for t in cs.get("types", []) or []):
            raw = bytes.fromhex(engine_runner._build_charset(cs))
            return len(raw) // scl
        custom = cs.get("custom_values")
        if isinstance(custom, str):
            custom_bytes = custom.encode("utf-8")
        elif isinstance(custom, list):
            try:
                custom_bytes = bytes(int(v) & 0xFF for v in custom)
            except (TypeError, ValueError):
                custom_bytes = b""
        else:
            custom_bytes = b""
        buf = bytearray()
        for t in cs.get("types", []) or []:
            if scl == 1:
                if t == 1:
                    buf.extend(b"0123456789")
                elif t == 2:
                    buf.extend(b"abcdefghijklmnopqrstuvwxyz")
                elif t == 3:
                    buf.extend(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ")
                elif t in (4, 5):
                    buf.extend(custom_bytes)
            elif scl in (2, 3):
                if t == 7:
                    buf.extend(custom_bytes)
            elif scl == 4:
                if t == 2:
                    buf.extend(custom_bytes)
            elif t == 1:
                buf.extend(custom_bytes)
        return len(buf) // scl

    def _config_summary(self, cfg: dict) -> dict:
        """取配置表格要显示的各列。

        字段口径与引擎一致：
          - 前缀数量：``prefixes`` 条数；
          - 变量长度：``enumeration.variable_length``（枚举单元的位数）；
          - 单字符字节数：``character_set.single_char_length``（每个枚举单元的字节宽度）；
          - 字符集大小：枚举基数（见 _charset_size）；
          - 已测数量：已扫描候选数 ÷ 10^12（单位 T），保留 3 位有效数字。
            "已扫描"取 ``ranges[0].start`` —— 它正是「自动更新 start」不断推进的量，
            启用该功能后这个数会随每次测号增长。
        """
        en = cfg.get("enumeration", {}) or {}
        cs = cfg.get("character_set", {}) or {}
        scl = int(cs.get("single_char_length", 0) or 0)
        start = int(((en.get("ranges") or [{}])[0]).get("start", 0) or 0)
        summary = {
            "prefixes": len(cfg.get("prefixes", []) or []),
            "variable_length": en.get("variable_length", 0),
            "single_char_length": scl,
            "charset_size": self._charset_size(cs),
            "tested": start / 1e12,
        }
        if 'format' in cfg:
            from .flex import normalize_config
            normalized = normalize_config(cfg)
            families = cfg['character_sets']
            summary['prefixes'] = len(normalized['prefixes'])
            summary['variable_length'] = normalized['enumeration']['variable_length']
            summary['single_char_length'] = '/'.join(str(cs['single_char_length']) for cs in families.values())
            summary['charset_size'] = '/'.join(str(self._charset_size(cs)) for cs in families.values())
        return summary

    def _advance_config_start(self, *, final=True):
        """「自动更新 start」：只推进**全局** ``enumeration.ranges[0].start``。

        新口径（见 pbb/sequential.py）：全局区间是唯一的总控制器，`start` 表示
        "总量里已经测过多少"；各前缀的 ``prefix_ranges`` 是布局，**永远不主动修改**。

        为什么基准取「续测起点」而不是配置文件里的 start：
          勾了续测时本次是从续测位置（可能远大于配置里的 start）开始扫的。
          若只按 ``配置 start + 处理量`` 回写，start 会比实际扫到的位置**落后**一截，
          下次启动就会把这中间已经扫过的区间重扫一遍。所以基准取
          ``本次实际起步位置``（``_run_effective_start``，续测时已等于续测后的 start）。

        两处细节：
          * 格式任务有连续完成检查点（``.resume``），它比"已下发量"更保守 —— 有检查点时
            用检查点折算出的全局位置，避免把乱序完成的空洞当成已完成；没有检查点时按
            ``_run_processed`` 推进。
          * 其余字段用本次运行起步时的快照 ``_run_origin``，并把结果写回磁盘；
            只写一次（``_run_start_updated``），避免停止与关窗重复累加。
        """
        if self._run_start_updated:
            return
        if not self.auto_start_var.get():
            return
        origin = self._run_origin
        path = self._run_config_path
        processed = self._run_processed
        # format 任务即使还没收到进度行，也能靠连续完成检查点证明进度，所以不因
        # processed==0 直接退出；其它模式没有检查点，0 处理量意味着没东西可推进。
        if not origin or not path or (processed <= 0 and 'format' not in origin):
            return
        try:
            cfg = copy.deepcopy(origin)
            expected = getattr(self, '_run_last_saved_config', None)
            if isinstance(expected, dict) and load_config(path) != expected:
                raise ValueError('配置在运行中被修改，保留磁盘配置，请使用 Resume 恢复检查点')
            if isinstance(expected, dict):
                disk_cfg = copy.deepcopy(expected)
            else:
                disk_cfg = cfg
            ranges = disk_cfg.get("enumeration", {}).get("ranges") or []
            if not ranges:
                return
            advanced = None
            result_file = getattr(self, '_run_result_file', None)
            if 'format' in cfg and result_file:
                from .main import _try_resume
                resumed = _try_resume(cfg, result_file, out_dir=RESULT_ROOT)
                if resumed is not None:
                    advanced = int(resumed[0]["enumeration"]["ranges"][0].get("start", 0) or 0)
            if advanced is None and 'format' in cfg:
                return
            if advanced is None:
                advanced = self._run_effective_start + processed
            end = ranges[0].get("end", -1)
            if sequential.is_prefix_sequential(disk_cfg):
                try:
                    _, bound = sequential.global_bounds(disk_cfg)
                    end = bound
                except Exception:
                    pass
            if end not in (-1, None):
                advanced = min(advanced, int(end))
            if advanced <= ranges[0].get("start", 0):
                return
            ranges[0]["start"] = int(advanced)
            save_config(path, disk_cfg)
            self._run_last_saved_config = copy.deepcopy(disk_cfg)
            self._run_progress_warning = None
            if final:
                self._run_start_updated = True
            self.status_var.set(f"已更新 {os.path.basename(path)} 的全局 start（→{ranges[0]['start']}）")
        except Exception as exc:
            # 回写失败不能影响停止流程，只在状态栏提示
            self._run_progress_warning = f"更新 start 失败：{exc}"
            self.status_var.set(self._run_progress_warning)

    def _save_session_progress(self):
        """Session query may be cancelled: save without finalizing this run."""
        if self.running:
            self._advance_config_start(final=False)

    def _periodic_progress_save(self):
        """Every 30 seconds mirror a safe flex frontier into the selected config."""
        now = time.monotonic()
        if now < self._next_progress_save:
            return
        self._next_progress_save = now + 30
        origin = self._run_origin or {}
        # Only a contiguous checkpoint proves that advancing cannot skip holes.
        if self.running and 'format' in origin and origin.get('enumeration', {}).get('mode') == 1:
            self._advance_config_start(final=False)

    def _open_editor_for(self, path: str):
        """打开编辑器并载入指定配置文件（供配置选择器调用）。"""
        if self._pending_editor_cfg is not None:
            self._open_editor(draft_path=path)
            return
        self._set_config_path(path)
        self._open_editor()

    def _open_config_selector(self):
        """打开「配置选择」对话框（模态，同一时刻只允许一个）。"""
        # 防御性护栏：即便 grab 失效（某些窗口管理器/SHELL 组合下会发生），
        # 也不允许再开第二个选择器。
        existing = getattr(self, "_config_selector", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_force()
            return
        # 再保险一层：禁用主窗口的「选择」按钮。grab_set 已经拦截鼠标，
        # 但键盘（Tab 到按钮后按空格）在某些情况下仍能触发，禁用可彻底堵住。
        self.config_select_button.configure(state="disabled")
        try:
            dialog = ConfigSelector(self)
            self._config_selector = dialog
            self.wait_window(dialog)
        finally:
            self._config_selector = None
            self.config_select_button.configure(state="normal")

    def _close_editor(self):
        if self.editor and self.editor.winfo_exists():
            self.editor.destroy()
        self.editor = None

    def _apply_range_end(self, cfg: dict) -> None:
        """把主窗口「预计总量」这一格落到**全局**区间上（所有模式都生效）。

        全局区间是唯一的总控制器（见 pbb/sequential.py）：顺序模式下它表示"所有前缀
        总量"的坐标上界，`-1` = 全部。**前缀区间一个字都不动** —— 它们只是布局。

        以前这里只对 format 配置生效，普通/顺序配置在界面上改「预计总量」毫无作用；
        上一版还会把"每个前缀都一样"的 prefix_ranges 收成全局区间，同样违反"绝不修改
        前缀区间"的约定，这次一并去掉。
        """
        raw = self.range_var.get().strip()
        try:
            end = int(raw)
        except (TypeError, ValueError):
            raise ValueError('预计总量必须为整数，-1 表示全部') from None
        en = cfg.setdefault("enumeration", {})
        ranges = en.get("ranges") or [{"start": 0, "end": -1}]
        en["ranges"] = ranges
        if end != -1 and not ranges[0].get("start", 0) <= end < 2**64:
            raise ValueError('预计总量必须在已测数量到 2^64-1 之间，或填 -1')
        ranges[0]["end"] = end

    # 启动线程低于「自动值 × 这个比例」时先问一句（见 _confirm_thread_count）。
    LOW_THREAD_RATIO = 0.75

    def _confirm_thread_count(self) -> bool:
        """启动前确认线程数：低于自动值的 75% 时询问一次，返回是否继续。

        **为什么问**：``-1``（自动）算出来的是这块 CPU 的并行度上限；手工填一个明显
        更小的数，通常意味着"想省电"或"以为多了会抢资源"，但代价是测号时间成倍增加，
        autotune 也测不准（候选数不足线程数 × 100 万时线程跑不满，``speed`` 偏低）。
        这里只提醒、不改用户填的值：选「是」照原样启动，选「否」直接取消。

        边界：正好 75% 不提示（要求"低于"）；``-1`` 解析成自动值本身，也不提示。
        """
        try:
            requested = int(str(self.threads_var.get()).strip() or -1)
        except (TypeError, ValueError):
            return True                      # 非法值留给 _start 里的范围校验报错
        try:
            effective = resolve_threads(requested)
        except ValueError:
            return True
        auto = available_threads()
        if auto <= 0 or effective >= auto * self.LOW_THREAD_RATIO:
            return True
        percent = effective * 100 // max(1, auto)
        return bool(messagebox.askyesno(
            "线程数偏低",
            f"启动线程低于总线程数的 75%，是否继续启动？\n\n"
            f"当前：{effective} / {auto} 线程（{percent}%）",
            parent=self))

    def _start(self):
        """校验界面输入并启动一次测号任务（图形监控器入口）。

        流程：读配置 → 校验 → 可选续测 → 组装 task → 锁定启动参数 → 交给后台线程。
        这里只做「启动瞬间」的参数拍板：启动线程、预计总量、结果文件取自界面，
        之后就锁住不再允许改（活跃线程仍可在运行中调整，见 _apply_runtime_threads）。
        任何异常都弹窗提示且不进入运行态。
        """
        if self.running:
            return
        resume = self.resume_var.get()
        rebuild = self.rebuild_var.get()
        try:
            requested_threads = resolve_threads(int(self.threads_var.get()))
            if not self._confirm_thread_count():
                self.status_var.set("已取消启动：启动线程低于总线程数的 75%")
                return
            config_path = self._config_path()
            if not config_path:
                raise ValueError('请先选择或新建配置文件。')
            cfg = load_config(config_path)
            self._run_last_saved_config = copy.deepcopy(cfg)
            _show_config_warnings(cfg, self)
            _validate_config(cfg)
            self._apply_range_end(cfg)
            if not self._confirm_affix_mismatch(cfg, start=True):
                self.status_var.set("已取消启动")
                return
            self._run_result_file = _resolve_result_file(self._selected_result_file())
            # 格式顺序任务使用连续完成检查点；旧配置保留命中反推语义。
            if resume:
                if cfg['enumeration']['mode'] != 1:
                    raise ValueError('续测仅支持顺序枚举，请切换枚举模式或取消勾选续测。')
                from .main import _try_resume
                resumed = _try_resume(cfg, self._run_result_file, out_dir=RESULT_ROOT)
                if resumed is not None:
                    cfg = resumed[0]
                    _validate_config(cfg)
                else:
                    messagebox.showwarning('续测提示', '没有找到可用的续测位置，将从配置中的已测数量开始。', parent=self)
            # 记下本次运行的基准：起步时的 config 快照 + **实际**起步位置。
            # 续测生效时 cfg 已被改写，所以这行必须放在续测之后。
            # 结束/停止/关窗时按「续测起点 + 本次处理量」回写，见 _advance_config_start。
            self._run_origin = copy.deepcopy(cfg)
            self._run_config_path = config_path
            self._run_effective_start = int(
                ((cfg.get("enumeration", {}).get("ranges") or [{}])[0]).get("start", 0) or 0)
            self._run_processed = 0
            self._run_progress_warning = None
            # 每测 0.01T 就把 start 往前推一次（见 autostart）：首个阈值从 0.01T 起算。
            self._start_advance_mark = autostart.STEP
            self._run_start_updated = False
            task = _build_task_config(copy.deepcopy(cfg))
            task["n_threads"] = requested_threads
            range_end = int(self.range_var.get())
            # 界面上的 -1 表示「无上界」：转成 u64 上限，而不是一个有限任务。
            task["range_R"] = 2**64 - 1 if range_end == -1 else range_end
            # ui_mode 让引擎额外维护 Top 5 并回传排行榜；不依赖 output_xp。
            task["ui_mode"] = True
            # 监控器需要进度与速度行来驱动界面显示。
            task["output_log"] = 1
            task["output_speed"] = 1
            self.families = self._families_from_task(task)
            self.boards = {family: [] for family in self.families}
            # 新任务的首条进度到达前，不沿用上一轮的总量触发挂件高亮。
            self.stat_vars.get("count").set("0")
            if self.desktop_widget:
                self.desktop_widget.reset()
            self.expanded_families.clear()
            self._render_score_boxes(self.families)
            self._write_runtime_threads(requested_threads)
        except Exception as exc:
            messagebox.showerror("无法启动", str(exc))
            return
        self.running = True
        self.stop_requested = False
        self.rebuild_requested = rebuild
        self.runtime_thread_limit = task["n_threads"]
        self.runtime_active_threads = self.runtime_thread_limit
        self.runtime_threads_var.set(str(self.runtime_thread_limit))
        self._set_threads_controls_enabled(True, self.runtime_thread_limit)
        self.start_threads_spinbox.configure(state="disabled")
        self.resume_checkbutton.configure(state="disabled")
        self.rebuild_checkbutton.configure(state="disabled")
        # 运行中锁住本次的保存策略，多族顺序任务还会定期回写安全检查点。
        self.auto_start_checkbutton.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status_var.set("正在构建并启动普通引擎...")
        threading.Thread(target=self._launch, args=(task,), daemon=True).start()

    def _launch(self, task: dict):
        """后台线程：按需编译 UI 引擎，然后启动它并把 stderr 逐行投递给界面。

        与 CLI 的关键差别：
          - 使用 pbb_ui_engine.exe（PBB_UI_ENGINE=1），只有它维护 Top 5 排行榜；
            这样终端模式的普通测号可以继续跑，不会与这里的编译目标抢文件锁。
          - 界面线程与引擎之间只通过 self.events 队列通信，不在工作线程里直接碰控件。
        """
        try:
            os.environ.pop("PBB_SRC_DIR", None)
            # pbb_core is already loaded by this Python process, so rebuilding
            # its .pyd here would fail on Windows due to the active file lock.
            if self.engine_bin is None or self.rebuild_requested:
                self.events.put(("status", "正在构建普通引擎..."))
                # 用 UI 专用可执行文件：这样终端模式的普通测号可以继续跑，
                # 不会与这里的编译目标抢同一个文件锁。
                self.engine_bin = str(paths.engine_binary(ui=True))
                if self.rebuild_requested or not _binary_is_current(self.engine_bin, engine_target="ui"):
                    if not paths.ENGINE_MAIN.is_file():
                        raise RuntimeError("缺少引擎源码，无法重新编译")
                    os.environ["PBB_BUILD_MODE"] = "native"
                    _compile_engine(verbose=False, output_path=self.engine_bin, ui_engine=True)
                self.rebuild_requested = False
            if self.stop_requested:
                self.events.put(("finished", "已停止"))
                return
            binary = self.engine_bin
            if not self.pbb_core_initialized:
                ensure_core()
            # pbb_core 的位置由 paths.BUILD_DIR 统一决定（开发仓库是 <仓库根>/build，
            # 冻结后是 _internal/build），不需要 UI 自己拼路径。
            engine_runner._pbb_core()
            self.pbb_core_initialized = True
            charset_hex = engine_runner._build_charset(task["character_set"])
            # 结果文件名必须在交给引擎之前解析：引擎只认字面文件名，"+"/"-" 的特殊含义
            # 由 Python 侧解释（见 main._resolve_result_file）。原来这里直接传原值，
            # 于是把 "-" 当成文件名，在 out/ 下产生了一个名为 "-" 的文件。
            # 空值也交给它处理（会得到时间戳名），不再另写一套默认值。
            result_file = self._run_result_file
            params = engine_runner._build_params(task, charset_hex, result_file)
            if self.stop_requested:
                self.events.put(("finished", "已停止"))
                return
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            # 输出统一落在**包根 out/**：引擎自己会拼 "out/<结果文件>"，所以工作目录取
            # 它的上一级（发布包里是 PBB/，不再埋进 source/ 或 PBBMonitor/_internal/）。
            os.makedirs(OUT_DIR, exist_ok=True)
            self.proc = subprocess.Popen([binary], cwd=RESULT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                         creationflags=creationflags)
            if self.stop_requested:
                self.proc.terminate()
            self.events.put(("status", "普通引擎正在运行"))
            assert self.proc.stdin is not None
            try:
                self.proc.stdin.write(params)
                self.proc.stdin.close()
            except BrokenPipeError:
                pass
            assert self.proc.stderr is not None
            diagnostic = None
            for line in self.proc.stderr:
                line = line.strip()
                if line.startswith("[engine] ERROR:"):
                    diagnostic = line
                if line.startswith("[engine] WARNING:"):
                    self.events.put(("warning", line))
                self.events.put(("line", line))
            code = self.proc.wait()
            if code and not self.stop_requested:
                detail = f"引擎异常退出（代码 {code}）。"
                if diagnostic:
                    detail += f"\n{diagnostic}"
                self.events.put(("error", detail))
            else:
                self.events.put(("finished", "已停止" if self.stop_requested else "已完成"))
        except BaseException as exc:
            if self.stop_requested:
                self.events.put(("finished", "已停止"))
            else:
                self.events.put(("error", str(exc) or "普通引擎构建或启动失败"))

    @staticmethod
    def _thread_control_path() -> str:
        """运行期「活跃线程」控制文件的路径。

        引擎在工作期间轮询 out/.threads；UI 改写它即可在不重启引擎的前提下
        调整工作线程数（每个工作线程在当前 chunk 完成后才响应）。
        """
        return os.path.join(OUT_DIR, ".threads")

    def _write_runtime_threads(self, count: int):
        """原子地发布当前活跃线程上限，供运行中的引擎读取。

        先写临时文件再 os.replace：引擎可能随时读取该文件，避免它读到写了一半的内容。
        """
        control = self._thread_control_path()
        os.makedirs(os.path.dirname(control), exist_ok=True)
        temporary = f"{control}.{os.getpid()}.tmp"
        with open(temporary, "w", encoding="ascii", newline="") as fh:
            fh.write(str(count))
        os.replace(temporary, control)

    def _clear_runtime_threads(self):
        try:
            os.remove(self._thread_control_path())
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _set_threads_controls_enabled(self, enabled: bool, limit: int = 0):
        """统一启用/禁用「活跃线程」输入框与它的应用按钮。

        两者必须同步（曾经只禁用输入框而按钮仍是可点的），所以集中到一处，
        避免以后再加控件时漏掉其中一个。
        """
        state = "normal" if enabled else "disabled"
        if enabled:
            self.runtime_threads_spinbox.configure(from_=0, to=limit, state=state)
        else:
            self.runtime_threads_spinbox.configure(state=state)
        self.apply_threads_button.configure(state=state)

    def _apply_runtime_threads(self, _event=None):
        """把「活跃线程」输入框的值写进 out/.threads，运行时实时增减 worker。

        取值 0 是**合法值**，表示暂停计算（引擎侧让所有 worker 睡下、生产者也不再投喂，
        两者都进入真正的等待而不是空转）；恢复时填回正数即可，线程不会销毁。
        因此下限是 0 而不是 1 —— 早期实现用 max(1, ...) 把 0 夹掉了，用户无法暂停。

        越界或非数字一律显示错误并还原输入框，**不静默改成别的值**：
        静默夹取会让界面显示一个用户没输入过的数字，看起来像"输入被吃了"。
        """
        if not self.running or self.runtime_thread_limit < 1:
            return
        raw = self.runtime_threads_var.get().strip()
        try:
            requested = int(raw)
        except ValueError:
            self.runtime_threads_var.set(str(self.runtime_active_threads))
            messagebox.showerror("无法调整线程", f"请输入 0 到 {self.runtime_thread_limit} 之间的整数，当前输入：{raw!r}")
            return
        if not 0 <= requested <= self.runtime_thread_limit:
            self.runtime_threads_var.set(str(self.runtime_active_threads))
            messagebox.showerror(
                "无法调整线程",
                f"活跃线程必须在 0 到 {self.runtime_thread_limit} 之间（0 = 暂停计算），当前输入：{requested}")
            return
        try:
            self._write_runtime_threads(requested)
            self.runtime_active_threads = requested
            self.runtime_threads_var.set(str(requested))
            self.status_var.set("活跃线程已暂停（0）" if requested == 0
                                else f"活跃线程已调整为 {requested}")
        except OSError as exc:
            self.runtime_threads_var.set(str(self.runtime_active_threads))
            messagebox.showerror("无法调整线程", str(exc))

    @staticmethod
    def _families_from_task(task: dict) -> list[str]:
        """把 task 的 score_list 归一成 UI 排行榜要显示的族列表。

        按配置里的书写顺序排列面板；留空时没有评分面板。
        """
        return _normalize_score_list(task.get('score_list', ''))

    def _drain_events(self):
        """主线程侧的队列消费者：把工作线程的消息刷成界面更新。

        由 Tk 的 after 循环周期性调用。两点约束：
          - 单次最多取 250 条，避免引擎刷得太快时界面长时间无法响应；
          - 排行榜重绘按 0.15 秒限流（boards_dirty + last_board_refresh），
            否则高频 UI_TOP 事件会让界面卡死。
        """
        if self.desktop_widget:
            self.desktop_widget.drain()
        for _ in range(250):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "line":
                self._handle_line(value)
            elif kind == "status":
                self.status_var.set(value)
            elif kind == "finished":
                self._set_finished(value)
            elif kind == "warning":
                messagebox.showwarning("引擎提示", value)
            elif kind == "error":
                self._set_finished("引擎错误")
                messagebox.showerror("引擎错误", value)
        if self.boards_dirty and time.monotonic() - self.last_board_refresh >= 0.15:
            self._refresh_boards()
            self.boards_dirty = False
            self.last_board_refresh = time.monotonic()
        self._periodic_progress_save()
        # Never monopolize Tk's event loop when the engine writes progress fast.
        # 用 _schedule_after 记账，关闭时才能把这些待执行回调取消掉（见 _close）。
        self._schedule_after(50 if self.running else 150, self._drain_events)

    def _handle_line(self, line: str):
        """解析引擎的一行 stderr 输出：UI_TOP 协议、进度行、计数行与 SIMD 提示。

        UI_TOP 是**成批**到达的：UI_TOP_BEGIN 开一块新榜单，随后若干 UI_TOP 行，
        最后 UI_TOP_END 才整体换上去 —— 这样界面永远不会展示只更新了一半的榜单。
        UI_TOP 的名字列是十六进制编码的 UTF-8（名字可能含制表符/换行之外任意字符），
        解码失败就丢弃该行而不是让整块榜单失败。
        其余进度字段用模块级正则从引擎日志里提取，引擎日志格式才是唯一契约。
        """
        if line.startswith("SUMMARY "):
            summary = dict(field.split('=', 1) for field in line.split()[1:] if '=' in field)
            if summary.get('contiguous', '').isdigit():
                self._run_processed = int(summary['contiguous'])
            return
        if line == "UI_TOP_BEGIN":
            self._incoming_boards = {family: [] for family in self.families}
            return
        if line == "UI_TOP_END":
            self.boards = self._incoming_boards
            self.boards_dirty = True
            return
        if line.startswith("UI_TOP\t"):
            parts = line.split("\t", 3)
            if len(parts) == 4 and parts[1] in self.families:
                try:
                    name = bytes.fromhex(parts[3]).decode("utf-8", errors="replace")
                    self._incoming_boards[parts[1]].append((int(parts[2]), name))
                except ValueError:
                    pass
            return
        match = PROGRESS_RE.search(line)
        if match:
            self.stat_vars["found"].set(match.group(1))
            self.stat_vars["elapsed"].set(f"{float(match.group(2)):.1f}s")
            self.stat_vars["overall"].set(f"{match.group(3)}T/d")
            self.stat_vars["left"].set(match.group(4))
        match = COUNT_RE.search(line)
        if match:
            self.stat_vars["count"].set(f"{match.group(1)}T")
            # 记下本次会话已处理的候选数（引擎按「已完成 task × CHUNK_SIZE」累计），
            # 供结束时推进配置里的 start（见 _advance_config_start）。
            processed = autostart.processed_from_line(line)
            if processed is not None:
                self._run_processed = processed
            # 每跨过 0.01T 就落一次盘：完全由引擎这条进度行驱动，不轮询、不占线程。
            if self._run_processed >= getattr(self, "_start_advance_mark", autostart.STEP):
                self._start_advance_mark = (
                    self._run_processed // autostart.STEP + 1) * autostart.STEP
                self._advance_config_start(final=False)
        match = CURRENT_RE.search(line)
        if match:
            self.stat_vars["realtime"].set(f"{match.group(1)}T/d")
        if line.startswith("[engine] SIMD:"):
            self.status_var.set(line)

    def _refresh_boards(self):
        """把排行榜数据重绘到各族面板：默认只显示第 1 名，展开后显示前 5 名。

        行不足 limit 时用 "-" 补齐，保证展开/收起时面板高度不跳。
        用 tk.Text 的面板要先切到 normal 才能改写内容，写完必须切回 disabled，
        否则用户可以手动编辑排行榜文本。
        """
        if self.desktop_widget:
            if any(self.boards.values()):
                self.desktop_widget.widget.refresh()
            else:
                self.desktop_widget.reset()
        for family, view in self.score_views.items():
            entries = self.boards.get(family, [])
            button = self.score_copy_buttons.get(family)
            if button is not None:
                button.configure(state="normal" if entries else "disabled")
            limit = 5 if family in self.expanded_families else 1
            if limit == 1:
                lines = [f"{score:>6}  {name}" for score, name in entries[:1]]
            else:
                lines = [f"{rank}. {score:>6}  {name}" for rank, (score, name) in enumerate(entries[:limit], 1)]
            while len(lines) < limit:
                lines.append("-")
            if isinstance(view, tk.Text):
                if view.get("1.0", "end-1c") == "\n".join(lines):
                    continue
                view.configure(state="normal")
                view.delete("1.0", "end")
                view.insert("1.0", "\n".join(lines))
                view.configure(state="disabled")
            else:
                view.configure(text=lines[0])

    def _stop(self):
        """请求停止当前运行：先温和 terminate，1.5 秒后仍未退出才强杀。

        分两步是为了让引擎有机会在当前 chunk 结束处干净退出（并写完 SUMMARY），
        直接 kill 会丢掉最后一次统计。若引擎还在编译阶段（self.proc 为 None），
        只置标志位，由工作线程在下一个检查点自行收尾。
        """
        if not self.running:
            return
        self.stop_requested = True
        self.stop_button.configure(state="disabled")
        self.status_var.set("正在停止引擎..." if self.proc else "正在取消启动...")
        # 先按当前进度推进配置里的 start：不能只等 _set_finished —— 强杀路径下工作线程
        # 可能来不及收尾，而用户点「停止」的语义就是"到此为止，记下位置"。
        self._advance_config_start(final=False)
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self._schedule_after(1500, self._force_stop, self.proc)

    def _force_stop(self, proc: subprocess.Popen):
        if proc is self.proc and proc.poll() is None:
            self.status_var.set("正在强制停止引擎...")
            proc.kill()

    def _set_finished(self, status: str):
        self.running = False
        self.stop_requested = False
        self.proc = None
        # 正常跑完 / 停止流程收尾时也推进一次；_advance_config_start 自身去重，
        # 所以和 _stop、_close 里的调用不会重复累加。
        self._advance_config_start()
        self._clear_runtime_threads()
        self.runtime_thread_limit = 0
        self.runtime_active_threads = 0
        self._set_threads_controls_enabled(False)
        self.start_threads_spinbox.configure(state="normal")
        self.resume_checkbutton.configure(state="normal")
        self.rebuild_checkbutton.configure(state="normal")
        self.auto_start_checkbutton.configure(state="normal")
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        warning = getattr(self, '_run_progress_warning', None)
        self.status_var.set(f'{status}。{warning}' if warning else status)

    def _schedule_after(self, delay_ms: int, callback, *args) -> str:
        """``after`` 的记账版本：记录 id，便于关闭时统一取消。

        **为什么必须记账**：Tk 的 ``after`` 回调在窗口销毁后**仍会被执行**，此时回调里
        引用的控件已不存在，Tk 抛 ``invalid command name "..."``。在冻结的 windowed 应用
        里这个 Tcl 错误会弹**模态错误框** —— 窗口已经消失，用户看不到它，于是主循环
        永不返回，进程一直留在任务管理器里（表现为"关了 UI 还残留 PBBMonitor"）。

        这里同时用 ``_closing`` 兜底：关闭过程中不再安排新的回调（``_drain_events``
        会在每个周期末尾重排自己，不拦就会源源不断地产生新的待执行回调）。
        """
        if self._closing:
            return ""
        after_id = self.after(delay_ms, callback, *args)
        self._after_ids.add(after_id)
        return after_id

    def _cancel_scheduled_after(self):
        """取消本窗口所有已记账、尚未执行的 ``after`` 回调。"""
        for after_id in tuple(self._after_ids):
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        self._after_ids.clear()

    def _close(self):
        """关闭主窗口：停止任务 → 结束主循环 → 销毁窗口。

        顺序与每一步的必要性（都经过实测，不是照抄惯例）：

        1. ``_closing = True``：让 ``_drain_events`` 停止自我重排。
        2. ``_cancel_scheduled_after()``：**必须取消待执行的 after 回调**。Tk 在窗口
           销毁后仍会执行已排队的 after，此时回调引用的控件已不存在，会报
           ``invalid command name "..."``。
        3. ``_stop()`` + 直接 ``kill()`` 引擎：``_stop()`` 走的是 ``terminate()`` +
           ``after(1500)`` 兜底，而窗口随即销毁、那个兜底回调不会执行；用户点关闭就该
           立刻停，不必依赖引擎自己的父进程监视（那要 1~2 秒）。
        4. ``quit()`` **再** ``destroy()``：**这一步是残留的根因**。
           实测只调 ``destroy()`` 时 ``mainloop()`` 并不返回，进程会一直留在任务管理器
           里（窗口已消失，用户看不到任何提示）；先 ``quit()`` 显式结束主循环，再
           ``destroy()`` 释放窗口，才能干净退出。
        """
        self._closing = True
        guard = getattr(self, '_session_guard', None)
        if guard is not None:
            guard.close()
        self._cancel_scheduled_after()
        # 关闭窗口也要把 start 推进（用户可能直接点 X 而不点「停止」）。
        # 这里在 _stop() 之前调用，因为 _stop() 里也会调一次；靠 _run_start_updated 去重。
        self._advance_config_start()
        self._stop()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        # quit() 结束 mainloop —— 只 destroy() 时 mainloop 不返回，进程会残留。
        try:
            self.quit()
        finally:
            self.destroy()


if __name__ == "__main__":
    Monitor().mainloop()
