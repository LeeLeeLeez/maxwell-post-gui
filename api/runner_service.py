"""子进程执行器与 AEDT 后端编排（完全复用 aedt_gui_backend.py / current_integral_pipeline.py）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from .store import APP_DIR, GRPC_PORT, PLANE_SCALAR, STATE, backend_path

BACKEND = backend_path("aedt_gui_backend.py")
PIPELINE = backend_path("current_integral_pipeline.py")

TAG_LABELS = {
    "scan": "扫描当前设计",
    "ohmic": "Ohmic Loss 积分",
    "current": "电流积分 (IvsPhase)",
    "curbar_scan": "电流柱状图 · 刷新剖面",
    "curbarsec": "电流柱状图 · 补建剖面",
    "curbar": "电流柱状图 · 计算 Irms",
    "barall": "生成/刷新损耗总报表",
    "jplot": "创建 J 场图",
    "temp": "温度赋值",
    "readtemp": "读取当前温度",
    "mkwindings": "批量创建 Winding",
    "delwindings": "批量删除 Winding",
    "delsheets": "删除剖面",
    "oldprefix": "剖面加 OLD_ 前缀",
    "dropvars": "删除场计算器变量",
    "delreports": "删除报表",
    "delfplots": "删除场图",
    "fplotscale": "批量修改场图 Scale",
    "vieworient": "调整视图视角",
    "projlist": "读取打开工程列表",
    "matflow": "材质往返 (copper→air→copper)",
    "flowlist": "读取目标设计列表",
    "flowcopy": "复制目标设计",
    "flowclean": "清理目标设计铜体",
    "flowxfer": "复制绕组铜到目标设计",
    "flowrot": "绕 Z 轴旋转 -90°",
    "flowalign": "对齐绕组定位孔",
    "flowcorealign": "对齐其余磁芯",
    "flow3list": "读取副边目标列表",
    "flowsgnd": "删除 SGND 铜",
    "flowfind": "预览同类体积",
    "flowsection": "按体积开 section",
    "flowct": "加 Coil Terminal 并归组",
    "priall": "原边激励全流程",
}

AUTO_RESCAN_TAGS = {
    "ohmic",
    "current",
    "dropvars",
    "delsheets",
    "oldprefix",
    "delreports",
    "delfplots",
    "jplot",
    "temp",
    "mkwindings",
    "delwindings",
}


def _arg_or_file(items: list[str], tag: str, sep: str = ",") -> str:
    joined = sep.join(str(x) for x in items)
    if len(joined) > 4000:
        fp = os.path.join(tempfile.gettempdir(), f"aedt_gui_{tag}_arg.txt")
        with open(fp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(str(x) for x in items))
        return "@" + fp
    return joined


def _no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _auto_name(objs: list[str]) -> str:
    if len(objs) == 1:
        return f"I_sec_{objs[0]}_vs_Phase"
    return f"I_sec_{objs[0]}_etc{len(objs)}_vs_Phase"


def _sel_argv() -> list[str]:
    with STATE.lock:
        sp = STATE.solve_point
    if not sp:
        return []
    setup = str(sp.get("setup") or "").strip()
    pins = sp.get("pins") or []
    if not setup:
        return []
    argv = ["--setup", setup]
    for item in pins:
        if isinstance(item, (list, tuple)) and len(item) == 2 and item[0] and item[1]:
            argv += ["--var", f"{item[0]}={item[1]}"]
    return argv


def _py_exe() -> str:
    with STATE.lock:
        py = str(STATE.cfg.get("python") or "").strip()
    if not py:
        raise RuntimeError("未配置 PyAEDT 解释器路径，请先在「总览 / 扫描」设置。")
    if not os.path.isfile(py):
        raise RuntimeError(f"PyAEDT 解释器不存在：{py}")
    return py


class ProcessRunner:
    """单并发后台子进程管理器，支持流式日志、中止、链式任务。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stop_flag = False
        self._curbar_ctx: dict[str, Any] | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self, argv: list[str], tag: str, *, allow_chain: bool = False) -> dict[str, Any]:
        with self._lock:
            if not allow_chain and self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("已有任务正在运行，请等待完成或先点击「中止」。")
            self._stop_flag = False
            label = TAG_LABELS.get(tag, tag)
            with STATE.lock:
                STATE.task.update(
                    {
                        "running": True,
                        "tag": tag,
                        "label": label,
                        "started_at": time.time(),
                        "elapsed": 0.0,
                        "exit_code": None,
                        "error": "",
                        "finished": False,
                    }
                )
            STATE.log(f"▶ {label}", "info")
            t = threading.Thread(
                target=self._run_worker, args=(argv, tag), daemon=True, name=f"runner-{tag}"
            )
            t.start()
            return {"ok": True, "tag": tag, "label": label}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_flag = True
            self._curbar_ctx = None
            p = self._proc
        if p is not None and p.poll() is None:
            STATE.log("⚠ 正在中止当前任务…", "err")
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **_no_window_kwargs(),
                    )
                else:
                    p.terminate()
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            return {"ok": True, "stopped": True}
        return {"ok": True, "stopped": False}

    def _run_worker(self, argv: list[str], tag: str) -> None:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        captured: list[str] = []
        exit_code = -1
        err_msg = ""
        try:
            proc = subprocess.Popen(
                argv,
                cwd=APP_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **_no_window_kwargs(),
            )
            with self._lock:
                self._proc = proc
            assert proc.stdout is not None
            for raw in proc.stdout:
                ln = raw.rstrip("\r\n")
                captured.append(ln)
                if ln.startswith(("@@JSON@@", "@@LOSSBARALL@@", "@@CURBAR@@", "@@TEMPS@@")):
                    continue
                lvl = ""
                if any(k in ln for k in ("[ERR]", "!!", "Traceback", "Error:", "Exception:")):
                    lvl = "err"
                elif any(k in ln for k in ("[OK]", "✔", "完成")):
                    lvl = "ok"
                STATE.log(ln, lvl)
            exit_code = proc.wait()
        except Exception as exc:
            err_msg = str(exc)
            STATE.log(f"!! 启动子进程失败: {exc}", "err")
        finally:
            with self._lock:
                self._proc = None

        stopped = self._stop_flag
        if stopped:
            err_msg = "任务已中止"
            STATE.log("■ 任务已被用户中止", "err")
        elif exit_code != 0 and not err_msg:
            err_msg = f"返回码 {exit_code}（详见日志）"
            STATE.log(f"✗ 任务失败（返回码 {exit_code}）", "err")

        chained = False
        if not stopped and exit_code == 0:
            chained = self._on_success(tag, captured)
        elif not stopped:
            self._on_failure(tag, captured, exit_code)

        if not chained:
            with STATE.lock:
                STATE.task.update(
                    {
                        "running": False,
                        "elapsed": round(time.time() - STATE.task["started_at"], 1),
                        "exit_code": exit_code,
                        "error": err_msg,
                        "finished": True,
                    }
                )
            STATE.bump()

    @staticmethod
    def _extract_marker(lines: list[str], prefix: str) -> dict[str, Any] | None:
        raw = None
        for ln in lines:
            if ln.startswith(prefix):
                raw = ln[len(prefix) :]
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception as exc:
            STATE.log(f"!! {prefix} JSON 解析失败: {exc}", "err")
            return None

    def _on_failure(self, tag: str, lines: list[str], code: int) -> None:
        d = self._extract_marker(lines, "@@JSON@@")
        if tag in (
            "matflow",
            "flowcopy",
            "flowclean",
            "flowxfer",
            "flowrot",
            "flowalign",
            "flowcorealign",
            "flowsgnd",
            "flowfind",
            "flowsection",
            "flowct",
            "priall",
        ):
            msg = (d or {}).get("msg") or f"执行失败（返回码 {code}）"
            if tag == "flowct" and msg == "没有 section":
                msg = "没有找到 section，请先完成前置流程「⑩ 按体积开 section」"
            with STATE.lock:
                STATE.flow["steps"][tag] = {"ok": False, "msg": f"✗ {msg}", "data": d}
        if tag in ("curbar_scan", "curbarsec", "curbar"):
            self._curbar_ctx = None

    def _on_success(self, tag: str, lines: list[str]) -> bool:
        if tag in ("scan", "curbar_scan"):
            d = self._extract_marker(lines, "@@JSON@@")
            if d:
                self._apply_scan(d)
            if tag == "curbar_scan" and self._curbar_ctx:
                return self._curbar_decide()
            return False

        if tag == "curbarsec":
            return self._curbar_after_sections(lines)

        if tag == "curbar":
            d = self._extract_marker(lines, "@@CURBAR@@")
            if d:
                self._apply_curbar(d)
            self._curbar_ctx = None
            return False

        if tag == "barall":
            d = self._extract_marker(lines, "@@LOSSBARALL@@")
            if d:
                self._apply_barall(d)
            return False

        if tag in ("temp", "readtemp"):
            d = self._extract_marker(lines, "@@TEMPS@@")
            if d is not None:
                with STATE.lock:
                    STATE.temps = dict(d)
                STATE.log(f"✔ 已读取 {len(d)} 个实体温度", "ok")
            if tag == "temp":
                STATE.log("（自动刷新扫描结果）", "info")
                self._launch_scan(allow_chain=True)
                return True
            return False

        if tag in ("projlist", "flowlist", "flow3list"):
            d = self._extract_marker(lines, "@@JSON@@")
            if d:
                raw_projs = d.get("projects") or []
                norm_projs = []
                for item in raw_projs:
                    if not isinstance(item, dict):
                        continue
                    pname = str(item.get("project") or item.get("name") or "")
                    row = dict(item)
                    row["project"] = pname
                    row["name"] = pname
                    norm_projs.append(row)
                with STATE.lock:
                    STATE.flow["projects"] = norm_projs
                STATE.log(f"✔ 读取到 {len(norm_projs)} 个打开的工程", "ok")
            return False

        if tag in (
            "matflow",
            "flowcopy",
            "flowclean",
            "flowxfer",
            "flowrot",
            "flowalign",
            "flowcorealign",
            "flowsgnd",
            "flowfind",
            "flowsection",
            "flowct",
            "priall",
        ):
            d = self._extract_marker(lines, "@@JSON@@") or {"ok": True}
            self._apply_flow_step(tag, d)
            return False

        if tag in AUTO_RESCAN_TAGS:
            STATE.log("（自动刷新扫描结果）", "info")
            self._launch_scan(allow_chain=True)
            return True

        return False

    def _apply_scan(self, d: dict[str, Any]) -> None:
        # 兼容 aedt_gui_backend.py scan 字段名：copper / fplots / sections|sheets / temps
        copper = list(d.get("copper") or [])
        d = dict(d)
        d["objects"] = list(d.get("objects") or copper)
        d["fieldplots"] = list(d.get("fplots") or d.get("fieldplots") or [])
        d["sections"] = list(d.get("sections") or d.get("sheets") or [])
        with STATE.lock:
            STATE.scan = d
            STATE.scanned_at = time.strftime("%H:%M:%S")
            if isinstance(d.get("temps"), dict):
                STATE.temps = {o: d["temps"].get(o) for o in copper}
            # 自动初始化默认求解点
            setups = [str(x) for x in (d.get("setups") or [])]
            varcols = d.get("varcols") or {}
            varsolved = d.get("varsolved") or {}
            varunsolved = set(d.get("varunsolved") or [])
            if setups or varcols:
                setup = setups[0] if setups else "Setup1"
                freqs = [str(x) for x in (varcols.get("Freq") or [])]
                params = [k for k in varcols if k != "Freq"]
                freq_pick = freqs[0] if freqs else ""
                pins: list[list[str]] = []
                if freq_pick:
                    pins.append(["Freq", freq_pick])
                for p in params:
                    vals = [str(v) for v in (varcols.get(p) or [])]
                    sol = [str(v) for v in (varsolved.get(p) or [])]
                    pick = ""
                    for v in vals:
                        if p in varunsolved or (sol and v not in sol):
                            continue
                        pick = v
                        break
                    if not pick and vals:
                        pick = vals[0]
                    if pick:
                        pins.append([p, pick])
                label_parts = [setup] + [f"{k}={v}" for k, v in pins]
                STATE.solve_point = {
                    "setup": setup,
                    "freq": freq_pick,
                    "pins": pins,
                    "label": " · ".join(label_parts),
                }
            else:
                STATE.solve_point = None
        STATE.log(
            f"✔ 扫描完成：{d.get('project', '?')} / {d.get('design', '?')} · "
            f"copper {len(d.get('copper') or [])} · 剖面 {len(d.get('sections') or [])} · "
            f"表达式 {len(d.get('expressions') or [])}",
            "ok",
        )

    def _apply_barall(self, d: dict[str, Any]) -> None:
        pool = {str(k): float(v) for k, v in (d.get("pool") or {}).items()}
        points = [str(x) for x in (d.get("points") or [])]
        series = {str(k): list(v) for k, v in (d.get("series") or {}).items()}
        with STATE.lock:
            STATE.bar_cache = {
                "ready": True,
                "report": str(d.get("report") or ""),
                "project": str(d.get("project") or ""),
                "design": str(d.get("design") or ""),
                "sweep": str(d.get("sweep") or "?"),
                "freq": d.get("freq"),
                "points": points,
                "series": series,
                "pool": pool,
                "selected_point": 0 if points else None,
            }
        STATE.log(
            f"✔ 总报表缓存就绪：{len(pool)} 个 OhmicLoss_* 表达式，{len(points)} 个求解点",
            "ok",
        )

    def _apply_curbar(self, d: dict[str, Any]) -> None:
        pool = d.get("pool") or {}
        if not pool:
            STATE.log("!! 没有取到任何剖面电流", "err")
            return
        labels = sorted(pool.keys(), key=lambda k: -abs(float(pool[k].get("rms") or 0)))
        rms = [abs(float(pool[k].get("rms") or 0)) for k in labels]
        peak = [abs(float(pool[k].get("peak") or 0)) for k in labels]
        mx = max(rms) if rms else 0.0
        warnings: list[str] = []
        for lab, val in zip(labels, rms):
            if mx > 0 and val < 0.01 * mx:
                w = f"{lab} 的 Irms={val:.4g} A 仅最大值的 {val / mx * 100:.2f}%（剖切面方向可能选错）"
                warnings.append(w)
                STATE.log(f"!! 方向自检告警: {w}", "err")
        with STATE.lock:
            STATE.cur_bar = {
                "ready": True,
                "labels": labels,
                "rms": rms,
                "peak": peak,
                "project": str(d.get("project") or ""),
                "design": str(d.get("design") or ""),
                "setup": str(d.get("setup") or ""),
                "warnings": warnings,
            }
        STATE.log(f"✔ 电流柱状图：{len(labels)} 个剖面，ΣIrms = {sum(rms):.6g} A", "ok")

    def _apply_flow_step(self, tag: str, d: dict[str, Any]) -> None:
        ok = bool(d.get("ok", True))
        msg = ""
        with STATE.lock:
            if tag == "matflow":
                if ok:
                    t_total = d.get("t")
                    if t_total is None:
                        t_total = float(d.get("t_air") or 0) + float(d.get("t_copper") or 0)
                    msg = f"✔ 材质往返完成：{d.get('n', 0)} 个铜件（{float(t_total):.1f} s）"
                else:
                    msg = f"✗ {d.get('msg', '材质往返失败')}"
            elif tag == "flowcopy":
                if ok:
                    proj = str(d.get("project") or "")
                    des = str(d.get("design") or "")
                    STATE.flow["tgt_project"] = proj
                    STATE.flow["tgt_design"] = des
                    if proj and des:
                        for item in STATE.flow.get("projects") or []:
                            if (item.get("project") or item.get("name")) == proj:
                                designs = item.setdefault("designs", [])
                                if not any(x.get("name") == des for x in designs):
                                    designs.append(
                                        {
                                            "name": des,
                                            "designtype": "Maxwell 3D",
                                            "soltype": "",
                                        }
                                    )
                                break
                    msg = f"✔ 已复制为 {des}（{float(d.get('t') or 0):.1f} s）"
                else:
                    msg = f"✗ {d.get('msg', '复制失败')}"
            elif tag == "flowclean":
                if ok:
                    kept = str(d.get("kept") or d.get("keep") or "")
                    deleted = (
                        d.get("n_deleted")
                        if d.get("n_deleted") is not None
                        else d.get("deleted", 0)
                    )
                    if kept:
                        STATE.flow["keep_via"] = kept
                    msg = f"✔ 保留定位孔 {kept or '-'}，删除 {deleted} 个 copper（{float(d.get('t') or 0):.1f} s）"
                else:
                    msg = f"✗ {d.get('msg', '清理失败')}"
            elif tag == "flowxfer":
                n_copied = (
                    d.get("n_new")
                    if d.get("n_new") is not None
                    else (d.get("n_src") if d.get("n_src") is not None else d.get("n", 0))
                )
                n_total = d.get("n_copper")
                extra = f"（目标现有 {n_total} 个）" if n_total is not None else ""
                msg = (
                    f"✔ 已复制 {n_copied} 个铜件到目标设计{extra}"
                    if ok
                    else f"✗ {d.get('msg', '复制绕组铜失败')}"
                )
            elif tag == "flowrot":
                msg = (
                    f"✔ 已绕 Z 轴旋转 {d.get('angle', '-90deg')}，共 {d.get('n', 0)} 个铜件（{float(d.get('t') or 0):.1f} s）"
                    if ok
                    else f"✗ {d.get('msg', '旋转失败')}"
                )
            elif tag == "flowalign":
                delta = d.get("d")
                if isinstance(delta, (list, tuple)) and len(delta) == 3:
                    dx, dy, dz = float(delta[0]), float(delta[1]), float(delta[2])
                else:
                    dx = float(d.get("dx") or 0)
                    dy = float(d.get("dy") or 0)
                    dz = float(d.get("dz") or 0)
                err = float(d.get("err") or 0)
                msg = (
                    f"✔ 已对齐定位孔：平移 {d.get('n', 0)} 个对象，Δ=({dx:+.4f}, {dy:+.4f}, {dz:+.4f}) mm，偏差 {err:.6f} mm"
                    if ok
                    else f"✗ {d.get('msg', '对齐失败')}"
                )
            elif tag == "flowcorealign":
                if ok:
                    nm, ng, ns = d.get("n_moved", 0), d.get("n_groups", 0), d.get("n_solids", 0)
                    nc, nsc = d.get("n_cloned", 0), d.get("n_solids_cloned", 0)
                    dt = float(d.get("t") or 0)
                    me = float(d.get("max_err") or 0)
                    if nc > 0 and nm > 0:
                        msg = f"✔ 已自动复制 {nc} 组（{nsc} 实体）并对齐 {nm} 组（{ns} 实体），共 {ng} 组，最大偏差 {me:.6f} mm（{dt:.1f} s）"
                    elif nc > 0:
                        msg = f"✔ 已自动复制并对齐其余 {nc}/{ng} 组磁芯（新增 {nsc} 个实体，最大偏差 {me:.6f} mm，{dt:.1f} s）"
                    elif nm == 0:
                        msg = f"✔ 全部 {ng} 组磁芯已对齐（无需移动，{dt:.1f} s）"
                    else:
                        msg = f"✔ 已对齐其余 {nm}/{ng} 组磁芯（移动 {ns} 个实体，最大偏差 {me:.6f} mm，{dt:.1f} s）"
                else:
                    msg = f"✗ {d.get('msg', '磁芯对齐失败')}"
            elif tag == "flowsgnd":
                msg = (
                    f"✔ 已删除 {d.get('n', 0)} 个 SGND copper，剩余 {d.get('left', 0)} 个"
                    if ok
                    else f"✗ {d.get('msg', '删除失败')}"
                )
            elif tag == "flowfind":
                msg = (
                    f"✔ 参照 {d.get('ref')} 体积 {d.get('vol', 0):.4f} mm³，同类 {d.get('n', 0)} 个"
                    if ok
                    else f"✗ {d.get('msg', '查找失败')}"
                )
            elif tag == "flowsection":
                msg = (
                    f"✔ 新开 {d.get('n_sec', 0)} 片 section（偏移 {d.get('offset', 0):.4f} mm），全设计共 {d.get('n_all', 0)} 片"
                    if ok
                    else f"✗ 开 section 失败（{d.get('fails', '?')} 组）"
                )
            elif tag == "flowct":
                msg = (
                    f"✔ 加 {d.get('n', 0)} 个 Coil Terminal：X>0 {d.get('n_pos', 0)} 个 → {d.get('wpos')}，X<0 {d.get('n_neg', 0)} 个 → {d.get('wneg')}"
                    if ok
                    else f"✗ {d.get('msg', '加端子失败')}"
                )
            elif tag == "priall":
                msg = (
                    f"✔ 完成：{d.get('n_tool', 0)} 根铜柱 + {len(d.get('terminals') or [])} 个端子，半高 z={d.get('sect_z', 0):.4f}，归组 {d.get('wpos')} / {d.get('wneg')}"
                    if ok
                    else f"✗ 原边全流程失败：{d.get('msg', '见日志')}"
                )
            STATE.flow["steps"][tag] = {"ok": ok, "msg": msg, "data": d}
        if msg:
            STATE.log(msg, "ok" if ok else "err")

    # ---- 电流柱状图辅助 ----
    @staticmethod
    def _cur_section_of(obj: str) -> tuple[str | None, str | None]:
        with STATE.lock:
            exprs = list(STATE.scan.get("expressions") or [])
        pat = re.compile(
            r"I_sec_" + re.escape(obj) + r"\s*=\s*Integrate\(Surface\(([^)]+)\).*?(Scalar[XYZ])",
            re.I,
        )
        for e in exprs:
            m = pat.search(str(e))
            if m:
                return m.group(1).strip(), m.group(2)
        return None, None

    @staticmethod
    def _existing_section_of(obj: str) -> str | None:
        with STATE.lock:
            secs = list(STATE.scan.get("sections") or [])
        pre = obj + "_Section"
        cands = sorted(str(s) for s in secs if str(s).startswith(pre) and not str(s).startswith("OLD_"))
        if not cands:
            return None
        exact = obj + "_Section1"
        return exact if exact in cands else cands[0]

    def _curbar_decide(self) -> bool:
        ctx = self._curbar_ctx or {}
        objs: list[str] = list(ctx.get("objects") or [])
        plane: str = str(ctx.get("plane") or "YZ")
        save: bool = bool(ctx.get("save", True))
        backup: bool = bool(ctx.get("backup", True))

        items: list[str] = []
        need: list[str] = []
        for o in objs:
            sheet, scalar = self._cur_section_of(o)
            if sheet and scalar:
                items.append(f"{o}:{sheet}:{scalar}")
                continue
            ex = self._existing_section_of(o)
            if ex and PLANE_SCALAR.get(plane):
                items.append(f"{o}:{ex}:{PLANE_SCALAR[plane]}")
            else:
                need.append(o)

        if need:
            STATE.log(f"电流柱状图：{len(need)} 个实体缺剖面 → 先建 Non-model 剖面：{', '.join(need)}", "info")
            ctx["need"] = need
            ctx["ready_items"] = items
            self._curbar_ctx = ctx
            with STATE.lock:
                proj = str(STATE.scan.get("project") or "")
                des = str(STATE.scan.get("design") or "")
            argv = [
                _py_exe(),
                PIPELINE,
                "--objects",
                _arg_or_file(need, "curbarsec"),
                "--plane",
                plane,
                "--no-report",
                "--no-png",
                "--project",
                proj,
                "--design",
                des,
                "--port",
                GRPC_PORT,
            ]
            if not save:
                argv.append("--no-save")
            if not backup:
                argv.append("--no-backup")
            self.start(argv, "curbarsec", allow_chain=True)
            return True

        return self._curbar_launch_irms(items)

    def _curbar_after_sections(self, lines: list[str]) -> bool:
        got: list[str] = []
        for ln in lines:
            m = re.search(r"\[OK\]\s+(I_sec_\w+\s*=\s*Integrate\(Surface\(.+\))", ln)
            if m:
                got.append(m.group(1).strip())
        with STATE.lock:
            byname = {str(e).split("=")[0].strip(): str(e) for e in (STATE.scan.get("expressions") or [])}
            for e in got:
                byname[e.split("=")[0].strip()] = e
            STATE.scan["expressions"] = list(byname.values())
        ctx = self._curbar_ctx or {}
        need = list(ctx.get("need") or [])
        items = list(ctx.get("ready_items") or [])
        for o in need:
            sheet, scalar = self._cur_section_of(o)
            if sheet and scalar:
                items.append(f"{o}:{sheet}:{scalar}")
        return self._curbar_launch_irms(items)

    def _curbar_launch_irms(self, items: list[str]) -> bool:
        if not items:
            STATE.log("!! 没有任何可计算的剖面，详见日志", "err")
            self._curbar_ctx = None
            return False
        with STATE.lock:
            proj = str(STATE.scan.get("project") or "")
            des = str(STATE.scan.get("design") or "")
        argv = [
            _py_exe(),
            BACKEND,
            "irms",
            "--items",
            _arg_or_file(items, "irms"),
            "--project",
            proj,
            "--design",
            des,
            "--port",
            GRPC_PORT,
        ]
        argv += _sel_argv()
        self.start(argv, "curbar", allow_chain=True)
        return True

    # ---- 对外启动封装 ----
    def _launch_scan(self, *, allow_chain: bool = False) -> dict[str, Any]:
        argv = [_py_exe(), BACKEND, "scan", "--port", GRPC_PORT]
        return self.start(argv, "scan", allow_chain=allow_chain)

    def start_scan(self) -> dict[str, Any]:
        return self._launch_scan(allow_chain=False)

    def start_backend(self, subcmd: str, args: list[str], tag: str) -> dict[str, Any]:
        argv = [_py_exe(), BACKEND, subcmd, "--port", GRPC_PORT] + args
        return self.start(argv, tag)

    def start_current_integral(
        self, objects: list[str], plane: str, report: str, save: bool, backup: bool
    ) -> dict[str, Any]:
        if not objects:
            raise RuntimeError("请先将候选实体入栈")
        rep = report.strip() or _auto_name(objects)
        with STATE.lock:
            proj = str(STATE.scan.get("project") or "")
            des = str(STATE.scan.get("design") or "")
        argv = [
            _py_exe(),
            PIPELINE,
            "--objects",
            _arg_or_file(objects, "current"),
            "--plane",
            plane,
            "--report",
            rep,
            "--project",
            proj,
            "--design",
            des,
            "--port",
            GRPC_PORT,
            "--no-png",
        ]
        argv += _sel_argv()
        if not save:
            argv.append("--no-save")
        if not backup:
            argv.append("--no-backup")
        return self.start(argv, "current")

    def start_curbar(
        self, objects: list[str], plane: str, save: bool, backup: bool
    ) -> dict[str, Any]:
        if not objects:
            raise RuntimeError("请先将候选实体入栈")
        self._curbar_ctx = {
            "objects": list(objects),
            "plane": plane,
            "save": save,
            "backup": backup,
        }
        argv = [_py_exe(), BACKEND, "scan", "--port", GRPC_PORT]
        return self.start(argv, "curbar_scan")


RUNNER = ProcessRunner()
