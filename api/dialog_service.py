"""Windows 原生文件对话框（服务端专用 Tk 线程弹出）。"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
from typing import Any

from .store import APP_DIR, STATE

_QUEUE: "queue.Queue[Any]" = queue.Queue()
_READY = threading.Event()
_FAILED: list[str] = []


def _tk_loop() -> None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        _FAILED.append(f"当前 Python 没有 tkinter：{exc}")
        _READY.set()
        return

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    _READY.set()

    while True:
        job = _QUEUE.get()
        if job is None:
            break
        builder, box = job
        try:
            box["value"] = builder(root, filedialog)
        except Exception as exc:
            box["error"] = exc
        finally:
            box["done"].set()
    try:
        root.destroy()
    except Exception:
        pass


def start() -> None:
    if _READY.is_set():
        return
    threading.Thread(target=_tk_loop, daemon=True, name="tk-dialogs").start()
    if not _READY.wait(timeout=8):
        _FAILED.append("tkinter 初始化超时")
    if _FAILED:
        STATE.log("文件对话框不可用：" + "；".join(_FAILED), "err")


def available() -> bool:
    return _READY.is_set() and not _FAILED


def _filetypes(pairs: list[tuple[str, str]] | None) -> list[tuple[str, str]]:
    out = list(pairs or [])
    out.append(("所有文件", "*.*"))
    return out


def _dispatch(builder: Any, kind: str) -> dict[str, Any]:
    if not available():
        raise RuntimeError(
            "服务端文件对话框不可用（" + ("；".join(_FAILED) or "tkinter 未就绪") + "）"
        )
    box: dict[str, Any] = {"done": threading.Event(), "value": "", "error": None}
    _QUEUE.put((builder, box))
    box["done"].wait()
    if box["error"] is not None:
        raise RuntimeError(f"文件对话框出错：{box['error']}")
    path = str(box.get("value") or "")
    return {"ok": True, "path": path, "canceled": not path}


def ask_open(
    title: str = "选择文件",
    initialdir: str = "",
    initialfile: str = "",
    patterns: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    start_dir = initialdir or APP_DIR

    def build(root: Any, fd: Any) -> str:
        return fd.askopenfilename(
            parent=root,
            title=title,
            initialdir=start_dir if os.path.isdir(start_dir) else "",
            initialfile=initialfile,
            filetypes=_filetypes(patterns),
        )

    return _dispatch(build, "打开")


def ask_save(
    title: str = "另存为",
    initialdir: str = "",
    initialfile: str = "",
    patterns: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    start_dir = initialdir or APP_DIR
    default_ext = patterns[0][1].replace("*", "") if patterns else ""

    def build(root: Any, fd: Any) -> str:
        return fd.asksaveasfilename(
            parent=root,
            title=title,
            initialdir=start_dir if os.path.isdir(start_dir) else "",
            initialfile=initialfile,
            defaultextension=default_ext,
            filetypes=_filetypes(patterns),
        )

    return _dispatch(build, "另存为")


def reveal(path: str = "") -> dict[str, Any]:
    target = path or APP_DIR
    if not os.path.exists(target):
        raise RuntimeError(f"路径不存在：{target}")
    if os.path.isdir(target):
        subprocess.Popen(["explorer", os.path.normpath(target)])
    else:
        subprocess.Popen(["explorer", "/select,", os.path.normpath(target)])
    return {"ok": True, "path": target}


FILTERS: dict[str, list[tuple[str, str]]] = {
    "python": [("Python 解释器", "python.exe"), ("可执行文件", "*.exe")],
    "matrix": [("矩阵文本", "*.txt;*.csv;*.tab;*.tsv"), ("文本文件", "*.txt"), ("CSV", "*.csv")],
    "ports": [("端口定义", "*.txt"), ("所有文件", "*.*")],
    "csv": [("CSV 表格", "*.csv")],
    "png": [("PNG 图片", "*.png")],
}

OPEN_TITLES: dict[str, str] = {
    "python": "选择 PyAEDT Python 解释器",
    "matrix": "选择 Maxwell 电感矩阵文件",
    "ports": "导入端口定义文件",
}

SAVE_TITLES: dict[str, str] = {
    "ports": "导出端口定义文件",
    "csv": "导出端口矩阵 CSV",
    "png": "保存图表 PNG",
}


def open_by_type(kind: str) -> dict[str, Any]:
    return ask_open(title=OPEN_TITLES.get(kind, "选择文件"), patterns=FILTERS.get(kind))


def save_by_type(kind: str, name: str = "", folder: str = "") -> dict[str, Any]:
    return ask_save(
        title=SAVE_TITLES.get(kind, "另存为"),
        initialdir=folder,
        initialfile=name,
        patterns=FILTERS.get(kind),
    )
