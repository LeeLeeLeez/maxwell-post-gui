# -*- coding: utf-8 -*-
"""
aedt_gui_backend.py —— aedt_gui.py 的后端（跑在带 PyAEDT 的 venv 里）

子命令:
    scan                        扫描【当前激活的设计】，最后输出一行
                                @@JSON@@{...}  供 GUI 解析
    ohmic  --objects a,b,c      对指定 copper 实体建 OhmicLoss_* 场计算器变量
    jplot  --objects a,b,c      对指定实体建 J 场图（Mag/Vector），名=实体名
    temp   --objects a,b,c      对指定实体执行 Set Object Temperature；
                                加 --read-only 只读取当前温度（不赋值不保存）
    dropvars --names a,b,c      删除场计算器命名表达式（只删表达式，不动几何）
    delsheets --objects a,b,c   删除剖面/片体（仅 Sheets/Non Model 组，不碰 Solids）
    oldprefix --objects a,b,c   给片体加 OLD_ 前缀（改名不删除；已带前缀跳过）
    delreports --names a,b       删除报表（ReportSetup.DeleteReports）
    delfplots  --names a,b       删除场图（FieldsReporter.DeleteFieldPlot）
    barloss-all                 一次性读取场计算器全部 OhmicLoss_* 表达式
                                （PyAEDT get_solution_data，X=Freq 自动回退
                                Phase；坑 #46）+ 建/复用总报表 LossBar_All
                                （存在即复用，绝不重建），
                                输出 @@LOSSBARALL@@{pool...} 供 GUI 缓存；
                                之后入栈实体出图纯 GUI 本地，零 AEDT 交互
    irms   --items a:Sec_a_Section1:ScalarY,...
                                场计算器 Integrate(Surface(片),
                                CmplxMag(Scalar?(<Jx,Jy,Jz>))) = 电流【峰值】，
                                有效值 = 峰值/sqrt(2)；全程在 AEDT 内部
                                IronPython 完成（CalculatorWrite → .fld），
                                不建报表、不建命名表达式、不动几何，
                                输出 @@CURBAR@@{...}
    mats                        列出设计里出现的所有材料及实体数（调试用）

铁律:
  * 只操作【当前激活的工程/设计】—— 不切工程、不切坐标系（用户已选好）
  * ohmic 不改几何、不动网格、不影响结果
  * ohmic 走 AEDT 内部 IronPython 批处理（gRPC 封送坑 #36：
    EnterVol 之类带变体的调用在 gRPC 下不稳，用 RunScript 绕开）
  * 几何类操作（剖面）一律 Non-model —— 见 current_integral_pipeline.py
"""
import argparse
import json
import math
import mmap
import os
import re
import sys
import tempfile
import time

from aedt_env import (connect, disconnect, get_design, open_design,
                        GRPC_PORT)
from section_cs import (obj_map, model_flag, exprs, drop_var,
                        snap_results, diff_results)

# ---------------------------------------------------------------- IronPython
# 在 AEDT 内部执行的 IronPython 2.7 脚本模板。
# 注意：AEDT 内的 IronPython 不受 gRPC 封送问题影响（坑 #36/#42 都是 gRPC 侧的问题）。
OHMIC_TEMPLATE = r'''# -*- coding: utf-8 -*-
OUT = r"__OUT__"
OBJS = __OBJS__
PREFIX = "__PREFIX__"

_LOGF = open(OUT, "w")

def safe(v):
    try:
        s = str(v)
    except Exception:
        return "<unprintable>"
    s = s.replace("\x00", "")
    return "".join(ch if ord(ch) < 128 else "?" for ch in s)

def log(s):
    _LOGF.write(safe(s) + "\n")
    _LOGF.flush()

log("=== OHMIC BATCH START ===")
try:
    oDesktop.RestoreWindow()
    oProject = oDesktop.GetActiveProject()
    # AEDT 内部（非 gRPC）：GetActiveDesign 可靠；仍加一层兜底
    oDesign = None
    try:
        oDesign = oProject.GetActiveDesign()
    except Exception:
        oDesign = None
    if oDesign is None:
        kids = list(oProject.GetChildNames())
        if kids:
            oDesign = oProject.GetChildObject(kids[0])
    if oDesign is None:
        raise RuntimeError("拿不到设计对象")
    log("design: " + safe(oDesign.GetName()))
    oFR = oDesign.GetModule("FieldsReporter")

    ok = 0
    fail = 0
    for obj in OBJS:
        varname = PREFIX + obj
        try:
            oFR.CalcStack("clear")
            oFR.EnterQty("OhmicLoss")
            oFR.EnterVol(obj)
            oFR.CalcOp("Integrate")
            oFR.AddNamedExpression(varname, "Fields")
            ok += 1
            log("  OK   " + varname)
        except Exception as e:
            fail += 1
            log("  FAIL " + safe(obj) + " -> " + safe(e)[:120])

    log("batch ok=%d fail=%d" % (ok, fail))
except Exception as e:
    log("!! ERR: " + safe(type(e).__name__) + " : " + safe(e))
log("=== OHMIC BATCH DONE ===")
try:
    _LOGF.close()
except Exception:
    pass
'''

OHMIC_OUT = os.path.join(tempfile.gettempdir(), "aedt_gui_ohmic_out.txt")
OHMIC_PY = os.path.join(tempfile.gettempdir(), "aedt_gui_ohmic.py")
OHMIC_CLC = os.path.join(tempfile.gettempdir(), "aedt_gui_ohmic.clc")

# 方案 A：通过 .clc 文件 + LoadNamedExpressions 一次性批量导入全部 OhmicLoss_* 表达式
# 取代逐个调 5 次 COM（O(N^2) 刷新），实测 N=100 提速 >10x，且不改几何/不动网格。
OHMIC_CLC_TEMPLATE = r"""# -*- coding: utf-8 -*-
import time
OUT = r"__OUT__"
CLC = r"__CLC__"
NAMES = __NAMES__

def safe(v):
    try:
        s = str(v)
    except Exception:
        return "<unprintable>"
    s = s.replace("\x00", "")
    o = ""
    for ch in s:
        o += ch if ord(ch) < 128 else "?"
    return o

f = open(OUT, "w")
try:
    oDesktop.RestoreWindow()
    oProject = oDesktop.GetActiveProject()
    oDesign = None
    try:
        oDesign = oProject.GetActiveDesign()
    except Exception:
        oDesign = None
    if oDesign is None:
        kids = list(oProject.GetChildNames())
        if kids:
            oDesign = oProject.GetChildObject(kids[0])
    if oDesign is None:
        raise RuntimeError("no active design")
    oFR = oDesign.GetModule("FieldsReporter")
    t0 = time.time()
    oFR.LoadNamedExpressions(CLC, "Fields", NAMES)
    dt = time.time() - t0
    f.write("CLC_OK count=%d dt=%.3f\n" % (len(NAMES), dt))
except Exception as e:
    f.write("CLC_ERR: " + safe(type(e).__name__) + " : " + safe(e) + "\n")
f.close()
"""

DROP_TEMPLATE = r"""# -*- coding: utf-8 -*-
OUT = r"__OUT__"
NAMES = __NAMES__

def safe(v):
    try:
        s = str(v)
    except Exception:
        return "<unprintable>"
    s = s.replace("\x00", "")
    o = ""
    for ch in s:
        o += ch if ord(ch) < 128 else "?"
    return o

_LOGF = open(OUT, "w")

def log(s):
    _LOGF.write(safe(s) + "\n")
    _LOGF.flush()

log("=== DROP BATCH START ===")
try:
    oDesktop.RestoreWindow()
    oProject = oDesktop.GetActiveProject()
    oDesign = None
    try:
        oDesign = oProject.GetActiveDesign()
    except Exception:
        oDesign = None
    if oDesign is None:
        kids = list(oProject.GetChildNames())
        if kids:
            oDesign = oProject.GetChildObject(kids[0])
    if oDesign is None:
        raise RuntimeError("拿不到设计对象")
    log("design: " + safe(oDesign.GetName()))
    oFR = oDesign.GetModule("FieldsReporter")

    fn = None
    for meth in ("DeleteNamedExpr", "DeleteNamedExpression",
                 "RemoveNamedExpression"):
        try:
            cand = getattr(oFR, meth, None)
        except Exception:
            cand = None
        if cand is not None:
            fn = cand
            log("method: " + meth)
            break
    if fn is None:
        raise RuntimeError("没有可用的删除方法")

    ok = 0
    fail = 0
    for n in NAMES:
        try:
            fn(n)
            ok += 1
            log("  OK   " + n)
        except Exception as e:
            fail += 1
            log("  FAIL " + n + " -> " + safe(e)[:120])
    log("drop ok=%d fail=%d" % (ok, fail))
except Exception as e:
    log("!! ERR: " + safe(type(e).__name__) + " : " + safe(e))
log("=== DROP BATCH DONE ===")
try:
    _LOGF.close()
except Exception:
    pass
"""

DROP_OUT = os.path.join(tempfile.gettempdir(), "aedt_gui_drop_out.txt")
DROP_PY = os.path.join(tempfile.gettempdir(), "aedt_gui_drop.py")



# --------------------------------------------------- 剖面电流有效值（irms）
# 场计算器序列（用户 2026-09-10 手验）：
#   EnterQty("J") -> CalcOp(ScalarX/Y/Z) -> CalcOp("CmplxMag")
#   -> EnterSurf(<片>) -> CalcOp("Integrate")
# 得到 Integrate(Surface(<片>), CmplxMag(Scalar?(<Jx,Jy,Jz>))) = 电流【峰值】
# 有效值 = 峰值 / sqrt(2)。
# 取值走 CalculatorWrite 写 .fld 再读最后一行 —— 等价于计算器的 Eval 按钮，
# 不建 Maxwell 报表、不建命名表达式、不动几何。
# ⚠ 整个流程都在 AEDT 内部 IronPython 里跑：gRPC 下
#   DoesNamedExpressionExists / EnterSurf 之类不稳（坑 #36）。
IRMS_TEMPLATE = r"""# -*- coding: utf-8 -*-
import os

OUT = r"__OUT__"
FLD = r"__FLD__"
PNAME = __PNAME__
DNAME = __DNAME__
SETUP = "__SETUP__"
VARIATION = __VARIATION__
ITEMS = __ITEMS__
FACTOR = 0.7071067811865476

_LOGF = open(OUT, "w")


def safe(v):
    try:
        s = str(v)
    except Exception:
        return "<unprintable>"
    s = s.replace("\x00", "")
    return "".join(ch if ord(ch) < 128 else "?" for ch in s)


def log(s):
    _LOGF.write(safe(s) + "\n")
    _LOGF.flush()


def read_last_float(path):
    if not os.path.isfile(path):
        return None
    try:
        lines = [x.strip() for x in open(path, "r") if x.strip()]
    except Exception:
        return None
    for ln in reversed(lines):
        try:
            return float(ln)
        except Exception:
            pass
    return None


_WRITE_MODE = [0]   # 0=未探测, 1=旧版, 2=2026 R1 NAME:Write


def clc_write(oFR, path):
    # 记住首次成功的调用签名，后续剖面直接命中，避免每项都先撞一次失败异常
    if _WRITE_MODE[0] == 2:
        sol = ["NAME:Setup", "Solution:=", SETUP]
        exp = ["NAME:Expression", "NameOfExpression:=", []]
        oFR.CalculatorWrite(path, ["NAME:Write", sol, exp], VARIATION)
        return True
    if _WRITE_MODE[0] == 1:
        oFR.CalculatorWrite(path, ["Solution:=", SETUP], VARIATION)
        return True
    try:
        oFR.CalculatorWrite(path, ["Solution:=", SETUP], VARIATION)
        _WRITE_MODE[0] = 1
        return True
    except Exception as e1:
        try:
            sol = ["NAME:Setup", "Solution:=", SETUP]
            exp = ["NAME:Expression", "NameOfExpression:=", []]
            oFR.CalculatorWrite(path, ["NAME:Write", sol, exp], VARIATION)
            _WRITE_MODE[0] = 2
            return True
        except Exception as e2:
            raise RuntimeError("CalculatorWrite fail: %s | %s"
                               % (safe(e1)[:90], safe(e2)[:90]))


log("=== IRMS BATCH START ===")
log("setup     : " + SETUP)
log("variation : " + safe(VARIATION))
try:
    oProject = None
    if PNAME:
        for _p in oDesktop.GetProjects():
            if str(_p.GetName()) == PNAME:
                oProject = _p
                break
    if oProject is None:
        oProject = oDesktop.GetActiveProject()
    oDesign = None
    if DNAME:
        try:
            oDesign = oProject.GetChildObject(DNAME)
        except Exception:
            oDesign = None
    if oDesign is None:
        try:
            oDesign = oProject.GetActiveDesign()
        except Exception:
            oDesign = None
    if oDesign is None:
        kids = list(oProject.GetChildNames())
        if kids:
            oDesign = oProject.GetChildObject(kids[0])
    if oDesign is None:
        raise RuntimeError("can not get design")
    log("design: " + safe(oDesign.GetName()))
    oFR = oDesign.GetModule("FieldsReporter")

    for label, sheet, scalar in ITEMS:
        try:
            oFR.CalcStack("clear")
            oFR.EnterQty("J")
            oFR.CalcOp(scalar)
            oFR.CalcOp("CmplxMag")
            oFR.EnterSurf(sheet)
            oFR.CalcOp("Integrate")
            try:
                if os.path.isfile(FLD):
                    os.remove(FLD)
            except Exception:
                pass
            clc_write(oFR, FLD)
            peak = read_last_float(FLD)
            if peak is None:
                log("  FAIL %s: no numeric value in .fld" % label)
                try:
                    if os.path.isfile(FLD):
                        for ln in open(FLD, "r"):
                            log("    fld| " + safe(ln)[:180])
                except Exception:
                    pass
                continue
            rms = abs(peak) * FACTOR
            log("  OK   %s  peak=%.10g  rms=%.10g A" % (label, peak, rms))
            log("  DATA %s|%.12g|%.12g" % (label, peak, rms))
        except Exception as e:
            log("  FAIL %s -> %s" % (label, safe(e)[:200]))
    try:
        oFR.CalcStack("clear")
    except Exception:
        pass
    log("=== IRMS BATCH DONE ===")
except Exception as e:
    log("!! ERR: " + safe(type(e).__name__) + " : " + safe(e))
try:
    _LOGF.close()
except Exception:
    pass
"""

IRMS_OUT = os.path.join(tempfile.gettempdir(), "aedt_gui_irms_out.txt")
IRMS_PY = os.path.join(tempfile.gettempdir(), "aedt_gui_irms.py")
IRMS_FLD = os.path.join(tempfile.gettempdir(), "aedt_gui_irms.fld")
IRMS_RMS_FACTOR = 0.7071067811865476          # 1/sqrt(2)


def _parse_list_arg(raw, sep=","):
    """解析逗号/分号分隔或 `@文件路径` 参数列表，彻底避免大批量时触发 Windows 命令行超长。"""
    s = str(raw or "").strip()
    if s.startswith("@") and os.path.isfile(s[1:]):
        with open(s[1:], "r", encoding="utf-8", errors="replace") as fh:
            s = fh.read().replace("\r\n", "\n").replace("\n", sep)
    return [x.strip() for x in s.split(sep) if x.strip()]


_IRON_TMP_DIR = tempfile.gettempdir()


def _iron_locate_design_snippet(pname, dname):
    return (
        "PNAME = %r\nDNAME = %r\n"
        "oProj = None\n"
        "if PNAME:\n"
        "    for _p in oDesktop.GetProjects():\n"
        "        if str(_p.GetName()) == PNAME:\n"
        "            oProj = _p\n"
        "            break\n"
        "if oProj is None:\n"
        "    oProj = oDesktop.GetActiveProject()\n"
        "oDes = None\n"
        "if DNAME:\n"
        "    try:\n"
        "        oDes = oProj.GetChildObject(DNAME)\n"
        "    except Exception:\n"
        "        oDes = None\n"
        "if oDes is None:\n"
        "    try:\n"
        "        oDes = oProj.GetActiveDesign()\n"
        "    except Exception:\n"
        "        oDes = None\n"
        "if oDes is None:\n"
        "    _kids = list(oProj.GetChildNames())\n"
        "    if _kids:\n"
        "        oDes = oProj.GetChildObject(_kids[0])\n"
    ) % (pname or "", dname or "")


