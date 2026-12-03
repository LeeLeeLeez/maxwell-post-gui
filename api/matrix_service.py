"""Matrix 等效纯本地计算服务（复用 indcalc_core.py，不触碰 AEDT）。"""

from __future__ import annotations

import csv
import glob
import math
import os
import re
import sys
import time
from typing import Any

from .store import APP_DIR, RES_DIR, STATE

for _p in (APP_DIR, RES_DIR):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import numpy as np
    import indcalc_core as _icc
except Exception:
    np = None  # type: ignore
    _icc = None

MX_DEMO_MATRIX = (
    "LWindingA_1, 1.412u, 1.181u, 1.101u, 1.052u, 1.020u, 0.995u\n"
    "LWindingA_2, 1.181u, 1.459u, 1.133u, 1.074u, 1.041u, 1.015u\n"
    "LWindingA_3, 1.101u, 1.133u, 1.466u, 1.122u, 1.088u, 1.062u\n"
    "LWindingA_4, 1.052u, 1.074u, 1.122u, 1.497u, 1.055u, 1.031u\n"
    "LWindingA_5, 1.020u, 1.041u, 1.088u, 1.055u, 1.503u, 1.118u\n"
    "LWindingA_6, 0.995u, 1.015u, 1.062u, 1.031u, 1.118u, 1.488u"
)

MX_DEMO_PORTS = (
    "# P_Pri = (A1串A2) ∥ A3\n"
    "@P_Pri 串联\n"
    "S: LWindingA_1, LWindingA_2 | LWindingA_3\n"
    "@P_Sec1 串联\n"
    "LWindingA_4\n"
    "@P_Sec2 串联\n"
    "S: LWindingA_5, LWindingA_6\n"
)


def available() -> bool:
    return _icc is not None and np is not None


def _r_scale(unit: str) -> float:
    return dict(_icc.R_UNITS).get(unit, 1.0) if _icc else 1.0


def _l_scale(unit: str) -> float:
    return dict(_icc.L_UNITS).get(unit, 1e-6) if _icc else 1e-6


def parse_port_blocks(text: str) -> list[dict[str, Any]]:
    if not available():
        raise RuntimeError("indcalc_core / numpy 不可用")
    ports: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("@"):
            toks = line[1:].split()
            if not toks:
                raise ValueError(f"第 {lineno} 行: @ 后缺少端口名")
            chain = "series"
            if len(toks) > 1 and toks[1].lower() in ("并联", "parallel", "p"):
                chain = "parallel"
            cur = {"name": toks[0], "chain_mode": chain, "segments": []}
            ports.append(cur)
            continue
        if cur is None:
            raise ValueError(f"第 {lineno} 行: 端口定义必须以 '@端口名' 行开头")
        brs = []
        for part in line.split("|"):
            part = part.strip()
            if not part:
                continue
            mode, layers = _icc.parse_segment_line(part, "series")
            if mode == "parallel":
                brs.extend([[[nm, int(sg)]] for (nm, sg) in layers])
            else:
                brs.append([[nm, int(sg)] for (nm, sg) in layers])
        if not brs:
            raise ValueError(f"第 {lineno} 行: 段内没有层")
        cur["segments"].append({"branches": brs})
    if not ports:
        raise ValueError("端口定义为空")
    for p in ports:
        if not p["segments"]:
            raise ValueError(f"端口 {p['name']} 没有任何段")
    return ports


