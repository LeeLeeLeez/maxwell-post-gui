# -*- coding: utf-8 -*-
"""
aedt_gui.py —— Maxwell 绕组后处理 GUI（剖面电流积分 / OhmicLoss 积分）

运行环境：系统 Python 3.12（带 tkinter），**不需要** PyAEDT。
          所有 AEDT 操作以子进程方式调用 venv 里已验证过的脚本：
            扫描 / OhmicLoss  ->  aedt_gui_backend.py
            电流积分    ->  current_integral_pipeline.py

铁律（与 skill 一致）:
  1. 只操作【用户当前激活的设计】，不切工程、不切坐标系
  2. 几何类操作（剖面）必须 Non-model，否则结果文件会被清空
  3. 保存前后比对结果目录大小指纹，异常就拒绝保存

启动:
    python aedt_gui.py          # 或用 pythonw.exe 静默启动
    或双击 run_aedt_gui.bat（Windows）
    或双击 run_aedt_gui.bat
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog

# 路径解析：脚本模式 vs PyInstaller 冻结模式
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    _RES = getattr(sys, "_MEIPASS", APP_DIR)   # 打包后后端脚本解压目录
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    _RES = APP_DIR

WORKDIR = APP_DIR   # 子进程 cwd / 配置文件所在目录

def _backend(name):
    """子进程要执行的脚本路径。

    冻结模式下**不能**直接用 sys._MEIPASS 里的副本：Python 会把「脚本所在目录」
    塞进 sys.path[0]，而 _MEI 临时目录里混着打包时那个 Python 的 .pyd；
    子进程若是另一个版本的解释器，import 扩展模块就会拿到版本不符的那个，报
    "Module use of python312.dll conflicts with this version of Python"。
    → 优先用 exe 旁边真实存在的 .py；旁边没有就拷一份到干净的临时目录。
    """
    local = os.path.join(APP_DIR, name)
    if os.path.isfile(local):
        return local
    if getattr(sys, "frozen", False):
        # 旁边没有源码 → 把后端「一整组」脚本拷到干净的临时目录
        # （只拷单个文件的话，backend import aedt_env/section_cs 会找不到）
        import shutil, tempfile
        td = os.path.join(tempfile.gettempdir(), "maxwell_post_run")
        try:
            os.makedirs(td, exist_ok=True)
            for n in (name, "aedt_env.py", "section_cs.py", "indcalc_core.py"):
                src = os.path.join(_RES, n)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(td, n))
            dst = os.path.join(td, name)
            if os.path.isfile(dst):
                return dst
        except Exception:
            pass
    return os.path.join(_RES, name)


BACKEND = _backend("aedt_gui_backend.py")
PIPELINE = _backend("current_integral_pipeline.py")


def _arg_or_file(items, tag, sep=","):
    """超长批量列表自动写临时文件并以 @path 传递，防止 Windows 命令行超长报错。"""
    joined = sep.join(str(x) for x in items)
    if len(joined) > 4000:
        import tempfile
        fp = os.path.join(tempfile.gettempdir(), "aedt_gui_%s_arg.txt" % tag)
        with open(fp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(str(x) for x in items))
        return "@" + fp
    return joined

# matrix等效 tab 依赖: indcalc_core (纯 numpy 集总计算, 无 AEDT 依赖)。
# 优先用 GUI 同目录副本; 缺失时回退 maxwell_matrix 原目录。
# 回退目录：默认关闭。若 indcalc_core.py 不在 GUI 同目录，
# 用环境变量 MAXWELL_MATRIX_CORE_DIR 指向其所在目录。
# （不要把个人/公司的绝对路径写死进源码）
MX_CORE_DIR = os.environ.get("MAXWELL_MATRIX_CORE_DIR", "")
try:
    import indcalc_core as _icc
except ImportError:
    _icc = None
    if os.path.isdir(MX_CORE_DIR):
        if MX_CORE_DIR not in sys.path:
            sys.path.insert(0, MX_CORE_DIR)
        try:
            import indcalc_core as _icc
        except ImportError:
            pass
GRPC_PORT = "50051"

CONFIG_FILE = os.path.join(APP_DIR, "aedt_gui_config.json")

def load_cfg():
    """读取配置；首运行返回默认（venv python 相对 exe 目录）。"""
    default_py = os.path.join(APP_DIR, "env", "Scripts", "python.exe")
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and d.get("python"):
                return d
        except Exception:
            pass
    return {"python": default_py}

def save_cfg(d):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False

# 剖切面：界面显示 -> AEDT 平面名（XZ 面在脚本里叫 ZX）
PLANES = [("XZ（法向 Y）", "ZX"), ("YZ（法向 X）", "YZ"), ("XY（法向 Z）", "XY")]
# 复用已有剖面、又没有 I_sec_* 表达式时，标量分量取当前剖切面
PLANE_SCALAR = {"ZX": "ScalarY", "YZ": "ScalarX", "XY": "ScalarZ"}

# ---------- 主题：现代浅色（风格参考 png2bar_chat，基于 ttk 自带 clam 深度定制） ----------
PALETTE = {
    "bg": "#F5F7FA",           # 窗口底色
    "surface": "#FFFFFF",      # 卡片 / 输入框
    "border": "#E1E7EF",       # 边框 / 分隔线
    "text": "#1F2937",         # 主文字
    "muted": "#6B7280",        # 次要文字
    "accent": "#2563EB",       # 主色
    "accent_hover": "#1D4ED8",
    "accent_soft": "#E8F0FE",  # 选中底色
    "danger": "#EF4444",
    "ok": "#16A34A",
    # 左侧竖排菜单
    "menu_bg": "#FBFBFD",      # 菜单底色（比内容区略深一点）
    "menu_fg": "#475569",      # 菜单文字
    "menu_hover": "#F1F5F9",   # 悬停
}

FONT_FAMILY = "Microsoft YaHei UI"
SCALE = 1.0                     # 高 DPI 缩放系数（main() 里探测）


def _enable_hidpi():
    """开启 Windows 高 DPI 感知，返回相对 96dpi 的缩放系数。

    必须在创建任何 Tk 窗口之前调用，否则不生效。
    """
    if sys.platform != "win32":
        return 1.0
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        hdc = ctypes.windll.user32.GetDC(0)
        try:
            dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)   # LOGPIXELSX
        finally:
            ctypes.windll.user32.ReleaseDC(0, hdc)
        if dpi:
            return max(1.0, dpi / 96.0)
    except Exception:
        pass
    return 1.0


def _pick_font_family(root):
    """挑一个既有中文、风格又现代的系统字体。"""
    try:
        from tkinter import font as tkfont
        avail = {f.lower() for f in tkfont.families(root)}
        for name in ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"):
            if name.lower() in avail:
                return name
        return tkfont.nametofont("TkDefaultFont").actual()["family"]
    except Exception:
        return "Microsoft YaHei UI"


def setup_style(root):
    """配置现代浅色主题（基于 clam）。"""
    global FONT_FAMILY
    FONT_FAMILY = _pick_font_family(root)
    p = PALETTE
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    # 关掉 Windows Text 控件的拼写检查红波浪线
    try:
        root.tk.createcommand("tk_spellcheck", lambda *args: "")
    except Exception:
        pass

    f_normal = (FONT_FAMILY, 9)
    f_bold = (FONT_FAMILY, 9, "bold")

    style.configure(".", background=p["bg"], foreground=p["text"],
                    font=f_normal, borderwidth=0, troughcolor=p["bg"])
    # 本工具的内容基本都在白卡片/白页里，所以默认底色取 surface
    style.configure("TFrame", background=p["surface"])
    style.configure("Card.TFrame", background=p["surface"])
    style.configure("TSeparator", background=p["border"])

    # 文字
    style.configure("TLabel", background=p["surface"], foreground=p["text"])
    style.configure("Card.TLabel", background=p["surface"], foreground=p["text"])
    style.configure("Muted.TLabel", background=p["surface"],
                    foreground=p["muted"])
    style.configure("Title.TLabel", background=p["surface"],
                    foreground=p["text"], font=(FONT_FAMILY, 13, "bold"))
    style.configure("Status.TLabel", background=p["surface"],
                    foreground=p["muted"])

    # 卡片式分组框
    style.configure("Card.TLabelframe", background=p["surface"],
                    bordercolor=p["border"], borderwidth=1)
    style.configure("Card.TLabelframe.Label", background=p["surface"],
                    foreground=p["muted"], font=f_bold)

    # 标签页
    style.configure("TNotebook", background=p["bg"], borderwidth=0,
                    tabmargins=(2, 8, 2, 0))
    style.configure("TNotebook.Tab", background=p["bg"], foreground=p["muted"],
                    padding=(16, 7), bordercolor=p["border"], font=f_normal)
    style.map("TNotebook.Tab",
              background=[("selected", p["surface"]), ("active", "#EEF2F8")],
              foreground=[("selected", p["accent"])],
              bordercolor=[("selected", p["border"])])

    # 按钮
    style.configure("TButton", background=p["surface"], foreground=p["text"],
                    bordercolor=p["border"], lightcolor=p["surface"],
                    darkcolor=p["surface"], padding=(12, 6))
    style.map("TButton",
              background=[("active", "#F1F5FB"), ("disabled", p["surface"])],
              bordercolor=[("active", "#C7D2E4"), ("focus", p["accent"])],
              foreground=[("disabled", "#9AA3AF")])
    style.configure("Accent.TButton", background=p["accent"],
                    foreground="#FFFFFF", bordercolor=p["accent"],
                    lightcolor=p["accent"], darkcolor=p["accent"],
                    padding=(16, 7), font=f_bold)
    style.map("Accent.TButton",
              background=[("active", p["accent_hover"]), ("disabled", "#A5B4FC")],
              bordercolor=[("active", p["accent_hover"])])
    style.configure("Danger.TButton", background=p["surface"],
                    foreground=p["danger"], bordercolor=p["danger"],
                    lightcolor=p["surface"], darkcolor=p["surface"],
                    padding=(14, 6), font=f_bold)
    style.map("Danger.TButton",
              background=[("active", "#FEF2F2"), ("disabled", p["surface"])],
              foreground=[("disabled", "#9AA3AF")])

    # 复选框
    style.configure("TCheckbutton", background=p["surface"],
                    foreground=p["text"], padding=(4, 4),
                    indicatorbackground=p["surface"],
                    indicatorcolor=p["surface"],
                    indicatordiameter=12, bordercolor=p["border"],
                    focuscolor=p["accent_soft"])
    style.map("TCheckbutton",
              background=[("active", p["surface"])],
              indicatorcolor=[("selected", p["accent"]),
                              ("!selected", p["surface"])],
              foreground=[("disabled", "#9AA3AF")])
    style.configure("TRadiobutton", background=p["surface"],
                    foreground=p["text"], padding=(4, 4),
                    indicatorbackground=p["surface"],
                    indicatorcolor=p["surface"],
                    indicatordiameter=12, bordercolor=p["border"])
    style.map("TRadiobutton",
              background=[("active", p["surface"])],
              indicatorcolor=[("selected", p["accent"]),
                              ("!selected", p["surface"])])

    # 输入
    style.configure("TEntry", fieldbackground=p["surface"],
                    foreground=p["text"], bordercolor=p["border"],
                    lightcolor=p["surface"], darkcolor=p["surface"],
                    padding=(8, 5))
    style.map("TEntry", bordercolor=[("focus", p["accent"])])
    style.configure("TCombobox", fieldbackground=p["surface"],
                    foreground=p["text"], bordercolor=p["border"],
                    lightcolor=p["surface"], darkcolor=p["surface"],
                    padding=(7, 5), arrowsize=14)
    style.map("TCombobox",
              fieldbackground=[("readonly", p["surface"]),
                               ("disabled", "#F1F3F7")],
              foreground=[("readonly", p["text"])],
              bordercolor=[("focus", p["accent"])],
              arrowcolor=[("disabled", "#9AA3AF")])

    # 滚动条（细、浅色）
    style.configure("TScrollbar", background="#CBD5E1",
                    troughcolor=p["bg"], bordercolor=p["bg"],
                    arrowcolor=p["muted"], arrowsize=13, borderwidth=0)
    style.map("TScrollbar",
              background=[("active", "#B6C2D2"), ("pressed", "#94A3B8")])
    style.configure("Vertical.TScrollbar", width=10)
    style.configure("Horizontal.TScrollbar", width=10)


def listbox_kw():
    """tk.Listbox 的现代外观参数（ttk 没有 Listbox）。"""
    p = PALETTE
    return dict(bg=p["surface"], fg=p["text"], font=(FONT_FAMILY, 9),
                relief="flat", borderwidth=0, highlightthickness=1,
                highlightcolor=p["accent"], highlightbackground=p["border"],
                selectbackground=p["accent_soft"],
                selectforeground=p["text"],
                activestyle="none", exportselection=False)


def text_kw():
    """tk.Text 的现代外观参数。"""
    p = PALETTE
    return dict(bg=p["surface"], fg=p["text"], font=(FONT_FAMILY, 9),
                relief="flat", borderwidth=0, highlightthickness=1,
                highlightcolor=p["accent"], highlightbackground=p["border"],
                selectbackground=p["accent_soft"],
                selectforeground=p["text"],
                insertwidth=2, padx=6, pady=4, spacing1=1)


# ------------------------------------------------------- 左侧竖排菜单
# 图标取自 PyDracula 的 cil-* 资源（原图是白色，专为深色菜单设计），
# 运行时用 alpha 通道重新着色，以适配本文件的浅色主题。
# 内嵌 base64 是为了让 aedt_gui.py 继续保持单文件、无外部资源依赖。
ICON_B64 = {
    "cil-home":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC4GlUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVRLbtswEL0KoW5aoBRJ/SwSUYPUThsv1AaJgXRLk5QtRBJVUY7tXK2LHqlXKGVbjpMmTlABAsjhmzdvOMM5OV3VXNyqFkzVLK8S58+v3w7IZeLchClO66Ga5xf3jbq+/zYR97eCSuf0EzhZsVVZl6rlYFUWlWGrxOFSTxWz686MHLCBtLeJc9YdgB/pJRjqRoHQjaAgQQwG1CVRgP3oI/AwoQjHiPgQE4YjFg7A7nNstEZm7Gr0ZRfL7hJn3rY1Q2i5XLpL39XNDBFKLYeHPA9aBDTrquUrWJl3PcNIGdHkdZvrCnR7PtWLNnGcPoWy3tNWxt2k4wpdohWvEXEx6oFS7HH1oik2waVAqlClqlpjsWSPree61WauX6DeHz8KYJWk6XEtZblHm/b8rj2ONpN1rdCVMnrRCHV+Z2W+69xrNmwUb3Uz0broC3XZawKe9QXvb/JK6qX5cOCgRvZPHA97GGJbMn+CKQsxC7otw3gLTbXMs/UhNITYm5ABC2MW0kdQ2zKSt/xVsBQs003JbcJ5yWcK1dXMAftrZENd6MYGtiz+oX08HF42OssLe2Cuvn4G4/NhRGgUQc8lGw1pysaVaXkl1HiUONbi5rlk0vMi31cezMIQwyAMAjj1Iqsti6mPZaAG1O/9R1osuhbo/LevQWphOR5kEE5IFHsSxjKzOUXBAMacxjCgSkRKkIFHec/2vcntg+TFIWunSlrGjE5VRK0WyTmFJAtiyIk/hREmsYqVmHo07tp+y3SRG1vj9e4ZXKufu1WRg03zMC66R5E4YlNc6ezM+TP38abIO//lXFVHu2QLMzprl7xRZzOb5atdiF4Sb/jdcelvK+W/0p9txP+RvnMSc17NlJ2waJMMeigKelov9GRu9SY7DDfwfgrbzX6Oq8pSN3ZK/wXAZdWON0A5aQAAAqFJREFUOI191E2rHFUQBuCnuicyg0GTSBRnDLrR4Eb8iIKChgQUBEF/gSt/g3sX7gV3unAjmI0EBCURFAQJZqHiwm/EaJweryFogmFmErvLRZ+ZzL03WnAWfbrOW2+99RF2WNM0UCFR4x48jk8xw1XEeDxud76F2PyYzWa6rouIkJkREUfxAu7DFG/jC/yNaNu2PXTo0DbAaifYOlLEcTyLW/BxCf48jmMfsq7rqmma2AU4nU7XYBGxB48UZgdwGq/j3QL0NJ7C/iKJ2Wx2HbBotgl2N17GQby/WCxOtG27wAd4C3vwEp7AzagzM7a2ttYMq4gQEfAAXsUIb+DUcDiMuq7r4nsWb+IrvFIkuS0ztW0bMOi6LqO3YyXNxGv4PDMXhXnXdZ2qqq7hO5zEHC9if0SczsyfYFBVVVU0eQZDnMCZFRiMx+NcaR0RV/AtFiWTR1FHxCn8WOF2PFc0+2g+n5/MzEWRwGQyyRXwZDLJzMzC7vuS/gUcwZNN01QV7i+F+HI+n58YjUYQmSkzTafTaJpmdVYBEl1EnMM7uIjHMBiU0l/BYjgcRmnorjR3jUE5SpptZoqIbNtWVVWXcblUv1o5rtpm3U+Z+RCO4rB+3Gpca5rmDD7JzAvL5dJoNArXJy43Abd1PB7Gg+X+F9xUtLqKnyeTyR9QJmX9duAGVlIaY4nP8GFJ6YC+mQ9uupezG3C1FMpnhz9xfjweTwub3/Ujl7bbmmHl/22zIPQ61v8FtgnYoeu6LtEtl8v13Q2C7Lxvy1kzaLEXRyLiEgyHw05fkL/sTu8uHGuaZm9hN8G9enligEv6br9Dv5pWUffh1/J/ZVv6QTis35MVbi3EflPa5jze06/6UWEU+AY/4NwG4Fn9ENxZfFa+F/E1/vkXatcTaMZO6roAAAAASUVORK5CYII=",
    # "开口朝左的圆环" —— 专为 Winding 管理设计：环身成圆、缺口朝左（9 点方向），
    # 线宽/圆头收笔与其余 cil-* 一致（20×20 描边风），运行时按主题色重新着色。
    "cil-ring-left":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAABS0lEQVR42rWVMU7DQBREZ20nDRUFSoNEBWmjtBwhHWUuQYUQNaJBokqRljNwBrgCSpOGIhKiQ0IUIX40s9baIZaQnC+NvF7PzP61/18HQDsiM34a84Wk0tiKosUsinqSDjz/JWmdcDBqwr+ilDSWNJe0kPRmLCTNJI2SDENNCUQEIAf6wBX1+DTSuDU/s1bAlqGARwtWwCVwChwaQy+2MufehpVpNMuAArgz8RU4SxZr4gR4Nvcm8VA1AI5NWFsgbz+uHjzu+9nQr+EbGETTdLsBmAITz+UtGfZ8fXAS174vdglCi5mSj3EOlMBLzLBZh7mvG7UHLpt3l81RLLdMHUczw01SrLTogptiYN5HbJQsIQRJU0kTk/IWw9iaF9Y9VfP7KptOC3svrbeXw6GJMTAHlonhEpgBo0aHVbqw48TOkvPuXwds6PoX8AuJnvo1GBqJygAAAABJRU5ErkJggg==",
    "cil-battery-alert":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC32lUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTRbpswFP0Vy3vZpBnbEAhYZVWXdGse2Ko2UvdqbJOgAmaYNEl/bQ/7pP3CTBLStGvTakhI9vW5557re31PTlc1F7eqBama5VUM//z6DUEuY3jjJySpR2qeX9w36vr+21Tc34pIwtNP4GTFVmVdqpaDVVlUhq1iyKVOFbPrzowh2EDa2xiedQfgR3IJRrpRwHcCJOggBMPIocGAeMFH4BIaYRJi6iFCGQmYPwS7D9pojczY1fjLLpbdxXDetjXDeLlcOkvP0c0M0yiyHC52XWQRyKyrlq9QZd71DGNlRJPXba4r0O15qhdtDGGfQlnvaSvjbNJxhC7xiteYOgT3QCn2uHrRFJvgUmBVqFJVrbFYusfWc91qM9cvUO+PHwWwSpLkuJay3KNNe37XHkeb6bpW+EoZvWiEOr+zMt917jUbNYq3uplqXfSFuuw1Adf6gvc3eSX10nw4cFBj+8fQJS5BxJbMm5KI+YR5Q7tmhGyhiZZ5tj6E+oi4Uzq01WV+9AhqW0bylr8KloJluim5TTgv+UzhuppBsL9GNtKFbmxgy+Id2iej0WWjs7ywB+bq62cwOR8FNAoC5Dp0oyFJ2KQyLa+EmoxjaC1OnksWer7MoiBFkhCKXDHIUCpkirKIu27AaUZ50PuPtVh0LdD5b1+D1MJyPMigg4FIAyKQR10PRbb7UZj5AmXh0BckGHB/6PZs35vcPkheHLJ2qqRllF6o/DRUSEWhi9J0ECFORbcSLrcsURaQru23TBe5sTVe757Btfq5WxU52DQP46J7FDEUm+JKuDPnz9zHmyLv/JdzVR3tki3M6Kxd8kadzWyWr3Yhfkm84XfHpb+tlP9Kf7YR/0f6zknMeTVTdsLiTTL4oSj4ab3wk7nVm+ww3MD7KWw3+zmuKkvd2Cn9F/nS2KNvtsEXAAACYklEQVQ4jZXUT4scVRQF8N+t6e6ZbkbtCIN2D01kCBhEgkoQFBeCK/0Kfhe/gmv3fgfdiLhR/JcsosEwKmL3VEfEaMwQKz1T9VzUq9gztGIO1OK9xzvvnnvuqYCjo6OIiEgpiYjU7/fT3t4eWCwWiqIIhA1IKaX9/f3UrXvdftM0ICLi5OTkQlmWM9ypqmo+GAxSREgpbSRcX0dZlkM8gSEq/I5LeAvf4COM8/l5nOAOqul0mroKr+ByvnSET/EkXsQ9PI6ruJhJmjX5gc9wOJ/PjyMieng7Xx7kwx/zpRXqXP1VvJwJGqRczGW8h+OiKL7vCCdZ1ie4jlO8hCJX8RPezQ+uY4x3Mvmoqqo0HA5TL288wN3pdPpHWZbbeS8hRcRp0zT3zjQ+Qq7+Pl7FbDgcfomvO8LzY1FkSVt1XSuKonM4pZQik65wDc9hhtfxV8/m+aq1jq+2trbUdW13dzeNx2O5AGVZPsDHuIk38SwmvQ1kDe7iO9yeTCYPSdYxnU5PcYjDsiz3tNMQmwhrLPChdib/LxKaTYQFnsIruLVcLucppVgPREopFUXR18q8iDfwDH7oTOlmq3vpzyznly6Sa2edy9taI57H07iNRWdKoY1hgS38mj8R0f8Xedt4ARdwC1/gRid5nGVOMHLWhPOGdGkZ4jF8jg+qqroxGAz08HPu12v4Decr2kSYspJL+Ar3d3Z2AkUP72szPNL+PTb+9zaga9U1LFNKKSKaHr7V5nWT4/9FRpv747quT2azGbQxWi6X6rp+BL5/sFqtHBwcPFz3oK7ryKPwyBiNRmd6/Dfh4OTpxWS+rQAAAABJRU5ErkJggg==",
    "cil-chart-line":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC4GlUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVRLbtswEL0KoW5aoBRJ/UVEDVI7bbxQGyQG0i1FUrYQSVRFObZztS56pF6hlG05Tpo4QQUIIIdv3rzhDOfkdNUwfis7kMlZUSfWn1+/LVCIxLrxU5w2IzkvLu5beX3/bcrvb3ksrNNP4GRFV1VTyY6BVVXWmq4SiwmVSWrWvRlZYAPpbhPrrD8AP9JLMFKtBL4dQE68CISxTQIPu8FH4GASIxwh4kJMKA6oH4LdZ5lorcjp1fjLLpbZJda86xqK0HK5tJeurdoZInFsOBzkONAgoF7XHVvBWr8bGMZS87ZoukLVoN+zTC26xLKGFKpmT1tre5OOzVWFVqxBxMZoAAq+xzWLttwEFxzJUlay7rTBkj22matO6bl6gXp//CiAUZKmx7VU1R6tu/O77jhaT9eNRFdSq0XL5fmdkfmud2/oqJWsU+1UqXIo1OWgCTjGF7y/KWqhlvrDgYMcmz+xHOxgiE3J3CmOqY+pG5s1xXgLTZUo8vUh1IfYmZKQ+hEl0SOoaRnBOvYqWHCaq7ZiJuGiYjOJmnpmgf010pEqVWsCGxb30D4ZjS5blRelOdBXXz+DyfkoIHEQQMcmGw1pSie17ljN5WScWMZiF4WgcYijXAoPkhib7GKPwcwlPvQjLN0Mk9BzssF/rPiib4Hef/sahOKG40EG4yGPPC5hxsMIisBzYUw4h56fC59FPs9CMbB9bwvzIFl5yNqrEobRjWSAfeZCyQLH3I0XwygUYS8tz4kInNhx+rbfMl0U2tR4vXsG1/LnblUWYNM8Rlb/KBKLb4prFGzNxTP38abIO//lXNZHu2QL0yrvlqyVZzOT5atdiF4Sr9ndcelvK+W/0p9txP+RvnPic1bPpJmwaJMMeigKelov9GRuDSYzDDfwYQqbzX6Oy9pQt2ZK/wX8ytVhVjVyzQAAAkhJREFUOI3N1D+P3FQUxuHn2sazi4ZkBBEIeSEpGBAEhBAU6aChgA6J7wB0VPCFkJIICRoESCipqEMFCv+WCHY8gqTZoOxml7UPha9HswkhlBzJkmXf+/N73vNe83+v1LZtgYiIaJrmP23a2dmRhlo9iwhN00SFF/BnSunG9vb2zclkYm9vz3w+vyewLEt93x9XluEF3sGbOF3XNaTNzc1/VRgRKaVU4IF8VSjbti0qPIoWk9xGioi4T9c1TuE0OhxiD9cr9AjESnZR/CMlewcn8DLewAwnscT5YoTdRxFWPiUcYIGreAQv4Xk8XuUFd9VyudR1na2trXVgyutv41f8jmt4CDcxre4ERYSiKHRdl0bli8ViVFdk4Emcwwf4Al8ZPH3wLuAYrul0GoeHh+utlga/H8breB+f44LB0zmWx4Ax5KHf398XEU/i9nK5/KPrulSWZR8Rp/AWXsMlXMQvhthcw0FlbSBN02jbtt7Y2DiXVVyPiMtFUXwXEbMMewW/4WN8j7+ymF2ZLPuibdsTOIu38TRuYRMTPINXM+xTfBMR40BjZIxTDkPin8W7eAwf4YkMeTF/4Et8gisZFlVVRUpJXdcxm81UeXIH2dQ5zuBDQ8amhmi8l2EX8IO1qB0dHaWIkAcYo4eRN/6Mr/FtbveWIRY/GY7nou/7gzEJ60e0LMvBu7ZtLxrO4Y95UglHhoiMtfLoHpWwi6sVtvEUnjP8KGpD5tYhfb5fhX3tXWTbFtit8Fn2bra2sHdc0TrozhqBN7D7NzME2OkBEdOSAAAAAElFTkSuQmCC",
    "cil-input-power":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC3mlUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTRbpswFP0Vi71s0oxtMASssqpLujUPbFUbqXt1bJOgAmbgNEl/bQ/7pP3CTBLStGvTakhI9vW5557re31PTlc1F7fKgKma5VXi/Pn12wG5TJybIMVpPVTz/OK+Udf33ybi/lbE0jn9BE5WbFXWpTIcrMqiatkqcbjUU8XsujMjB2wg5jZxzroD8CO9BEPdKBC4IRSERmAQuySk2A8/Ag+TGOEIER9iwnDIggHYfY6N1siMXY2+7GLZXeLMjakZQsvl0l36rm5miMSx5fCQ50GLgO26MnwFq/ZdzzBSrWjy2uS6At2eT/XCJI7Tp1DWe9qqdTfpuEKXaMVrRFyMeqAUe1y9aIpNcCmQKlSpKtNaLNlj67k2up3rF6j3x48CWCVpelxLWe7RrTm/M8fR7WRdK3SlWr1ohDq/szLfde41GzaKG91MtC76Ql32moBnfcH7m7ySetl+OHBQI/snjoc9DLEtmT/BMQswo92WYbyFplrm2foQGkDsTciABTHD9BHUtozkhr8KloJluim5TTgv+Uyhupo5YH+NbKgL3djAlsU/tI+Hw8tGZ3lhD9qrr5/B+HwYkjgMoeeSjYY0ZeOqNbwSajxKHGtx81yyMAuCkAQZ9BSOIJVUwqmKMYwCTiMaEBFGWe8/0mLRtUDnv30NUgvL8SBDCEp96wYjTAIYDGgEuZABJAMhqY9ppnDYs31vcvsgeXHI2qmSljHi1CdEWkEqszy+VRXROIZZhgPKBY8jLLu23zJd5K2t8Xr3DK7Vz92qyMGmeRgX3aNIHLEprnR25vyZ+3hT5J3/cq6qo12yhbU6M0veqLOZzfLVLkQviW/53XHpbyvlv9KfbcT/kb5zEnNezZSdsGiTDHooCnpaL/RkbvUmOww38H4K281+jqvKUjd2Sv8FlG3VqH60qLEAAAKLSURBVDiNddS/blxFFAbw35m7dozBshTFDrrLpgAkBAUJf0SFBEhAlAqJDiRaHoWCZ6BAgjdAokhDg9KFjgjFCCFyvQIbCoKRHXvvHYqZXdabZKQpZs6Z73znnO9MqGt/fz8gIi7gTYzxI24jMGADb2GCb/DnMAxDROTxeAzSHDDKSmjwLF7G09WcIgLW8Byu4ilESkkNeB4Que6oD5/AerUNs9kMZhhhEz3knOdvwajrusjldh1bldVFPInLeB6paZpcA81tEzQRcYB/a0mMUkpRo+zgFbxR9+XKcrcGm9Xza9X2Ee7hW9zd29s73t7eNkJKKfU552fwLq7je/xWs2iXyhL4Bb9WptfR4d7m5ubx6elpjGAYBhExwonS1S9wVGsczq+h3u3UtDNSzllEGK04n+EAP+F+vctL9qjnRpHV0VKA0pQVwFi6W2Um5zzXalI02SwFeSRgXjJm5LZtF85d10VEzM/Dij/O63Au6n6J4UMs6+qVeoeVOifkOgVH1fEqrqiink6njwK9pIzgRTyoewE4zDPCD/gDn+B1Reim02kcHh6KiBwRV/AebuA7/IyTKKzyqG3b3HWdiDiIiFtKsT9WOj6qQe5XaY3xdmX3AF/jbs75LCK0bft/7l3XUYZ9A+/jU2USvoqIWznnUWV+A3/hM0znNZ83b9GU9fV1TdOozG7iy1rHDyrYS8pk7OHzCgbW1tYWnV4A7u7uzn+OIaV0jDv4HReULm7gtALtI+ece+SdnZ1Ft1Z1iDKKyg/S4EV8iBeUcTurwDEMQ55MJufengOMKD9Z0zT6vj/DP8qX9Y4ilRP8HRG573tbW1sPkXmccE2n0028imsVNClzfrtt2zuPe/cfs+HYF9TE0nsAAAAASUVORK5CYII=",
    "cil-layers":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC32lUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTdbpswFH4Vy7vZpBkbCH9WWdUl3ZoLtqqN1N0a2ySogBkmTdJX28Ueaa8wkwSadm1aDQnJPv7Od77jc3xOTtc147eyBamc51UM//z6DUEuYnjjJSSpx3KRX9w38vr+24zf3/JIwNNP4GRN12VdypaBdVlUmq5jyIRKJTXrzowh2ELa2xiedQfgR3IJxqqRwLN8xO1RCILIsv0Rcf2PwCF2hEmIbRcRmxKfegHYf9BEa0RGryZf9rHMLoaLtq0pxqvVylq5lmrm2I4iw+Fgx0EGgfSmatkaVfpdzzCRmjd53eaqAt2epWrZxhD2KZT1QFtpa5uOxVWJ16zGtkVwDxR8wNXLptgGFxzLQpayarXB2gO2XqhW6YV6gXo4fhTAKEmS41rKckDr9vyuPY7Ws00t8ZXUatlweX5nZL7r3Gs6biRrVTNTqugLddlrAo7xBe9v8kqolf5w4CAn5o+hQxyCiCmZOyMR9QgddVtKyA6aKJFnm0Ooh4gzswPqRabGj6CmZQRr2atgwWmmmpKZhPOSzSWuqzkEwzXSsSpUYwIbFvfQPh2PLxuV5YU50FdfP4Pp+di3I99HjmVvNSQJnVa6ZRWX00kMjcXKc0E9nxMvZBxlwicoYiZFZkuOQsYcz3NYxOzBf6L4smuBzn/3GoTihuNBRpiGUcgjB3lBJlAajAyRKwJEojQMZCbTLOU92/cmNw+SFYesnSphGKNImvCm0wkb2ch1RyFKbemjzJVByEZOKiPetf2O6SLXpsab/TO4lj/3qyIH2+ahjHePIoZ8W1wB9+b8mft4U+S9/2ohq6NdsoNplbUr1sizucny1S7EL4nX7O649LeV8l/pzzbi/0jfO/EFq+bSTFi8TQY/FAU/rRd+Mrd6kxmGW3g/hc1mmOOyMtSNmdJ/AdTe16gkJzU0AAAC40lEQVQ4jV3U3atVVRQF8N/cd9806cvqXmifMqOwqMxrWVhJJIZEZFHQU39A9NRbb/0nPflWDwUVffkQiYVgSn4Rolev2tldy8rMzK+9Vw97nkoXLM45nLnGGmPMMVe4Zi0uLur7fgp90zSlbdtluB1ncL6UciUiKkQppRuNRledj8mX8XgcEaHrOnVdK6VM4xE8m59/YQe+xbE8G6WUgjIBjvF4fBVwRNS4H4/hQdyc7K7HNMb4PvcpdAMmo9Go1ANGyAOzuBfr8UCy2oXtuA0bcR9GuffhaEScwWWItm1rLM3CjdiCDh/gy4iYL6Xous7U1FSFdXgla0/g/bz0Z1yItm3vwUt4ChW+wScp5+9SSpcSAn3KXo5VeDWVHMen2FZjA15MsM/wIdpkKSL0fV+qqioJehmncR5/4C08mZb9UGE+PTqWvjyH1bihDAtKXdeTH1X6+UQmAHZjJ/6scSDNfxRrsAkrsCciDuGnvu/Pdl0nImZwV8p8PJt4JAH34XS0bbs6G3IKv2RcXseyNPvzLK6zEZuxEoex1RCpUf6/o8bvGZM1OIr38AaexvN4Jz29FUtS2rvZ4U14DVfwEc5F27ZLDdlbizncnTJ24re8fS6ZHEx7VmQjbsH+lHywlHIy2rYdpeQluVelpIsZhxO4YIjMbF44m6yOZM0lnMXeGjdmx6aSwVcJuCGNb7AnJc8ZhuCwYaYvGsbzjgTeX2MBJw1Z3GyY0a2GgK8zhP7tZPEFtqWnD+PNZPsd5pumuRBt24b/5ngtXjY8DrvwcbJenh5eh2fwQnq7PWsO4VzTNJcCErQ2vCwrU8Y63JRsDmQDHkrJJ/LCo/jRMDWlaZpSQylFRFzBr8nkOBYNE3OnIUJThojtxt5kfiki+r7vySfw/w8sw1MW6Pu+j6qqZgz5XJ8XfY35Usr5iJiMYWmapkxw/gWcrIWFBXVdR1VVcW3xxJ5SSkREmZ6eLjMzM1ed/wcUExyICOUgUwAAAABJRU5ErkJggg==",
    "cil-code":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC32lUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTdbpswFH4Vy7vZpBljfoNVVnVJt+aCrWojdbfGNgkqYIZJk/TVdrFH2ivMkJCmXZtWQ0Kyj7/zne/4HJ+T03XN+K1sQSrneRXDP79+Q5CLGN74iZ3UY7nIL+4beX3/bcbvb3kk4OkncLKm67IuZcvAuiwqTdcxZEKlkpp1Z8YQ9JD2NoZn3QH4kVyCsWok8K0AceKNQBhZJPBsN/gIHJtE2B5h4iKbUDugfgh2HzTRGpHRq8mXXSyzi+GibWuK8Wq1slaupZo5JlFkOBzsOMggkN5ULVujSr8bGCZS8yav21xVoNuzVC3bGMIhhbLe01ba6tOxuCrxmtWYWDYegILvcfWyKfrggmNZyFJWrTZYssfWC9UqvVAvUO+PHwUwSpLkuJay3KN1e37XHkfr2aaW+EpqtWy4PL8zMt917jUdN5K1qpkpVQyFuhw0Acf4gvc3eSXUSn84cJAT88fQsR0b2aZk7syOqG9TNzJrattbaKJEnm0OoT6ynRkJqT+iTvgIalpGsJa9ChacZqopmUk4L9lc4rqaQ7C/RjpWhWpMYMPiHtqn4/Flo7K8MAf66utnMD0fByQKAuRYpNeQJHRa6ZZVXE4nMTQWK88F9QgLnSAYISeIQsRdL0Vp4EeICE+QKE1HoRsN/hPFl10LdP7b1yAUNxwPMuyUub7IPCQFyVAkPR+xjGWGnJCRJIKzgA1s35vcPEhWHLJ2qoRhDBkLIkcwlDqRQKnrOYgJ4SKS8iySzBFGWNf2W6aLXJsab3bP4Fr+3K2KHPTNQxnvHkUMeV9cAXfm/Jn7eFPknf9qIaujXbKFaZW1K9bIs7nJ8tUuxC+J1+zuuPS3lfJf6c824v9I3znxBavm0kxY3CeDH4qCn9YLP5lbg8kMwx4+TGGz2c9xWRnqxkzpv2MS2OW6RUMBAAAC8ElEQVQ4jY2Uz2sdVRzFP+fOdHwZ0iQE80xeEjVWaotYSksXdSNFdOMPKLgR/xC3LvwL+leIiyruXBQtiGJXtohQqnbxMvNi0jam+up782bu18V8R1ON4BdmMZd7zz3fc873iv9RZVkKyIF3gAPgq6qq7qVpqjRNbXV19a+96eGDo9GIpmk0Pz9vS0tLFEUhSd2+LeACcAt49F+Xh8NgMUYBVlUVRVEAyMzkgCeBRaABJnmeA1jTNAyHw8cBi6IgxihJx0IIi3Vdz0lKAA4xPAn8CvwCJHVdL4YQ5iQlIQQ5AcL29rafUwCWgXPAAMgkmZkBZA54zwGPAy8BzwO5JCRpd3eXEEJIQggAS8Al4EPgBWCuqirzixaBp4ESGAErwBvAB8CpqqrMpVIAopklwCvAa8A3wA/AoyzLBPSAp7ztPW+7BD7ztTezLDsfY0QSYTAYGHAReBmogY/9QOU6H/d2D4D7wAT43d3+FHgOuBRCeAawUJbls8BbwAJwbTwe3zCzytrqpHgR2HZ20c2cAFeBu8Bp4FVJeQBedyPuAFfzPMfM5GD4RSeAn4HffE3+HThoDbwN9APwk7ewDKxLap1KEtyQ3E350feZs+w62HKdC2A/AN8Bn7tz7wI9SRZjNOBJYMMBbgMPzQwHSiSddbfvAx8B4wA8AK4509PAZTPLfeZWaDPZGVJ75o75+nvO+Fsn1gTa8boDfOG0L9Nm7gmg76BDYMbftQCcB8462Ncuh0KM0UIIBtwAPqEd/BMel77r9/0/AJeBM8CXwHVPgAaDQUyzLLOqqiTJJN0C3gce0kZjhXbsbgKzzgVJd4Er7u44xmhJkhhA6Pf7JEliZmaSpsBe0zR/OLMFYOoMmo6epBmwH2M8mEwm9cbGBmtra4C/h93Pzs6OmRm9Xo/ZbLblgA9oA22SaJrG1tfXcTP+VY89sF2YY4yd8PvASNLUzIKZsbm5eRTO0YDO1ADKshw6s73pdEqappam6ZGsDtef7Iw7Iyo8d4UAAAAASUVORK5CYII=",
    "cil-equalizer":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC32lUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTdbpswFH4Vi91s0oxt/gJWWdUl3ZoLtqqN1N0a2ySogBkmTdJX28Ueaa8wQ0Kadm1aDQnJPv7Odz77/JycrmvGb2ULUjnPq9j68+u3BXIRWzd+gpN6LBf5xX0jr++/zfj9LY+EdfoJnKzpuqxL2TKwLotK03VsMaFSSc26MyML9JD2NrbOugPwI7kEY9VI4NsB5MQLwSiySeBhN/gIHEwihENEXIgJxQH1R2D3WSZaIzJ6Nfmyi2V2sbVo25oitFqt7JVrq2aOSBQZDgc5DjQIqDdVy9aw0u8GhonUvMnrNlcV6PYsVcs2tqzhCmW9p6203V/H5qpEa1YjYmM0AAXf4+plU/TBBUeykKWsWm2wZI+tF6pVeqFeoN4fPwpglCTJcS1luUfr9vyuPY7Ws00t0ZXUatlweX5nZL7r3Gs6biRrVTNTqhgSdTloAo7xBe9v8kqolf5w4CAn5o8tBzsYYpMyd4Yj6mPqRmZNMd5CEyXybHMI9SF2ZmRE/ZB6+BHUlIxgLXsVLDjNVFMyc+G8ZHOJ6mpugf0z0rEqVGMCGxb30D4djy8bleWFOdBXXz+D6fk4IFEQQMcmvYYkodNKt6zicjqJLWOx81xQHuEoc0IJsRhJmEVGSoglgZkkYUC4Q1gUDf4TxZddCXT+224QihuOBxk+caKA+Sn0IpFCl3sjGDoeg5Klo8xJ/VQQNrB9b3LTkKw4ZO1UCcMYSIGJkA70Rub9XeKlkInM9JWIsBtiozDMurLfMl3k2uR4s2uDa/lztypy0BcPZbxritjifXKFtTPnz7zHmyLv/FcLWR2tki1Mq6xdsUaezc0tX61C9JJ4ze6OS39bKv+V/mwh/o/0nRNfsGouzYRF/WXQQ1LQ03yhJ3NrMJlh2MOHKWw2+zkuK0PdmCn9F+UK1y2N+juDAAAChklEQVQ4jY3VwYscRRQG8F/VTBJ31jV6SrZXRUUSiHjQgAlIiIgXD57Uo4j+IR69+xd4FL3kIAqBaEDUg4q5KDEhUTRur7vGrIzGnUx2+3mo6jg7YcEHTVVXV33v1fe+9zpB27aH8CwW8R62u65LKaVIKT2KF3EF3+IGEjIex2lcaprmPAwVW8RRPID3kXLOIiLhfhzHDi5WsP4Z4Rj+XltbExGpBxxiCfdVzyJCSgn2VdARBoiZM8fwJMYRcTgi1nP9uI0JbqGz2zpM654uIgIL9UYnagAP4VRKaSnPHJy9ij7KGb4S0srKSqDBK5XDT6rTV3GkBzyJU3iqzvenYvawgziCr3AG39T1o8O2bV/Gc7iOLbyJMS6nlG7WKOdtA1/ieRxSuL+OC7lGNsQXddNj1fvi8vLyXUht2yZFOudxVUnKBB/hp6zIYauO6nzWwn+ZpfC5hUsKf5v4Hue6rptkfKxI5g28htXKzebGxsZeoGoAf2AdmxExzTmnIT5X9PW6orW3sRoR29PpVM55vyL4e+u+3lKlah8Gk8kkFhYWYtg0za22bX/Bz/XgKm7nnCMinsZLeAT3oFU0uToHbjQa6bou9bK5rYh62nMZEQfxDB7Gu0rZHccTTdPclfqdnZ07BPfjoD65SmWpgmV8gK9xGA/Og81aDzhLelRB/6Nk8ABeUETfr+1pw7n3UOpVSulPnFWq4i1cwzv47P9EuHsx5x78R0XsP+BTfIdx27Z9QsKcpHrAvgHMN4ub+F2pjN/wl5K0We53neuvPFUEOkHtUGVMKW0pMhkrLSyU7tI7/BU3BoOBruvuAG7Wqx2oEUT/C6iRfag0hHH11ifumlJp67Xu41/q/PenpkFBLwAAAABJRU5ErkJggg==",
    "cil-signal-cellular-3":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC4GlUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTdbpswFH4Vi91s0ox/CCS2yqou6dZcsFVtpO7W2CZBBcyANElfbRd7pL3CDAlp2rVptUiR7OPvfOc7nJ+T03Up5K1uQKznaRE6f379dkCqQufGj3BUjvUivbiv9PX9t5m8v5VMOaefwMmar/My140A6zwrar4OHaFMrLk9t2bkgA7S3IbOWfsAfkSXYGwqDXw3gJIMRmDIXBIMsBd8BBQThvAIEQ9iwnHA/SHY/RwbrVIJv5p82cWyt9BZNE3JEVqtVu7Kc001R4Qxy0ERpdAiYL0pGrGGRf2uZ5joWlZp2aSmAO1dxGbZhI7Tp5CXe9qidrt0XGlytBYlIi5GPVDJPa5cVlkXXEmkM53roqktluyx5cI0pl6YF6j3z48CWCVRdFxLnu/RdXN+1xxH17NNqdGVrs2ykvr8zsp817qXfFxp0ZhqZkzWF+qy1wSo9QXvb9JCmVX94cBBT+w/dCimGGJbMm+GGfcxHxB75hhvoZFRabI5hPoQ0xkZcp9xb/QIaltGiUa8ClaSJ6bKhU04zcVco7KYO2D/GfnYZKaygS2Ld2ifjseXlUnSzD7UV18/g+n5OCAsCCB1Sachivi0qBtRSD2dhI61uGmqeOLJGMeUwEAnDAZiMITCVz7UNGBDT/gijmnvPzFy2bZA67+dBmWk5XiQMSBDH0uWwJHACgajwQjGfsAg9T3iYWqna5D0bN+r1A6kyA5ZW1XKMhLKMEkSARPLAQfS8ggZx5ANhWKECYEJbdt+y3SR1rbGm90YXOufu1OWgq55uJDtUISO7IqrnJ05feZ7vCnyzn+10MXRLtnCapM0K1Hps7nN8tUuRC+Jr8XdcelvK+W/0p9txP+RvnOSC1HMtd2wqEsGPRQFPa0XerK3epNdhh2838L2st/jurDUld3SfwHoYdeBk7AC2wAAAf9JREFUOI2d1DtrVFEUBeBvz0yc8VUoxJioiVqInZ2Fj06jxFR2Ij6w8l/4Y8RGsPABWlhIfoCFoGgTULwzvkAsjBIz91ico5lMTIweuMU95+x119pr7Rv+Y/V6vUgpNVJK/YiYwiwmca/1r2BVVUVKKRARMYkrOIsFPPsnwKqqIiJgBBO4jL34gu/YsSHA+fl5nU4nEAVsP6ZxHA/wCvvQamwErN1u/wJrFGbTuIZHuIs32KxcWHd1Op2IiEgpJYzhIs7hJm7hLVJ5rCu5qqrfzCJiDNeL3Me4g8+oB2vWZDhgwCY5ElcLs0XMpZReoz9ct4rhHwyYknt2EtvwAb1ms6mu6+HylYBrGHBaztrtInEBW9dStgLwF7OUUoqI0SJzGg9lE/aUmvRXwCEDJgqrWblPL+Tw1uXO+oBDEzCOS/IE9IrE1c1aYzW63W4UtE04gPOYwUs8QVfuWQwW5lj+AXDgGS8Sb8hOzskT0LE6HlEAY2hfo67rvuzmBXkKevgo5+03wIb0otVoNKZkN0dxH23sKKxTYde3PF59LKWURMTwfmrJ6T+DT3LOdsuTcaowPzRQdFg2aSYiegMfPSbP+fNWKf5WvjBaDuAItqAp/5racgq24yi+lrMau8r7++h2uydwEDtLrxYLeKdc/iHHa0T+iZIT0bScxyW8w9Of8R2l2fsDywgAAAAASUVORK5CYII=",
    "cil-mug-tea":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC4GlUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVTdTtswFH4Vy9xs0hzb+SuxyBBr2ehFNwSV2K1rO21EEmexoS2vtos90l5hTtqUjkFBixTJPv7Od77jc3xOTlc1F7fKgpma51UKf//8BUEuU3gTTcikHqpFfvHQqOuHr1PxcCsSCU8/gpMVW5V1qSwHq7KoDFulkEs9U8ytWzOGoIPY2xSetQfg++QSDHWjQOTFSNDwGAwSj8YhCeIPwCc0weQY0wARykjMogHYftBFa2TGrkaft7HcLoULa2uG8XK59JaBp5s5pkniOHzs+8ghkFlXlq9QZY56hpEyoslrm+sKtHs+03c2hbBPoax3tJXxunQ8oUu84jWmHsE9UIodrr5rii64FFgVqlSVNQ5Ld9h6oa02C/0C9e74rwBOyWRyWEtZ7tDGnt/bw2gzXdcKXymj7xqhzu+dzKPWvWbDRnGrm6nWRV+oy14T8J0veHeTV1Ivzfs9BzVyfwp94hNEXMmCKUlYRFhI3ZoRsoFOtMyz9T40QsSf0gGLEuaqtA91LSO55a+CpWCZbkruEs5LPle4ruYQ7K6RDXWhGxfYsQT79vFweNnoLC/cgbn68gmMz4cxTeIY+R7tNEwmbFwZyyuhxqMUOouX59IVmyQy5gpxP8hQ5PoWHRMSoiwJaEBnPBjwuPcfaXHXtkDrv3kNUgvH8SgjmgkZx75CcThIUCZDibgKByjwZz7P4iAiJOjZvjW5e5C82GdtVUnHqGQQhIpTlAlKkJiFHPEkGqDEj5QkfuRuULVtv2G6yI2r8Xr7DK7Vj+2qyEHXPIyL9lGkUHTFlXBrzp+5jzdF3vovF6o62CUbmNGZXfJGnc1dlq92IX5JvOH3h6W/rZT/Sn+2Ef9H+tZJLHg1V27C4i4Z/FgU/LRe+Mnc6k1uGHbwfgq7zW6Oq8pRN25K/wFF09bbYBWK2wAAAnBJREFUOI2t1MuKXUUUxvFf1dl2e03nYqRJn5iIMWh0EFDRDEQQwYlP4EBwLPgWDswr+ASCII6SSUwGAUEEYzSN12AaetPEDJLuGNPn9NnLwV7H7DQZiQUFm6q1v1rrv74q/udR2rZdwF48hhECs9wfoez6Zxtb2Oy6LmqtoOu6GI/HGjyNd3EogwueSNFtTHOtw8P4G5fxBUSEUopS+nMbjPFOBq9iAW9iE1dxPeO2sZzxz2K11hp50GYp5Sa2mwy+gYv4FPtwGtdwBt9hEXfwHD7CG3g/xXbwM75t2/ZqM2AUEdGVUroBx66UshMRs9FoFLPZ7HoeXPBQxi3jFbyOT+qQ9srKyvxzknMWEQV1MpnIjG7j5oDxWXyDx3HqPsG2bSseyQYdxtIcdnbzURzD8RQ8hv24m3PlPkEcyNT3ZfCJiDiErmkaemsdxUH8hj14CU9ltk11zxIVL+LDhDzFKbw9yLDiFi7h8+S5pfcrRM2gCZ7E8wn7ND7GRgJfnE6nuw1ePMD4Vd+pyI2qt8FWlhC59q8TEsdr+ABv6Zsxnes1g9O6BL2E9xL2M1gbJHAbvyaz5azg+2R/FJO54Eh/pdbwU5a+oDf8qt6PIuJOCu7NJK4k08MZv9ZkGSP9VbuAH/W3R7L9CzsREbl+EEcy28ALWdUVfN0ks1HOu2h3MQt0+Qgs4SRO4LPE9Dv+wA+40egtcktvkUX3HgMDUaWUHbyc/M7gy9zvsorNiIgmBc7j1Tz5iIGvdmW6J5twLiKulfk16t+BgKbrummt9Sv8mc1YHAgNR8mYy/hlsBapaDwes76+XjY2Nh7w/38b/wDi0eOpYYKrzQAAAABJRU5ErkJggg==",
    "cil-view-quilt":
        "iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAC4GlUWHRYTUw6Y29tLmFkb2JlLnhtcAABAFVURi04AFhNTDpjb20uYWRvYmUueG1wADiNnVRLbtswEL0KoW5aoBRJfS0iapDaaeOF2iAxkG5pkrKFSKIq0rGdq3XRI/UKpWzLcdLECSpAADl88+YNZzgnp6uG8VtpwFTOijp1/vz67YBCpM5NmOGsGcp5cXHfyuv7bxN+f8sT4Zx+AicruqqaShoGVlVZa7pKHSbUVFK77szIARuIuU2ds+4A/MguwVC1EoRuBDkJBiBOXBIF2I8+Ag+TBOEBIj7EhOKIhjHYfY6N1oqcXo2+7GLZXerMjWkoQsvl0l36rmpniCSJ5fCQ50GLgHpdG7aCtX7XM4yk5m3RmELVoNuzqVqY1HH6FKpmT1trd5OOy1WFVqxBxMWoBwq+xzWLttwEFxzJUlayNtpiyR7bzJVReq5eoN4fPwpglWTZcS1VtUdrc35njqP1ZN1IdCW1WrRcnt9Zme8694YOW8mMaidKlX2hLntNwLO+4P1NUQu11B8OHOTI/qnjYQ9DbEvmT3BCQ0wDz64pxltopkSRrw+hIcTehMQ0tOj4EdS2jGCGvQoWnOaqrZhNuKjYTKKmnjlgf410qErV2sCWxT+0j4fDy1blRWkP9NXXz2B8PoxIEkXQc8lGQ5bRca0Nq7kcj1LHWtyiEJQxiQnzOfT8CEMigggmTEiYyyiPRE7klIvef6T4omuBzn/7GoTiluNBBg9JIITvQe7ZVidBkMNBHgrIWM5CLwmigAc92/e2sA+SlYesnSphGeNg6uMpG8BAxCFkPJBwIFgEGc5jzx+IPOZR1/ZbpotC2xqvd8/gWv7crcoCbJqHMt49itThm+LafLbm4pn7eFPknf9yLuujXbKFaZWbJWvl2cxm+WoXopfEa3Z3XPrbSvmv9Gcb8X+k75z4nNUzaScs2iSDHoqCntYLPZlbvckOww28n8J2s5/jsrbUrZ3SfwHQzdoVN7GbKgAAAeZJREFUOI2t1LtqFVEUBuBvz0xOvMVLEfAEMUhUtFARvIC2FnYWvoGtz+RDWFgIEkgpVtoJVl6m8JYUkmiSM9ti1ujO4UgKs2Axe63551/X2RywpLZtT2EBo8KfMUEVup9kbGGjwQOcxxw2g2CEI/gVwP3IjmIdaw3u4zS+4n0Qn8EVfMCbfbKc4HIksd6E8wWeLy0tvWrbdh538QhreBJBckGSivMOHuIe5pqIPgktQV2cu5TSds5ZSj1PziX3n0AZ1ZBhmopa2innnHqePJ1dKgIn5H/1Jg2RU0oZues6OeeBtcxqeHbQTDOFTPR9W84534SqqkqCMtOMFRzDZBZh1vdwQd/oC8W7oecDJkXwZWyLtZklVQDe4WXYP3Eb5/AFqziMXf2uLqKZRZgiky39Dj61t/lb+IRnqItsb2G+CUfay6kKgnX9ctcppd2c83f8wEaQNlHyt6goDVOe2NvwrrATqlidutAh8IBJyEPJGVXbtiP9dLvQOmzFs5uyy0FpQlci7QrzuI6z+v/7RmA2cSmwI1zVXwo74V/E2wYfcVF/QdyJj0/iOK4FsNJPc4wT8f5xYLv4dhOfG/0Ul3HI391KRRlDiUPP0gx/rR/g66brulUHIHVdG4/HmjRcIf8pXddB/g15iZ9dQeGHIgAAAABJRU5ErkJggg==",
}

_ICON_CACHE = {}

try:
    from PIL import Image, ImageTk
    _HAVE_PIL = True
except Exception:
    _HAVE_PIL = False


def tint_icon(name, color, size=18):
    """把内嵌图标按 color 重新着色，返回 PhotoImage；没装 Pillow 则返回 None。

    引用缓存在 _ICON_CACHE 里，防止被 GC 回收后图标消失。
    """
    if not _HAVE_PIL or not name:
        return None
    key = (name, color, size)
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    photo = None
    try:
        import base64
        import io as _io
        im = Image.open(_io.BytesIO(base64.b64decode(ICON_B64[name])))
        im = im.convert("RGBA").resize((size, size), Image.LANCZOS)
        rgb = (int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16))
        flat = Image.new("RGBA", im.size, rgb + (255,))
        flat.putalpha(im.split()[-1])
        photo = ImageTk.PhotoImage(flat)
    except Exception:
        photo = None
    _ICON_CACHE[key] = photo
    return photo


def setup_mpl_cjk():
    """给 matplotlib 指定一个中文字体。

    默认字体 DejaVu Sans 不含汉字，图表里的中文（标题 / 轴标签）会渲染成
    方框（就是看到的"乱码"）。这里按优先级挑一个系统里真实存在的 CJK 字体，
    并关掉 unicode_minus 以免负号也变方框。失败时静默返回。
    """
    try:
        import matplotlib
        from matplotlib import font_manager
        have = set(f.name for f in font_manager.fontManager.ttflist)
        for cand in ("Microsoft YaHei", "Microsoft YaHei UI", "DengXian",
                     "SimHei", "SimSun", "KaiTi", "FangSong"):
            if cand in have:
                cur = list(matplotlib.rcParams.get("font.sans-serif") or [])
                matplotlib.rcParams["font.sans-serif"] = [cand] + [
                    c for c in cur if c != cand]
                break
        matplotlib.rcParams["axes.unicode_minus"] = False
        return matplotlib.rcParams["font.sans-serif"][0]
    except Exception:
        return ""

class LeftNotebook(ttk.Frame):
    """左侧竖排菜单 + 右侧内容区，用来替代 ttk.Notebook。

    用法与 Notebook 基本兼容，只是页面要建在 nb.body 上：

        nb = LeftNotebook(parent)
        page = ttk.Frame(nb.body)
        nb.add(page, text="xxx", icon="cil-home")

    点顶部「≡」按钮（或调 toggle()）可收起 / 展开菜单，带宽度动画。

    行结构 = 指示条 + 图标 Label + 文字 Label，**行高固定**。
    收起时只对文字 Label 做 pack_forget()，图标的大小/位置和行高一律不变。

    ⚠ 这里刻意不用 tk.Button：Button 在 compound="left" 且 text="" 时会把
    -padx/-pady 一起丢掉，表现为行高从 43 塌到 20、图标被挤到最左边
    （看起来像"图标缩小了"）；而有 text 时又必须 compound="left" 才显示文字。
    用 Label 拼装可以同时满足"文字要显示"和"收起时只藏文字"。
    """

    def __init__(self, master, menu_width=200, collapsed=54, row_h=42, **kw):
        ttk.Frame.__init__(self, master, **kw)
        p = PALETTE
        self.p = p
        self.w_full = int(menu_width * SCALE)
        self.w_collapsed = int(collapsed * SCALE)
        self.row_h = int(row_h * SCALE)      # 固定行高：收起/展开完全一致
        self.opened = True
        self._job = None
        self._pages = []                     # 页面 frame
        self._rows = []                      # [row, ind, lab_i, lab_t, text, icon]
        self._groups = []                    # 分组名（按 layout 指定顺序）
        self._order = []                     # [(group, [idx, ...]), ...] 视觉顺序
        self._grp_rows = []                  # [frame, lab] 分组标题行（收起时藏文字）
        self._grp_cache = {}                 # 组名 -> 标题行 frame
        self._lead_spacer = None              # 首个"无标题散项"前的细留白
        self._groups_of = {}                 # idx -> group 名
        self.current = None
        self.on_change = None

        self.menu = tk.Frame(self, bg=p["menu_bg"], width=self.w_full,
                             highlightthickness=0)
        self.menu.pack(side="left", fill="y")
        self.menu.pack_propagate(False)      # 宽度由动画控制

        tk.Frame(self, bg=p["border"], width=1).pack(side="left", fill="y")

        self.body = ttk.Frame(self)
        self.body.pack(side="left", fill="both", expand=True)

        self._build_top()
        self._build_scroll()

    # ---------------------------------------------------------- 顶栏
    def _build_top(self):
        p = self.p
        top = tk.Frame(self.menu, bg=p["menu_bg"], height=int(38 * SCALE))
        top.pack(fill="x", side="top")
        top.pack_propagate(False)
        self.b_toggle = tk.Button(
            top, text="\u2261", command=self.toggle,
            bg=p["menu_bg"], fg=p["menu_fg"], relief="flat", bd=0,
            activebackground=p["menu_hover"], activeforeground=p["accent"],
            font=(FONT_FAMILY, int(11 * SCALE), "bold"),
            anchor="w", padx=int(14 * SCALE), cursor="hand2")
        self.b_toggle.pack(fill="both", expand=True)
        tk.Frame(self.menu, bg=p["border"], height=1).pack(fill="x")

    # ---------------------------------------------------------- 滚动容器
    def _build_scroll(self):
        """顶栏下面放 Canvas + 内框，实现滚轮上下滑动。

        行/分组一律 pack 到 self.list_frame（内框），不再直接进 self.menu，
        这样宽度动画（改 self.menu 的 width）和收起逻辑都不受影响。
        """
        p = self.p
        self.canvas = tk.Canvas(self.menu, bg=p["menu_bg"], bd=0,
                                highlightthickness=0, takefocus=0)
        # 每格滚动 = 0.8 行，滚起来和列表节奏一致
        self.canvas.configure(yscrollincrement=max(1, int(self.row_h * 0.8)))
        self.canvas.pack(side="top", fill="both", expand=True)
        self.list_frame = tk.Frame(self.canvas, bg=p["menu_bg"])
        self._win = self.canvas.create_window((0, 0), window=self.list_frame,
                                             anchor="nw")
        self.list_frame.bind("<Configure>", self._on_list_cfg)
        self.canvas.bind("<Configure>", self._on_canvas_cfg)
        for w in (self.canvas, self.list_frame):
            self._bind_wheel(w)

    def _on_list_cfg(self, _e=None):
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except Exception:
            pass

    def _on_canvas_cfg(self, e):
        try:
            self.canvas.itemconfigure(self._win, width=e.width)
        except Exception:
            pass

    def _bind_wheel(self, w):
        """滚轮：子控件收不到时也能滚（Tk 只发给指针下的控件）。"""
        w.bind("<MouseWheel>", self._on_wheel, add="+")

    def _on_wheel(self, e):
        d = getattr(e, "delta", 0) or 0
        if not d:
            return "break"
        try:
            self.canvas.yview_scroll(int(-d / 120), "units")
        except Exception:
            pass
        return "break"

    # ---------------------------------------------------------- 页面
    def _add_group(self, name):
        """插入一条分组标题行（小号灰字 + 下细分隔线）。

        分组标题不可点击、不参与选中；收起菜单时与 tab 文字一起隐藏。
        """
        p = self.p
        wrap = tk.Frame(self.list_frame, bg=p["menu_bg"])
        # 顶部留白，让相邻两组之间视觉分层（收起态也保留，行距不跳动）
        tk.Frame(wrap, bg=p["menu_bg"], height=int(9 * SCALE)).pack(fill="x")
        lab = tk.Label(wrap, text=name, bg=p["menu_bg"], fg=p["muted"],
                       anchor="w", bd=0, highlightthickness=0,
                       font=(FONT_FAMILY, int(8 * SCALE), "bold"))
        lab.pack(fill="x", padx=(int(13 * SCALE), 0))
        rule = tk.Frame(wrap, bg=p["border"], height=1)
        rule.pack(fill="x", padx=(int(10 * SCALE), int(10 * SCALE)),
                  pady=(int(5 * SCALE), 0))
        tail = tk.Frame(wrap, bg=p["menu_bg"], height=int(4 * SCALE))
        tail.pack(fill="x")
        # [wrap, lab, rule, tail]；收起/展开都不动 pack 顺序，只改文字
        for _w in (wrap, lab, rule, tail):
            self._bind_wheel(_w)
        self._grp_rows.append([wrap, lab, rule, tail])
        return wrap

    def add(self, child, text="", icon=None, group=None, **kw):
        idx = len(self._rows)
        p = self.p
        self._pages.append(child)
        text = (text or "").strip()
        self._groups_of[idx] = (group or "")

        row = tk.Frame(self.list_frame, bg=p["menu_bg"],
                       height=self.row_h, cursor="hand2")
        row.pack(fill="x")
        row.pack_propagate(False)            # 行高不受内容影响

        ind = tk.Frame(row, bg=p["menu_bg"], width=int(3 * SCALE))
        ind.pack(side="left", fill="y")

        # 图标：padx 写死，收起/展开位置完全一致
        lab_i = tk.Label(row, bg=p["menu_bg"], bd=0, highlightthickness=0,
                         cursor="hand2")
        lab_i.pack(side="left", fill="y", padx=(int(10 * SCALE), 0))

        # 文字：收起时整块 pack_forget，不影响图标
        lab_t = tk.Label(row, text=" " + text, bg=p["menu_bg"],
                         fg=p["menu_fg"], anchor="w", bd=0,
                         highlightthickness=0, cursor="hand2",
                         font=(FONT_FAMILY, int(10 * SCALE)))
        lab_t.pack(side="left", fill="y", padx=(int(8 * SCALE), 0))

        for wgt in (row, ind, lab_i, lab_t):
            wgt.bind("<Button-1>", lambda e, i=idx: self.select(i))
            wgt.bind("<Enter>", lambda e, i=idx: self._hover(i, True))
            wgt.bind("<Leave>", lambda e, i=idx: self._hover(i, False))
            self._bind_wheel(wgt)

        self._rows.append([row, ind, lab_i, lab_t, text, icon])
        child.pack_forget()
        if idx == 0:
            self.select(0)
        self._set_text(self.opened)          # 收起态下新加的项也不显示文字
        return idx

    # ---------------------------------------------------------- 选中 / 悬停
    def select(self, idx):
        if not (0 <= idx < len(self._pages)):
            return
        p = self.p
        for i, (row, ind, lab_i, lab_t, text, icon) in enumerate(self._rows):
            on = (i == idx)
            bg = p["accent_soft"] if on else p["menu_bg"]
            img = tint_icon(icon, p["accent"] if on else p["menu_fg"])
            row.configure(bg=bg)
            lab_i.configure(bg=bg)
            if img:
                lab_i.configure(image=img)
                lab_i.image = img            # 防 GC（_ICON_CACHE 也留了一份）
            lab_t.configure(
                bg=bg,
                fg=p["accent"] if on else p["menu_fg"],
                font=(FONT_FAMILY, int(10 * SCALE),
                      "bold" if on else "normal"))
            ind.configure(bg=p["accent"] if on else p["menu_bg"])
        for i, pg in enumerate(self._pages):
            if i == idx:
                pg.pack(fill="both", expand=True)
            else:
                pg.pack_forget()
        self.current = idx
        if self.on_change:
            self.on_change(idx)

    def _hover(self, idx, on):
        if not (0 <= idx < len(self._rows)) or idx == self.current:
            return                            # 选中态保持不变
        row, ind, lab_i, lab_t, text, icon = self._rows[idx]
        bg = self.p["menu_hover"] if on else self.p["menu_bg"]
        row.configure(bg=bg)
        lab_i.configure(bg=bg)
        lab_t.configure(bg=bg)

    # ---------------------------------------------------------- 收起 / 展开
    def toggle(self):
        self.opened = not self.opened
        self._set_text(self.opened)          # 只动文字 Label
        self._animate(self.w_full if self.opened else self.w_collapsed)

    def _set_text(self, show):
        """收起 = 只把文字 Label 摘掉；图标大小/位置、行高都不变。"""
        # 分组标题：只改文字，**完全不动 pack 顺序**（避免 before= 参照
        # 未 packed 控件而抛错，也避免标题跑到菜单末尾）。
        for wrap, lab, rule, tail in self._grp_rows:
            name = lab._full_name if hasattr(lab, "_full_name") \
                else lab.cget("text")
            if not hasattr(lab, "_full_name"):
                lab._full_name = name                     # 记住完整组名
            want = name if show else ""
            if str(lab.cget("text")) != want:
                lab.configure(text=want)
        for row, ind, lab_i, lab_t, text, icon in self._rows:
            mapped = bool(lab_t.winfo_ismapped())
            if show and not mapped:
                lab_t.pack(side="left", fill="y", padx=(int(8 * SCALE), 0))
            elif not show and mapped:
                lab_t.pack_forget()
        try:
            self.b_toggle.configure(
                text=("\u2261  收起菜单") if show else "\u2261")
        except Exception:
            pass

    def layout(self, order):
        """按 order 指定的分组顺序重排菜单（在全部 add() 之后调用一次）。

        order = [(组名, [页索引, ...]), ...]：组名空串 = 无标题的散项。
        只有视觉顺序受它控制；self._pages / self._rows 的索引一律不变，
        因此 select(idx) / on_change 等调用方逻辑完全不受影响。
        """
        p = self.p
        want = []
        used = set()
        for gname, idxs in order:
            for i in idxs:
                if i in used or not (0 <= i < len(self._rows)):
                    continue
                used.add(i)
                want.append((gname, i))
        # 未被 order 覆盖的页按原顺序追加，行为可预期
        for i in range(len(self._rows)):
            if i not in used:
                want.append((self._groups_of.get(i, ""), i))

        # 1) 先整体摘掉，避免 pack 顺序残留
        for row, ind, lab_i, lab_t, text, icon in self._rows:
            row.pack_forget()
        for row in list(self._grp_rows):
            row[0].pack_forget()
        if self._lead_spacer is not None:
            self._lead_spacer.pack_forget()

        # 2) 重建分组标题行（按新的组顺序与组名）
        titles = []
        seen = []
        for gname, i in want:
            if gname and gname not in seen:
                seen.append(gname)
                titles.append(gname)
        self._grp_rows = []
        self._grp_cache = {}
        for gname in titles:
            self._grp_cache[gname] = self._add_group(gname)
        self._groups = titles

        # 3) 按 want 顺序重新 pack（组名变化时先插标题）
        #    若首个条目是无标题散项，先垫一条细留白，避免与顶栏贴死
        if want and not want[0][0]:
            if self._lead_spacer is None:
                self._lead_spacer = tk.Frame(self.list_frame,
                                             bg=p["menu_bg"],
                                             height=int(5 * SCALE))
            self._lead_spacer.pack(fill="x")
        cur = None
        for gname, i in want:
            if gname != cur:
                cur = gname
                if gname:
                    self._grp_cache[gname].pack(fill="x")
            self._rows[i][0].pack(fill="x")

        self._order = want
        self._set_text(self.opened)          # 当前收起态下文字/标题保持一致
        self.select(self.current or 0)       # 重绘选中态（背景/图标/指示条）

    def _grp_anchor(self, wrap):
        """兼容用：返回分组标题行在 pack 顺序里的下一条。"""
        if isinstance(wrap, (list, tuple)):
            wrap = wrap[0]
        kids = wrap.master.pack_slaves()
        try:
            i = kids.index(wrap)
        except ValueError:
            return None
        return kids[i + 1] if i + 1 < len(kids) else None

    def _animate(self, target):
        if self._job:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        cur = self.menu.winfo_width() or (
            self.w_full if self.opened else self.w_collapsed)
        step = max(8, int(18 * SCALE))

        def tick():
            nonlocal cur
            if cur == target:
                self._job = None
                return
            cur = (min(target, cur + step) if cur < target
                   else max(target, cur - step))
            self.menu.configure(width=cur)
            self._job = self.after(8, tick)

        tick()


# ------------------------------------------------------------------ 执行器
SOLTYPE_CN = {
    "Magnetostatic": "静磁",
    "EddyCurrent": "交流（涡流）",
    "Transient": "瞬态",
    "Electrostatic": "静电",
    "DCConduction": "直流传导",
    "ACConduction": "交流传导",
    "ElectricTransient": "电瞬态",
}


def _parse_amount(txt):
    """解析「数值+单位」，返回 (float, 单位或空串)。失败返回 (None, "")。"""
    s = str(txt or "").strip().replace(" ", "")
    if not s:
        return None, ""
    i = 0
    while i < len(s) and (s[i].isdigit() or s[i] in ".+-"):
        i += 1
    head, unit = s[:i], s[i:]
    try:
        return float(head), unit
    except Exception:
        return None, ""


def _soltype_label(soltype):
    """求解类型英文名 -> 「中文（英文）」；未知类型原样显示，空串显示 -。"""
    s = str(soltype or "").strip()
    if not s:
        return "-"
    cn = SOLTYPE_CN.get(s)
    return "%s（%s）" % (cn, s) if cn else s


def _no_window_kwargs():
    """Windows：让后端子进程不弹控制台窗口。

    GUI（console=False 的 exe）用 subprocess 启动 **控制台版** python 时，
    Windows 默认会给子进程新建一个控制台窗口 —— 就是点「扫描当前设计」
    时一闪而过/常驻的那个命令行窗口。加 CREATE_NO_WINDOW 即可不建控制台，
    再用 startupinfo(SW_HIDE) 双保险。

    注意：不能用 pythonw.exe 代替 —— 它没有 stdout，GUI 依赖子进程 stdout
    里回传的 @@JSON@@ / @@CURBAR@@ / @@LOSSBARALL@@，会直接失效。
    stdout=PIPE 与 CREATE_NO_WINDOW 兼容，回传不受影响。
    """
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000            # CREATE_NO_WINDOW
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0                      # SW_HIDE
            kw["startupinfo"] = si
        except Exception:
            pass
    return kw


class Runner:
    """后台跑子进程，输出经队列送回主线程，避免界面卡死。"""

    def __init__(self, log, on_done, on_state, root=None):
        self.log = log
        self.on_done = on_done
        self.on_state = on_state
        self.root = root
        self.q = queue.Queue()
        self.proc = None
        self.th = None
        self.running = False

    def _env(self):
        e = dict(os.environ)
        # 关键：清掉外部环境（如 WorkBuddy 沙箱）可能注入的 PYTHON* 变量。
        # 否则后端子进程会继承到与本机 python 不一致的 stdlib 路径，
        # 触发 "python312.dll conflicts" 之类的 ABI 冲突。
        for k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
                  "PYTHONNOUSERSITE", "PYTHONUSERBASE"):
            e.pop(k, None)
        if getattr(sys, "frozen", False):
            # 保险: 剥掉 PyInstaller 塞进 PATH 的临时解压目录(_MEIxxx/_internal)
            e["PATH"] = os.pathsep.join(
                p for p in e.get("PATH", "").split(os.pathsep)
                if "_MEI" not in p and os.path.basename(p) != "_internal")
        e["PYTHONIOENCODING"] = "utf-8"
        e["PYTHONDONTWRITEBYTECODE"] = "1"
        return e

    def start(self, argv, tag=""):
        if self.running:
            self.log("!! 上一个后台任务仍在运行，本次点击已被忽略——"
                     "点顶部【中止】结束旧任务后再试", "err")
            return
        self.running = True
        self.on_state(True)
        self.log("\n$ %s\n" % " ".join(os.path.basename(a) if i == 0 else a
                                       for i, a in enumerate(argv)), "cmd")
        try:
            self.proc = subprocess.Popen(
                argv, cwd=WORKDIR, env=self._env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                **_no_window_kwargs())   # 不弹控制台窗口
        except Exception as ex:
            self.log("!! 启动失败: %s" % ex, "err")
            self.running = False
            self.on_state(False)
            return

        def reader():
            try:
                for line in self.proc.stdout:
                    self.q.put(line.rstrip("\r\n"))
            except Exception as ex:
                self.q.put("!! 读取输出失败: %s" % ex)
            self.proc.wait()
            self.q.put(("__EXIT__", self.proc.returncode))

        self.th = threading.Thread(target=reader, daemon=True)
        self.th.start()
        self._poll(tag)

    def _poll(self, tag):
        done = False
        code = 0
        try:
            while True:
                item = self.q.get_nowait()
                if isinstance(item, tuple) and item[0] == "__EXIT__":
                    done, code = True, item[1]
                    break
                self.log(item, "err" if (item.startswith("!!")
                                         or "FAIL" in item or "ERR" in item)
                         else ("ok" if "[OK]" in item else ""))
        except queue.Empty:
            pass
        if done:
            self.running = False
            self.on_state(False)
            self.log("---- 结束（退出码 %d）----" % code,
                     "err" if code else "ok")
            self.on_done(tag, code)
        else:
            (self.root or tk._default_root).after(90, lambda: self._poll(tag))

    def stop(self):
        if self.proc and self.running:
            try:
                self.proc.terminate()
                self.log("!! 已请求中止", "err")
            except Exception as ex:
                self.log("!! 中止失败: %s" % ex, "err")


# ------------------------------------------------------------- 入栈/出栈面板
class StackPanel(ttk.Frame):
    """左边候选池 + 中间按钮 + 右边栈（有序）。支持过滤、多选、双击。"""

    def __init__(self, master, left_title="候选", right_title="已入栈",
                 on_change=None, show_cu=True, prefix_values=None):
        ttk.Frame.__init__(self, master)
        self.on_change = on_change
        self.show_cu = show_cu
        self.prefix_values = list(prefix_values or [])
        self.pool_all = []
        self.pool_copper = []

        # 过滤
        top = ttk.Frame(self)
        top.pack(fill="x", pady=(2, 4))
        ttk.Label(top, text="过滤:").pack(side="left")
        self.fvar = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.fvar, width=18)
        e.pack(side="left", padx=4)
        e.bind("<KeyRelease>", lambda _e: self._refill())
        if self.show_cu:
            self.cuvar = tk.BooleanVar(value=True)
            ttk.Checkbutton(top, text="只看 copper", variable=self.cuvar,
                            command=self._refill).pack(side="left", padx=6)
        else:
            self.cuvar = tk.BooleanVar(value=False)
        if self.prefix_values:
            ttk.Label(top, text="前缀:").pack(side="left", padx=(10, 2))
            self.pvar = tk.StringVar(value="全部")
            cb = ttk.Combobox(top, textvariable=self.pvar, width=13,
                              state="readonly",
                              values=["全部"] + self.prefix_values + ["其它"])
            cb.pack(side="left")
            cb.bind("<<ComboboxSelected>>", lambda _e: self._refill())
        else:
            self.pvar = None
        ttk.Button(top, text="清空过滤", width=9,
                   command=lambda: (self.fvar.set(""), self._refill())
                   ).pack(side="left", padx=6)

        body = tk.PanedWindow(self, orient=tk.HORIZONTAL, sashwidth=6, sashrelief="flat",
                            bg=PALETTE["bg"], bd=0)
        body.pack(fill="both", expand=True)

        # 左
        lf = ttk.Frame(body)
        body.add(lf, minsize=150, stretch="always")
        self.llab = ttk.Label(lf, text=left_title)
        self.llab.pack(anchor="w")
        self.lbox = tk.Listbox(lf, selectmode=tk.EXTENDED, height=12,
                               **listbox_kw())
        lsb = ttk.Scrollbar(lf, orient="vertical", command=self.lbox.yview)
        lsb2 = ttk.Scrollbar(lf, orient="horizontal", command=self.lbox.xview)
        self.lbox.configure(yscrollcommand=lsb.set, xscrollcommand=lsb2.set)
        self.lbox.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        lsb2.pack(side="bottom", fill="x")
        self.lbox.bind("<Double-Button-1>", lambda _e: self.push())

        # 中
        mid = ttk.Frame(body, width=86)
        body.add(mid, minsize=86, stretch="never")
        midp = ttk.Frame(mid)
        midp.pack(fill="both", expand=True, padx=4)
        ttk.Button(midp, text="入栈 >>", command=self.push).pack(fill="x", pady=3)
        ttk.Button(midp, text="<< 出栈", command=self.pop).pack(fill="x", pady=3)
        ttk.Button(midp, text="全部入栈", command=self.push_all).pack(fill="x", pady=3)
        ttk.Button(midp, text="清空栈", command=self.clear).pack(fill="x", pady=3)

        # 右
        rf = ttk.Frame(body)
        body.add(rf, minsize=150, stretch="always")
        self.rlab = ttk.Label(rf, text=right_title)
        self.rlab.pack(anchor="w")
        self.rbox = tk.Listbox(rf, selectmode=tk.EXTENDED, height=12,
                               **listbox_kw())
        rsb = ttk.Scrollbar(rf, orient="vertical", command=self.rbox.yview)
        rsb2 = ttk.Scrollbar(rf, orient="horizontal", command=self.rbox.xview)
        self.rbox.configure(yscrollcommand=rsb.set, xscrollcommand=rsb2.set)
        self.rbox.pack(side="left", fill="both", expand=True)
        rsb.pack(side="right", fill="y")
        rsb2.pack(side="bottom", fill="x")
        self.rbox.bind("<Double-Button-1>", lambda _e: self.pop())

    # ---------------- 数据
    def set_pool(self, copper, allobjs=None):
        self.pool_copper = list(copper)
        self.pool_all = list(allobjs) if allobjs is not None else list(copper)
        self._refill()

    def _refill(self):
        src = self.pool_copper if (self.show_cu and self.cuvar.get()) \
            else self.pool_all
        kw = self.fvar.get().strip().lower()
        pre = self.pvar.get() if self.pvar is not None else "全部"
        out = []
        for x in src:
            nm = x.split("=")[0].strip()
            if self.prefix_values and pre != "全部":
                if pre == "其它":
                    if any(nm.startswith(p) for p in self.prefix_values):
                        continue
                elif not nm.startswith(pre):
                    continue
            if kw and kw not in x.lower():
                continue
            out.append(x)
        src = out
        self.lbox.delete(0, tk.END)
        for x in src:
            self.lbox.insert(tk.END, x)
        self.llab.configure(text="候选（%d）" % self.lbox.size())
        self._refresh()

    @property
    def stack(self):
        return list(self.rbox.get(0, tk.END))

    def _refresh(self):
        self.rlab.configure(text="已入栈（%d）" % self.rbox.size())
        if self.on_change:
            self.on_change()

    # ---------------- 操作
    def push(self):
        have = set(self.stack)
        for i in self.lbox.curselection():
            v = self.lbox.get(i)
            if v not in have:
                self.rbox.insert(tk.END, v)
                have.add(v)
        self._refresh()

    def push_all(self):
        have = set(self.stack)
        for i in range(self.lbox.size()):
            v = self.lbox.get(i)
            if v not in have:
                self.rbox.insert(tk.END, v)
                have.add(v)
        self._refresh()

    def pop(self):
        sel = list(self.rbox.curselection())
        if sel:                       # 有选中 -> 删除选中的
            for i in reversed(sel):
                self.rbox.delete(i)
        elif self.rbox.size():        # 没选中 -> 栈顶（最后入栈的）出栈
            self.rbox.delete(tk.END)
        self._refresh()

    def clear(self):
        self.rbox.delete(0, tk.END)
        self._refresh()


# ------------------------------------------------------------------- 主界面
# ------------------------------------------------------------------ matrix等效
MX_DEMO_MATRIX = (
    "LWindingA_1, 1.412u, 1.181u, 1.101u, 1.052u, 1.020u, 0.995u\n"
    "LWindingA_2, 1.181u, 1.459u, 1.133u, 1.074u, 1.041u, 1.015u\n"
    "LWindingA_3, 1.101u, 1.133u, 1.466u, 1.122u, 1.088u, 1.062u\n"
    "LWindingA_4, 1.052u, 1.074u, 1.122u, 1.497u, 1.055u, 1.031u\n"
    "LWindingA_5, 1.020u, 1.041u, 1.088u, 1.055u, 1.503u, 1.118u\n"
    "LWindingA_6, 0.995u, 1.015u, 1.062u, 1.031u, 1.118u, 1.488u")

MX_DEMO_PORTS = (
    "# P_Pri = (A1串A2) ∥ A3\n"
    "@P_Pri 串联\n"
    "S: LWindingA_1, LWindingA_2 | LWindingA_3\n"
    "@P_Sec1 串联\n"
    "LWindingA_4\n"
    "@P_Sec2 串联\n"
    "S: LWindingA_5, LWindingA_6\n")


def mx_parse_port_blocks(text):
    """解析「matrix等效」tab 的端口定义文本 -> [{'name','chain_mode','segments'}]。

    语法 (兼容 indcalc_core.parse_segment_line, 在其上扩展 '|' 支路分隔):
      @端口名 [串联|并联]   开一个端口块; 第二词 = 段间连接方式, 默认串联
      其余行 = 段定义:
        '[S:]A1, A2'      段内串联 (裸行默认串联)
        '[P:]A1, A2'      段内并联 (每层单支路)
        'S: A1, A2 | A3'  '|' 分隔并联支路 -> (A1串A2) ∥ A3
        层名前 '-'        该层反接 (同名端对调)
        '#' 注释行, 空行忽略
    """
    import re as _re  # noqa: F401  (保留给未来扩展)
    ports, cur, lineno = [], None, 0
    for raw in text.splitlines():
        lineno += 1
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@"):
            toks = line[1:].split()
            if not toks:
                raise ValueError("第 %d 行: @ 后缺少端口名" % lineno)
            chain = "series"
            if len(toks) > 1 and toks[1].lower() in ("并联", "parallel", "p"):
                chain = "parallel"
            cur = {"name": toks[0], "chain_mode": chain, "segments": []}
            ports.append(cur)
            continue
        if cur is None:
            raise ValueError("第 %d 行: 端口定义必须以 '@端口名' 行开头" % lineno)
        brs = []
        for part in line.split("|"):
            part = part.strip()
            if not part:
                continue
            mode, layers = _icc.parse_segment_line(part, "series")
            if mode == "parallel":
                brs.extend([[l] for l in layers])      # 段内并联 = 单层支路并联
            else:
                brs.append(list(layers))
        if not brs:
            raise ValueError("第 %d 行: 段内没有层" % lineno)
        cur["segments"].append({"branches": brs})
    if not ports:
        raise ValueError("端口定义为空")
    for p in ports:
        if not p["segments"]:
            raise ValueError("端口 %s 没有任何段" % p["name"])
    return ports


def mx_parse_par_sd(path):
    """解析 Maxwell Matrix 结果文件 DV*_SOL*_PAR<矩阵ID>_V*.sd (纯文本)。

    ⚠ 两种格式都要认（2026-09-16 修复，此前只认 (b) -> 多绕组矩阵一律读不出来）：

    (a) 真实 NxN 格式（2 个以上绕组的矩阵都是这种）：
          行1: 306 307 308 ... 351            <- 激励 ID 清单 (N 个, 有序)
          行2: -1.0 NSI(6.0)
          行3: 6.5e5 M([28 28]v1 v2 ... vN²)MR([28 28]...)MI([28 28]...)
        M([N M] 里的两个数字是**维度**，随后跟 N*M 个空格分隔的数值（行优先）。

    (b) 旧逐元素格式（本机 1x1 小矩阵是这种；N=1 时与 (a) 长得一样）：
          M([i j]value)MR([i j]value)MI([i j]value)
        —— 此时 [1 1] 既是维度也是下标，故旧代码"看着能跑"。

    返回 [{'lead': float|None, 'nsi': [..], 'ids': [..],
           'M': {(i, j): v}, 'MR': {...}, 'MI': {...}}, ...]
    其中 ids = 该行矩阵参与激励的 ID 顺序（仅 (a) 有；来自文件首行或 MatrixEntry）。
    """
    import re as _re2
    txt = open(path, encoding="utf-8", errors="replace").read()

    # ---- 文件首行的激励 ID 清单（多绕组矩阵: "306 307 308 ..."）。单选时也可能
    #      就是单个 ID（如 "453"）或 -1 等哨兵值 —— 只在全是正整数时采用。
    ids = []
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            continue
        if "M(" in s or "NSI(" in s or "=" in s:
            break                    # 到了数据行，停止
        toks = s.split()
        if toks and all(t.lstrip("+-").isdigit() for t in toks):
            cand = [int(t) for t in toks if int(t) > 0]
            if cand:
                ids = cand
        break

    def _vals_after(seg):
        """把 "[..]" 之后的内容按空格切成浮点列表（容忍换行/多余空白）。"""
        vs = []
        for t in seg.replace(")", " ").replace("(", " ").split():
            try:
                vs.append(float(t))
            except ValueError:
                pass
        return vs

    out = []
    for line in txt.splitlines():
        if "M(" not in line:
            continue
        rec = {"M": {}, "MR": {}, "MI": {}, "nsi": [], "lead": None,
               "ids": list(ids)}
        for tag in ("MR", "MI", "M"):     # 注意: 先 MR/MI 再 M, 免 "M(" 误配 "MR("
            for m in _re2.finditer(_re2.escape(tag) + r"\(\[([^\]]*)\]", line):
                head = m.group(1).split()
                if len(head) < 2:
                    continue
                try:
                    nr, nc = int(head[0]), int(head[1])
                except ValueError:
                    continue
                # 以 ")" 为界取数值段（矩阵 dump 的值不含 ")"）
                e = line.find(")", m.end())
                seg = line[m.end(): e if e > m.end() else len(line)]
                vs = _vals_after(seg)
                if nr * nc > 1 and len(vs) >= nr * nc:
                    # 真实格式: 维度头 + N*M 个值，行优先展开
                    for k in range(nr * nc):
                        rec[tag][(k // nc + 1, k % nc + 1)] = vs[k]
                elif vs:
                    # 逐元素格式: "[i j]v"，只有一个值
                    rec[tag][(nr, nc)] = vs[0]
        if not rec["M"] and not rec["MR"]:
            continue
        rec["nsi"] = [float(x) for x in
                      _re2.findall(r"NSI\(([-+0-9.eE]+)\)", line)]
        lm = _re2.match(r"\s*([-+0-9.eE]+)", line)
        if lm:
            rec["lead"] = float(lm.group(1))
        out.append(rec)
    return out


def mx_windings_from_aedt(aedt_path, dname):
    """从 .aedt 文本解析指定设计的 Winding(激励) 名与 Matrix(矩阵) 参数定义。

    设计块定位同 backend._temps_from_file (坑 #50 风格):
    $begin 'Maxwell3DModel' 块头附近 Name='<设计名>'。
    返回 (windings {id: name}, matrices {id: {'name':..,'sources':[...]}}); 失败 (None, None)
    """
    import re as _re3
    try:
        s = open(aedt_path, encoding="utf-8", errors="replace").read()
    except Exception:
        return None, None
    tgt = None
    for m in _re3.finditer(r"\$begin 'Maxwell3DModel'", s):
        head = s[m.start():m.start() + 2500]
        if _re3.search(r"Name='" + _re3.escape(dname) + r"'", head):
            tgt = m.start()
            break
    if tgt is None:
        return None, None
    end = s.find("$end 'Maxwell3DModel'", tgt)
    blk = s[tgt: end if end > tgt else len(s)]

    windings = {}
    for m in _re3.finditer(r"\$begin '(Winding[^']*)'", blk):
        se = blk.find("$end '" + m.group(1) + "'", m.start())
        seg = blk[m.start(): se if se > m.start() else m.start() + 20000]
        mi = _re3.search(r"\bID=(\d+)", seg)
        if mi:
            windings[int(mi.group(1))] = m.group(1)

    matrices = {}
    for m in _re3.finditer(r"\$begin '(Matrix\d+)'", blk):
        se = blk.find("$end '" + m.group(1) + "'", m.start())
        seg = blk[m.start(): se if se > m.start() else m.start() + 20000]
        if "MaxwellParameterType" not in seg:
            continue
        mi = _re3.search(r"\bID=(\d+)", seg)
        if not mi:
            continue
        matrices[int(mi.group(1))] = {
            "name": m.group(1),
            "sources": [int(x) for x in _re3.findall(r"Source=(\d+)", seg)]}
    return windings, matrices



class BarStylePanel(ttk.Frame):
    """柱状图弹窗的样式编辑面板（两行控件，改动即时回调 on_change）。

    可编辑项：标题开关+标题文本、X/Y 轴标签、X/Y 轴范围（空=自动）、
    柱颜色（取色器+预设色板）、数值标签开关。
    """

    PRESETS = ("#2563EB", "#DC2626", "#059669", "#D97706", "#7C3AED",
               "#334155")

    FONTS = ("Microsoft YaHei", "DengXian", "SimHei", "SimSun",
             "KaiTi", "FangSong", "Arial")

    def __init__(self, master, title="", xlabel="", ylabel="",
                 color="#2563EB", show_labels=True, on_change=None,
                 font="", fsize=None):
        ttk.Frame.__init__(self, master)
        self.on_change = on_change
        self.color = color
        self.v_title_on = tk.BooleanVar(value=bool(title))
        self.v_title = tk.StringVar(value=title or "")
        self.v_xlabel = tk.StringVar(value=xlabel or "")
        self.v_ylabel = tk.StringVar(value=ylabel or "")
        self.v_x0 = tk.StringVar()
        self.v_x1 = tk.StringVar()
        self.v_y0 = tk.StringVar()
        self.v_y1 = tk.StringVar()
        self.v_labels = tk.BooleanVar(value=bool(show_labels))
        self.v_font = tk.StringVar(value=font or "默认")
        self.v_fsize = tk.StringVar(value=str(fsize if fsize else 9))

        r1 = ttk.Frame(self)
        r1.pack(fill="x", pady=(2, 0))
        ttk.Checkbutton(r1, text="标题", variable=self.v_title_on,
                        command=self._fire).pack(side="left")
        ttk.Entry(r1, textvariable=self.v_title,
                  width=36).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="X轴标题:").pack(side="left")
        ttk.Entry(r1, textvariable=self.v_xlabel,
                  width=16).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="Y轴标题:").pack(side="left")
        ttk.Entry(r1, textvariable=self.v_ylabel,
                  width=16).pack(side="left", padx=(2, 0))

        self.r2 = r2 = ttk.Frame(self)
        r2.pack(fill="x", pady=(2, 2))
        ttk.Label(r2, text="X范围:").pack(side="left")
        ttk.Entry(r2, textvariable=self.v_x0,
                  width=7).pack(side="left", padx=(2, 0))
        ttk.Label(r2, text="~").pack(side="left")
        ttk.Entry(r2, textvariable=self.v_x1,
                  width=7).pack(side="left", padx=(0, 10))
        ttk.Label(r2, text="Y范围:").pack(side="left")
        ttk.Entry(r2, textvariable=self.v_y0,
                  width=7).pack(side="left", padx=(2, 0))
        ttk.Label(r2, text="~").pack(side="left")
        ttk.Entry(r2, textvariable=self.v_y1,
                  width=7).pack(side="left", padx=(0, 10))
        ttk.Label(r2, text="柱色:").pack(side="left")
        self.b_color = tk.Button(r2, width=3, relief="flat", bd=1,
                                 bg=self.color, activebackground=self.color,
                                 cursor="hand2", command=self._pick_color)
        self.b_color.pack(side="left", padx=(2, 2))
        for _c in self.PRESETS:
            tk.Button(r2, width=2, relief="flat", bd=1, bg=_c,
                      activebackground=_c, cursor="hand2",
                      command=lambda cc=_c: self._set_color(cc)
                      ).pack(side="left", padx=1)
        ttk.Checkbutton(r2, text="显示数值", variable=self.v_labels,
                        command=self._fire).pack(side="left", padx=(10, 0))

        r3 = ttk.Frame(self)
        r3.pack(fill="x", pady=(2, 2))
        ttk.Label(r3, text="字体:").pack(side="left")
        self.cfont = ttk.Combobox(r3, textvariable=self.v_font, width=14,
                                  state="readonly",
                                  values=["默认"] + list(self.FONTS))
        self.cfont.pack(side="left", padx=(2, 10))
        self.cfont.bind("<<ComboboxSelected>>", lambda _e: self._fire())
        ttk.Label(r3, text="字号:").pack(side="left")
        ttk.Entry(r3, textvariable=self.v_fsize,
                  width=4).pack(side="left", padx=(2, 10))
        ttk.Label(r3, text="（6~24，作用于标题/轴/刻度/数值）",
                  style="Muted.TLabel").pack(side="left")

        # trace 最后加：避免初始化期间的 set 触发回调
        for _sv in (self.v_title, self.v_xlabel, self.v_ylabel,
                    self.v_x0, self.v_x1, self.v_y0, self.v_y1,
                    self.v_fsize):
            _sv.trace_add("write", lambda *a: self._fire())

    def _fire(self):
        if self.on_change:
            self.on_change()

    def _set_color(self, c):
        self.color = c
        self.b_color.configure(bg=c, activebackground=c)
        self._fire()

    def _pick_color(self):
        from tkinter import colorchooser
        got = colorchooser.askcolor(color=self.color, parent=self)
        if got and got[1]:
            self._set_color(got[1])

    def get(self):
        def _num(s):
            s = (s or "").strip()
            if not s:
                return None
            try:
                return float(s)
            except ValueError:
                return None
        return dict(title_on=bool(self.v_title_on.get()),
                    title=self.v_title.get(),
                    xlabel=self.v_xlabel.get().strip(),
                    ylabel=self.v_ylabel.get().strip(),
                    xlim=(_num(self.v_x0.get()), _num(self.v_x1.get())),
                    ylim=(_num(self.v_y0.get()), _num(self.v_y1.get())),
                    color=self.color,
                    labels=bool(self.v_labels.get()),
                    font=(self.v_font.get()
                          if self.v_font.get() not in ("", "默认")
                          else None),
                    fsize=self._fnum())

    def _fnum(self):
        try:
            return min(max(float(self.v_fsize.get()), 6.0), 24.0)
        except ValueError:
            return None


def paint_bar_ax(ax, labels, vals, st):
    """按 BarStylePanel 的样式 dict 在 ax 上画柱状图（两个弹窗共用）。"""
    import numpy as np
    n = len(labels)
    x = np.arange(n)
    v = np.array(vals, dtype=float)
    fam = st.get("font") or None          # None = matplotlib 默认字体
    try:
        fsz = min(max(float(st.get("fsize") or 9), 6.0), 24.0)
    except (TypeError, ValueError):
        fsz = 9.0
    ax.clear()
    ax.set_facecolor("#FFFFFF")
    for sp_ in ("top", "right"):
        ax.spines[sp_].set_visible(False)
    for sp_ in ("left", "bottom"):
        ax.spines[sp_].set_color("#E1E7EF")
    ax.tick_params(colors="#6B7280", labelsize=fsz, length=0)
    ax.bar(x, v, width=(0.62 if n <= 16 else 0.42),
           color=st.get("color") or "#2563EB", linewidth=0)
    ax.set_xticks(x)
    if n <= 20:
        ax.set_xticklabels(labels, rotation=0, ha="center",
                           fontsize=fsz, fontfamily=fam)
    else:
        ax.set_xticklabels([])
    if st.get("labels"):
        for xi, vv in zip(x, v):
            ax.text(xi, vv, "%.4g" % vv, ha="center", va="bottom",
                    fontsize=fsz - 1, color="#6B7280", fontfamily=fam)
    if st.get("xlabel"):
        ax.set_xlabel(st["xlabel"], fontsize=fsz, color="#374151",
                      fontfamily=fam)
    elif n > 20:
        ax.set_xlabel("共 %d 项 · 名称过多已隐藏" % n,
                      fontsize=fsz - 1, color="#6B7280", labelpad=6,
                      fontfamily=fam)
    if st.get("ylabel"):
        ax.set_ylabel(st["ylabel"], fontsize=fsz, color="#374151",
                      fontfamily=fam)
    for _t in ax.get_yticklabels():
        _t.set_fontfamily(fam)
    ax.yaxis.grid(True, color="#E1E7EF", linewidth=0.8)
    ax.set_axisbelow(True)
    topv = float(v.max()) if n and v.size else 1.0
    yl = st.get("ylim") or (None, None)
    if yl[0] is not None or yl[1] is not None:
        ax.set_ylim(yl[0] if yl[0] is not None else 0.0,
                    yl[1] if yl[1] is not None
                    else (topv * 1.18 if topv > 0 else 1.0))
    else:
        ax.set_ylim(0, topv * 1.18 if topv > 0 else 1.0)
    xl = st.get("xlim") or (None, None)
    if xl[0] is not None or xl[1] is not None:
        ax.set_xlim(xl[0] if xl[0] is not None else -0.8,
                    xl[1] if xl[1] is not None else max(n - 0.2, 0.2))
    if st.get("title_on") and (st.get("title") or "").strip():
        ax.set_title(st["title"], pad=12, fontsize=fsz + 2,
                     color="#1F2937", fontfamily=fam)



class App:
    def __init__(self, root, cfg):
        self.root = root
        self.cfg = cfg
        self.pyaedt_py = tk.StringVar(value=cfg.get("python", ""))
        self.state = {}
        root.title("Maxwell 仿真批量后处理")
        root.geometry("%dx%d" % (int(1280 * SCALE), int(860 * SCALE)))
        root.minsize(int(900 * SCALE), int(640 * SCALE))
        root.resizable(True, True)
        root.configure(bg=PALETTE["bg"])

        # ---------------- 顶栏（对齐 PyDracula 的 title bar）
        _p = PALETTE
        hdr = tk.Frame(root, bg=_p["menu_bg"], height=int(44 * SCALE))
        hdr.pack(fill="x", side="top")
        hdr.pack_propagate(False)
        tk.Label(hdr, text="MaxwellPost", bg=_p["menu_bg"], fg=_p["text"],
                 font=(FONT_FAMILY, int(12 * SCALE), "bold")).pack(
            side="left", padx=(int(16 * SCALE), 10))
        tk.Label(hdr, text="Maxwell / PyAEDT 后处理工具", bg=_p["menu_bg"],
                 fg=_p["accent"],
                 font=(FONT_FAMILY, int(9 * SCALE))).pack(side="left")
        tk.Label(hdr, text="v2.1", bg=_p["menu_bg"], fg=_p["muted"],
                 font=(FONT_FAMILY, int(9 * SCALE))).pack(
            side="right", padx=int(16 * SCALE))
        tk.Frame(root, bg=_p["border"], height=1).pack(fill="x")

        self.runner = Runner(self.log, self.on_done, self.on_state, root=root)

        # ---------------- 标签页
        pw_main = tk.PanedWindow(root, orient=tk.VERTICAL, sashwidth=6, sashrelief="flat",
                            bg=PALETTE["bg"], bd=0)
        pw_main.pack(fill="both", expand=True, padx=0, pady=0)
        nb = LeftNotebook(pw_main)
        pw_main.add(nb, minsize=260, stretch="always")

        # ---- Tab 0: 总览 / 扫描（环境设置 + 扫描当前设计）
        t0 = ttk.Frame(nb.body)
        nb.add(t0, text="总览 / 扫描", icon="cil-home", group="仿真后处理")
        # ---------------- 环境设置（PyAEDT 解释器）
        envf = ttk.LabelFrame(t0, text="环境设置", style="Card.TLabelframe", padding=6)
        envf.pack(fill="x", padx=8, pady=6)
        er = ttk.Frame(envf)
        er.pack(fill="x", padx=6, pady=4)
        ttk.Label(er, text="PyAEDT 解释器：").pack(side="left")
        ttk.Entry(er, textvariable=self.pyaedt_py).pack(side="left", fill="x",
                                                        expand=True, padx=6)
        ttk.Button(er, text="浏览…", command=self._browse_py,
                   style="Accent.TButton").pack(side="left")
        ttk.Button(er, text="保存设置", command=self._save_cfg,
                   style="Accent.TButton").pack(side="left", padx=(6, 0))

        # ---------------- 扫描区
        top = ttk.LabelFrame(t0, text="当前激活的设计",
                             style="Card.TLabelframe", padding=6)
        top.pack(fill="x", padx=8, pady=6)

        r0 = ttk.Frame(top)
        r0.pack(fill="x", padx=6, pady=(4, 2))
        self.b_scan = ttk.Button(r0, text="扫描当前设计",
                                 command=self.do_scan,
                                 style="Accent.TButton")
        self.b_scan.pack(side="left")
        self.b_stop = ttk.Button(r0, text="中止", command=self.runner.stop,
                                 state="disabled")
        self.b_stop.pack(side="left", padx=6)
        self.v_status = tk.StringVar(value="未扫描")
        ttk.Label(r0, textvariable=self.v_status,
                  style="Muted.TLabel").pack(side="left", padx=10)

        r1 = ttk.Frame(top)
        r1.pack(fill="x", padx=6)
        self.v_proj = tk.StringVar(value="工程: -")
        self.v_des = tk.StringVar(value="设计: -")
        self.v_cs = tk.StringVar(value="坐标系: -")
        # 求解类型（静磁/交流/瞬态…）：紧挨「坐标系」，让用户一眼确认求解器
        self.v_soltype = tk.StringVar(value="求解类型: -")
        for v in (self.v_proj, self.v_des, self.v_cs, self.v_soltype):
            ttk.Label(r1, textvariable=v).pack(side="left", padx=(0, 18))

        r2 = ttk.Frame(top)
        r2.pack(fill="x", padx=6, pady=(2, 6))
        self.v_objs = tk.StringVar(value="物体: -")
        self.v_cu = tk.StringVar(value="copper: -")
        self.v_sec = tk.StringVar(value="剖面(Sheets): -")
        self.v_expr = tk.StringVar(value="表达式: -")
        self.v_res = tk.StringVar(value="结果: -")
        self.v_fpl = tk.StringVar(value="场图: -")
        for v in (self.v_objs, self.v_cu, self.v_sec, self.v_expr, self.v_res,
                  self.v_fpl):
            ttk.Label(r2, textvariable=v).pack(side="left", padx=(0, 16))

        # 求解点：层级树 Setup ▸ Freq ▸ 参数（可多组）▸ 取值
        r3 = ttk.Frame(top)
        r3.pack(fill="both", expand=False, padx=6, pady=(2, 6))
        _l3 = ttk.Frame(r3)
        _l3.pack(side="left", fill="y")
        ttk.Label(_l3, text="求解点:").pack(anchor="w")
        ttk.Button(_l3, text="全部展开", width=9,
                   command=lambda: self._var_expand_all(True)).pack(
            pady=(4, 2))
        ttk.Button(_l3, text="全部折叠", width=9,
                   command=lambda: self._var_expand_all(False)).pack()
        _m3 = ttk.Frame(r3)
        _m3.pack(side="left", fill="both", expand=True, padx=(6, 6))
        self.tree_var = ttk.Treeview(_m3, show="tree", height=4,
                                     selectmode="browse")
        _vsb = ttk.Scrollbar(_m3, orient="vertical",
                             command=self.tree_var.yview)
        self.tree_var.configure(yscrollcommand=_vsb.set)
        self.tree_var.pack(side="left", fill="both", expand=True)
        _vsb.pack(side="left", fill="y")
        self.tree_var.bind("<<TreeviewSelect>>", self._var_on_select)
        _r3 = ttk.Frame(r3)
        _r3.pack(side="left", fill="both", expand=True)
        ttk.Label(_r3, text="层级：Setup ▸ Freq ▸ 参数 ▸ 取值",
                  style="Muted.TLabel").pack(anchor="w")
        self.v_varst = tk.StringVar(value="")
        ttk.Label(_r3, textvariable=self.v_varst, style="Muted.TLabel",
                  wraplength=360, justify="left").pack(anchor="w", pady=(4, 0))
        self.varcols = {}      # 变量取值列（Freq/参数）
        self.varunsolved = []  # 已定义但未求解的参数扫描变量
        self.varhist = []      # 历史多取值列（不作参数）
        self.varsolved = {}    # 参数 -> 已求解取值
        self.var_pins = []     # 当前选择的引脚 [(参数, 取值), ...]
        self.var_nodes = {}    # iid -> (kind, payload)
        self.varinfo = {}      # "setup : sweep" -> [已求解 variation, ...]
        self.var_cur = None


        # ---------------- 剖面 & 场计算器变量（2026-09-10 由原独立 tab 迁入，
        #                 总览的子 tab：左 = 子 tab 导航，右 = 对应栈内容）
        mgmt = ttk.Frame(t0)
        mgmt.pack(fill="both", expand=True)
        mgmt.grid_columnconfigure(2, weight=1)
        mgmt.grid_rowconfigure(0, weight=1)

        _p = PALETTE
        subnav = tk.Frame(mgmt, bg=_p["menu_bg"], width=int(150 * SCALE),
                          highlightthickness=0)
        subnav.grid(row=0, column=0, sticky="ns")
        subnav.pack_propagate(False)
        tk.Frame(mgmt, bg=_p["border"], width=1).grid(row=0, column=1,
                                                      sticky="ns")
        subbody = ttk.Frame(mgmt)
        subbody.grid(row=0, column=2, sticky="nsew", padx=(6, 0))
        self._sub_pages = []
        self._sub_rows = []
        self._sub_current = None

        def _sub_add(text, icon):
            idx = len(self._sub_pages)
            pg = ttk.Frame(subbody)
            self._sub_pages.append(pg)
            row = tk.Frame(subnav, bg=_p["menu_bg"], height=int(38 * SCALE),
                           cursor="hand2")
            row.pack(fill="x")
            row.pack_propagate(False)
            ind = tk.Frame(row, bg=_p["menu_bg"], width=int(3 * SCALE))
            ind.pack(side="left", fill="y")
            lab_i = tk.Label(row, bg=_p["menu_bg"], bd=0,
                             highlightthickness=0, cursor="hand2")
            lab_i.pack(side="left", fill="y", padx=(int(10 * SCALE), 0))
            lab_t = tk.Label(row, text=" " + text, bg=_p["menu_bg"],
                             fg=_p["menu_fg"], anchor="w", bd=0,
                             highlightthickness=0, cursor="hand2",
                             font=(FONT_FAMILY, int(10 * SCALE)))
            lab_t.pack(side="left", fill="y", padx=(int(8 * SCALE), 0))
            for wgt in (row, ind, lab_i, lab_t):
                wgt.bind("<Button-1>",
                         lambda e, i=idx: self._sub_select(i))
                wgt.bind("<Enter>",
                         lambda e, i=idx: self._sub_hover(i, True))
                wgt.bind("<Leave>",
                         lambda e, i=idx: self._sub_hover(i, False))
            self._sub_rows.append([row, ind, lab_i, lab_t, icon])
            return pg

        # 子 tab 0：剖面 / Sheets（原 Tab 3 迁入；删除 = 删 AEDT 片体）
        pg_sec = _sub_add("剖面 / Sheets", "cil-layers")
        self.sp_sec = StackPanel(pg_sec, left_title="全部 Sheets",
                                 right_title="待删除（已入栈）",
                                 on_change=self._sync_sec, show_cu=False)
        self.sp_sec.pack(fill="both", expand=True, padx=6, pady=(4, 0))
        fsec = ttk.Frame(pg_sec)
        fsec.pack(fill="x", padx=6, pady=(0, 6))
        self.v_secinfo = tk.StringVar(value="未扫描")
        ttk.Label(fsec, textvariable=self.v_secinfo,
                  style="Muted.TLabel").pack(side="left")
        self.v_ssave = tk.BooleanVar(value=True)
        ttk.Checkbutton(fsec, text="删除后保存工程",
                        variable=self.v_ssave).pack(side="left", padx=12)
        self.b_delsec = ttk.Button(fsec, text="删除选中片体",
                                   command=self.do_delsec, state="disabled",
                                   style="Danger.TButton")
        self.b_delsec.pack(side="right")
        self.b_oldsec = ttk.Button(fsec, text="添加前缀",
                                   command=self.do_oldsec, state="disabled",
                                   style="Accent.TButton")
        self.b_oldsec.pack(side="right", padx=(0, 6))

        # 子 tab 1：场计算器变量（原 Tab 4 迁入，行为不变）
        pg_expr = _sub_add("场计算器变量", "cil-code")
        self.sp_expr = StackPanel(
            pg_expr, left_title="全部变量", right_title="待删除（已入栈）",
            on_change=self._sync_expr, show_cu=False,
            prefix_values=["OhmicLoss_", "I_sec_"])
        self.sp_expr.pack(fill="both", expand=True, padx=6, pady=(4, 0))
        f4 = ttk.Frame(pg_expr)
        f4.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Label(f4, text="⚠ 只删表达式，不动几何与网格；"
                           "被报表引用的变量删掉后该报表取不到数",
                  style="Muted.TLabel").pack(side="left")
        self.v_dsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(f4, text="删除后保存工程",
                        variable=self.v_dsave).pack(side="left", padx=12)
        self.b_del = ttk.Button(f4, text="删除选中变量",
                                command=self.do_dropvars, state="disabled",
                                style="Danger.TButton")
        self.b_del.pack(side="right")

        # 子 tab 2：report（报表；删除 = 删 Maxwell 报表）
        pg_rep = _sub_add("report", "cil-equalizer")
        self.sp_rep = StackPanel(pg_rep, left_title="全部报表",
                                 right_title="待删除（已入栈）",
                                 on_change=self._sync_rep, show_cu=False)
        self.sp_rep.pack(fill="both", expand=True, padx=6, pady=(4, 0))
        frep = ttk.Frame(pg_rep)
        frep.pack(fill="x", padx=6, pady=(0, 6))
        self.v_repinfo = tk.StringVar(value="未扫描")
        ttk.Label(frep, textvariable=self.v_repinfo,
                  style="Muted.TLabel").pack(side="left")
        self.v_rpsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(frep, text="删除后保存工程",
                        variable=self.v_rpsave).pack(side="left", padx=12)
        self.b_delrep = ttk.Button(frep, text="删除选中报表",
                                   command=self.do_delreports,
                                   state="disabled",
                                   style="Danger.TButton")
        self.b_delrep.pack(side="right")

        # 子 tab 3：场图（支持批量改 Scale 与删除 FieldsReporter 场图）
        pg_fp = _sub_add("场图", "cil-view-quilt")
        self.sp_fp = StackPanel(pg_fp, left_title="全部场图",
                                right_title="已入栈（待操作）",
                                on_change=self._sync_fp, show_cu=False)
        self.sp_fp.pack(fill="both", expand=True, padx=6, pady=(4, 0))
        ffp_sc = ttk.Frame(pg_fp)
        ffp_sc.pack(fill="x", padx=6, pady=(4, 2))
        ttk.Label(ffp_sc, text="批量改 Scale（当前单位，J 默认 A/m²）  Min:").pack(side="left")
        self.v_fpsmin = tk.StringVar(value="0")
        ttk.Entry(ffp_sc, textvariable=self.v_fpsmin, width=8).pack(side="left", padx=(2, 6))
        ttk.Label(ffp_sc, text="Max:").pack(side="left")
        self.v_fpsmax = tk.StringVar(value="1e8")
        ttk.Entry(ffp_sc, textvariable=self.v_fpsmax, width=10).pack(side="left", padx=(2, 6))
        ttk.Label(ffp_sc, text="色阶:").pack(side="left")
        self.v_fpslvl = tk.StringVar(value="10")
        ttk.Entry(ffp_sc, textvariable=self.v_fpslvl, width=4).pack(side="left", padx=(2, 8))
        self.b_scalefp = ttk.Button(ffp_sc, text="批量设 Scale",
                                    command=lambda: self.do_fplotscale("limits"),
                                    state="disabled",
                                    style="Accent.TButton")
        self.b_scalefp.pack(side="left", padx=(0, 6))
        self.b_autofp = ttk.Button(ffp_sc, text="恢复 Auto",
                                   command=lambda: self.do_fplotscale("auto"),
                                   state="disabled")
        self.b_autofp.pack(side="left")

        ffp = ttk.Frame(pg_fp)
        ffp.pack(fill="x", padx=6, pady=(0, 6))
        self.v_fpinfo = tk.StringVar(value="未扫描")
        ttk.Label(ffp, textvariable=self.v_fpinfo,
                  style="Muted.TLabel").pack(side="left")
        self.v_fpsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(ffp, text="操作后保存工程",
                        variable=self.v_fpsave).pack(side="left", padx=12)
        self.b_delfp = ttk.Button(ffp, text="删除选中场图",
                                  command=self.do_delfplots,
                                  state="disabled",
                                  style="Danger.TButton")
        self.b_delfp.pack(side="right")

        self._sub_select(0)
        try:
            self._var_select_default()      # 组件初始化即落实默认选中
        except Exception:
            pass
        try:
            self._wrefresh_state()
        except Exception:
            pass

        # ---- Tab 1: OhmicLoss
        t1 = ttk.Frame(nb.body)
        nb.add(t1, text="  Ohmic Loss 积分  ", icon="cil-battery-alert",
               group="仿真后处理")
        self.sp_ohm = StackPanel(t1, left_title="候选实体",
                                 right_title="已入栈（待积分）",
                                 on_change=self._sync_ohm)
        self.sp_ohm.pack(fill="both", expand=True, padx=6, pady=6)
        f1 = ttk.Frame(t1)
        f1.pack(fill="x", padx=6, pady=(0, 8))
        ttk.Label(f1, text="变量名前缀:").pack(side="left")
        self.v_prefix = tk.StringVar(value="OhmicLoss_")
        ttk.Entry(f1, textvariable=self.v_prefix, width=16).pack(side="left",
                                                                 padx=4)
        self.v_osave = tk.BooleanVar(value=True)
        ttk.Checkbutton(f1, text="完成后保存工程",
                        variable=self.v_osave).pack(side="left", padx=12)
        self.b_ohm = ttk.Button(f1, text="执行 Ohmic Loss 积分",
                                command=self.do_ohmic, state="disabled",
                                style="Accent.TButton")
        self.b_ohm.pack(side="right")

        # ---- Tab 2: 电流积分
        # 损耗柱状图（前提：Ohmic Loss 积分 tab 已创建 OhmicLoss_<实体> 表达式）
        t8 = ttk.Frame(nb.body)
        nb.add(t8, text="  损耗柱状图  ", icon="cil-chart-line",
               group="仿真后处理")
        self.sp_bar = StackPanel(t8, left_title="候选实体",
                                 right_title="已入栈（待对比）",
                                 on_change=self._sync_bar)
        self.sp_bar.pack(fill="both", expand=True, padx=6, pady=6)
        f8 = ttk.Frame(t8)
        f8.pack(fill="x", padx=6, pady=(0, 4))
        self.v_bsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(f8, text="保存工程",
                        variable=self.v_bsave).pack(side="left")
        self.b_barall = ttk.Button(f8, text="生成/刷新总报表",
                                   command=self.do_barall,
                                   style="Accent.TButton")
        self.b_barall.pack(side="left", padx=(10, 4))
        self.b_bar = ttk.Button(f8, text="从缓存生成柱状图",
                                command=self.do_barloss,
                                style="Accent.TButton", state="disabled")
        self.b_bar.pack(side="left", padx=4)
        self.b_barwin = ttk.Button(f8, text="打开图表窗口",
                                   command=self._open_bar_window)
        self.b_barwin.pack(side="left", padx=4)
        self.v_barinfo = tk.StringVar(
            value="第一步：生成/刷新总报表（一次读取全部 OhmicLoss_*）→ "
                  "第二步：入栈后从缓存出图，不再访问 AEDT")
        ttk.Label(f8, textvariable=self.v_barinfo,
                  style="Muted.TLabel").pack(side="left", padx=6)
        self.v_barpt = tk.StringVar(value="求解点: -")
        ttk.Label(f8, textvariable=self.v_barpt,
                  style="Muted.TLabel").pack(side="left", padx=(6, 0))
        self.bar_data = None
        self.bar_pool = None
        self._bar_report = ""
        self._bar_proj = ""
        self._bar_des = ""
        self._barwin = None
        self._bar_fig = None
        self.bar_points = []        # 求解点标签列表（总报表缓存）
        self.bar_series = {}        # {实体: [各求解点取值，无效为 None]}
        self._bar_point_sel = None  # 入栈时用户明确选择的求解点索引
        self._bar_point_label = None
        # 入栈时显式选择求解点（覆盖 入栈>>/全部入栈/双击入栈 三个入口）
        self._bar_push_orig = self.sp_bar.push
        self._bar_push_all_orig = self.sp_bar.push_all
        self.sp_bar.push = self._bar_push_with_point
        self.sp_bar.push_all = self._bar_push_all_with_point
        self._bar_sweep = "?"
        self._bar_freq = None
        self.cur_data = None          # (labels, rms, peak, proj, dsn, setup)
        self._curwin = None
        self._cur_fig = None
        self._curbar_pending = False  # 电流柱状图：等扫描刷新后决定
        self._curbar_objs = []        # 电流柱状图：本次入栈实体
        self._curbar_items = []       # 电流柱状图：已就绪 label:sheet:scalar

        t2 = ttk.Frame(nb.body)
        nb.add(t2, text="  电流积分  ", icon="cil-input-power",
               group="仿真后处理")
        self.sp_cur = StackPanel(t2, left_title="候选实体",
                                 right_title="已入栈（待剖面积分）",
                                 on_change=self._sync_cur)
        self.sp_cur.pack(fill="both", expand=True, padx=6, pady=6)
        f2 = ttk.Frame(t2)
        f2.pack(fill="x", padx=6, pady=(0, 8))
        ttk.Label(f2, text="剖切面:").pack(side="left")
        self.v_plane = tk.StringVar(value="YZ")
        for label, val in PLANES:
            ttk.Radiobutton(f2, text=label, value=val,
                            variable=self.v_plane).pack(side="left", padx=6)
        f3 = ttk.Frame(t2)
        f3.pack(fill="x", padx=6, pady=(0, 8))
        ttk.Label(f3, text="报表名:").pack(side="left")
        self.v_report = tk.StringVar(value="")
        ttk.Entry(f3, textvariable=self.v_report, width=30).pack(side="left",
                                                                 padx=4)
        self.v_csave = tk.BooleanVar(value=True)
        self.v_cbackup = tk.BooleanVar(value=True)
        ttk.Checkbutton(f3, text="保存工程", variable=self.v_csave).pack(
            side="left", padx=10)
        ttk.Checkbutton(f3, text="保存前备份 .aedt",
                        variable=self.v_cbackup).pack(side="left")
        # 右侧按钮组：左 = IvsPhase图像（原「执行电流积分」，功能不变）；
        #              右 = 电流柱状图（场计算器 CmplxMag 取峰值，
        #                   有效值 = 峰值/√2，不建 Maxwell 报表）
        _curbtns = ttk.Frame(f3)
        _curbtns.pack(side="right")
        self.b_cur = ttk.Button(_curbtns, text="IvsPhase图像",
                                command=self.do_current, state="disabled",
                                style="Accent.TButton")
        self.b_cur.pack(side="left")
        self.b_curbar = ttk.Button(_curbtns, text="电流柱状图",
                                   command=self.do_curbar, state="disabled",
                                   style="Accent.TButton")
        self.b_curbar.pack(side="left", padx=(6, 0))

        # ---- Tab 5: 体积排序 / 匹配
        t5 = ttk.Frame(nb.body)
        nb.add(t5, text="  体积排序 / 匹配  ", icon="cil-equalizer",
               group="仿真后处理")


        # 三列并排（原来是上下三行；改列后每列更窄，内部控件按窄列重排）
        pw5 = ttk.Frame(t5)
        pw5.pack(fill="both", expand=True)
        # grid + uniform -> 三列严格等宽。经典 PanedWindow 没有 ttk 的 -weight，
        # 多余宽度会全给最后一列（308/318/441）；而 root.bind("<Configure>")
        # 因 bindtags 会收到整棵控件树的事件，拿它去 paneconfigure 会打成事件风暴。
        pw5.grid_columnconfigure((0, 1, 2), weight=1, uniform="vcol")
        pw5.grid_rowconfigure(0, weight=1)

        # ---------------- 第 1 列: copper 按体积排序 ----------------
        vtop = ttk.LabelFrame(pw5, text="copper 按体积排序",
                              style="Card.TLabelframe", padding=6)
        vtop.grid(row=0, column=0, sticky="nsew", padx=3)
        vr = ttk.Frame(vtop)
        vr.pack(fill="x")
        self.v_sort = tk.StringVar(value="默认")
        for _txt, _val in (("默认", "默认"), ("升序（小→大）", "升序"),
                           ("降序（大→小）", "降序")):
            ttk.Radiobutton(vr, text=_txt, value=_val,
                            variable=self.v_sort,
                            command=self._on_sort_changed).pack(side="left",
                                                                padx=4)
        ttk.Label(vtop, text="同步重排各 tab 候选池；体积在扫描时读取"
                             "（GetObjectVolume，模型单位³）",
                  style="Muted.TLabel", wraplength=240,
                  justify="left").pack(anchor="w", padx=2, pady=(4, 0))
        vmid = ttk.Frame(vtop)
        vmid.pack(fill="both", expand=True, pady=(4, 0))
        self.volbox = tk.Listbox(vmid, height=7, **listbox_kw())
        _vsb = ttk.Scrollbar(vmid, command=self.volbox.yview)
        self.volbox.configure(yscrollcommand=_vsb.set)
        self.volbox.pack(side="left", fill="both", expand=True)
        _vsb.pack(side="left", fill="y")
        self.v_volinfo = tk.StringVar(value="未扫描")
        ttk.Label(vtop, textvariable=self.v_volinfo,
                  style="Muted.TLabel", wraplength=240,
                  justify="left").pack(anchor="w", padx=2, pady=(2, 0))

        # ---------------- 第 2 列: 匹配筛选 ----------------
        vmatch = ttk.LabelFrame(pw5, text="匹配筛选（偏差 ≤ 容差）",
                                style="Card.TLabelframe", padding=6)
        vmatch.grid(row=0, column=1, sticky="nsew", padx=3)
        mr = ttk.Frame(vmatch)
        mr.pack(fill="x", padx=2)
        ttk.Label(mr, text="参考实体:").pack(side="left")
        self._ref_all = []
        self._ref_picked = False
        self.cb_ref = ttk.Combobox(mr, width=18,
                                   postcommand=self._on_ref_post)
        self.cb_ref.pack(side="left", fill="x", expand=True, padx=4)
        self.cb_ref.bind("<KeyRelease>", self._on_ref_key)
        self.cb_ref.bind("<<ComboboxSelected>>", self._on_ref_pick)
        self.cb_ref.bind("<Return>", lambda _e: self._do_match())
        self.v_refhint = tk.StringVar(value="")
        ttk.Label(mr, textvariable=self.v_refhint,
                  style="Muted.TLabel").pack(side="left", padx=(2, 0))
        mr1b = ttk.Frame(vmatch)
        mr1b.pack(fill="x", padx=2, pady=(4, 0))
        self.v_matchvol = tk.BooleanVar(value=True)
        ttk.Checkbutton(mr1b, text="按体积", width=11,
                        variable=self.v_matchvol).pack(side="left")
        ttk.Label(mr1b, text="容差 ±").pack(side="left", padx=(4, 0))
        self.v_tol = tk.StringVar(value="5")
        _e_vtol = ttk.Entry(mr1b, textvariable=self.v_tol, width=6)
        _e_vtol.pack(side="left", padx=4)
        _e_vtol.bind("<Return>", lambda _e: self._do_match())
        ttk.Label(mr1b, text="%").pack(side="left")

        mr1c = ttk.Frame(vmatch)
        mr1c.pack(fill="x", padx=2, pady=(3, 0))
        self.v_matchxy = tk.BooleanVar(value=False)
        ttk.Checkbutton(mr1c, text="按 X/Y 坐标", width=11,
                        variable=self.v_matchxy).pack(side="left")
        ttk.Label(mr1c, text="容差 ±").pack(side="left", padx=(4, 0))
        self.v_tol_xy = tk.StringVar(value="5")
        _e_xytol = ttk.Entry(mr1c, textvariable=self.v_tol_xy, width=6)
        _e_xytol.pack(side="left", padx=4)
        _e_xytol.bind("<Return>", lambda _e: self._do_match())
        ttk.Label(mr1c, text="%").pack(side="left")
        mr2 = ttk.Frame(vmatch)
        mr2.pack(fill="x", padx=2, pady=(4, 0))
        ttk.Button(mr2, text="筛选匹配实体", command=self._do_match,
                   style="Accent.TButton").pack(side="left")
        mr2b = ttk.Frame(vmatch)
        mr2b.pack(fill="x", padx=2, pady=(4, 0))
        ttk.Label(mr2b, text="排序:").pack(side="left")
        self.cb_msort = ttk.Combobox(mr2b, width=10, state="readonly",
                                     values=["偏差（默认）", "体积", "Z 坐标"])
        self.cb_msort.current(0)
        self.cb_msort.pack(side="left", padx=2)
        ttk.Label(mr2b, text="方向:").pack(side="left", padx=(8, 2))
        self.cb_mdir = ttk.Combobox(mr2b, width=5, state="readonly",
                                    values=["正序", "逆序"])
        self.cb_mdir.current(0)
        self.cb_mdir.pack(side="left")
        self.v_matchinfo = tk.StringVar(value="")
        ttk.Label(vmatch, textvariable=self.v_matchinfo,
                  style="Muted.TLabel", wraplength=240,
                  justify="left").pack(anchor="w", padx=2, pady=(4, 0))
        mmid = ttk.Frame(vmatch)
        mmid.pack(fill="both", expand=True, pady=(4, 0))
        self.matchbox = tk.Listbox(mmid, height=7, **listbox_kw())
        _msb = ttk.Scrollbar(mmid, command=self.matchbox.yview)
        self.matchbox.configure(yscrollcommand=_msb.set)
        self.matchbox.pack(side="left", fill="both", expand=True)
        _msb.pack(side="left", fill="y")
        mmid2 = ttk.Frame(vmatch)
        mmid2.pack(fill="x", padx=2, pady=(4, 0))
        ttk.Label(mmid2, text="全部入栈到:").pack(side="left")
        self.cb_mtarget = ttk.Combobox(mmid2, width=13, state="readonly",
                                       values=["温度赋值", "Ohmic Loss 积分",
                                               "电流积分", "电流密度场图",
                                               "损耗柱状图"])
        self.cb_mtarget.current(0)
        self.cb_mtarget.pack(side="left", padx=4)
        ttk.Button(mmid2, text="入栈", command=self._do_mpush).pack(
            side="left")

        # ---------------- 第 3 列: Z 坐标筛选 ----------------
        zfilt = ttk.LabelFrame(pw5, text="Z 坐标筛选（bbox 中心 z）",
                               style="Card.TLabelframe", padding=6)
        zfilt.grid(row=0, column=2, sticky="nsew", padx=3)

        zr = ttk.Frame(zfilt)
        zr.pack(fill="x", padx=2)
        ttk.Label(zr, text="z ≥").pack(side="left", padx=(2, 2))
        self.v_zlo = tk.StringVar(value="")
        ttk.Entry(zr, textvariable=self.v_zlo, width=8).pack(side="left",
                                                             padx=2)
        ttk.Label(zr, text="z ≤").pack(side="left", padx=(8, 2))
        self.v_zhi = tk.StringVar(value="")
        ttk.Entry(zr, textvariable=self.v_zhi, width=8).pack(side="left",
                                                             padx=2)
        ttk.Label(zr, text="（留空=该边不限，两阈值可同时填=区间）",
                  style="Muted.TLabel", wraplength=200,
                  justify="left").pack(side="left", padx=4)
        zr1b = ttk.Frame(zfilt)
        zr1b.pack(fill="x", padx=2, pady=(4, 0))
        self.v_znovia = tk.BooleanVar(value=True)
        ttk.Checkbutton(zr1b, text="排除名字含 via",
                        variable=self.v_znovia).pack(side="left")
        ttk.Button(zr1b, text="筛选实体", command=self._do_zfilter,
                   style="Accent.TButton").pack(side="left", padx=8)
        self.v_zinfo = tk.StringVar(value="")
        ttk.Label(zfilt, textvariable=self.v_zinfo,
                  style="Muted.TLabel", wraplength=240,
                  justify="left").pack(anchor="w", padx=2, pady=(4, 0))
        zmid = ttk.Frame(zfilt)
        zmid.pack(fill="both", expand=True, pady=(4, 0))
        self.zbox = tk.Listbox(zmid, height=5, **listbox_kw())
        _zsb = ttk.Scrollbar(zmid, orient="vertical",
                             command=self.zbox.yview)
        self.zbox.configure(yscrollcommand=_zsb.set)
        self.zbox.pack(side="left", fill="both", expand=True)
        _zsb.pack(side="right", fill="y")

        zr2 = ttk.Frame(zfilt)
        zr2.pack(fill="x", padx=2, pady=(4, 0))
        ttk.Label(zr2, text="全部入栈到:").pack(side="left")
        self.cb_ztarget = ttk.Combobox(zr2, width=13, state="readonly",
                                       values=["温度赋值", "Ohmic Loss 积分",
                                               "电流积分", "电流密度场图",
                                               "损耗柱状图"])
        self.cb_ztarget.current(0)
        self.cb_ztarget.pack(side="left", padx=4)
        ttk.Button(zr2, text="入栈", command=self._do_zpush).pack(side="left")


        # ---- Tab 6: 电流密度场图
        t6 = ttk.Frame(nb.body)
        nb.add(t6, text="  电流密度场图  ", icon="cil-signal-cellular-3",
               group="仿真后处理")
        self.sp_j = StackPanel(t6, left_title="候选实体",
                               right_title="已入栈（待建 J 场图）",
                               on_change=self._sync_j)
        self.sp_j.pack(fill="both", expand=True, padx=6, pady=6)
        f6 = ttk.Frame(t6)
        f6.pack(fill="x", padx=6, pady=(0, 4))
        self.v_jmag = tk.BooleanVar(value=True)
        self.v_jvec = tk.BooleanVar(value=True)
        ttk.Checkbutton(f6, text="Mag_J", variable=self.v_jmag).pack(side="left")
        ttk.Checkbutton(f6, text="Vector_J",
                        variable=self.v_jvec).pack(side="left", padx=12)
        ttk.Label(f6, text="相位:").pack(side="left", padx=(12, 0))
        self.v_jphase = tk.StringVar(value="90deg")
        ttk.Entry(f6, textvariable=self.v_jphase, width=10).pack(side="left",
                                                                 padx=4)
        self.v_jsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(f6, text="创建后保存工程",
                        variable=self.v_jsave).pack(side="left", padx=12)
        self.v_jsurface = tk.BooleanVar(value=True)
        ttk.Checkbutton(f6, text="纯表面场图（Plot on surface only）",
                        variable=self.v_jsurface).pack(side="left",
                                                       padx=(12, 0))
        f6s = ttk.Frame(t6)
        f6s.pack(fill="x", padx=6, pady=(0, 4))
        self.v_jscale = tk.BooleanVar(value=True)
        ttk.Checkbutton(f6s, text="固定 Scale（A/m²）",
                        variable=self.v_jscale).pack(side="left")
        ttk.Label(f6s, text="Min:").pack(side="left", padx=(10, 0))
        self.v_jsmin = tk.StringVar(value="0")
        ttk.Entry(f6s, textvariable=self.v_jsmin, width=8).pack(side="left", padx=4)
        ttk.Label(f6s, text="Max:").pack(side="left", padx=(6, 0))
        self.v_jsmax = tk.StringVar(value="1e8")
        ttk.Entry(f6s, textvariable=self.v_jsmax, width=10).pack(side="left", padx=4)
        ttk.Label(f6s, text="色阶:").pack(side="left", padx=(6, 0))
        self.v_jslvl = tk.StringVar(value="10")
        ttk.Entry(f6s, textvariable=self.v_jslvl, width=4).pack(side="left", padx=4)
        ttk.Label(f6s, text="（取消勾选则保持 Auto；已有场图也可在总览→场图页批量修改）",
                  style="Muted.TLabel").pack(side="left", padx=(8, 0))

        f6b = ttk.Frame(t6)
        f6b.pack(fill="x", padx=6, pady=(0, 8))
        ttk.Label(f6b, text="场图名 = 实体名（Vector 为 实体名_V）",
                  style="Muted.TLabel").pack(side="left")
        self.b_j = ttk.Button(f6b, text="创建 J 场图",
                              command=self.do_jplot, state="disabled",
                              style="Accent.TButton")
        self.b_j.pack(side="right")

        # ---- Tab 7: 温度赋值
        t7 = ttk.Frame(nb.body)
        nb.add(t7, text="  温度赋值  ", icon="cil-mug-tea",
               group="仿真后处理")
        pw7 = tk.PanedWindow(t7, orient=tk.VERTICAL, sashwidth=6, sashrelief="flat",
                            bg=PALETTE["bg"], bd=0)
        pw7.pack(fill="both", expand=True)
        top7 = ttk.Frame(pw7)
        pw7.add(top7, minsize=180, stretch="always")
        self.sp_temp = StackPanel(top7, left_title="候选实体",
                                  right_title="已入栈（待赋温度）",
                                  on_change=self._sync_temp)
        self.sp_temp.pack(fill="both", expand=True, padx=6, pady=6)
        f7 = ttk.Frame(top7)
        f7.pack(fill="x", padx=6, pady=(0, 4))
        ttk.Label(f7, text="温度 (°C):").pack(side="left")
        self.v_temp = tk.StringVar(value="22")
        ttk.Entry(f7, textvariable=self.v_temp, width=8).pack(side="left",
                                                              padx=4)
        self.v_tdep = tk.BooleanVar(value=True)
        self.v_tfb = tk.BooleanVar(value=False)
        ttk.Checkbutton(f7, text="包含温度依赖",
                        variable=self.v_tdep).pack(side="left", padx=10)
        ttk.Checkbutton(f7, text="启用热反馈",
                        variable=self.v_tfb).pack(side="left", padx=6)
        self.v_tsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(f7, text="完成后保存工程",
                        variable=self.v_tsave).pack(side="left", padx=12)
        f7b = ttk.Frame(top7)
        f7b.pack(fill="x", padx=6, pady=(0, 8))
        ttk.Label(f7b, text="底层 = oDesign.SetObjectTemperature；"
                            "温度需材料带温度系数才影响损耗，属求解设置修改",
                  style="Muted.TLabel").pack(side="left")
        self.b_readtemp = ttk.Button(f7b, text="读取当前温度",
                                     command=self.do_readtemp,
                                     state="disabled",
                                     style="Accent.TButton")
        self.b_temp = ttk.Button(f7b, text="对入栈实体赋温度",
                                 command=self.do_temp, state="disabled",
                                 style="Accent.TButton")
        self.b_temp.pack(side="right")
        self.b_readtemp.pack(side="right", padx=(0, 8))
        f7c = ttk.Frame(pw7)
        pw7.add(f7c, minsize=110, height=200, stretch="always")
        trow = ttk.Frame(f7c)
        trow.pack(fill="x")
        ttk.Label(trow, text="当前温度:").pack(side="left")
        self.v_tempinfo = tk.StringVar(
            value="未读取 —— 入栈后点「读取当前温度」")
        ttk.Label(trow, textvariable=self.v_tempinfo,
                  style="Muted.TLabel").pack(side="left", padx=10)
        tmid = ttk.Frame(f7c)
        tmid.pack(fill="both", expand=True, pady=(3, 0))
        self.tempbox = tk.Listbox(tmid, height=6, **listbox_kw())
        _tsb = ttk.Scrollbar(tmid, orient="vertical",
                             command=self.tempbox.yview)
        self.tempbox.configure(yscrollcommand=_tsb.set)
        self.tempbox.pack(side="left", fill="both", expand=True)
        _tsb.pack(side="right", fill="y")

        # ---- Tab 10: Winding 管理（批量创建 + 出入栈批量删除）
        t10 = ttk.Frame(nb.body)
        nb.add(t10, text="  Winding 管理  ", icon="cil-ring-left",
               group="仿真模型处理")
        pw10 = tk.PanedWindow(t10, orient=tk.VERTICAL, sashwidth=6,
                              sashrelief="flat", bg=PALETTE["bg"], bd=0)
        pw10.pack(fill="both", expand=True)

        # ---------- 上：批量创建表单 ----------
        mkf = ttk.LabelFrame(pw10, text="批量创建 Winding",
                             style="Card.TLabelframe", padding=6)
        pw10.add(mkf, minsize=150, stretch="always")

        # 第一行：数量 / 前缀
        mr1 = ttk.Frame(mkf)
        mr1.pack(fill="x", padx=6, pady=(4, 2))
        ttk.Label(mr1, text="数量:").pack(side="left")
        self.v_wnum = tk.StringVar(value="1")
        ttk.Entry(mr1, textvariable=self.v_wnum, width=7).pack(side="left",
                                                               padx=(3, 16))
        ttk.Label(mr1, text="前缀:").pack(side="left")
        self.v_wprefix = tk.StringVar(value="W")
        ttk.Entry(mr1, textvariable=self.v_wprefix, width=14).pack(side="left",
                                                                   padx=(3, 16))
        ttk.Label(mr1, text="(数量=1 时用前缀本身作名；>1 时自动加序号)",
                  style="Muted.TLabel").pack(side="left")

        # 第二行：Type / 值 / 并联数
        mr2 = ttk.Frame(mkf)
        mr2.pack(fill="x", padx=6, pady=(2, 2))
        ttk.Label(mr2, text="Type:").pack(side="left")
        self.v_wtype = tk.StringVar(value="current")
        cb_wtype = ttk.Combobox(mr2, textvariable=self.v_wtype, width=10,
                                state="readonly",
                                values=["current", "voltage", "external"])
        cb_wtype.pack(side="left", padx=(3, 16))
        cb_wtype.bind("<<ComboboxSelected>>", lambda _e: self._wtype_changed())

        self.lab_wval = ttk.Label(mr2, text="电流值:")
        self.lab_wval.pack(side="left")
        self.v_wval = tk.StringVar(value="")
        self.e_wval = ttk.Entry(mr2, textvariable=self.v_wval, width=12)
        self.e_wval.pack(side="left", padx=(3, 16))

        ttk.Label(mr2, text="并联数:").pack(side="left")
        self.v_wpar = tk.StringVar(value="1")
        ttk.Entry(mr2, textvariable=self.v_wpar, width=7).pack(side="left",
                                                               padx=(3, 6))

        # 预览行
        mr3 = ttk.Frame(mkf)
        mr3.pack(fill="x", padx=6, pady=(0, 2))
        ttk.Label(mr3, text="将创建:").pack(side="left")
        self.v_wprev = tk.StringVar(value="（待填）")
        ttk.Label(mr3, textvariable=self.v_wprev,
                  style="Muted.TLabel").pack(side="left", padx=6)

        # 按钮行
        mr4 = ttk.Frame(mkf)
        mr4.pack(fill="x", padx=6, pady=(2, 6))
        self.v_wsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(mr4, text="完成后保存工程",
                        variable=self.v_wsave).pack(side="left")
        ttk.Label(mr4, text="底层 = oModule.AssignWindingGroup；"
                            "只建 Winding，Coil Terminal 稍后在 AEDT 里绑",
                  style="Muted.TLabel").pack(side="left", padx=12)
        self.b_mkwind = ttk.Button(mr4, text="批量创建 Winding",
                                   command=self.do_mkwindings,
                                   state="disabled",
                                   style="Accent.TButton")
        self.b_mkwind.pack(side="right")

        for _v in (self.v_wnum, self.v_wprefix, self.v_wtype,
                   self.v_wval, self.v_wpar):
            _v.trace_add("write",
                         lambda *_a: (self._wpreview(),
                                      self._wrefresh_state()))
        self._wpreview()

        # ---------- 下：删除（出入栈） ----------
        delf = ttk.LabelFrame(pw10, text="批量删除 Winding（入栈后删除）",
                              style="Card.TLabelframe", padding=4)
        pw10.add(delf, minsize=200, stretch="always")
        self.sp_wind = StackPanel(delf, left_title="全部 Winding",
                                  right_title="待删除",
                                  show_cu=False,
                                  on_change=self._sync_wind)
        self.sp_wind.pack(fill="both", expand=True, padx=4, pady=4)
        dr = ttk.Frame(delf)
        dr.pack(fill="x", padx=6, pady=(0, 6))
        self.v_winfo = tk.StringVar(value="共 0 个 Winding")
        ttk.Label(dr, textvariable=self.v_winfo,
                  style="Muted.TLabel").pack(side="left")
        self.v_wdsave = tk.BooleanVar(value=True)
        ttk.Checkbutton(dr, text="删除后保存工程",
                        variable=self.v_wdsave).pack(side="left", padx=12)
        ttk.Label(dr, text="删除 Winding 必定使已有结果失效（预期行为）",
                  style="Muted.TLabel").pack(side="left")
        self.b_delwind = ttk.Button(dr, text="删除选中 Winding",
                                    command=self.do_delwindings,
                                    state="disabled",
                                    style="Danger.TButton")
        self.b_delwind.pack(side="right")

        # ---- Tab 9: matrix等效 (电感矩阵 -> 端口矩阵 -> T 型等效)
        # 纯 numpy 本地计算, 不走 Runner / 不碰 AEDT
        t9 = ttk.Frame(nb.body)
        nb.add(t9, text="  matrix等效  ", icon="cil-view-quilt",
               group="仿真后处理")
        if _icc is None:
            _mxhint = ("!! 未找到 indcalc_core / numpy —— 计算不可用。"
                       "请把 indcalc_core.py 放到 GUI 同目录, 或设置环境变量 "
                       "MAXWELL_MATRIX_CORE_DIR 指向其所在目录, "
                       "并确认当前 Python 已装 numpy。")
            ttk.Label(t9, text=_mxhint,
                      foreground=PALETTE["danger"]).pack(fill="x", padx=6, pady=4)
        # 结果已移到二级独立窗口，这里只保留输入区（矩阵 / 端口 / 计算行）
        top9 = tk.PanedWindow(t9, orient=tk.VERTICAL, sashwidth=6,
                              sashrelief="flat", bg=PALETTE["bg"], bd=0)
        top9.pack(fill="both", expand=True)
        f9a = ttk.LabelFrame(top9, text='① Maxwell 电感矩阵 ("电阻, 电感" 双值或单值电感;'
                                      ' 导入 txt/tab/csv 或直接粘贴)',
                             style="Card.TLabelframe", padding=4)
        top9.add(f9a, minsize=90, padx=6, pady=4, stretch="always")
        bar9a = ttk.Frame(f9a)
        bar9a.pack(fill="x")
        ttk.Button(bar9a, text="导入矩阵文件…",
                   command=self.do_mx_file).pack(side="left")
        ttk.Button(bar9a, text="粘贴矩阵",
                   command=self.do_mx_paste).pack(side="left", padx=6)
        ttk.Button(bar9a, text="填入示例",
                   command=self.do_mx_demo).pack(side="left")
        ttk.Button(bar9a, text="从结果目录读 Matrix…",
                   command=self.do_mx_read).pack(side="left", padx=(8, 0))
        ttk.Label(bar9a, text="输入单位  电阻:").pack(side="left", padx=(14, 2))
        self.mx_ru_in = tk.StringVar(value="Ω")
        ttk.Combobox(bar9a, textvariable=self.mx_ru_in, width=4, state="readonly",
                     values=[u for u, _ in _icc.R_UNITS] if _icc else
                     ["Ω", "mΩ", "µΩ"]).pack(side="left")
        ttk.Label(bar9a, text="电感:").pack(side="left", padx=(8, 2))
        self.mx_lu_in = tk.StringVar(value="µH")
        ttk.Combobox(bar9a, textvariable=self.mx_lu_in, width=4, state="readonly",
                     values=[u for u, _ in _icc.L_UNITS] if _icc else
                     ["H", "mH", "µH", "nH"]).pack(side="left")
        self.mx_st1 = tk.StringVar(value="矩阵: 未解析")
        ttk.Label(bar9a, textvariable=self.mx_st1,
                  style="Muted.TLabel").pack(side="left", padx=12)
        _kw9a = text_kw()
        _kw9a.update(height=4, wrap="none", font=("Consolas", 9))
        self.mx_txt = tk.Text(f9a, **_kw9a)
        self.mx_txt.pack(fill="both", expand=True,
                         padx=2, pady=(4, 0))

        f9b = ttk.LabelFrame(top9, text="② 端口定义  (段间串联/并联; 段内多条并联支路, 支路内层串联;"
                                      " 层名下拉选择, 勾选“反”=反接; 双击行=编辑)",
                             style="Card.TLabelframe", padding=4)
        top9.add(f9b, minsize=110, padx=6, pady=2,
                stretch="always")
        bar9b = ttk.Frame(f9b)
        bar9b.pack(fill="x")
        ttk.Button(bar9b, text="添加端口",
                   command=lambda: self._mx_edit_port(-1)).pack(side="left")
        ttk.Button(bar9b, text="编辑",
                   command=self._mx_edit_sel).pack(side="left", padx=6)
        ttk.Button(bar9b, text="删除",
                   command=self._mx_del_port).pack(side="left")
        ttk.Button(bar9b, text="从文本导入…",
                   command=self.do_mx_portfile).pack(side="left", padx=(14, 0))
        ttk.Button(bar9b, text="导出为文本",
                   command=self.do_mx_portexport).pack(side="left", padx=6)
        self.mx_st2 = tk.StringVar(value="端口: 未定义")
        ttk.Label(bar9b, textvariable=self.mx_st2,
                  style="Muted.TLabel").pack(side="right")
        pm = ttk.Frame(f9b)
        pm.pack(fill="both", expand=True, padx=2, pady=(4, 0))
        self.tv_mxP = ttk.Treeview(pm, columns=("name", "desc"),
                                   show="headings", height=5)
        self.tv_mxP.heading("name", text="端口名")
        self.tv_mxP.column("name", width=110, anchor="w")
        self.tv_mxP.heading("desc", text="串并联结构 (段间串联, 段内 ∥ 并联)")
        self.tv_mxP.column("desc", width=540, anchor="w")
        psb = ttk.Scrollbar(pm, orient="vertical", command=self.tv_mxP.yview)
        self.tv_mxP.configure(yscrollcommand=psb.set)
        self.tv_mxP.pack(side="left", fill="both", expand=True)
        psb.pack(side="right", fill="y")
        self.tv_mxP.bind("<Double-1>", lambda e: self._mx_edit_sel())
        self.mx_ports = []

        f9c = ttk.Frame(top9)
        top9.add(f9c, minsize=34, padx=6, pady=2,
                stretch="never")
        self.mx_keep = tk.BooleanVar(value=True)
        ttk.Checkbutton(f9c, text="未引用层开路消去",
                        variable=self.mx_keep).pack(side="left")
        ttk.Label(f9c, text="输出单位  电感:").pack(side="left", padx=(14, 2))
        self.mx_lu_out = tk.StringVar(value="µH")
        ttk.Combobox(f9c, textvariable=self.mx_lu_out, width=4, state="readonly",
                     values=[u for u, _ in _icc.L_UNITS] if _icc else
                     ["H", "mH", "µH", "nH"]).pack(side="left")
        ttk.Label(f9c, text="电阻:").pack(side="left", padx=(8, 2))
        self.mx_ru_out = tk.StringVar(value="mΩ")
        ttk.Combobox(f9c, textvariable=self.mx_ru_out, width=4, state="readonly",
                     values=[u for u, _ in _icc.R_UNITS] if _icc else
                     ["Ω", "mΩ", "µΩ"]).pack(side="left")
        self.mx_tprim = tk.StringVar()
        self.mx_tsec = tk.StringVar()
        ttk.Button(f9c, text="导出 CSV…",
                   command=self.do_mx_export).pack(side="right", padx=(6, 0))
        self.b_mx = ttk.Button(f9c, text="计算端口矩阵 + T 型等效",
                               command=self.do_mx_compute, style="Accent.TButton")
        self.b_mx.pack(side="right")
        ttk.Button(f9c, text="打开结果窗口…",
                   command=self._mx_open_result).pack(side="right",
                                                      padx=(8, 0))

        # ④ 结果 (端口电感 / 端口电阻 / T 型等效) -> 二级独立窗口,
        #    控件在第一次点【打开结果窗口…】时才创建, 这里先置空。
        self._mx_reswin = None
        self.tv_mxL = self.tv_mxR = self.tv_mxT = None
        self.cb_mxprim = self.cb_mxsec = None

        # 单位改变 -> 自动重渲染 (仅对"从结果目录读入"的矩阵, 手填矩阵不覆盖)
        self.mx_ru_in.trace_add("write", self._mx_on_unit_change)
        self.mx_lu_in.trace_add("write", self._mx_on_unit_change)
        self.mx_ru_out.trace_add("write", self._mx_on_outunit_change)
        self.mx_lu_out.trace_add("write", self._mx_on_outunit_change)
        self.mx_si = None

        # ---------------- 日志
        lf = ttk.LabelFrame(pw_main, text="日志",
                            style="Card.TLabelframe", padding=4)
        pw_main.add(lf, minsize=80, height=185, stretch="never",
                   padx=6, pady=6)
        _tkw = text_kw()
        _tkw["font"] = ("Consolas", 9)
        self.txt = scrolledtext.ScrolledText(lf, height=12, wrap="none",
                                             **_tkw)
        self.txt.pack(fill="both", expand=True, padx=4, pady=4)
        for tag, col in (("err", PALETTE["danger"]), ("ok", PALETTE["ok"]),
                         ("cmd", PALETTE["accent"])):
            self.txt.tag_configure(tag, foreground=col)
        ttk.Button(lf, text="清空日志",
                   command=lambda: self.txt.delete("1.0", tk.END)).pack(
            anchor="e", padx=6, pady=(0, 4))

        # ---- Tab: PCB 绕组导入全流程 · ① 绕组设计选择
        t_flow1 = ttk.Frame(nb.body)
        idx_flow1 = nb.add(t_flow1, text="① 绕组设计选择", icon="cil-layers",
                           group="pcb绕组导入全流程")
        self.flow = {}                      # 全流程的中间状态（后续步骤共用）
        self._flow_pick = None              # (project, design)

        pw_f1 = tk.PanedWindow(t_flow1, orient=tk.VERTICAL, sashwidth=6,
                               sashrelief="flat", bg=PALETTE["bg"], bd=0)
        pw_f1.pack(fill="both", expand=True)

        top_f1 = ttk.Frame(pw_f1)
        pw_f1.add(top_f1, minsize=240, stretch="always")

        f1a = ttk.Frame(top_f1)
        f1a.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(f1a, text="① 读取打开的工程，选出要导入的「纯绕组」设计",
                  font=(FONT_FAMILY, int(11 * SCALE), "bold")).pack(side="left")
        self.b_projlist = ttk.Button(f1a, text="读取打开的工程",
                                     command=self.do_projlist,
                                     style="Accent.TButton")
        self.b_projlist.pack(side="right")

        f1b = ttk.Frame(top_f1)
        f1b.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Label(f1b,
                  text="只列出当前 AEDT 里已打开的工程；不会新建工程、也不会切换激活设计。",
                  style="Muted.TLabel").pack(side="left")

        tvf = ttk.Frame(top_f1)
        tvf.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.tv_flow = ttk.Treeview(tvf, columns=("soltype", "designtype"),
                                    show="tree headings", height=12,
                                    selectmode="browse")
        self.tv_flow.heading("#0", text="工程 / 设计")
        self.tv_flow.heading("soltype", text="求解类型")
        self.tv_flow.heading("designtype", text="类型")
        self.tv_flow.column("#0", width=int(380 * SCALE), anchor="w")
        self.tv_flow.column("soltype", width=int(150 * SCALE), anchor="w")
        self.tv_flow.column("designtype", width=int(120 * SCALE), anchor="w")
        sb_f1 = ttk.Scrollbar(tvf, orient="vertical",
                              command=self.tv_flow.yview)
        self.tv_flow.configure(yscrollcommand=sb_f1.set)
        self.tv_flow.pack(side="left", fill="both", expand=True)
        sb_f1.pack(side="right", fill="y")
        self.tv_flow.bind("<<TreeviewSelect>>", self._flow_on_pick)

        bot_f1 = ttk.Frame(pw_f1)
        pw_f1.add(bot_f1, minsize=150, height=170, stretch="never")
        self.v_flow1 = tk.StringVar(
            value="尚未选择 —— 先点右上角【读取打开的工程】")
        ttk.Label(bot_f1, textvariable=self.v_flow1, style="Muted.TLabel",
                  wraplength=int(820 * SCALE)).pack(anchor="w", padx=10,
                                                    pady=(8, 4))
        f1c = ttk.Frame(bot_f1)
        f1c.pack(fill="x", padx=10, pady=(0, 8))
        self.b_flow_ok = ttk.Button(f1c, text="确定：用这个设计作为绕组设计",
                                    command=self._flow_confirm,
                                    state="disabled",
                                    style="Accent.TButton")
        self.b_flow_ok.pack(side="right")

        # ---- ② 材质往返（copper -> air -> copper）
        tk.Frame(bot_f1, bg=PALETTE["border"], height=1).pack(
            fill="x", padx=10, pady=(4, 6))
        f1d = ttk.Frame(bot_f1)
        f1d.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Label(f1d,
                  text="② 材质往返：把该设计里所有 copper 实体的材质先改成 air、"
                       "再改回 copper（强制刷新材质绑定）",
                  font=(FONT_FAMILY, int(9.5 * SCALE))).pack(side="left")
        self.b_matflow = ttk.Button(f1d, text="对所有 copper 执行往返",
                                    command=self.do_matflow,
                                    state="disabled",
                                    style="Accent.TButton")
        self.b_matflow.pack(side="right")
        self.v_matsave = tk.BooleanVar(value=False)
        ttk.Checkbutton(f1d, text="完成后保存工程",
                        variable=self.v_matsave).pack(side="right", padx=(0, 10))
        f1e = ttk.Frame(bot_f1)
        f1e.pack(fill="x", padx=10, pady=(0, 8))
        self.v_matflow = tk.StringVar(value="尚未执行")
        ttk.Label(f1e, textvariable=self.v_matflow, style="Muted.TLabel",
                  wraplength=int(820 * SCALE)).pack(anchor="w")

        # ---- Tab: PCB 绕组导入全流程 · ② 目标设计与对齐
        t_flow2 = ttk.Frame(nb.body)
        idx_flow2 = nb.add(t_flow2, text="② 目标设计 / 对齐",
                           icon="cil-equalizer", group="pcb绕组导入全流程")
        self._flow2_pick = None

        pw_f2 = tk.PanedWindow(t_flow2, orient=tk.VERTICAL, sashwidth=6,
                               sashrelief="flat", bg=PALETTE["bg"], bd=0)
        pw_f2.pack(fill="both", expand=True)

        top_f2 = ttk.Frame(pw_f2)
        pw_f2.add(top_f2, minsize=170, stretch="always")

        f2a = ttk.Frame(top_f2)
        f2a.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(f2a, text="③ 读取设计列表，选出「目标设计」（含磁芯的那个）",
                  font=(FONT_FAMILY, int(11 * SCALE), "bold")).pack(side="left")
        self.b_flowlist = ttk.Button(f2a, text="读取设计列表",
                                     command=self.do_flowlist,
                                     style="Accent.TButton")
        self.b_flowlist.pack(side="right")

        tvf2 = ttk.Frame(top_f2)
        tvf2.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.tv_flow2 = ttk.Treeview(tvf2, columns=("soltype", "designtype"),
                                     show="tree headings", height=7,
                                     selectmode="browse")
        self.tv_flow2.heading("#0", text="工程 / 设计")
        self.tv_flow2.heading("soltype", text="求解类型")
        self.tv_flow2.heading("designtype", text="类型")
        self.tv_flow2.column("#0", width=int(360 * SCALE), anchor="w")
        self.tv_flow2.column("soltype", width=int(150 * SCALE), anchor="w")
        self.tv_flow2.column("designtype", width=int(120 * SCALE), anchor="w")
        sb_f2 = ttk.Scrollbar(tvf2, orient="vertical",
                              command=self.tv_flow2.yview)
        self.tv_flow2.configure(yscrollcommand=sb_f2.set)
        self.tv_flow2.pack(side="left", fill="both", expand=True)
        sb_f2.pack(side="right", fill="y")
        self.tv_flow2.bind("<<TreeviewSelect>>", self._flow2_on_pick)

        f2c = ttk.Frame(top_f2)
        f2c.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(f2c, text="绕组设计（源）：",
                  font=(FONT_FAMILY, int(9.5 * SCALE))).pack(side="left")
        self.v_f2src = tk.StringVar(value="")
        self.cb_f2src = ttk.Combobox(f2c, textvariable=self.v_f2src,
                                     state="readonly",
                                     width=int(36 * SCALE))
        self.cb_f2src.pack(side="left", padx=(2, 14))
        self.cb_f2src.bind("<<ComboboxSelected>>", self._flow2_on_combo)
        self._widen_combo(self.cb_f2src)
        ttk.Label(f2c, text="目标设计（复制件）：",
                  font=(FONT_FAMILY, int(9.5 * SCALE))).pack(side="left")
        self.v_f2tgt = tk.StringVar(value="")
        self.cb_f2tgt = ttk.Combobox(f2c, textvariable=self.v_f2tgt,
                                     state="readonly",
                                     width=int(36 * SCALE))
        self.cb_f2tgt.pack(side="left", padx=(2, 0))
        self.cb_f2tgt.bind("<<ComboboxSelected>>", self._flow2_on_combo)
        self._widen_combo(self.cb_f2tgt)

        bot_f2 = ttk.Frame(pw_f2)
        pw_f2.add(bot_f2, minsize=310, height=360, stretch="always")

        f2b = ttk.Frame(bot_f2)
        f2b.pack(fill="x", padx=8, pady=(4, 2))
        self.v_flow2 = tk.StringVar(value="目标设计：未选择")
        ttk.Label(f2b, textvariable=self.v_flow2,
                  style="Muted.TLabel").pack(anchor="w")

        self.b_f2copy, self.v_f2copy = self._flow2_step(
            bot_f2, "④", "复制目标设计（自动加时间戳后缀）",
            "复制设计", self.do_flow2_copy)
        self.b_f2clean, self.v_f2clean = self._flow2_step(
            bot_f2, "⑤", "在 AEDT 里选中「目标设计的定位孔」-> 读取，"
                          "保留它、删除其余全部 copper",
            "读取选中并清理", self.do_flow2_clean)
        self.b_f2xfer, self.v_f2xfer = self._flow2_step(
            bot_f2, "⑥", "把「绕组设计（源）」里的全部 copper 复制到目标设计",
            "复制绕组铜", self.do_flow2_xfer)
        self.b_f2rot, self.v_f2rot = self._flow2_step(
            bot_f2, "⑦", "把复制来的 copper 绕 Z 轴旋转 -90°",
            "旋转 -90°", self.do_flow2_rot)
        self.b_f2align, self.v_f2align = self._flow2_step(
            bot_f2, "⑧", "在 AEDT 里选中「绕组侧的定位孔」-> 平移到目标定位孔上",
            "对齐", self.do_flow2_align)
        self.b_f2core, self.v_f2core = self._flow2_step(
            bot_f2, "⑨", "以第 1 组定位孔与磁芯相对位置为基准，对齐其余 7 组磁芯",
            "对齐其余磁芯", self.do_flow2_corealign)

        # ---- Tab: PCB 绕组导入全流程 · ③ 副边激励
        t_flow3 = ttk.Frame(nb.body)
        idx_flow3 = nb.add(t_flow3, text="③ 副边激励", icon="cil-ring-left",
                           group="pcb绕组导入全流程")

        pw_f3 = tk.PanedWindow(t_flow3, orient=tk.VERTICAL, sashwidth=6,
                               sashrelief="flat", bg=PALETTE["bg"], bd=0)
        pw_f3.pack(fill="both", expand=True)

        top_f3 = ttk.Frame(pw_f3)
        pw_f3.add(top_f3, minsize=90, height=110, stretch="never")

        f3a = ttk.Frame(top_f3)
        f3a.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(f3a, text="目标设计：",
                  font=(FONT_FAMILY, int(9.5 * SCALE))).pack(side="left")
        self.v_f3tgt = tk.StringVar(value="")
        self.cb_f3tgt = ttk.Combobox(f3a, textvariable=self.v_f3tgt,
                                     state="readonly",
                                     width=int(50 * SCALE))
        self.cb_f3tgt.pack(side="left", padx=(2, 8))
        self.cb_f3tgt.bind("<<ComboboxSelected>>", self._flow3_on_combo)
        self._widen_combo(self.cb_f3tgt)
        ttk.Button(f3a, text="沿用②页目标",
                   command=self.do_flow3_inherit).pack(side="left", padx=2)
        ttk.Button(f3a, text="读取设计列表",
                   command=self.do_flow3_list,
                   style="Accent.TButton").pack(side="left", padx=2)

        f3b = ttk.Frame(top_f3)
        f3b.pack(fill="x", padx=8, pady=(0, 6))
        self.v_f3info = tk.StringVar(
            value="先确定目标设计（可沿用②页，也可自己读列表）")
        ttk.Label(f3b, textvariable=self.v_f3info,
                  style="Muted.TLabel",
                  wraplength=int(860 * SCALE)).pack(anchor="w")

        bot_f3 = ttk.Frame(pw_f3)
        pw_f3.add(bot_f3, minsize=240, stretch="always")

        self.b_f3sgnd, self.v_f3sgnd = self._flow3_step(
            bot_f3, "⑨",
            "删除当前设计中所有以 SGND 为前缀的 copper 实体",
            [("删除 SGND 铜", self.do_flow3_sgnd)])

        self.b_f3find, self.v_f3find = self._flow3_step(
            bot_f3, "⑩",
            "在 AEDT 里选中一个「副边」实体 -> 按体积找同类 -> 在 135° 倒角处开 section",
            [("预览同类体积", self.do_flow3_find),
             ("按体积开 section", self.do_flow3_sec)])

        f3c = ttk.Frame(bot_f3)
        f3c.pack(fill="x", padx=(int(30 * SCALE), 8))
        ttk.Label(f3c, text="切割偏移 (mm)：",
                  font=(FONT_FAMILY, int(9 * SCALE))).pack(side="left")
        self.v_f3off = tk.StringVar(value="auto")
        ttk.Entry(f3c, textvariable=self.v_f3off, width=10).pack(side="left",
                                                                 padx=(2, 8))
        ttk.Label(f3c,
                  text="auto = 自动找 135° 倒角；若参照实体已有 <名>_Section1 则沿用它的位置",
                  style="Muted.TLabel").pack(side="left")

        self.b_f3ct, self.v_f3ct = self._flow3_step(
            bot_f3, "⑪",
            "给每片 section 加 Coil Terminal（Number of Conductor = 1），"
            "按 X 正负归入 WindingSec_A / WindingSec_B",
            [("加端子并归组", self.do_flow3_ct)])

        self.b_f3pri, self.v_f3pri = self._flow3_step(
            bot_f3, "⑫",
            "原边激励全流程：在 AEDT 里选中 2 个「原边绕组实体」-> 一键完成 "
            "split / 顶面 sweep / subtract / separate / 材质 / 半高 XY section / "
            "Coil Terminal / 按 X 归入 WindingPri_A、WindingPri_B",
            [("对选中的两个原边实体执行全流程", self.do_f3_pri)])

        # ---------------- 左侧菜单分类分组（视觉顺序；页索引不变）
        # 仿真模型处理 = 改动后会使现有结果失效的 tab（目前仅 Winding 管理）
        # 仿真后处理   = 只读取 / 只后处理，不动模型的 tab
        _TAB_ORDER = {
            "总览 / 扫描": 0,
            "Ohmic Loss 积分": 1,
            "损耗柱状图": 2,
            "电流积分": 3,
            "体积排序 / 匹配": 4,
            "电流密度场图": 5,
            "温度赋值": 6,
            "Winding 管理": 7,
            "matrix等效": 8,
            "① 绕组设计选择": idx_flow1,
            "② 目标设计 / 对齐": idx_flow2,
            "③ 副边激励": idx_flow3,
        }
        nb.layout([
            # 空组名 = 无分组标题的独立顶层 tab（总览排最前）
            ("", [_TAB_ORDER["总览 / 扫描"]]),
            ("pcb绕组导入全流程", [_TAB_ORDER["① 绕组设计选择"],
                                  _TAB_ORDER["② 目标设计 / 对齐"],
                                  _TAB_ORDER["③ 副边激励"]]),
            ("仿真模型处理", [_TAB_ORDER["Winding 管理"]]),
            ("仿真后处理", [
                _TAB_ORDER["Ohmic Loss 积分"],
                _TAB_ORDER["损耗柱状图"],
                _TAB_ORDER["电流积分"],
                _TAB_ORDER["体积排序 / 匹配"],
                _TAB_ORDER["电流密度场图"],
                _TAB_ORDER["温度赋值"],
                _TAB_ORDER["matrix等效"],
            ]),
        ])

        self.log("提示：先点【扫描当前设计】。所有操作只作用于 AEDT 里当前激活的设计。")

    # ---------------------------------------------------------- matrix等效
    def _mx_pick(self, labels, values, title="请选择"):
        """通用单选对话框 (Listbox + 确定/取消), 默认选中最后一项; 返回 value 或 None。"""
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("720x320")
        win.resizable(True, True)
        win.minsize(480, 260)
        win.transient(self.root)
        win.grab_set()
        ttk.Label(win, text=title).pack(anchor="w", padx=8, pady=(8, 4))
        mid = ttk.Frame(win)
        mid.pack(fill="both", expand=True, padx=8)
        lb = tk.Listbox(mid, **listbox_kw())
        sb = ttk.Scrollbar(mid, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for s in labels:
            lb.insert("end", s)
        if labels:
            lb.selection_set(len(labels) - 1)
            lb.see(len(labels) - 1)
        out = [None]

        def ok():
            i = lb.curselection()
            if i:
                out[0] = values[i[0]]
            win.destroy()

        btn = ttk.Frame(win)
        btn.pack(fill="x", padx=8, pady=8)
        ttk.Button(btn, text="取消", command=win.destroy).pack(side="right",
                                                              padx=(6, 0))
        ttk.Button(btn, text="确定", command=ok,
                   style="Accent.TButton").pack(side="right")
        win.wait_window()
        return out[0]

    def do_mx_read(self):
        """直读 .aedtresults 里 Maxwell Matrix 结果 (零 AEDT 交互, 不开子进程)。"""
        import glob as _glob
        import time as _time
        ri = (self.state or {}).get("results") or {}
        rdir = ri.get("dir", "")
        if not rdir or not os.path.isdir(rdir):
            messagebox.showwarning(
                "matrix等效",
                "请先点顶部【扫描当前设计】——\n"
                "读 Matrix 结果需要扫描结果里的结果目录路径。")
            return
        cands = sorted(_glob.glob(os.path.join(rdir, "*_PAR*.sd")),
                       key=lambda p: os.path.getmtime(p))
        if not cands:
            messagebox.showwarning(
                "matrix等效",
                "结果目录里没有 Matrix 结果文件 (*_PAR*.sd)：\n%s\n\n"
                "（该设计可能没有保存过 Matrix 求解结果；需先在 Maxwell 里配置 "
                "Matrix 参数并求解）" % rdir)
            return
        if len(cands) > 1:
            labels = []
            for p in cands:
                try:
                    rs = mx_parse_par_sd(p)
                    n = max([max(i, j) for r in rs for (i, j) in r["M"]] or [0])
                except Exception:
                    rs, n = [], 0
                labels.append("%s   [%d×%d 矩阵, %d 个解点, %s]"
                              % (os.path.basename(p), n, n, len(rs),
                                 _time.strftime("%m-%d %H:%M",
                                                _time.localtime(os.path.getmtime(p)))))
            path = self._mx_pick(
                labels, cands,
                "选择 Matrix 结果文件（默认 = 最新，通常 SOL 编号最大 = 最终解）")
            if not path:
                return
        else:
            path = cands[0]
        self._mx_load_par(path, rdir)

    def _mx_load_par(self, path, rdir):
        """解析选中的 .sd -> 生成「电阻, 电感」双值矩阵文本 -> 填入矩阵框。"""
        import math as _math
        import re as _re4
        try:
            rows = mx_parse_par_sd(path)
        except Exception as e:
            messagebox.showerror("matrix等效", "解析失败: %s" % e)
            return
        if not rows:
            messagebox.showerror("matrix等效",
                                 "文件里没有矩阵数据:\n%s" % path)
            return
        if len(rows) > 1:
            labels = []
            for k, r in enumerate(rows):
                n = max([max(i, j) for (i, j) in r["M"]] or [0])
                extra = ", ".join("%g" % v for v in r["nsi"])
                labels.append("解点 #%d: %d×%d 矩阵, 主变量=%s%s"
                              % (k + 1, n, n,
                                 ("%g" % r["lead"]) if r["lead"] is not None else "?",
                                 (", 内禀=" + extra) if extra else ""))
            row = self._mx_pick(
                labels, rows,
                "选择解点（默认 = 最后一个，通常是最终频率点）")
            if row is None:
                return
        else:
            row = rows[0]
        n = max([max(i, j) for (i, j) in row["M"]] or [0])
        if n < 1:
            messagebox.showerror("matrix等效", "未解析出矩阵元素")
            return

        # ---- 行名: 三级回退 (2026-09-16 加固)
        #   1) .aedt: Winding 名 + MatrixEntry(Source=ID) 顺序 —— 名字最准确
        #   2) .sd 首行的激励 ID 清单 x .aedt 的 {ID: name} —— 矩阵 ID 对不上也
        #      能出名字（多绕组矩阵的 .sd 首行就是有序 ID 表）
        #   3) W1..Wn
        names = None
        sid = [int(x) for x in (row.get("ids") or [])]
        dname = (self.state or {}).get("design", "")
        pres = os.path.dirname(rdir)
        aedt = os.path.join(os.path.dirname(pres),
                            os.path.basename(pres).replace(".aedtresults", "") + ".aedt")
        m = _re4.search(r"_PAR(\d+)_", os.path.basename(path))
        mid = int(m.group(1)) if m else None
        windings, matrices = None, None
        if os.path.isfile(aedt) and dname:
            self.log("matrix等效: 解析工程文件取激励名 …")
            try:
                self.root.update_idletasks()
                windings, matrices = mx_windings_from_aedt(aedt, dname)
            except Exception as e:
                windings, matrices = None, None
                self.log("matrix等效: 工程文件解析失败 (%s)" % e, "err")
        # 1) MatrixEntry 顺序
        if windings and matrices:
            srcs = matrices.get(mid, {}).get("sources") if mid is not None else None
            if not srcs:
                srcs = list(matrices.values())[0]["sources"]
            if len(srcs) >= n:
                names = [windings.get(s, "W%d" % (k + 1))
                         for k, s in enumerate(srcs[:n])]
        # 2) .sd 首行 ID x Winding 映射
        if not names and windings and len(sid) >= n:
            names = [windings.get(s, "ID%d" % s) for s in sid[:n]]
        if not names and windings and len(windings) >= n and len(sid) < n:
            names = list(windings.values())[:n]
        if not names:
            names = ["W%d" % (k + 1) for k in range(n)]

        # ---- 自洽校验 MI ≈ 2πf·M (f 取行首/NSI 里 >1e3 的值)
        freq = None
        for v in ([row["lead"]] if row["lead"] is not None else []) + row["nsi"]:
            if v and v > 1e3:
                freq = v
                break
        if freq:
            for (i, j), lv in sorted(row["M"].items()):
                iv = row["MI"].get((i, j))
                if iv and lv:
                    est = iv / (2 * _math.pi * freq)
                    dev = abs(est - lv) / abs(lv) * 100
                    if dev > 2:
                        self.log("matrix等效: 注意 M[%d,%d]=%.6g H 与 MI/(2πf)=%.6g H "
                                 "偏差 %.1f%%" % (i, j, lv, est, dev))
                    break

        # 保存 SI 原始矩阵 (H / Ω), 之后按输入单位渲染 -> 改单位时数值自动换算
        import numpy as _np
        Lsi = _np.zeros((n, n))
        for (i, j), v in row["M"].items():
            if 1 <= i <= n and 1 <= j <= n:
                Lsi[i - 1, j - 1] = v
        Rsi = None
        if row["MR"]:
            Rsi = _np.zeros((n, n))
            for (i, j), v in row["MR"].items():
                if 1 <= i <= n and 1 <= j <= n:
                    Rsi[i - 1, j - 1] = v
        self.mx_si = {"names": names, "L": Lsi, "R": Rsi}
        self.mx_Lp = None
        self.mx_Rp = None
        self.mx_ru_in.set("Ω")
        self.mx_lu_in.set("µH")
        self._mx_render_si()
        self.log("matrix等效: 已读 %s —— %d×%d 矩阵（R=MR, L=M，按输入单位显示）；行名: %s"
                 % (os.path.basename(path), n, n, ", ".join(names)), "ok")

    def _mx_rin(self):
        return dict(_icc.R_UNITS).get(self.mx_ru_in.get(), 1.0)

    def _mx_lin(self):
        return dict(_icc.L_UNITS).get(self.mx_lu_in.get(), 1e-6)

    def do_mx_file(self):
        """导入矩阵文本文件 (txt/tab/csv), 填入文本框并自动解析。"""
        p = filedialog.askopenfilename(
            filetypes=[("矩阵文本", "*.txt;*.tab;*.csv;*.mtx"),
                       ("所有文件", "*.*")])
        if not p:
            return
        with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
            t = f.read()
        self.mx_txt.delete("1.0", "end")
        self.mx_txt.insert("1.0", t)
        self.do_mx_parse()

    def do_mx_paste(self):
        """剪贴板 -> 矩阵文本框并自动解析。"""
        try:
            t = self.clipboard_get()
        except Exception:
            messagebox.showwarning("提示", "剪贴板没有文本")
            return
        self.mx_txt.delete("1.0", "end")
        self.mx_txt.insert("1.0", t)
        self.do_mx_parse()

    def do_mx_demo(self):
        """填入 6 层示例矩阵 + 3 端口定义并直接计算。"""
        self.mx_txt.delete("1.0", "end")
        self.mx_txt.insert("1.0", MX_DEMO_MATRIX)
        self.mx_ports = mx_parse_port_blocks(MX_DEMO_PORTS)
        self._mx_refresh_ports()
        self.do_mx_compute()

    def do_mx_parse(self):
        """解析矩阵文本框 -> (层名, R, L); 成功返回 True。"""
        if _icc is None:
            self.mx_st1.set("矩阵: indcalc_core 不可用")
            return False
        try:
            names, R, L = _icc.parse_matrix_rl(
                self.mx_txt.get("1.0", "end"),
                r_unit=self._mx_rin(), l_unit=self._mx_lin())
        except Exception as e:
            self.mx_st1.set("矩阵: 解析失败 — %s" % e)
            self.log("matrix等效: 矩阵解析失败: %s" % e, "err")
            return False
        self.mx_names, self.mx_R, self.mx_L = names, R, L
        kind = "R+L 双值" if R is not None else "纯电感"
        self.mx_st1.set("矩阵: %d 层 (%s)" % (len(names), kind))
        head = ", ".join(names[:8]) + ("…" if len(names) > 8 else "")
        self.log("matrix等效: 矩阵解析 OK — %d 层 (%s): %s"
                 % (len(names), kind, head), "ok")
        return True

    def do_mx_portfile(self):
        """从文本导入端口定义 (DSL: @端口名 [串联|并联] + 每行一段)。"""
        p = filedialog.askopenfilename(
            filetypes=[("端口定义文本", "*.txt;*.port;*.def"),
                       ("所有文件", "*.*")])
        if not p:
            return
        with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
            t = f.read()
        try:
            ports = mx_parse_port_blocks(t)
        except Exception as e:
            messagebox.showerror("matrix等效", "端口文本解析失败:\n%s" % e)
            return
        self.mx_ports = ports
        self._mx_refresh_ports()
        self.log("matrix等效: 已从文本导入 %d 个端口" % len(ports), "ok")

    def do_mx_portexport(self):
        """把当前端口定义导出为 DSL 文本 (可保存 / 复制)。"""
        if not self.mx_ports:
            messagebox.showwarning("matrix等效", "还没有端口定义")
            return
        out = []
        for p in self.mx_ports:
            out.append("@%s %s" % (p["name"],
                                    "串联" if p.get("chain_mode", "series") == "series"
                                    else "并联"))
            for s in p.get("segments", []):
                brs = s.get("branches", [])
                out.append(" | ".join(
                    "S: " + ", ".join(("-" if sg < 0 else "") + str(nm)
                                      for (nm, sg) in b) if len(b) > 1
                    else ("- " if b[0][1] < 0 else "") + str(b[0][0])
                    for b in brs))
            out.append("")
        text = "\n".join(out).strip() + "\n"
        win = tk.Toplevel(self.root)
        win.title("端口定义文本 (DSL)")
        win.geometry("720x420")
        win.resizable(True, True)
        win.minsize(520, 320)
        win.transient(self.root)
        win.grab_set()
        ttk.Label(win, text="可编辑后保存；语法: @端口名 [串联|并联] 开端口, 每行一段, "
                            "S: 层1, 层2 = 支路内层串联, | 分隔并联支路, -层名 = 反接",
                  wraplength=690).pack(anchor="w", padx=8, pady=(8, 4))
        box = tk.Text(win, **text_kw())
        box.pack(fill="both", expand=True, padx=8)
        box.insert("1.0", text)
        btn = ttk.Frame(win)
        btn.pack(fill="x", padx=8, pady=8)

        def save():
            fp = filedialog.asksaveasfilename(
                defaultextension=".txt", filetypes=[("文本", "*.txt")],
                initialfile="ports.txt")
            if not fp:
                return
            with open(fp, "w", encoding="utf-8") as f:
                f.write(box.get("1.0", "end"))
            self.log("matrix等效: 端口定义已导出 " + fp, "ok")
            win.destroy()

        ttk.Button(btn, text="关闭", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btn, text="保存到文件…", command=save).pack(side="right")


    def _mx_edit_sel(self):
        sel = self.tv_mxP.selection()
        if sel:
            self._mx_edit_port(self.tv_mxP.index(sel[0]))

    def _mx_del_port(self):
        sel = self.tv_mxP.selection()
        if not sel:
            return
        i = self.tv_mxP.index(sel[0])
        if 0 <= i < len(self.mx_ports):
            del self.mx_ports[i]
            self._mx_refresh_ports()

    def _mx_refresh_ports(self):
        """刷新端口列表 (描述格式同 indcalc_gui: (W1串W2) ∥ (W3))。"""
        tv = self.tv_mxP
        tv.delete(*tv.get_children())
        for p in self.mx_ports:
            joiner = "串" if p.get("chain_mode", "series") == "series" else "∥"
            segs = []
            for s in p.get("segments", []):
                parts = ["(" + "串".join(("-" if sg < 0 else "") + str(nm)
                                         for (nm, sg) in b) + ")"
                         for b in s.get("branches", [])]
                if parts:
                    segs.append("∥".join(parts))
            tv.insert("", "end", values=(p.get("name", "?"), joiner.join(segs)))
        n = len(self.mx_ports)
        self.mx_st2.set("端口: %d 个" % n if n else "端口: 未定义")

    def _mx_edit_port(self, index=-1):
        """端口编辑器 (独立窗口): 端口名 / 段间连接 / 段(并联支路数) / 支路(串联层 + 反接)。

        交互与 indcalc_gui.edit_port 一致 (去掉超级端口部分)。
        """
        if not getattr(self, "mx_names", None):
            messagebox.showwarning(
                "matrix等效",
                "请先解析矩阵（导入 / 粘贴 / 从结果目录读 Matrix），\n"
                "端口定义需要从矩阵取层名。")
            return
        layer_choices = list(self.mx_names)
        target = self.mx_ports
        p0 = target[index] if 0 <= index < len(target) else None

        win = tk.Toplevel(self.root)
        win.title("端口编辑器" if p0 is None else
                  "端口编辑器 — %s" % p0.get("name", ""))
        win.geometry("860x620")
        win.resizable(True, True)
        win.minsize(760, 480)
        win.transient(self.root)
        win.grab_set()
        btnbar = ttk.Frame(win)
        btnbar.pack(side="bottom", fill="x", padx=8, pady=8)

        row = ttk.Frame(win)
        row.pack(fill="x", padx=8, pady=6)
        ttk.Label(row, text="端口名:").pack(side="left")
        name_var = tk.StringVar(value=(p0["name"] if p0
                                       else "Port%d" % (len(target) + 1)))
        ttk.Entry(row, textvariable=name_var, width=14).pack(side="left", padx=6)
        ttk.Label(row, text="段间连接:").pack(side="left", padx=(14, 2))
        cur_chain = p0.get("chain_mode", "series") if p0 else "series"
        chain_var = tk.StringVar(value="串联" if cur_chain == "series" else "并联")
        ttk.Combobox(row, textvariable=chain_var, width=8, state="readonly",
                     values=["串联", "并联"]).pack(side="left", padx=6)
        ttk.Label(row, text="(段与段之间)",
                  style="Muted.TLabel").pack(side="left")
        avail = "、".join(layer_choices[:24]) + ("…" if len(layer_choices) > 24 else "")
        ttk.Label(win, text="可用层: " + avail, wraplength=1200,
                  foreground=PALETTE["accent"]).pack(anchor="w", padx=8)

        hint = ttk.Label(win, justify="left", text="")
        hint.pack(anchor="w", padx=8, pady=4)

        def _upd_hint(*_):
            if chain_var.get() == "串联":
                head, tail = "段间串联: 各段电流相同, 磁链相加", "→ [(W1串W2)∥W3] 串 (W4串W5)。"
            else:
                head, tail = "段间并联: 各段电压相同, 电流相加", "→ [(W1串W2)∥W3] ∥ (W4串W5)。"
            hint.config(text=head + "。段内可设 N 条并联支路:\n"
                        "  (支路内层串联, 支路间并联; 支路数=1 即该段所有层串联)\n"
                        "层名从下拉选择, 每槽勾选“反”表示反接; "
                        "每条支路可用“＋层”追加串联槽。\n"
                        "例: 段1 支路数2 → (W1串W2) ∥ (W3);  "
                        "段2 支路数1 → (W4串W5)\n" + tail)
        chain_var.trace_add("write", _upd_hint)
        _upd_hint()

        outer = ttk.Frame(win)
        outer.pack(fill="both", expand=True, padx=8, pady=(0, 2))
        canvas = tk.Canvas(outer, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        segbox = ttk.Frame(canvas)
        _wid = canvas.create_window((0, 0), window=segbox, anchor="nw")
        segbox.bind("<Configure>",
                    lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        def _resize_inner(e):
            # 窗口横向拉伸时, 内部段容器跟随变宽 (否则拉宽后内容仍挤在左边)
            try:
                canvas.itemconfig(_wid, width=e.width)
            except Exception:
                pass
        canvas.bind("<Configure>", _resize_inner)
        canvas.bind("<MouseWheel>",
                    lambda e: canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        seg_rows = []

        def add_seg(branches_spec=None):
            n = len(seg_rows) + 1
            frm = ttk.LabelFrame(segbox, text="段 %d" % n, padding=2)
            frm.pack(fill="x", pady=3)
            top = ttk.Frame(frm)
            top.pack(fill="x", padx=6, pady=2)
            ttk.Label(top, text="并联支路数:").pack(side="left")
            nb_var = tk.StringVar()
            ttk.Combobox(top, textvariable=nb_var, width=3, state="readonly",
                         values=[str(i) for i in range(1, 9)]).pack(side="left", padx=4)
            ttk.Label(top, text="(每支路 = 若干层串联, 支路间并联)",
                      style="Muted.TLabel").pack(side="left")
            idx = len(seg_rows)
            ttk.Button(top, text="删除段", width=8,
                       command=lambda: del_seg(idx)).pack(side="right")
            box = ttk.Frame(frm)
            box.pack(fill="x", padx=6, pady=(0, 4))
            branches = []
            pending = [None]

            def add_branch(layers=None):
                r = ttk.Frame(box)
                r.pack(fill="x", pady=1)
                ttk.Label(r, text="支路%d:" % (len(branches) + 1)).pack(side="left")
                slotsf = ttk.Frame(r)
                slotsf.pack(side="left", fill="x", expand=True, padx=4)
                slots = []
                branches.append({"slots": slots})

                def add_slot(name="", sign=1):
                    f = ttk.Frame(slotsf)
                    f.pack(side="left", padx=(0, 4))
                    var = tk.StringVar(value=name)
                    ttk.Combobox(f, textvariable=var, width=14,
                                 values=layer_choices,
                                 state="readonly").pack(side="left")
                    rev = tk.BooleanVar(value=(sign < 0))
                    ttk.Checkbutton(f, text="反", variable=rev).pack(side="left",
                                                                    padx=(2, 0))
                    slots.append({"var": var, "rev": rev, "frm": f})

                if layers:
                    for nm, sgn in layers:
                        add_slot(nm, sgn)
                else:
                    add_slot()
                ttk.Button(r, text="＋层", width=4,
                           command=add_slot).pack(side="left")
                ttk.Button(r, text="－", width=2,
                           command=lambda: (slots.pop()["frm"].destroy()
                                            if len(slots) > 1 else None)).pack(side="left")

            def rebuild(*_):
                if pending[0] is not None:
                    old = pending[0]
                    pending[0] = None
                else:
                    old = [[(s["var"].get().strip(), -1 if s["rev"].get() else 1)
                            for s in br["slots"] if s["var"].get().strip()]
                           for br in branches]
                for w in box.winfo_children():
                    w.destroy()
                branches.clear()
                try:
                    n_b = int(nb_var.get())
                except ValueError:
                    n_b = 1
                for i in range(n_b):
                    add_branch(old[i] if i < len(old) else None)

            nb_var.trace_add("write", rebuild)
            if branches_spec is None:
                pending[0] = None
                nb_var.set("1")
            else:
                pending[0] = [[(nm, sgn) for (nm, sgn) in b] for b in branches_spec]
                nb_var.set(str(len(branches_spec)))
            seg_rows.append({"frm": frm, "nb": nb_var,
                             "branches": branches, "box": box})

        def del_seg(idx):
            if 0 <= idx < len(seg_rows) and seg_rows[idx] is not None:
                seg_rows[idx]["frm"].destroy()
                seg_rows[idx] = None

        bar2 = ttk.Frame(win)
        bar2.pack(fill="x", padx=8)
        ttk.Button(bar2, text="+ 添加段",
                   command=lambda: add_seg()).pack(side="left")
        ttk.Label(bar2, text="(每个段内: 多条并联支路, 每条支路内层串联)",
                  style="Muted.TLabel").pack(side="left", padx=8)

        if p0:
            chain_var.set("串联" if p0.get("chain_mode", "series") == "series"
                          else "并联")
            for s in p0.get("segments", []):
                if "branches" in s:
                    spec = [[(nm, sgn) for (nm, sgn) in b] for b in s["branches"]]
                else:
                    mode = s.get("mode", "parallel")
                    layers = s.get("layers", [])
                    spec = ([[(nm, sgn)] for (nm, sgn) in layers]
                            if mode == "parallel"
                            else [[(nm, sgn) for (nm, sgn) in layers]])
                add_seg(spec)
        else:
            add_seg()

        def ok():
            try:
                segs = []
                for r in seg_rows:
                    if r is None:
                        continue
                    branches = []
                    for br in r["branches"]:
                        layers = [(s["var"].get().strip(),
                                   -1 if s["rev"].get() else 1)
                                  for s in br["slots"] if s["var"].get().strip()]
                        if layers:
                            branches.append(layers)
                    if not branches:
                        raise ValueError("段内至少需要一条支路 (每条支路至少一个层)")
                    segs.append({"branches": branches})
                if not segs:
                    raise ValueError("端口至少需要一个段")
                p = {"name": name_var.get().strip() or "Port",
                     "chain_mode": ("series" if chain_var.get() == "串联"
                                    else "parallel"),
                     "segments": segs}
                if 0 <= index < len(target):
                    target[index] = p
                else:
                    target.append(p)
                self._mx_refresh_ports()
                win.destroy()
            except Exception as e:
                messagebox.showerror("端口定义错误", str(e), parent=win)

        ttk.Button(btnbar, text="取消", command=win.destroy).pack(side="right",
                                                                 padx=(6, 0))
        ttk.Button(btnbar, text="确定", command=ok,
                   style="Accent.TButton").pack(side="right")

    def _mx_render_si(self):
        """按当前输入单位把 SI 矩阵 (self.mx_si) 渲染成文本 -> 矩阵框 -> 重新解析。

        单元格用制表符分隔 (逗号才是 R,L 双值内部分隔, 见 indcalc tokenizer 规则)。
        """
        si = getattr(self, "mx_si", None)
        if not si:
            return
        names = si["names"]
        L, R = si["L"], si["R"]
        rsc = self._mx_rin()          # Ω / 单位
        lsc = self._mx_lin()          # H / 单位
        n = len(names)
        lines = []
        for i, nm in enumerate(names, 1):
            cells = []
            for j in range(1, n + 1):
                r = 0.0 if R is None else R[i - 1, j - 1] / rsc
                l = L[i - 1, j - 1] / lsc
                cells.append("%.8g, %.8g" % (r, l))
            lines.append(nm + "\t" + "\t".join(cells))
        self.mx_txt.delete("1.0", "end")
        self.mx_txt.insert("1.0", "\n".join(lines))
        self.do_mx_parse()

    def _mx_on_unit_change(self, *_):
        """输入单位 (电阻/电感) 改变: 结果目录读入的矩阵按新单位重新渲染并重解析。"""
        if not getattr(self, "mx_si", None):
            return                     # 手填 / 文本导入的矩阵不动, 避免覆盖用户输入
        self._mx_render_si()
        if self.mx_ports and getattr(self, "mx_Lp", None) is not None:
            self.do_mx_compute()       # 已算过则静默重算 (端口矩阵 + T 型)

    def _mx_on_outunit_change(self, *_):
        """输出单位改变: 重绘端口矩阵表 + T 型参数表 (不重算)。"""
        if getattr(self, "mx_Lp", None) is None:
            return
        self._mx_render_results()   # 结果窗口没打开时什么都不做

    def do_mx_compute(self):
        """主计算: 矩阵解析 -> 端口定义解析 -> 端口矩阵 (L/R) -> T 型等效。"""
        if _icc is None:
            messagebox.showerror("matrix等效", "indcalc_core / numpy 不可用, 无法计算")
            return
        if not self.do_mx_parse():
            return
        ports = list(self.mx_ports)
        if not ports:
            messagebox.showwarning("matrix等效",
                                   "请先点【添加端口】定义至少一个端口")
            return
        names = self.mx_names
        unknown = sorted({nm for p in ports for s in p["segments"]
                          for b in s["branches"] for (nm, _sg) in b} - set(names))
        if unknown:
            messagebox.showerror("matrix等效",
                                 "端口引用了矩阵中不存在的层名:\n"
                                 + ", ".join(unknown))
            return
        try:
            Lp, info = _icc.compute_port_matrix(
                self.mx_L, names, ports, keep_unused_open=self.mx_keep.get())
            Rp = None
            if self.mx_R is not None:
                Rp, _ = _icc.compute_port_matrix(
                    self.mx_R, names, ports, keep_unused_open=self.mx_keep.get())
        except Exception as e:
            messagebox.showerror("计算失败", str(e))
            return
        self.mx_Lp, self.mx_Rp = Lp, Rp
        self.mx_pnames = [p["name"] for p in ports]
        self.mx_st2.set("端口: %d 个 / %d 段" % (info["M"], info["K"]))
        self.mx_Lp, self.mx_Rp = Lp, Rp
        self.mx_pnames = [p["name"] for p in ports]
        self.mx_st2.set("端口: %d 个 / %d 段" % (info["M"], info["K"]))
        unused = ", ".join(info.get("unused_layers", []))
        self.log("matrix等效: 端口矩阵 OK — %d 端口 / %d 段%s"
                  % (info["M"], info["K"],
                     ("；开路未用层: " + unused) if unused else ""), "ok")
        # 结果填进二级窗口；算完自动弹出，窗口没开过也不会出错
        self._mx_render_results(auto_open=True)


    # -------------------------------------------- 结果二级窗口
    def _mx_results_ready(self):
        """结果窗口里的控件是否已创建（窗口可能一次都没打开过）。"""
        tv = getattr(self, "tv_mxL", None)
        # winfo_exists() 返回 0/1(int) —— 显式转 bool, 免得调用方 is True 判断失败
        return tv is not None and bool(tv.winfo_exists())

    def _mx_open_result(self):
        """打开（或唤醒）结果窗口：端口电感 / 端口电阻 / T 型等效 各占一页。

        控件是按需创建的 —— Tab 里只放一个【打开结果窗口…】按钮，没点开就
        不建控件。计算完再打开也能看到完整结果，因为数据存在
        self.mx_Lp / mx_Rp / mx_pnames 上，打开时会补渲染一次。
        """
        win = getattr(self, "_mx_reswin", None)
        if win is not None and win.winfo_exists():
            win.deiconify()
            win.lift()
            self._mx_render_results()
            return win

        win = tk.Toplevel(self.root)
        self._mx_reswin = win
        win.title("matrix 等效 — 结果")
        win.geometry("920x620")
        win.minsize(560, 380)
        win.configure(bg=PALETTE["bg"])

        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=6, pady=(6, 0))
        self._mx_resnb = nb

        def _mk_page(title, height):
            """建一页: 标题 + Treeview + 竖向滚动条, 返回 (frame, treeview)。"""
            fr = ttk.Frame(nb, padding=6)
            nb.add(fr, text=title)
            tv = ttk.Treeview(fr, show="headings", height=height)
            sb = ttk.Scrollbar(fr, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            return fr, tv

        _, self.tv_mxL = _mk_page("端口电感矩阵", 14)
        _, self.tv_mxR = _mk_page("端口电阻矩阵", 14)

        # ---- T 型等效页: 原/副边选择 + 计算 + 参数表
        pT = ttk.Frame(nb, padding=6)
        nb.add(pT, text="T 型等效")
        trow = ttk.Frame(pT)
        trow.pack(fill="x")
        ttk.Label(trow, text="原边:").pack(side="left")
        self.cb_mxprim = ttk.Combobox(trow, textvariable=self.mx_tprim,
                                      width=12, state="readonly")
        self.cb_mxprim.pack(side="left", padx=4)
        ttk.Label(trow, text="副边:").pack(side="left", padx=(10, 0))
        self.cb_mxsec = ttk.Combobox(trow, textvariable=self.mx_tsec,
                                     width=12, state="readonly")
        self.cb_mxsec.pack(side="left", padx=4)
        ttk.Button(trow, text="计算 T 型",
                   command=self.do_mx_t).pack(side="left", padx=8)
        ttk.Label(trow, text="原边/副边 = 端口名，匝比按 Np/Ns",
                  style="Muted.TLabel").pack(side="left", padx=8)
        tvT = ttk.Treeview(pT, show="headings", height=12)
        sbT = ttk.Scrollbar(pT, orient="vertical", command=tvT.yview)
        tvT.configure(yscrollcommand=sbT.set)
        tvT.pack(side="left", fill="both", expand=True, pady=(6, 0))
        sbT.pack(side="right", fill="y", pady=(6, 0))
        self.tv_mxT = tvT

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="导出 CSV…",
                   command=self.do_mx_export).pack(side="left")
        ttk.Button(bar, text="关闭", command=win.destroy).pack(side="right")

        self._mx_render_results()     # 之前算过就立刻补上
        return win

    def _mx_render_results(self, auto_open=False):
        """把已算好的端口矩阵 / T 型参数填进结果窗口。

        auto_open=True 时先打开窗口（计算完成后自动弹出）；窗口没打开则
        什么都不做，数据留着等下次打开再渲染。
        """
        if auto_open:
            self._mx_open_result()
            return
        if not self._mx_results_ready():
            return
        if getattr(self, "mx_Lp", None) is None:
            return
        self._mx_fill(self.tv_mxL, self.mx_Lp, self.mx_lu_out.get(),
                      dict(_icc.L_UNITS).get(self.mx_lu_out.get(), 1e-6))
        if getattr(self, "mx_Rp", None) is not None:
            self._mx_fill(self.tv_mxR, self.mx_Rp, self.mx_ru_out.get(),
                          dict(_icc.R_UNITS).get(self.mx_ru_out.get(), 1e-3))
        else:
            self._mx_clear(self.tv_mxR)
        vals = list(self.mx_pnames)
        self.cb_mxprim["values"] = vals
        self.cb_mxsec["values"] = vals
        if vals and self.mx_tprim.get() not in vals:
            self.mx_tprim.set(vals[0])
        if len(vals) >= 2:
            if (self.mx_tsec.get() not in vals
                    or self.mx_tsec.get() == self.mx_tprim.get()):
                self.mx_tsec.set(vals[1])
        elif len(vals) == 1:
            self.mx_tsec.set("")
        self.do_mx_t()

    def _mx_fill(self, tv, M, unit, scale):
        """M×M 端口矩阵填入 Treeview (SI 值按 scale 缩放为显示单位)。"""
        tv.delete(*tv.get_children())
        m = len(self.mx_pnames)
        tv["columns"] = ["p"] + ["c%d" % i for i in range(m)]
        tv.heading("p", text="(%s)" % unit)
        tv.column("p", width=95, anchor="w")
        for j, nm in enumerate(self.mx_pnames):
            tv.heading("c%d" % j, text=nm)
            tv.column("c%d" % j, width=85, anchor="e")
        for i in range(m):
            tv.insert("", "end", values=[self.mx_pnames[i]] +
                      ["%.6g" % (x / scale) for x in M[i]])

    def _mx_clear(self, tv):
        tv.delete(*tv.get_children())
        tv["columns"] = ["p"]
        tv.heading("p", text="(无电阻数据)")
        tv.column("p", width=95, anchor="w")

    def do_mx_t(self):
        """按当前原/副边选择计算两绕组 T 型等效并填表。"""
        if _icc is None or getattr(self, "mx_Lp", None) is None:
            return
        if not self._mx_results_ready():
            return                       # 结果窗口还没打开过
        prim, sec = self.mx_tprim.get(), self.mx_tsec.get()
        if not prim or not sec or prim == sec:
            self.tv_mxT.delete(*self.tv_mxT.get_children())
            return
        try:
            te = _icc.compute_t_equiv(self.mx_Lp, self.mx_pnames, prim, sec)
        except Exception as e:
            self.log("matrix等效: T 型等效失败: %s" % e, "err")
            self.tv_mxT.delete(*self.tv_mxT.get_children())
            return
        sc = dict(_icc.L_UNITS).get(self.mx_lu_out.get(), 1e-6)
        u = self.mx_lu_out.get()
        rows = [
            ("Lpp 原边自感", "%.6g %s" % (te["Lpp"] / sc, u), ""),
            ("Lss 副边自感", "%.6g %s" % (te["Lss"] / sc, u), ""),
            ("M 互感", "%.6g %s" % (te["M"] / sc, u), "负值 = 反极性"),
            ("k 耦合系数", "%.6g" % te["k"], "= |M|/√(Lpp·Lss)"),
            ("n 匝比 Np/Ns", "%.6g" % te["n"], "= √(Lpp/Lss)"),
            ("Lkp 原边漏感", "%.6g %s" % (te["Lkp"] / sc, u), ""),
            ("Lks 副边漏感", "%.6g %s" % (te["Lks"] / sc, u), ""),
            ("Lm 励磁电感", "%.6g %s" % (te["Lm"] / sc, u), "= k·Lpp"),
            ("n1 折算匝比", "%.6g" % te["n1"], "= |M|/Lss"),
            ("Lkp1 折算原边漏感", "%.6g %s" % (te["Lkp1"] / sc, u),
             "副边漏感全折算到原边"),
            ("Lm1 折算励磁电感", "%.6g %s" % (te["Lm1"] / sc, u), ""),
        ]
        tv = self.tv_mxT
        tv["columns"] = ("p", "v", "d")
        for c, w, a in (("p", 128, "w"), ("v", 108, "e"), ("d", 150, "w")):
            tv.heading(c, text={"p": "参数", "v": "数值", "d": "说明"}[c])
            tv.column(c, width=w, anchor=a)
        tv.delete(*tv.get_children())
        for r in rows:
            tv.insert("", "end", values=r)
        self.log("matrix等效: T 型等效 %s/%s — k=%.4f  n=%.4f  Lm=%.4g H"
                 % (prim, sec, te["k"], te["n"], te["Lm"]), "ok")

    def do_mx_export(self):
        """端口矩阵 (L/R) + T 型参数导出 CSV。"""
        if getattr(self, "mx_Lp", None) is None:
            messagebox.showwarning("提示", "请先计算端口矩阵")
            return
        import csv as _csv
        p = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile="port_matrix.csv")
        if not p:
            return
        lsc = dict(_icc.L_UNITS).get(self.mx_lu_out.get(), 1e-6)
        rsc = dict(_icc.R_UNITS).get(self.mx_ru_out.get(), 1e-3)
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = _csv.writer(f)
            w.writerow(["[电感矩阵] 单位: " + self.mx_lu_out.get()]
                       + self.mx_pnames)
            for i, nm in enumerate(self.mx_pnames):
                w.writerow([nm] + ["%.8g" % (x / lsc) for x in self.mx_Lp[i]])
            if self.mx_Rp is not None:
                w.writerow([])
                w.writerow(["[电阻矩阵] 单位: " + self.mx_ru_out.get()]
                           + self.mx_pnames)
                for i, nm in enumerate(self.mx_pnames):
                    w.writerow([nm] + ["%.8g" % (x / rsc)
                                       for x in self.mx_Rp[i]])
        self.log("matrix等效: 已导出 " + p, "ok")

    # ---------------------------------------------------------- 日志/状态
    def log(self, s, tag=""):
        self.txt.insert(tk.END, s + "\n", tag)
        self.txt.see(tk.END)

    def on_state(self, running):
        st = "disabled" if running else "normal"
        self.b_scan.configure(state=st)
        self.b_stop.configure(state="normal" if running else "disabled")
        self.b_ohm.configure(state="disabled" if running else
                             ("normal" if self.sp_ohm.rbox.size() else "disabled"))
        self.b_cur.configure(state="disabled" if running else
                             ("normal" if self.sp_cur.rbox.size() else "disabled"))
        self.b_curbar.configure(state="disabled" if running else
                                ("normal" if self.sp_cur.rbox.size()
                                 else "disabled"))
        self.b_del.configure(state="disabled" if running else
                             ("normal" if self.sp_expr.rbox.size() else "disabled"))
        self.b_delsec.configure(state="disabled" if running else
                                ("normal" if self.sp_sec.rbox.size()
                                 else "disabled"))
        self.b_oldsec.configure(state="disabled" if running else
                                ("normal" if self.sp_sec.rbox.size()
                                 else "disabled"))
        self.b_delrep.configure(state="disabled" if running else
                                ("normal" if self.sp_rep.rbox.size()
                                 else "disabled"))
        _fp_st = ("disabled" if running else
                  ("normal" if self.sp_fp.rbox.size() else "disabled"))
        self.b_delfp.configure(state=_fp_st)
        self.b_scalefp.configure(state=_fp_st)
        self.b_autofp.configure(state=_fp_st)
        self.b_j.configure(state="disabled" if running else
                            ("normal" if self.sp_j.rbox.size() else "disabled"))
        self.b_temp.configure(state="disabled" if running else
                              ("normal" if self.sp_temp.rbox.size() else "disabled"))
        self.b_readtemp.configure(state="disabled" if running else
                                  ("normal" if self.sp_temp.rbox.size() else "disabled"))
        self.b_delwind.configure(state="disabled" if running else
                                 ("normal" if self.sp_wind.rbox.size()
                                  else "disabled"))
        self._wrefresh_state()
        self.v_status.set("执行中…" if running else "就绪")

    def _sync_expr(self):
        if not self.runner.running:
            self.b_del.configure(state="normal" if self.sp_expr.rbox.size()
                                 else "disabled")

    # ---------------------------------- 总览子 tab（剖面 / 场计算器变量）
    def _sub_select(self, idx):
        _p = PALETTE
        for i, (row, ind, lab_i, lab_t, icon) in enumerate(self._sub_rows):
            on = (i == idx)
            bg = _p["accent_soft"] if on else _p["menu_bg"]
            img = tint_icon(icon, _p["accent"] if on else _p["menu_fg"])
            row.configure(bg=bg)
            lab_i.configure(bg=bg)
            if img:
                lab_i.configure(image=img)
                lab_i.image = img          # 防 GC
            lab_t.configure(bg=bg,
                            fg=_p["accent"] if on else _p["menu_fg"],
                            font=(FONT_FAMILY, int(10 * SCALE),
                                  "bold" if on else "normal"))
            ind.configure(bg=_p["accent"] if on else _p["menu_bg"])
        for i, pg in enumerate(self._sub_pages):
            if i == idx:
                pg.pack(fill="both", expand=True)
            else:
                pg.pack_forget()
        self._sub_current = idx

    def _sub_hover(self, idx, on):
        if idx == self._sub_current or not (0 <= idx < len(self._sub_rows)):
            return
        row, ind, lab_i, lab_t, icon = self._sub_rows[idx]
        bg = PALETTE["menu_hover"] if on else PALETTE["menu_bg"]
        row.configure(bg=bg)
        lab_i.configure(bg=bg)
        lab_t.configure(bg=bg)

    def _sync_sec(self):
        if not self.runner.running:
            _st = "normal" if self.sp_sec.rbox.size() else "disabled"
            self.b_delsec.configure(state=_st)
            self.b_oldsec.configure(state=_st)

    def do_delsec(self):
        names = list(self.sp_sec.stack)
        if not names:
            messagebox.showinfo("提示", "先把要删除的片体入栈")
            return
        if not messagebox.askyesno(
                "确认删除片体",
                "将从设计删除以下 %d 个片体：\n\n%s\n\n"
                "设计：%s / %s\n\n"
                "⚠ 只删片体（Sheets / Non-model 剖面），不动 Solids、不动网格；\n"
                "被场图/报表引用的剖面删掉后对应结果取不到数。"
                % (len(names),
                   "\n".join(names[:15]) + ("\n…" if len(names) > 15 else ""),
                   self.state.get("project", "?"),
                   self.state.get("design", "?"))):
            return
        self.sp_sec.clear()
        argv = [self.pyaedt_py.get(), BACKEND, "delsheets", "--port",
                GRPC_PORT, "--objects", _arg_or_file(names, "delsheets")]
        if not self.v_ssave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="delsheets")

    def do_oldsec(self):
        """给栈中片体加 OLD_ 前缀（改名不删除）。"""
        names = list(self.sp_sec.stack)
        if not names:
            messagebox.showinfo("提示", "先把要加前缀的片体入栈")
            return
        todo = [n for n in names if not n.startswith("OLD_")]
        already = [n for n in names if n.startswith("OLD_")]
        if not todo:
            messagebox.showinfo("提示", "选中的片体都已带 OLD_ 前缀")
            return
        if not messagebox.askyesno(
                "确认添加前缀",
                "将把以下 %d 个片体改名为 OLD_ 前缀：\n\n%s\n\n"
                "设计：%s / %s\n\n"
                "只改名、不删除，不动网格、不影响已求解结果；\n"
                "OLD_ 前缀的剖面不再被电流积分视为已有剖面。%s"
                % (len(todo),
                   "\n".join(todo[:15]) +
                   ("\n…" if len(todo) > 15 else ""),
                   self.state.get("project", "?"),
                   self.state.get("design", "?"),
                   ("\n\n（另有 %d 个已带 OLD_ 前缀，将跳过）" % len(already))
                   if already else "")):
            return
        self.sp_sec.clear()
        argv = [self.pyaedt_py.get(), BACKEND, "oldprefix", "--port",
                GRPC_PORT, "--objects", _arg_or_file(todo, "oldprefix")]
        if not self.v_ssave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="oldprefix")

    # ---------------- 求解点层级树（Setup ▸ Freq ▸ 参数（多组）▸ 取值）
    def _var_rebuild_tree(self):
        """按 self.varcols / varunsolved / setups 重建求解点树。

        Setup
        └─ Freq 点（无频率维度时给"（单频点）"占位）
           ├─ 参数 A（多组并列；未求解的带"（未求解）"后缀）
           │  └─ 取值（叶子，可选中作为求解点）
           └─ 参数 B
              └─ 取值
        """
        tv = self.tree_var
        tv.delete(*tv.get_children())
        self.var_nodes = {}
        setups = [str(x) for x in (self.state.get("setups") or [])]
        if not setups:
            if not self.varcols:        # 无 setup 且无取值列 -> 树留空
                self.var_cur = None
                self.v_varst.set("单点解 / 无扫频")
                return
            setups = ["Setup1"]         # 有取值列但拿不到 setup 名时的兜底
        freqs = list(self.varcols.get("Freq") or [])
        # 参数顺序 = 扫描定义的顺序（varcols 插入序），不按字母重排
        params = [k for k in self.varcols if k != "Freq"]
        unsolved = set(self.varunsolved or [])
        # 全部参数首值组合（默认选中的求解点）：每个参数取第一个已求解取值
        first_pins, first_ok = [], True
        for p in params:
            _vals = list(self.varcols.get(p) or [])
            _sol = list(self.varsolved.get(p) or [])
            _pick = None
            for v in _vals:
                if p in unsolved or (_sol and str(v) not in _sol):
                    continue
                _pick = str(v)
                break
            if _pick is None:
                _pick = str(_vals[0]) if _vals else ""
                first_ok = False
            first_pins.append((p, _pick))
        for s in setups:
            sid = tv.insert("", "end", text=s, open=True)
            self.var_nodes[sid] = ("setup", s)
            for f in (freqs or ["（单频点）"]):
                fid = tv.insert(sid, "end", text=f, open=(len(params) <= 1))
                self.var_nodes[fid] = ("freq", (s, f if freqs else ""))
                if params:
                    _lbl = "▣ 全部参数首值：%s" % ", ".join(
                        "%s=%s" % (p, v) for p, v in first_pins)
                    if not first_ok:
                        _lbl += "（未求解）"
                    cid = tv.insert(fid, 0, text=_lbl, open=False)
                    self.var_nodes[cid] = (
                        "combo", (s, f if freqs else "", list(first_pins),
                                  first_ok))
                for p in params:
                    lbl = ("%s（未求解）" % p) if p in unsolved else p
                    pid = tv.insert(fid, "end", text=lbl, open=False)
                    self.var_nodes[pid] = ("param", (s, f if freqs else "", p))
                    _sol = list(self.varsolved.get(p) or [])
                    for v in (self.varcols.get(p) or []):
                        vs = str(v)
                        # 参数整组未求解时只在参数节点标注；否则逐个标注
                        if p not in unsolved and _sol and vs not in _sol:
                            vs_lbl = "%s（未求解）" % vs
                        else:
                            vs_lbl = vs
                        vid = tv.insert(pid, "end", text=vs_lbl)
                        self.var_nodes[vid] = ("value",
                                               (s, f if freqs else "", p,
                                                vs))

    def _var_expand_all(self, open_=True):
        """全部展开 / 全部折叠。"""

        def _walk(iid):
            for c in self.tree_var.get_children(iid):
                self.tree_var.item(c, open=bool(open_))
                _walk(c)
        _walk("")

    def _var_select_default(self):
        """默认选中：**第一个 Freq 选项下的第一个可选项**（freq 取列表第一个）。

        优先级：第一个 Freq 下的「▣ 全部参数首值」组合（可用时）
              -> 该 Freq 下第一个已求解取值
              -> 该 Freq 节点本身
        没有频率维度时退回：第一个组合 -> 第一个已求解取值 -> 第一个叶子。
        建树完成（组件初始化）后立即调用，保证默认值生效并展开可见。
        """
        # 1) 第一个有频率值的 Freq 节点
        first_freq = None
        for iid, (kind, payload) in self.var_nodes.items():
            if kind == "freq" and payload[1]:
                first_freq = iid
                break

        target = None
        if first_freq is not None:
            # 该 Freq 的**全部后代**（含参数下的取值叶子），按树内顺序
            desc = list(self._var_walk(first_freq))
            for c in desc:                      # 组合点优先
                k, pl = self.var_nodes.get(c, (None, None))
                if k == "combo" and pl[3]:
                    target = c
                    break
            if target is None:                  # 其后第一个已求解取值
                for c in desc:
                    k, pl = self.var_nodes.get(c, (None, None))
                    if k != "value":
                        continue
                    _s, _f, _p, _v = pl
                    _sol = list(self.varsolved.get(_p) or [])
                    if _p not in (self.varunsolved or []) and \
                            (not _sol or _v in _sol):
                        target = c
                        break
            if target is None and not any(
                    self.var_nodes.get(c, (None, None))[0] == "value"
                    for c in desc):
                target = first_freq               # 无取值可选 -> 选 Freq 本身

        # 2) 兜底（无频率维度 / 上述都没命中）
        if target is None:
            first_freq2, first_leaf, first_val, first_combo = \
                None, None, None, None
            for iid, (kind, payload) in self.var_nodes.items():
                if kind == "combo" and payload[3] and first_combo is None:
                    first_combo = iid
                if kind == "freq" and payload[1] and first_freq2 is None:
                    first_freq2 = iid
                elif kind == "value":
                    if first_leaf is None:
                        first_leaf = iid
                    if first_val is None:
                        _s, _f, _p, _v = payload
                        _sol = list(self.varsolved.get(_p) or [])
                        if _p not in (self.varunsolved or []) and \
                                (not _sol or _v in _sol):
                            first_val = iid
            target = first_combo or first_val or first_freq2 or first_leaf

        if target:
            self._var_open_path(target)
            self.tree_var.selection_set(target)
            self.tree_var.see(target)
            self._var_on_select()
        else:
            self.var_cur = None
            self.var_pins = []
            self.v_varst.set("单点解 / 无扫频")

    def _var_walk(self, iid):
        """深度优先遍历 iid 的后代（按树内顺序），生成器。"""
        for c in self.tree_var.get_children(iid):
            yield c
            for d in self._var_walk(c):
                yield d

    def _var_open_path(self, iid):
        """展开 iid 的所有祖先节点，保证选中项在树里可见。"""
        p = self.tree_var.parent(iid)
        while p:
            self.tree_var.item(p, open=True)
            p = self.tree_var.parent(p)

    def _var_on_select(self, _e=None):
        """选中节点 -> 更新状态标签与 var_cur。"""
        sel = self.tree_var.selection()
        if not sel:
            self.var_cur = None
            self.var_pins = []
            self.v_varst.set("")
            return
        kind, payload = self.var_nodes.get(sel[0], (None, None))
        if kind == "combo":
            s, f, pins, ok = payload
            if not ok:
                self.var_cur = None
                self.var_pins = []
                self.v_varst.set("⚠ 未求解：%s 的「参数首值组合」"
                                 "尚未求解" % s)
            else:
                self.var_pins = list(pins)
                self.var_cur = (
                    "%s : %s" % (s, "+".join(p for p, _ in pins)),
                    ", ".join("%s=%s" % (p, v) for p, v in pins))
                _extra = " | Freq=%s" % f if f else ""
                self.v_varst.set(
                    "已求解 · %s = %s%s"
                    % (s, ", ".join("%s=%s" % (p, v) for p, v in pins),
                       _extra))
            if getattr(self, "bar_points", None) and hasattr(self, "v_barpt"):
                if self.var_cur:
                    _ok2, _msg2 = self._bar_sync_point_from_overview()
                    self.v_barpt.set("求解点: %s"
                                     % (_msg2 if _ok2 else "未匹配（见缓存）"))
                else:
                    self.v_barpt.set("求解点: -")
            return
        if kind == "value":
            s, f, p, v = payload
            _sol = list(self.varsolved.get(p) or [])
            if p in (self.varunsolved or []) or (_sol and v not in _sol):
                self.var_cur = None
                self.var_pins = []
                self.v_varst.set("⚠ 未求解：%s = %s 只有扫描定义，"
                                 "请先求解该参数扫描" % (p, v))
            else:
                self.var_cur = ("%s : %s" % (s, p), v)
                self.var_pins = [(p, v)]
                extra = " | Freq=%s" % f if f else ""
                self.v_varst.set("已求解 · %s : %s = %s%s"
                                 % (s, p, v, extra))
        elif kind == "freq":
            s, f = payload
            if not f:
                self.var_cur = None
                self.v_varst.set("⚠ 该设计没有频率维度（单频点）")
            else:
                self.var_cur = ("%s : Freq" % s, f)
                self.var_pins = [("Freq", f)]
                self.v_varst.set("已求解 · %s | Freq=%s" % (s, f))
        elif kind == "param":
            s, f, p = payload
            self.var_cur = None
            self.var_pins = []
            self.v_varst.set("已选参数 %s —— 请展开选择具体取值" % p)
        else:
            self.var_cur = None
            self.var_pins = []
            self.v_varst.set("已选 %s —— 请展开选择 Freq / 参数取值" % payload)
        # 损耗柱状图状态标签跟随
        if getattr(self, "bar_points", None) and hasattr(self, "v_barpt"):
            if self.var_cur:
                _ok, _msg = self._bar_sync_point_from_overview()
                self.v_barpt.set("求解点: %s"
                                 % (_msg if _ok else "未匹配（见缓存）"))
            else:
                self.v_barpt.set("求解点: -")

    def _var_apply(self, _e=None):
        """兼容旧调用名：等价于按当前树选中项刷新。"""
        self._var_on_select()

    def _sync_j(self):
        if not self.runner.running:
            self.b_j.configure(state="normal" if self.sp_j.rbox.size()
                               else "disabled")

    def _sync_bar(self):
        if not self.runner.running:
            has = bool(self.sp_bar.rbox.size())
            self.b_bar.configure(state="normal" if has else "disabled")

    def do_barall(self):
        if not messagebox.askyesno(
                "确认 — 生成/刷新总报表",
                "设计：%s / %s\n\n"
                "优先从已有报表 LossBar_All 直读（秒级；只读，"
                "不动解、不动网格）。\n"
                "报表不存在时才完整取数并创建（首次较慢）。\n"
                "【快速模式】Phase 固定为单值（OhmicLoss 是时均量，"
                "不随相位变），不再逐相位点做体积分。\n"
                "之后入栈实体画柱状图直接读 GUI 缓存，零 AEDT 交互。"
                % (self.state.get("project", "?"),
                   self.state.get("design", "?"))):
            return
        argv = [self.pyaedt_py.get(), BACKEND, "barloss-all",
                "--port", GRPC_PORT,
                "--project", self.state.get("project", ""),
                "--design", self.state.get("design", "")]
        if self.var_cur:
            argv += ["--setup", self.var_cur[0].split(" : ")[0]]
        if not self.v_bsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="barall")

    @staticmethod
    def _freq_hz(txt):
        """把 '650kHz' / '1MHz' / '650000Hz' 解析成 Hz；失败返回 None。"""
        m = re.match(r"^\s*([0-9.eE+-]+)\s*([A-Za-z]*)\s*$", str(txt))
        if not m:
            return None
        try:
            v = float(m.group(1))
        except ValueError:
            return None
        scale = {"": 1.0, "hz": 1.0, "khz": 1e3, "mhz": 1e6,
                 "ghz": 1e9}.get(m.group(2).lower())
        return None if scale is None else v * scale

    def _bar_sync_point_from_overview(self):
        """把入栈求解点对齐到总览页当前选择；返回 (ok, msg)。

        总览选择可能是"全部参数首值"组合（多条引脚）——逐个引脚值与缓存求解点
        标签做数值/包含匹配；都不中且缓存只有单点时代入该单点（无歧义）。
        匹配不上返回 False（调用方提示），绝不弹窗让用户重新选。
        """
        pts = self.bar_points or []
        if not pts:
            return False, ("总报表缓存里没有求解点数据——请先点"
                           "【生成/刷新总报表】")
        if not self.var_cur:
            return False, ("总览页还没有选择求解点（单点解或无扫频）；"
                           "缓存里有: %s" % ", ".join(pts[:8]))
        _pins = list(getattr(self, "var_pins", None) or [])
        if _pins:
            vals = [str(v) for _p, v in _pins]
        else:
            vals = [str(self.var_cur[1])]
        for val0 in vals:
            _hit = self._match_pt(pts, val0)
            if _hit is not None:
                i, p = _hit
                self._bar_point_sel = i
                self._bar_point_label = p
                return True, p
        if len(pts) == 1:
            # 缓存只有单点：组合点无法逐值匹配时直接采用该点（无歧义）
            self._bar_point_sel = 0
            self._bar_point_label = pts[0]
            return True, pts[0]
        return False, ("总览页所选求解点 %s 不在总报表缓存里（缓存: %s）"
                       "——请重新【生成/刷新总报表】"
                       % (", ".join(vals), ", ".join(pts[:8])))

    def _match_pt(self, pts, val):
        """在缓存求解点里找与 val 数值/字符串匹配的一项，返回 (索引, 标签)。"""
        val = str(val).replace(" ", "")
        vnum = self._freq_hz(val)
        for i, p in enumerate(pts):
            q = p.replace(" ", "")
            # 1) 数值优先：650kHz / 650000Hz 等不同写法也能匹配
            if vnum is not None:
                pnum = self._freq_hz(q)
                if pnum is not None and abs(pnum - vnum) <= \
                        max(1e-6 * max(abs(pnum), abs(vnum)), 1e-6):
                    return i, p
            # 2) 兜底：字符串包含
            if val and (val in q or q in val):
                return i, p
        return None

    def _bar_push_with_point(self):
        ok, msg = self._bar_sync_point_from_overview()
        if not ok:
            self.log("!! 入栈取消：%s" % msg, "err")
            messagebox.showwarning("求解点不匹配", msg)
            return
        self._bar_point_label = msg
        self.log("损耗柱状图入栈：求解点 = %s（取自总览页选择）" % msg)
        self.v_barpt.set("求解点: %s" % msg)
        self._bar_push_orig()

    def _bar_push_all_with_point(self):
        ok, msg = self._bar_sync_point_from_overview()
        if not ok:
            self.log("!! 全部入栈取消：%s" % msg, "err")
            messagebox.showwarning("求解点不匹配", msg)
            return
        self._bar_point_label = msg
        self.log("损耗柱状图全部入栈：求解点 = %s（取自总览页选择）" % msg)
        self.v_barpt.set("求解点: %s" % msg)
        self._bar_push_all_orig()

    def do_barloss(self):
        objs = self.sp_bar.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        pool = self.bar_pool or {}
        if not pool:
            messagebox.showinfo("提示", "先点【生成/刷新总报表】读取全部 "
                                        "OhmicLoss_* 数据")
            return
        if (self._bar_proj and
                self._bar_proj != self.state.get("project", "")) \
                or (self._bar_des and
                    self._bar_des != self.state.get("design", "")):
            messagebox.showinfo(
                "提示", "总报表缓存属于设计 %s / %s，与当前扫描不一致，"
                        "请重新【生成/刷新总报表】"
                        % (self._bar_proj, self._bar_des))
            return

        # 求解点：入栈时已明确选择；未选（旧缓存/直接出图）则此时强制选择
        use_series = bool(self.bar_points) and bool(self.bar_series)
        idx = self._bar_point_sel
        if use_series:
            # 求解点以总览页选择为准（不弹窗）
            ok, msg = self._bar_sync_point_from_overview()
            if not ok:
                self.log("!! 出图取消：%s" % msg, "err")
                messagebox.showwarning("求解点不匹配", msg)
                return
            idx = self._bar_point_sel
            self.v_barpt.set("求解点: %s" % msg)
            pt = self.bar_points[idx]
            good, miss = [], []
            for o in objs:
                seq = self.bar_series.get(o) or []
                v = seq[idx] if idx < len(seq) else None
                if v is None:
                    miss.append(o)
                else:
                    good.append((o, v))
            if miss:
                messagebox.showwarning(
                    "所选求解点无数据",
                    "求解点 %s 下以下实体没有数据（已从图中剔除）：\n%s"
                    % (pt, ", ".join(miss[:12]) +
                       ("…" if len(miss) > 12 else "")))
            if not good:
                messagebox.showinfo(
                    "提示", "求解点 %s 下没有任何所选实体的数据" % pt)
                return
            objs = [o for o, _ in good]
            vals = [v for _, v in good]
            self._bar_point_label = pt
        else:
            miss = [o for o in objs if o not in pool]
            if miss:
                messagebox.showwarning(
                    "缓存缺少实体",
                    "以下 %d 个实体不在总报表缓存中：\n%s\n\n"
                    "可能刚创建了新表达式——请点【生成/刷新总报表】。"
                    % (len(miss), ", ".join(miss[:12]) +
                       ("…" if len(miss) > 12 else "")))
                return
            vals = [pool[o] for o in objs]
            self._bar_point_label = None

        total = sum(vals)
        self.bar_data = (objs, vals, total, self._bar_report,
                         self._bar_proj, self._bar_des)
        self._open_bar_window()
        self.log("已从总报表缓存出图：%d 个实体，求解点 %s，Σ = %.6g W"
                 "（无 AEDT 交互）"
                 % (len(objs), self._bar_point_label or self._bar_sweep,
                    total), "ok")

    def _parse_lossbarall_from_log(self):
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@LOSSBARALL@@"):
                line = ln[len("@@LOSSBARALL@@"):]
        if not line:
            self.log("（日志中未找到 @@LOSSBARALL@@ 数据行）")
            return
        try:
            d = json.loads(line)
        except Exception as e:
            self.log("!! 损耗 JSON 解析失败: %s" % e, "err")
            return
        pool = d.get("pool") or {}
        self.bar_pool = {str(k): float(v) for k, v in pool.items()}
        self._bar_report = str(d.get("report", ""))
        self._bar_proj = str(d.get("project", ""))
        self._bar_des = str(d.get("design", ""))
        self._bar_sweep = str(d.get("sweep", "?"))
        self._bar_freq = d.get("freq")
        self.bar_points = [str(x) for x in (d.get("points") or [])]
        self.bar_series = {str(k): list(v)
                           for k, v in (d.get("series") or {}).items()}
        self._bar_point_sel = None
        self._bar_point_label = None
        if self.bar_points and self.var_cur:
            _ok, _msg = self._bar_sync_point_from_overview()
            if hasattr(self, "v_barpt"):
                self.v_barpt.set("求解点: %s"
                                 % (_msg if _ok else "未匹配（见缓存）"))
        xf = ""
        if self._bar_sweep == "Freq" and self._bar_freq is not None:
            xf = " | Freq=%g" % self._bar_freq
        _npt = (" | 求解点 %d 个" % len(self.bar_points))
        self.v_barinfo.set("总报表 %s | 缓存 %d 个表达式 | X=%s%s%s"
                           % (self._bar_report or "-", len(self.bar_pool),
                              self._bar_sweep, xf, _npt))
        self.log("总报表缓存已就绪：%d 个 OhmicLoss_* 表达式——"
                 "入栈实体后点【从缓存生成柱状图】，零 AEDT 交互"
                 % len(self.bar_pool), "ok")

    def _edit_bar_labels(self, win, cur, orig, on_apply):
        """柱标签编辑对话框：每行一个标签，与柱子从左到右一一对应。"""
        dlg = tk.Toplevel(win)
        dlg.title("编辑柱标签")
        dlg.geometry("420x560")
        dlg.transient(win)
        dlg.configure(bg="#F5F7FA")
        top = ttk.Frame(dlg)
        top.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(top, text="每行一个标签，按柱子从左到右顺序（共 %d 行，"
                            "空行也占一行）" % len(cur),
                  style="Muted.TLabel").pack(side="left")
        tx = tk.Text(dlg, wrap="none", bg="#FFFFFF", fg="#1F2937",
                     relief="flat")
        tx.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        for _s in cur:
            tx.insert(tk.END, _s + "\n")
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=10, pady=(0, 10))

        def _apply():
            lines = tx.get("1.0", "end").split("\n")
            while lines and lines[-1] == "":
                lines.pop()      # Tk Text 末尾自带隐式换行，可能不止一个
            if len(lines) != len(cur):
                messagebox.showinfo(
                    "行数不符",
                    "需要 %d 行（与柱子数一致），当前 %d 行。\n"
                    "每行一个标签，空行也占一行。"
                    % (len(cur), len(lines)))
                return
            on_apply([s.strip() for s in lines])
            dlg.destroy()

        def _reset():
            tx.delete("1.0", "end")
            for _s in orig:
                tx.insert(tk.END, _s + "\n")

        ttk.Button(btns, text="恢复原名", command=_reset).pack(side="left")
        ttk.Button(btns, text="取消",
                   command=dlg.destroy).pack(side="right", padx=(0, 6))
        ttk.Button(btns, text="应用", command=_apply,
                   style="Accent.TButton").pack(side="right")
        dlg.grab_set()

    def _open_bar_window(self):
        if not self.bar_data:
            messagebox.showinfo(
                "提示", "先入栈实体并点【读取损耗并生成柱状图】")
            return
        old = self._barwin
        if old is not None and old.winfo_exists():
            old.deiconify()
            old.lift()
            return
        objs, vals, total, rep, proj, dsn = self.bar_data
        n = len(objs)
        barlabels = list(objs)
        xinfo = ""
        if self._bar_sweep == "Freq" and self._bar_freq is not None:
            xinfo = " | Freq = %g" % self._bar_freq
        pt_lab = getattr(self, "_bar_point_label", None)

        def_title = ("栈内总损耗 Σ = %.6g W（%d 个实体）%s"
                     % (total, n, xinfo))
        saved = dict(self.cfg.get("barloss_style") or {})
        win = tk.Toplevel(self.root)
        self._barwin = win
        win.title("损耗柱状图 — %s / %s" % (proj, dsn))
        win.geometry("1280x900")
        win.minsize(640, 480)
        win.resizable(True, True)
        win.configure(bg="#F5F7FA")
        top = ttk.Frame(win)
        top.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(top, text="Σ 合计 = %.6g W（%d 个实体）| 报表 %s | X=%s%s"
                  % (total, n, rep or "-", self._bar_sweep, xinfo),
                  style="Muted.TLabel").pack(side="left")
        ttk.Button(top, text="复制图表",
                   command=self._bar_copy).pack(side="right", padx=4)
        ttk.Button(top, text="保存…",
                   command=self._bar_save).pack(side="right")

        # 求解点状态：出图时用户所选的点；窗口内可切换即时重绘
        pt_state = {"idx": 0}
        if pt_lab and pt_lab in (self.bar_points or []):
            pt_state["idx"] = self.bar_points.index(pt_lab)

        def _vals_now():
            if not pt_lab or not self.bar_series:
                return list(vals)
            idx = pt_state["idx"]
            out = []
            for o in objs:
                seq = self.bar_series.get(o) or []
                v = seq[idx] if idx < len(seq) else None
                out.append(v if v is not None else 0.0)
            return out

        # ---- 样式编辑：标题/轴标签/范围/柱色/数值标签，即时重绘并持久化
        state = {"fig": None, "cv": None}

        def redraw():
            f, c = state["fig"], state["cv"]
            if f is None or c is None:
                return
            f.clf()
            ax = f.add_subplot(111)
            paint_bar_ax(ax, barlabels, _vals_now(), panel.get())
            f.tight_layout()
            c.draw()

        def on_style():
            st = panel.get()
            if (st.get("title") or "").strip() == def_title:
                st["title"] = ""   # 标题没改过 -> 不冻结，跟随数据动态生成
            self.cfg["barloss_style"] = st
            save_cfg(self.cfg)           # 静默持久化，重开窗口仍生效
            redraw()

        panel = BarStylePanel(win, title=saved.get("title") or def_title,
                              xlabel=saved.get("xlabel", ""),
                              ylabel=saved.get("ylabel", "OhmicLoss (W)"),
                              color=saved.get("color", "#2563EB"),
                              show_labels=saved.get("labels", n <= 20),
                              font=saved.get("font", ""),
                              fsize=saved.get("fsize", 9),
                              on_change=on_style)
        panel.pack(fill="x", padx=10, pady=(0, 2))

        # 求解点切换（缓存含多个求解点时显示）
        if pt_lab and len(self.bar_points) > 1:
            prow = ttk.Frame(win)
            prow.pack(fill="x", padx=10, pady=(0, 2))
            ttk.Label(prow, text="求解点:").pack(side="left")
            cbp = ttk.Combobox(prow, state="readonly",
                               values=self.bar_points, width=20)
            cbp.set(pt_lab)
            cbp.pack(side="left", padx=(2, 8))

            def _on_pt(_e=None):
                pt_state["idx"] = self.bar_points.index(cbp.get())
                self._bar_point_sel = pt_state["idx"]
                self._bar_point_label = cbp.get()
                redraw()

            cbp.bind("<<ComboboxSelected>>", _on_pt)
            ttk.Label(prow, text="（切换后柱状图即时重绘）",
                      style="Muted.TLabel").pack(side="left")

        self._bar_fig = None
        try:
            import matplotlib
            matplotlib.use("TkAgg")
            setup_mpl_cjk()      # 中文字体：否则标题/标签是方框
            from matplotlib.backends.backend_tkagg import (
                FigureCanvasTkAgg)
            from matplotlib.figure import Figure
            fig = Figure(figsize=(9.4, 5.0), dpi=100)
            fig.patch.set_facecolor("#F5F7FA")
            cv = FigureCanvasTkAgg(fig, master=win)
            cv.get_tk_widget().pack(fill="both", expand=True,
                                    padx=10, pady=(4, 10))
            state["fig"] = fig
            state["cv"] = cv
            self._bar_fig = fig
            redraw()
        except ImportError:
            cv = tk.Canvas(win, bg="#FFFFFF", highlightthickness=0)
            cv.pack(fill="both", expand=True, padx=10, pady=(4, 10))
            self._bar_draw_canvas(cv, objs, vals)
            # 拉伸窗口时按新尺寸重绘 (_bar_draw_canvas 自带 delete("all"), 不会叠加)
            cv.bind("<Configure>",
                    lambda e: self._bar_draw_canvas(cv, objs, vals))
            ttk.Label(win, text="（未安装 matplotlib：降级 Canvas 显示，"
                                "复制/保存为文本数据）",
                      style="Muted.TLabel").pack(pady=(0, 8))

    def _bar_copy(self):
        if not self.bar_data:
            messagebox.showinfo("提示", "没有数据")
            return
        fig = self._bar_fig
        if fig is not None:
            import subprocess
            import tempfile
            p = os.path.join(tempfile.gettempdir(), "aedt_bar_clip.png")
            try:
                fig.savefig(p, dpi=150, bbox_inches="tight")
            except Exception as e:
                self.log("!! 图片导出失败: %s" % str(e)[:90], "err")
                return
            ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                  "Add-Type -AssemblyName System.Drawing;"
                  "[System.Windows.Forms.Clipboard]::SetImage("
                  "[System.Drawing.Image]::FromFile('%s'))" % p)
            try:
                subprocess.run(
                    ["powershell", "-STA", "-NoProfile", "-Command", ps],
                    check=True, timeout=20, creationflags=0x08000000)
                self.log("图表已复制到剪贴板（可直接粘贴）", "ok")
                return
            except Exception as e:
                self.log("图片复制失败（%s），改为复制文本数据"
                         % str(e)[:80])
        objs, vals, total, rep, proj, dsn = self.bar_data
        lines = ["entity\tOhmicLoss(W)"]
        lines += ["%s\t%.6g" % (o, v) for o, v in zip(objs, vals)]
        lines.append("SUM\t%.6g" % total)
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(lines))
        self.log("已复制文本数据到剪贴板", "ok")

    def _bar_save(self):
        if not self.bar_data:
            messagebox.showinfo("提示", "没有数据")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            filetypes=[("PNG", "*.png"), ("PDF", "*.pdf"),
                       ("SVG", "*.svg"), ("CSV 数据", "*.csv")])
        if not path:
            return
        fig = self._bar_fig
        if fig is not None and not path.lower().endswith(".csv"):
            try:
                fig.savefig(path, dpi=200, bbox_inches="tight")
                self.log("已保存：%s" % path, "ok")
                return
            except Exception as e:
                messagebox.showerror("保存失败", str(e))
                return
        objs, vals, total, rep, proj, dsn = self.bar_data
        try:
            import csv as _csv
            with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                w = _csv.writer(fh)
                w.writerow(["entity", "OhmicLoss(W)"])
                for o, v in zip(objs, vals):
                    w.writerow([o, v])
                w.writerow(["SUM", total])
            self.log("已保存：%s" % path, "ok")
        except Exception as e:
            messagebox.showerror("保存失败", str(e))

    def _bar_draw_canvas(self, cv, objs, vals):
        cv.delete("all")
        w = max(cv.winfo_width(), 600)
        h = max(cv.winfo_height(), 380)
        n = len(objs)
        ml, mr, mt, mb = 64, 16, 40, 34
        pw = w - ml - mr
        ph = h - mt - mb
        vmax = max(vals) if vals else 0.0
        top = vmax * 1.18 if vmax > 0 else 1.0
        for i in range(5):
            frac = i / 4.0
            y = mt + ph - ph * frac
            cv.create_line(ml, y, w - mr, y, fill="#E1E7EF")
            cv.create_text(ml - 6, y, anchor="e", fill="#6B7280",
                           font=("Microsoft YaHei", 8),
                           text="%g" % (top * frac))
        slot = pw / float(n) if n else pw
        bw = min(slot * 0.62, 56.0)
        hide = n > 20
        for i, (o, v) in enumerate(zip(objs, vals)):
            x0 = ml + slot * i + (slot - bw) / 2.0
            bh = ph * (v / top) if top > 0 else 0
            y0 = mt + ph - bh
            cv.create_rectangle(x0, y0, x0 + bw, mt + ph,
                                fill="#2563EB", outline="")
            if hide:
                cv.create_text(x0 + bw / 2.0, y0 - 8, angle=90,
                               anchor="w", fill="#6B7280",
                               font=("Microsoft YaHei", 7),
                               text="%.4g" % v)
            else:
                cv.create_text(x0 + bw / 2.0, y0 - 6, anchor="s",
                               fill="#6B7280",
                               font=("Microsoft YaHei", 8),
                               text="%.4g" % v)
                cv.create_text(x0 + bw / 2.0, mt + ph + 6, anchor="n",
                               fill="#1F2937",
                               font=("Microsoft YaHei", 8),
                               text=o)
        cv.create_line(ml, mt + ph, w - mr, mt + ph, fill="#E1E7EF")

    def _do_mpush(self):
        if not self.matchbox.size():
            messagebox.showinfo("提示", "先【筛选匹配实体】")
            return
        tgt = self.cb_mtarget.get()
        sp = {"温度赋值": self.sp_temp, "Ohmic Loss 积分": self.sp_ohm,
              "电流积分": self.sp_cur, "电流密度场图": self.sp_j,
              "损耗柱状图": self.sp_bar}.get(tgt)
        if sp is None:
            return
        have = set(sp.stack)
        added = 0
        for i in range(self.matchbox.size()):
            name = self.matchbox.get(i).split()[0]
            if name not in have:
                sp.rbox.insert(tk.END, name)
                have.add(name)
                added += 1
        sp._refresh()
        self.log("匹配结果入栈：共 %d 个 → 「%s」（新增 %d，已在栈中跳过 %d）"
                 % (self.matchbox.size(), tgt, added,
                    self.matchbox.size() - added), "ok")

    def _sync_temp(self):
        if not self.runner.running:
            has = bool(self.sp_temp.rbox.size())
            self.b_temp.configure(state="normal" if has else "disabled")
            self.b_readtemp.configure(state="normal" if has
                                      else "disabled")

    def _fill_temps(self, d):
        """扫描后填入全部 copper 的当前温度（来源：工程文件温度表）。"""
        temps = d.get("temps") or {}
        cu = d.get("copper", [])
        self.tempbox.delete(0, tk.END)
        for o in cu:
            self.tempbox.insert(tk.END, "%-28s %s"
                                % (o, self._fmt_temp(temps.get(o))))
        n_set = sum(1 for o in cu if temps.get(o))
        self.v_tempinfo.set("扫描读取 %d 个 copper，%d 个已赋温"
                            % (len(cu), n_set))

    def do_readtemp(self):
        objs = self.sp_temp.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        argv = [self.pyaedt_py.get(), BACKEND, "temp", "--port", GRPC_PORT,
                "--objects", _arg_or_file(objs, "readtemp"), "--read-only"]
        self.runner.start(argv, tag="readtemp")

    @staticmethod
    def _fmt_temp(v):
        if not v:
            return "（未设置）"
        s = str(v).strip()
        low = s.lower()
        try:
            if low.endswith("cel"):
                return "%g °C" % float(s[:-3])
            if low.endswith("kel"):
                return "%g °C" % (float(s[:-3]) - 273.15)
        except Exception:
            pass
        return s

    def _parse_temps_from_log(self):
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@TEMPS@@"):
                line = ln[len("@@TEMPS@@"):]
        if not line:
            self.log("（日志中未找到 @@TEMPS@@ 数据行）")
            return
        try:
            d = json.loads(line)
        except Exception as e:
            self.log("!! 温度 JSON 解析失败: %s" % e, "err")
            return
        self.tempbox.delete(0, tk.END)
        for o in self.sp_temp.stack:
            self.tempbox.insert(tk.END, "%-28s %s"
                                % (o, self._fmt_temp(d.get(o))))
        self.v_tempinfo.set("已更新 %d 个实体（来源：工程文件温度表）"
                            % self.tempbox.size())

    def do_jplot(self):
        objs = self.sp_j.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        types = []
        if self.v_jmag.get():
            types.append("Mag")
        if self.v_jvec.get():
            types.append("Vector")
        if not types:
            messagebox.showinfo("提示", "至少勾一种 J 类型（Mag / Vector）")
            return
        phase = self.v_jphase.get().strip() or "90deg"
        surf = self.v_jsurface.get()
        use_scale = self.v_jscale.get()
        smin_s = smax_s = slvl_s = ""
        scale_desc = "Auto（默认）"
        if use_scale:
            try:
                _smin = float(self.v_jsmin.get().strip() or "0")
                _smax = float(self.v_jsmax.get().strip())
                _slvl = max(2, int(self.v_jslvl.get().strip() or "10"))
            except Exception:
                messagebox.showerror(
                    "错误", "Scale 参数无效（Min=%r, Max=%r, 色阶=%r）"
                    % (self.v_jsmin.get(), self.v_jsmax.get(), self.v_jslvl.get()))
                return
            if _smax <= _smin:
                messagebox.showerror("错误", "Scale 上限必须大于下限（Min=%g, Max=%g）" % (_smin, _smax))
                return
            smin_s, smax_s, slvl_s = ("%g" % _smin), ("%g" % _smax), str(_slvl)
            scale_desc = "Use Limits：%g ~ %g A/m²（色阶 %d）" % (_smin, _smax, _slvl)
        if not messagebox.askyesno(
                "确认 — 电流密度场图",
                "设计：%s / %s\n实体：%d 个\nJ 类型：%s\n相位：%s\n"
                "场图类型：%s\n色标 Scale：%s\n\n"
                "将在每个实体上建 J 场图（同名旧场图会被删除重建）。\n"
                "不改几何、不动网格、不影响结果。"
                % (self.state.get("project", "?"), self.state.get("design", "?"),
                   len(objs), " + ".join(types), phase,
                   "纯表面（surface only）" if surf else "体绘制",
                   scale_desc)):
            return
        argv = [self.pyaedt_py.get(), BACKEND, "jplot", "--port", GRPC_PORT,
                "--objects", _arg_or_file(objs, "jplot"),
                "--types", ",".join(types),
                "--phase", phase]
        if surf:
            argv.append("--surface-only")
        if use_scale:
            argv += ["--scale-min", smin_s, "--scale-max", smax_s,
                     "--scale-levels", slvl_s]
        if not self.v_jsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="jplot")

    def do_temp(self):
        objs = self.sp_temp.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        try:
            tv = float(self.v_temp.get().strip())
        except Exception:
            messagebox.showerror("错误", "温度不是数字: %r" % self.v_temp.get())
            return
        dep = self.v_tdep.get()
        fb = self.v_tfb.get()
        if not messagebox.askyesno(
                "确认 — 温度赋值",
                "设计：%s / %s\n实体：%d 个\n温度：%g °C\n"
                "包含温度依赖：%s    热反馈：%s\n\n"
                "底层命令 = Maxwell Fields → Set Object Temperature。\n"
                "不改几何、不动网格；但属求解设置修改：\n"
                "⚠ 已有解会被标记失效，重新求解后温度才体现在结果里。\n"
                "材料需带温度系数（thermal modifier）温度才影响损耗。"
                % (self.state.get("project", "?"), self.state.get("design", "?"),
                   len(objs), tv, "开" if dep else "关", "开" if fb else "关")):
            return
        argv = [self.pyaedt_py.get(), BACKEND, "temp", "--port", GRPC_PORT,
                "--objects", _arg_or_file(objs, "temp"), "--temp", "%g" % tv,
                "--dep", "1" if dep else "0",
                "--feedback", "1" if fb else "0"]
        if not self.v_tsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="temp")

    # ============================== Winding 管理
    def _wtype_changed(self):
        """Type 变化：current/voltage 显示值输入框并改标签；external 隐藏。"""
        t = self.v_wtype.get()
        if t == "current":
            self.lab_wval.configure(text="电流值:")
            self.lab_wval.pack(side="left")
            self.e_wval.pack(side="left", padx=(3, 16))
        elif t == "voltage":
            self.lab_wval.configure(text="电压值:")
            self.lab_wval.pack(side="left")
            self.e_wval.pack(side="left", padx=(3, 16))
        else:                                   # external -> 隐藏值输入框
            self.lab_wval.pack_forget()
            self.e_wval.pack_forget()
        self._wpreview()
        self._wrefresh_state()

    def _wspec_list(self, strict=True):
        """校验表单并生成 [(名字, Type, 值, 并联数)]；strict 时报错弹框。"""
        def bad(msg):
            if strict:
                messagebox.showerror("输入有误", msg)
            return None
        ns = self.v_wnum.get().strip()
        if not ns.isdigit() or int(ns) < 1:
            return bad("数量必须为正整数：%r" % ns)
        n = int(ns)
        pre = self.v_wprefix.get().strip()
        if not pre:
            return bad("前缀不能为空")
        ps = self.v_wpar.get().strip()
        if not ps.isdigit() or int(ps) < 1:
            return bad("并联数必须为正整数：%r" % ps)
        par = int(ps)
        t = self.v_wtype.get()
        val = self.v_wval.get().strip()
        if t in ("current", "voltage"):
            if not val:
                return bad("Type=%s 时必须填%s值" % (
                    t, "电流" if t == "current" else "电压"))
            num, unit = _parse_amount(val)
            if num is None:
                return bad("数值不是合法数字：%r" % val)
            # 缺单位按 A / V 补
            if not unit:
                val = "%g%s" % (num, "A" if t == "current" else "V")
        else:
            val = ""
        names = ["%s%d" % (pre, i + 1) for i in range(n)] if n > 1 else [pre]
        return [(nm, t.capitalize() if t != "external" else "External",
                 val, str(par)) for nm in names]

    def _wpreview(self):
        specs = self._wspec_list(strict=False)
        if not specs:
            self.v_wprev.set("（待填）")
        else:
            names = [s[0] for s in specs]
            shown = ", ".join(names[:6]) + ("…" if len(names) > 6 else "")
            self.v_wprev.set("%d 个：%s  [Type=%s 值=%s 并联=%s]"
                             % (len(specs), shown, specs[0][1],
                                specs[0][2] or "-", specs[0][3]))

    def _wrefresh_state(self):
        """创建按钮：表单合法才启用；删除按钮：栈非空才启用。"""
        if self.runner.running:
            return
        ok = self._wspec_list(strict=False) is not None
        self.b_mkwind.configure(state="normal" if ok else "disabled")

    def do_mkwindings(self):
        specs = self._wspec_list(strict=True)
        if not specs:
            return
        names = [s[0] for s in specs]
        exist = set(self.state.get("windings", []) or [])
        dup = [n for n in names if n in exist]
        lines = ["设计：%s / %s" % (self.state.get("project", "?"),
                                   self.state.get("design", "?")),
                 "数量：%d 个" % len(specs),
                 "名称：%s" % (", ".join(names[:10])
                             + ("…" if len(names) > 10 else "")),
                 "Type：%s    值：%s    并联数：%s"
                 % (specs[0][1], specs[0][2] or "-", specs[0][3])]
        if dup:
            lines.append("\n注意：%d 个已存在将被跳过：%s"
                         % (len(dup), ", ".join(dup[:6])))
        lines.append("\n底层命令 = oModule.AssignWindingGroup。")
        lines.append("只创建 Winding Group，不绑定 Coil Terminal")
        lines.append("（稍后在 AEDT 里手动绑实体）。")
        lines.append("⚠ Winding 变更会使已有求解结果失效（预期行为）。")
        if not messagebox.askyesno("确认 — 批量创建 Winding",
                                   "\n".join(lines)):
            return
        spec_list = ["%s:%s:%s:%s" % s for s in specs]
        argv = [self.pyaedt_py.get(), BACKEND, "mkwindings",
                "--port", GRPC_PORT, "--specs",
                _arg_or_file(spec_list, "mkwindings", sep=";")]
        if not self.v_wsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="mkwindings")

    def _sync_wind(self):
        if not self.runner.running:
            self.b_delwind.configure(
                state="normal" if self.sp_wind.rbox.size() else "disabled")

    def do_delwindings(self):
        todo = self.sp_wind.stack
        if not todo:
            messagebox.showinfo("提示", "先把 Winding 入栈")
            return
        if not messagebox.askyesno(
                "确认 — 删除 Winding",
                "设计：%s / %s\n将删除 %d 个 Winding：\n%s\n\n"
                "底层命令 = oModule.DeleteBoundaries。\n"
                "⚠ 删除会使已有求解结果失效（预期行为）。"
                % (self.state.get("project", "?"), self.state.get("design", "?"),
                   len(todo), ", ".join(todo[:12])
                   + ("…" if len(todo) > 12 else ""))):
            return
        argv = [self.pyaedt_py.get(), BACKEND, "delwindings",
                "--port", GRPC_PORT, "--names", _arg_or_file(todo, "delwindings")]
        if not self.v_wdsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="delwindings")

    def _sync_ohm(self):
        if not self.runner.running:
            self.b_ohm.configure(state="normal" if self.sp_ohm.rbox.size()
                                 else "disabled")

    def _sync_cur(self):
        if not self.runner.running:
            _st = "normal" if self.sp_cur.rbox.size() else "disabled"
            self.b_cur.configure(state=_st)
            self.b_curbar.configure(state=_st)
        objs = self.sp_cur.stack
        if objs and not self.v_report.get().startswith("I_sec"):
            self.v_report.set(self._auto_name(objs))

    # --------------------------------------------------- 删除场计算器变量
    def do_dropvars(self):
        names = [e.split("=")[0].strip() for e in self.sp_expr.stack]
        if not names:
            messagebox.showinfo("提示", "先把要删除的变量入栈")
            return
        if not messagebox.askyesno(
                "确认删除命名表达式",
                "将删除以下 %d 个场计算器变量：\n\n%s\n\n"
                "设计：%s / %s\n\n"
                "只删表达式本身，不动几何、不动网格、不删剖面物体。\n"
                "⚠ 若某变量正被报表引用，该报表会取不到数。"
                % (len(names),
                   "\n".join(names[:15]) + ("\n…" if len(names) > 15 else ""),
                   self.state.get("project", "?"), self.state.get("design", "?"))):
            return
        self.sp_expr.clear()
        argv = [self.pyaedt_py.get(), BACKEND, "dropvars", "--port", GRPC_PORT,
                "--names", _arg_or_file(names, "dropvars")]
        if not self.v_dsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="dropvars")

    def _sync_rep(self):
        if not self.runner.running:
            self.b_delrep.configure(
                state="normal" if self.sp_rep.rbox.size() else "disabled")

    def _sync_fp(self):
        if not self.runner.running:
            _st = "normal" if self.sp_fp.rbox.size() else "disabled"
            self.b_delfp.configure(state=_st)
            self.b_scalefp.configure(state=_st)
            self.b_autofp.configure(state=_st)

    def do_delreports(self):
        """删除入栈的报表（ReportSetup.DeleteReports）。"""
        names = list(self.sp_rep.stack)
        if not names:
            messagebox.showinfo("提示", "先把要删除的报表入栈")
            return
        if not messagebox.askyesno(
                "确认删除报表",
                "将删除以下 %d 个报表：\n\n%s\n\n设计：%s / %s\n\n"
                "只删报表本身，不动几何、网格与已求解结果。"
                % (len(names),
                   "\n".join(names[:15]) + ("\n…" if len(names) > 15 else ""),
                   self.state.get("project", "?"),
                   self.state.get("design", "?"))):
            return
        self.sp_rep.clear()
        argv = [self.pyaedt_py.get(), BACKEND, "delreports", "--port",
                GRPC_PORT, "--names", _arg_or_file(names, "delreports")]
        if not self.v_rpsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="delreports")

    def do_delfplots(self):
        """删除入栈的场图（FieldsReporter.DeleteFieldPlot）。"""
        names = list(self.sp_fp.stack)
        if not names:
            messagebox.showinfo("提示", "先把要删除的场图入栈")
            return
        if not messagebox.askyesno(
                "确认删除场图",
                "将删除以下 %d 个场图：\n\n%s\n\n设计：%s / %s\n\n"
                "只删场图本身，不动几何、网格与已求解结果。"
                % (len(names),
                   "\n".join(names[:15]) + ("\n…" if len(names) > 15 else ""),
                   self.state.get("project", "?"),
                   self.state.get("design", "?"))):
            return
        self.sp_fp.clear()
        argv = [self.pyaedt_py.get(), BACKEND, "delfplots", "--port",
                GRPC_PORT, "--names", _arg_or_file(names, "delfplots")]
        if not self.v_fpsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="delfplots")

    def do_fplotscale(self, mode="limits"):
        """批量修改入栈场图的 Scale（Use Limits 或 Auto，不清空栈方便反复微调）。"""
        names = list(self.sp_fp.stack)
        if not names:
            messagebox.showinfo("提示", "先把要改 Scale 的场图入栈")
            return
        argv = [self.pyaedt_py.get(), BACKEND, "fplotscale", "--port",
                GRPC_PORT, "--names", _arg_or_file(names, "fplotscale"),
                "--mode", mode]
        if mode == "limits":
            try:
                _smin = float(self.v_fpsmin.get().strip() or "0")
                _smax = float(self.v_fpsmax.get().strip())
                _slvl = max(2, int(self.v_fpslvl.get().strip() or "10"))
            except Exception:
                messagebox.showerror(
                    "错误", "Scale 参数无效（Min=%r, Max=%r, 色阶=%r）"
                    % (self.v_fpsmin.get(), self.v_fpsmax.get(),
                       self.v_fpslvl.get()))
                return
            if _smax <= _smin:
                messagebox.showerror(
                    "错误", "Scale 上限必须大于下限（Min=%g, Max=%g）"
                    % (_smin, _smax))
                return
            argv += ["--min", "%g" % _smin, "--max", "%g" % _smax,
                     "--levels", str(_slvl)]
            desc = "Use Limits：%g ~ %g（色阶 %d，保留原单位）" % (_smin, _smax, _slvl)
        else:
            try:
                _slvl = max(2, int(self.v_fpslvl.get().strip() or "10"))
            except Exception:
                _slvl = 10
            argv += ["--levels", str(_slvl)]
            desc = "恢复 Auto 自动量程（色阶 %d）" % _slvl
        if not messagebox.askyesno(
                "确认 — 批量修改场图 Scale",
                "将把以下 %d 个场图的 Scale 设为：\n%s\n\n%s\n\n设计：%s / %s\n\n"
                "只改色标显示范围，不动几何、网格与已求解结果。"
                % (len(names), desc,
                   "\n".join(names[:15]) + ("\n…" if len(names) > 15 else ""),
                   self.state.get("project", "?"),
                   self.state.get("design", "?"))):
            return
        if not self.v_fpsave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="fplotscale")

    @staticmethod
    def _auto_name(objs):
        nums = [o.split("_")[-1] for o in objs]
        if len(nums) <= 4:
            return "I_sec_%s_vs_Phase" % "_".join(nums)
        return "I_sec_%s_etc%d_vs_Phase" % (nums[0], len(nums))

    # ------------------------------------------------------------ 扫描
    def _apply_pools(self, d=None):
        """按体积排序设置重建 OhmicLoss / 电流积分两个候选池。"""
        d = d if d is not None else self.state
        if not d:
            return
        copper = list(d.get("copper", []))
        g = d.get("groups", {})
        allobjs = sorted(set(copper) |
                         set(k for k, v in g.items() if v == "Solids"))
        vols = d.get("volumes") or {}
        mode = self.v_sort.get()
        if vols and (mode.startswith("升") or mode.startswith("降")):
            rev = mode.startswith("降")
            withv = [c for c in copper if isinstance(vols.get(c), (int, float))]
            nov = [c for c in copper if not isinstance(vols.get(c), (int, float))]
            cu = sorted(withv, key=lambda n: float(vols[n]), reverse=rev) + nov
            rest = [o for o in allobjs if o not in set(copper)]
            self.sp_ohm.set_pool(cu, cu + rest)
            self.sp_cur.set_pool(cu, cu + rest)
            self.sp_j.set_pool(cu, cu + rest)
            self.sp_temp.set_pool(cu, cu + rest)
            self.sp_bar.set_pool(cu, cu + rest)
            self._log_ranking(cu, vols, rev)
        else:
            self.sp_ohm.set_pool(copper, allobjs)
            self.sp_cur.set_pool(copper, allobjs)
            self.sp_j.set_pool(copper, allobjs)
            self.sp_temp.set_pool(copper, allobjs)
            self.sp_bar.set_pool(copper, allobjs)

    def _log_ranking(self, cu, vols, rev):
        self.log("copper 体积排序（%s，共 %d 个，模型单位³）:"
                 % ("大→小" if rev else "小→大", len(cu)))
        for i, n in enumerate(cu, 1):
            v = vols.get(n)
            self.log("  %3d. %-30s %s" % (i, n, "%.6g" % v
                                          if isinstance(v, (int, float)) else "?"))

    def _on_sort_changed(self):
        self._apply_pools()
        self._refresh_vol_tab()

    def _filter_ref_list(self, text):
        q = (text or "").strip().lower()
        if not q:
            return list(self._ref_all)
        pref = [n for n in self._ref_all if n.lower().startswith(q)]
        sub = [n for n in self._ref_all
               if q in n.lower() and not n.lower().startswith(q)]
        return pref + sub

    def _on_ref_key(self, event=None):
        if event is not None and event.keysym in (
                "Up", "Down", "Left", "Right", "Return", "Tab", "Escape",
                "Shift_L", "Shift_R", "Control_L", "Control_R",
                "Alt_L", "Alt_R", "Home", "End", "Prior", "Next"):
            return
        self._ref_picked = False
        q = self.cb_ref.get().strip()
        filt = self._filter_ref_list(q)
        self.cb_ref["values"] = filt
        if not self._ref_all or not q:
            self.v_refhint.set("")
        else:
            self.v_refhint.set("%d/%d" % (len(filt), len(self._ref_all)))

    def _on_ref_post(self):
        if self._ref_picked:
            self.cb_ref["values"] = self._ref_all
        else:
            self.cb_ref["values"] = self._filter_ref_list(self.cb_ref.get())

    def _on_ref_pick(self, _e=None):
        self._ref_picked = True
        self.cb_ref["values"] = self._ref_all
        self.v_refhint.set("")

    def _refresh_vol_tab(self):
        d = self.state or {}
        vols = d.get("volumes") or {}
        self.volbox.delete(0, tk.END)
        if not vols:
            self.v_volinfo.set("未扫描 —— 先点【扫描当前设计】读取体积/坐标")
            self._ref_all = []
            self._ref_picked = False
            self.cb_ref["values"] = ()
            self.v_refhint.set("")
            return
        items = sorted(((n, float(v)) for n, v in vols.items()
                        if isinstance(v, (int, float))), key=lambda t: t[1])
        rev = self.v_sort.get().startswith("降")
        if rev:
            items.reverse()
        for i, (n, v) in enumerate(items, 1):
            self.volbox.insert(tk.END, "%4d.  %-30s %14.6g" % (i, n, v))
        self.v_volinfo.set("共 %d 个 copper 实体（%s，模型单位³）"
                           % (len(items), "大→小" if rev else "小→大"))
        names = [n for n, _ in items]
        self._ref_all = names
        self._ref_picked = False
        self.cb_ref["values"] = names
        self.v_refhint.set("")
        if self.cb_ref.get() not in names:
            self.cb_ref.set("")

    def _do_match(self):
        d = self.state or {}
        vols = d.get("volumes") or {}
        cents = d.get("centers") or {}
        ref = self.cb_ref.get().strip()
        if not vols:
            messagebox.showinfo("提示", "先【扫描当前设计】获取体积/坐标数据")
            return
        if ref not in vols:
            # 不区分大小写精确匹配，其次唯一子串匹配
            q = ref.lower()
            low_map = {n.lower(): n for n in vols}
            if q and q in low_map:
                ref = low_map[q]
                self.cb_ref.set(ref)
                self._on_ref_pick()
            else:
                cands = self._filter_ref_list(ref) if q else []
                if len(cands) == 1 and cands[0] in vols:
                    ref = cands[0]
                    self.cb_ref.set(ref)
                    self._on_ref_pick()
                elif len(cands) > 1:
                    messagebox.showinfo(
                        "提示",
                        "参考实体 \"%s\" 匹配到 %d 个候选（如 %s），请在下拉框里点选"
                        % (ref, len(cands), ", ".join(cands[:5])))
                    return
                else:
                    messagebox.showinfo("提示", "参考实体 \"%s\" 不在 copper 体积表里" % ref)
                    return
        use_vol = self.v_matchvol.get()
        use_xy = self.v_matchxy.get()
        if not use_vol and not use_xy:
            messagebox.showinfo("提示", "至少勾一个匹配条件（按体积 / 按 X-Y 坐标）")
            return
        tol_vol = None
        if use_vol:
            try:
                tol_vol = abs(float(self.v_tol.get()))
            except Exception:
                messagebox.showerror("错误", "体积容差不是数字: %r" % self.v_tol.get())
                return
        tol_xy = None
        if use_xy:
            try:
                tol_xy = abs(float(self.v_tol_xy.get()))
            except Exception:
                messagebox.showerror("错误", "X/Y 坐标容差不是数字: %r" % self.v_tol_xy.get())
                return
        v0 = float(vols[ref]) if use_vol else None
        if use_xy and ref not in cents:
            messagebox.showinfo("提示", "参考实体没有中心坐标数据，请重新扫描")
            return
        c0 = cents.get(ref) if use_xy else None
        rows = []
        for n, v in vols.items():
            if not isinstance(v, (int, float)):
                continue
            score = 0.0
            dv = dx = dy = None
            if use_vol:
                dv = (float(v) - v0) / v0 * 100.0 if v0 else float("inf")
                if abs(dv) > tol_vol:
                    continue
                score += abs(dv)
            if use_xy:
                c = cents.get(n)
                dx = self._coord_dev(c[0], c0[0]) if c else None
                dy = self._coord_dev(c[1], c0[1]) if c else None
                if dx is None or dy is None or abs(dx) > tol_xy \
                        or abs(dy) > tol_xy:
                    continue
                score += abs(dx) + abs(dy)
            rows.append((score, n, float(v), dv, dx, dy))
        mode = self.cb_msort.get()
        rev = self.cb_mdir.get() == "逆序"
        if mode == "Z 坐标":
            if not any(c and len(c) >= 3 for c in cents.values()):
                messagebox.showinfo(
                    "提示", "当前扫描数据没有 Z 坐标（旧版本扫描），请重新扫描")
                return
            rows.sort(key=lambda r: (cents.get(r[1]) or (0, 0, 0))[2]
                      if cents.get(r[1]) else float("-inf"),
                      reverse=rev)
        elif mode == "体积":
            rows.sort(key=lambda r: r[2], reverse=rev)
        else:
            rows.sort(reverse=rev)  # 偏差：正序=匹配优先（默认），逆序=偏差大优先
        self.matchbox.delete(0, tk.END)
        for _, n, v, dv, dx, dy in rows:
            zc = cents.get(n)
            ztxt = ""
            if mode == "Z 坐标" and zc and len(zc) >= 3:
                ztxt = "  z=%12.6g" % zc[2]
            if use_vol and use_xy:
                self.matchbox.insert(tk.END,
                    "%-26s %12.6g  ΔV%+7.2f%%  Δx%+7.2f%%  Δy%+7.2f%%%s"
                    % (n, v, dv, dx, dy, ztxt))
            elif use_vol:
                self.matchbox.insert(tk.END,
                    "%-26s %12.6g  ΔV%+7.2f%%%s" % (n, v, dv, ztxt))
            else:
                self.matchbox.insert(tk.END,
                    "%-26s %12.6g  Δx%+7.2f%%  Δy%+7.2f%%%s"
                    % (n, v, dx, dy, ztxt))
        cond_parts = []
        if use_vol:
            cond_parts.append("体积±%.4g%%" % tol_vol)
        if use_xy:
            cond_parts.append("X/Y±%.4g%%" % tol_xy)
        cond = " + ".join(cond_parts)
        ord_txt = mode + ("·逆序" if rev else "·正序")
        self.v_matchinfo.set("匹配 %d / %d 个（参考 %s，%s，%s）"
                             % (len(rows), len(vols), ref, cond, ord_txt))
        self.log("体积匹配：参考 %s（%s，%s）→ %d 个"
                 % (ref, cond, ord_txt, len(rows)), "ok")

    def _do_zfilter(self):
        d = self.state or {}
        cents = d.get("centers") or {}
        if not cents:
            messagebox.showinfo("提示", "先【扫描当前设计】获取中心坐标")
            return
        sample = next(iter(cents.values()), None)
        if not sample or len(sample) < 3:
            messagebox.showinfo(
                "提示", "当前扫描数据没有 Z 坐标（旧版本扫描），请重新扫描")
            return
        zlo = zhi = None
        try:
            s1 = self.v_zlo.get().strip()
            s2 = self.v_zhi.get().strip()
            if s1:
                zlo = float(s1)
            if s2:
                zhi = float(s2)
        except Exception:
            messagebox.showerror("错误", "阈值不是数字")
            return
        if zlo is None and zhi is None:
            messagebox.showinfo("提示", "至少填一个阈值（z ≥ 或 z ≤，留空=该边不限）")
            return
        novia = self.v_znovia.get()
        rows = []
        n_via = 0
        for n, c in cents.items():
            if len(c) < 3:
                continue
            if novia and "via" in n.lower():
                n_via += 1
                continue
            z = float(c[2])
            if zlo is not None and z < zlo:
                continue
            if zhi is not None and z > zhi:
                continue
            rows.append((n, z))
        rows.sort(key=lambda t: (t[1], t[0]))
        self.zbox.delete(0, tk.END)
        for n, z in rows:
            self.zbox.insert(tk.END, "%-26s z=%+10.4g" % (n, z))
        cond = ("z ≥ %g" % zlo if zlo is not None else "z ≥ -∞") \
            + " 且 " + ("z ≤ %g" % zhi if zhi is not None else "z ≤ +∞")
        if novia and n_via:
            cond += "，已排除 via ×%d" % n_via
        self.v_zinfo.set("筛选出 %d / %d 个（%s）"
                         % (len(rows), len(cents), cond))
        self.log("Z 坐标筛选：%s → %d 个（bbox 中心 z，模型单位）"
                 % (cond, len(rows)), "ok")

    def _do_zpush(self):
        if not self.zbox.size():
            messagebox.showinfo("提示", "先筛选出实体")
            return
        tgt = self.cb_ztarget.get()
        sp = {"温度赋值": self.sp_temp, "Ohmic Loss 积分": self.sp_ohm,
              "电流积分": self.sp_cur, "电流密度场图": self.sp_j,
              "损耗柱状图": self.sp_bar}.get(tgt)
        if sp is None:
            return
        have = set(sp.stack)
        added = 0
        for i in range(self.zbox.size()):
            name = self.zbox.get(i).split()[0]
            if name not in have:
                sp.rbox.insert(tk.END, name)
                have.add(name)
                added += 1
        sp._refresh()
        self.log("Z 筛选结果入栈：共 %d 个 → 「%s」（新增 %d，已在栈中跳过 %d）"
                 % (self.zbox.size(), tgt, added,
                    self.zbox.size() - added), "ok")

    @staticmethod
    def _coord_dev(c, c0):
        """坐标相对偏差 %（基准=坐标数值本身，2026-09-03 用户指定）。"""
        if c is None or c0 is None:
            return None
        if abs(c0) > 1e-12:
            return (c - c0) / abs(c0) * 100.0
        return 0.0 if abs(c - c0) <= 1e-12 else None

    def _browse_py(self):
        p = filedialog.askopenfilename(
            title="选择带 PyAEDT 的 python.exe",
            filetypes=[("Python 解释器", "python.exe"), ("所有文件", "*.*")])
        if p:
            self.pyaedt_py.set(p)

    def _save_cfg(self):
        self.cfg["python"] = self.pyaedt_py.get()
        if save_cfg(self.cfg):
            self.log("设置已保存：%s" % self.pyaedt_py.get(), "ok")
            messagebox.showinfo("已保存", "解释器路径已写入\n%s" % CONFIG_FILE)
        else:
            messagebox.showerror("保存失败", "无法写入\n%s" % CONFIG_FILE)

    def do_scan(self):
        self.v_status.set("扫描中…")
        self.runner.start([self.pyaedt_py.get(), BACKEND, "scan", "--port", GRPC_PORT],
                          tag="scan")

    def on_done(self, tag, code):
        if tag in ("flow3list", "flowsgnd", "flowfind", "flowsection",
                   "flowct", "priall"):
            self._flow3_after(tag, code)
            return
        if tag in ("flowlist", "flowcopy", "flowclean", "flowxfer",
                   "flowrot", "flowalign"):
            self._flow2_after(tag, code)
            return
        if tag == "matflow":
            self.b_matflow.configure(
                state="normal" if self.flow.get("src_design")
                else "disabled")
            if code == 0:
                self._parse_matflow()
            else:
                self.v_matflow.set("执行失败（返回码 %s），详见日志" % code)
            return
        if tag == "projlist":
            self.b_projlist.configure(state="normal")
            if code == 0:
                self._parse_projlist()
            else:
                self.v_flow1.set("读取失败（返回码 %s），详见日志" % code)
            return
        if tag == "scan" and code == 0:
            self.apply_scan()
            if self._curbar_pending:
                self._curbar_pending = False
                self.root.after(300, self._curbar_decide)
        elif tag in ("ohmic", "current", "dropvars", "delsheets", "oldprefix",
                     "delreports", "delfplots", "jplot") and code == 0:
            self.log("（自动刷新扫描结果）")
            self.root.after(300, self.do_scan)
        elif tag in ("temp", "readtemp") and code == 0:
            self._parse_temps_from_log()
            if tag == "temp":
                self.sp_temp.clear()
                self.log("温度赋值完成，温度赋值栈已清空", "ok")
                self.log("（自动刷新扫描结果）")
                self.root.after(300, self.do_scan)
        elif tag in ("mkwindings", "delwindings"):
            if code == 0:
                self.sp_wind.clear()
                self.log("（自动刷新扫描结果）")
                self.root.after(300, self.do_scan)
        elif tag == "barall" and code == 0:
            self._parse_lossbarall_from_log()
        elif tag == "curbar" and code == 0:
            self._parse_curbar_from_log()
        elif tag == "curbarsec" and code == 0:
            self.root.after(200, self._curbar_after_sections)

    # ------------------------------------------------- ① 绕组设计选择
    def do_projlist(self):
        """读取当前 AEDT 里打开的所有工程与设计。"""
        self.b_projlist.configure(state="disabled")
        self.b_flow_ok.configure(state="disabled")
        self._flow_pick = None
        self.v_flow1.set("正在读取打开的工程…")
        self.runner.start([self.pyaedt_py.get(), BACKEND, "projlist",
                           "--port", GRPC_PORT], "projlist")

    def _projlist_json(self):
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@JSON@@"):
                line = ln[len("@@JSON@@"):]
        if not line:
            return None
        try:
            return json.loads(line)
        except Exception as e:
            self.log("!! 工程列表解析失败: %s" % e, "err")
            return None

    def _parse_projlist(self):
        d = self._projlist_json()
        if d is None:
            self.v_flow1.set("读取完成，但没有取到工程列表（见日志）")
            return
        projs = d.get("projects") or []
        self.tv_flow.delete(*self.tv_flow.get_children())
        n_des = 0
        for p in projs:
            pname = p.get("name", "?")
            des = p.get("designs") or []
            node = self.tv_flow.insert(
                "", "end", text="▸ " + pname, open=True,
                values=("%d 个设计" % len(des), "工程"))
            for x in des:
                self.tv_flow.insert(
                    node, "end", text="    " + x.get("name", "?"),
                    values=(x.get("soltype") or "-",
                            x.get("designtype") or "-"))
                n_des += 1
        self.v_flow1.set("读到 %d 个工程 / %d 个设计。请在树里点某个「设计」"
                         "（不要点工程行）。" % (len(projs), n_des))
        self.log("读到 %d 个工程 / %d 个设计" % (len(projs), n_des), "ok")

    def _flow_on_pick(self, _evt=None):
        sel = self.tv_flow.selection()
        if not sel:
            return
        item = sel[0]
        parent = self.tv_flow.parent(item)
        if not parent:
            self.v_flow1.set("选的是「工程」行 —— 请展开后点里面的某个设计。")
            self.b_flow_ok.configure(state="disabled")
            self._flow_pick = None
            return
        proj = self.tv_flow.item(parent, "text").replace("▸ ", "").strip()
        des = self.tv_flow.item(item, "text").strip()
        vals = self.tv_flow.item(item, "values") or ("", "")
        self._flow_pick = (proj, des)
        self.v_flow1.set("已选：工程 %s  /  设计 %s    （%s，%s）"
                         % (proj, des, vals[0] if vals else "-",
                            vals[1] if len(vals) > 1 else "-"))
        self.b_flow_ok.configure(state="normal")

    def _flow_confirm(self):
        if not self._flow_pick:
            return
        proj, des = self._flow_pick
        self.flow["src_project"] = proj
        self.flow["src_design"] = des
        self.b_matflow.configure(state="normal")
        self.v_matflow.set("已就绪：点右侧按钮对 %s / %s 执行材质往返"
                           % (proj, des))
        self.v_flow1.set("✔ 已确定绕组设计：%s / %s" % (proj, des))
        self.log("✔ 绕组设计已确定：%s / %s" % (proj, des), "ok")

    def do_matflow(self):
        """对已确定的绕组设计执行 copper -> air -> copper。"""
        proj = self.flow.get("src_project")
        des = self.flow.get("src_design")
        if not proj or not des:
            self.v_matflow.set("请先在①里选定并「确定」一个绕组设计。")
            return
        self.b_matflow.configure(state="disabled")
        self.v_matflow.set("正在对 %s / %s 执行材质往返…" % (proj, des))
        argv = [self.pyaedt_py.get(), BACKEND, "matflow",
                "--port", GRPC_PORT, "--project", proj, "--design", des]
        if self.v_matsave.get():
            argv.append("--save")
        self.runner.start(argv, "matflow")

    def _parse_matflow(self):
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@JSON@@"):
                line = ln[len("@@JSON@@"):]
        if not line:
            self.v_matflow.set("执行结束，但没有取到结果（见日志）")
            return
        try:
            d = json.loads(line)
        except Exception as e:
            self.log("!! 材质往返结果解析失败: %s" % e, "err")
            return
        n = d.get("n", 0)
        if d.get("ok"):
            self.v_matflow.set(
                "✔ 完成：%d 个 copper 实体已 air -> copper"
                "（air %.1fs / copper %.1fs）%s"
                % (n, d.get("t_air", 0), d.get("t_copper", 0),
                   "，已保存" if d.get("saved") else "，未保存"))
            self.log("✔ 材质往返完成：%d 个对象" % n, "ok")
        else:
            self.v_matflow.set("✗ 未通过校验：%s" % d.get("msg", "数量不符"))
            self.log("✗ 材质往返未通过", "err")

    # ------------------------------------------------- ② 目标设计 / 对齐
    def _flow2_step(self, parent, num, title, btn_text, cmd):
        """建一行步骤：序号 + 说明 + 按钮 + 状态。"""
        row = ttk.Frame(parent)
        row.pack(fill="x", padx=8, pady=(3, 0))
        ttk.Label(row, text=num, width=3,
                  font=(FONT_FAMILY, int(10 * SCALE), "bold")).pack(side="left")
        ttk.Label(row, text=title,
                  font=(FONT_FAMILY, int(9.5 * SCALE))).pack(side="left")
        b = ttk.Button(row, text=btn_text, command=cmd, state="disabled")
        b.pack(side="right")
        v = tk.StringVar(value="")
        ttk.Label(parent, textvariable=v, style="Muted.TLabel",
                  wraplength=int(820 * SCALE)).pack(anchor="w",
                                                    padx=(int(30 * SCALE), 8))
        return b, v

    def _widen_combo(self, cb, chars=68):
        """放宽 ttk.Combobox 的下拉弹层宽度。

        Tk 的弹层宽度默认跟控件宽度绑定，长设计名会被截断；
        直接改内部 listbox（popdown.f.l）的 -width 即可，不影响控件本身宽度。
        """
        def _do():
            try:
                pop = cb.tk.call("ttk::combobox::PopdownWindow", cb._w)
                cb.tk.call("%s.f.l" % pop, "configure", "-width", int(chars))
            except Exception:
                pass

        _do()
        try:
            self.root.after(300, _do)      # 窗口映射后再修一次，保险
        except Exception:
            pass

    def _flow2_split(self, s):
        s = (s or "").strip()
        if " / " not in s:
            return None, None
        p, d = s.split(" / ", 1)
        return p.strip(), d.strip()

    def _flow2_fill_combos(self, projs):
        """扫描后填充两个下拉框，并尽量预填已知状态。"""
        vals = []
        for p in projs:
            for x in (p.get("designs") or []):
                vals.append("%s / %s" % (p.get("name"), x.get("name")))
        self.cb_f2src["values"] = vals
        self.cb_f2tgt["values"] = vals
        sp, sd = self.flow.get("src_project"), self.flow.get("src_design")
        if sp and sd:
            self.v_f2src.set("%s / %s" % (sp, sd))
        tp, td = self.flow.get("tgt_project"), self.flow.get("tgt_design")
        if tp and td:
            self.v_f2tgt.set("%s / %s" % (tp, td))
        self._flow2_sync()

    def _flow2_on_combo(self, _e=None):
        sp, sd = self._flow2_split(self.v_f2src.get())
        if sp:
            self.flow["src_project"], self.flow["src_design"] = sp, sd
        tp, td = self._flow2_split(self.v_f2tgt.get())
        if tp:
            self.flow["tgt_project"], self.flow["tgt_design"] = tp, td
        self._flow2_sync()

    def _flow2_sync(self):
        """按当前状态刷新按钮可用性，并把缺什么写进状态行。"""
        has_src = bool(self.flow.get("src_design"))
        has_tgt = bool(self.flow.get("tgt_design"))
        cleaned = bool(self.flow.get("cleaned"))
        tgt_s = ("%s / %s" % (self.flow.get("tgt_project"),
                              self.flow.get("tgt_design"))) if has_tgt else "-"
        if cleaned and not has_src:
            self.b_f2xfer.configure(state="disabled")
            self.v_f2xfer.set("请先在上面「绕组设计（源）」里选一个设计")
        elif cleaned and has_src and has_tgt:
            self.b_f2xfer.configure(state="normal")
            if not self.v_f2xfer.get().startswith("✔"):
                self.v_f2xfer.set("就绪：从 %s / %s 复制 copper 到 %s"
                                  % (self.flow.get("src_project"),
                                     self.flow.get("src_design"), tgt_s))
        elif not cleaned:
            self.b_f2xfer.configure(state="disabled")
            if not self.v_f2xfer.get().startswith("✔"):
                self.v_f2xfer.set("请先完成④⑤（复制目标设计并清理）")
        self.b_f2rot.configure(
            state="normal" if self.flow.get("rotated_done") else
            ("normal" if self.v_f2xfer.get().startswith("✔") else "disabled"))
        self.b_f2core.configure(state="normal" if has_tgt else "disabled")

    def _last_json(self):
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@JSON@@"):
                line = ln[len("@@JSON@@"):]
        if not line:
            return None
        try:
            return json.loads(line)
        except Exception as e:
            self.log("!! 结果解析失败: %s" % e, "err")
            return None

    def do_flowlist(self):
        self.b_flowlist.configure(state="disabled")
        self.runner.start([self.pyaedt_py.get(), BACKEND, "projlist",
                           "--port", GRPC_PORT], "flowlist")

    def _flow2_parse_list(self):
        d = self._last_json()
        self.b_flowlist.configure(state="normal")
        if d is None:
            self.v_flow2.set("没取到设计列表（见日志）")
            return
        projs = d.get("projects") or []
        self.tv_flow2.delete(*self.tv_flow2.get_children())
        n = 0
        for p in projs:
            pname = p.get("name", "?")
            des = p.get("designs") or []
            node = self.tv_flow2.insert("", "end", text="▸ " + pname,
                                        open=True,
                                        values=("%d 个设计" % len(des),
                                                "工程"))
            for x in des:
                self.tv_flow2.insert(node, "end",
                                     text="    " + x.get("name", "?"),
                                     values=(x.get("soltype") or "-",
                                             x.get("designtype") or "-"))
                n += 1
        self._flow2_fill_combos(projs)
        self.v_flow2.set("读到 %d 个工程 / %d 个设计 —— 请点选一个「设计」"
                         % (len(projs), n))
        self.log("读到 %d 个工程 / %d 个设计" % (len(projs), n), "ok")

    def _flow2_on_pick(self, _e=None):
        sel = self.tv_flow2.selection()
        if not sel:
            return
        item = sel[0]
        parent = self.tv_flow2.parent(item)
        if not parent:
            self.v_flow2.set("选的是工程行 —— 请展开后点里面的设计")
            self.b_f2copy.configure(state="disabled")
            self._flow2_pick = None
            return
        proj = self.tv_flow2.item(parent, "text").replace("▸ ", "").strip()
        des = self.tv_flow2.item(item, "text").strip()
        self._flow2_pick = (proj, des)
        self.v_flow2.set("目标设计：%s / %s" % (proj, des))
        self.b_f2copy.configure(state="normal")

    def _flow2_run(self, args, tag):
        self.runner.start([self.pyaedt_py.get(), BACKEND] + args
                          + ["--port", GRPC_PORT], tag)

    def do_flow2_copy(self):
        if not self._flow2_pick:
            return
        proj, des = self._flow2_pick
        self.b_f2copy.configure(state="disabled")
        self.v_f2copy.set("正在复制 %s / %s …" % (proj, des))
        self._flow2_run(["flowcopy", "--project", proj, "--design", des,
                         "--save"], "flowcopy")

    def do_flow2_clean(self):
        t = self.flow.get("tgt_design")
        if not t:
            self.v_f2clean.set("先完成④复制设计")
            return
        self.b_f2clean.configure(state="disabled")
        self.v_f2clean.set("正在读取 AEDT 选中并清理…")
        self._flow2_run(["flowclean", "--project", self.flow["tgt_project"],
                         "--design", t, "--keep", "@sel"], "flowclean")

    def do_flow2_xfer(self):
        self._flow2_on_combo()
        p, d = self.flow.get("src_project"), self.flow.get("src_design")
        t = self.flow.get("tgt_design")
        if not (p and d and t):
            self.v_f2xfer.set("请先选好「绕组设计（源）」和「目标设计」")
            return
        self.b_f2xfer.configure(state="disabled")
        self.v_f2xfer.set("正在复制绕组 copper（约 40 s）…")
        self._flow2_run(["flowxfer", "--src-project", p, "--src-design", d,
                         "--project", self.flow["tgt_project"],
                         "--design", t], "flowxfer")

    def do_flow2_rot(self):
        t = self.flow.get("tgt_design")
        if not t:
            return
        self.b_f2rot.configure(state="disabled")
        self.v_f2rot.set("正在绕 Z 轴旋转 -90° …")
        self._flow2_run(["flowrot", "--project", self.flow["tgt_project"],
                         "--design", t,
                         "--keep", self.flow.get("keep_via", ""),
                         "--angle=-90deg"], "flowrot")

    def do_flow2_align(self):
        t = self.flow.get("tgt_design")
        k = self.flow.get("keep_via")
        if not (t and k):
            self.v_f2align.set("缺少目标定位孔信息")
            return
        self.b_f2align.configure(state="disabled")
        self.v_f2align.set("正在对齐…")
        self._flow2_run(["flowalign", "--project", self.flow["tgt_project"],
                         "--design", t, "--keep", k, "--via", "@sel"],
                        "flowalign")

    def do_flow2_corealign(self):
        self._flow2_on_combo()
        p = self.flow.get("tgt_project")
        t = self.flow.get("tgt_design")
        if not (p and t):
            self.v_f2core.set("请先在上面选择「目标设计（复制件）」")
            return
        k = self.flow.get("keep_via") or "auto"
        self.b_f2core.configure(state="disabled")
        self.v_f2core.set("正在识别各组定位孔与磁芯并对齐…")
        self._flow2_run(["flowcorealign", "--project", p,
                         "--design", t, "--keep", k],
                        "flowcorealign")

    def _flow2_after(self, tag, code):
        """各步完成后的处理：更新状态并放开下一步。"""
        d = self._last_json() if code == 0 else None
        if tag == "flowlist":
            self._flow2_parse_list()
        elif tag == "flowcopy":
            self.b_f2copy.configure(state="normal")
            if d and d.get("ok"):
                self.flow["tgt_project"] = d.get("project")
                self.flow["tgt_design"] = d.get("design")
                self.v_f2tgt.set("%s / %s" % (d.get("project"),
                                              d.get("design")))
                self.v_f2copy.set("✔ 已复制为 %s（%.1f s）"
                                  % (d.get("design"), d.get("t", 0)))
                self.b_f2clean.configure(state="normal")
            else:
                self.v_f2copy.set("✗ 复制失败（见日志）")
        elif tag == "flowclean":
            self.b_f2clean.configure(state="normal")
            if d and d.get("ok"):
                self.flow["keep_via"] = d.get("kept")
                self.flow["cleaned"] = True
                self.v_f2clean.set("✔ 已保留 %s，删除 %d 个 copper"
                                   % (d.get("kept"), d.get("n_deleted", 0)))
                self._flow2_sync()
            else:
                self.v_f2clean.set("✗ %s" % ((d or {}).get("msg", "失败")))
        elif tag == "flowxfer":
            self.b_f2xfer.configure(state="normal")
            if d and d.get("ok"):
                self.v_f2xfer.set("✔ 复制 %d 个 copper（现有 %d 个）"
                                  % (d.get("n_src"), d.get("n_copper")))
                self.b_f2rot.configure(state="normal")
            else:
                self.v_f2xfer.set("✗ 复制失败（见日志）")
        elif tag == "flowrot":
            self.b_f2rot.configure(state="normal")
            if d and d.get("ok"):
                self.v_f2rot.set("✔ 已旋转 %s（%d 个，%.1f s）"
                                 % (d.get("angle"), d.get("n"), d.get("t", 0)))
                self.b_f2align.configure(state="normal")
            else:
                self.v_f2rot.set("✗ 旋转失败")
        elif tag == "flowalign":
            self.b_f2align.configure(state="normal")
            if d and d.get("ok"):
                if d.get("via"):
                    self.flow["align_via"] = d.get("via")
                self.v_f2align.set(
                    "✔ 已对齐：平移 %d 个对象，Δ=(%+.3f, %+.3f, %+.3f)，"
                    "偏差 %.6f mm"
                    % (d.get("n"), d["d"][0], d["d"][1], d["d"][2],
                       d.get("err", 0)))
                self.b_f2core.configure(state="normal")
                self.log("✔ 第 1 组绕组已对齐，可执行⑨对齐其余磁芯", "ok")
            else:
                self.v_f2align.set("✗ 对齐失败（偏差 %s）"
                                   % (d or {}).get("err", "?"))
        elif tag == "flowcorealign":
            self.b_f2core.configure(state="normal")
            if d and d.get("ok"):
                nm = d.get("n_moved", 0)
                ng = d.get("n_groups", 0)
                ns = d.get("n_solids", 0)
                if nm == 0:
                    self.v_f2core.set(
                        "✔ 全部 %d 组磁芯已对齐（无需移动，%.1f s）"
                        % (ng, d.get("t", 0)))
                else:
                    self.v_f2core.set(
                        "✔ 已对齐其余 %d/%d 组磁芯（移动 %d 个实体，最大偏差 %.6f mm，%.1f s）"
                        % (nm, ng, ns, d.get("max_err", 0), d.get("t", 0)))
                self.log("✔ 全流程完成", "ok")
            else:
                self.v_f2core.set("✗ %s" % ((d or {}).get("msg", "磁芯对齐失败（见日志）")))
        return True

    # ------------------------------------------------- ③ 副边激励
    def _flow3_step(self, parent, num, title, buttons):
        """一行步骤：序号 + 说明 + 若干按钮 + 状态行。"""
        row = ttk.Frame(parent)
        row.pack(fill="x", padx=8, pady=(6, 0))
        ttk.Label(row, text=num, width=3,
                  font=(FONT_FAMILY, int(10 * SCALE), "bold")).pack(side="left")
        ttk.Label(row, text=title, font=(FONT_FAMILY, int(9.5 * SCALE)),
                  wraplength=int(700 * SCALE),
                  justify="left").pack(side="left")
        made = []
        for txt, cmd in reversed(buttons):
            b = ttk.Button(row, text=txt, command=cmd, state="disabled")
            b.pack(side="right", padx=2)
            made.insert(0, b)
        v = tk.StringVar(value="")
        ttk.Label(parent, textvariable=v, style="Muted.TLabel",
                  wraplength=int(820 * SCALE)).pack(anchor="w",
                                                    padx=(int(30 * SCALE), 8))
        return (made[0] if len(made) == 1 else made), v

    def _flow3_target(self):
        s = (self.v_f3tgt.get() or "").strip()
        if " / " not in s:
            return None, None
        p, d = s.split(" / ", 1)
        return p.strip(), d.strip()

    def _flow3_on_combo(self, _e=None):
        p, d = self._flow3_target()
        self._flow3_sync()

    def _flow3_sync(self):
        p, d = self._flow3_target()
        has = bool(p and d)
        self.b_f3sgnd.configure(state="normal" if has else "disabled")
        try:
            if isinstance(self.b_f3pri, list):
                for b in self.b_f3pri:
                    b.configure(state="normal" if has else "disabled")
            else:
                self.b_f3pri.configure(
                    state="normal" if has else "disabled")
        except Exception:
            pass
        if has:
            self.v_f3info.set("目标设计：%s / %s" % (p, d))
        else:
            self.v_f3info.set("先确定目标设计（可沿用②页，也可自己读列表）")

    def do_flow3_inherit(self):
        p, d = self.flow.get("tgt_project"), self.flow.get("tgt_design")
        if not (p and d):
            self.v_f3info.set("②页还没有目标设计 —— 请点【读取设计列表】自己选")
            return
        want = "%s / %s" % (p, d)
        vals = list(self.cb_f3tgt["values"])
        if want not in vals:
            vals.append(want)
            self.cb_f3tgt["values"] = vals
        self.v_f3tgt.set(want)
        self._flow3_sync()

    def do_flow3_list(self):
        self.runner.start([self.pyaedt_py.get(), BACKEND, "projlist",
                           "--port", GRPC_PORT], "flow3list")

    def _flow3_parse_list(self):
        d = self._last_json()
        if d is None:
            self.v_f3info.set("没取到设计列表（见日志）")
            return
        vals = []
        for p in (d.get("projects") or []):
            for x in (p.get("designs") or []):
                vals.append("%s / %s" % (p.get("name"), x.get("name")))
        self.cb_f3tgt["values"] = vals
        # 若②页已有目标，顺手选上
        tp, td = self.flow.get("tgt_project"), self.flow.get("tgt_design")
        if tp and td and ("%s / %s" % (tp, td)) in vals:
            self.v_f3tgt.set("%s / %s" % (tp, td))
        self.v_f3info.set("读到 %d 个设计 —— 请在上面选目标设计" % len(vals))
        self._flow3_sync()

    def _flow3_run(self, args, tag):
        self.runner.start([self.pyaedt_py.get(), BACKEND] + args
                          + ["--port", GRPC_PORT], tag)

    def do_flow3_sgnd(self):
        p, d = self._flow3_target()
        if not (p and d):
            return
        self.b_f3sgnd.configure(state="disabled")
        self.v_f3sgnd.set("正在删除 SGND 前缀 copper…")
        self._flow3_run(["flowsgnd", "--project", p, "--design", d,
                         "--prefix", "SGND"], "flowsgnd")

    def do_flow3_find(self):
        p, d = self._flow3_target()
        if not (p and d):
            return
        self.v_f3find.set("正在按选中实体查找同类体积…")
        self._flow3_run(["flowfind", "--project", p, "--design", d,
                         "--tol", "5"], "flowfind")

    def do_flow3_sec(self):
        p, d = self._flow3_target()
        if not (p and d):
            return
        for b in (self.b_f3find if isinstance(self.b_f3find, list)
                  else [self.b_f3find]):
            b.configure(state="disabled")
        self.v_f3find.set("正在开 section（按 Y 分组，可能需要 1~3 分钟）…")
        self._flow3_run(["flowsection", "--project", p, "--design", d,
                         "--ref", "@sel", "--tol", "5",
                         "--offset", (self.v_f3off.get().strip() or "auto")],
                        "flowsection")

    def do_flow3_ct(self):
        p, d = self._flow3_target()
        if not (p and d):
            return
        self.b_f3ct.configure(state="disabled")
        self.v_f3ct.set("正在加 Coil Terminal 并按 X 归组…")
        self._flow3_run(["flowct", "--project", p, "--design", d,
                         "--cond", "1"], "flowct")

    def do_f3_pri(self):
        p, d = self._flow3_target()
        if not (p and d):
            self.v_f3pri.set("先在上面选好目标设计")
            return
        if isinstance(self.b_f3pri, list):
            for b in self.b_f3pri:
                b.configure(state="disabled")
        else:
            self.b_f3pri.configure(state="disabled")
        self.v_f3pri.set("正在执行原边全流程（split -> sweep -> subtract -> "
                         "separate -> 材质 -> section -> 端子 -> 归组）…")
        self.log("▶ 开始原边全流程（对象取 AEDT 当前选中）", "info")
        self._flow3_run(["priall", "--project", p, "--design", d,
                         "--objs", "@sel", "--plane", "ZX",
                         "--sect-plane", "XY", "--cond", "1",
                         "--wpos", "WindingPri_A", "--wneg", "WindingPri_B"],
                        "priall")

    def _flow3_after(self, tag, code):
        d = self._last_json() if code == 0 else None
        if tag == "flow3list":
            self._flow3_parse_list()
        elif tag == "flowsgnd":
            self.b_f3sgnd.configure(state="normal")
            if d and d.get("ok"):
                self.v_f3sgnd.set("✔ 已删除 %d 个 SGND copper，剩余 copper %d 个"
                                  % (d.get("n", 0), d.get("left", 0)))
                if isinstance(self.b_f3find, list):
                    for b in self.b_f3find:
                        b.configure(state="normal")
                else:
                    self.b_f3find.configure(state="normal")
            else:
                self.v_f3sgnd.set("✗ 删除失败（见日志）")
        elif tag == "flowfind":
            if d and d.get("ok"):
                self.v_f3find.set("✔ 参照 %s 体积 %.4f mm3，同类 %d 个 —— "
                                  "确认无误后点「按体积开 section」"
                                  % (d.get("ref"), d.get("vol", 0),
                                     d.get("n", 0)))
            else:
                self.v_f3find.set("✗ %s" % (d or {}).get("msg", "查找失败"))
        elif tag == "flowsection":
            if isinstance(self.b_f3find, list):
                for b in self.b_f3find:
                    b.configure(state="normal")
            else:
                self.b_f3find.configure(state="normal")
            if d and d.get("ok"):
                self.v_f3find.set("✔ 新开 %d 片 section（偏移 %.4f mm，%s），"
                                  "全设计共 %d 片"
                                  % (d.get("n_sec", 0), d.get("offset", 0),
                                     d.get("how", "")[:22], d.get("n_all", 0)))
                self.b_f3ct.configure(state="normal")
            else:
                self.v_f3find.set("✗ 开 section 失败（%s 组）"
                                  % (d or {}).get("fails", "?"))
        elif tag == "priall":
            if isinstance(self.b_f3pri, list):
                for b in self.b_f3pri:
                    b.configure(state="normal")
            else:
                self.b_f3pri.configure(state="normal")
            if d and d.get("ok"):
                self.v_f3pri.set(
                    "✔ 完成：%d 根铜柱 + %d 个 Coil Terminal（N=%s），半高 z=%.4f\n"
                    "   归组：%s / %s" 
                    % (d.get("n_tool", 0), len(d.get("terminals") or []),
                       d.get("cond"), d.get("sect_z", 0),
                       d.get("wpos"), d.get("wneg")))
                self.log("✔ 原边全流程完成", "ok")
            else:
                self.v_f3pri.set("✗ 原边全流程失败：%s（详见日志）"
                                % (d or {}).get("msg", "见日志"))
        elif tag == "flowct":
            self.b_f3ct.configure(state="normal")
            if d and d.get("ok"):
                self.v_f3ct.set("✔ 加 %d 个 Coil Terminal（N=%s）：X>0 %d 个 -> %s，"
                                "X<0 %d 个 -> %s"
                                % (d.get("n", 0), d.get("cond"),
                                   d.get("n_pos", 0), d.get("wpos"),
                                   d.get("n_neg", 0), d.get("wneg")))
                self.log("✔ 第三页全部完成", "ok")
            else:
                self.v_f3ct.set("✗ 加端子失败（见日志）")
        return True

    def apply_scan(self):
        """从日志里取最后一行 @@JSON@@ 解析。"""
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@JSON@@"):
                line = ln[len("@@JSON@@"):]
        if not line:
            self.v_status.set("扫描完成，但未取到数据")
            return
        try:
            d = json.loads(line)
        except Exception as e:
            self.log("!! JSON 解析失败: %s" % e, "err")
            return
        self.state = d
        self.v_proj.set("工程: %s" % d.get("project", "?"))
        self.v_des.set("设计: %s" % d.get("design", "?"))
        self.v_cs.set("坐标系: %s（共 %s 个，脚本不切换）"
                      % (d.get("cs", "?"), d.get("ncs", "?")))
        st = str(d.get("soltype", "") or "")
        self.v_soltype.set("求解类型: %s" % _soltype_label(st))
        g = d.get("groups", {})
        self.v_objs.set("物体: %d（%s）" % (
            sum(g.values()), " ".join("%s=%d" % (k, v)
                                      for k, v in sorted(g.items()))))
        self.v_cu.set("copper 实体: %d" % len(d.get("copper", [])))
        self.v_sec.set("剖面(Sheets): %d / 共 %d sheets"
                       % (len(d.get("sections", [])), len(d.get("sheets", []))))
        self.v_expr.set("表达式: %d（OhmicLoss %d / I_sec %d）"
                        % (d.get("expr_total", 0), d.get("n_ohmic", 0),
                           d.get("n_isec", 0)))
        r = d.get("results", {})
        self.v_res.set("结果: %d 个文件 / %.1f MB" % (r.get("files", 0),
                                                     r.get("mb", 0.0)))
        wds = d.get("windings", []) or []
        self.sp_wind.set_pool(wds)
        self.v_winfo.set("共 %d 个 Winding" % len(wds))
        self._sync_wind()
        fpl = d.get("fplots", [])
        self.v_fpl.set("场图: %d" % len(fpl))
        if fpl:
            self.log("场图 (%d): %s" % (len(fpl), ", ".join(fpl)))
        self.v_status.set("就绪")

        # 求解点层级树（数据源：工程文件变量列 + Optimetrics 扫描定义）
        self.varcols = d.get("varcols") or {}
        self.varunsolved = [str(x) for x in (d.get("varunsolved") or [])]
        self.varhist = [str(x) for x in (d.get("varhist") or [])]
        self.varsolved = {str(k): [str(x) for x in (v or [])]
                          for k, v in (d.get("varsolved") or {}).items()}
        if self.varhist:
            self.log("参数来源: 扫描定义；历史多取值列（不作参数）: %s"
                     % ", ".join(self.varhist))
        try:
            self._var_rebuild_tree()
            self._var_select_default()
        except Exception as e:
            self.log("!! 求解点树构建失败: %s" % str(e)[:110], "err")
            self.var_cur = None
            self.v_varst.set("求解点树构建失败（见日志）")

        # 场计算器变量
        self.sp_expr.set_pool(d.get("expressions", []))
        _reps = [str(x) for x in (d.get("reports") or [])]
        _fps = [str(x) for x in (d.get("fplots") or [])]
        self.sp_rep.set_pool(_reps)
        self.sp_fp.set_pool(_fps)
        self.v_repinfo.set("共 %d 个报表" % len(_reps))
        self.v_fpinfo.set("共 %d 个场图" % len(_fps))

        # 候选池（排序方式见「体积排序 / 匹配」tab）
        self._apply_pools(d)
        self._refresh_vol_tab()

        # 剖面子 tab（总览）：候选池 = sections（无则全部 sheets）
        _sec_pool = list(d.get("sections", []) or d.get("sheets", []))
        self.sp_sec.set_pool(_sec_pool)
        self.v_secinfo.set("剖面 / Sheets 共 %d 个（OLD_ 前缀 %d 个）"
                           % (len(_sec_pool), len(d.get("old", []))))
        self.zbox.delete(0, tk.END)
        self.v_zinfo.set("设计已更新，请重新筛选")
        self._fill_temps(d)
        if self.bar_data and (self.bar_data[4] != d.get("project", "")
                              or self.bar_data[5] != d.get("design", "")):
            self.bar_data = None
            self.bar_pool = None
            w = self._barwin
            if w is not None and w.winfo_exists():
                w.destroy()
            self._barwin = None
            self.v_barinfo.set("设计已切换，损耗数据已清空，请重新读取")
        self._sync_ohm()
        self._sync_cur()
        self._sync_temp()

    # ------------------------------------------------------- Ohmic Loss
    def do_ohmic(self):
        objs = self.sp_ohm.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        pre = self.v_prefix.get().strip() or "OhmicLoss_"
        if not messagebox.askyesno(
                "确认", "将对以下 %d 个实体创建 %s<实体名> 场计算器变量：\n\n%s\n\n"
                        "设计：%s / %s\n（不改几何、不动网格、不影响结果；一次建完，日志里实时刷进度）"
                        % (len(objs), pre, ", ".join(objs[:12]) +
                           ("…" if len(objs) > 12 else ""),
                           self.state.get("project", "?"),
                           self.state.get("design", "?"))):
            return
        argv = [self.pyaedt_py.get(), BACKEND, "ohmic", "--port", GRPC_PORT,
                "--objects", _arg_or_file(objs, "ohmic"), "--prefix", pre]
        if not self.v_osave.get():
            argv.append("--no-save")
        self.runner.start(argv, tag="ohmic")

    # --------------------------------------------------------- 电流积分
    def _sel_argv(self):
        """总览页当前求解点 -> 后端 --setup/--var（未选择时不追加）。

        每次生成 report / 读取 result 前实时读取 var_cur，
        用户切换 setup/参数/频率后自动使用最新选择。
        """
        if not self.var_cur:
            return []
        key, val = self.var_cur
        if " : " not in key:
            return []
        setup = key.split(" : ", 1)[0]
        pins = list(getattr(self, "var_pins", None) or [])
        if not pins:        # 兼容手工设置 var_cur 的场景
            pins = [(key.split(" : ", 1)[1], val)]
        argv = ["--setup", setup]
        for p, v in pins:
            argv += ["--var", "%s=%s" % (p, v)]
        return argv

    def do_current(self):
        objs = self.sp_cur.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        plane = self.v_plane.get()
        rep = self.v_report.get().strip() or self._auto_name(objs)
        _sel = (("%s = %s" % (self.var_cur[0].split(" : ")[1],
                              self.var_cur[1]))
                if self.var_cur else "默认（未在总览页选择）")
        if not messagebox.askyesno(
                "确认 — 电流积分",
                "设计：%s / %s\n实体：%s\n剖切面：%s\n报表：%s\n"
                "求解点：%s\n\n"
                "流程：建 Non-model 剖面 → 保留最大片 → 场计算器电流积分\n"
                "      → Maxwell 内建 Fields Report（X=Phase）→ 正弦拟合\n"
                "      → 结果目录指纹校验 → 保存\n\n"
                "⚠ 剖面为 Non-model，不改变网格；但会新增 sheet 物体。"
                % (self.state.get("project", "?"), self.state.get("design", "?"),
                   ", ".join(objs[:12]) + ("…" if len(objs) > 12 else ""),
                   plane, rep, _sel)):
            return
        argv = [self.pyaedt_py.get(), PIPELINE,
                "--objects", _arg_or_file(objs, "current"),
                "--plane", plane,
                "--report", rep,
                "--project", self.state.get("project", ""),
                "--design", self.state.get("design", ""),
                "--port", GRPC_PORT, "--no-png"]
        argv += self._sel_argv()
        if not self.v_csave.get():
            argv.append("--no-save")
        if not self.v_cbackup.get():
            argv.append("--no-backup")
        self.runner.start(argv, tag="current")

    # ------------------------------------------- 电流柱状图（有效值，无报表）
    def _existing_section_of(self, obj):
        """找设计里已存在的、以 <obj>_Section 为前缀的剖面片（不新建）。

        优先精确的 <obj>_Section1；否则取排序后的第一个。
        找不到返回 None。
        """
        pre = obj + "_Section"
        cands = sorted(
            str(s) for s in (self.state.get("sections") or [])
            if str(s).startswith(pre) and not str(s).startswith("OLD_"))
        if not cands:
            return None
        exact = obj + "_Section1"
        return exact if exact in cands else cands[0]

    def _cur_resolve(self, obj):
        """解析实体 -> (片名, 标量分量, 是否复用已有剖面)。

        优先用 I_sec_* 表达式（面/分量与当初建剖面时一致，最可靠）；
        其次复用已有的 <obj>_Section* 剖面（标量分量取当前剖切面）；
        都没有返回 (None, None, False)。
        """
        sheet, scalar = self._cur_section_of(obj)
        if sheet and scalar:
            return sheet, scalar, False
        sheet = self._existing_section_of(obj)
        if sheet:
            sc = PLANE_SCALAR.get(self.v_plane.get())
            if sc:
                return sheet, sc, True
        return None, None, False

    def _cur_section_of(self, obj):
        """从扫描结果里找实体对应的剖面片名 + 标量分量。

        剖面表达式形如：
            I_sec_42 = Integrate(Surface(Sec_42_Section1),
                                 AtPhase(ScalarY(<Jx,Jy,Jz>), Phase))
        解析出 ("Sec_42_Section1", "ScalarY")；找不到返回 (None, None)。
        """
        want = "I_sec_" + obj.split("_")[-1]
        pat = re.compile(
            r"^" + re.escape(want) + r"\s*=\s*Integrate\(\s*Surface\(([^)]*)\)"
            r"\s*,\s*(?:AtPhase\()?\s*(Scalar[XYZ])\(")
        for e in (self.state.get("expressions") or []):
            m = pat.match(str(e).strip())
            if m:
                return m.group(1).strip(), m.group(2)
        return None, None

    def do_curbar(self):
        """入栈剖面的电流有效值柱状图（独立按钮，不依赖 IvsPhase图像）。

        已有剖面电流表达式（I_sec_*）的实体直接算；没有的先走
        current_integral_pipeline --no-report 建 Non-model 剖面
        （带 .aedt 备份、Model=true 自检、保存前结果目录指纹校验），再算。
        峰值 = 场计算器 Integrate(Surface(片), CmplxMag(Scalar?(<Jx,Jy,Jz>)))，
        有效值 = 峰值 / √2。全程不建 Maxwell 报表。
        """
        objs = self.sp_cur.stack
        if not objs:
            messagebox.showinfo("提示", "先把实体入栈")
            return
        if self.runner.running:
            messagebox.showinfo("提示", "后端正在执行，请等它结束")
            return
        res = [self._cur_resolve(o) for o in objs]
        ready = sum(1 for r in res if r[0])
        reuse = sum(1 for r in res if r[2])
        msg = ("设计：%s / %s\n入栈实体：%d 个\n\n"
               "峰值 = 场计算器 Integrate(Surface(片), CmplxMag(Scalar*(<Jx,Jy,Jz>)))\n"
               "→ 电流峰值，有效值 = 峰值 / √2。不建 Maxwell 报表。\n"
               % (self.state.get("project", "?"),
                  self.state.get("design", "?"), len(objs)))
        if reuse:
            msg += ("\n%d 个实体已有同名前缀剖面，直接复用（不新建）。\n" % reuse)
        if ready < len(objs):
            msg += ("\n其中 %d 个没有可用剖面，将先自动建 Non-model 剖面\n"
                    "（先备份 .aedt；保存前做结果目录指纹校验）。\n"
                    % (len(objs) - ready))
        if not messagebox.askyesno("确认 — 电流柱状图", msg):
            return
        self._curbar_objs = list(objs)
        self._curbar_items = []
        self._curbar_pending = True
        self.log("电流柱状图：先刷新扫描，确定哪些实体缺剖面…")
        self.do_scan()

    def _curbar_decide(self):
        """扫描刷新后：缺剖面的先建剖面，其余直接取数。"""
        objs = list(self._curbar_objs)
        self._curbar_pending = False
        if not objs:
            return
        items, need, reused = [], [], []
        for o in objs:
            sheet, scalar, reused_existing = self._cur_resolve(o)
            if sheet and scalar:
                items.append("%s:%s:%s" % (o, sheet, scalar))
                if reused_existing:
                    reused.append(o)
            else:
                need.append(o)
        for o in reused:
            self.log("   已有同名前缀剖面，直接复用（不新建）: %s" % o)
        if need:
            self.log("电流柱状图：%d 个实体缺剖面 -> 先建 Non-model 剖面：%s"
                     % (len(need), ", ".join(need)))
            argv = [self.pyaedt_py.get(), PIPELINE,
                    "--objects", _arg_or_file(need, "curbarsec"),
                    "--plane", self.v_plane.get(),
                    "--no-report", "--no-png",
                    "--project", self.state.get("project", ""),
                    "--design", self.state.get("design", ""),
                    "--port", GRPC_PORT]
            argv += self._sel_argv()
            if not self.v_csave.get():
                argv.append("--no-save")
            if not self.v_cbackup.get():
                argv.append("--no-backup")
            self._curbar_items = items
            self.runner.start(argv, tag="curbarsec")
            return
        self._curbar_items = []
        self._curbar_launch(items)

    def _curbar_after_sections(self):
        """剖面建完：把日志里 [OK] 的表达式合进 state，再取数。"""
        got = []
        for ln in self.txt.get("1.0", tk.END).splitlines():
            m = re.search(r"\[OK\]\s+(I_sec_\w+ = Integrate\(Surface\(.+\))",
                          ln)
            if m:
                got.append(m.group(1).strip())
        byname = {}
        for e in (self.state.get("expressions") or []):
            byname[str(e).split("=")[0].strip()] = str(e)
        for e in got:
            byname[e.split("=")[0].strip()] = e
            self.log("   剖面就绪: %s" % e.split("=")[0].strip(), "ok")
        self.state["expressions"] = list(byname.values())
        objs = list(self._curbar_objs)
        self._curbar_objs = []
        items = list(self._curbar_items)
        self._curbar_items = []
        miss = []
        for o in objs:
            sheet, scalar = self._cur_section_of(o)
            if sheet and scalar:
                items.append("%s:%s:%s" % (o, sheet, scalar))
            else:
                miss.append(o)
        if miss:
            messagebox.showwarning(
                "剖面生成失败",
                "以下 %d 个实体建剖面/表达式失败：\n%s\n\n详见日志。"
                % (len(miss), ", ".join(miss[:12]) +
                   ("…" if len(miss) > 12 else "")))
        self._curbar_launch(items)

    def _curbar_launch(self, items):
        if not items:
            messagebox.showwarning("缺少剖面", "没有任何可计算的剖面，详见日志")
            return
        argv = [self.pyaedt_py.get(), BACKEND, "irms",
                "--items", _arg_or_file(items, "irms"),
                "--project", self.state.get("project", ""),
                "--design", self.state.get("design", ""),
                "--port", GRPC_PORT]
        argv += self._sel_argv()
        self.runner.start(argv, tag="curbar")

    def _parse_curbar_from_log(self):
        txt = self.txt.get("1.0", tk.END)
        line = None
        for ln in txt.splitlines():
            if ln.startswith("@@CURBAR@@"):
                line = ln[len("@@CURBAR@@"):]
        if not line:
            self.log("（日志中未找到 @@CURBAR@@ 数据行）")
            return
        try:
            d = json.loads(line)
        except Exception as e:
            self.log("!! 电流 JSON 解析失败: %s" % e, "err")
            return
        pool = d.get("pool") or {}
        if not pool:
            self.log("!! 没有取到任何剖面电流", "err")
            return
        labels = sorted(pool.keys(),
                        key=lambda k: -abs(float(pool[k].get("rms") or 0)))
        self.cur_data = (labels,
                         [abs(float(pool[k].get("rms") or 0)) for k in labels],
                         [abs(float(pool[k].get("peak") or 0)) for k in labels],
                         str(d.get("project", "")),
                         str(d.get("design", "")),
                         str(d.get("setup", "")))
        mx = max(self.cur_data[1]) if self.cur_data[1] else 0.0
        for _lab, _v in zip(labels, self.cur_data[1]):
            if mx > 0 and _v < 0.01 * mx:
                self.log("  !! 方向自检告警: %s 的 Irms=%.4g 只有最大值的 %.2f%%"
                         " —— 复用的剖面或剖切面方向可能选错"
                         % (_lab, _v, _v / mx * 100.0), "err")
        self._open_curbar_window()
        self.log("电流柱状图：%d 个剖面，ΣIrms = %.6g A"
                 "（场计算器 CmplxMag 读数，无报表）"
                 % (len(labels), sum(self.cur_data[1])), "ok")

    def _open_curbar_window(self):
        if not self.cur_data:
            messagebox.showinfo("提示", "先点【电流柱状图】")
            return
        old = self._curwin
        if old is not None and old.winfo_exists():
            old.deiconify()
            old.lift()
            return
        labels, rms, peak, proj, dsn, setup = self.cur_data
        n = len(labels)
        barlabels = list(labels)
        orig_labels = list(labels)
        def_title = "入栈剖面电流有效值（I_peak / √2）· %d 个剖面" % n
        saved = dict(self.cfg.get("curbar_style") or {})
        win = tk.Toplevel(self.root)
        self._curwin = win
        win.title("电流有效值柱状图 — %s / %s" % (proj, dsn))
        win.geometry("1080x790")
        win.minsize(560, 440)
        win.resizable(True, True)
        win.configure(bg="#F5F7FA")
        top = ttk.Frame(win)
        top.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(top, text="ΣIrms = %.6g A（%d 个剖面）| 解 %s | "
                            "有效值 = 场计算器峰值 ÷ √2"
                  % (sum(rms), n, setup or "-"),
                  style="Muted.TLabel").pack(side="left")
        ttk.Button(top, text="复制数据",
                   command=self._curbar_copy).pack(side="right", padx=4)
        ttk.Button(top, text="保存图片…",
                   command=self._curbar_save).pack(side="right")

        # ---- 样式编辑：标题/轴标签/范围/柱色/数值标签，即时重绘并持久化
        state = {"fig": None, "cv": None}

        def redraw():
            f, c = state["fig"], state["cv"]
            if f is None or c is None:
                return
            f.clf()
            ax = f.add_subplot(111)
            paint_bar_ax(ax, barlabels, rms, panel.get())
            f.tight_layout()
            c.draw()

        def on_style():
            st = panel.get()
            if (st.get("title") or "").strip() == def_title:
                st["title"] = ""   # 标题没改过 -> 不冻结，跟随数据动态生成
            self.cfg["curbar_style"] = st
            save_cfg(self.cfg)           # 静默持久化，重开窗口仍生效
            redraw()

        panel = BarStylePanel(win, title=saved.get("title") or def_title,
                              xlabel=saved.get("xlabel", ""),
                              ylabel=saved.get("ylabel", "I_rms (A)"),
                              color=saved.get("color", "#2563EB"),
                              show_labels=saved.get("labels", n <= 20),
                              font=saved.get("font", ""),
                              fsize=saved.get("fsize", 9),
                              on_change=on_style)
        panel.pack(fill="x", padx=10, pady=(0, 2))

        def _apply_labels(new):
            barlabels[:] = new
            redraw()

        ttk.Button(panel.r2, text="柱标签…",
                   command=lambda: self._edit_bar_labels(
                       win, barlabels, orig_labels, _apply_labels)
                   ).pack(side="left", padx=(10, 0))

        self._cur_fig = None
        try:
            import matplotlib
            matplotlib.use("TkAgg")
            setup_mpl_cjk()          # 中文字体：否则标题/标签是方框
            from matplotlib.backends.backend_tkagg import (
                FigureCanvasTkAgg)
            from matplotlib.figure import Figure
            fig = Figure(figsize=(9.0, 4.8), dpi=100)
            fig.patch.set_facecolor("#F5F7FA")
            cv = FigureCanvasTkAgg(fig, master=win)
            cv.get_tk_widget().pack(fill="both", expand=True,
                                    padx=10, pady=(4, 10))
            state["fig"] = fig
            state["cv"] = cv
            self._cur_fig = fig
            redraw()
        except ImportError:
            ttk.Label(win, text="（未安装 matplotlib：下面用文本显示，"
                                "可用【复制数据】粘进 Excel 画图）",
                      style="Muted.TLabel").pack(anchor="w", padx=12)
            tx = tk.Text(win, height=20, wrap="none",
                         bg="#FFFFFF", fg="#1F2937", relief="flat")
            tx.pack(fill="both", expand=True, padx=10, pady=(4, 10))
            tx.insert(tk.END, "%-28s %14s %14s\n" %
                      ("实体", "I_rms (A)", "I_peak (A)"))
            for a, b, c in zip(labels, rms, peak):
                tx.insert(tk.END, "%-28s %14.6g %14.6g\n" % (a, b, c))
            tx.configure(state="disabled")

    def _curbar_copy(self):
        if not self.cur_data:
            messagebox.showinfo("提示", "没有数据")
            return
        labels, rms, peak, proj, dsn, setup = self.cur_data
        txt = "实体\tI_rms(A)\tI_peak(A)\n"
        txt += "".join("%s\t%.8g\t%.8g\n"
                       % (a, b, c) for a, b, c in zip(labels, rms, peak))
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.log("电流数据已复制到剪贴板（制表符分隔，可直接粘进 Excel）",
                     "ok")
        except Exception as e:
            self.log("!! 复制失败: %s" % str(e)[:90], "err")

    def _curbar_save(self):
        if self._cur_fig is None:
            messagebox.showinfo("提示", "没有图片（matplotlib 不可用，"
                                        "请用【复制数据】）")
            return
        p = filedialog.asksaveasfilename(
            title="保存电流柱状图", defaultextension=".png",
            filetypes=[("PNG 图片", "*.png"), ("PDF 文档", "*.pdf")])
        if not p:
            return
        try:
            self._cur_fig.savefig(p, dpi=150, bbox_inches="tight")
            self.log("已保存图表: %s" % p, "ok")
        except Exception as e:
            self.log("!! 保存失败: %s" % str(e)[:110], "err")


def _set_taskbar_appid():
    """Windows：给进程一个独立 AppUserModelID，任务栏才会用自己的图标。

    不设的话，窗口会被归到宿主 python.exe 名下，任务栏显示 python 的图标
    （root.iconbitmap 只管标题栏和窗口自身图标，管不到任务栏分组）。
    """
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "WorkBuddy.MaxwellPost.1")
    except Exception:
        pass


def _find_icon():
    """按优先级定位窗口图标文件，跨设备（只拷 exe）也能找到。

    顺序：打包内嵌资源(_MEIPASS) -> exe 同目录 -> 源码目录。
    PyInstaller onefile 会把 datas 里的 maxwell_m.ico 解压到 _MEIPASS，
    它**不等于** exe 所在目录；只认 exe 目录时，换一台机器（exe 旁边
    没有 ico）就会找不到 -> iconbitmap 不执行 -> 回退成 Tk/Python
    默认图标（标题栏与任务栏都会变默认图标）。
    """
    for d in (_RES, APP_DIR):
        try:
            c = os.path.join(d, "maxwell_m.ico")
        except Exception:
            continue
        if d and os.path.isfile(c):
            return c
    try:
        c = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "maxwell_m.ico")
        if os.path.isfile(c):
            return c
    except Exception:
        pass
    return ""


def main():
    global SCALE
    cfg = load_cfg()
    # 2026-09-10：警告不能在这里弹 —— 此时还没有 Tk 主窗口，messagebox 会让
    # tkinter 隐式建一个 default root 并卡在模态框上，主窗口永远建不出来，
    # 表现就是「双击 exe 没反应」。改成窗口起来之后再用 after 提示。
    _warn_py = ""
    if not os.path.isfile(cfg["python"]):
        _warn_py = (
            "未找到：\n%s\n\n请在顶部「环境设置」里指定带 PyAEDT 的 python.exe，"
            "或把本程序放到含 env\\Scripts\\python.exe 的目录下再运行。"
            % cfg["python"])
    _set_taskbar_appid()         # 必须在建窗口前：任务栏图标归本进程
    SCALE = _enable_hidpi()      # 必须在建 Tk 窗口之前调用
    root = tk.Tk()
    setup_style(root)            # 现代浅色主题（clam 定制）
    # 窗口/任务栏图标：优先用打包内嵌资源，其次 exe 同目录（见 _find_icon）
    _ico = _find_icon()
    if _ico:
        # 2026-11-28 实测：只写 default= **不会**给当前窗口挂图标
        # （WM_GETICON 三个全 0）。必须先 plain，再 default= 让 Toplevel 继承。
        try:
            root.iconbitmap(_ico)
        except Exception:
            pass
        try:
            root.iconbitmap(default=_ico)
        except Exception:
            pass
    else:
        # 兜底：连 ico 都找不到时，用 PIL 把内嵌 PNG 图标设为窗口图标
        try:
            from PIL import Image as _Im, ImageTk as _ImTk
            _png = _Im.open(_io.BytesIO(base64.b64decode(
                ICON_B64["cil-eagle"] if "cil-eagle" in ICON_B64
                else ICON_B64["cil-home"])))
            _ph = _ImTk.PhotoImage(_png)
            root.iconphoto(True, _ph)
            root._icon_ref = _ph        # 防 GC
        except Exception:
            pass
    if os.environ.get("MAXWELLPOST_DEBUG_ICON"):
        try:
            with open(os.path.join(APP_DIR, "_icon_debug.txt"), "w",
                      encoding="ascii", errors="replace") as _f:
                _f.write("icon=%s\nexists=%s\nfrozen=%s\nres=%s\n"
                         "app=%s\n" % (_ico, bool(_ico and os.path.isfile(_ico)),
                                       getattr(sys, "frozen", False), _RES,
                                       APP_DIR))
        except Exception:
            pass
    App(root, cfg)
    if _warn_py:
        root.after(600, lambda: messagebox.showwarning(
            "缺少 PyAEDT 解释器", _warn_py))
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