def _iron_batch_geom(d, pname, dname, objs, need_vol=False, need_bbox=False,
                     need_mat=False, ed=None, threshold=8):
    """一次 AEDT 内部 IronPython RunScript 批量取全部对象的体积 / 包围盒 / 材质。

    把 N×1~3 次 gRPC 往返压成 1 次进程内批处理（800 对象实测提速 ~2.6x~5x）；
    对象数 < threshold 或 IronPython 异常/缺项时，自动对缺失项回退 gRPC，零风险。
    返回 {"vols": {n: float}, "bboxes": {n: [6]}, "centers": {n: [3]}, "mats": {n: str}}。
    """
    objs = list(objs or [])
    res = {"vols": {}, "bboxes": {}, "centers": {}, "mats": {}}
    if not objs:
        return res

    if d is not None and len(objs) >= threshold:
        out_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_bgeom_out.json")
        py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_bgeom.py")
        if os.path.isfile(out_p):
            try:
                os.remove(out_p)
            except OSError:
                pass
        lines = [
            "# -*- coding: utf-8 -*-",
            "import json",
            _iron_locate_design_snippet(pname, dname),
            "OBJS = %r" % objs,
            "NEED_VOL = %r" % bool(need_vol),
            "NEED_BB = %r" % bool(need_bbox),
            "NEED_MAT = %r" % bool(need_mat),
            "OUT = %r" % out_p,
            "vols, bboxes, centers, mats = {}, {}, {}, {}",
            "try:",
            "    oEd = oDes.SetActiveEditor('3D Modeler')",
            "    for n in OBJS:",
            "        if NEED_VOL:",
            "            try:",
            "                vols[n] = float(oEd.GetObjectVolume(n))",
            "            except Exception:",
            "                pass",
            "        if NEED_BB:",
            "            try:",
            "                bb = [float(x) for x in oEd.GetObjectBoundingBox(n)]",
            "                bboxes[n] = bb",
            "                centers[n] = [(bb[0]+bb[3])*0.5, (bb[1]+bb[4])*0.5, (bb[2]+bb[5])*0.5]",
            "            except Exception:",
            "                pass",
            "        if NEED_MAT:",
            "            try:",
            "                m = str(oEd.GetPropertyValue('Geometry3DAttributeTab', n, 'Material'))",
            "                mats[n] = m",
            "            except Exception:",
            "                mats[n] = '?'",
            "except Exception:",
            "    pass",
            "f = open(OUT, 'w')",
            "f.write(json.dumps({'vols': vols, 'bboxes': bboxes, 'centers': centers, 'mats': mats}))",
            "f.close()",
        ]
        try:
            with open(py_p, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            d.odesktop.RunScript(py_p)
            if os.path.isfile(out_p):
                with open(out_p, "r", encoding="utf-8", errors="replace") as fh:
                    got = json.loads(fh.read())
                if isinstance(got, dict):
                    res["vols"] = got.get("vols") or {}
                    res["bboxes"] = got.get("bboxes") or {}
                    res["centers"] = got.get("centers") or {}
                    res["mats"] = got.get("mats") or {}
        except Exception:
            pass

    # 对 IronPython 未覆盖或小批量对象，直接走 gRPC 补齐
    if ed is not None:
        if need_vol and len(res["vols"]) < len(objs):
            for n in objs:
                if n not in res["vols"]:
                    try:
                        res["vols"][n] = float(ed.GetObjectVolume(n))
                    except Exception:
                        pass
        if need_bbox and len(res["bboxes"]) < len(objs):
            for n in objs:
                if n not in res["bboxes"]:
                    try:
                        bb = [float(x) for x in ed.GetObjectBoundingBox(n)]
                        res["bboxes"][n] = bb
                        res["centers"][n] = [
                            (bb[0] + bb[3]) * 0.5,
                            (bb[1] + bb[4]) * 0.5,
                            (bb[2] + bb[5]) * 0.5,
                        ]
                    except Exception:
                        pass
        if need_mat and len(res["mats"]) < len(objs):
            for n in objs:
                if n not in res["mats"]:
                    try:
                        res["mats"][n] = str(ed.GetPropertyValue(
                            "Geometry3DAttributeTab", n, "Material"))
                    except Exception:
                        res["mats"][n] = "?"
    return res


def _iron_batch_top_edges(d, pname, dname, obj, ztop, ztol, ed=None):
    """获取实体顶面 (z ≈ ztop) 的所有水平边 [(p0, p1), ...]。

    先查中点 pm (0.5) 过滤掉 ~75% 非顶面边，再在 >=12 条边时走一次 IronPython 批处理。
    """
    eids = [str(x) for x in ed.GetEdgeIDsFromObject(obj)] if ed is not None else []
    if d is not None and (not eids or len(eids) >= 12):
        out_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_edges_out.json")
        py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_edges.py")
        if os.path.isfile(out_p):
            try:
                os.remove(out_p)
            except OSError:
                pass
        lines = [
            "# -*- coding: utf-8 -*-",
            "import json, math",
            _iron_locate_design_snippet(pname, dname),
            "OBJ = %r" % obj,
            "ZTOP = %r" % float(ztop),
            "ZTOL = %r" % float(ztol),
            "OUT = %r" % out_p,
            "segs = []",
            "ok = False",
            "try:",
            "    oEd = oDes.SetActiveEditor('3D Modeler')",
            "    for eid in [str(x) for x in oEd.GetEdgeIDsFromObject(OBJ)]:",
            "        try:",
            "            pm = [float(x) for x in oEd.GetEdgePositionAtNormalizedParameter(eid, 0.5)]",
            "            if abs(pm[2] - ZTOP) >= ZTOL:",
            "                continue",
            "            p0 = [float(x) for x in oEd.GetEdgePositionAtNormalizedParameter(eid, 0.0)]",
            "            p1 = [float(x) for x in oEd.GetEdgePositionAtNormalizedParameter(eid, 1.0)]",
            "            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-6:",
            "                segs.append([p0, p1])",
            "        except Exception:",
            "            continue",
            "    ok = True",
            "except Exception:",
            "    pass",
            "f = open(OUT, 'w')",
            "f.write(json.dumps({'ok': ok, 'segs': segs}))",
            "f.close()",
        ]
        try:
            with open(py_p, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            d.odesktop.RunScript(py_p)
            if os.path.isfile(out_p):
                with open(out_p, "r", encoding="utf-8", errors="replace") as fh:
                    got = json.loads(fh.read())
                if isinstance(got, dict) and got.get("ok"):
                    return [(s[0], s[1]) for s in (got.get("segs") or [])]
        except Exception:
            pass

    # gRPC 兜底（同样先查中点 pm 剪枝 ~75% 边）
    segs = []
    if ed is not None:
        if not eids:
            eids = [str(x) for x in ed.GetEdgeIDsFromObject(obj)]
        for eid in eids:
            try:
                pm = [float(x) for x in ed.GetEdgePositionAtNormalizedParameter(eid, 0.5)]
                if abs(pm[2] - ztop) >= ztol:
                    continue
                p0 = [float(x) for x in ed.GetEdgePositionAtNormalizedParameter(eid, 0.0)]
                p1 = [float(x) for x in ed.GetEdgePositionAtNormalizedParameter(eid, 1.0)]
            except Exception:
                continue
            if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-6:
                segs.append((p0, p1))
    return segs


def _results_info(proj, dname):
    rd = os.path.join(str(proj.GetPath()), str(proj.GetName()) + ".aedtresults",
                      dname + ".results")
    nf, mb = 0, 0.0
    if os.path.isdir(rd):
        for root, _dirs, files in os.walk(rd):
            for fn in files:
                try:
                    nf += 1
                    mb += os.path.getsize(os.path.join(root, fn))
                except Exception:
                    pass
    return dict(dir=rd, files=nf, mb=round(mb / 1e6, 1))


# -------------------------------------------- 高速 mmap 二进制 .aedt 解析器
_RE_B_NAME = re.compile(rb"Name='([^']+)'")
_RE_B_PID = re.compile(rb"ParentPartID=(\d+)")
_RE_B_SWEEP = re.compile(
    rb"\$begin 'Sweep'\s*\r?\n\s*Variable='([^']+)'"
    rb"\s*\r?\n\s*Column='([^']*)'"
    rb"(?:\s*\r?\n\s*Units='([^']*)')?"
)
_RE_B_SETUP = re.compile(rb"\$begin '(Setup\d+)'")


def _aedt_find_design_span(mm, dname, allow_2d=True):
    """在 mmap 视图中用 C 级字节搜索定位指定设计块的 [start, end) 偏移。

    避免把数百 MB 的 .aedt 整文件解码成 UTF-8 字符串，实测 418 MB 工程提速 ~15x。
    """
    name_pat = ("Name='%s'" % dname).encode("utf-8")
    k3 = b"$begin 'Maxwell3DModel'"
    k2 = b"$begin 'Maxwell2DModel'"
    pos = 0
    tgt = -1
    is_3d = True
    while True:
        p1 = mm.find(k3, pos)
        p2 = mm.find(k2, pos) if allow_2d else -1
        if p1 < 0 and p2 < 0:
            break
        if p2 < 0 or (p1 >= 0 and p1 < p2):
            p, cur3d = p1, True
        else:
            p, cur3d = p2, False
        if name_pat in mm[p:p + 3000]:
            tgt, is_3d = p, cur3d
            break
        pos = p + 20
    if tgt < 0:
        return -1, -1
    end_tag = b"$end 'Maxwell3DModel'" if is_3d else b"$end 'Maxwell2DModel'"
    end = mm.find(end_tag, tgt)
    if end < 0:
        # 兜底：若未找到配对 $end，取下一个设计块起点或文件尾
        n1 = mm.find(k3, tgt + 20)
        n2 = mm.find(k2, tgt + 20) if allow_2d else -1
        cands = [x for x in (n1, n2) if x >= 0]
        end = min(cands) if cands else len(mm)
    return tgt, end


def _temps_from_mm(mm, tgt, end):
    """在已定位的 mmap 设计区间内解析温度表 {实体名: '50cel'}。"""
    if tgt < 0 or end <= tgt:
        return {}
    temps_by_id = {}
    ts_s = mm.find(b"$begin 'TemperatureSettings'", tgt, end)
    if ts_s >= 0:
        ts_e = mm.find(b"$end 'TemperatureSettings'", ts_s, end)
        ts_blk = mm[ts_s:(ts_e if ts_e > ts_s else min(ts_s + 200000, end))].decode(
            "utf-8", errors="replace")
        me = re.search(r"Temperatures\((.*?)\)", ts_blk, re.S)
        if me:
            ent = [x.strip() for x in me.group(1).split(",")]
            for i in range(0, len(ent) - 1, 2):
                pid = ent[i].strip()
                val = ent[i + 1].strip().strip("'")
                if pid.isdigit():
                    temps_by_id[pid] = val
    if not temps_by_id:
        return {}

    name_by_id = {}
    gp_key = b"$begin 'GeometryPart'"
    gp_end_key = b"$end 'GeometryPart'"
    gpos = tgt
    while True:
        gp = mm.find(gp_key, gpos, end)
        if gp < 0:
            break
        ge = mm.find(gp_end_key, gp, end)
        lim = ge if ge > gp else min(gp + 200000, end)
        hdr = mm[gp:min(gp + 2500, lim)]
        nm = _RE_B_NAME.search(hdr)
        pid = _RE_B_PID.search(hdr)
        if nm and not pid:
            # 复杂折线/扫掠实体的 ParentPartID 可能出现在 2500B 之后，精确字节补找
            poff = mm.find(b"ParentPartID=", gp, lim)
            if poff >= 0:
                pid = _RE_B_PID.match(mm[poff:min(poff + 40, lim)])
        if nm and pid:
            name_by_id[pid.group(1).decode("ascii")] = nm.group(1).decode(
                "utf-8", errors="replace")
        gpos = gp + 22

    out = {}
    for pid, val in temps_by_id.items():
        nm = name_by_id.get(pid)
        if nm:
            out[nm] = val
    return out


def _varcols_from_mm(mm, tgt, end):
    """在已定位的 mmap 设计区间内解析 (cols, unsolved, hist, solved_map)。"""
    if tgt < 0 or end <= tgt:
        return {}, [], [], {}

    # 1) 设计块的求解取值列（已求解 variation 列）
    solved = {}
    sw_key = b"$begin 'Sweep'"
    spos = tgt
    while True:
        sp = mm.find(sw_key, spos, end)
        if sp < 0:
            break
        seg = mm[sp:min(sp + 8192, end)]
        m = _RE_B_SWEEP.match(seg)
        if m:
            name = m.group(1).decode("utf-8", errors="replace")
            if name != "Pass":
                col_s = m.group(2).decode("utf-8", errors="replace")
                unit = m.group(3).decode("utf-8", errors="replace") if m.group(3) else ""
                vals = [v for v in col_s.split(";") if v]
                if name.lower().startswith("freq"):
                    norm = []
                    for v in vals:
                        fv, uv = None, unit
                        m2 = re.match(r"^([0-9.eE+-]+)\s*([A-Za-z%]*)$", str(v))
                        if m2:
                            try:
                                fv = float(m2.group(1))
                            except Exception:
                                fv = None
                            if m2.group(2):
                                uv = m2.group(2)
                        norm.append(v or "-" if fv is None
                                    else _fmt_pt("Freq", _to_hz(fv, uv)))
                    vals = norm
                cur = solved.setdefault(name, [])
                for v in vals:
                    if v not in cur:
                        cur.append(v)
        spos = sp + 15

    # 2) Optimetrics 参数扫描定义（含尚未求解的）
    defined = {}
    oi = mm.find(b"$begin 'OptimetricsSetups'", tgt, end)
    if oi >= 0:
        oj = mm.find(b"$end 'OptimetricsSetups'", oi, end)
        oseg = mm[oi:(oj if oj > oi else end)].decode("utf-8", errors="replace")
        for pm in re.finditer(r"\$begin '(ParametricSetup[^']*)'"
                              r"(.*?)\$end '\1'", oseg, re.S):
            body = pm.group(2)
            if "IsEnabled=true" not in body:
                continue
            for sm in re.finditer(r"\$begin 'SweepDefinition'(.*?)"
                                  r"\$end 'SweepDefinition'", body, re.S):
                blk = sm.group(1)
                vm = re.search(r"Variable='([^']+)'", blk)
                dm = re.search(r"Data='([^']*)'", blk)
                if not vm:
                    continue
                vals = _expand_sweep_data(dm.group(1) if dm else "")
                if vals:
                    cur = defined.setdefault(vm.group(1), [])
                    for v in vals:
                        if v not in cur:
                            cur.append(v)

    hist = ([k for k in solved
             if k != "Freq" and k not in defined and len(solved[k]) > 1]
            if defined else [])
    if defined:
        cols = {}
        if solved.get("Freq"):
            cols["Freq"] = list(solved["Freq"])
        unsolved = []
        for k, v in defined.items():
            cols[k] = list(v)
            if not (set(v) & set(solved.get(k) or [])):
                unsolved.append(k)
    else:
        cols = {k: list(v) for k, v in solved.items()
                if k == "Freq" or len(v) > 1}
        unsolved = []
    solved_map = {k: list(solved.get(k) or []) for k in cols if k != "Freq"}
    return cols, unsolved, hist, solved_map


def _parse_aedt_meta(aedt_path, dname):
    """一次 mmap 打开 .aedt 同时解析 (varcols, varunsolved, varhist, varsolved, temps)。"""
    if not os.path.isfile(aedt_path) or os.path.getsize(aedt_path) == 0:
        return {}, [], [], {}, {}
    try:
        with open(aedt_path, "rb") as fh:
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                tgt, end = _aedt_find_design_span(mm, dname, allow_2d=True)
                if tgt < 0:
                    return {}, [], [], {}, {}
                cols, un, hist, smap = _varcols_from_mm(mm, tgt, end)
                temps = _temps_from_mm(mm, tgt, end)
                return cols, un, hist, smap, temps
    except Exception:
        return {}, [], [], {}, {}


def _temps_from_file(proj_path, proj_name, dname):
    # 从工程文件解析指定设计的温度表，返回 {实体名: '50cel'}（只含表里有的）。
    # 底层走 mmap 二进制扫描，避免把数百 MB 的 .aedt 整文件解码到内存。
    path = os.path.join(proj_path, proj_name + ".aedt")
    if not os.path.isfile(path):
        print("   [提示] 工程文件不存在: %s" % path)
        return {}
    if os.path.getsize(path) == 0:
        return {}
    try:
        with open(path, "rb") as fh:
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                tgt, end = _aedt_find_design_span(mm, dname, allow_2d=False)
                return _temps_from_mm(mm, tgt, end)
    except Exception as e:
        print("   [提示] 工程文件读取失败: %s" % str(e)[:90])
        return {}


def _design_block(src, dname):
    """定位 .aedt 文本中指定设计的设计块片段（兼容旧调用方）。"""
    start = -1
    for m in re.finditer(r"\$begin '(Maxwell3DModel|Maxwell2DModel)'", src):
        if "Name='%s'" % dname in src[m.start(): m.start() + 3000]:
            start = m.start()
            break
    if start < 0:
        return ""
    nxt = re.search(r"\$begin '(?:Maxwell3DModel|Maxwell2DModel)'",
                    src[start + 10:])
    return src[start: start + 10 + nxt.start()] if nxt else src[start:]


def _setups_from_file(aedt_path, dname):
    """从 .aedt 解析设计块的 setup 名列表（如 ['Setup1']），走 mmap 二进制扫描。"""
    if not os.path.isfile(aedt_path) or os.path.getsize(aedt_path) == 0:
        return []
    try:
        with open(aedt_path, "rb") as fh:
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                tgt, end = _aedt_find_design_span(mm, dname, allow_2d=True)
                if tgt < 0:
                    return []
                names = []
                pos = tgt
                key = b"$begin 'Setup"
                while True:
                    p = mm.find(key, pos, end)
                    if p < 0:
                        break
                    m = _RE_B_SETUP.match(mm[p:min(p + 64, end)])
                    if m:
                        nm = m.group(1).decode("ascii", errors="replace")
                        if nm not in names:
                            names.append(nm)
                    pos = p + 13
                return names
    except Exception:
        return []


def _resolve_setup(m3d, des, proj, want):
    """稳健解析解上下文 "<setup> : LastAdaptive"。

    顺序：显式指定 > nominal_adaptive > COM GetSetups > 工程文件解析。
    """
    if want:
        return "%s : LastAdaptive" % want
    if m3d is not None:
        try:
            s = str(m3d.nominal_adaptive)
            if s and s != "None":
                return s
        except Exception:
            pass
    try:
        sn = [str(x) for x in
              des.GetModule("AnalysisSetup").GetSetups()]
        if sn:
            return "%s : LastAdaptive" % sn[0]
    except Exception:
        pass
    try:
        aedt = os.path.join(str(proj.GetPath()),
                            str(proj.GetName()) + ".aedt")
        names = _setups_from_file(aedt, str(des.GetName()))
        if names:
            return "%s : LastAdaptive" % names[0]
    except Exception:
        pass
    return ""


def _expand_sweep_data(data):
    """展开参数扫描定义：'LIN 6mm 9mm 1mm' / 'LINC 6mm 9mm 4' / 离散列表。"""
    sdata = (data or "").strip()
    if not sdata:
        return []
    toks = sdata.replace(",", " ").replace(";", " ").split()
    if not toks:
        return []

    def _split_unit(t):
        m = re.match(r"^([0-9.eE+-]+)\s*([A-Za-z%]*)$", t)
        if not m:
            return None, ""
        return float(m.group(1)), m.group(2)

    kind = toks[0].upper()
    if kind in ("LIN", "LINC") and len(toks) >= 4:
        v0, u0 = _split_unit(toks[1])
        v1, _u1 = _split_unit(toks[2])
        v2, _u2 = _split_unit(toks[3])
        if v0 is None or v1 is None or v2 is None:
            return []
        if kind == "LIN":
            if not v2:
                return []
            n = int(round((v1 - v0) / v2)) + 1
            n = max(1, min(n, 500))
            step = v2
        else:
            n = max(1, min(int(round(v2)), 500))
            step = (v1 - v0) / (n - 1) if n > 1 else 0.0
        out = []
        for k in range(n):
            out.append(("%.10g" % (v0 + step * k)) + (u0 or ""))
        return out
    return [t for t in toks if t]


def _varcols_and_un(aedt_path, dname):
    """解析设计块的求解取值列 + Optimetrics 参数扫描定义（走 mmap 加速）。"""
    if not os.path.isfile(aedt_path) or os.path.getsize(aedt_path) == 0:
        return {}, [], [], {}
    try:
        with open(aedt_path, "rb") as fh:
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                tgt, end = _aedt_find_design_span(mm, dname, allow_2d=True)
                return _varcols_from_mm(mm, tgt, end)
    except Exception:
        return {}, [], [], {}


def _varcols_from_file(aedt_path, dname):
    """兼容包装：只要取值列（旧调用方/冒烟用）。"""
    return _varcols_and_un(aedt_path, dname)[0]


def cmd_mkwindings(a):
    """批量创建 Winding Group（不绑 Coil Terminal，稍后在 AEDT 里绑）。

    --specs 形如 `名字:Type:值:并联数`，多条用 `;` 分隔。
    Type: Current / Voltage / External；External 时值忽略。
    注：Winding 增删必然使已有求解结果失效，属预期行为，正常保存。
    """
    specs = []
    for one in _parse_list_arg(a.specs, sep=";"):
        parts = one.split(":")
        if len(parts) < 2:
            print("!! 无法解析规格: %s" % one)
            return 2
        name = parts[0].strip()
        wtype = parts[1].strip() or "Current"
        val = parts[2].strip() if len(parts) > 2 else ""
        par = parts[3].strip() if len(parts) > 3 else "1"
        specs.append((name, wtype, val, par))
    if not specs:
        print("!! 没有要创建的 Winding")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)
        ob = des.GetModule("BoundarySetup")

        try:
            ex = list(ob.GetExcitations())
            before = [ex[i] for i in range(0, len(ex) - 1, 2)]
        except Exception as e:
            print("!! 无法枚举现有激励: %s" % str(e)[:90])
            return 2
        print("现有激励 : %s" % (", ".join(before) if before else "无"))

        before_set = set(before)
        todo_args = []
        done, fail = [], []
        for name, wtype, val, par in specs:
            if name in before_set:
                print("  [跳过] %-24s 已存在" % name)
                fail.append(name)
                continue
            cur, vol = "0A", "0mV"
            if wtype == "Current" and val:
                cur = val
            elif wtype == "Voltage" and val:
                vol = val
            args = ["NAME:" + name,
                    "Type:=", wtype,
                    "IsSolid:=", True,
                    "Current:=", cur,
                    "Resistance:=", "0ohm",
                    "Inductance:=", "0nH",
                    "Voltage:=", vol,
                    "ParallelBranchesNum:=", str(par),
                    "Phase:=", "0deg"]
            todo_args.append((name, wtype, val, par, args))

        if len(todo_args) >= 2:
            # 批量路径：一次 IronPython RunScript 连续创建全部 Winding，省 N 次 gRPC 往返
            py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_mkwd.py")
            _script = (
                "# -*- coding: utf-8 -*-\n"
                + _iron_locate_design_snippet(str(proj.GetName()), dname)
                + "ITEMS = %r\n"
                "ob = oDes.GetModule('BoundarySetup')\n"
                "for args in ITEMS:\n"
                "    try:\n"
                "        ob.AssignWindingGroup(args)\n"
                "    except Exception:\n"
                "        pass\n"
            ) % ([x[4] for x in todo_args],)
            _t0 = time.time()
            try:
                with open(py_p, "w", encoding="utf-8") as fh:
                    fh.write(_script)
                d.odesktop.RunScript(py_p)
            except Exception:
                pass
            try:
                ex_mid = list(ob.GetExcitations())
                mid_set = set(ex_mid[i] for i in range(0, len(ex_mid) - 1, 2))
            except Exception:
                mid_set = set()
            rem = []
            for item in todo_args:
                name, wtype, val, par, _args = item
                if name in mid_set:
                    done.append(name)
                    print("  [创建] %-24s Type=%-9s 值=%-8s 并联=%s"
                          % (name, wtype, val or "-", par))
                else:
                    rem.append(item)
            if done:
                print("  ⚡ 批量创建 Winding %d/%d 个 (%.1f s)"
                      % (len(done), len(todo_args), time.time() - _t0),
                      flush=True)
            todo_args = rem

        for name, wtype, val, par, args in todo_args:
            try:
                ob.AssignWindingGroup(args)
                print("  [创建] %-24s Type=%-9s 值=%-8s 并联=%s"
                      % (name, wtype, val or "-", par))
                done.append(name)
            except Exception as e:
                print("  [失败] %-24s %s" % (name, str(e)[:120]))
                fail.append(name)
            sys.stdout.flush()

        try:
            ex2 = list(ob.GetExcitations())
            now = [ex2[i] for i in range(0, len(ex2) - 1, 2)
                   if str(ex2[i + 1]) == "Winding Group"]
        except Exception:
            now = []
        left = [n for n in done if n not in now]
        print("复核      : 创建 %d 个，确认 %d 个，未确认 %d 个"
              % (len(done), len(done) - len(left), len(left)))

        if done and not a.no_save:
            proj.Save()
            print("工程已保存（Winding 变更使旧结果失效，属预期）")
        return 0 if not (fail or left) else 1
    finally:
        disconnect(d)


def cmd_delwindings(a):
    """批量删除 Winding Group（--names 逗号分隔）。

    只删 Winding 自身；--terminals 里的 Coil Terminal 一并删除。
    """
    names = _parse_list_arg(a.names)
    terms = _parse_list_arg(getattr(a, "terminals", ""))
    if not names:
        print("!! 没有指定 Winding 名")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)
        ob = des.GetModule("BoundarySetup")

        try:
            ex = list(ob.GetExcitations())
        except Exception as e:
            print("!! 无法枚举激励: %s" % str(e)[:90])
            return 2
        wmap = dict((ex[i], str(ex[i + 1])) for i in range(0, len(ex) - 1, 2))

        todo, skip = [], []
        for n in names:
            if n not in wmap:
                skip.append(n)
                print("  [跳过] %-24s 设计里不存在" % n)
            elif wmap[n] != "Winding Group":
                skip.append(n)
                print("  [跳过] %-24s 不是 Winding（%s）" % (n, wmap[n]))
            else:
                todo.append(n)
        sys.stdout.flush()

        ttodo = [t for t in terms if wmap.get(t) == "Coil Terminal"]
        all_del = todo + ttodo
        done, fail, tdone = [], [], []
        if all_del:
            _t0 = time.time()
            try:
                ob.DeleteBoundaries(all_del)
                print("  ⚡ 批量 DeleteBoundaries(%d 个) 完成 (%.1f s)"
                      % (len(all_del), time.time() - _t0), flush=True)
            except Exception as e:
                print("  [回退] 批量 DeleteBoundaries 失败 (%s)，改走逐个删除…"
                      % str(e)[:120], flush=True)
            try:
                ex_mid = list(ob.GetExcitations())
                mid_set = set(ex_mid[i] for i in range(0, len(ex_mid) - 1, 2))
            except Exception:
                mid_set = set(all_del)
            for n in todo:
                if n not in mid_set:
                    print("  [删除] %s" % n)
                    done.append(n)
                else:
                    try:
                        ob.DeleteBoundaries([n])
                        print("  [删除] %s" % n)
                        done.append(n)
                    except Exception as e:
                        print("  [失败] %-24s %s" % (n, str(e)[:120]))
                        fail.append(n)
            for t in ttodo:
                if t not in mid_set:
                    print("  [删除] %s（Coil Terminal）" % t)
                    tdone.append(t)
                else:
                    try:
                        ob.DeleteBoundaries([t])
                        print("  [删除] %s（Coil Terminal）" % t)
                        tdone.append(t)
                    except Exception as e:
                        print("  [失败] %-24s %s" % (t, str(e)[:120]))
            sys.stdout.flush()

        try:
            ex2 = list(ob.GetExcitations())
            now = set(ex2[i] for i in range(0, len(ex2) - 1, 2))
        except Exception:
            now = set()
        left = [n for n in done if n in now]
        print("复核      : 删除 %d 个（+终端 %d），残留 %d 个"
              % (len(done), len(tdone), len(left)))

        if (done or tdone) and not a.no_save:
            proj.Save()
            print("工程已保存（Winding 变更使旧结果失效，属预期）")
        return 0 if not (fail or left or skip) else 1
    finally:
        disconnect(d)


def cmd_scan(a):
    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        pname = str(proj.GetName())
        des = get_design(proj)
        dname = str(des.GetName())
        ed = des.SetActiveEditor("3D Modeler")

        dtype = str(des.GetDesignType())
        print("工程 : %s" % pname)
        print("设计 : %s  (%s)" % (dname, dtype))
        # 求解类型：GetDesignType 只给大类（Maxwell 3D/2D），
        # 静磁/交流/瞬态由 GetSolutionType 给出（Magnetostatic/EddyCurrent/
        # Transient/Electrostatic/DCConduction ...）。失败不致命，给空串。
        try:
            soltype = str(des.GetSolutionType())
        except Exception:
            soltype = ""
        print("求解类型 : %s" % (soltype or "?"))

        om = obj_map(ed)
        gcount = {}
        for _n, g in om.items():
            gcount[g] = gcount.get(g, 0) + 1

        try:
            cs = str(ed.GetActiveCoordinateSystem())
        except Exception:
            cs = "?"
        try:
            ncs = len(ed.GetCoordinateSystems())
        except Exception:
            ncs = -1
        print("激活坐标系 : %s （共 %d 个）—— 脚本不切换" % (cs, ncs))

        try:
            copper = sorted(str(x) for x in ed.GetObjectsByMaterial("copper"))
        except Exception as e:
            print("   [警告] GetObjectsByMaterial(copper) 失败: %s" % str(e)[:90])
            copper = []

        _bg = _iron_batch_geom(d, pname, dname, copper,
                               need_vol=True, need_bbox=True, ed=ed)
        vols = _bg["vols"]
        centers = _bg["centers"]
        if copper:
            print("体积        : %d/%d 个 copper 实体取到（GetObjectVolume，模型单位³）"
                  % (len(vols), len(copper)))
        print("中心坐标    : %d/%d 个 copper 实体取到（bbox 中心 x/y/z）"
              % (len(centers), len(copper)))

        sheets = sorted(n for n, g in om.items() if g == "Sheets")
        nonmodel = sorted(n for n, g in om.items() if g == "Non Model")
        sections = [n for n in sheets + nonmodel if "Section" in n]
        old = [n for n in om if n.startswith("OLD_")]

        oFR = des.GetModule("FieldsReporter")
        ex = exprs(oFR)
        n_ohm = sum(1 for e in ex if e.split("=")[0].strip().startswith("OhmicLoss_"))
        n_isec = sum(1 for e in ex if e.split("=")[0].strip().startswith("I_sec_"))

        varinfo = {}
        try:
            oAS = des.GetModule("AnalysisSetup")
            setups = [str(x) for x in oAS.GetSetups()]
            # 求解点枚举：setup : sweep -> 已求解 variation 列表
            oSol = des.GetModule("Solutions")
            for _sname in setups:
                _sw_list = ["LastAdaptive"]
                try:
                    _sw_list += [str(x) for x in oAS.GetSweeps(_sname)]
                except Exception:
                    pass
                for _sw in _sw_list:
                    _key = "%s : %s" % (_sname, _sw)
                    try:
                        _vs = [re.sub(r"\s+", " ", str(x)).strip()
                               for x in oSol.GetAvailableVariations(_key)]
                    except Exception:
                        _vs = []
                    varinfo[_key] = [v for v in _vs if v]
        except Exception:
            setups = []
            varinfo = {}

        # 一次 mmap 同时解析变量取值列 + 温度表（418MB 工程从 ~11s 降至 ~0.7s）
        varcols, varunsolved, varhist, varsolved, temps = {}, [], [], {}, {}
        try:
            _aedt = os.path.join(str(proj.GetPath()), pname + ".aedt")
            varcols, varunsolved, varhist, varsolved, temps = \
                _parse_aedt_meta(_aedt, dname)
            print("参数(扫描定义): %s"
                  % (", ".join(k for k in varcols if k != "Freq") or "无"))
            if varhist:
                print("历史多取值列（以前扫描留下的解，不作为参数显示）: %s"
                      % ", ".join(varhist))
            if varunsolved:
                print("已定义未求解的参数: %s" % ", ".join(varunsolved))
        except Exception as e:
            print("[提示] 变量取值列解析失败: %s" % str(e)[:90])

        print("物体分组 : %s" % ", ".join("%s=%d" % (k, v)
                                          for k, v in sorted(gcount.items())))
        print("copper 实体 : %d" % len(copper))
        print("Sheets      : %d（其中名称含 Section 的剖面: %d）"
              % (len(sheets), len(sections)))
        print("Non Model   : %d | OLD_ 前缀: %d" % (len(nonmodel), len(old)))
        print("命名表达式  : 共 %d（OhmicLoss_* %d, I_sec_* %d）"
              % (len(ex), n_ohm, n_isec))

        try:
            fplots = [str(x) for x in oFR.GetFieldPlotNames()]
        except Exception:
            fplots = []
        print("场图        : %d 个" % len(fplots))
        reports = []
        try:
            reports = [str(x) for x in
                       des.GetModule("ReportSetup").GetAllReportNames()]
        except Exception:
            reports = []
        print("报表        : %d 个" % len(reports))
        for n in reports[:20]:
            print("    %s" % n)
        if len(reports) > 20:
            print("    … 其余 %d 个见界面" % (len(reports) - 20))
        for n in fplots[:20]:
            print("    %s" % n)
        if len(fplots) > 20:
            print("    … 其余 %d 个见界面" % (len(fplots) - 20))
        for e in ex[:20]:
            print("    %s" % e[:120])
        if len(ex) > 20:
            print("    … 其余 %d 条见界面" % (len(ex) - 20))

        if temps:
            print("温度表      : %d 条（工程文件温度表，未保存的赋值不含）"
                  % len(temps))
            for k, v in sorted(temps.items())[:10]:
                print("    %-30s %s" % (k, v))
            if len(temps) > 10:
                print("    … 其余 %d 条见温度赋值页"
                      % (len(temps) - 10))
        else:
            print("温度表      : 无（从未赋温或未保存）")

        # Winding 列表：**必须用 GetExcitations**（GetBoundaries 看不到
        # Winding）；返回扁平对 [name, type, name, type, ...]
        windings = []
        try:
            ob = des.GetModule("BoundarySetup")
            # ⚠ 变量名必须与上面的 ex(=场计算器表达式) 区分开！
            # 曾经这里写成 ex = list(ob.GetExcitations())，
            # 直接把 ex 覆盖成激励名，导致下面 data=dict(expr_total=len(ex),
            # expressions=ex) 发出去的是 CoilTerminal1/Coil Terminal/
            # Winding1/Winding Group 这 4 条 —— 场计算器变量 tab 因此
            # 一条 OhmicLoss_* 都显示不出来。
            excit = list(ob.GetExcitations())
            windings = [excit[i] for i in range(0, len(excit) - 1, 2)
                        if str(excit[i + 1]) == "Winding Group"]
        except Exception as e:
            print("!! 枚举 Winding 失败: %s" % str(e)[:90])
        print("Winding     : %d 个%s" % (
            len(windings), ("  " + ", ".join(windings[:12])
                            + ("…" if len(windings) > 12 else ""))
            if windings else ""))

        ri = _results_info(proj, dname)
        print("结果目录    : %s" % ri["dir"])
        print("结果文件    : %d 个，%.1f MB" % (ri["files"], ri["mb"]))

        data = dict(project=pname, design=dname, cs=cs, ncs=ncs,
                    dtype=dtype, soltype=soltype,
                    groups=gcount,
                    copper=copper, volumes=vols, centers=centers,
                    sheets=sheets, nonmodel=nonmodel,
                    sections=sections, old=old,
                    expr_total=len(ex), n_ohmic=n_ohm, n_isec=n_isec,
                    fplots=fplots,
                    reports=reports,
                    windings=windings,
                    expressions=ex, temps=temps,
                    results=ri, setups=setups, varinfo=varinfo,
                    varcols=varcols,
                    varunsolved=varunsolved,
                    varhist=varhist,
                    varsolved=varsolved)
        print("@@JSON@@" + json.dumps(data, ensure_ascii=False))
        return 0
    finally:
        disconnect(d)


def cmd_ohmic(a):
    objs = _parse_list_arg(a.objects)
    if not objs:
        print("!! 没有指定物体")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        pname = str(proj.GetName())
        des = get_design(proj)
        dname = str(des.GetName())
        ed = des.SetActiveEditor("3D Modeler")
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)

        om = obj_map(ed)
        miss = [o for o in objs if o not in om]
        if miss:
            print("!! 物体不存在: %s" % ", ".join(miss))
            print("!! 未做任何修改")
            return 2

        # 材料自检（只警告，不拦）
        try:
            cu = set(str(x) for x in ed.GetObjectsByMaterial("copper"))
            for o in objs:
                if o not in cu:
                    print("   [提示] %s 的材料不是 copper" % o)
        except Exception:
            pass

        oFR = des.GetModule("FieldsReporter")
        have = set(e.split("=")[0].strip() for e in exprs(oFR))
        pending = [o for o in objs if (a.prefix + o) not in have]
        print("目标 %d 个，已存在 %d 个，待创建 %d 个"
              % (len(objs), len(objs) - len(pending), len(pending)))
        if not pending:
            print("全部已存在，无需重复创建")
            return 0

        total_ok = total_fail = 0
        n = len(pending)
        # batch<=0 表示一次跑完（推荐: 省掉 N 次 RunScript 启动开销）
        bsz = a.batch if a.batch and a.batch > 0 else n
        print("  快速批量模式 (.clc LoadNamedExpressions): %s（共 %d 个）"
              % (("全部一次" if bsz >= n else "%d 个/批" % bsz), n),
              flush=True)

        # ---- 方案 A: 优先用 .clc 一次性批量导入 ----
        clc_failed = False
        for bi in range(0, n, bsz):
            chunk = pending[bi:bi + bsz]
            chunk_names = [a.prefix + o for o in chunk]
            with open(OHMIC_CLC, "w", encoding="utf-8") as fh:
                for obj, varname in zip(chunk, chunk_names):
                    fh.write("$begin 'Named_Expression'\n")
                    fh.write("\tName('%s')\n" % varname)
                    fh.write("\tNameOfExpression('Ohmic-Loss')\n")
                    fh.write("\tEnterVolume('%s')\n" % obj)
                    fh.write("\tOperation('VolumeValue')\n")
                    fh.write("\tOperation('Integrate')\n")
                    fh.write("$end 'Named_Expression'\n")
            if os.path.isfile(OHMIC_OUT):
                try:
                    os.remove(OHMIC_OUT)
                except Exception:
                    pass
            body = (OHMIC_CLC_TEMPLATE
                    .replace("__OUT__", OHMIC_OUT)
                    .replace("__CLC__", OHMIC_CLC)
                    .replace("__NAMES__", repr(chunk_names)))
            with open(OHMIC_PY, "w", encoding="utf-8") as fh:
                fh.write(body)
            _t0 = time.time()
            d.odesktop.RunScript(OHMIC_PY)
            _dt = time.time() - _t0
            txt = ""
            if os.path.isfile(OHMIC_OUT):
                with open(OHMIC_OUT, "r", encoding="utf-8", errors="replace") as fh:
                    txt = fh.read()
            if "CLC_OK" in txt:
                print("  ⚡ .clc 批次 [%d/%d] 导入 %d 个 (%.1fs)"
                      % (min(bi + bsz, n), n, len(chunk), _dt), flush=True)
            else:
                clc_failed = True
                print("  [回退] .clc 批量导入失败 (%s)，改走逐个创建兜底…"
                      % txt.strip()[:140], flush=True)
                break

        # 复核 .clc 导入结果，仅对缺失项走旧逐条创建兜底
        oFR = des.GetModule("FieldsReporter")
        now_after_clc = set(e.split("=")[0].strip() for e in exprs(oFR))
        created_by_clc = [o for o in pending if (a.prefix + o) in now_after_clc]
        still_missing = [o for o in pending if (a.prefix + o) not in now_after_clc]
        total_ok += len(created_by_clc)

        if still_missing:
            if not clc_failed:
                print("  [补齐] .clc 完成后仍有 %d 个未入表，走逐个创建补齐…"
                      % len(still_missing), flush=True)
            m_rem = len(still_missing)
            bsz2 = a.batch if a.batch and a.batch > 0 else m_rem
            import threading
            _stop = threading.Event()
            _printed = {"n": 0}

            def _watcher(total):
                while not _stop.is_set():
                    try:
                        if os.path.isfile(OHMIC_OUT):
                            with open(OHMIC_OUT, "r") as fh:
                                t = fh.read()
                            k = t.count("  OK   ") + t.count("  FAIL ")
                            if k >= _printed["n"] + 20 or (
                                    k >= total and _printed["n"] < total):
                                _printed["n"] = k
                                last = ""
                                for ln in t.splitlines():
                                    if ln.strip().startswith(("OK", "FAIL")):
                                        last = ln.strip()
                                print("     进度 %d/%d  %s"
                                      % (k, total, last[:64]), flush=True)
                    except Exception:
                        pass
                    time.sleep(1.5)

            _th = threading.Thread(target=_watcher, args=(m_rem,), daemon=True)
            _th.start()
            try:
                for bi in range(0, m_rem, bsz2):
                    chunk = still_missing[bi:bi + bsz2]
                    body = (OHMIC_TEMPLATE
                            .replace("__OUT__", OHMIC_OUT)
                            .replace("__OBJS__", repr(chunk))
                            .replace("__PREFIX__", a.prefix))
                    with open(OHMIC_PY, "w") as fh:
                        fh.write(body)
                    _t0 = time.time()
                    d.odesktop.RunScript(OHMIC_PY)
                    _dt = time.time() - _t0

                    txt = ""
                    if os.path.isfile(OHMIC_OUT):
                        with open(OHMIC_OUT, "r") as fh:
                            txt = fh.read()
                    ok = txt.count("  OK   ")
                    fl = txt.count("  FAIL ")
                    total_ok += ok
                    total_fail += fl
                    print("  兜底批次 [%d/%d] ok=%d fail=%d  累计 ok=%d"
                          "  (本批 %.1fs)"
                          % (min(bi + bsz2, m_rem), m_rem, ok, fl,
                             total_ok, _dt))
                    for line in txt.splitlines():
                        if "FAIL" in line or "ERR" in line:
                            print("     " + line.strip()[:150])
                    sys.stdout.flush()
            finally:
                _stop.set()

        print("")
        print("本轮合计: 成功 %d / 失败 %d" % (total_ok, total_fail))

        # 复核
        oFR = des.GetModule("FieldsReporter")
        now = set(e.split("=")[0].strip() for e in exprs(oFR))
        got = [o for o in objs if (a.prefix + o) in now]
        print("复核: 目标 %d 个中已有变量 %d 个" % (len(objs), len(got)))

        if not a.no_save and total_ok:
            proj.Save()
            print("工程已保存")
        else:
            print("（未保存）")

        # 结果目录护栏（保存后）
        ri = _results_info(proj, dname)
        print("结果目录: %d 个文件，%.1f MB" % (ri["files"], ri["mb"]))
        if ri["files"] == 0:
            print("!! 警告：结果目录为空！请立即检查")
            return 3
        return 0 if total_fail == 0 else 1
    finally:
        disconnect(d)