def ports_to_text(ports: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for p in ports:
        cm = "并联" if p.get("chain_mode") == "parallel" else "串联"
        lines.append(f"@{p['name']} {cm}")
        for seg in p.get("segments") or []:
            parts = []
            for br in seg.get("branches") or []:
                toks = [f"-{nm}" if sg < 0 else str(nm) for nm, sg in br]
                parts.append(", ".join(toks))
            lines.append("S: " + " | ".join(parts))
    return "\n".join(lines) + "\n"


def _normalize_ports_for_core(ports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for p in ports:
        segs = []
        for s in p.get("segments") or []:
            brs = []
            for b in s.get("branches") or []:
                brs.append([(str(nm), int(sg)) for nm, sg in b])
            segs.append({"branches": brs})
        out.append(
            {
                "name": str(p["name"]),
                "chain_mode": str(p.get("chain_mode") or "series"),
                "segments": segs,
            }
        )
    return out


def parse_matrix_text(text: str, r_unit: str = "Ω", l_unit: str = "µH") -> dict[str, Any]:
    if not available():
        raise RuntimeError("indcalc_core / numpy 不可用")
    names, R, L = _icc.parse_matrix_rl(text, r_unit=_r_scale(r_unit), l_unit=_l_scale(l_unit))
    return {
        "ok": True,
        "names": list(names),
        "n": len(names),
        "has_r": R is not None,
        "kind": "R+L 双值" if R is not None else "纯电感",
    }


def compute(
    matrix_text: str,
    ports: list[dict[str, Any]],
    r_unit_in: str = "Ω",
    l_unit_in: str = "µH",
    r_unit_out: str = "mΩ",
    l_unit_out: str = "µH",
    keep_unused_open: bool = True,
    t_prim: str = "",
    t_sec: str = "",
) -> dict[str, Any]:
    if not available():
        raise RuntimeError("indcalc_core / numpy 不可用")
    names, R, L = _icc.parse_matrix_rl(
        matrix_text, r_unit=_r_scale(r_unit_in), l_unit=_l_scale(l_unit_in)
    )
    norm_ports = _normalize_ports_for_core(ports)
    if not norm_ports:
        raise ValueError("请先定义至少一个端口")
    unknown = sorted(
        {
            nm
            for p in norm_ports
            for s in p["segments"]
            for b in s["branches"]
            for (nm, _sg) in b
        }
        - set(names)
    )
    if unknown:
        raise ValueError("端口引用了矩阵中不存在的层名: " + ", ".join(unknown))

    Lp, info = _icc.compute_port_matrix(L, names, norm_ports, keep_unused_open=keep_unused_open)
    Rp = None
    if R is not None:
        Rp, _ = _icc.compute_port_matrix(R, names, norm_ports, keep_unused_open=keep_unused_open)

    pnames = [p["name"] for p in norm_ports]
    lsc = _l_scale(l_unit_out)
    rsc = _r_scale(r_unit_out)

    lp_scaled = [[float(x / lsc) for x in row] for row in Lp]
    rp_scaled = [[float(x / rsc) for x in row] for row in Rp] if Rp is not None else None

    # 默认两绕组 T 型等效
    te_out = None
    prim = t_prim or (pnames[0] if len(pnames) >= 2 else "")
    sec = t_sec or (pnames[1] if len(pnames) >= 2 else "")
    if prim and sec and prim != sec and prim in pnames and sec in pnames:
        te = _icc.compute_t_equiv(Lp, pnames, prim, sec)
        te_out = {
            "prim": prim,
            "sec": sec,
            "unit": l_unit_out,
            "rows": [
                {"param": "Lpp 原边自感", "value": f"{te['Lpp'] / lsc:.6g} {l_unit_out}", "note": ""},
                {"param": "Lss 副边自感", "value": f"{te['Lss'] / lsc:.6g} {l_unit_out}", "note": ""},
                {"param": "M 互感", "value": f"{te['M'] / lsc:.6g} {l_unit_out}", "note": "负值 = 反极性"},
                {"param": "k 耦合系数", "value": f"{te['k']:.6g}", "note": "= |M|/√(Lpp·Lss)"},
                {"param": "n 匝比 Np/Ns", "value": f"{te['n']:.6g}", "note": "= √(Lpp/Lss)"},
                {"param": "Lkp 原边漏感", "value": f"{te['Lkp'] / lsc:.6g} {l_unit_out}", "note": ""},
                {"param": "Lks 副边漏感", "value": f"{te['Lks'] / lsc:.6g} {l_unit_out}", "note": ""},
                {"param": "Lm 励磁电感", "value": f"{te['Lm'] / lsc:.6g} {l_unit_out}", "note": "= k·Lpp"},
                {"param": "n1 折算匝比", "value": f"{te['n1']:.6g}", "note": "= |M|/Lss"},
                {"param": "Lkp1 折算原边漏感", "value": f"{te['Lkp1'] / lsc:.6g} {l_unit_out}", "note": "副边漏感全折算到原边"},
                {"param": "Lm1 折算励磁电感", "value": f"{te['Lm1'] / lsc:.6g} {l_unit_out}", "note": ""},
            ],
        }

    STATE.log(
        f"✔ Matrix 等效计算完成：{info['M']} 端口 / {info['K']} 段",
        "ok",
    )
    return {
        "ok": True,
        "names": list(names),
        "pnames": pnames,
        "M": info["M"],
        "K": info["K"],
        "unused_layers": list(info.get("unused_layers") or []),
        "l_unit_out": l_unit_out,
        "r_unit_out": r_unit_out,
        "Lp": lp_scaled,
        "Rp": rp_scaled,
        "Lp_si": [[float(x) for x in row] for row in Lp],
        "Rp_si": [[float(x) for x in row] for row in Rp] if Rp is not None else None,
        "t_equiv": te_out,
    }


def export_csv(
    path: str,
    pnames: list[str],
    Lp: list[list[float]],
    Rp: list[list[float]] | None,
    l_unit_out: str,
    r_unit_out: str,
) -> dict[str, Any]:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([f"[电感矩阵] 单位: {l_unit_out}"] + pnames)
        for nm, row in zip(pnames, Lp):
            w.writerow([nm] + [f"{x:.8g}" for x in row])
        if Rp is not None:
            w.writerow([])
            w.writerow([f"[电阻矩阵] 单位: {r_unit_out}"] + pnames)
            for nm, row in zip(pnames, Rp):
                w.writerow([nm] + [f"{x:.8g}" for x in row])
    STATE.log(f"✔ Matrix 等效 CSV 已导出：{path}", "ok")
    return {"ok": True, "path": path}


# ---- .aedtresults 直读 ----
def mx_parse_par_sd(path: str) -> list[dict[str, Any]]:
    txt = open(path, encoding="utf-8", errors="replace").read()
    ids: list[int] = []
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            continue
        if "M(" in s or "NSI(" in s or "=" in s:
            break
        toks = s.split()
        if toks and all(t.lstrip("+-").isdigit() for t in toks):
            cand = [int(t) for t in toks if int(t) > 0]
            if cand:
                ids = cand
        break

    def _vals_after(seg: str) -> list[float]:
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
        rec: dict[str, Any] = {"M": {}, "MR": {}, "MI": {}, "nsi": [], "lead": None, "ids": list(ids)}
        for tag in ("MR", "MI", "M"):
            for m in re.finditer(re.escape(tag) + r"\(\[([^\]]*)\]", line):
                head = m.group(1).split()
                if len(head) < 2:
                    continue
                try:
                    nr, nc = int(head[0]), int(head[1])
                except ValueError:
                    continue
                e = line.find(")", m.end())
                seg = line[m.end() : e if e > m.end() else len(line)]
                vs = _vals_after(seg)
                if nr * nc > 1 and len(vs) >= nr * nc:
                    for k in range(nr * nc):
                        rec[tag][(k // nc + 1, k % nc + 1)] = vs[k]
                elif vs:
                    rec[tag][(nr, nc)] = vs[0]
        if not rec["M"] and not rec["MR"]:
            continue
        rec["nsi"] = [float(x) for x in re.findall(r"NSI\(([-+0-9.eE]+)\)", line)]
        lm = re.match(r"\s*([-+0-9.eE]+)", line)
        if lm:
            rec["lead"] = float(lm.group(1))
        out.append(rec)
    return out


def mx_windings_from_aedt(aedt_path: str, dname: str):
    try:
        s = open(aedt_path, encoding="utf-8", errors="replace").read()
    except Exception:
        return None, None
    tgt = None
    for m in re.finditer(r"\$begin 'Maxwell3DModel'", s):
        head = s[m.start() : m.start() + 2500]
        if re.search(r"Name='" + re.escape(dname) + r"'", head):
            tgt = m.start()
            break
    if tgt is None:
        return None, None
    end = s.find("$end 'Maxwell3DModel'", tgt)
    blk = s[tgt : end if end > tgt else len(s)]

    windings: dict[int, str] = {}
    for m in re.finditer(r"\$begin '(Winding[^']*)'", blk):
        se = blk.find("$end '" + m.group(1) + "'", m.start())
        seg = blk[m.start() : se if se > m.start() else m.start() + 20000]
        mi = re.search(r"\bID=(\d+)", seg)
        if mi:
            windings[int(mi.group(1))] = m.group(1)

    matrices: dict[int, dict[str, Any]] = {}
    for m in re.finditer(r"\$begin '(Matrix\d+)'", blk):
        se = blk.find("$end '" + m.group(1) + "'", m.start())
        seg = blk[m.start() : se if se > m.start() else m.start() + 20000]
        if "MaxwellParameterType" not in seg:
            continue
        mi = re.search(r"\bID=(\d+)", seg)
        if not mi:
            continue
        matrices[int(mi.group(1))] = {
            "name": m.group(1),
            "sources": [int(x) for x in re.findall(r"Source=(\d+)", seg)],
        }
    return windings, matrices


def list_result_par_files() -> dict[str, Any]:
    with STATE.lock:
        ri = (STATE.scan or {}).get("results") or {}
    rdir = str(ri.get("dir") or "")
    if not rdir or not os.path.isdir(rdir):
        raise RuntimeError("请先点击「扫描当前设计」，需要扫描得到的结果目录路径。")
    cands = sorted(glob.glob(os.path.join(rdir, "*_PAR*.sd")), key=os.path.getmtime)
    if not cands:
        raise RuntimeError(f"结果目录中没有 Matrix 结果文件 (*_PAR*.sd)：{rdir}")
    files = []
    for p in cands:
        try:
            rs = mx_parse_par_sd(p)
            n = max([max(i, j) for r in rs for (i, j) in r["M"]] or [0])
        except Exception:
            rs, n = [], 0
        files.append(
            {
                "path": p,
                "name": os.path.basename(p),
                "n": n,
                "points": len(rs),
                "mtime": time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(p))),
                "point_labels": [
                    f"解点 #{k + 1}: {max([max(i, j) for (i, j) in r['M']] or [0])}×{max([max(i, j) for (i, j) in r['M']] or [0])}, "
                    f"主变量={r['lead'] if r['lead'] is not None else '?'}"
                    + (f", 内禀={', '.join(f'{v:g}' for v in r['nsi'])}" if r["nsi"] else "")
                    for k, r in enumerate(rs)
                ],
            }
        )
    return {"ok": True, "rdir": rdir, "files": files}


def load_result_par(path: str, point_index: int = -1, r_unit: str = "Ω", l_unit: str = "µH") -> dict[str, Any]:
    if not os.path.isfile(path):
        raise RuntimeError(f"文件不存在：{path}")
    rows = mx_parse_par_sd(path)
    if not rows:
        raise RuntimeError(f"文件中没有矩阵数据：{path}")
    idx = point_index if 0 <= point_index < len(rows) else len(rows) - 1
    row = rows[idx]
    n = max([max(i, j) for (i, j) in row["M"]] or [0])
    if n < 1:
        raise RuntimeError("未解析出矩阵元素")

    with STATE.lock:
        dname = str((STATE.scan or {}).get("design") or "")
        rdir = str(((STATE.scan or {}).get("results") or {}).get("dir") or os.path.dirname(path))

    sid = [int(x) for x in (row.get("ids") or [])]
    pres = os.path.dirname(rdir)
    aedt = os.path.join(
        os.path.dirname(pres), os.path.basename(pres).replace(".aedtresults", "") + ".aedt"
    )
    m = re.search(r"_PAR(\d+)_", os.path.basename(path))
    mid = int(m.group(1)) if m else None
    windings, matrices = (None, None)
    if os.path.isfile(aedt) and dname:
        windings, matrices = mx_windings_from_aedt(aedt, dname)

    names = None
    if windings and matrices:
        srcs = matrices.get(mid, {}).get("sources") if mid is not None else None
        if not srcs:
            srcs = list(matrices.values())[0]["sources"]
        if len(srcs) >= n:
            names = [windings.get(s, f"W{k + 1}") for k, s in enumerate(srcs[:n])]
    if not names and windings and len(sid) >= n:
        names = [windings.get(s, f"ID{s}") for s in sid[:n]]
    if not names and windings and len(windings) >= n and len(sid) < n:
        names = list(windings.values())[:n]
    if not names:
        names = [f"W{k + 1}" for k in range(n)]

    rsc = _r_scale(r_unit)
    lsc = _l_scale(l_unit)
    has_r = bool(row["MR"])
    lines_out = []
    for i in range(1, n + 1):
        cells = [names[i - 1]]
        for j in range(1, n + 1):
            lv = row["M"].get((i, j), 0.0) / lsc
            if has_r:
                rv = row["MR"].get((i, j), 0.0) / rsc
                cells.append(f'"{rv:.6g}, {lv:.6g}"')
            else:
                cells.append(f"{lv:.6g}")
        lines_out.append("\t".join(cells))
    text = "\n".join(lines_out)
    STATE.log(f"✔ 已读取 Matrix 结果 {os.path.basename(path)}（{n}×{n}）", "ok")
    return {
        "ok": True,
        "text": text,
        "names": names,
        "n": n,
        "has_r": has_r,
        "r_unit": r_unit,
        "l_unit": l_unit,
    }
