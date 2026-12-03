"""全局状态、配置读写、日志缓冲与路径解析。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from typing import Any

# 路径解析：源码模式 vs PyInstaller 单文件冻结模式
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    RES_DIR = APP_DIR

CONFIG_FILE = os.path.join(APP_DIR, "aedt_gui_config.json")
GRPC_PORT = "50051"
_BACKEND_GROUP = (
    "aedt_gui_backend.py",
    "current_integral_pipeline.py",
    "aedt_env.py",
    "section_cs.py",
    "indcalc_core.py",
)

SOLTYPE_MAP = {
    "Magnetostatic": "静磁 (Magnetostatic)",
    "EddyCurrent": "涡流 / 交流 (EddyCurrent)",
    "Transient": "瞬态 (Transient)",
    "TransientAPhiFormulation": "瞬态 A-Phi (TransientAPhi)",
    "Electrostatic": "静电 (Electrostatic)",
    "ElectricTransient": "瞬态电场 (ElectricTransient)",
    "DCConduction": "直流传导 (DCConduction)",
    "ACConduction": "交流传导 (ACConduction)",
}

PLANE_SCALAR = {"YZ": "ScalarX", "ZX": "ScalarY", "XY": "ScalarZ"}


def soltype_label(soltype: str) -> str:
    if not soltype:
        return "-"
    return SOLTYPE_MAP.get(soltype, soltype)


def web_dist() -> str:
    # 冻结模式下优先读取打包进 exe 的 web/dist；若 exe 旁边放了新构建的 web/dist 也可覆盖
    local = os.path.join(APP_DIR, "web", "dist")
    if os.path.isfile(os.path.join(local, "index.html")):
        return local
    return os.path.join(RES_DIR, "web", "dist")


def icon_path() -> str:
    for base in (APP_DIR, RES_DIR):
        p = os.path.join(base, "maxwell_m.ico")
        if os.path.isfile(p):
            return p
    return os.path.join(RES_DIR, "maxwell_m.ico")


def backend_path(name: str) -> str:
    """返回子进程要执行的后端脚本路径。

    冻结模式下不能直接传 sys._MEIPASS 里的脚本给外部 venv python：
    Python 会把脚本目录加入 sys.path[0]，导致外部解释器加载到 _MEIPASS 里
    打包器版本的 .pyd/python312.dll 冲突。
    → 优先用 exe 旁边存在的 .py；否则把整组后端脚本拷到干净临时目录再执行。
    """
    local = os.path.join(APP_DIR, name)
    if os.path.isfile(local):
        return local
    if getattr(sys, "frozen", False):
        td = os.path.join(tempfile.gettempdir(), "maxwell_post_web_run")
        try:
            os.makedirs(td, exist_ok=True)
            for n in _BACKEND_GROUP:
                src = os.path.join(RES_DIR, n)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(td, n))
            dst = os.path.join(td, name)
            if os.path.isfile(dst):
                return dst
        except Exception:
            pass
    return os.path.join(RES_DIR, name)


def _auto_detect_python() -> str:
    env_py = os.environ.get("PYAEDT_PYTHON", "").strip()
    if env_py and os.path.isfile(env_py):
        return env_py
    # 依次探测：exe 同级目录、上一级目录（如直接从 dist\ 运行）
    bases = [APP_DIR, os.path.dirname(APP_DIR)]
    for base in bases:
        for rel in (
            os.path.join("env", "Scripts", "python.exe"),
            os.path.join(".venv", "Scripts", "python.exe"),
            os.path.join("venv", "Scripts", "python.exe"),
        ):
            cand = os.path.join(base, rel)
            if os.path.isfile(cand):
                return cand
    return os.path.join(APP_DIR, "env", "Scripts", "python.exe")


def load_cfg() -> dict[str, Any]:
    for cfg_fp in (CONFIG_FILE, os.path.join(os.path.dirname(APP_DIR), "aedt_gui_config.json")):
        if os.path.isfile(cfg_fp):
            try:
                with open(cfg_fp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("python") and os.path.isfile(str(d["python"])):
                    return d
            except Exception:
                pass
    return {"python": _auto_detect_python()}


def save_cfg(d: dict[str, Any]) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


class AppState:
    """线程安全的全局会话状态。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.cfg: dict[str, Any] = load_cfg()
        self.scan: dict[str, Any] = {}
        self.scanned_at: str = ""
        self.revision: int = 0

        # 总览页当前选中的求解点
        # {"setup": "Setup1", "freq": "650kHz", "pins": [["Freq","650kHz"],...], "label": "..."}
        self.solve_point: dict[str, Any] | None = None

        # 损耗柱状图缓存（@@LOSSBARALL@@）
        self.bar_cache: dict[str, Any] = {
            "ready": False,
            "report": "",
            "project": "",
            "design": "",
            "sweep": "?",
            "freq": None,
            "points": [],
            "series": {},
            "pool": {},
            "selected_point": None,
        }

        # 电流柱状图结果（@@CURBAR@@）
        self.cur_bar: dict[str, Any] = {
            "ready": False,
            "labels": [],
            "rms": [],
            "peak": [],
            "project": "",
            "design": "",
            "setup": "",
            "warnings": [],
        }

        # 温度读取结果（@@TEMPS@@）
        self.temps: dict[str, Any] = {}
        self.temp_objects: list[str] = []

        # PCB 绕组导入全流程状态
        self.flow: dict[str, Any] = {
            "projects": [],
            "src_project": "",
            "src_design": "",
            "tgt_project": "",
            "tgt_design": "",
            "keep_via": "",
            "steps": {},
        }

        # 实时日志（环形队列，最多 4000 条）
        self.logs: list[dict[str, Any]] = []
        self._log_seq: int = 0

        # 当前运行任务状态
        self.task: dict[str, Any] = {
            "running": False,
            "tag": "",
            "label": "",
            "started_at": 0.0,
            "elapsed": 0.0,
            "exit_code": None,
            "error": "",
            "finished": False,
        }

        self.log("提示：先点【扫描当前设计】。所有操作只作用于 AEDT 里当前激活的设计。", "info")

    def log(self, text: str, level: str = "") -> None:
        with self.lock:
            self._log_seq += 1
            self.logs.append(
                {
                    "id": self._log_seq,
                    "ts": time.strftime("%H:%M:%S"),
                    "text": text,
                    "level": level,
                }
            )
            if len(self.logs) > 4000:
                self.logs = self.logs[-3000:]

    def clear_logs(self) -> None:
        with self.lock:
            self.logs.clear()

    def bump(self) -> int:
        with self.lock:
            self.revision += 1
            return self.revision

    def summary(self) -> dict[str, Any]:
        with self.lock:
            s = self.scan or {}
            scanned = bool(s.get("project") or s.get("design"))
            groups = s.get("groups") or {}
            cu = s.get("copper") or []
            objs_count = sum(groups.values()) if isinstance(groups, dict) and groups else len(s.get("objects") or cu)
            secs = s.get("sections") or s.get("sheets") or []
            exprs = s.get("expressions") or []
            reps = s.get("reports") or []
            fplots = s.get("fplots") or s.get("fieldplots") or []
            winds = s.get("windings") or []
            res = s.get("results") or {}
            soltype = str(s.get("soltype") or "")
            return {
                "scanned": scanned,
                "scanned_at": self.scanned_at,
                "project": str(s.get("project") or ""),
                "design": str(s.get("design") or ""),
                "cs": str(s.get("cs") or ""),
                "soltype": soltype,
                "soltype_label": soltype_label(soltype),
                "results_dir": str(res.get("dir") or ""),
                "results_size": res.get("size"),
                "results_files": res.get("files"),
                "counts": {
                    "objects": objs_count,
                    "copper": len(cu),
                    "sections": len(secs),
                    "expressions": len(exprs),
                    "reports": len(reps),
                    "fieldplots": len(fplots),
                    "windings": len(winds),
                },
                "solve_point": self.solve_point,
                "python": str(self.cfg.get("python") or ""),
                "python_exists": os.path.isfile(str(self.cfg.get("python") or "")),
            }


STATE = AppState()