def cmd_dropvars(a):
    """删除场计算器命名表达式（只删表达式，不动几何、不动网格）。"""
    raw_names = (a.names or "").strip()
    if raw_names.startswith("@") and os.path.isfile(raw_names[1:]):
        with open(raw_names[1:], "r", encoding="utf-8", errors="replace") as fh:
            raw_names = fh.read().replace("\n", ",")
    names = [x.strip() for x in raw_names.split(",") if x.strip()]
    if not names:
        print("!! 没有指定变量名")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)

        oFR = des.GetModule("FieldsReporter")
        have = {}
        for e in exprs(oFR):
            have[e.split("=")[0].strip()] = e

        snap_before, rd = snap_results(proj, dname)
        print("结果快照  : %s" % ("%d 个文件" % len(snap_before)
                                  if snap_before else "目录不存在: %s" % rd))

        skip = [n for n in names if n not in have]
        todo = [n for n in names if n in have]
        for n in skip:
            print("  [跳过] %-24s 不存在" % n)
        ok, fail = [], []
        print("待删除 %d 个（不存在 %d 个）—— 优先一次数组调用批量删除"
              % (len(todo), len(skip)), flush=True)
        if todo:
            # ---- 快速路径：单次 DeleteNamedExpr(list) 批量删除（100 个约 1.6 s）----
            _t0 = time.time()
            try:
                oFR.DeleteNamedExpr(todo)
                print("  ⚡ 批量 DeleteNamedExpr(%d 个) 完成 (%.1f s)"
                      % (len(todo), time.time() - _t0), flush=True)
            except Exception as e:
                print("  [回退] 批量 DeleteNamedExpr 失败 (%s)，改走逐条删除兜底…"
                      % str(e)[:120], flush=True)

            now0 = set(e.split("=")[0].strip() for e in exprs(oFR))
            rem = [n for n in todo if n in now0]

            # ---- 兜底路径：仅对批量调用未删掉的残留项走旧 IronPython 逐条循环 ----
            if rem:
                print("  [兜底] 仍有 %d 个待逐条删除…" % len(rem), flush=True)
                body = (DROP_TEMPLATE
                        .replace("__OUT__", DROP_OUT)
                        .replace("__NAMES__", repr(rem)))
                if os.path.isfile(DROP_OUT):
                    try:
                        os.remove(DROP_OUT)
                    except Exception:
                        pass
                with open(DROP_PY, "w") as fh:
                    fh.write(body)

                import threading
                _stop = threading.Event()
                _printed = {"n": 0}

                def _watch(total):
                    while not _stop.is_set():
                        try:
                            if os.path.isfile(DROP_OUT):
                                with open(DROP_OUT, "r") as fh:
                                    t = fh.read()
                                k = t.count("  OK   ") + t.count("  FAIL ")
                                if k >= _printed["n"] + 50 or (
                                        k >= total and _printed["n"] < total):
                                    _printed["n"] = k
                                    print("     已删 %d/%d" % (k, total),
                                          flush=True)
                        except Exception:
                            pass
                        time.sleep(1.5)

                _th = threading.Thread(target=_watch, args=(len(rem),),
                                       daemon=True)
                _th.start()
                _t1 = time.time()
                try:
                    d.odesktop.RunScript(DROP_PY)
                finally:
                    _stop.set()
                print("  兜底脚本返回 %.1f s" % (time.time() - _t1))

                txt = ""
                if os.path.isfile(DROP_OUT):
                    with open(DROP_OUT, "r") as fh:
                        txt = fh.read()
                for line in txt.splitlines():
                    if "FAIL" in line or "ERR" in line:
                        print("     " + line.strip()[:150])
                now0 = set(e.split("=")[0].strip() for e in exprs(oFR))

            ok = [n for n in todo if n not in now0]
            fail = [n for n in todo if n in now0]

        print("")
        print("删除 %d / 失败 %d / 跳过 %d" % (len(ok), len(fail), len(skip)))

        if ok and not a.no_save:
            mid, _ = snap_results(proj, dname)
            safe, msgs = diff_results(snap_before, mid)
            if not safe:
                print("!! 保存前结果目录就有变化，拒绝保存")
                for m in msgs:
                    print("   %s" % m)
                return 3
            proj.Save()
            print("工程已保存")

        # 复核
        now = set(e.split("=")[0].strip() for e in exprs(oFR))
        left = [n for n in names if n in now]
        print("复核      : 目标 %d 个中仍存在 %d 个" % (len(names), len(left)))

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录  : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        if not safe:
            return 3
        return 0 if not fail else 1
    finally:
        disconnect(d)


def cmd_delsheets(a):
    """删除剖面/片体（仅 Sheets / Non Model 组；不碰 Solids、不碰网格）。"""
    names = _parse_list_arg(a.objects)
    if not names:
        print("!! 没有指定片体名")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)
        ed = des.SetActiveEditor("3D Modeler")
        om = obj_map(ed)
        sheets = set(n for n, g in om.items() if g in ("Sheets", "Non Model"))

        snap_before, rd = snap_results(proj, dname)
        print("结果快照  : %s" % ("%d 个文件" % len(snap_before)
                                  if snap_before else "目录不存在: %s" % rd))

        ok, skip = [], []
        for n in names:
            if n not in om:
                skip.append(n)
                print("  [跳过] %-30s 设计里不存在" % n)
            elif n not in sheets:
                skip.append(n)
                print("  [跳过] %-30s 不是片体（%s 组），拒绝删除"
                      % (n, om[n]))
            else:
                ok.append(n)
                print("  [删除] %-30s （%s）" % (n, om[n]))
            sys.stdout.flush()

        if ok:
            try:
                ed.Delete(["NAME:Selections", "Selections:=", ",".join(ok)])
            except Exception as e:
                print("!! Delete 调用失败: %s" % str(e)[:200])
                return 3

        # 复核
        om2 = obj_map(ed)
        left = [n for n in ok if n in om2]
        print("复核      : 目标 %d 个中仍存在 %d 个" % (len(ok), len(left)))

        if ok and not a.no_save:
            mid, _ = snap_results(proj, dname)
            safe, msgs = diff_results(snap_before, mid)
            if not safe:
                print("!! 保存前结果目录就有变化，拒绝保存")
                for m in msgs:
                    print("   %s" % m)
                return 3
            proj.Save()
            print("工程已保存")

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录  : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        if not safe:
            return 3
        return 0 if not left else 1
    finally:
        disconnect(d)


def cmd_oldprefix(a):
    """给片体加 OLD_ 前缀（改名不删除；仅 Sheets / Non Model 组）。"""
    names = _parse_list_arg(a.objects)
    if not names:
        print("!! 没有指定片体名")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)
        ed = des.SetActiveEditor("3D Modeler")
        om = obj_map(ed)
        sheets = set(n for n, g in om.items() if g in ("Sheets", "Non Model"))

        snap_before, rd = snap_results(proj, dname)
        print("结果快照  : %s" % ("%d 个文件" % len(snap_before)
                                  if snap_before else "目录不存在: %s" % rd))

        todo, skip = [], []
        for n in names:
            if n not in om:
                skip.append(n)
                print("  [跳过] %-30s 设计里不存在" % n)
            elif n not in sheets:
                skip.append(n)
                print("  [跳过] %-30s 不是片体（%s 组）" % (n, om[n]))
            elif n.startswith("OLD_"):
                skip.append(n)
                print("  [跳过] %-30s 已带 OLD_ 前缀" % n)
            else:
                todo.append(n)
        sys.stdout.flush()

        done, fail = [], []
        rem_todo = list(todo)
        if len(rem_todo) >= 2:
            py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_oldpfx.py")
            _script = (
                "# -*- coding: utf-8 -*-\n"
                + _iron_locate_design_snippet(str(proj.GetName()), dname)
                + "NAMES = %r\n"
                "oEd = oDes.SetActiveEditor('3D Modeler')\n"
                "for n in NAMES:\n"
                "    try:\n"
                "        oEd.ChangeProperty(['NAME:AllTabs', ['NAME:Geometry3DAttributeTab',"
                " ['NAME:PropServers', n], ['NAME:ChangedProps', ['NAME:Name', 'Value:=', 'OLD_' + n]]]])\n"
                "    except Exception:\n"
                "        pass\n"
            ) % (rem_todo,)
            _t0 = time.time()
            try:
                with open(py_p, "w", encoding="utf-8") as fh:
                    fh.write(_script)
                d.odesktop.RunScript(py_p)
            except Exception:
                pass
            om_mid = obj_map(ed)
            still = []
            for n in rem_todo:
                newn = "OLD_" + n
                if newn in om_mid:
                    done.append(n)
                    if len(done) <= 30:
                        print("  [改名] %s -> %s" % (n, newn))
                else:
                    still.append(n)
            if len(done) > 30:
                print("  … 其余 %d 个已改名" % (len(done) - 30))
            if done:
                print("  ⚡ 批量改名 %d/%d 个 (%.1f s)"
                      % (len(done), len(rem_todo), time.time() - _t0),
                      flush=True)
            rem_todo = still

        for n in rem_todo:
            newn = "OLD_" + n
            try:
                ed.ChangeProperty(
                    ["NAME:AllTabs",
                     ["NAME:Geometry3DAttributeTab",
                      ["NAME:PropServers", n],
                      ["NAME:ChangedProps",
                       ["NAME:Name", "Value:=", newn]]]])
                print("  [改名] %s -> %s" % (n, newn))
                done.append(n)
            except Exception as e:
                print("  [失败] %-30s %s" % (n, str(e)[:120]))
                fail.append(n)
            sys.stdout.flush()

        # 复核：新名字应出现在物体表里
        om2 = obj_map(ed)
        left = [n for n in done if ("OLD_" + n) not in om2]
        print("复核      : 改名 %d 个，未确认 %d 个" % (len(done), len(left)))

        if done and not a.no_save:
            mid, _ = snap_results(proj, dname)
            safe, msgs = diff_results(snap_before, mid)
            if not safe:
                print("!! 保存前结果目录就有变化，拒绝保存")
                for m in msgs:
                    print("   %s" % m)
                return 3
            proj.Save()
            print("工程已保存")

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录  : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        if not safe:
            return 3
        return 0 if not (fail or left) else 1
    finally:
        disconnect(d)


def cmd_delreports(a):
    """删除报表（ReportSetup.DeleteReports；不动几何、网格与解）。"""
    names = _parse_list_arg(a.names)
    if not names:
        print("!! 没有指定报表名")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)

        oRS = des.GetModule("ReportSetup")
        try:
            have = [str(x) for x in oRS.GetAllReportNames()]
        except Exception:
            have = []

        snap_before, rd = snap_results(proj, dname)
        print("结果快照  : %s" % ("%d 个文件" % len(snap_before)
                                  if snap_before else "目录不存在: %s" % rd))

        have_set = set(have)
        skip = [n for n in names if n not in have_set]
        todo = list(dict.fromkeys(n for n in names if n in have_set))
        for n in skip:
            print("  [跳过] %-28s 不存在" % n)
        ok, fail = [], []
        if todo:
            _t0 = time.time()
            try:
                oRS.DeleteReports(todo)
                print("  ⚡ 批量 DeleteReports(%d 个) 完成 (%.1f s)"
                      % (len(todo), time.time() - _t0), flush=True)
            except Exception as e:
                print("  [回退] 批量 DeleteReports 失败 (%s)，改走逐个删除…"
                      % str(e)[:110], flush=True)
            try:
                mid_set = set(str(x) for x in oRS.GetAllReportNames())
            except Exception:
                mid_set = set(todo)
            for n in todo:
                if n not in mid_set:
                    ok.append(n)
                    print("  [删除] %-28s OK" % n)
                else:
                    try:
                        oRS.DeleteReports([n])
                        ok.append(n)
                        print("  [删除] %-28s OK" % n)
                    except Exception as e:
                        fail.append(n)
                        print("  [失败] %-28s %s" % (n, str(e)[:110]))
            sys.stdout.flush()

        print("")
        print("删除 %d / 失败 %d / 跳过 %d" % (len(ok), len(fail), len(skip)))

        if ok and not a.no_save:
            mid, _ = snap_results(proj, dname)
            safe, msgs = diff_results(snap_before, mid)
            if not safe:
                print("!! 保存前结果目录就有变化，拒绝保存")
                for m in msgs:
                    print("   %s" % m)
                return 3
            proj.Save()
            print("工程已保存")

        try:
            now = [str(x) for x in oRS.GetAllReportNames()]
            left = [n for n in names if n in now]
        except Exception:
            left = []
        print("复核      : 目标 %d 个中仍存在 %d 个" % (len(names), len(left)))

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录  : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        if not safe:
            return 3
        return 0 if not fail else 1
    finally:
        disconnect(d)


def cmd_delfplots(a):
    """删除场图（FieldsReporter.DeleteFieldPlot；不动几何、网格与解）。"""
    names = _parse_list_arg(a.names)
    if not names:
        print("!! 没有指定场图名")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % str(proj.GetName()))
        print("设计 : %s" % dname)

        oFR = des.GetModule("FieldsReporter")
        try:
            have = [str(x) for x in oFR.GetFieldPlotNames()]
        except Exception:
            have = []

        snap_before, rd = snap_results(proj, dname)
        print("结果快照  : %s" % ("%d 个文件" % len(snap_before)
                                  if snap_before else "目录不存在: %s" % rd))

        have_set = set(have)
        skip = [n for n in names if n not in have_set]
        todo = list(dict.fromkeys(n for n in names if n in have_set))
        for n in skip:
            print("  [跳过] %-28s 不存在" % n)
        ok, fail = [], []
        if todo:
            _t0 = time.time()
            try:
                oFR.DeleteFieldPlot(todo)
                print("  ⚡ 批量 DeleteFieldPlot(%d 个) 完成 (%.1f s)"
                      % (len(todo), time.time() - _t0), flush=True)
            except Exception as e:
                print("  [回退] 批量 DeleteFieldPlot 失败 (%s)，改走逐个删除…"
                      % str(e)[:110], flush=True)
            try:
                mid_set = set(str(x) for x in oFR.GetFieldPlotNames())
            except Exception:
                mid_set = set(todo)
            for n in todo:
                if n not in mid_set:
                    ok.append(n)
                    print("  [删除] %-28s OK" % n)
                else:
                    try:
                        oFR.DeleteFieldPlot([n])
                        ok.append(n)
                        print("  [删除] %-28s OK" % n)
                    except Exception as e:
                        fail.append(n)
                        print("  [失败] %-28s %s" % (n, str(e)[:110]))
            sys.stdout.flush()

        print("")
        print("删除 %d / 失败 %d / 跳过 %d" % (len(ok), len(fail), len(skip)))

        if ok and not a.no_save:
            mid, _ = snap_results(proj, dname)
            safe, msgs = diff_results(snap_before, mid)
            if not safe:
                print("!! 保存前结果目录就有变化，拒绝保存")
                for m in msgs:
                    print("   %s" % m)
                return 3
            proj.Save()
            print("工程已保存")

        try:
            now = [str(x) for x in oFR.GetFieldPlotNames()]
            left = [n for n in names if n in now]
        except Exception:
            left = []
        print("复核      : 目标 %d 个中仍存在 %d 个" % (len(names), len(left)))

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录  : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        if not safe:
            return 3
        return 0 if not fail else 1
    finally:
        disconnect(d)


def _build_scale_args(mode="limits", smin=0.0, smax=1e8, levels=10, unit_id=None):
    """构造 FieldsReporter.SetPlotFolderSettings 的完整 FieldsPlotSettings 参数。

    AEDT 实测要求 FieldsPlotSettings 必须包含 ColorMapSettings / Scale3DSettings /
    Marker3DSettings / Arrow3DSettings 四个完整子块，否则 SetPlotFolderSettings 不报错
    但会静默忽略整个 Scale3DSettings。

    mode: "limits" (ScaleType=1, Use Limits) | "auto" (ScaleType=0, Auto)
    unit_id: None=不传 unit，保留场图自身当前单位（兼容各 AEDT 版本枚举差异，如 2026.1 中 A/m² 为 313）。
    """
    sc = ["NAME:Scale3DSettings"]
    if unit_id is not None:
        sc.extend(["unit:=", int(unit_id)])
    if mode == "auto":
        sc.extend([
            "m_nLevels:=", max(2, int(levels)),
            "log:=", False,
            "dB:=", False,
            "ScaleType:=", 0,
        ])
    else:
        sc.extend([
            "m_nLevels:=", max(2, int(levels)),
            "minvalue:=", float(smin),
            "maxvalue:=", float(smax),
            "log:=", False,
            "dB:=", False,
            "ScaleType:=", 1,
            "ValueNumberFormatTypeAuto:=", 0,
            "ValueNumberFormatTypeScientific:=", True,
            "ValueNumberFormatWidth:=", 11,
            "ValueNumberFormatPrecision:=", 3,
        ])
    return [
        "NAME:FieldsPlotSettings",
        "Real time mode:=", True,
        [
            "NAME:ColorMapSettings",
            "ColorMapType:=", "Spectrum",
            "SpectrumType:=", "Rainbow",
            "UniformColor:=", [127, 255, 255],
            "RampColor:=", [255, 127, 127],
        ],
        sc,
        [
            "NAME:Marker3DSettings",
            "MarkerType:=", 0,
            "MarkerMapSize:=", False,
            "MarkerMapColor:=", False,
            "MarkerSize:=", 0.25,
        ],
        [
            "NAME:Arrow3DSettings",
            "ArrowType:=", 1,
            "ArrowMapSize:=", False,
            "ArrowMapColor:=", True,
            "ShowArrowTail:=", True,
            "ArrowSize:=", 0.1,
        ],
    ]


def _plot_folders_from_aedt(proj, dname):
    """从 .aedt 的 FieldsPlotManagerID 块用 mmap 解析 {场图名: PlotFolder}。

    对 MaxwellPost 创建的场图，PlotFolder == 场图名；
    对手工建的场图（如放在 J / Mag_J 文件夹下），可精确解析其真实文件夹名。
    """
    aedt = os.path.join(str(proj.GetPath()), str(proj.GetName()) + ".aedt")
    if not os.path.isfile(aedt) or os.path.getsize(aedt) == 0:
        return {}
    try:
        with open(aedt, "rb") as fh:
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                tgt, end = _aedt_find_design_span(mm, dname, allow_2d=True)
                if tgt < 0:
                    return {}
                fs = mm.find(b"$begin 'FieldsPlotManagerID'", tgt, end)
                if fs < 0:
                    return {}
                fe = mm.find(b"$end 'FieldsPlotManagerID'", fs, end)
                blk = mm[fs:(fe if fe > fs else min(fs + 2000000, end))].decode(
                    "utf-8", errors="replace")
    except Exception:
        return {}
    # 匹配每个 FieldPlot 块里的 Name='...' 与 PlotFolder='...'
    out = {}
    for m in re.finditer(r"\$begin 'FieldPlot\d+'(.*?)\$end 'FieldPlot\d+'", blk, re.S):
        seg = m.group(1)
        nm = re.search(r"Name='([^']+)'", seg)
        pf = re.search(r"PlotFolder='([^']+)'", seg)
        if nm and pf:
            out[nm.group(1)] = pf.group(1)
    return out


def cmd_fplotscale(a):
    """批量修改已有场图的 Scale（Use Limits 指定 Min/Max，或恢复 Auto）。

    不动几何、不动网格、不影响求解结果。
    """
    names = _parse_list_arg(a.names)
    if not names:
        print("!! 没有指定场图名")
        return 2
    mode = (getattr(a, "mode", "limits") or "limits").strip().lower()
    if mode not in ("limits", "auto"):
        print("!! --mode 只能是 limits 或 auto，得到: %r" % mode)
        return 2
    smin = smax = None
    if mode == "limits":
        try:
            smin = float(a.min)
            smax = float(a.max)
        except Exception:
            print("!! Scale 范围无效: min=%r max=%r" % (a.min, a.max))
            return 2
        if smax <= smin:
            print("!! Scale 上限必须大于下限: min=%g max=%g" % (smin, smax))
            return 2
    try:
        levels = max(2, int(getattr(a, "levels", 10) or 10))
    except Exception:
        levels = 10

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        pname = str(proj.GetName())
        des = get_design(proj)
        dname = str(des.GetName())
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)

        oFR = des.GetModule("FieldsReporter")
        try:
            have_set = set(str(x) for x in oFR.GetFieldPlotNames())
        except Exception:
            have_set = set()

        snap_before, rd = snap_results(proj, dname)
        print("结果快照  : %s" % ("%d 个文件" % len(snap_before)
                                  if snap_before else "目录不存在: %s" % rd))

        skip = [n for n in names if n not in have_set]
        todo = list(dict.fromkeys(n for n in names if n in have_set))
        for n in skip:
            print("  [跳过] %-28s 不存在" % n)
        if not todo:
            print("没有可修改的场图")
            return 1

        fmap = _plot_folders_from_aedt(proj, dname)
        # 按文件夹去重，避免同文件夹内多个场图重复调用
        folder_jobs = []
        seen_folders = set()
        for n in todo:
            fld = fmap.get(n) or n
            if fld not in seen_folders:
                seen_folders.add(fld)
                folder_jobs.append((n, fld))

        scale_args = _build_scale_args(
            mode=mode, smin=smin or 0.0, smax=smax or 1e8,
            levels=levels, unit_id=None)
        if mode == "limits":
            print("Scale 设置: Use Limits  min=%.6g  max=%.6g  色阶=%d（保留各场图原单位）"
                  % (smin, smax, levels))
        else:
            print("Scale 设置: Auto  色阶=%d" % levels)

        ok, fail = [], []
        _t0 = time.time()
        # 进程内 IronPython 一次批处理改完全部场图文件夹
        py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_fpscale.py")
        out_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_fpscale_out.txt")
        if os.path.isfile(out_p):
            try:
                os.remove(out_p)
            except OSError:
                pass
        _lines = [
            "# -*- coding: utf-8 -*-",
            _iron_locate_design_snippet(pname, dname),
            "JOBS = %r" % folder_jobs,
            "ARGS = %r" % scale_args,
            "OUT = %r" % out_p,
            "oFR = oDes.GetModule('FieldsReporter')",
            "f = open(OUT, 'w')",
            "for nm, fld in JOBS:",
            "    try:",
            "        oFR.SetPlotFolderSettings(fld, ARGS)",
            r"        f.write('OK|' + nm + '|' + fld + '\n')",
            "    except Exception as e:",
            "        # 若 .aedt 未保存导致文件夹名与场图名不一致，再试一次直接用场图名",
            "        if fld != nm:",
            "            try:",
            "                oFR.SetPlotFolderSettings(nm, ARGS)",
            r"                f.write('OK|' + nm + '|' + nm + '\n')",
            "                continue",
            "            except Exception:",
            "                pass",
            r"        f.write('FAIL|' + nm + '|' + str(e)[:110] + '\n')",
            "f.close()",
        ]
        res_map = {}
        try:
            with open(py_p, "w", encoding="utf-8") as fh:
                fh.write("\n".join(_lines) + "\n")
            d.odesktop.RunScript(py_p)
            if os.path.isfile(out_p):
                with open(out_p, "r", encoding="utf-8", errors="replace") as fh:
                    for ln in fh:
                        parts = ln.strip().split("|", 2)
                        if len(parts) >= 2:
                            res_map[parts[1]] = (parts[0], parts[2] if len(parts) > 2 else "")
        except Exception as e:
            print("  [回退] IronPython 批量设 Scale 异常 (%s)，改走 gRPC…" % str(e)[:90])

        for nm, fld in folder_jobs:
            st = res_map.get(nm)
            if st and st[0] == "OK":
                ok.append(nm)
                print("  [OK]   %-28s (folder=%s)" % (nm, st[1]))
            else:
                try:
                    oFR.SetPlotFolderSettings(fld, scale_args)
                    ok.append(nm)
                    print("  [OK]   %-28s (folder=%s)" % (nm, fld))
                except Exception as e:
                    fail.append(nm)
                    print("  [失败] %-28s %s" % (nm, str(e)[:110]))
        print("  ⚡ 批量设 Scale 完成: 成功 %d / 失败 %d / 跳过 %d (%.1f s)"
              % (len(ok), len(fail), len(skip), time.time() - _t0))

        if ok and not a.no_save:
            mid, _ = snap_results(proj, dname)
            safe, msgs = diff_results(snap_before, mid)
            if not safe:
                print("!! 保存前结果目录就有变化，拒绝保存")
                for m in msgs:
                    print("   %s" % m)
                return 3
            proj.Save()
            print("工程已保存")

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录  : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        if not safe:
            return 3
        return 0 if not fail else 1
    finally:
        disconnect(d)


def cmd_mats(a):
    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        des = get_design(proj)
        ed = des.SetActiveEditor("3D Modeler")
        om = obj_map(ed)
        _bg = _iron_batch_geom(d, str(proj.GetName()), str(des.GetName()),
                               sorted(om), need_mat=True, ed=ed)
        mats = {}
        for n in sorted(om):
            m = str(_bg["mats"].get(n, "?"))
            m = m.split(":")[0].strip() if m.startswith("$") else m
            mats.setdefault(m, []).append(n)
        for m in sorted(mats, key=lambda k: -len(mats[k])):
            print("  %-28s %4d" % (m, len(mats[m])))
        return 0
    finally:
        disconnect(d)


