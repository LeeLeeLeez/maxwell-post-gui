"""MaxwellPost —— 本地 Web 服务（API + OinkUI 前端托管）。

界面采用与 Altium Clearance Guard 同款 React 18 + Vite + TypeScript + oink-ui，
底层全部 AEDT / 计算逻辑零改动，原样复用 aedt_gui_backend.py / current_integral_pipeline.py / indcalc_core.py。

    python server.py                 # 默认 127.0.0.1:8771，自动开浏览器
    python server.py --no-browser --port 8771
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import posixpath
import socket
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# pythonw 启动时 sys.stdout / sys.stderr 可能是 None
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from api import dialog_service, matrix_service  # noqa: E402
from api.runner_service import RUNNER, _arg_or_file, _sel_argv  # noqa: E402
from api.store import APP_DIR, STATE, icon_path, save_cfg, web_dist  # noqa: E402

DEFAULT_PORT = 8771
DEFAULT_HOST = "127.0.0.1"

_SERVER: list = []


# ---------------------------------------------------------------- 通用 / 系统
def _h_health(h, q, body):
    return {"ok": True, "app": "MaxwellPost", "version": "3.0"}


def _h_shutdown(h, q, body):
    def _stop():
        time.sleep(0.2)
        if _SERVER:
            try:
                _SERVER[0].shutdown()
            except Exception:
                pass

    threading.Thread(target=_stop, daemon=True).start()
    return {"ok": True, "shutdown": True}


def _h_status(h, q, body):
    with STATE.lock:
        task = dict(STATE.task)
        if task.get("running") and task.get("started_at"):
            task["elapsed"] = round(time.time() - task["started_at"], 1)
        rev = STATE.revision
    return {
        "ok": True,
        "revision": rev,
        "summary": STATE.summary(),
        "task": task,
        "matrix_available": matrix_service.available(),
    }


def _h_state(h, q, body):
    with STATE.lock:
        return {
            "ok": True,
            "revision": STATE.revision,
            "summary": STATE.summary(),
            "scan": STATE.scan,
            "solve_point": STATE.solve_point,
            "bar_cache": STATE.bar_cache,
            "cur_bar": STATE.cur_bar,
            "temps": STATE.temps,
            "flow": STATE.flow,
        }


def _h_logs(h, q, body):
    since = int((q.get("since") or ["0"])[0] or "0")
    with STATE.lock:
        items = [x for x in STATE.logs if x["id"] > since]
        last_id = STATE.logs[-1]["id"] if STATE.logs else since
    return {"ok": True, "logs": items, "last_id": last_id}


def _h_logs_clear(h, q, body):
    STATE.clear_logs()
    return {"ok": True}


def _h_config_save(h, q, body):
    py = str((body or {}).get("python") or "").strip()
    if not py:
        raise ValueError("Python 路径不能为空")
    with STATE.lock:
        STATE.cfg["python"] = py
        save_cfg(STATE.cfg)
    STATE.log(f"✔ 已保存 PyAEDT 解释器：{py}", "ok")
    STATE.bump()
    return {"ok": True, "python": py, "exists": os.path.isfile(py)}


def _h_solve_point_set(h, q, body):
    b = body or {}
    with STATE.lock:
        STATE.solve_point = b.get("solve_point")
    STATE.bump()
    return {"ok": True, "solve_point": STATE.solve_point}


def _h_task_stop(h, q, body):
    return RUNNER.stop()


# ---------------------------------------------------------------- 对话框 & 文件
def _h_dialog_open(h, q, body):
    b = body or {}
    kind = str(b.get("kind") or "")
    if kind:
        return dialog_service.open_by_type(kind)
    return dialog_service.ask_open(title=str(b.get("title") or "选择文件"))


def _h_dialog_save(h, q, body):
    b = body or {}
    kind = str(b.get("kind") or "")
    if kind:
        return dialog_service.save_by_type(kind, str(b.get("name") or ""), str(b.get("dir") or ""))
    return dialog_service.ask_save(title=str(b.get("title") or "另存为"))


def _h_reveal(h, q, body):
    return dialog_service.reveal(str((body or {}).get("path") or ""))


def _h_file_read(h, q, body):
    path = str((body or {}).get("path") or "")
    if not path or not os.path.isfile(path):
        raise ValueError(f"文件不存在：{path}")
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    return {"ok": True, "path": path, "text": text}


def _h_file_write(h, q, body):
    b = body or {}
    path = str(b.get("path") or "")
    text = str(b.get("text") or "")
    if not path:
        raise ValueError("路径不能为空")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    STATE.log(f"✔ 已写入文件：{path}", "ok")
    return {"ok": True, "path": path}


def _h_save_png(h, q, body):
    b = body or {}
    path = str(b.get("path") or "")
    data_url = str(b.get("data_url") or "")
    if not path or "," not in data_url:
        raise ValueError("缺少路径或图片数据")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    with open(path, "wb") as f:
        f.write(raw)
    STATE.log(f"✔ 已保存图表 PNG：{path}", "ok")
    return {"ok": True, "path": path}


# ---------------------------------------------------------------- 扫描 & 总览清理
def _h_scan(h, q, body):
    return RUNNER.start_scan()


def _h_delsheets(h, q, body):
    b = body or {}
    objs = list(b.get("objects") or [])
    if not objs:
        raise ValueError("请先将待删除的剖面入栈")
    args = ["--objects", _arg_or_file(objs, "delsheets")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("delsheets", args, "delsheets")


def _h_oldprefix(h, q, body):
    b = body or {}
    objs = list(b.get("objects") or [])
    todo = [o for o in objs if not str(o).startswith("OLD_")]
    if not todo:
        raise ValueError("选中的剖面均已有 OLD_ 前缀")
    args = ["--objects", _arg_or_file(todo, "oldprefix")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("oldprefix", args, "oldprefix")


def _h_dropvars(h, q, body):
    b = body or {}
    names = list(b.get("names") or [])
    if not names:
        raise ValueError("请先将待删除的变量入栈")
    args = ["--names", _arg_or_file(names, "dropvars")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("dropvars", args, "dropvars")


def _h_delreports(h, q, body):
    b = body or {}
    names = list(b.get("names") or [])
    if not names:
        raise ValueError("请先将待删除的报表入栈")
    args = ["--names", _arg_or_file(names, "delreports")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("delreports", args, "delreports")


def _h_delfplots(h, q, body):
    b = body or {}
    names = list(b.get("names") or [])
    if not names:
        raise ValueError("请先将待删除的场图入栈")
    args = ["--names", _arg_or_file(names, "delfplots")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("delfplots", args, "delfplots")


def _h_fplotscale(h, q, body):
    b = body or {}
    names = list(b.get("names") or [])
    if not names:
        raise ValueError("请先将待操作的场图入栈")
    mode = str(b.get("mode") or "limits").strip().lower()
    if mode not in ("limits", "auto"):
        raise ValueError(f"无效的 Scale 模式：{mode}")
    try:
        levels = max(2, int(str(b.get("levels") or "10").strip()))
    except Exception:
        levels = 10
    args = ["--names", _arg_or_file(names, "fplotscale"), "--mode", mode, "--levels", str(levels)]
    if mode == "limits":
        try:
            smin = float(str(b.get("min", "0")).strip() or "0")
            smax = float(str(b.get("max", "")).strip())
        except Exception:
            raise ValueError("Scale Min / Max 参数无效")
        if smax <= smin:
            raise ValueError(f"Scale 上限必须大于下限（Min={smin:g}, Max={smax:g}）")
        args += ["--min", f"{smin:g}", "--max", f"{smax:g}"]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("fplotscale", args, "fplotscale")


# ---------------------------------------------------------------- 仿真后处理
def _h_ohmic(h, q, body):
    b = body or {}
    objs = list(b.get("objects") or [])
    if not objs:
        raise ValueError("请先将候选实体入栈")
    prefix = str(b.get("prefix") or "OhmicLoss_").strip() or "OhmicLoss_"
    args = ["--objects", _arg_or_file(objs, "ohmic"), "--prefix", prefix]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("ohmic", args, "ohmic")


def _h_barloss_all(h, q, body):
    b = body or {}
    with STATE.lock:
        proj = str(STATE.scan.get("project") or "")
        des = str(STATE.scan.get("design") or "")
        setup = str((STATE.solve_point or {}).get("setup") or "")
    args = ["--project", proj, "--design", des]
    if setup:
        args += ["--setup", setup]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("barloss-all", args, "barall")


def _h_current(h, q, body):
    b = body or {}
    return RUNNER.start_current_integral(
        objects=list(b.get("objects") or []),
        plane=str(b.get("plane") or "YZ"),
        report=str(b.get("report") or ""),
        save=bool(b.get("save", True)),
        backup=bool(b.get("backup", True)),
    )


def _h_curbar(h, q, body):
    b = body or {}
    return RUNNER.start_curbar(
        objects=list(b.get("objects") or []),
        plane=str(b.get("plane") or "YZ"),
        save=bool(b.get("save", True)),
        backup=bool(b.get("backup", True)),
    )


def _h_jplot(h, q, body):
    b = body or {}
    objs = list(b.get("objects") or [])
    if not objs:
        raise ValueError("请先将候选实体入栈")
    types = []
    if b.get("mag", True):
        types.append("Mag")
    if b.get("vector", True):
        types.append("Vector")
    if not types:
        raise ValueError("请至少勾选 Mag_J 或 Vector_J 之一")
    phase = str(b.get("phase") or "90deg").strip() or "90deg"
    args = [
        "--objects",
        _arg_or_file(objs, "jplot"),
        "--types",
        ",".join(types),
        "--phase",
        phase,
    ]
    if b.get("surface_only", True):
        args.append("--surface-only")
    if b.get("use_scale", False):
        try:
            smin = float(str(b.get("scale_min", "0")).strip() or "0")
            smax = float(str(b.get("scale_max", "")).strip())
            slvl = max(2, int(str(b.get("scale_levels", "10")).strip() or "10"))
        except Exception:
            raise ValueError("Scale 参数无效，请检查 Min / Max / 色阶")
        if smax <= smin:
            raise ValueError(f"Scale 上限必须大于下限（Min={smin:g}, Max={smax:g}）")
        args += ["--scale-min", f"{smin:g}", "--scale-max", f"{smax:g}", "--scale-levels", str(slvl)]
    vpreset = str(b.get("view_preset") or "").strip().lower()
    if vpreset in ("top_zm90", "top"):
        args += ["--view-preset", vpreset]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("jplot", args, "jplot")


def _h_vieworient(h, q, body):
    b = body or {}
    preset = str(b.get("preset") or "top_zm90").strip().lower()
    if preset not in ("top_zm90", "top"):
        raise ValueError(f"不支持的视图预设：{preset}")
    args = ["--preset", preset]
    if not b.get("fit", True):
        args.append("--no-fit")
    return RUNNER.start_backend("vieworient", args, "vieworient")


def _h_temp_read(h, q, body):
    b = body or {}
    objs = list(b.get("objects") or [])
    if not objs:
        raise ValueError("请先将实体入栈")
    args = ["--objects", _arg_or_file(objs, "readtemp"), "--read-only"]
    return RUNNER.start_backend("temp", args, "readtemp")


def _h_temp_set(h, q, body):
    b = body or {}
    objs = list(b.get("objects") or [])
    if not objs:
        raise ValueError("请先将实体入栈")
    temp_val = float(b.get("temp"))
    args = [
        "--objects",
        _arg_or_file(objs, "temp"),
        "--temp",
        f"{temp_val:g}",
        "--dep",
        "1" if b.get("dep", True) else "0",
        "--feedback",
        "1" if b.get("feedback", False) else "0",
    ]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("temp", args, "temp")


# ---------------------------------------------------------------- Winding 管理
def _h_mkwindings(h, q, body):
    b = body or {}
    specs = list(b.get("specs") or [])
    if not specs:
        raise ValueError("Winding 列表为空")
    args = ["--specs", _arg_or_file(specs, "mkwindings", sep=";")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("mkwindings", args, "mkwindings")


def _h_delwindings(h, q, body):
    b = body or {}
    names = list(b.get("names") or [])
    if not names:
        raise ValueError("请先将待删除的 Winding 入栈")
    args = ["--names", _arg_or_file(names, "delwindings")]
    if not b.get("save", True):
        args.append("--no-save")
    return RUNNER.start_backend("delwindings", args, "delwindings")


# ---------------------------------------------------------------- PCB 绕组导入全流程
def _h_flow_projlist(h, q, body):
    tag = str((body or {}).get("tag") or "projlist")
    return RUNNER.start_backend("projlist", [], tag)


def _h_flow_set(h, q, body):
    b = body or {}
    with STATE.lock:
        for k in ("src_project", "src_design", "tgt_project", "tgt_design", "keep_via"):
            if k in b:
                STATE.flow[k] = str(b[k] or "")
    STATE.bump()
    return {"ok": True, "flow": STATE.flow}


def _h_flow_matflow(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少「绕组设计（源）」：请先完成前置流程「① 选择 PCB 绕组源设计」")
    args = ["--project", p, "--design", d]
    if b.get("save", True):
        args.append("--save")
    return RUNNER.start_backend("matflow", args, "matflow")


def _h_flow_copy(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少待复制的设计：请先完成前置流程「③ 读取设计列表」并在表格中点击「选为待复制目标」")
    return RUNNER.start_backend("flowcopy", ["--project", p, "--design", d, "--save"], "flowcopy")


def _h_flow_clean(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先完成前置流程「③ 读取设计列表」并在顶部选择目标设计，或先执行「④ 复制设计」")
    return RUNNER.start_backend(
        "flowclean", ["--project", p, "--design", d, "--keep", "@sel"], "flowclean"
    )


def _h_flow_xfer(h, q, body):
    b = body or {}
    sp, sd = str(b.get("src_project") or ""), str(b.get("src_design") or "")
    tp, td = str(b.get("project") or ""), str(b.get("design") or "")
    if not (sp and sd) and not (tp and td):
        raise ValueError("缺少「绕组设计（源）」和「目标设计」：请先完成前置流程「① 绕组设计选择」与「③ 读取设计列表」（或「④ 复制设计」）")
    if not (sp and sd):
        raise ValueError("缺少「绕组设计（源）」：请先完成前置流程「① 绕组设计选择」，或在顶部「绕组设计（源）」下拉框中选择")
    if not (tp and td):
        raise ValueError("缺少「目标设计」：请先完成前置流程「③ 读取设计列表」选择目标设计，或先执行「④ 复制设计」")
    return RUNNER.start_backend(
        "flowxfer",
        ["--src-project", sp, "--src-design", sd, "--project", tp, "--design", td],
        "flowxfer",
    )


def _h_flow_rot(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    keep = str(b.get("keep") or "").strip()
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先完成前置流程「③ 读取设计列表」选择目标设计（或先执行「④ 复制设计」）")
    if keep:
        with STATE.lock:
            STATE.flow["keep_via"] = keep
    return RUNNER.start_backend(
        "flowrot", ["--project", p, "--design", d, "--keep", keep, "--angle=-90deg"], "flowrot"
    )


def _h_flow_align(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    keep = str(b.get("keep") or "").strip()
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先完成前置流程「③ 读取设计列表」选择目标设计（或先执行「④ 复制设计」）")
    if not keep:
        raise ValueError("缺少「目标定位孔」：请先完成前置流程「⑤ 读取选中并清理」获取目标定位孔，或在顶部「目标定位孔」输入框手动填写对象名后再执行「⑧ 对齐」")
    with STATE.lock:
        STATE.flow["keep_via"] = keep
    return RUNNER.start_backend(
        "flowalign", ["--project", p, "--design", d, "--keep", keep, "--via", "@sel"], "flowalign"
    )


def _h_flow_corealign(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    keep = str(b.get("keep") or "auto").strip() or "auto"
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先完成前置流程「③ 读取设计列表」选择目标设计（或先执行「④ 复制设计」）")
    return RUNNER.start_backend(
        "flowcorealign", ["--project", p, "--design", d, "--keep", keep], "flowcorealign"
    )


def _h_flow_sgnd(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先点击「读取设计列表」选择目标设计（或先在第②页执行「④ 复制设计」）")
    return RUNNER.start_backend(
        "flowsgnd", ["--project", p, "--design", d, "--prefix", "SGND"], "flowsgnd"
    )


def _h_flow_find(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先点击「读取设计列表」选择目标设计（或先在第②页执行「④ 复制设计」）")
    return RUNNER.start_backend(
        "flowfind", ["--project", p, "--design", d, "--tol", "5"], "flowfind"
    )


def _h_flow_section(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    offset = str(b.get("offset") or "auto").strip() or "auto"
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先点击「读取设计列表」选择目标设计（或先在第②页执行「④ 复制设计」）")
    return RUNNER.start_backend(
        "flowsection",
        ["--project", p, "--design", d, "--ref", "@sel", "--tol", "5", "--offset", offset],
        "flowsection",
    )


def _h_flow_ct(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先点击「读取设计列表」选择目标设计（或先在第②页执行「④ 复制设计」）")
    return RUNNER.start_backend(
        "flowct", ["--project", p, "--design", d, "--cond", "1"], "flowct"
    )


def _h_flow_priall(h, q, body):
    b = body or {}
    p, d = str(b.get("project") or ""), str(b.get("design") or "")
    if not (p and d):
        raise ValueError("缺少「目标设计」：请先点击「读取设计列表」选择目标设计（或先在第②页执行「④ 复制设计」）")
    return RUNNER.start_backend(
        "priall",
        [
            "--project",
            p,
            "--design",
            d,
            "--objs",
            "@sel",
            "--plane",
            "ZX",
            "--sect-plane",
            "XY",
            "--cond",
            "1",
            "--wpos",
            "WindingPri_A",
            "--wneg",
            "WindingPri_B",
        ],
        "priall",
    )


# ---------------------------------------------------------------- Matrix 等效
def _h_mx_demo(h, q, body):
    ports = matrix_service.parse_port_blocks(matrix_service.MX_DEMO_PORTS)
    res = matrix_service.compute(matrix_service.MX_DEMO_MATRIX, ports)
    res["matrix_text"] = matrix_service.MX_DEMO_MATRIX
    res["ports"] = ports
    return res


def _h_mx_parse(h, q, body):
    b = body or {}
    return matrix_service.parse_matrix_text(
        str(b.get("text") or ""),
        r_unit=str(b.get("r_unit") or "Ω"),
        l_unit=str(b.get("l_unit") or "µH"),
    )


def _h_mx_parse_ports(h, q, body):
    ports = matrix_service.parse_port_blocks(str((body or {}).get("text") or ""))
    return {"ok": True, "ports": ports}


def _h_mx_ports_text(h, q, body):
    text = matrix_service.ports_to_text(list((body or {}).get("ports") or []))
    return {"ok": True, "text": text}


def _h_mx_compute(h, q, body):
    b = body or {}
    return matrix_service.compute(
        matrix_text=str(b.get("matrix_text") or ""),
        ports=list(b.get("ports") or []),
        r_unit_in=str(b.get("r_unit_in") or "Ω"),
        l_unit_in=str(b.get("l_unit_in") or "µH"),
        r_unit_out=str(b.get("r_unit_out") or "mΩ"),
        l_unit_out=str(b.get("l_unit_out") or "µH"),
        keep_unused_open=bool(b.get("keep_unused_open", True)),
        t_prim=str(b.get("t_prim") or ""),
        t_sec=str(b.get("t_sec") or ""),
    )


def _h_mx_export_csv(h, q, body):
    b = body or {}
    return matrix_service.export_csv(
        path=str(b.get("path") or ""),
        pnames=list(b.get("pnames") or []),
        Lp=list(b.get("Lp") or []),
        Rp=b.get("Rp"),
        l_unit_out=str(b.get("l_unit_out") or "µH"),
        r_unit_out=str(b.get("r_unit_out") or "mΩ"),
    )


def _h_mx_par_files(h, q, body):
    return matrix_service.list_result_par_files()


def _h_mx_par_load(h, q, body):
    b = body or {}
    return matrix_service.load_result_par(
        path=str(b.get("path") or ""),
        point_index=int(b.get("point_index", -1)),
        r_unit=str(b.get("r_unit") or "Ω"),
        l_unit=str(b.get("l_unit") or "µH"),
    )


ROUTES: dict[tuple[str, str], Any] = {
    ("GET", "/api/health"): _h_health,
    ("GET", "/api/status"): _h_status,
    ("GET", "/api/state"): _h_state,
    ("GET", "/api/logs"): _h_logs,
    ("POST", "/api/logs/clear"): _h_logs_clear,
    ("POST", "/api/shutdown"): _h_shutdown,
    ("POST", "/api/config"): _h_config_save,
    ("POST", "/api/solve-point"): _h_solve_point_set,
    ("POST", "/api/task/stop"): _h_task_stop,
    ("POST", "/api/dialog/open"): _h_dialog_open,
    ("POST", "/api/dialog/save"): _h_dialog_save,
    ("POST", "/api/reveal"): _h_reveal,
    ("POST", "/api/file/read"): _h_file_read,
    ("POST", "/api/file/write"): _h_file_write,
    ("POST", "/api/save-png"): _h_save_png,
    ("POST", "/api/scan"): _h_scan,
    ("POST", "/api/delsheets"): _h_delsheets,
    ("POST", "/api/oldprefix"): _h_oldprefix,
    ("POST", "/api/dropvars"): _h_dropvars,
    ("POST", "/api/delreports"): _h_delreports,
    ("POST", "/api/delfplots"): _h_delfplots,
    ("POST", "/api/fplotscale"): _h_fplotscale,
    ("POST", "/api/ohmic"): _h_ohmic,
    ("POST", "/api/barloss-all"): _h_barloss_all,
    ("POST", "/api/current"): _h_current,
    ("POST", "/api/curbar"): _h_curbar,
    ("POST", "/api/jplot"): _h_jplot,
    ("POST", "/api/vieworient"): _h_vieworient,
    ("POST", "/api/temp/read"): _h_temp_read,
    ("POST", "/api/temp/set"): _h_temp_set,
    ("POST", "/api/windings/create"): _h_mkwindings,
    ("POST", "/api/windings/delete"): _h_delwindings,
    ("POST", "/api/flow/projlist"): _h_flow_projlist,
    ("POST", "/api/flow/set"): _h_flow_set,
    ("POST", "/api/flow/matflow"): _h_flow_matflow,
    ("POST", "/api/flow/copy"): _h_flow_copy,
    ("POST", "/api/flow/clean"): _h_flow_clean,
    ("POST", "/api/flow/xfer"): _h_flow_xfer,
    ("POST", "/api/flow/rot"): _h_flow_rot,
    ("POST", "/api/flow/align"): _h_flow_align,
    ("POST", "/api/flow/corealign"): _h_flow_corealign,
    ("POST", "/api/flow/sgnd"): _h_flow_sgnd,
    ("POST", "/api/flow/find"): _h_flow_find,
    ("POST", "/api/flow/section"): _h_flow_section,
    ("POST", "/api/flow/ct"): _h_flow_ct,
    ("POST", "/api/flow/priall"): _h_flow_priall,
    ("POST", "/api/matrix/demo"): _h_mx_demo,
    ("POST", "/api/matrix/parse"): _h_mx_parse,
    ("POST", "/api/matrix/parse-ports"): _h_mx_parse_ports,
    ("POST", "/api/matrix/ports-text"): _h_mx_ports_text,
    ("POST", "/api/matrix/compute"): _h_mx_compute,
    ("POST", "/api/matrix/export-csv"): _h_mx_export_csv,
    ("GET", "/api/matrix/par-files"): _h_mx_par_files,
    ("POST", "/api/matrix/par-load"): _h_mx_par_load,
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send_json(self, code: int, obj: Any) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, code: int, data: bytes, ctype: str, cache: str = "no-cache") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _dispatch_api(self, method: str) -> None:
        parsed = urlparse(self.path)
        fn = ROUTES.get((method, parsed.path))
        if fn is None:
            self._send_json(404, {"ok": False, "error": f"未知接口：{method} {parsed.path}"})
            return
        body = None
        if method in ("POST", "PUT"):
            ln = int(self.headers.get("Content-Length") or "0")
            if ln > 0:
                raw = self.rfile.read(ln)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": f"JSON 解析失败：{exc}"})
                    return
        q = parse_qs(parsed.query)
        try:
            res = fn(self, q, body)
            self._send_json(200, res)
        except Exception as exc:
            traceback.print_exc()
            self._send_json(400, {"ok": False, "error": str(exc)})

    def _serve_static(self) -> None:
        parsed = urlparse(self.path)
        rel = unquote(parsed.path).lstrip("/")
        if rel == "favicon.ico":
            ico = icon_path()
            if os.path.isfile(ico):
                with open(ico, "rb") as f:
                    self._send_bytes(200, f.read(), "image/x-icon", "public, max-age=86400")
                return
        dist = web_dist()
        if not os.path.isdir(dist):
            self._send_bytes(
                503,
                "前端尚未构建，请在 web/ 目录运行 npm run build。".encode("utf-8"),
                "text/plain; charset=utf-8",
            )
            return
        norm = posixpath.normpath("/" + (rel or "index.html")).lstrip("/")
        fp = os.path.join(dist, norm.replace("/", os.sep))
        if not os.path.abspath(fp).startswith(os.path.abspath(dist)):
            self._send_json(403, {"ok": False, "error": "禁止访问"})
            return
        if not os.path.isfile(fp):
            fp = os.path.join(dist, "index.html")
        ctype, _ = mimetypes.guess_type(fp)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith(("text/", "application/javascript", "application/json")):
            ctype += "; charset=utf-8"
        cache = "public, max-age=31536000, immutable" if "/assets/" in ("/" + norm) else "no-cache"
        with open(fp, "rb") as f:
            self._send_bytes(200, f.read(), ctype, cache)

    def do_GET(self) -> None:
        if self.path.startswith("/api/"):
            self._dispatch_api("GET")
        else:
            self._serve_static()

    def do_POST(self) -> None:
        if self.path.startswith("/api/"):
            self._dispatch_api("POST")
        else:
            self._send_json(405, {"ok": False, "error": "Method Not Allowed"})

    def do_PUT(self) -> None:
        if self.path.startswith("/api/"):
            self._dispatch_api("PUT")
        else:
            self._send_json(405, {"ok": False, "error": "Method Not Allowed"})


def _port_open(host: str, port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def _open_app_window(url: str) -> None:
    """优先用 Edge --app= 独立窗口打开（无地址栏、无标签页，像原生软件）；失败则回退默认浏览器。"""
    import subprocess

    profile = os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
        "MaxwellPostApp",
    )
    for edge in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if os.path.isfile(edge):
            try:
                subprocess.Popen([edge, f"--app={url}", f"--user-data-dir={profile}"])
                return
            except Exception:
                pass
    webbrowser.open(url)


def main() -> int:
    ap = argparse.ArgumentParser(description="MaxwellPost 本地 Web 服务（OinkUI）")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    url = f"http://{args.host}:{args.port}/"
    if _port_open(args.host, args.port):
        print(f"[MaxwellPost] 服务已在运行：{url}")
        if not args.no_browser:
            _open_app_window(url)
        return 0

    dialog_service.start()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    _SERVER.clear()
    _SERVER.append(httpd)
    print(f"[MaxwellPost] 服务已启动：{url}")
    if not args.no_browser:
        threading.Timer(0.35, lambda: _open_app_window(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