_VIEW_CS_TOP_ZM90 = "ViewCS_Top_Zm90"


def _apply_view_preset(ed, preset="top_zm90", fit=True):
    """调整 3D Modeler 当前视口视角（自动还原原工作坐标系，不动几何与网格）。

    preset:
      - "top_zm90": Top 视角 + 视角/坐标系绕 Z 轴转 -90°（画面逆时针转 90°，+X 朝上、+Y 朝左）
      - "top":      Global 标准 Top 视角（+X 朝右、+Y 朝上）
    """
    preset = (preset or "top_zm90").strip().lower()
    if preset == "top":
        ed.SetTopDownViewDirectionForActiveView("Global")
        if fit:
            ed.FitAll()
        return "Global"

    if preset != "top_zm90":
        raise ValueError("不支持的视图预设: %r" % (preset,))

    prev_cs = str(ed.GetActiveCoordinateSystem())
    existing = set(str(x) for x in ed.GetCoordinateSystems())
    if _VIEW_CS_TOP_ZM90 not in existing:
        try:
            ed.SetWCS([
                "NAME:SetWCS Parameter",
                "Working Coordinate System:=", "Global",
                "RegionDepCSOk:=", False,
            ])
            ed.CreateRelativeCS(
                [
                    "NAME:RelativeCSParameters",
                    "Mode:=", "Axis/Position",
                    "OriginX:=", "0mm",
                    "OriginY:=", "0mm",
                    "OriginZ:=", "0mm",
                    "XAxisXvec:=", "0mm",
                    "XAxisYvec:=", "-1mm",
                    "XAxisZvec:=", "0mm",
                    "YAxisXvec:=", "1mm",
                    "YAxisYvec:=", "0mm",
                    "YAxisZvec:=", "0mm",
                ],
                [
                    "NAME:Attributes",
                    "Name:=", _VIEW_CS_TOP_ZM90,
                ],
            )
        finally:
            try:
                ed.SetWCS([
                    "NAME:SetWCS Parameter",
                    "Working Coordinate System:=", prev_cs,
                    "RegionDepCSOk:=", False,
                ])
            except Exception:
                pass

    ed.SetTopDownViewDirectionForActiveView(_VIEW_CS_TOP_ZM90)
    if fit:
        ed.FitAll()
    return _VIEW_CS_TOP_ZM90


def cmd_vieworient(a):
    """将当前 3D 视口调整为指定视角预设（默认 Top + 绕 Z 轴 -90°）。"""
    preset = (getattr(a, "preset", "top_zm90") or "top_zm90").strip().lower()
    fit = not bool(getattr(a, "no_fit", False))
    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        pname = str(proj.GetName())
        des = get_design(proj)
        dname = str(des.GetName())
        ed = des.SetActiveEditor("3D Modeler")
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)

        snap_before, _ = snap_results(proj, dname)
        cs_used = _apply_view_preset(ed, preset=preset, fit=fit)
        label = "Top + 绕 Z 轴 -90°（画面逆时针 90°）" if preset == "top_zm90" else "标准 Top（Global）"
        print("视图 : %s (CS=%s%s)" % (label, cs_used, ", FitAll" if fit else ""))

        after, _ = snap_results(proj, dname)
        safe, msgs = diff_results(snap_before, after)
        print("结果目录 : %s" % ("完好" if safe else "!! 异常 !!"))
        for m in msgs:
            print("   %s" % m)
        return 0 if safe else 3
    finally:
        disconnect(d)


def cmd_jplot(a):
    """对指定 copper 实体建 J 场图（Mag_J / Vector_J），场图名 = 实体名。"""
    objs = _parse_list_arg(a.objects)
    if not objs:
        print("!! 没有指定物体")
        return 2
    types = [t.strip() for t in a.types.split(",") if t.strip()]
    types = [t for t in types if t in ("Mag", "Vector")]
    if not types:
        print("!! J 类型无效（只能选 Mag / Vector）")
        return 2

    scale_args = None
    _smax_raw = str(getattr(a, "scale_max", "") or "").strip()
    if _smax_raw:
        try:
            _smin = float(getattr(a, "scale_min", 0.0) or 0.0)
            _smax = float(_smax_raw)
            _slvl = max(2, int(getattr(a, "scale_levels", 10) or 10))
        except Exception:
            print("!! Scale 参数无效: min=%r max=%r"
                  % (getattr(a, "scale_min", ""), _smax_raw))
            return 2
        if _smax <= _smin:
            print("!! Scale 上限必须大于下限: min=%g max=%g" % (_smin, _smax))
            return 2
        # unit_id=None 保留场图当前单位（避免不同 AEDT 版本单位枚举 ID 变化，如 2026.1 为 313）
        scale_args = _build_scale_args("limits", _smin, _smax, _slvl, unit_id=None)

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        pname = str(proj.GetName())
        des = get_design(proj)
        dname = str(des.GetName())
        ed = des.SetActiveEditor("3D Modeler")
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)

        om = obj_map(ed)
        miss = [o for o in objs if o not in om]
        if miss:
            print("!! 物体不存在: %s" % ", ".join(miss))
            print("!! 未做任何修改")
            return 2

        try:
            cu = set(str(x) for x in ed.GetObjectsByMaterial("copper"))
            for o in objs:
                if o not in cu:
                    print("   [提示] %s 的材料不是 copper" % o)
        except Exception:
            pass

        # 极速解析 setup 与 Freq（走原生 COM + mmap .aedt，约 0.7s；
        # 避免 m3d.setups 触发 PyAEDT 整文件解析 418MB .aedt 耗时 ~18s）
        m3d = None
        setup = _resolve_setup(None, des, proj, "")
        intr = {}
        try:
            _aedt_j = os.path.join(str(proj.GetPath()), pname + ".aedt")
            _vc_j = _varcols_from_file(_aedt_j, dname)
            if _vc_j.get("Freq"):
                intr["Freq"] = _vc_j["Freq"][-1]
        except Exception:
            pass
        if not setup or not intr:
            from ansys.aedt.core import Maxwell3d
            from aedt_env import AEDT_VERSION
            m3d = Maxwell3d(project=pname, design=dname, version=AEDT_VERSION,
                            port=a.port, new_desktop=False, close_on_exit=False)
            if not setup:
                setup = str(m3d.nominal_adaptive)
            setup_name = setup.split(":")[0].strip()
            for _so in m3d.setups:
                if str(_so.name) == setup_name:
                    intr = dict(_so.default_intrinsics)
                    break
        intr["Phase"] = a.phase
        print("内禀变量: %s" % intr)
        print("解上下文: %s" % setup)
        print("J 类型  : %s" % ", ".join(types))
        print("相位    : %s" % a.phase)
        if scale_args is not None:
            print("色标    : Use Limits  min=%.6g  max=%.6g A/m²  色阶=%d"
                  % (_smin, _smax, _slvl))
        else:
            print("色标    : Auto（默认）")
        print("-" * 74)

        # 命名规则（AEDT 场图名全局唯一，同名会互相覆盖 —— 坑 #47 实验）：
        #   Mag_J    -> 实体名
        #   Vector_J -> 实体名_V
        qmap = {"Mag": ("Mag_J", ""), "Vector": ("Vector_J", "_V")}

        oFR = des.GetModule("FieldsReporter")

        def plot_names():
            try:
                return [str(x) for x in oFR.GetFieldPlotNames()]
            except Exception:
                return []

        exist = set(plot_names())
        jobs = [(o, t, qmap[t][0], o + qmap[t][1])
                for o in objs for t in types]

        # 1) 一次性批量删除所有同名旧场图（1 次 DeleteFieldPlot 取代逐个删）
        to_del = [target for _o, _t, _q, target in jobs if target in exist]
        if to_del:
            try:
                oFR.DeleteFieldPlot(to_del)
                print("   ⚡ 批量删除同名旧场图 %d 个" % len(to_del), flush=True)
                exist -= set(to_del)
            except Exception as e:
                print("   [回退] 批量删旧场图失败 (%s)，改走逐个删…" % str(e)[:90])
                for target in to_del:
                    try:
                        oFR.DeleteFieldPlot([target])
                        exist.discard(target)
                        print("   [删旧] %s" % target)
                    except Exception:
                        pass

        # 2) 批量直调 oFR.CreateFieldPlot（进程内 IronPython 一次展开 GetFaceIDs，
        #    彻底绕开 PyAEDT create_fieldplot_surface 每面片 1 次 GetObjectNameByFaceID 的 O(N*F) gRPC）
        total_ok = total_fail = 0
        intr_str = "".join("%s='%s' " % (k, v) for k, v in intr.items())
        nonmodel_set = set(n for n, g in om.items() if g == "Non Model")
        _t_jp = time.time()
        py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_jplot.py")
        out_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_jplot_out.txt")
        if os.path.isfile(out_p):
            try:
                os.remove(out_p)
            except OSError:
                pass
        _jp_lines = [
            "# -*- coding: utf-8 -*-",
            _iron_locate_design_snippet(pname, dname),
            "JOBS = %r" % [[o, q, target, (o in nonmodel_set)] for o, _t, q, target in jobs],
            "SETUP = %r" % setup,
            "INTR = %r" % intr_str,
            "SURF = %r" % bool(a.surface_only),
            "SCALE_ARGS = %r" % scale_args,
            "OUT = %r" % out_p,
            "oEd = oDes.SetActiveEditor('3D Modeler')",
            "oFR = oDes.GetModule('FieldsReporter')",
            "f = open(OUT, 'w')",
            "face_cache = {}",
            "for obj, qty, target, is_nm in JOBS:",
            "    try:",
            "        if SURF:",
            "            if obj not in face_cache:",
            "                face_cache[obj] = [str(x) for x in oEd.GetFaceIDs(obj)]",
            "            fids = face_cache[obj]",
            "            if not fids:",
            r"                f.write('FAIL|' + target + '|no faces\n')",
            "                continue",
            "            ginfo = [1, 'Surface', ('NonModelFaceList' if is_nm else 'FacesList'), len(fids)] + fids",
            "            pset = ['NAME:PlotOnSurfaceSettings', 'Filled:=', False, 'IsoValType:=', 'Fringe',"
            " 'SmoothShade:=', True, 'AddGrid:=', False, 'MapTransparency:=', True, 'Refinement:=', 0,"
            " 'Transparency:=', 0, 'SmoothingLevel:=', 0,"
            " ['NAME:Arrow3DSpacingSettings', 'ArrowUniform:=', True, 'ArrowSpacing:=', 0,"
            " 'MinArrowSpacing:=', 0, 'MaxArrowSpacing:=', 0], 'GridColor:=', [255, 255, 255]]",
            "        else:",
            "            ginfo = [1, 'Volume', 'ObjList', 1, obj]",
            "            pset = ['NAME:PlotOnVolumeSettings', 'PlotIsoSurface:=', True, 'PointSize:=', 1,"
            " 'Refinement:=', 0, 'CloudSpacing:=', 0.5, 'CloudMinSpacing:=', -1, 'CloudMaxSpacing:=', -1,"
            " ['NAME:Arrow3DSpacingSettings', 'ArrowUniform:=', True, 'ArrowSpacing:=', 0,"
            " 'MinArrowSpacing:=', 0, 'MaxArrowSpacing:=', 0]]",
            "        args = ['NAME:' + target, 'SolutionName:=', SETUP, 'QuantityName:=', qty,"
            " 'PlotFolder:=', target, 'UserSpecifyName:=', 1, 'UserSpecifyFolder:=', 1,"
            " 'StreamlinePlot:=', False, 'AdjacentSidePlot:=', False, 'FullModelPlot:=', False,"
            " 'IntrinsicVar:=', INTR, 'PlotGeomInfo:=', ginfo, 'FilterBoxes:=', [0],"
            " pset, 'EnableGaussianSmoothing:=', False, 'SurfaceOnly:=', bool(SURF)]",
            "        oFR.CreateFieldPlot(args, 'Field')",
            "        if SCALE_ARGS is not None:",
            "            try:",
            "                oFR.SetPlotFolderSettings(target, SCALE_ARGS)",
            "            except Exception as _se:",
            r"                f.write('SCALE_FAIL|' + target + '|' + str(_se)[:90] + '\n')",
            "                continue",
            r"        f.write('OK|' + target + '\n')",
            "    except Exception as e:",
            r"        f.write('FAIL|' + target + '|' + str(e)[:90] + '\n')",
            "f.close()",
        ]
        jp_res = {}
        try:
            with open(py_p, "w", encoding="utf-8") as fh:
                fh.write("\n".join(_jp_lines) + "\n")
            d.odesktop.RunScript(py_p)
            if os.path.isfile(out_p):
                with open(out_p, "r", encoding="utf-8", errors="replace") as fh:
                    for ln in fh:
                        parts = ln.strip().split("|", 2)
                        if len(parts) >= 2:
                            jp_res[parts[1]] = (parts[0], parts[2] if len(parts) > 2 else "")
        except Exception as e:
            print("   [回退] IronPython 批量建场图异常 (%s)，走 PyAEDT 兜底…" % str(e)[:90])

        after_fast = set(plot_names())
        fallback_jobs = []
        for o, t, q, target in jobs:
            if target in after_fast:
                st = jp_res.get(target)
                if scale_args is not None and st and st[0] == "SCALE_FAIL":
                    try:
                        oFR.SetPlotFolderSettings(target, scale_args)
                    except Exception as _se:
                        print("   [警告] %-30s 设 Scale 失败: %s"
                              % (target, str(_se)[:80]))
                total_ok += 1
                exist.add(target)
                print("   [OK]   %-30s <- %s%s"
                      % (target, q, "（纯表面）" if a.surface_only else ""))
            else:
                fallback_jobs.append((o, t, q, target))
        if total_ok:
            print("   ⚡ 批量直建场图 %d/%d 个 (%.1f s)"
                  % (total_ok, len(jobs), time.time() - _t_jp), flush=True)

        # 3) 仅对缺失项按需初始化 PyAEDT 逐个兜底
        if fallback_jobs and m3d is None:
            from ansys.aedt.core import Maxwell3d
            from aedt_env import AEDT_VERSION
            m3d = Maxwell3d(project=pname, design=dname, version=AEDT_VERSION,
                            port=a.port, new_desktop=False, close_on_exit=False)
        for o, t, q, target in fallback_jobs:
            try:
                if target in exist:
                    m3d.post.delete_field_plot(target)
                if a.surface_only:
                    r = m3d.post.create_fieldplot_surface(
                        o, q, setup, intrinsics=intr,
                        plot_name=target, field_type=None)
                else:
                    r = m3d.post.create_fieldplot_volume(
                        [o], q, setup, intrinsics=intr,
                        plot_name=target, field_type=None)
                if r is False:
                    total_fail += 1
                    print("   [失败] %-30s <- %s" % (target, q))
                else:
                    if scale_args is not None:
                        try:
                            oFR.SetPlotFolderSettings(target, scale_args)
                        except Exception as _se:
                            print("   [警告] %-30s 设 Scale 失败: %s"
                                  % (target, str(_se)[:80]))
                    total_ok += 1
                    exist.add(target)
                    print("   [OK]   %-30s <- %s%s"
                          % (target, q, "（纯表面）" if a.surface_only else ""))
            except Exception as e:
                total_fail += 1
                print("   [失败] %-30s <- %s : %s" % (target, q, str(e)[:70]))
            sys.stdout.flush()

        # 复核（FieldsReporter 原生枚举，不依赖 PyAEDT 缓存）
        now = set(plot_names())
        made = [o + suf for o in objs for t, (q, suf) in qmap.items() if t in types]
        missing = [m for m in made if m not in now]
        print("-" * 74)
        print("本轮合计: 成功 %d / 失败 %d（复核缺失 %d）"
              % (total_ok, total_fail, len(missing)))
        if missing:
            print("!! 未在列表中找到: %s" % missing)
        print("现有场图 (%d): %s" % (len(now), sorted(now)))

        _vpreset = str(getattr(a, "view_preset", "") or "").strip().lower()
        if _vpreset and total_ok:
            try:
                _vcs = _apply_view_preset(ed, preset=_vpreset, fit=True)
                print("视图已调整: %s (CS=%s, FitAll)" % (_vpreset, _vcs))
            except Exception as _ve:
                print("   [警告] 调整视图失败: %s" % str(_ve)[:100])

        if not a.no_save and total_ok:
            snap = _results_info(proj, dname)
            proj.Save()
            print("工程已保存")
            after = _results_info(proj, dname)
            if snap and after and snap.get("files") == after.get("files"):
                print("保存后结果目录: 完好（%d 个文件）" % after.get("files", 0))
            else:
                print("!! 保存后结果文件数变化，请检查")
        else:
            print("（未保存）")
        return 0 if total_fail == 0 else 1
    finally:
        disconnect(d)



# 后处理扫描（不作为"求解点"维度；Phase 只是相位步进）
_POST_SWEEPS = ("phase", "normalizeddistance", "theta", "phi", "pass")


_UNIT_SCALE = {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9,
               "thz": 1e12}


def _header_unit(head):
    """从表头提取单位：'Freq [MHz]' / "Freq ['GHz']" / 'Freq(GHz)'。"""
    m = re.search(r"[\[(]\s*['\"]?([A-Za-z%/]+)['\"]?\s*[\])]",
                  str(head))
    return m.group(1) if m else ""


def _to_hz(v, unit):
    """把频率数值换算到 Hz；单位未知/非频率单位时原样返回。"""
    if v is None or v != v:
        return v
    scale = _UNIT_SCALE.get(str(unit or "").strip().lower())
    return v if scale is None else v * scale


def _fmt_pt(name, raw):
    """求解点标签：能转数字 -> 智能单位（Freq）/%.6g；否则原样返回。

    参数扫描的值常带单位（如 '110.3mm'）-> 原样显示。
    """
    if isinstance(raw, (int, float)):
        v = float(raw)
    else:
        s2 = str(raw).strip()
        try:
            v = float(s2)
        except Exception:
            return s2 or "-"
    if (name or "").lower().startswith("freq"):
        a = abs(v)
        if a >= 1e9:
            return "%.6gGHz" % (v / 1e9)
        if a >= 1e6:
            return "%.6gMHz" % (v / 1e6)
        if a >= 1e3:
            return "%.6gkHz" % (v / 1e3)
        return "%.6gHz" % v
    return "%.6g" % v


def _read_lossbar_report(oReport, rname, outdir):
    """把已有报表导出 CSV 并解析，仅从该报表取数（不重算表达式）。

    oReport = des.GetModule("ReportSetup")。导出用
    ExportToFile(plot_name, path, False)（PyAEDT export_report_to_csv 底层）。

    求解点维度 = 导出表里的 **Freq / 参数列**（Phase 等后处理扫描不算），
    按该列去重建 points/series；报表只有后处理扫描时 points=[]（不提供
    选点，按单点出图），避免拿相位值冒充"求解点"。

    返回 (pool, psweep, freq_used, nrows, ncols, points, series)；
    pool/频率沿用旧行为：首列 Freq 取最高频点行、否则取首行。
    """
    path = os.path.join(outdir, "_LossBar_All_export.csv")
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    oReport.ExportToFile(rname, path, False)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [ln.rstrip("\r\n") for ln in f if ln.strip()]
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if len(lines) < 2:
        raise RuntimeError("导出内容为空（%d 行）" % len(lines))

    def _split(ln):
        sep = "\t" if "\t" in ln else ","
        return [c.strip().strip('"') for c in ln.split(sep)]

    heads = _split(lines[0])
    rows = [_split(ln) for ln in lines[1:]]
    if not heads or not rows:
        raise RuntimeError("表头/数据解析失败")

    def _f(x):
        try:
            return float(x)
        except Exception:
            return float("nan")

    # ---- 求解点维度：优先 Freq 列，其次其它非后处理列（参数扫描变量）
    dim_idx, dim_name = None, ""
    for j, h in enumerate(heads):
        hh = h.split()[0].strip()
        if hh.lower().startswith("freq"):
            dim_idx, dim_name = j, "Freq"
            break
    if dim_idx is None:
        for j, h in enumerate(heads):
            hh = h.split()[0].strip()
            if not hh or hh.lower() in _POST_SWEEPS:
                continue
            if hh.startswith("OhmicLoss_"):     # 数据列，不是维度
                continue
            dim_idx, dim_name = j, hh           # 其它列 = 参数扫描变量
            break

    # ---- 表达式列
    obj_cols = []
    for j in range(1, len(heads)):
        h = heads[j].split()[0].strip()
        if h.startswith("OhmicLoss_"):
            obj_cols.append((j, h[len("OhmicLoss_"):]))

    # ---- 逐行原始值
    raw_rows = []
    for r in rows:
        raw_rows.append([(r[j] if j < len(r) else "") for j in range(len(heads))])

    # ---- 求解点：按维度列去重（同值取首行）；无维度 -> 空
    # 频率维度先按表头单位换算到 Hz（导出值用的是报表显示单位，
    # 如 X 轴 MHz -> 0.5 表示 500kHz，绝不能再当 Hz）
    dim_is_freq = dim_name.lower().startswith("freq")
    dim_unit = _header_unit(heads[dim_idx]) if dim_idx is not None else ""

    def _dim_label(raw):
        if dim_is_freq:
            v = _f(raw)
            if v == v:
                return _fmt_pt("Freq", _to_hz(v, dim_unit))
        return (str(raw).strip() or "-")

    points, sel_rows = [], []
    if dim_idx is not None:
        seen = set()
        for i, r in enumerate(raw_rows):
            dv = r[dim_idx].strip() if dim_idx < len(r) else ""
            if dv and dv not in seen:
                seen.add(dv)
                sel_rows.append(i)
        points = [_dim_label(raw_rows[i][dim_idx]) for i in sel_rows]

    series = {}
    if dim_idx is not None:          # 无 Freq/参数维度 -> 不提供选点与序列
        for j, name in obj_cols:
            vals = []
            for i in sel_rows:
                v = _f(raw_rows[i][j]) if j < len(raw_rows[i]) \
                    else float("nan")
                vals.append(v if v == v else None)
            series[name] = vals

    # ---- pool / 取值行（旧行为）：首列 Freq 取最高频点、否则取首行
    var = heads[0].split()[0] if heads[0] else ""
    first_col = [_f(raw_rows[i][0]) for i in range(len(raw_rows))]
    if var.lower().startswith("freq"):
        # 首列同样是报表显示单位 -> 换算到 Hz
        _u0 = _header_unit(heads[0])
        first_col = [_to_hz(v, _u0) for v in first_col]
    if var.lower().startswith("freq"):
        psweep = "Freq"
        row_idx = None
        for i, v in enumerate(first_col):
            if v == v and (row_idx is None or v > first_col[row_idx]):
                row_idx = i
        if row_idx is None:
            raise RuntimeError("首列无有效 Freq 数值")
        freq_used = first_col[row_idx]
    else:
        psweep = "Phase" if var.lower().startswith("phase") else (var or "Freq")
        row_idx, freq_used = 0, None

    pool = {}
    for j, name in obj_cols:
        v = _f(raw_rows[row_idx][j]) if j < len(raw_rows[row_idx]) \
            else float("nan")
        if v == v:
            pool[name] = v
    return pool, psweep, freq_used, len(rows), len(obj_cols), points, series


def _find_project(d, want_proj="", want_design=""):
    """按名字找打开的工程；重名时取"含目标设计"的那份；找不到返回 None。"""
    best = None
    for p in d.odesktop.GetProjects():
        if want_proj and str(p.GetName()) != want_proj:
            continue
        if want_design:
            try:
                kids = [str(x) for x in p.GetChildNames()]
            except Exception:
                kids = []
            if want_design in kids:
                return p          # 含目标设计的同名工程优先
            if best is None:
                best = p          # 同名但没见设计的备选
        elif best is None:
            best = p
    return best


def _safe_maxwell3d(d, pname, dname, version, port):
    """挂接 Maxwell3d，杜绝坑 #43 的静默新建。

    挂接前后对工程列表快照：PyAEDT 若新建了工程，立即 CloseProject
    （不保存）回收并抛错；挂接后校验 design_name 与目标一致。
    """
    from ansys.aedt.core import Maxwell3d
    odesk = d.odesktop
    before = set(str(p.GetName()) for p in odesk.GetProjects())
    m3d = Maxwell3d(project=pname, design=dname, version=version,
                    port=port, new_desktop=False, close_on_exit=False)
    created = [str(p.GetName()) for p in odesk.GetProjects()
               if str(p.GetName()) not in before]
    for p in created:
        try:
            odesk.CloseProject(p)   # 新建且未改动 -> 不保存直接关闭
            print("   [回收] PyAEDT 静默新建的空工程 %s 已关闭（未保存）" % p)
        except Exception:
            pass
    if created:
        raise RuntimeError(
            "PyAEDT 挂接时新建了工程 %s —— 工程/设计名不匹配"
            "（同名工程请只保留需要的那份）" % created)
    if str(m3d.design_name) != dname:
        raise RuntimeError("挂接到了设计 '%s'（期望 '%s'）"
                           % (m3d.design_name, dname))
    return m3d


def cmd_barloss_all(a):
    d = connect(port=a.port)
    try:
        proj = _find_project(d, getattr(a, "project", ""),
                             getattr(a, "design", ""))
        if proj is None:
            print("!! 找不到打开的工程 %s（或其中没有设计 %s）"
                  % (getattr(a, "project", "") or "<激活>",
                     getattr(a, "design", "") or "<任意>"))
            return 2
        pname = str(proj.GetName())
        des = get_design(proj, getattr(a, "design", ""))
        dname = str(des.GetName())
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)

        oFR = des.GetModule("FieldsReporter")
        target = [e.split("=")[0].strip() for e in exprs(oFR)
                  if e.split("=")[0].strip().startswith("OhmicLoss_")]
        if not target:
            print("!! 场计算器里没有 OhmicLoss_ 前缀的命名表达式"
                  "（先在 Ohmic Loss 积分 tab 创建）")
            return 2
        print("OhmicLoss_ 表达式 %d 个" % len(target))

        rname = "LossBar_All"
        oReport = des.GetModule("ReportSetup")
        try:
            reps = [str(x) for x in oReport.GetAllReportNames()]
        except Exception:
            reps = []

        pool = None
        psweep = None
        freq_used = None
        points, series = [], {}
        reused_report = False
        setup = _resolve_setup(None, des, proj, getattr(a, "setup", ""))

        # ---- 极速复用路径：LossBar_All 已存在 -> 直接原生 COM 导出 CSV（零 Maxwell3d 初始化、零保存）
        if rname in reps:
            print("总报表已存在: %s（极速复用，跳过 PyAEDT 初始化与重算；直接导出直读）" % rname)
            try:
                pool, psweep, freq_used, _nr, _nc, points, series = \
                    _read_lossbar_report(oReport, rname, str(proj.GetPath()))
                reused_report = True
                print("⚡ 报表直读 OK：%d 列 OhmicLoss（有效 %d）× %d 个求解点，"
                      "X=%s" % (_nc, len(pool), len(points), psweep))
                if not points:
                    print("   [提示] 报表里没有 Freq/参数维度列（X=%s 属后处理"
                          "扫描）—— 入栈不弹选点，损耗按单点出图" % psweep)
            except Exception as e:
                print("!! 从报表 LossBar_All 导出/解析数据失败: %s"
                      % str(e)[:160])
                print("   回退到完整取数路径（较慢）…")
                pool = None
            if pool is not None and not pool:
                print("!! 报表 LossBar_All 里没有可用的 OhmicLoss_* 数据列"
                      "（报表为空或其表达式已失效；可在 Maxwell Results 里"
                      "删除该报表后重新生成）")
                return 2

        m3d = None
        if pool is None:
            m3d = _safe_maxwell3d(d, pname, dname, "2026.1", a.port)
            # 内容校验：m3d 落点必须含目标表达式（防挂到重名工程的另一份副本）
            try:
                _oFR_chk = m3d.odesign.GetModule("FieldsReporter")
                _have = set(e.split("=")[0].strip() for e in exprs(_oFR_chk))
            except Exception:
                _have = set()
            _miss = [e for e in target
                     if e.split("=")[0].strip() not in _have]
            if target and len(_miss) == len(target):
                raise RuntimeError(
                    "挂接到的 %s / %s 不含任何目标 OhmicLoss_* 表达式"
                    "——可能存在同名工程副本，请关闭多余的那份后重试"
                    % (pname, dname))
            setup = _resolve_setup(m3d, des, proj, getattr(a, "setup", ""))
            if not setup:
                print("!! 无法确定 setup（gRPC nominal_adaptive/GetSetups 不可用，"
                      "且总览页未选择求解点）——请在总览页选择求解点后重试")
                return 2
            print("解上下文: %s" % setup)

            try:
                _sname = setup.split(":")[0].strip()
                _di = dict(m3d.design_setups[_sname].default_intrinsics)
            except Exception:
                _di = {}

            def _one(x):
                return x[0] if isinstance(x, (list, tuple)) else x

            def _mk_variations(ps, pin=False):
                v = {k: [_one(x)] for k, x in _di.items()}
                if pin:
                    v["Phase"] = [a.phase or "0deg"]
                else:
                    v[ps] = ["All"]
                return v

            variations = _mk_variations("Freq")

            def _f(v):
                try:
                    return float(v)
                except Exception:
                    return float("nan")

        if pool is None and rname not in reps:
            # ---- 方案 C：单次建表并直读（只算 1 遍体积分，不再 get_solution_data + create_report 算两遍）
            print("[单次加速] 未找到总报表 LossBar_All —— 探测扫描轴后直接建表并导出读取…",
                  flush=True)
            _t_c0 = time.time()
            _reps_pre = set(reps)
            _probe_ok = False
            try:
                _sd0 = m3d.post.get_solution_data(
                    expressions=[target[0]], setup_sweep_name=setup,
                    primary_sweep_variable="Freq", context="None",
                    variations=variations, report_category="Fields")
                _psv0 = list(_sd0.primary_sweep_values)                     if (_sd0 is not None and _sd0.primary_sweep_values is not None) else []
                _probe_ok = any(_f(v) == _f(v) for v in _psv0)
            except Exception:
                _probe_ok = False
            # 清理探测阶段 PyAEDT 可能自动残留的临时报表
            try:
                _oRep_c = des.GetModule("ReportSetup")
                _junk = [r for r in m3d.post.all_report_names
                         if r not in _reps_pre and r != rname]
                if _junk:
                    _oRep_c.DeleteReports(_junk)
            except Exception:
                pass

            if _probe_ok:
                _ps_c = "Freq"
                _var_c = _mk_variations("Freq")
            else:
                _ps_c = "Phase"
                _pin_c = not a.all_phase
                _var_c = _mk_variations("Phase", pin=_pin_c)
                if _pin_c:
                    print("[快速模式] X=Freq 无扫频场，自动用 X=Phase 并钉住 %s"
                          % (a.phase or "0deg"), flush=True)

            _made_c = None
            for ptype in ("Data Table", "Rectangular Plot"):
                try:
                    m3d.post.create_report(
                        expressions=target, setup_sweep_name=setup,
                        primary_sweep_variable=_ps_c,
                        plot_type=ptype, report_category="Fields",
                        context="None", plot_name=rname,
                        variations=_var_c)
                    _made_c = ptype
                    break
                except Exception as e:
                    print("   [单次建表 %s 失败] %s" % (ptype, str(e)[:110]))

            if _made_c:
                try:
                    oReport = des.GetModule("ReportSetup")
                    pool, psweep, freq_used, _nr, _nc, points, series =                         _read_lossbar_report(oReport, rname,
                                             str(proj.GetPath()))
                    if pool:
                        print("⚡ 单次建表 (%s) 并直读 OK：%d 列 OhmicLoss（有效 %d）"
                              "× %d 个求解点，X=%s（耗时 %.1f s）"
                              % (_made_c, _nc, len(pool), len(points),
                                 psweep, time.time() - _t_c0))
                        if not points:
                            print("   [提示] 报表里没有 Freq/参数维度列（X=%s 属后处理"
                                  "扫描）—— 入栈不弹选点，损耗按单点出图" % psweep)
                    else:
                        print("   [回退] 新建报表 %s 导出为空，删除后回退旧取数路径…"
                              % rname)
                        try:
                            oReport.DeleteReports([rname])
                        except Exception:
                            pass
                        pool = None
                except Exception as e:
                    print("   [回退] 新建报表 %s 导出失败: %s，回退旧取数路径…"
                          % (rname, str(e)[:140]))
                    try:
                        des.GetModule("ReportSetup").DeleteReports([rname])
                    except Exception:
                        pass
                    pool = None
            else:
                print("   [回退] 单次建表未成功，回退旧取数路径…")

        if pool is None:
            # ---- 完整路径：首次生成 / 直读失败回退（先用 1 条表达式探测，避免 800 条全量空跑）----
            _fb_freq_ok = False
            try:
                _sd_p = m3d.post.get_solution_data(
                    expressions=[target[0]], setup_sweep_name=setup,
                    primary_sweep_variable="Freq", context="None",
                    variations=variations, report_category="Fields")
                _psv_p = list(_sd_p.primary_sweep_values) \
                    if (_sd_p is not None and _sd_p.primary_sweep_values is not None) else []
                _fb_freq_ok = any(_f(v) == _f(v) for v in _psv_p)
            except Exception:
                _fb_freq_ok = False
            sweeps = []
            if _fb_freq_ok:
                try:
                    sd = m3d.post.get_solution_data(
                        expressions=target, setup_sweep_name=setup,
                        primary_sweep_variable="Freq", context="None",
                        variations=variations, report_category="Fields")
                    try:
                        psv = list(sd.primary_sweep_values) \
                            if sd.primary_sweep_values is not None else []
                    except Exception:
                        psv = []
                    sweeps = [_f(v) for v in psv]
                    _u = ""
                    try:
                        _u = str((getattr(sd, "units_sweeps", {}) or {})
                                 .get("Freq", ""))
                    except Exception:
                        _u = ""
                    sweeps = [_to_hz(v, _u) for v in sweeps]
                except Exception as e:
                    print("[提示] X=Freq 取数异常: %s" % str(e)[:110])
                    sweeps = []
            psweep = "Freq"
            if not sweeps:
                print("[提示] X=Freq 无数据（LastAdaptive 单频点通常无扫频场），"
                      "自动回退 X=Phase")
                psweep = "Phase"
                _pin = not a.all_phase
                variations = _mk_variations("Phase", pin=_pin)
                if _pin:
                    print("[快速模式] Phase 钉成单值 %s（不再逐相位点做"
                          "体积分）；如需旧行为加 --all-phase"
                          % (a.phase or "0deg"))
                # 先用 1 条表达式探测 Phase 是否有解，无解时秒退（避免 800 条空跑 20s+）
                _fb_ph_ok = False
                try:
                    _sd_p2 = m3d.post.get_solution_data(
                        expressions=[target[0]], setup_sweep_name=setup,
                        primary_sweep_variable="Phase", context="None",
                        variations=variations, report_category="Fields")
                    _psv_p2 = list(_sd_p2.primary_sweep_values) \
                        if (_sd_p2 is not None and _sd_p2.primary_sweep_values is not None) else []
                    _fb_ph_ok = any(_f(v) == _f(v) for v in _psv_p2)
                except Exception:
                    _fb_ph_ok = False
                if _fb_ph_ok:
                    try:
                        sd = m3d.post.get_solution_data(
                            expressions=target, setup_sweep_name=setup,
                            primary_sweep_variable="Phase", context="None",
                            variations=variations, report_category="Fields")
                        try:
                            psv = list(sd.primary_sweep_values) \
                                if sd.primary_sweep_values is not None else []
                        except Exception:
                            psv = []
                        sweeps = [_f(v) for v in psv]
                    except Exception as e:
                        print("!! X=Phase 回退取数异常: %s" % str(e)[:110])
                        return 2
            if not sweeps:
                print("!! 取数失败（primary sweep 为空；设计可能没有已求解数据）")
                return 2
            if psweep == "Freq":
                idx = sweeps.index(max(sweeps))
                freq_used = sweeps[idx]
                print("取频点: Freq = %g（扫频共 %d 点，取最高频）"
                      % (freq_used, len(sweeps)))
            else:
                idx = 0
                freq_used = None
            pool = {}
            series = {}
            nbad = 0
            for e in target:
                got = sd.get_expression_data(e)
                if isinstance(got, (tuple, list)) and len(got) == 2 \
                        and not isinstance(got[0], (int, float)):
                    raw = got[1]
                else:
                    raw = got
                try:
                    seq = [_f(v) for v in
                           (list(raw) if raw is not None else [])]
                except Exception:
                    seq = []
                obj = e[len("OhmicLoss_"):]
                series[obj] = [v if v == v else None for v in seq]
                if not seq or any(v != v for v in seq):
                    print("   [跳过] %s 无有效数据" % e)
                    nbad += 1
                    continue
                if psweep == "Phase":
                    vmax, vmin = max(seq), min(seq)
                    if vmax and (vmax - vmin) > abs(vmax) * 1e-3:
                        print("   [提示] %s 随 Phase 波动 %.2g%%（表达式含相位项？），"
                              "取首点" % (e, (vmax - vmin) / abs(vmax) * 100))
                    pool[obj] = seq[0]
                else:
                    j = min(idx, len(seq) - 1)
                    pool[obj] = seq[j]
            if not pool:
                print("!! 所有表达式均无有效数据")
                return 2
            print("取数 OK：%d 个表达式 × %d 个 %s 点（成功 %d，跳过 %d）"
                  % (len(target), len(sweeps), psweep, len(pool), nbad))

            # 总报表 LossBar_All：存在即复用，绝不重建（省资源）
            rname = "LossBar_All"
            try:
                reps = [str(x) for x in m3d.post.all_report_names]
            except Exception:
                reps = []
            if rname in reps:
                print("总报表已存在: %s（复用，未重建；如需更新报表列请先在 "
                      "Maxwell Results 里删除它再重新生成）" % rname)
            else:
                made = None
                for ptype in ("Data Table", "Rectangular Plot"):
                    try:
                        m3d.post.create_report(
                            expressions=target, setup_sweep_name=setup,
                            primary_sweep_variable=psweep,
                            plot_type=ptype, report_category="Fields",
                            context="None", plot_name=rname,
                            variations=variations)
                        made = ptype
                        break
                    except Exception as e:
                        print("   [报表 %s 失败] %s" % (ptype, str(e)[:110]))
                if made:
                    print("总报表已创建: %s（%s，Maxwell Results 里可查看）"
                          % (rname, made))
                else:
                    print("[提示] 报表创建失败（不影响缓存取数）")
                    rname = ""
            if psweep.lower() in _POST_SWEEPS:
                points, series = [], {}
                print("[提示] 该设计只有 %s 扫描（无 Freq/参数维度）——"
                      "入栈不弹选点；如需按频率/参数对比，请先求解对应扫描。"
                      % psweep)
            else:
                points = [_fmt_pt(psweep, v) for v in sweeps]

        total = sum(pool.values())
        print("")
        print("===== OhmicLoss 总表（解: %s，X=%s）=====" % (setup, psweep))
        keys = sorted(pool)
        for o in keys[:10]:
            print("  %-30s %.6g W" % (o, pool[o]))
        if len(keys) > 10:
            print("  ...（其余 %d 个已进入 GUI 缓存，日志省略）"
                  % (len(keys) - 10))
        print("  %-30s %.6g W  （%d 个求和）" % ("SUM_TOTAL", total,
                                                len(pool)))
        print("@@LOSSBARALL@@" + json.dumps(
            {"report": rname, "sol": setup, "sweep": psweep,
             "freq": freq_used, "project": pname, "design": dname,
             "pool": pool, "total": total,
             "points": points, "series": series}, ensure_ascii=False))

        if reused_report:
            print("（报表已复用，工程无改动，跳过保存）")
        elif not a.no_save:
            proj.Save()
            print("工程已保存")
        else:
            print("（未保存）")
        ri = _results_info(proj, dname)
        print("结果目录: %d 个文件，%.1f MB" % (ri["files"], ri["mb"]))
        if ri["files"] == 0:
            print("!! 警告：结果目录为空！请立即检查")
            return 3
        return 0
    finally:
        disconnect(d)


def cmd_temperature(a):
    # 对指定实体执行 Maxwell 的 Set Object Temperature。
    # 底层 = oDesign.SetObjectTemperature（与 Maxwell 菜单
    # Fields -> Set Object Temperature 同一命令）。
    # 读取：API 只有 Set 没有 Get（坑 #50），温度从工程文件温度表解析，
    # 以最近一次保存为准。
    objs = _parse_list_arg(a.objects)
    if not objs:
        print("!! 没有指定物体")
        return 2

    d = connect(port=a.port)
    try:
        proj = d.odesktop.GetActiveProject()
        if proj is None:
            print("!! 没有打开的工程")
            return 2
        pname = str(proj.GetName())
        des = get_design(proj)
        dname = str(des.GetName())
        ed = des.SetActiveEditor("3D Modeler")
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)

        om = obj_map(ed)
        miss = [o for o in objs if o not in om]
        if miss:
            print("!! 物体不存在: %s" % ", ".join(miss))
            print("!! 未做任何修改")
            return 2

        fpath = os.path.join(str(proj.GetPath()), pname + ".aedt")
        temps_file = _temps_from_file(str(proj.GetPath()), pname, dname)
        print("温度表来源: %s（以最近一次保存为准）" % fpath)

        if a.read_only:
            print("只读模式：仅读取当前温度（不做任何修改）")
            _show = objs[:20] if len(objs) > 40 else objs
            for o in _show:
                print("    %-30s %s"
                      % (o, temps_file.get(o) or "（未设置）"))
            if len(objs) > 40:
                print("    … 其余 %d 个已写入 @@TEMPS@@" % (len(objs) - len(_show)))
            print("@@TEMPS@@" + json.dumps(
                {o: temps_file.get(o) for o in objs}, ensure_ascii=False))
            return 0

        t = (a.temp or "").strip()
        if not t:
            print("!! 没有指定温度（--temp）")
            return 2
        if t[-1].isalpha():
            tval = t                              # 已带单位，如 105cel
        else:
            try:
                float(t)
            except Exception:
                print("!! 温度无效: %r（示例：22 或 105cel）" % a.temp)
                return 2
            tval = t + "cel"

        print("温度    : %s（%d 个实体）" % (tval, len(objs)))
        print("开关    : IncludeTemperatureDependence=%s  EnableFeedback=%s"
              % (bool(a.dep), bool(a.feedback)))
        # 仅用 1 次 GetObjectsByMaterial("copper") 识别全部铜实体，其余少量非铜再批量查材质
        try:
            _cu_set = set(str(x) for x in ed.GetObjectsByMaterial("copper"))
        except Exception:
            _cu_set = set()
        _show_pre = objs[:20] if len(objs) > 40 else objs
        _non_cu = [o for o in _show_pre if o not in _cu_set]
        _mat_map = {o: "copper" for o in _show_pre if o in _cu_set}
        if _non_cu:
            _bg_m = _iron_batch_geom(d, pname, dname, _non_cu,
                                     need_mat=True, ed=ed)
            for o in _non_cu:
                _m = str(_bg_m["mats"].get(o, "?")).strip().strip('"')
                _mat_map[o] = _m.split(":")[0].strip() if _m.startswith("$") else _m

        print("赋值前  :")
        for o in _show_pre:
            print("    %-30s mat=%-10s %s"
                  % (o, _mat_map.get(o, "?"), temps_file.get(o) or "（未设置）"))
        if len(objs) > 40:
            print("    … 其余 %d 个省略" % (len(objs) - len(_show_pre)))
        print("-" * 74)

        temps = []
        for o in objs:
            temps.extend([o, tval])
        arg = ["NAME:TemperatureSettings",
               "IncludeTemperatureDependence:=", bool(a.dep),
               "EnableFeedback:=", bool(a.feedback),
               "Temperatures:=", temps]
        try:
            des.SetObjectTemperature(arg)
        except Exception as e:
            print("!! SetObjectTemperature 调用失败: %s" % str(e)[:160])
            return 3
        print("SetObjectTemperature 调用完成")

        if a.no_save:
            print("（未保存 —— 文件复核不可用，请以 Maxwell 菜单")
            print("          Fields -> Set Object Temperature 对话框为准）")
            print("@@TEMPS@@" + json.dumps(
                {o: temps_file.get(o) for o in objs}, ensure_ascii=False))
            return 0

        snap = _results_info(proj, dname)
        proj.Save()
        print("工程已保存")
        after = _results_info(proj, dname)
        if snap and after and snap.get("files") == after.get("files"):
            print("保存后结果目录: 完好（%d 个文件）" % after.get("files", 0))
        else:
            print("!! 保存后结果文件数变化，请立即检查")
            return 3

        temps_new = _temps_from_file(str(proj.GetPath()), pname, dname)
        print("赋值后  :")
        hit = 0
        _shown = 0
        for o in objs:
            v = temps_new.get(o)
            if v == tval:
                hit += 1
            if len(objs) <= 40 or _shown < 20 or v != tval:
                print("    [%s] %-30s %s"
                      % ("OK" if v == tval else "??", o, v or "（未设置）"))
                _shown += 1
        if len(objs) > 40:
            print("    … 其余 %d 个已匹配（详情见温度页列表）"
                  % max(0, len(objs) - _shown))
        print("-" * 74)
        print("复核    : %d/%d 个实体温度表已为 %s" % (hit, len(objs), tval))
        print("提示    : 温度只在材料带温度系数（thermal modifier）时影响损耗；")
        print("          属求解设置修改，重新求解后才体现在结果里。")
        print("@@TEMPS@@" + json.dumps(
            {o: temps_new.get(o) for o in objs}, ensure_ascii=False))
        return 0
    finally:
        disconnect(d)


def _pin_variation(variation, pin):
    """把总览页所选求解点 "参数=值" 覆盖进扁平 intrinsics 列表。

    variation 形如 ["Freq:=", "650kHz", "Phase:=", "0deg"]（Name:=/值 成对）；
    匹配到同名 intrinsic 则覆盖其值，否则追加到末尾。
    """
    out = list(variation)
    if not pin or "=" not in pin:
        return out
    pn, pv = pin.split("=", 1)
    tag = pn.strip() + ":="
    pv = pv.strip()
    done = False
    i = 0
    while i < len(out):
        if i + 1 < len(out) and str(out[i]).strip() == tag:
            out[i + 1] = pv
            done = True
            i += 2
        else:
            i += 1
    if not done:
        out += [tag, pv]
    return out


def cmd_irms(a):
    """读入栈剖面的电流【有效值】。

    峰值 = 场计算器 Integrate(Surface(片), CmplxMag(Scalar?(<Jx,Jy,Jz>)))
    （用户 2026-09-10 手验的写法），有效值 = 峰值 / sqrt(2)。
    求值在 AEDT 内部 IronPython 完成（CalculatorWrite → .fld），
    不建 Maxwell 报表、不建命名表达式、不动几何。
    输出一行 @@CURBAR@@{...} 供 GUI 画柱状图。
    """
    items = []
    for tok in _parse_list_arg(a.items):
        parts = tok.split(":")
        if len(parts) != 3:
            print("!! --items 片段格式应为 label:sheet:scalar，得到: %s" % tok)
            continue
        lab, sh, sc = (parts[0].strip(), parts[1].strip(), parts[2].strip())
        if sc not in ("ScalarX", "ScalarY", "ScalarZ"):
            print("!! 标量分量不合法: %s（只能是 ScalarX/Y/Z）" % sc)
            continue
        items.append([lab, sh, sc])
    if not items:
        print("!! 没有可计算的剖面")
        return 2

    d = connect(port=a.port)
    try:
        proj = _find_project(d, getattr(a, "project", ""),
                             getattr(a, "design", ""))
        if proj is None:
            print("!! 找不到打开的工程 %s（或其中没有设计 %s）"
                  % (getattr(a, "project", "") or "<激活>",
                     getattr(a, "design", "") or "<任意>"))
            return 2
        pname = str(proj.GetName())
        des = get_design(proj, getattr(a, "design", ""))
        dname = str(des.GetName())
        if a.design and a.design != dname:
            print("!! 当前激活设计是 %s，与界面上的 %s 不一致"
                  % (dname, a.design))
            return 2
        print("工程 : %s" % pname)
        print("设计 : %s" % dname)
        print("剖面 : %d 个" % len(items))
        for lab, sh, sc in items:
            print("    %-14s %-28s %s" % (lab, sh, sc))

        # setup 名 + intrinsics 变体（默认取 setup 的 default_intrinsics）
        from ansys.aedt.core import Maxwell3d
        m3d = Maxwell3d(project=pname, design=dname, version="2026.1",
                        port=a.port, new_desktop=False, close_on_exit=False)
        setup = _resolve_setup(m3d, des, proj, getattr(a, "setup", ""))
        if not setup:
            print("!! 无法确定 setup（gRPC 不可用且总览页未选择求解点）")
            return 2
        variation = []
        try:
            variation = list(m3d.post._check_intrinsics(
                None, setup, return_list=True))
        except Exception as e:
            print("[提示] 取 intrinsics 失败(%s)，改用 setup 默认值"
                  % str(e)[:80])
            try:
                sn = setup.split(":")[0].strip()
                di = dict(m3d.design_setups[sn].default_intrinsics)
                for k, v in di.items():
                    variation += [str(k) + ":=",
                                  str(v[0] if isinstance(v, (list, tuple))
                                      else v)]
            except Exception as e2:
                print("[提示] default_intrinsics 也失败: %s" % str(e2)[:80])
        # 总览页所选求解点（可多条："全部参数首值"组合 -> 逐个覆盖）
        _pins = getattr(a, "var", None) or []
        if isinstance(_pins, str):
            _pins = [_pins] if _pins else []
        for _pin in _pins:
            variation = _pin_variation(variation, _pin)
            print("变体覆盖: %s（总览页所选求解点）" % _pin)
        print("解上下文: %s" % setup)
        print("变体    : %s" % variation)

        body = (IRMS_TEMPLATE
                .replace("__OUT__", IRMS_OUT)
                .replace("__FLD__", IRMS_FLD)
                .replace("__PNAME__", repr(pname))
                .replace("__DNAME__", repr(dname))
                .replace("__SETUP__", setup)
                .replace("__VARIATION__", json.dumps(variation))
                .replace("__ITEMS__", json.dumps(items)))
        if os.path.isfile(IRMS_OUT):
            try:
                os.remove(IRMS_OUT)
            except Exception:
                pass
        with open(IRMS_PY, "w", encoding="utf-8") as fh:
            fh.write(body)
        print("RunScript: %s" % IRMS_PY)
        d.odesktop.RunScript(IRMS_PY)
        if not os.path.isfile(IRMS_OUT):
            time.sleep(0.2)

        meta_map = {it[0]: it for it in items}
        pool, bad = {}, []
        if os.path.isfile(IRMS_OUT):
            with open(IRMS_OUT, "r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    ln = ln.rstrip()
                    print("   " + ln)
                    if ln.startswith("  DATA "):
                        seg = ln[7:].strip().split("|")
                        if len(seg) == 3:
                            lab = seg[0].strip()
                            meta = meta_map.get(lab)
                            pool[lab] = dict(
                                peak=float(seg[1]), rms=float(seg[2]),
                                sheet=(meta[1] if meta else ""),
                                scalar=(meta[2] if meta else ""))
        for lab, sh, sc in items:
            if lab not in pool:
                bad.append(lab)
        if not pool:
            print("!! 全部取值失败（看上面的 IronPython 日志）")
            return 2
        if bad:
            print("[提示] %d 个剖面没取到值: %s" % (len(bad), ", ".join(bad)))
        print("@@CURBAR@@" + json.dumps(
            dict(pool=pool, project=pname, design=dname, setup=setup,
                 variation=variation, factor=IRMS_RMS_FACTOR),
            ensure_ascii=False))
        return 0
    finally:
        disconnect(d)



def cmd_projlist(a):
    """列出所有打开的工程与其设计（只读，不新建/不切换）。"""
    d = connect(port=a.port)
    try:
        out = []
        for p in d.odesktop.GetProjects():
            pname = str(p.GetName())
            info = {"name": pname, "path": str(p.GetPath()), "designs": []}
            try:
                kids = [str(x) for x in p.GetChildNames()]
            except Exception:
                kids = []
            for k in kids:
                des = None
                dt = st = ""
                try:
                    des = p.GetChildObject(k)
                    dt = str(des.GetDesignType())
                except Exception:
                    pass
                try:
                    st = str(des.GetSolutionType())
                except Exception:
                    pass
                info["designs"].append({"name": k, "designtype": dt,
                                        "soltype": st})
            out.append(info)

        print("=== 打开的工程 ===")
        for p in out:
            print("  %s  (%d 个设计)" % (p["name"], len(p["designs"])))
            print("     %s" % p["path"])
            for x in p["designs"]:
                print("     - %-36s %-14s %s"
                      % (x["name"], x["designtype"] or "?", x["soltype"] or "?"))
        print()
        print("@@JSON@@" + json.dumps({"projects": out}, ensure_ascii=False))
        return 0
    finally:
        disconnect(d)


def _mat_args(objs, material):
    """构造 oEditor.ChangeProperty 的 [NAME:AllTabs ...] 数组。

    注意：材质值必须**带引号**（"air"），否则不生效；
    且必须用 PyAEDT 的 modeler.oeditor，SetActiveEditor 拿到的那个会静默无效。
    """
    changed = ["NAME:ChangedProps",
               ["NAME:Material", "Value:=", '"%s"' % material]]
    return ["NAME:AllTabs",
            ["NAME:Geometry3DAttributeTab",
             ["NAME:PropServers"] + list(objs), changed]]


def cmd_matflow(a):
    """把指定 design 里所有 copper 实体的材质 -> air -> copper（强制刷新绑定）。"""
    import collections
    d, app = open_design(a.project, a.design, port=a.port)
    try:
        m = app.modeler
        oe = m.oeditor
        ed = app._odesign.SetActiveEditor("3D Modeler")

        def live(n):
            try:
                return str(ed.GetPropertyValue("Geometry3DAttributeTab", n,
                                               "Material")).strip().strip('"')
            except Exception:
                return "?"

        cu = [str(x) for x in ed.GetObjectsByMaterial("copper")]
        print("工程 %s / 设计 %s" % (a.project, a.design))
        print("copper 实体: %d 个" % len(cu))
        if not cu:
            print("!! 没有 copper 实体，什么都没做")
            print("@@JSON@@" + json.dumps({"ok": False, "n": 0,
                                           "msg": "没有 copper 实体"}))
            return 1

        def _count_mat(target_names, mat_name):
            # 1 次 GetObjectsByMaterial 取代 N 次逐对象 GetPropertyValue
            try:
                hit_set = set(str(x) for x in ed.GetObjectsByMaterial(mat_name))
                hit = sum(1 for n in target_names if n in hit_set)
                if hit == len(target_names):
                    return hit
                # 仅对未命中的少量对象做精确复核
                miss = [n for n in target_names if n not in hit_set]
                return hit + sum(1 for n in miss if live(n).lower() == mat_name.lower())
            except Exception:
                return sum(1 for n in target_names if live(n).lower() == mat_name.lower())

        t0 = time.time()
        print("-> air ...", flush=True)
        oe.ChangeProperty(_mat_args(cu, "air"))
        time.sleep(0.2)
        n_air = _count_mat(cu, "air")
        t_air = time.time() - t0
        print("   air: %d/%d  用时 %.1f s" % (n_air, len(cu), t_air), flush=True)

        t1 = time.time()
        print("-> copper ...", flush=True)
        oe.ChangeProperty(_mat_args(cu, "copper"))
        time.sleep(0.2)
        n_cu = _count_mat(cu, "copper")
        t_cu = time.time() - t1
        print("   copper: %d/%d  用时 %.1f s" % (n_cu, len(cu), t_cu), flush=True)

        ok = (n_air == len(cu) and n_cu == len(cu))
        print()
        print("=== 汇总 ===")
        print("  对象数 %d   air 阶段 %d   还原阶段 %d" % (len(cu), n_air, n_cu))
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        if ok and a.save:
            app.save_project()
            print("  已保存工程")
        elif ok:
            print("  （未保存）")
        print("@@JSON@@" + json.dumps(
            {"ok": ok, "n": len(cu), "n_air": n_air, "n_copper": n_cu,
             "t_air": round(t_air, 1), "t_copper": round(t_cu, 1),
             "saved": bool(ok and a.save)}, ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


# ---------------------------------------------------------------- 全流程步骤
def _sel(objs):
    """AEDT 的选择集必须拼成逗号分隔字符串。"""
    return ",".join(str(x) for x in objs)


def _editor(d, proj_name, design):
    projs = {str(p.GetName()): p for p in d.odesktop.GetProjects()}
    if proj_name not in projs:
        raise RuntimeError("工程 %s 没打开（现有 %s）"
                           % (proj_name, ", ".join(projs)))
    proj = projs[proj_name]
    kids = [str(x) for x in proj.GetChildNames()]
    if design not in kids:
        raise RuntimeError("设计 %s 不在 %s 里" % (design, proj_name))
    ed = proj.GetChildObject(design).SetActiveEditor("3D Modeler")
    return proj, ed


def _names(ed):
    out = []
    for g in ("Solids", "Sheets", "Non Model"):
        try:
            out += [str(x) for x in ed.GetObjectsInGroup(g)]
        except Exception:
            pass
    return out


def _copper(ed):
    return [str(x) for x in ed.GetObjectsByMaterial("copper")]


def _center(ed, n):
    b = [float(v) for v in ed.GetObjectBoundingBox(n)]
    return ((b[0] + b[3]) / 2.0, (b[1] + b[4]) / 2.0, (b[2] + b[5]) / 2.0)


def _resolve_sel(ed, spec):
    """支持 --keep @sel / --via @sel：取 AEDT 当前选中的唯一对象。"""
    if str(spec).strip() != "@sel":
        return spec
    sel = [str(x).split(":")[0] for x in ed.GetSelections()]
    if len(sel) != 1:
        raise RuntimeError("请在 AEDT 里选中正好 1 个对象（当前 %d 个）" % len(sel))
    return sel[0]


def cmd_flowcopy(a):
    """复制设计并加时间戳后缀。"""
    dst = a.design + (a.suffix or ("_" + time.strftime("%Y%m%d_%H%M")))
    d, app = open_design(a.project, a.design, port=a.port)
    try:
        kids = [str(x) for x in
                [p for p in d.odesktop.GetProjects()
                 if str(p.GetName()) == a.project][0].GetChildNames()]
        if dst in kids:
            print("!! 目标设计 %s 已存在" % dst)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "重名"},
                                          ensure_ascii=False))
            return 1
        print("复制 %s / %s -> %s" % (a.project, a.design, dst), flush=True)
        t = time.time()
        ok = app.duplicate_design(dst, save_after_duplicate=bool(a.save))
        print("  完成 %r  耗时 %.1f s" % (ok, time.time() - t))
        print("@@JSON@@" + json.dumps(
            {"ok": bool(ok), "project": a.project, "src": a.design,
             "design": dst, "t": round(time.time() - t, 1)},
            ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


def cmd_flowclean(a):
    """保留指定 copper，删除其余所有 copper。"""
    d = connect(port=a.port)
    try:
        proj, ed = _editor(d, a.project, a.design)
        a.keep = _resolve_sel(ed, a.keep)
        cu0 = _copper(ed)
        print("copper: %d 个" % len(cu0))
        if a.keep not in cu0:
            print("!! 保留对象 %s 不是 copper 或不存在" % a.keep)
            print("@@JSON@@" + json.dumps({"ok": False,
                                           "msg": "keep 无效"},
                                          ensure_ascii=False))
            return 1
        dele = [n for n in cu0 if n != a.keep]
        print("保留 %s，待删 %d 个" % (a.keep, len(dele)), flush=True)
        t = time.time()
        if dele:
            ed.Delete(["NAME:Selections", "Selections:=", _sel(dele)])
        print("  删除完成 %.1f s" % (time.time() - t))
        cu1 = _copper(ed)
        ok = (cu1 == [a.keep])
        print("  剩余 copper: %s" % cu1)
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        print("@@JSON@@" + json.dumps(
            {"ok": ok, "n_deleted": len(dele), "kept": a.keep,
             "left": cu1, "t": round(time.time() - t, 1)}, ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


def cmd_flowxfer(a):
    """把源设计的全部 copper 复制到目标设计。"""
    d = connect(port=a.port)
    try:
        _, ed_s = _editor(d, a.src_project, a.src_design)
        cu_s = _copper(ed_s)
        print("源 %s/%s copper: %d 个"
              % (a.src_project, a.src_design, len(cu_s)))
        if not cu_s:
            print("!! 源设计没有 copper")
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "源无 copper"},
                                          ensure_ascii=False))
            return 1
        t = time.time()
        ed_s.Copy(["NAME:Selections", "Selections:=", _sel(cu_s)])
        print("  Copy 完成 %.1f s" % (time.time() - t), flush=True)

        _, ed_t = _editor(d, a.project, a.design)
        before = set(_names(ed_t))
        t = time.time()
        ed_t.Paste()
        print("  Paste 完成 %.1f s" % (time.time() - t), flush=True)
        new = sorted(set(_names(ed_t)) - before)
        cu_t = _copper(ed_t)
        ok = (len(new) == len(cu_s))
        print("  粘贴新对象 %d / 期望 %d" % (len(new), len(cu_s)))
        print("  目标 copper 总数: %d" % len(cu_t))
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        print("@@JSON@@" + json.dumps(
            {"ok": ok, "n_src": len(cu_s), "n_new": len(new),
             "n_copper": len(cu_t)}, ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


def cmd_flowrot(a):
    """把除保留对象外的所有 copper 绕 Z 轴旋转 -90°。"""
    d = connect(port=a.port)
    try:
        proj, ed = _editor(d, a.project, a.design)
        cu = _copper(ed)
        tgt = [n for n in cu if n != a.keep] if a.keep else list(cu)
        print("待旋转: %d 个" % len(tgt))
        if not tgt:
            print("!! 没有待旋转对象")
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "无对象"},
                                          ensure_ascii=False))
            return 1
        lo = [1e9] * 3
        hi = [-1e9] * 3

        def bbox(objs):
            L = [1e9] * 3
            H = [-1e9] * 3
            _bg = _iron_batch_geom(d, a.project, a.design, objs,
                                   need_bbox=True, ed=ed)
            for n in objs:
                b = _bg["bboxes"].get(n)
                if not b:
                    continue
                for k in range(3):
                    L[k] = min(L[k], b[k])
                    H[k] = max(H[k], b[k + 3])
            return L, H

        lo, hi = bbox(tgt)
        print("  旋转前 bbox X %.2f..%.2f Y %.2f..%.2f Z %.2f..%.2f"
              % (lo[0], hi[0], lo[1], hi[1], lo[2], hi[2]))
        t = time.time()
        ed.Rotate(["NAME:Selections", "Selections:=", _sel(tgt),
                   "NewPartsModelFlag:=", "Model"],
                  ["NAME:RotateParameters", "RotateAxis:=", "Z",
                   "RotateAngle:=", a.angle])
        print("  Rotate 完成 %.1f s（%s）" % (time.time() - t, a.angle))
        lo2, hi2 = bbox(tgt)
        print("  旋转后 bbox X %.2f..%.2f Y %.2f..%.2f Z %.2f..%.2f"
              % (lo2[0], hi2[0], lo2[1], hi2[1], lo2[2], hi2[2]))
        print("@@JSON@@" + json.dumps(
            {"ok": True, "n": len(tgt), "angle": a.angle,
             "t": round(time.time() - t, 1)}, ensure_ascii=False))
        return 0
    finally:
        disconnect(d)


def cmd_flowalign(a):
    """平移除保留对象外的所有 copper，使 --via 与 --keep 位置重合。"""
    d = connect(port=a.port)
    try:
        proj, ed = _editor(d, a.project, a.design)
        a.via = _resolve_sel(ed, a.via)
        cu = _copper(ed)
        if a.keep not in cu or a.via not in cu:
            print("!! keep/via 必须是该设计里的 copper 对象")
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "对象无效"},
                                          ensure_ascii=False))
            return 1
        c_t = _center(ed, a.keep)
        c_v = _center(ed, a.via)
        dx, dy, dz = (c_t[0] - c_v[0], c_t[1] - c_v[1], c_t[2] - c_v[2])
        print("目标孔 %-16s (%.4f, %.4f, %.4f)" % ((a.keep,) + c_t))
        print("绕组孔 %-16s (%.4f, %.4f, %.4f)" % ((a.via,) + c_v))
        print("Δ = (%+.4f, %+.4f, %+.4f)" % (dx, dy, dz))
        tgt = [n for n in cu if n != a.keep]
        print("待平移: %d 个" % len(tgt), flush=True)
        t = time.time()
        ed.Move(["NAME:Selections", "Selections:=", _sel(tgt),
                 "NewPartsModelFlag:=", "Model"],
                ["NAME:TranslateParameters",
                 "TranslateVectorX:=", "%.6fmm" % dx,
                 "TranslateVectorY:=", "%.6fmm" % dy,
                 "TranslateVectorZ:=", "%.6fmm" % dz])
        print("  Move 完成 %.1f s" % (time.time() - t))
        c_v2 = _center(ed, a.via)
        err = max(abs(c_v2[k] - c_t[k]) for k in range(3))
        print("  对齐后绕组孔 (%.4f, %.4f, %.4f)  偏差 %.6f mm"
              % (c_v2[0], c_v2[1], c_v2[2], err))
        ok = err < 1e-3
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        print("@@JSON@@" + json.dumps(
            {"ok": ok, "n": len(tgt), "err": round(err, 6),
             "keep": a.keep, "via": a.via,
             "d": [round(dx, 4), round(dy, 4), round(dz, 4)],
             "t": round(time.time() - t, 1)}, ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


def _group_bbox_center(ed, objs):
    """返回多个实体合并包围盒的中心 (cx, cy, cz)。"""
    lo = [1e9, 1e9, 1e9]
    hi = [-1e9, -1e9, -1e9]
    for n in objs:
        b = [float(v) for v in ed.GetObjectBoundingBox(n)]
        for k in range(3):
            lo[k] = min(lo[k], b[k])
            hi[k] = max(hi[k], b[k + 3])
    return ((lo[0] + hi[0]) / 2.0,
            (lo[1] + hi[1]) / 2.0,
            (lo[2] + hi[2]) / 2.0)


def cmd_flowcorealign(a):
    """以第 1 组定位孔与磁芯的相对位置为基准，对齐其余各组磁芯。"""
    d = connect(port=a.port)
    try:
        proj, ed = _editor(d, a.project, a.design)
        t0 = time.time()

        # ---------- 1. 收集并按 XY 位置聚类磁芯实体 ----------
        solids = [str(x) for x in ed.GetObjectsInGroup("Solids")]
        cu_names = _copper(ed)
        cu_set = set(cu_names)
        skip_mats = {"copper", "vacuum", "air", "fr4_epoxy", "fr4", "pec", "solder"}
        want_mat_raw = (a.core_mat or "").strip().strip('"')
        want_mat = want_mat_raw.lower()
        by_mat = {}

        if want_mat:
            # 指定了磁芯材料 -> 直接按材质取实体，跳过全部无关实体
            try:
                cand_core = [str(x) for x in ed.GetObjectsByMaterial(want_mat_raw)
                             if str(x) in set(solids)]
            except Exception:
                cand_core = []
            if cand_core:
                _bg_c = _iron_batch_geom(d, a.project, a.design, cand_core,
                                         need_bbox=True, ed=ed)
                for s in cand_core:
                    b = _bg_c["bboxes"].get(s)
                    if b:
                        c = ((b[0] + b[3]) / 2.0, (b[1] + b[4]) / 2.0, (b[2] + b[5]) / 2.0)
                        by_mat.setdefault(want_mat_raw, []).append((s, c, b))
        if not by_mat:
            # 先排除全部 copper（占 95%+ 实体），只对极少数非铜实体查材质并缓存
            non_cu_solids = [s for s in solids if s not in cu_set and s.lower() != "region"]
            _bg_nc = _iron_batch_geom(d, a.project, a.design, non_cu_solids,
                                      need_mat=True, need_bbox=True, ed=ed)
            non_cu_cache = []
            unassigned_cache = []
            for s in non_cu_solids:
                m = str(_bg_nc["mats"].get(s, "")).strip().strip('"')
                b = _bg_nc["bboxes"].get(s)
                if not b:
                    continue
                c = ((b[0] + b[3]) / 2.0, (b[1] + b[4]) / 2.0, (b[2] + b[5]) / 2.0)
                if not m or m == "?":
                    unassigned_cache.append((s, c, b))
                    continue
                ml = m.lower()
                non_cu_cache.append((s, m, ml, c, b))
                if want_mat:
                    if ml == want_mat:
                        by_mat.setdefault(m, []).append((s, c, b))
                elif ml not in skip_mats:
                    by_mat.setdefault(m, []).append((s, c, b))

            if not by_mat and not want_mat:
                # 放宽过滤，直接复用已缓存的 non_cu_cache（零额外 COM 调用）
                for s, m, ml, c, b in non_cu_cache:
                    if ml in {"copper", "vacuum", "air"}:
                        continue
                    by_mat.setdefault(m, []).append((s, c, b))

            if not by_mat and not want_mat and unassigned_cache:
                # 兜底：部分导入磁芯尚未赋材质（Material=""），过滤掉 Non-Model 后纳入候选
                for s, c, b in unassigned_cache:
                    try:
                        is_model = str(ed.GetPropertyValue(
                            "Geometry3DAttributeTab", s, "Model")).strip().lower()
                        if is_model == "false":
                            continue
                    except Exception:
                        pass
                    by_mat.setdefault("(未赋材质)", []).append((s, c, b))

        if not by_mat:
            msg = "未找到非铜/非空气磁芯实体"
            print("!! " + msg)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                          ensure_ascii=False))
            return 1

        def _cluster_xy(items, tol=1.0):
            grps = []
            for item in items:
                s, c, b = item
                placed = False
                for g in grps:
                    c0 = g[0][1]
                    if abs(c[0] - c0[0]) < tol and abs(c[1] - c0[1]) < tol:
                        g.append(item)
                        placed = True
                        break
                if not placed:
                    grps.append([item])
            return grps

        # 若存在多种非铜材料，优先选能聚出最多组的材料（同组数时优先实体数更多）
        best_mat, best_grps = None, []
        for m, items in by_mat.items():
            grps = _cluster_xy(items)
            if (len(grps), sum(len(g) for g in grps)) > (
                len(best_grps), sum(len(g) for g in best_grps)
            ):
                best_mat, best_grps = m, grps

        if not best_grps:
            msg = "未找到有效磁芯分组"
            print("!! " + msg)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                          ensure_ascii=False))
            return 1

        core_groups = []
        for g in best_grps:
            names_g = [x[0] for x in g]
            # 直接用已取到的包围盒合并求中心，零额外 COM 调用
            lo = [min(x[2][k] for x in g) for k in range(3)]
            hi = [max(x[2][k + 3] for x in g) for k in range(3)]
            c_g = ((lo[0] + hi[0]) / 2.0,
                   (lo[1] + hi[1]) / 2.0,
                   (lo[2] + hi[2]) / 2.0)
            core_groups.append({"solids": names_g, "c": c_g})
        n_core = len(core_groups)
        print("磁芯材料: %s，共 %d 个实体 -> %d 组磁芯"
              % (best_mat, sum(len(g["solids"]) for g in core_groups), n_core))

        # ---------- 2. 定位基准孔（第 1 组）与其余定位孔 ----------
        _bg_cu = _iron_batch_geom(d, a.project, a.design, cu_names,
                                  need_bbox=True, ed=ed)
        cu_info = {}
        for s in cu_names:
            b = _bg_cu["bboxes"].get(s)
            if not b:
                continue
            c = ((b[0] + b[3]) / 2.0, (b[1] + b[4]) / 2.0, (b[2] + b[5]) / 2.0)
            sz = (b[3] - b[0], b[4] - b[1], b[5] - b[2])
            cu_info[s] = (c, sz)

        def _find_coincident(name, tol=0.05):
            c0, sz0 = cu_info[name]
            out = []
            for s, (c, sz) in cu_info.items():
                if s == name:
                    continue
                if (math.sqrt((c[0] - c0[0]) ** 2 + (c[1] - c0[1]) ** 2
                              + (c[2] - c0[2]) ** 2) < tol
                        and abs(sz[0] - sz0[0]) < 0.05
                        and abs(sz[1] - sz0[1]) < 0.05
                        and abs(sz[2] - sz0[2]) < 0.2):
                    out.append(s)
            return out

        keep_spec = (a.keep or "auto").strip()
        base_name = None
        if keep_spec == "@sel":
            base_name = _resolve_sel(ed, "@sel")
        elif keep_spec and keep_spec != "auto":
            if keep_spec in cu_info:
                base_name = keep_spec
            else:
                print("  提示: 指定 keep=%s 不在当前 copper 中，切换自动识别" % keep_spec)

        if not base_name:
            # 优先找重合孔对（第 8 步对齐后，目标定位孔与绕组第 1 组定位孔完全重合）
            coinc_clusters = []
            visited = set()
            cu_list = list(cu_info.items())
            for i in range(len(cu_list)):
                s1, (c1, sz1) = cu_list[i]
                if s1 in visited:
                    continue
                grp = [s1]
                for j in range(i + 1, len(cu_list)):
                    s2, (c2, sz2) = cu_list[j]
                    if s2 in visited:
                        continue
                    if (math.sqrt((c1[0] - c2[0]) ** 2 + (c1[1] - c2[1]) ** 2
                                  + (c1[2] - c2[2]) ** 2) < 0.05
                            and abs(sz1[0] - sz2[0]) < 0.05
                            and abs(sz1[1] - sz2[1]) < 0.05
                            and abs(sz1[2] - sz2[2]) < 0.2):
                        grp.append(s2)
                        visited.add(s2)
                if len(grp) >= 2:
                    visited.add(s1)
                    coinc_clusters.append(grp)
            if len(coinc_clusters) == 1:
                base_name = coinc_clusters[0][0]
                print("自动识别基准重合孔: %s" % ", ".join(coinc_clusters[0]))
            else:
                # 尝试读取 AEDT 当前唯一选中的 copper
                sel = [str(x).split(":")[0] for x in ed.GetSelections()]
                sel_cu = [s for s in sel if s in cu_info]
                if len(sel_cu) == 1:
                    base_name = sel_cu[0]
                    print("使用当前选中定位孔作为基准: %s" % base_name)
                elif len(coinc_clusters) > 1:
                    # 多个重合孔对时优先选名称含 SGND 的
                    sg = [g for g in coinc_clusters
                          if any(x.upper().startswith("SGND") for x in g)]
                    if len(sg) == 1:
                        base_name = sg[0][0]
                        print("自动识别 SGND 基准重合孔: %s" % ", ".join(sg[0]))

        if not base_name or base_name not in cu_info:
            msg = "无法自动识别第 1 组基准定位孔；请在 AEDT 中选中第 1 组定位孔后重试"
            print("!! " + msg)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                          ensure_ascii=False))
            return 1

        twins = _find_coincident(base_name)
        ref_candidates = twins + [base_name] if twins else [base_name]

        def _dedup_holes(cand_names):
            holes = []
            for s in cand_names:
                c, _ = cu_info[s]
                merged = False
                for h in holes:
                    if abs(c[0] - h["c"][0]) < 0.1 and abs(c[1] - h["c"][1]) < 0.1:
                        h["names"].append(s)
                        if s == base_name or s in twins:
                            h["is_base"] = True
                        merged = True
                        break
                if not merged:
                    holes.append({
                        "names": [s],
                        "c": c,
                        "is_base": (s == base_name or s in twins),
                    })
            return holes

        def _find_holes(exact_n=None):
            # 规则 A: 同名前缀（去掉尾部数字）+ 同尺寸
            best_h, best_rule = [], ""
            for ref_s in ref_candidates:
                pfx = re.sub(r"\d+$", "", ref_s)
                _, rsz = cu_info[ref_s]
                cands = [
                    s for s, (_, sz) in cu_info.items()
                    if s.startswith(pfx)
                    and abs(sz[0] - rsz[0]) < 0.05
                    and abs(sz[1] - rsz[1]) < 0.05
                    and abs(sz[2] - rsz[2]) < 0.2
                ]
                h_try = _dedup_holes(cands)
                if not any(h["is_base"] for h in h_try):
                    continue
                if exact_n is not None:
                    if len(h_try) == exact_n:
                        return h_try, "前缀 '%s*' + 同尺寸" % pfx
                elif len(h_try) >= 2 and len(h_try) > len(best_h):
                    best_h = h_try
                    best_rule = "前缀 '%s*' + 同尺寸" % pfx
            if best_h:
                return best_h, best_rule

            # 规则 B (兜底): 同尺寸 + 共线 (同 X 或同 Y 容差 0.5mm)
            bc, bsz = cu_info[base_name]
            for axis_idx, axis_lbl in ((0, "X"), (1, "Y")):
                cands = [
                    s for s, (c, sz) in cu_info.items()
                    if abs(c[axis_idx] - bc[axis_idx]) < 0.5
                    and abs(sz[0] - bsz[0]) < 0.05
                    and abs(sz[1] - bsz[1]) < 0.05
                    and abs(sz[2] - bsz[2]) < 0.2
                ]
                h_try = _dedup_holes(cands)
                if not any(h["is_base"] for h in h_try):
                    continue
                if exact_n is not None:
                    if len(h_try) == exact_n:
                        return h_try, "同 %s 轴共线 + 同尺寸" % axis_lbl
                elif len(h_try) >= 2 and len(h_try) > len(best_h):
                    best_h = h_try
                    best_rule = "同 %s 轴共线 + 同尺寸" % axis_lbl
            return best_h, best_rule

        holes, used_rule = ([], "")
        if n_core >= 2:
            holes, used_rule = _find_holes(exact_n=n_core)
        if not holes:
            holes, used_rule = _find_holes(exact_n=None)

        n_holes = len(holes)
        if n_holes < 2:
            msg = ("以 %s 仅找到 %d 个定位孔（至少需要 2 个才能复制/对齐其余磁芯）"
                   % (base_name, n_holes))
            print("!! " + msg)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                          ensure_ascii=False))
            return 1
        if n_core > n_holes:
            msg = ("磁芯组数多于定位孔数量（磁芯 %d 组，以 %s 仅找到 %d 个孔），中止以防错配"
                   % (n_core, base_name, n_holes))
            print("!! " + msg)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                          ensure_ascii=False))
            return 1

        print("定位孔识别方式: %s，共 %d 个唯一孔位" % (used_rule, n_holes))

        # ---------- 3. 沿主阵列轴排序并配对（不足则由第 1 组磁芯自动复制） ----------
        span_x = max(h["c"][0] for h in holes) - min(h["c"][0] for h in holes)
        span_y = max(h["c"][1] for h in holes) - min(h["c"][1] for h in holes)
        if span_y >= span_x:
            holes.sort(key=lambda h: -h["c"][1])
            core_groups.sort(key=lambda g: -g["c"][1])
            axis_name = "Y(降序)"
            pitches = [abs(holes[i]["c"][1] - holes[i + 1]["c"][1])
                       for i in range(n_holes - 1)]
        else:
            holes.sort(key=lambda h: h["c"][0])
            core_groups.sort(key=lambda g: g["c"][0])
            axis_name = "X(升序)"
            pitches = [abs(holes[i]["c"][0] - holes[i + 1]["c"][0])
                       for i in range(n_holes - 1)]

        min_pitch = min(pitches) if pitches else 0.0
        base_idx = next(i for i, h in enumerate(holes) if h["is_base"])
        bh = holes[base_idx]

        # 确定基准磁芯组 & 各孔位已有磁芯映射
        matched_cores = {}
        if n_core == n_holes:
            nearest_core_idx = min(
                range(n_core),
                key=lambda i: math.hypot(core_groups[i]["c"][0] - bh["c"][0],
                                         core_groups[i]["c"][1] - bh["c"][1]),
            )
            if nearest_core_idx != base_idx:
                msg = ("基准孔(#%d)最近的磁芯组是 #%d，序号不一致，中止以防错配"
                       % (base_idx + 1, nearest_core_idx + 1))
                print("!! " + msg)
                print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                              ensure_ascii=False))
                return 1
            base_core = core_groups[base_idx]
            for i in range(n_holes):
                matched_cores[i] = core_groups[i]
        else:
            # 仅有 1 组（或部分组）磁芯：选取离基准孔最近的磁芯组作为第 1 组模板
            base_core_idx = min(
                range(n_core),
                key=lambda i: math.hypot(core_groups[i]["c"][0] - bh["c"][0],
                                         core_groups[i]["c"][1] - bh["c"][1]),
            )
            base_core = core_groups[base_core_idx]
            matched_cores[base_idx] = base_core
            bc_tmp = base_core["c"]
            off_tmp = (bc_tmp[0] - bh["c"][0],
                       bc_tmp[1] - bh["c"][1],
                       bc_tmp[2] - bh["c"][2])
            for ci, g in enumerate(core_groups):
                if ci == base_core_idx:
                    continue
                avail = [hi for hi in range(n_holes) if hi not in matched_cores]
                best_hi = min(
                    avail,
                    key=lambda hi: math.hypot(
                        g["c"][0] - (holes[hi]["c"][0] + off_tmp[0]),
                        g["c"][1] - (holes[hi]["c"][1] + off_tmp[1]),
                    ),
                )
                d_match = math.hypot(
                    g["c"][0] - (holes[best_hi]["c"][0] + off_tmp[0]),
                    g["c"][1] - (holes[best_hi]["c"][1] + off_tmp[1]),
                )
                if min_pitch > 0 and d_match > min_pitch * 0.6:
                    msg = ("已有磁芯组 %s 无法匹配到任何定位孔（最小偏差 %.2f mm > %.2f mm），中止以防错配"
                           % (",".join(g["solids"]), d_match, min_pitch * 0.6))
                    print("!! " + msg)
                    print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                                  ensure_ascii=False))
                    return 1
                matched_cores[best_hi] = g

        bc_core = base_core["c"]
        off = (bc_core[0] - bh["c"][0],
               bc_core[1] - bh["c"][1],
               bc_core[2] - bh["c"][2])
        mode_desc = ("对齐已有 %d 组磁芯" % n_core if n_core == n_holes
                     else "基于基准组自动复制其余 %d 组磁芯" % (n_holes - len(matched_cores)))
        print("阵列主轴: %s（最小孔间距 %.2f mm）| 模式: %s" % (axis_name, min_pitch, mode_desc))
        print("基准组 #%d: 孔 %s (%.4f, %.4f, %.4f) -> 磁芯 %s (%.4f, %.4f, %.4f)"
              % (base_idx + 1, "/".join(bh["names"]),
                 bh["c"][0], bh["c"][1], bh["c"][2],
                 ",".join(base_core["solids"]),
                 bc_core[0], bc_core[1], bc_core[2]))
        print("基准相对偏移 Δ_base = (%+.4f, %+.4f, %+.4f) mm" % off)

        # ---------- 4. 逐组计算平移/复制计划并做安全检查 ----------
        plan = []
        for i in range(n_holes):
            h = holes[i]
            tgt = (h["c"][0] + off[0], h["c"][1] + off[1], h["c"][2] + off[2])
            g = matched_cores.get(i)
            if g is not None:
                dv = (tgt[0] - g["c"][0], tgt[1] - g["c"][1], tgt[2] - g["c"][2])
                dxy = math.hypot(dv[0], dv[1])
                if min_pitch > 0 and dxy > min_pitch * 0.6:
                    msg = ("组 #%d 平移距离 %.2f mm 超过安全阈值 %.2f mm，中止以防错配"
                           % (i + 1, dxy, min_pitch * 0.6))
                    print("!! " + msg)
                    print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                                  ensure_ascii=False))
                    return 1
                plan.append(("move", i, h, g, tgt, dv))
            else:
                dv = (h["c"][0] - bh["c"][0],
                      h["c"][1] - bh["c"][1],
                      h["c"][2] - bh["c"][2])
                plan.append(("clone", i, h, base_core, tgt, dv))

        # ---------- 5. 执行平移 / 自动复制并逐组校验 ----------
        n_moved = 0
        n_solids_moved = 0
        n_cloned = 0
        n_solids_cloned = 0
        max_err = 0.0
        moves_out = []
        for action, i, h, g, tgt, dv in plan:
            dx, dy, dz = dv
            solids_used = list(g["solids"])
            if action == "clone":
                if a.dry_run:
                    status = "DRY-RUN(待复制)"
                    err = 0.0
                    n_cloned += 1
                    n_solids_cloned += len(solids_used)
                else:
                    before = set(_names(ed))
                    ed.DuplicateAlongLine(
                        ["NAME:Selections", "Selections:=", _sel(solids_used),
                         "NewPartsModelFlag:=", "Model"],
                        ["NAME:DuplicateToAlongLineParameters",
                         "CreateNewObjects:=", True,
                         "XComponent:=", "%.6fmm" % dx,
                         "YComponent:=", "%.6fmm" % dy,
                         "ZComponent:=", "%.6fmm" % dz,
                         "Numclones:=", "2"],
                        ["NAME:Options", "DuplicateAssignments:=", True],
                    )
                    added = sorted(set(_names(ed)) - before)
                    if not added:
                        msg = "组 #%d 自动复制磁芯失败（未生成新实体）" % (i + 1)
                        print("!! " + msg)
                        print("@@JSON@@" + json.dumps({"ok": False, "msg": msg},
                                                      ensure_ascii=False))
                        return 1
                    solids_used = added
                    c_after = _group_bbox_center(ed, added)
                    err = max(abs(c_after[k] - tgt[k]) for k in range(3))
                    max_err = max(max_err, err)
                    n_cloned += 1
                    n_solids_cloned += len(added)
                    status = "已复制(偏差 %.6f mm)" % err
            else:
                need_move = (i != base_idx) and (max(abs(dx), abs(dy), abs(dz)) >= 1e-4)
                if i == base_idx:
                    status = "基准(不动)"
                    err = 0.0
                elif not need_move:
                    status = "已对齐(跳过)"
                    err = 0.0
                elif a.dry_run:
                    status = "DRY-RUN"
                    err = 0.0
                    n_moved += 1
                    n_solids_moved += len(solids_used)
                else:
                    ed.Move(
                        ["NAME:Selections", "Selections:=", _sel(solids_used),
                         "NewPartsModelFlag:=", "Model"],
                        ["NAME:TranslateParameters",
                         "TranslateVectorX:=", "%.6fmm" % dx,
                         "TranslateVectorY:=", "%.6fmm" % dy,
                         "TranslateVectorZ:=", "%.6fmm" % dz],
                    )
                    c_after = _group_bbox_center(ed, solids_used)
                    err = max(abs(c_after[k] - tgt[k]) for k in range(3))
                    max_err = max(max_err, err)
                    n_moved += 1
                    n_solids_moved += len(solids_used)
                    status = "已移动(偏差 %.6f mm)" % err

            print("  组 #%d | 孔 %-18s | 磁芯 %s | Δ=(%+.4f, %+.4f, %+.4f) | %s"
                  % (i + 1, "/".join(h["names"]), ",".join(solids_used),
                     dx, dy, dz, status), flush=True)
            moves_out.append({
                "group": i + 1,
                "hole": h["names"],
                "solids": solids_used,
                "d": [round(dx, 4), round(dy, 4), round(dz, 4)],
                "moved": bool(action == "move" and i != base_idx and not a.dry_run
                              and max(abs(dx), abs(dy), abs(dz)) >= 1e-4),
                "cloned": bool(action == "clone" and not a.dry_run),
                "err": round(err, 6),
            })

        ok = max_err < 1e-3
        dt = round(time.time() - t0, 1)
        print("完成: 共 %d 组磁芯，%s复制 %d 组（%d 个实体）、移动 %d 组（%d 个实体），最大偏差 %.6f mm，耗时 %.1f s"
              % (n_holes, "计划" if a.dry_run else "",
                 n_cloned, n_solids_cloned, n_moved, n_solids_moved, max_err, dt))
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        print("@@JSON@@" + json.dumps({
            "ok": ok,
            "dry_run": bool(a.dry_run),
            "n_groups": n_holes,
            "n_moved": n_moved,
            "n_solids": n_solids_moved,
            "n_cloned": n_cloned,
            "n_solids_cloned": n_solids_cloned,
            "base_group": base_idx + 1,
            "base_hole": bh["names"],
            "base_core": base_core["solids"],
            "offset": [round(off[0], 4), round(off[1], 4), round(off[2], 4)],
            "max_err": round(max_err, 6),
            "moves": moves_out,
            "t": dt,
        }, ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


# ------------------------------------------------------- 第三页：副边激励
def _copper_vol(ed, names=None, d=None, pname="", dname=""):
    """返回 [(name, volume)]，体积单位 mm^3；提供 d 时自动走 IronPython 批处理。"""
    if names is None:
        names = _copper(ed)
    _bg = _iron_batch_geom(d, pname, dname, names, need_vol=True, ed=ed)
    vols = _bg["vols"]
    return [(n, vols[n]) for n in names if n in vols]


def cmd_flowsgnd(a):
    """删除所有以 SGND 为前缀的 copper 实体。"""
    d = connect(port=a.port)
    try:
        proj, ed = _editor(d, a.project, a.design)
        cu0 = _copper(ed)
        tgt = sorted([n for n in cu0 if n.upper().startswith(a.prefix.upper())])
        print("copper %d 个，其中 %s 前缀 %d 个"
              % (len(cu0), a.prefix, len(tgt)))
        if not tgt:
            print("没有需要删除的")
            print("@@JSON@@" + json.dumps({"ok": True, "n": 0,
                                           "left": len(cu0)},
                                          ensure_ascii=False))
            return 0
        for n in tgt:
            print("   %s" % n)
        t = time.time()
        ed.Delete(["NAME:Selections", "Selections:=", _sel(tgt)])
        print("  删除完成 %.1f s" % (time.time() - t))
        cu1 = _copper(ed)
        left = [n for n in cu1 if n.upper().startswith(a.prefix.upper())]
        ok = not left
        print("  剩余 copper %d 个；%s 前缀剩 %d 个" % (len(cu1), a.prefix,
                                                       len(left)))
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        print("@@JSON@@" + json.dumps(
            {"ok": ok, "n": len(tgt), "left": len(cu1),
             "t": round(time.time() - t, 1)}, ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


def cmd_flowfind(a):
    """读 AEDT 当前选中的 1 个 copper，找出体积相近的同类实体。"""
    d = connect(port=a.port)
    try:
        proj, ed = _editor(d, a.project, a.design)
        sel = [str(x).split(":")[0] for x in ed.GetSelections()]
        if len(sel) != 1:
            print("!! 请在 AEDT 里选中正好 1 个实体（当前 %d 个）" % len(sel))
            print("@@JSON@@" + json.dumps(
                {"ok": False, "msg": "请选中 1 个实体"}, ensure_ascii=False))
            return 1
        ref = sel[0]
        cu = _copper(ed)
        if ref not in cu:
            print("!! %s 不是 copper 实体" % ref)
            print("@@JSON@@" + json.dumps({"ok": False,
                                           "msg": "选中的不是 copper"},
                                          ensure_ascii=False))
            return 1
        rows = _copper_vol(ed, cu, d=d, pname=a.project, dname=a.design)
        vmap = dict(rows)
        v0 = vmap.get(ref)
        if not v0:
            print("!! 取不到 %s 的体积" % ref)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "体积为 0"},
                                          ensure_ascii=False))
            return 1
        lo, hi = v0 * (1 - a.tol / 100.0), v0 * (1 + a.tol / 100.0)
        same = sorted([(n, v) for n, v in rows if lo <= v <= hi],
                      key=lambda t: -t[1])
        print("参照: %s  体积 %.4f mm3  容差 ±%g%%  -> [%.4f, %.4f]"
              % (ref, v0, a.tol, lo, hi))
        print("同类实体: %d 个" % len(same))
        import collections
        g = collections.Counter(round(v, 2) for n, v in same)
        for k, c in g.most_common(8):
            print("   体积 %.2f mm3  x %d" % (k, c))
        print("@@JSON@@" + json.dumps(
            {"ok": True, "ref": ref, "vol": round(v0, 4),
             "n": len(same), "names": [n for n, v in same]},
            ensure_ascii=False))
        return 0
    finally:
        disconnect(d)


def _chamfer_offset(ed, ref, d=None, pname="", dname=""):
    """在参照实体顶层轮廓上找 135°(转折45°)顶点，返回相对 y_min 的偏移。

    用 GetEdgePositionAtNormalizedParameter 重建轮廓 —— GetVertexPosition 在 gRPC 下不可用。
    """
    import math
    bb = [float(v) for v in ed.GetObjectBoundingBox(ref)]
    ztop = bb[5]
    ymin = bb[1]
    segs = _iron_batch_top_edges(d, pname, dname, ref, ztop, 1e-3, ed=ed)
    adj = {}
    for p0, p1 in segs:
        a = (round(p0[0], 5), round(p0[1], 5))
        b = (round(p1[0], 5), round(p1[1], 5))
        adj.setdefault(a, []).append(b)
        adj.setdefault(b, []).append(a)
    if len(adj) < 3:
        return None, "轮廓顶点不足"
    start = min(adj)
    loop = [start]
    prev, cur = None, start
    for _ in range(len(adj) + 2):
        nx = [x for x in adj[cur] if x != prev]
        if not nx:
            break
        prev, cur = cur, nx[0]
        if cur == start:
            break
        loop.append(cur)
    n = len(loop)
    cand = []
    for i in range(n):
        p0, p1, p2 = loop[i - 1], loop[i], loop[(i + 1) % n]
        v1 = (p1[0] - p0[0], p1[1] - p0[1])
        v2 = (p2[0] - p1[0], p2[1] - p1[1])
        l1 = math.hypot(*v1)
        l2 = math.hypot(*v2)
        if l1 < 1e-9 or l2 < 1e-9:
            continue
        c = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
        turn = math.degrees(math.acos(c))
        if 40.0 <= turn <= 50.0:
            cand.append((p1, turn))
    if not cand:
        return None, "没找到 135° 倒角顶点"
    ymid = (bb[1] + bb[4]) / 2.0
    best = min(cand, key=lambda t: abs(t[0][1] - ymid))
    return best[0][1] - ymin, ("135° 顶点 (%.5f, %.5f) 转折 %.2f°，共 %d 个候选"
                               % (best[0][0], best[0][1], best[1], len(cand)))


def cmd_flowsection(a):
    """对与参照同体积的实体，在 135° 倒角处批量开 section（每 Y 组一次调用）。"""
    d, app = open_design(a.project, a.design, port=a.port)
    try:
        ed = app._odesign.SetActiveEditor("3D Modeler")
        m = app.modeler
        a.ref = _resolve_sel(ed, a.ref)
        cu = _copper(ed)
        vmap = dict(_copper_vol(ed, cu, d=d, pname=a.project, dname=a.design))
        v0 = vmap.get(a.ref)
        if not v0:
            print("!! 参照 %s 不存在或体积为 0" % a.ref)
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "参照无效"},
                                          ensure_ascii=False))
            return 1
        lo, hi = v0 * (1 - a.tol / 100.0), v0 * (1 + a.tol / 100.0)
        same = [n for n, v in vmap.items() if lo <= v <= hi]
        print("参照 %s 体积 %.4f，同类 %d 个" % (a.ref, v0, len(same)))

        # 切割偏移
        if a.offset and a.offset.lower() != "auto":
            off = float(a.offset)
            how = "用户指定"
        elif (a.ref + "_Section1") in _names(ed):
            # 参照上已有手工 section -> 直接沿用它的位置（最忠实）
            _b = [float(v) for v in ed.GetObjectBoundingBox(a.ref + "_Section1")]
            _r = [float(v) for v in ed.GetObjectBoundingBox(a.ref)]
            off = (_b[1] + _b[4]) / 2.0 - _r[1]
            how = "沿用已有 %s_Section1" % a.ref
        else:
            off, how = _chamfer_offset(ed, a.ref, d=d, pname=a.project, dname=a.design)
            if off is None:
                bb = [float(v) for v in ed.GetObjectBoundingBox(a.ref)]
                off = (bb[4] - bb[1]) / 2.0
                how = "倒角检测失败(%s)，退回用 Y 中点" % how
        print("切割偏移 = %.5f mm（%s）" % (off, how))

        # 已有 section 的跳过
        exist = set(_names(ed))
        same = [n for n in same if not any(
            e.startswith(n + "_Section") for e in exist)]
        # 按 y_min 分组（批量取全部 same 包围盒）
        import collections
        groups = collections.defaultdict(list)
        _bg_s = _iron_batch_geom(d, a.project, a.design, same,
                                 need_bbox=True, ed=ed)
        for n in same:
            bb = _bg_s["bboxes"].get(n)
            if bb:
                groups[round(bb[1], 2)].append(n)
        print("待切割 %d 个，分 %d 组" % (len(same), len(groups)))

        made, fails = [], []
        known_names = set(exist)
        for i, (ykey, pads) in enumerate(sorted(groups.items()), 1):
            ycut = ykey + off
            cname = "CS_SEC_%05d" % abs(int(round(ycut * 100)))
            before = known_names
            try:
                m.create_coordinate_system(origin=[0, ycut, 0], name=cname)
                m.set_working_coordinate_system(cname)
                m.section(pads, "ZX")
            except Exception as e:
                fails.append((ykey, str(e)[:90]))
                print("  [%d/%d] y=%.3f !! 失败 %s"
                      % (i, len(groups), ycut, str(e)[:80]), flush=True)
                continue
            after_names = set(_names(ed))
            new = sorted(after_names - before)
            known_names = after_names
            _bg_new = _iron_batch_geom(d, a.project, a.design, new,
                                       need_bbox=True, ed=ed)
            bad = []
            for nm in new:
                bb = _bg_new["bboxes"].get(nm)
                if not bb or abs((bb[1] + bb[4]) / 2.0 - ycut) > 0.01:
                    bad.append(nm)
            if len(new) != len(pads) or bad:
                fails.append((ykey, "新建 %d/%d 异常" % (len(new), len(pads))))
                print("  [%d/%d] y=%.3f !! 新建 %d/%d %s"
                      % (i, len(groups), ycut, len(new), len(pads), bad),
                      flush=True)
            else:
                made += new
                print("  [%d/%d] y=%.5f  %d 个 pad -> %d 片"
                      % (i, len(groups), ycut, len(pads), len(new)), flush=True)

        m.set_working_coordinate_system("Global")
        secs = [n for n in _names(ed) if "_Section" in n]
        ok = (not fails)
        print()
        print("=== 汇总 ===")
        print("  新开 section %d 片；全设计共 %d 片" % (len(made), len(secs)))
        print("  分组失败 %d 组 %s" % (len(fails), fails[:3]))
        print("  判定: %s" % ("PASS" if ok else "FAIL"))
        print("@@JSON@@" + json.dumps(
            {"ok": ok, "n_sec": len(made), "n_all": len(secs),
             "offset": round(off, 5), "how": how,
             "n_group": len(groups), "fails": len(fails)},
            ensure_ascii=False))
        return 0 if ok else 1
    finally:
        disconnect(d)


def cmd_flowct(a):
    """给所有 section 加 Coil Terminal（N=1），按 X 正负归入 WindingSec_A/B。"""
    d, app = open_design(a.project, a.design, port=a.port)
    try:
        ed = app._odesign.SetActiveEditor("3D Modeler")
        sheets = sorted([str(x) for x in ed.GetObjectsInGroup("Sheets")
                         if "_Section" in str(x)])
        print("section 片数: %d" % len(sheets))
        if not sheets:
            print("!! 没有 section 可加端子")
            print("@@JSON@@" + json.dumps({"ok": False, "msg": "没有 section"},
                                          ensure_ascii=False))
            return 1
        _bg_sh = _iron_batch_geom(d, a.project, a.design, sheets,
                                  need_bbox=True, ed=ed)
        pos, neg = [], []
        for n in sheets:
            bb = _bg_sh["bboxes"].get(n)
            if bb:
                (pos if (bb[0] + bb[3]) / 2.0 > 0 else neg).append(n)
        print("X>0: %d -> %s    X<0: %d -> %s"
              % (len(pos), a.wpos, len(neg), a.wneg))

        made = {"pos": [], "neg": []}
        ct_jobs = []
        for tag, items in (("pos", pos), ("neg", neg)):
            for n in items:
                pad = n.replace("_Section1", "")
                ct_jobs.append((tag, n, "CT_" + pad))

        # 批量路径：一次 IronPython RunScript 直调 ob.AssignCoilTerminal
        # （省去 PyAEDT app.assign_coil 逐个刷新 modeler 与 tree node 的 gRPC 开销）
        rem_ct = list(ct_jobs)
        if len(rem_ct) >= 2:
            py_p = os.path.join(_IRON_TMP_DIR, "aedt_gui_flowct.py")
            _script = (
                "# -*- coding: utf-8 -*-\n"
                + _iron_locate_design_snippet(a.project, a.design)
                + "JOBS = %r\nCOND = %r\n"
                "ob = oDes.GetModule('BoundarySetup')\n"
                "for sh, nm in JOBS:\n"
                "    try:\n"
                "        ob.AssignCoilTerminal(['NAME:' + nm, 'Objects:=', [sh],"
                " 'Conductor number:=', str(COND), 'Point out of terminal:=', False])\n"
                "    except Exception:\n"
                "        pass\n"
            ) % ([[n, nm] for _tag, n, nm in rem_ct], a.cond)
            _t0 = time.time()
            try:
                with open(py_p, "w", encoding="utf-8") as fh:
                    fh.write(_script)
                d.odesktop.RunScript(py_p)
            except Exception:
                pass
            try:
                ex_mid = list(app.oboundary.GetExcitations())
                ex_set = set(str(ex_mid[i]) for i in range(0, len(ex_mid) - 1, 2))
            except Exception:
                ex_set = set()
            still = []
            for tag, n, nm in rem_ct:
                if nm in ex_set:
                    made[tag].append(nm)
                    print("  %-28s OK" % nm)
                else:
                    still.append((tag, n, nm))
            n_fast = sum(len(v) for v in made.values())
            if n_fast:
                print("  ⚡ 批量创建 Coil Terminal %d/%d 个 (%.1f s)"
                      % (n_fast, len(rem_ct), time.time() - _t0), flush=True)
            rem_ct = still

        for tag, n, nm in rem_ct:
            try:
                app.assign_coil(assignment=[n], conductors_number=a.cond,
                                name=nm)
            except Exception as e:
                print("  %-28s !! 失败 %s" % (nm, str(e)[:100]), flush=True)
                print("  -> 立即停止（失败会污染会话）")
                print("@@JSON@@" + json.dumps(
                    {"ok": False, "msg": "建端子失败",
                     "n": sum(len(v) for v in made.values())},
                    ensure_ascii=False))
                return 1
            made[tag].append(nm)
            print("  %-28s OK" % nm, flush=True)

        for tag, wname, names in (("X>0", a.wpos, made["pos"]),
                                  ("X<0", a.wneg, made["neg"])):
            if not names:
                continue
            try:
                app.add_winding_coils(assignment=wname, coils=names)
                print("  %-4s -> %-14s 挂 %d 个端子" % (tag, wname, len(names)))
            except Exception as e:
                print("  %-4s -> %-14s !! 挂接失败 %s"
                      % (tag, wname, str(e)[:110]))

        n = sum(len(v) for v in made.values())
        print()
        print("=== 汇总 ===")
        print("  新建 Coil Terminal %d 个（N=%d）" % (n, a.cond))
        print("  X>0 %d 个 -> %s ；X<0 %d 个 -> %s"
              % (len(made["pos"]), a.wpos, len(made["neg"]), a.wneg))
        print("@@JSON@@" + json.dumps(
            {"ok": n == len(sheets), "n": n,
             "n_pos": len(made["pos"]), "n_neg": len(made["neg"]),
             "wpos": a.wpos, "wneg": a.wneg, "cond": a.cond},
            ensure_ascii=False))
        return 0 if n == len(sheets) else 1
    finally:
        disconnect(d)


# ---------------------------------------------------------- 原边激励全流程
def _sel_multi(ed, spec):
    """--objs @sel 取当前选中（可多个）；否则按逗号拆。"""
    if str(spec).strip() != "@sel":
        return [x.strip() for x in str(spec).split(",") if x.strip()]
    out = []
    for s in ed.GetSelections():
        nm = str(s).split(":")[0]
        if nm not in out:
            out.append(nm)
    return out


def cmd_priall(a):
    """两个原边绕组实体 -> split / 顶面 sweep / subtract / separate / 材质 /
    半高 XY section / Coil Terminal / 按 X 归组。"""
    import math
    import re

    d, app = open_design(a.project, a.design, port=a.port)
    try:
        ed = app._odesign.SetActiveEditor("3D Modeler")
        m = app.modeler
        bs = app.oboundary
        cs0 = str(ed.GetActiveCoordinateSystem())

        def names():
            out = []
            for g in ("Solids", "Sheets", "Non Model"):
                try:
                    out += [str(x) for x in ed.GetObjectsInGroup(g)]
                except Exception:
                    pass
            return out

        def bb(n):
            return [float(v) for v in ed.GetObjectBoundingBox(n)]

        def vol(n):
            try:
                return float(ed.GetObjectVolume(n))
            except Exception:
                return -1.0

        def top_polygon(obj, ztop):
            adj = {}
            for p0, p1 in _iron_batch_top_edges(d, a.project, a.design,
                                                obj, ztop, 1e-4, ed=ed):
                p = (round(p0[0], 5), round(p0[1], 5))
                q = (round(p1[0], 5), round(p1[1], 5))
                adj.setdefault(p, []).append(q)
                adj.setdefault(q, []).append(p)
            if len(adj) < 3:
                return []
            unvisited = set(adj.keys())
            loops = []
            while unvisited:
                s = min(unvisited)
                lp = [s]
                unvisited.discard(s)
                prev, cur = None, s
                for _ in range(len(adj) + 2):
                    nx = [x for x in adj[cur] if x != prev]
                    if not nx:
                        break
                    prev, cur = cur, nx[0]
                    if cur == s:
                        break
                    lp.append(cur)
                    unvisited.discard(cur)
                if len(lp) >= 3:
                    loops.append(lp)
            if not loops:
                return []
            return max(loops, key=lambda lp: (
                (max(p[0] for p in lp) - min(p[0] for p in lp))
                * (max(p[1] for p in lp) - min(p[1] for p in lp))))

        def area_of(loop):
            n = len(loop)
            if n < 3:
                return 0.0
            return abs(sum(loop[i][0] * loop[(i + 1) % n][1]
                           - loop[(i + 1) % n][0] * loop[i][1]
                           for i in range(n))) / 2.0

        sel = _sel_multi(ed, a.objs)
        print("目标设计: %s / %s" % (a.project, a.design))
        print("待处理原边实体 %d 个: %s" % (len(sel), sel))
        if len(sel) != 2:
            print("!! 需要在 %s / %s 里正好选中 2 个原边绕组实体（当前 %d 个）"
                  % (a.project, a.design, len(sel)))
            print("   提示：请确认 GUI 第③页顶部的「目标设计」与 AEDT 当前窗口一致")
            print("@@JSON@@" + json.dumps(
                {"ok": False, "msg": "需要选中 2 个实体"}, ensure_ascii=False))
            return 1

        tr = str(ed.GetActiveCoordinateSystemTransform())
        m_tr = re.search(r"Translation\[\s*\d+\s*:\s*([^\]]+)\]", tr)
        if m_tr:
            org = [float(x) for x in
                   re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?",
                              m_tr.group(1))[:3]]
        else:
            org = [0.0, 0.0, 0.0]
        if len(org) != 3:
            org = [0.0, 0.0, 0.0]
        ycut = org[1]
        print("当前激活 CS: %s 原点 (%.4f, %.4f, %.4f)"
              % (cs0, org[0], org[1], org[2]))

        # ---- 体积守卫：选中对象必须都是「绕组级」的大实体 ----
        _vs = sorted(((vol(_o), _o) for _o in sel), reverse=True)
        print("   选中实体体积: " + ", ".join("%s=%.2f" % (n, v)
                                        for v, n in _vs))
        if _vs and _vs[0][0] > 10.0 and _vs[-1][0] < 10.0:
            print("!! 选中的实体里有明显不是绕组的小对象 —— 未做任何修改")
            print("   最大 %.2f，最小 %.2f（%s）；请只选两个原边绕组实体"
                  % (_vs[0][0], _vs[-1][0], _vs[-1][1]))
            print("@@JSON@@" + json.dumps(
                {"ok": False, "msg": "选中对象不是两个绕组实体"},
                ensure_ascii=False))
            return 1

        # ---- 顶面外轮廓 90° 角点 & 8 个原边过孔缺口自动定位 ----
        _poly_cache = {}

        def _get_poly(o, ztop):
            if o not in _poly_cache:
                _poly_cache[o] = top_polygon(o, ztop)
            return _poly_cache[o]

        def corners90(o, ztop, ang_lo=85.0, ang_hi=95.0):
            lp = _get_poly(o, ztop)
            n = len(lp)
            out = []
            for i in range(n):
                p0, p1, p2 = lp[i - 1], lp[i], lp[(i + 1) % n]
                v1 = (p1[0] - p0[0], p1[1] - p0[1])
                v2 = (p2[0] - p1[0], p2[1] - p1[1])
                l1 = math.hypot(*v1)
                l2 = math.hypot(*v2)
                if l1 < 1e-9 or l2 < 1e-9:
                    continue
                _c = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1])
                                   / (l1 * l2)))
                t = math.degrees(math.acos(_c))
                if ang_lo <= t <= ang_hi:
                    out.append((p1[0], p1[1], t))
            return out

        def _find_pri_via_notch():
            """自动找 SWA/SWB 原边 8 个过孔所在的缺口位置。"""
            pfxs = sorted(set(s.split("_")[0] for s in sel if "_" in s))
            if not pfxs:
                pfxs = ["SWA", "SWB"]
            sel_bbs = [bb(o) for o in sel]
            sy_lo = min(b[1] for b in sel_bbs)
            sy_hi = max(b[4] for b in sel_bbs)
            cu_all = _copper(ed)
            vias = []
            for n in cu_all:
                matched_p = None
                for p in pfxs:
                    if n.startswith(p + "_via"):
                        matched_p = p
                        break
                if not matched_p:
                    continue
                vb = bb(n)
                yc = (vb[1] + vb[4]) / 2.0
                if not (sy_lo < yc < sy_hi):
                    continue
                vias.append({
                    "name": n, "pfx": matched_p, "bb": vb,
                    "xc": (vb[0] + vb[3]) / 2.0, "yc": yc,
                    "dz": vb[5] - vb[2],
                })
            if not vias:
                return None
            # 按 Y 聚簇（容差 0.5mm）
            clusters = []
            for v in sorted(vias, key=lambda x: -x["yc"]):
                placed = False
                for cl in clusters:
                    if abs(v["yc"] - cl[0]["yc"]) < 0.5:
                        cl.append(v)
                        placed = True
                        break
                if not placed:
                    clusters.append([v])
            # 优先选：包含两侧前缀、数量=8（最接近8）、高度最高、最靠近 +Y 端
            def _cl_key(cl):
                n_pfx = len(set(v["pfx"] for v in cl))
                is8 = 1 if len(cl) == 8 else 0
                avg_dz = sum(v["dz"] for v in cl) / len(cl)
                avg_y = sum(v["yc"] for v in cl) / len(cl)
                return (n_pfx >= min(2, len(pfxs)), is8, round(avg_dz, 2), avg_y)
            best = max(clusters, key=_cl_key)
            return {
                "vias": best,
                "n": len(best),
                "vx_min": min(v["bb"][0] for v in best),
                "vx_max": max(v["bb"][3] for v in best),
                "vy_min": min(v["bb"][1] for v in best),
                "vy_max": max(v["bb"][4] for v in best),
                "y_mean": sum(v["yc"] for v in best) / len(best),
            }

        csx, csy = org[0], org[1]
        ycuts = {}
        cut_pts = {}
        _bad = []
        notch_info = _find_pri_via_notch()
        yref = None
        ref_pt = None

        if notch_info:
            print("自动定位原边过孔组: %d 个过孔（%s），y=%.4f (ymax=%.4f), X=[%.3f, %.3f]"
                  % (notch_info["n"],
                     ",".join(sorted(v["name"] for v in notch_info["vias"])),
                     notch_info["y_mean"], notch_info["vy_max"],
                     notch_info["vx_min"], notch_info["vx_max"]))
            _nc = []
            for _o in sel:
                _b = bb(_o)
                for _cx, _cy, _t in corners90(_o, _b[5]):
                    if (notch_info["vy_max"] + 0.05 < _cy < _b[4] - 0.1
                            and _cy < notch_info["vy_max"] + 3.0
                            and notch_info["vx_min"] - 2.5 <= _cx <= notch_info["vx_max"] + 2.5):
                        _nc.append((_cy - notch_info["vy_max"], _cx, _cy, _b[5], _o, _t))
            _nc.sort()
            if _nc:
                yref = _nc[0][2]
                ref_pt = (_nc[0][1], _nc[0][2], _nc[0][3])
                print("缺口上沿角点: %s 的 (%.4f, %.4f) [%.2f°]，距过孔顶边 +%.4f mm -> 基准切面 y=%.4f"
                      % (_nc[0][4], _nc[0][1], _nc[0][2], _nc[0][5], _nc[0][0], yref))
                print("   缺口候选角点: " + ", ".join(
                    "%s(%.3f,%.3f,%.1f°)" % (c[4], c[1], c[2], c[5])
                    for c in _nc[:6]))
            else:
                # 兜底：过孔上方找近水平缺口边端点
                _hc = []
                for _o in sel:
                    _b = bb(_o)
                    lp = _get_poly(_o, _b[5])
                    for i in range(len(lp)):
                        p1, p2 = lp[i], lp[(i + 1) % len(lp)]
                        dx_, dy_ = abs(p2[0] - p1[0]), abs(p2[1] - p1[1])
                        if dx_ > 0.5 and dy_ < 0.15 * dx_:
                            ym = max(p1[1], p2[1])
                            if notch_info["vy_max"] + 0.05 < ym < min(notch_info["vy_max"] + 3.0, _b[4] - 0.1):
                                xp = p1[0] if p1[1] >= p2[1] else p2[0]
                                _hc.append((ym - notch_info["vy_max"], xp, ym, _b[5], _o))
                _hc.sort()
                if _hc:
                    yref = _hc[0][2]
                    ref_pt = (_hc[0][1], _hc[0][2], _hc[0][3])
                    print("缺口水平边兜底: %s 的 (%.4f, %.4f) -> 基准切面 y=%.4f"
                          % (_hc[0][4], _hc[0][1], _hc[0][2], yref))

        if yref is None:
            print("  提示: 未从过孔缺口找到角点，退回使用离当前激活 CS 最近的 90° 角点")
            _allc = []
            for _o in sel:
                _b = bb(_o)
                for _cx, _cy, _t in corners90(_o, _b[5]):
                    _allc.append((math.hypot(_cx - csx, _cy - csy),
                                  _cx, _cy, _b[5], _o))
            _allc.sort()
            if not _allc:
                print("!! 所有实体顶面都找不到 90° 角点 —— 未做任何修改")
                print("@@JSON@@" + json.dumps(
                    {"ok": False, "msg": "找不到 90 度角点"},
                    ensure_ascii=False))
                return 1
            yref = _allc[0][2]
            ref_pt = (_allc[0][1], _allc[0][2], _allc[0][3])
            print("参考角点: %s 的 (%.4f, %.4f)，距 CS %.4f -> 基准切面 y=%.4f"
                  % (_allc[0][4], _allc[0][1], _allc[0][2], _allc[0][0],
                     yref))
            print("   候选角点前 5: " + ", ".join(
                "%s(%.3f,%.3f)d=%.3f" % (c[4], c[1], c[2], c[0])
                for c in _allc[:5]))

        # 2) 每个实体：基准 y 严格落在内部就用它，否则退回该实体自己的最近角点
        for _o in sel:
            _b = bb(_o)
            _use, _why = yref, "过孔缺口基准" if notch_info else "CS 基准"
            _pt = (ref_pt[0], _use, _b[5])
            if not (_b[1] + 0.05 < yref < _b[4] - 0.05):
                _cs = corners90(_o, _b[5])
                if not _cs:
                    _bad.append((_o, _b, "找不到 90° 角点", 0.0))
                    continue
                _bt = min(_cs, key=lambda c: (c[0] - ref_pt[0]) ** 2
                          + (c[1] - ref_pt[1]) ** 2)
                _use, _why = _bt[1], "各自角点（基准不适用）"
                _pt = (_bt[0], _bt[1], _b[5])
            else:
                # 优先取本实体上同 y 处的缺口角点 X 坐标，让临时 CS 直观落在本实体缺口上
                _same_y = [c for c in corners90(_o, _b[5]) if abs(c[1] - _use) < 0.02]
                if _same_y:
                    _pt = (_same_y[0][0], _use, _b[5])
            ycuts[_o] = _use
            cut_pts[_o] = _pt
            _tab = _b[4] - _use
            print("  %-10s 切面 y=%.4f  远端余量 %.4f   [%s]"
                  % (_o, _use, _tab, _why))
            if not (_b[1] < _use < _b[4]):
                _bad.append((_o, _b, "切面不在实体 y 范围内", _tab))
            elif _tab < 1e-3:
                _bad.append((_o, _b, "切面就在上边界，切不出东西", _tab))
        bad = [(b[0], b[1]) for b in _bad]
        if bad:
            print("!! 切面预检失败 —— 未做任何修改")
            print("   激活 CS %s 在 y = %.8f" % (cs0, ycut))
            for _o, _b, _why, _tab in _bad:
                print("   实体 %s: %s（y %.6f..%.6f，余量 %+.6f）"
                      % (_o, _why, _b[1], _b[4], _tab))
            print("   建议：把 CS 挪到某个 90° 角点上，或该角点在实体内部"
                  "（不要压在上边界）")
            print("@@JSON@@" + json.dumps(
                {"ok": False, "msg": "切面不在实体内部，请挪坐标系"},
                ensure_ascii=False))
            return 1
        if a.dry_run:
            print("")
            print("=== dry-run：以上是各实体的切面，未做任何修改 ===")
            for _o in sel:
                print("  %-10s 切面 y=%.4f  远端余量 %.4f"
                      % (_o, ycuts[_o], bb(_o)[4] - ycuts[_o]))
            print("@@JSON@@" + json.dumps(
                {"ok": True, "dry_run": True,
                 "ycuts": {k: round(v, 5) for k, v in ycuts.items()}},
                ensure_ascii=False))
            return 0

        tools, details = [], []
        for idx, src in enumerate(sel, 1):
            print()
            print("====== [%d/2] %s ======" % (idx, src), flush=True)
            if src not in names():
                print("!! %s 不存在" % src)
                print("@@JSON@@" + json.dumps(
                    {"ok": False, "msg": "%s 不存在" % src},
                    ensure_ascii=False))
                return 1
            v0 = vol(src)
            print("  切前 vol=%.4f" % v0)

            # 1) split —— 幂等：已切过就复用远端片
            yc = ycuts[src]
            _sb = bb(src)
            _pre = None
            if abs(_sb[4] - yc) < 1e-3:
                for _n in names():
                    if _n == src:
                        continue
                    _nb = bb(_n)
                    if (abs(_nb[1] - yc) < 1e-3 and vol(_n) > 1e-9
                            and (_nb[5] - _nb[2]) > 1e-6
                            and abs(_nb[2] - _sb[2]) < 1e-6
                            and abs(_nb[5] - _sb[5]) < 1e-6):
                        _pre = _n
                        break
            _pre_dropped = []
            if _pre:
                print("  已切过（%s 的 y_max 就是切面 %.4f），复用远端片 %s"
                      % (src, yc, _pre))
                pieces = [src, _pre]
            else:
                # 唯一名：避免与上次运行遗留的 CS_PRI_CUT_0x 重名
                _cn = "CS_PRI_CUT_%s_%02d" % (time.strftime("%H%M%S"), idx)
                _cok = True
                _cpx, _cpy, _cpz = cut_pts.get(src, (0.0, yc, 0.0))
                try:
                    m.create_coordinate_system(origin=[_cpx, _cpy, _cpz],
                                              reference_cs="Global",
                                              name=_cn)
                except Exception as e:
                    print("!! 建临时 CS 失败（%s）：%s"
                          % (_cn, str(e)[:110]))
                    _cok = False
                if not _cok:
                    print("   可能设计里已有失效的同名坐标系或坐标系过多；先在 AEDT 里删掉旧的 CS_PRI_CUT_* 再试")
                    print("@@JSON@@" + json.dumps(
                        {"ok": False, "msg": "建临时坐标系失败"},
                        ensure_ascii=False))
                    return 1
                try:
                    m.set_working_coordinate_system(_cn)
                except Exception as e:
                    print("!! 切到临时 CS 失败（%s）：%s"
                          % (_cn, str(e)[:110]))
                    print("@@JSON@@" + json.dumps(
                        {"ok": False, "msg": "切临时坐标系失败"},
                        ensure_ascii=False))
                    return 1
                print("  切面 y=%.4f（用临时 CS %s @ (%.4f, %.4f, %.4f)）"
                      % (yc, _cn, _cpx, _cpy, _cpz))
                _before = set(names())
                ed.Split(["NAME:Selections", "Selections:=", src,
                          "NewPartsModelFlag:=", "Model"],
                         ["NAME:SplitToParameters",
                          "SplitPlane:=", a.plane,
                          "WhichSide:=", "Both",
                          "ToolType:=", "PlaneTool",
                          "ToolEntityID:=", -1,
                          "SplitCrossingObjectsOnly:=", False,
                          "DeleteInvalidObjects:=", False])
                m.set_working_coordinate_system(cs0)
                _pre_dropped = []
                # 只认「本次新产生」+ 保留原名的源实体；不按名字前缀匹配
                _cand = [n for n in names() if n not in _before]
                if src in names():
                    _cand.append(src)
                _cand = sorted(set(_cand))
                pieces = []
                for _n in _cand:
                    _nb = bb(_n)
                    if vol(_n) <= 1e-9 or (_nb[5] - _nb[2]) <= 1e-6:
                        _pre_dropped.append(_n)
                        continue
                    pieces.append(_n)
            tot = sum(vol(p) for p in pieces)
            print("  split -> %s  合计 %.4f（原 %.4f）" % (pieces, tot, v0))
            if _pre_dropped:
                print("  [忽略] 非实体片（0 体积 / 0 厚度，多为历史遗留）: %s"
                      % _pre_dropped)
            if len(pieces) < 2 or abs(tot - v0) > max(1e-3, v0 * 1e-4):
                print("!! split 异常：得到 %d 片，体积合计 %.4f（原 %.4f）"
                      % (len(pieces), tot, v0))
                _bb2 = bb(src)
                print("   %s y %.6f..%.6f，切面 y=%.6f，余量 %+.6f"
                      % (src, _bb2[1], _bb2[4], yc, _bb2[4] - yc))
                print("@@JSON@@" + json.dumps(
                    {"ok": False, "msg": "%s split 体积不守恒" % src},
                    ensure_ascii=False))
                return 1

            # 2) 远端片
            far = [p for p in pieces if bb(p)[1] >= yc - 1e-3]
            if not far:
                print("!! 没找到切面远端片")
                return 1
            far.sort(key=lambda p: vol(p))
            piece = far[0]
            bp = bb(piece)
            print("  远端片 %s vol=%.4f  z %.4f..%.4f"
                  % (piece, vol(piece), bp[2], bp[5]))

            # 3) 顶面轮廓
            loop = top_polygon(piece, bp[5])
            area = area_of(loop)
            _th = bp[5] - bp[2]
            print("  顶面 %d 点  面积 %.4f（体积/厚 %s）"
                  % (len(loop), area,
                     ("%.4f" % (vol(piece) / _th)) if _th > 1e-9
                     else "厚度为 0，跳过比对"))
            if area <= 0:
                print("!! 顶面轮廓无效")
                return 1

            # 4) 上方实体 + 高度（批量取全部实体包围盒，省去 800+ 次逐对象 gRPC）
            _all_n = [n for n in names() if n not in pieces]
            _bg_up = _iron_batch_geom(d, a.project, a.design, _all_n,
                                      need_bbox=True, ed=ed)
            cand = []
            for n in _all_n:
                nb = _bg_up["bboxes"].get(n)
                if not nb or nb[2] < bp[5] - 1e-6:
                    continue
                if min(nb[3], bp[3]) - max(nb[0], bp[0]) > 1e-3 and \
                        min(nb[4], bp[4]) - max(nb[1], bp[1]) > 1e-3:
                    cand.append((nb[2], n))
            cand.sort()
            if not cand:
                print("!! 找不到上方实体")
                return 1
            z0a, above = cand[0]
            ta = bb(above)[5] - bb(above)[2]
            h = (z0a - bp[5]) + ta
            print("  上方 %s  z %.4f..%.4f  -> sweep 高度 %.4f"
                  % (above, z0a, z0a + ta, h))

            # 5) 建面 + sweep
            nb0 = set(names())
            m.set_working_coordinate_system("Global")
            sh = m.create_polyline(points=[[p[0], p[1], bp[5]] for p in loop],
                                   cover_surface=True, close_surface=True,
                                   name="PRI_FACE_%s" % piece)
            m.sweep_along_vector(assignment=sh, sweep_vector=[0, 0, h])
            m.set_working_coordinate_system(cs0)
            made = sorted(set(names()) - nb0)
            if len(made) != 1:
                print("!! 建面/sweep 异常: %s" % made)
                return 1
            tool = made[0]
            bt = bb(tool)
            vt = vol(tool)
            print("  %s  z %.4f..%.4f  vol=%.4f（期望 %.4f）"
                  % (tool, bt[2], bt[5], vt, area * h))
            if abs(bt[2] - bp[5]) > 1e-3 or abs(bt[5] - (bp[5] + h)) > 1e-3:
                print("!! 柱体位置不符")
                return 1

            # 6) subtract（保留 tool）
            va0 = vol(above)
            oz = max(0.0, min(bt[5], bb(above)[5]) - max(bt[2], bb(above)[2]))
            exp = vt * oz / (bt[5] - bt[2]) if (bt[5] - bt[2]) else 0.0
            ed.Subtract(["NAME:Selections", "Blank Parts:=", above,
                         "Tool Parts:=", tool],
                        ["NAME:SubtractParameters", "KeepOriginals:=", True])
            red = va0 - vol(above)
            print("  subtract %s: %.4f -> %.4f（减 %.4f，满覆盖 %.4f）"
                  % (above, va0, vol(above), red, exp))
            if not (1e-6 < red <= exp + 1e-6):
                print("!! subtract 减量异常")
                return 1

            # 7) separate + 删非最大块
            ed.SeparateBody(["NAME:Selections", "Selections:=", above,
                             "NewPartsModelFlag:=", "Model"],
                            ["CreateGroupsForNewObjects:=", False])
            pcs = sorted([n for n in names()
                          if n == above or n.startswith(above + "_")])
            info = sorted([(vol(n), n) for n in pcs], key=lambda x: -x[0])
            keep = info[0][1]
            if len(info) > 1:
                kill = [n for v_, n in info[1:]]
                ed.Delete(["NAME:Selections", "Selections:=", ",".join(kill)])
                print("  分体 %d 块 -> 保留 %s，删 %s"
                      % (len(info), keep, kill))
            else:
                print("  分体 1 块，无需删除（%s）" % keep)

            # 8) 材质（直调 ChangeProperty 避免 PyAEDT m[tool] 触发模型全表刷新）
            try:
                m.oeditor.ChangeProperty(_mat_args([tool], "copper"))
                print("  材质 -> copper OK")
            except Exception:
                try:
                    m[tool].material_name = "copper"
                    print("  材质 -> copper OK")
                except Exception as e:
                    print("  !! 材质失败 %s" % str(e)[:100])

            tools.append(tool)
            details.append({"src": src, "pieces": pieces, "piece": piece,
                            "tool": tool, "area": round(area, 4),
                            "h": round(h, 4), "above": keep,
                            "red": round(red, 4)})

        # ---------------- 半高 section + 端子 + 归组 ----------------
        print()
        print("====== 半高 section + Coil Terminal ======")
        zlo = max(bb(t)[2] for t in tools)
        zhi = min(bb(t)[5] for t in tools)
        zmid = (zlo + zhi) / 2.0
        print("  公共 z %.4f..%.4f -> 半高 %.5f" % (zlo, zhi, zmid))
        before = set(names())
        cname = "CS_PRI_SEC_%s" % time.strftime("%H%M%S")
        try:
            m.create_coordinate_system(origin=[0, 0, zmid],
                                       reference_cs="Global",
                                       name=cname)
        except Exception as e:
            print("!! 建半高截面 CS 失败（%s）：%s" % (cname, str(e)[:110]))
            print("@@JSON@@" + json.dumps(
                {"ok": False, "msg": "建半高截面坐标系失败"},
                ensure_ascii=False))
            return 1
        m.set_working_coordinate_system(cname)
        m.section(tools, a.sect_plane)
        m.set_working_coordinate_system(cs0)
        sheets = sorted(set(names()) - before)
        print("  section %d 片: %s" % (len(sheets), sheets))
        if len(sheets) != len(tools):
            print("!! section 数量不符")
            return 1
        for s in sheets:
            bq = bb(s)
            cy = (bq[2] + bq[5]) / 2.0
            print("   %-34s z=%.5f（期望 %.5f）" % (s, cy, zmid))
            if abs(cy - zmid) > 0.01:
                print("!! section 位置不符")
                return 1

        made_ct = []
        for s in sheets:
            nm = "CT_" + s.replace("_Section1", "")
            try:
                app.assign_coil(assignment=[s], conductors_number=a.cond,
                                name=nm)
            except Exception as e:
                print("  %-30s !! 失败 %s" % (nm, str(e)[:110]))
                print("  -> 立即停止（失败会污染会话）")
                print("@@JSON@@" + json.dumps(
                    {"ok": False, "msg": "建端子失败"}, ensure_ascii=False))
                return 1
            made_ct.append((nm, s))
            print("  %-30s OK" % nm)

        cx_list = []
        for nm, s in made_ct:
            bq = bb(s)
            cx_list.append(((bq[0] + bq[3]) / 2.0, nm))
        cx_list.sort(key=lambda t: -t[0])
        print("  按 X 排序: %s" % [(n, round(c, 3)) for c, n in cx_list])
        big = cx_list[0][1]
        rest = [n for c, n in cx_list[1:]]
        try:
            app.add_winding_coils(assignment=a.wpos, coils=[big])
            print("  X 大 %s -> %s" % (big, a.wpos))
        except Exception as e:
            print("  !! 挂 %s 失败 %s" % (a.wpos, str(e)[:100]))
        if rest:
            try:
                app.add_winding_coils(assignment=a.wneg, coils=rest)
                print("  X 小 %s -> %s" % (rest, a.wneg))
            except Exception as e:
                print("  !! 挂 %s 失败 %s" % (a.wneg, str(e)[:100]))

        # ---------------- 校验 ----------------
        ex = None
        for _ in range(5):
            try:
                ex = [str(x) for x in bs.GetExcitations()]
                break
            except Exception:
                time.sleep(2)
        ct = []
        if ex:
            ct = [ex[i] for i in range(0, len(ex), 2)
                  if ex[i].startswith("CT_")]
        okc = all(nm in ct for nm, _ in made_ct)
        print()
        print("=== 汇总 ===")
        for d_ in details:
            print("  %s: 远端 %s(%.4f) 柱 %s(%.4f) 上方 %s(减 %.4f)"
                  % (d_["src"], d_["piece"], vol(d_["piece"]), d_["tool"],
                     vol(d_["tool"]), d_["above"], d_["red"]))
        print("  端子: %s" % [nm for nm, _ in made_ct])
        print("  归组: 大->%s  小->%s" % (a.wpos, a.wneg))
        print("  激励条目: %d（CT_* %d）" % (len(ex or []), len(ct)))
        print("  判定: %s" % ("PASS" if okc else "FAIL"))
        print("  （未保存 —— 需要保存可在 AEDT 里 Ctrl+S）")
        print("@@JSON@@" + json.dumps(
            {"ok": okc, "n_tool": len(tools), "tools": tools,
             "terminals": [nm for nm, _ in made_ct],
             "wpos": a.wpos, "wneg": a.wneg, "cond": a.cond,
             "sect_z": round(zmid, 5), "n_ct_total": len(ct),
             "detail": details}, ensure_ascii=False))
        return 0 if okc else 1
    finally:
        disconnect(d)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=GRPC_PORT)
    sub = ap.add_subparsers(dest="cmd", required=True)

    # --port 放在子命令前后都行：子命令里用 SUPPRESS 默认，
    # 没显式给就不覆盖顶层解析出来的值（否则默认值会把顶层值冲掉）
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS,
                        help="gRPC 端口，放在子命令前后都可以")

    sub.add_parser("scan", parents=[common]).set_defaults(fn=cmd_scan)
    p = sub.add_parser("mkwindings", parents=[common])
    p.add_argument("--specs", default="", help="名字:Type:值:并联数;…")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_mkwindings)
    p = sub.add_parser("delwindings", parents=[common])
    p.add_argument("--names", default="", help="逗号分隔")
    p.add_argument("--terminals", default="", help="连带删除的 Coil Terminal")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_delwindings)
    sub.add_parser("mats", parents=[common]).set_defaults(fn=cmd_mats)
    sub.add_parser("projlist", parents=[common]).set_defaults(
        fn=cmd_projlist)
    p = sub.add_parser("matflow", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--save", action="store_true")
    p.set_defaults(fn=cmd_matflow)

    p = sub.add_parser("flowcopy", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--suffix", default="")
    p.add_argument("--save", action="store_true")
    p.set_defaults(fn=cmd_flowcopy)

    p = sub.add_parser("flowclean", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--keep", required=True)
    p.set_defaults(fn=cmd_flowclean)

    p = sub.add_parser("flowxfer", parents=[common])
    p.add_argument("--src-project", dest="src_project", required=True)
    p.add_argument("--src-design", dest="src_design", required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.set_defaults(fn=cmd_flowxfer)

    p = sub.add_parser("flowrot", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--keep", default="")
    p.add_argument("--angle", default="-90deg")
    p.set_defaults(fn=cmd_flowrot)

    p = sub.add_parser("flowalign", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--keep", required=True)
    p.add_argument("--via", required=True)
    p.set_defaults(fn=cmd_flowalign)

    p = sub.add_parser("flowcorealign", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--keep", default="auto",
                   help="第 1 组定位孔对象名；auto=自动识别重合孔对，@sel=取 AEDT 当前选中")
    p.add_argument("--core-mat", dest="core_mat", default="",
                   help="磁芯材料名（留空则自动识别非铜/非空气磁芯）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="仅计算并打印各组偏移量，不实际移动几何")
    p.set_defaults(fn=cmd_flowcorealign)

    p = sub.add_parser("flowsgnd", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--prefix", default="SGND")
    p.set_defaults(fn=cmd_flowsgnd)

    p = sub.add_parser("flowfind", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--tol", type=float, default=5.0)
    p.set_defaults(fn=cmd_flowfind)

    p = sub.add_parser("flowsection", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--ref", required=True)
    p.add_argument("--tol", type=float, default=5.0)
    p.add_argument("--offset", default="auto",
                   help="切割偏移(mm)，auto=自动找 135 度倒角")
    p.set_defaults(fn=cmd_flowsection)

    p = sub.add_parser("flowct", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--cond", type=int, default=1)
    p.add_argument("--wpos", default="WindingSec_A")
    p.add_argument("--wneg", default="WindingSec_B")
    p.set_defaults(fn=cmd_flowct)

    p = sub.add_parser("priall", parents=[common])
    p.add_argument("--project", required=True)
    p.add_argument("--design", required=True)
    p.add_argument("--objs", default="@sel")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="只报告各实体的角点与切面，不改几何")
    p.add_argument("--plane", default="ZX")
    p.add_argument("--sect-plane", dest="sect_plane", default="XY")
    p.add_argument("--cond", type=int, default=1)
    p.add_argument("--wpos", default="WindingPri_A")
    p.add_argument("--wneg", default="WindingPri_B")
    p.set_defaults(fn=cmd_priall)

    p = sub.add_parser("ohmic", parents=[common])
    p.add_argument("--objects", required=True)
    p.add_argument("--prefix", default="OhmicLoss_")
    p.add_argument("--batch", type=int, default=0,
                   help="每批对象数；0 = 一次跑完（默认，省 RunScript 开销）")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_ohmic)

    p = sub.add_parser("dropvars", parents=[common])
    p.add_argument("--names", required=True, help="逗号分隔的变量名")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_dropvars)

    p = sub.add_parser("delsheets", parents=[common])
    p.add_argument("--objects", required=True, help="逗号分隔的片体名")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_delsheets)

    p = sub.add_parser("delreports", parents=[common])
    p.add_argument("--names", required=True, help="逗号分隔的报表名")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_delreports)

    p = sub.add_parser("delfplots", parents=[common])
    p.add_argument("--names", required=True, help="逗号分隔的场图名")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_delfplots)

    p = sub.add_parser("oldprefix", parents=[common])
    p.add_argument("--objects", required=True, help="逗号分隔的片体名")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_oldprefix)

    p = sub.add_parser("jplot", parents=[common])
    p.add_argument("--objects", required=True, help="逗号分隔的实体名")
    p.add_argument("--types", default="Mag,Vector",
                   help="J 类型，逗号分隔，可选 Mag / Vector")
    p.add_argument("--phase", default="90deg", help="相位，默认 90deg")
    p.add_argument("--surface-only", action="store_true",
                   help="建纯表面场图（create_fieldplot_surface，引用体"
                        "全部外表面面片；不勾则建体场图）")
    p.add_argument("--scale-min", dest="scale_min", default="0",
                   help="色标下限（仅传 --scale-max 时生效，默认 0）")
    p.add_argument("--scale-max", dest="scale_max", default="",
                   help="色标上限（如 1e8，单位 A/m²；留空=Auto）")
    p.add_argument("--scale-levels", dest="scale_levels", type=int, default=10,
                   help="色标色阶数（默认 10）")
    p.add_argument("--view-preset", dest="view_preset", default="",
                   help="建图后自动调整视图预设（如 top_zm90 / top；留空不调整）")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_jplot)

    p = sub.add_parser("vieworient", parents=[common])
    p.add_argument("--preset", default="top_zm90", choices=["top_zm90", "top"],
                   help="视图预设：top_zm90=Top后绕Z转-90°(默认)，top=标准Top")
    p.add_argument("--no-fit", dest="no_fit", action="store_true",
                   help="切换视角后不自动 FitAll")
    p.set_defaults(fn=cmd_vieworient)

    p = sub.add_parser("fplotscale", parents=[common])
    p.add_argument("--names", required=True, help="逗号分隔或 @file 场图名")
    p.add_argument("--mode", default="limits", choices=["limits", "auto"],
                   help="limits=指定上下限，auto=恢复自动量程")
    p.add_argument("--min", default="0", help="色标下限（默认 0）")
    p.add_argument("--max", default="1e8", help="色标上限（默认 1e8）")
    p.add_argument("--levels", type=int, default=10, help="色标色阶数（默认 10）")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_fplotscale)

    p = sub.add_parser("temp", parents=[common])
    p.add_argument("--objects", required=True, help="逗号分隔的实体名")
    p.add_argument("--temp", default="",
                   help="温度：摄氏度数字或带单位（如 22 或 105cel）；"
                        "--read-only 时可省")
    p.add_argument("--read-only", action="store_true",
                   help="只读取当前温度，不赋值、不保存")
    p.add_argument("--dep", type=int, default=1,
                   help="IncludeTemperatureDependence 1/0，默认 1")
    p.add_argument("--feedback", type=int, default=0,
                   help="EnableFeedback 1/0，默认 0")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_temperature)

    p = sub.add_parser("barloss-all", parents=[common])
    p.add_argument("--phase", default="0deg",
                   help="钉住的相位值（加 --all-phase 时无效）")
    p.add_argument("--all-phase", dest="all_phase", action="store_true",
                   help="恢复旧行为 Phase=All 逐点积分（慢 N 倍）")
    p.add_argument("--setup", default="",
                   help="总览页所选 setup 名（默认自动解析）")
    p.add_argument("--project", default="",
                   help="校验/定位用：期望的工程名（重名工程自动消歧）")
    p.add_argument("--design", default="",
                   help="校验/定位用：期望的设计名")
    p.add_argument("--no-save", action="store_true")
    p.set_defaults(fn=cmd_barloss_all)

    p = sub.add_parser("irms", parents=[common])
    p.add_argument("--items", required=True,
                   help="逗号分隔的 label:sheet:ScalarX|Y|Z")
    p.add_argument("--project", default="", help="校验用：期望的工程名")
    p.add_argument("--design", default="", help="校验用：期望的设计名")
    p.add_argument("--setup", default="",
                   help="总览页所选 setup 名（默认 nominal_adaptive）")
    p.add_argument("--var", action="append", default=[],
                   help="总览页所选求解点，可重复：参数=值（如 Freq=650kHz）")
    p.set_defaults(fn=cmd_irms)

    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    main()