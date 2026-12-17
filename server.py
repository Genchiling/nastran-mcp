"""Inventor Nastran (Autodesk Nastran solver) MCP server.

ソルバ Nastran.exe を直接呼び、.nas デッキを解いて OP2 を pyNastran で読む。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
try:
    from mcp.server.mcpserver import MCPServer
except ImportError:          # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

NASTRAN_DIR = Path(os.environ.get(
    "NASTRAN_DIR", r"C:\Program Files\Autodesk\Inventor Nastran 2026\Nastran"))
NASTRAN_EXE = NASTRAN_DIR / "Nastran.exe"
NASTRAN_INI = NASTRAN_DIR / "Nastran.INI"

mcp = MCPServer("inventor-nastran")


# ---------------------------------------------------------------- jobs
def _child_env() -> dict[str, str]:
    """MCP クライアントは最小限の環境変数でサーバを起動することがある。
    そのままだと Autodesk ライセンス確認が S1121 で落ちるので、Windows の標準変数を補う。"""
    import platform
    env = dict(os.environ)
    up = {k.upper() for k in env}
    drv = env.get("SYSTEMDRIVE", "C:")
    sysroot = env.get("SYSTEMROOT", drv + "\\Windows")
    defaults = {
        "PROGRAMDATA": drv + "\\ProgramData",
        "ALLUSERSPROFILE": drv + "\\ProgramData",
        "PROGRAMFILES": drv + "\\Program Files",
        "PROGRAMW6432": drv + "\\Program Files",
        "PROGRAMFILES(X86)": drv + "\\Program Files (x86)",
        "COMMONPROGRAMFILES": drv + "\\Program Files\\Common Files",
        "COMMONPROGRAMW6432": drv + "\\Program Files\\Common Files",
        "COMMONPROGRAMFILES(X86)": drv + "\\Program Files (x86)\\Common Files",
        "PUBLIC": drv + "\\Users\\Public",
        "WINDIR": sysroot,
        "COMPUTERNAME": platform.node().upper(),
        "USERDOMAIN": platform.node().upper(),
        "OS": "Windows_NT",
        "NUMBER_OF_PROCESSORS": str(os.cpu_count() or 1),
    }
    for k, v in defaults.items():
        if k not in up:
            env[k] = v
    return env


class Job:
    def __init__(self, deck: Path, args: list[str]):
        self.id = uuid.uuid4().hex[:8]
        self.deck = deck
        self.args = args
        self.start = time.time()
        self.end: float | None = None
        self.stdout_path = deck.with_name(deck.stem + ".stdout.txt")
        self._fh = open(self.stdout_path, "wb")
        self.proc = subprocess.Popen(
            args, cwd=deck.parent, stdout=self._fh, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env=_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self):
        self.proc.wait()
        self.end = time.time()
        self._fh.close()

    @property
    def running(self) -> bool:
        return self.proc.poll() is None


JOBS: dict[str, Job] = {}


def _tail(path: Path, n: int = 15) -> list[str]:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    # 進捗表示の "PERCENT COMPLETE" は捨てる
    keep = [l.strip() for l in lines if l.strip() and "PERCENT COMPLETE" not in l]
    return keep[-n:]


def _job_report(job: Job) -> dict[str, Any]:
    d = job.deck
    rep: dict[str, Any] = {
        "job_id": job.id, "deck": str(d), "running": job.running,
        "elapsed_s": round((job.end or time.time()) - job.start, 1),
    }
    if job.running:
        rep["progress_tail"] = _tail(job.stdout_path, 5)
        return rep
    rep["return_code"] = job.proc.returncode
    stdout = job.stdout_path.read_text(errors="replace") if job.stdout_path.exists() else ""
    m = re.search(r"EXECUTION TERMINATED ([A-Z ]+?)\s*$", stdout, re.M)
    rep["terminated"] = m.group(1) if m else "UNKNOWN"   # NORMALLY / DUE ...
    for key, pat in (("warnings", r"TOTAL WARNINGS\s*=\s*(\d+)"),
                     ("fatal_errors", r"TOTAL FATAL ERRORS\s*=\s*(\d+)")):
        m = re.search(pat, stdout)
        rep[key] = int(m.group(1)) if m else None
    lines = stdout.splitlines()
    msgs = []
    for i, l in enumerate(lines):
        if re.search(r"FATAL ERROR \w+:", l):   # 次の非空行に詳細が出る
            nxt = next((x.strip() for x in lines[i + 1:i + 4] if x.strip()), "")
            msgs.append(f"{l.strip()} / {nxt}")
    rep["fatal_messages"] = msgs[:20]
    err = d.with_name(d.stem + "_err.json")
    if err.exists():
        try:
            ej = json.loads(err.read_text(errors="replace"))
            rep["err_json"] = {k: ej.get(k, {}).get("data", [])[:20]
                               for k in ("errors", "warnings")}
        except (ValueError, AttributeError):
            pass
    rsf = d.with_suffix(".RSF")
    if rsf.exists():
        rep["summary"] = [l.strip() for l in rsf.read_text(errors="replace").splitlines()
                          if l.strip()]
    rep["outputs"] = sorted(p.name for p in d.parent.glob(d.stem + ".*")
                            if p.suffix.upper() in {".OP2", ".OUT", ".FNO", ".RSF", ".LOG", ".PCH"})
    return rep


async def _wait(job: Job, wait_s: float):
    t0 = time.time()
    while job.running and time.time() - t0 < wait_s:
        await asyncio.sleep(0.5)


@mcp.tool()
def nastran_info() -> dict:
    """ソルバの場所と既定 INI の主要設定を返す。"""
    info: dict[str, Any] = {"exe": str(NASTRAN_EXE), "exists": NASTRAN_EXE.exists(),
                            "ini": str(NASTRAN_INI)}
    if NASTRAN_INI.exists():
        want = {"NPROCESSORS", "RSLTFILETYPE", "FILESPEC", "LICENSEMANAGER", "RAM"}
        for l in NASTRAN_INI.read_text(errors="replace").splitlines():
            k = l.split("=", 1)[0].strip()
            if k in want:
                info[k] = l.split("=", 1)[1].strip()
    return info


@mcp.tool()
async def run_deck(deck_path: str, wait_seconds: float = 600, op2: bool = True,
             directives: list[str] | None = None) -> dict:
    """Nastran デッキ (.nas/.bdf/.dat) を解く。

    - 結果はデッキと同じフォルダに出る（.OUT/.RSF/.OP2/.FNO）。同名デッキの同時実行は不可。
    - op2=True で RSLTFILETYPE=NASTRANBINARY を付け、OP2 を出す（FNO は出なくなる）。
    - directives: INI 指令の上書き（例 ["NPROCESSORS=8"]）。
    - wait_seconds 内に終わらなければ running=True と job_id を返す → job_status で待つ。
    """
    deck = Path(deck_path).resolve()
    if not deck.exists():
        raise FileNotFoundError(deck)
    for j in JOBS.values():
        if j.running and j.deck.parent == deck.parent and j.deck.stem.lower() == deck.stem.lower():
            raise RuntimeError(f"同じデッキを実行中: job {j.id}")
    args = [str(NASTRAN_EXE), deck.name]
    if op2:
        args.append("RSLTFILETYPE=NASTRANBINARY")
    args += directives or []
    job = Job(deck, args)
    JOBS[job.id] = job
    await _wait(job, wait_seconds)
    return _job_report(job)


@mcp.tool()
async def job_status(job_id: str, wait_seconds: float = 0) -> dict:
    """実行中ジョブの状態。wait_seconds だけ終了を待ってから返す。"""
    job = JOBS[job_id]
    await _wait(job, wait_seconds)
    return _job_report(job)


@mcp.tool()
def list_jobs() -> list[dict]:
    """このサーバで起動したジョブ一覧。"""
    return [{"job_id": j.id, "deck": str(j.deck), "running": j.running,
             "return_code": j.proc.poll()} for j in JOBS.values()]


@mcp.tool()
def cancel_job(job_id: str) -> dict:
    """ジョブを強制終了する。"""
    job = JOBS[job_id]
    if job.running:
        job.proc.kill()
        job.proc.wait()
    return _job_report(job)


# ---------------------------------------------------------------- decks
CARD_RE = re.compile(r"^([A-Z][A-Z0-9]*)\*?[ ,\t]")


@mcp.tool()
def deck_summary(deck_path: str) -> dict:
    """デッキの中身を要約する（SOL、ケースコントロール、カード種別ごとの枚数、INCLUDE）。
    Inventor 固有カードがあっても落ちないよう文字列で数える。"""
    deck = Path(deck_path)
    text = deck.read_text(errors="replace").splitlines()
    sol, case, counts, includes, params = None, [], {}, [], []
    in_bulk = False
    for raw in text:
        line = raw.split("$", 1)[0].rstrip()
        if not line.strip():
            continue
        u = line.upper()
        if u.startswith("INCLUDE"):
            includes.append(line.split(None, 1)[-1].strip("'\" "))
            continue
        if not in_bulk:
            if u.strip().startswith("SOL "):
                sol = u.split()[1]
            if u.strip().startswith("BEGIN BULK"):
                in_bulk = True
            elif not u.strip().startswith(("SOL ", "CEND", "ID ", "TIME")):
                case.append(line.strip())
            continue
        if line[0] in " +*,":
            continue                                   # 継続行
        m = CARD_RE.match(u + " ")
        if m:
            c = m.group(1)
            counts[c] = counts.get(c, 0) + 1
            if c == "PARAM":
                params.append(line.strip())
    return {"sol": sol, "case_control": case[:80], "card_counts": dict(sorted(counts.items())),
            "params": params[:50], "includes": includes}


@mcp.tool()
def find_decks(folder: str, limit: int = 30) -> list[dict]:
    """フォルダ以下の .nas デッキを新しい順に探す（Inventor Nastran の解析フォルダ探し用）。"""
    root = Path(folder)
    found = [p for p in root.rglob("*") if p.suffix.lower() in {".nas", ".bdf", ".dat"} and p.is_file()]
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"path": str(p), "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime)),
             "has_op2": p.with_suffix(".OP2").exists() or p.with_suffix(".op2").exists()}
            for p in found[:limit]]


# ---------------------------------------------------------------- results
def _read_op2(path: str):
    from pyNastran.op2.op2 import OP2
    p = Path(path)
    if p.suffix.lower() != ".op2":
        p = p.with_suffix(".OP2")
    model = OP2(debug=None, mode="autodesk")   # Autodesk OP2 は終端の書式が MSC/NX と違う
    model.stop_on_unclosed_file = False
    model.read_op2(str(p), build_dataframe=False)
    model.units_note = "デッキの単位のまま"
    units = _deck_units(p)
    model.g_accel = 9806.65 if units in (None, "MM", "CM") else 9.80665   # 1 g（読み込み後の単位で）
    if units == "CM":
        _cgs_to_mm(model)
        model.units_note = "Inventor の cm-dyn 系から mm・N・MPa・mm/s² に換算済み"
    return model


def _deck_units(op2: Path) -> str | None:
    """同名デッキの PARAM,UNITS（Inventor が出すデッキは CM = cm・g・s・dyn）。"""
    for ext in (".nas", ".NAS", ".bdf", ".dat"):
        d = op2.with_suffix(ext)
        if d.exists():
            with open(d, errors="replace") as f:
                for _, line in zip(range(400), f):
                    m = re.match(r"PARAM\s*,\s*UNITS\s*,\s*(\w+)", line.strip(), re.I)
                    if m:
                        return m.group(1).upper()
            return None
    return None


def _cgs_to_mm(model):
    """cm → mm、dyn → N、dyn/cm² → MPa、dyn·cm → N·mm にその場で換算する。"""
    for table in ("displacements", "velocities", "accelerations", "eigenvectors"):
        for sc, obj in getattr(model, table, {}).items():
            if table != "eigenvectors":
                obj.data[:, :, :3] *= 10.0
    for sc, obj in getattr(model, "spc_forces", {}).items():
        obj.data[:, :, :3] *= 1e-5
        obj.data[:, :, 3:] *= 1e-4
    for name in model.get_table_types():
        if not name.startswith("stress."):
            continue
        for sc, obj in (model.get_result(name) or {}).items():
            if not hasattr(obj, "data"):
                continue
            for j, h in enumerate(_headers(obj)):
                hl = h.lower()
                if hl in ("angle",):
                    continue
                obj.data[:, :, j] *= 10.0 if hl.startswith("fiber") else 1e-7


def _results(op2) -> dict[str, dict]:
    """{table_name: {subcase_key: obj}}"""
    out = {}
    for name in op2.get_table_types():
        try:
            d = op2.get_result(name)
        except Exception:
            continue
        if isinstance(d, dict) and d:
            out[name] = d
    return out


def _headers(obj) -> list[str]:
    h = obj.get_headers() if hasattr(obj, "get_headers") else getattr(obj, "headers", [])
    return list(h)


def _vm_column(obj) -> int | None:
    heads = [h.lower() for h in _headers(obj)]
    for key in ("von_mises", "max_shear"):
        if key in heads:
            return heads.index(key)
    return None


@mcp.tool()
async def results_summary(op2_path: str, top_n: int = 3) -> dict:
    """OP2 の要約: 結果テーブル一覧、サブケースごとの最大変位(節点)、
    要素種別ごとの最大 von Mises（要素）、固有振動数、SPC 反力合計。"""
    op2 = await asyncio.to_thread(_read_op2, op2_path)
    res = _results(op2)
    summary: dict[str, Any] = {"units": op2.units_note,
                               "tables": {k: [str(s) for s in v] for k, v in res.items()}}

    disp = {}
    for sc, obj in res.get("displacements", {}).items():
        data = obj.data  # (ntimes, nnodes, 6)
        nids = obj.node_gridtype[:, 0]
        if np.iscomplexobj(data):
            data = np.abs(data)
        mag = np.linalg.norm(data[:, :, :3], axis=2)
        per = []
        for it in range(data.shape[0]):
            order = np.argsort(mag[it])[::-1][:top_n]
            per.append({"mode_or_step": _time_label(obj, it),
                        "max": [{"node": int(nids[i]), "mag": float(mag[it, i]),
                                 "txyz": [float(x) for x in data[it, i, :3]]} for i in order]})
        disp[str(sc)] = per[:20]
    if disp:
        summary["displacement"] = disp

    eig = {}
    for sc, obj in res.get("eigenvalues", {}).items():
        freqs = np.asarray(getattr(obj, "cycles", []), dtype=float)
        eig[str(sc)] = [round(float(f), 4) for f in freqs[:50]]
    if not eig:   # Autodesk OP2 は LAMA が無い。eigns(=ω²) から換算
        for sc, obj in res.get("eigenvectors", {}).items():
            lam = np.asarray(getattr(obj, "eigns", []), dtype=float)
            eig[str(sc)] = [round(float(np.sqrt(max(l, 0.0)) / (2 * np.pi)), 4) for l in lam[:50]]
    if eig:
        summary["frequencies_hz"] = eig

    stress = {}
    for name, d in res.items():
        if "stress" not in name or "strain" in name:
            continue
        for sc, obj in d.items():
            col = _vm_column(obj)
            if col is None or not hasattr(obj, "data"):
                continue
            vm = obj.data[-1, :, col]
            eids = (obj.element_node[:, 0] if hasattr(obj, "element_node")
                    else obj.element[:] if hasattr(obj, "element") else None)
            i = int(np.nanargmax(vm))
            stress.setdefault(str(sc), {})[name] = {
                "max": float(vm[i]), "element": int(np.ravel(eids)[i]) if eids is not None else None,
                "field": _headers(obj)[col]}
    if stress:
        summary["max_stress"] = stress

    spc = {}
    for sc, obj in res.get("spc_forces", {}).items():
        spc[str(sc)] = [float(x) for x in obj.data[-1].sum(axis=0)]
    if spc:
        summary["spc_force_sum_FxFyFzMxMyMz"] = spc
    return summary


def _time_label(obj, it):
    for attr in ("modes", "_times", "lsdvmns"):
        v = getattr(obj, attr, None)
        if v is not None and len(v) > it:
            x = float(v[it])
            if np.isnan(x):
                return None                     # 静解析
            return int(x) if x.is_integer() else x
    return it


@mcp.tool()
async def query_results(op2_path: str, table: str, subcase: str | None = None,
                  ids: list[int] | None = None, step: int = -1, max_rows: int = 50) -> dict:
    """結果テーブルから任意の節点/要素の値を取り出す。
    table は results_summary の tables のキー（例 displacements, stress.ctetra_stress）。
    step は時刻/モード/周波数のインデックス（既定は最後）。"""
    op2 = await asyncio.to_thread(_read_op2, op2_path)
    d = op2.get_result(table)
    key = next((k for k in d if str(k) == str(subcase)), None) if subcase else next(iter(d))
    obj = d[key]
    data = obj.data[step]
    if hasattr(obj, "node_gridtype"):
        rid = obj.node_gridtype[:, 0]
    elif hasattr(obj, "element_node"):
        rid = obj.element_node[:, 0]
    else:
        rid = np.ravel(obj.element)
    mask = np.isin(rid, ids) if ids else np.ones(len(rid), bool)
    rows = [[int(r)] + [float(x) for x in np.ravel(v)] for r, v in zip(rid[mask], data[mask])]
    return {"subcase": str(key), "step": _time_label(obj, step if step >= 0 else obj.data.shape[0] + step),
            "n_steps": int(obj.data.shape[0]), "headers": ["id"] + _headers(obj),
            "rows": rows[:max_rows], "truncated": len(rows) > max_rows}


# ---------------------------------------------------------------- Inventor
@mcp.tool()
async def inventor_list_faces(part_path: str) -> list[dict]:
    """Inventor で部品(.ipt)を開き、面ごとの Nastran GeometryID・面積・面上の点・法線・範囲を返す（mm）。
    初回は Inventor Nastran 環境に入り、既定設定でメッシュを切る（面 ID の割り当てに必要）。"""
    import inventor_bridge as ib

    def work():
        return ib.list_faces(ib.open_doc(part_path))
    return await asyncio.to_thread(work)


@mcp.tool()
async def inventor_static_analysis(part_path: str, material: dict, mesh_size_mm: float,
                                   constraints: list[dict], loads: list[dict], parabolic: bool = True,
                                   op2: bool = True, timeout_s: float = 1800) -> dict:
    """Inventor Nastran で部品(.ipt)の線形静解析を設定して解く（解析 1 を使う）。
    既存の材料・要素特性・拘束・荷重は消して作り直す。単位は mm・N・MPa。

    - material: {"name", "E_MPa", "nu", "density_kg_m3", "yield_MPa", "tensile_MPa",
                 "alpha_per_K", "k_W_mK", "cp_J_kgK"}（E_MPa 以外は省略可）
    - constraints: [{"name", "points_mm": [[x,y,z]...] または "face_ids": [...], "dofs": "123456"}]
      dofs は固定する自由度（1-3 並進、4-6 回転）
    - loads: [{"name", "type": "force", "points_mm"/"face_ids", "fx", "fy", "fz"}]（面全体に合計 N）
             [{"name", "type": "pressure", "points_mm"/"face_ids", "pressure_MPa"}]（正で面を押す）
    - points_mm は面上の点（Inventor のモデル座標）。面 ID は inventor_list_faces で確認できる
    - op2=True: Inventor が書いたデッキを複製して OP2 付きで解き直し、結果を要約する
    """
    import shutil
    import inventor_bridge as ib

    res = await asyncio.to_thread(ib.static_analysis, part_path, material, mesh_size_mm,
                                  constraints, loads, parabolic, True, timeout_s)
    if op2 and res.get("status") == "normal":
        deck = Path(res["deck"])
        work = deck.parent / "mcp"
        work.mkdir(exist_ok=True)
        copy = work / deck.name
        shutil.copy2(deck, copy)
        rep = await run_deck(str(copy), wait_seconds=timeout_s)
        res["op2_run"] = {k: rep.get(k) for k in ("terminated", "fatal_errors", "fatal_messages")}
        if rep.get("terminated") == "NORMALLY":
            res["op2"] = str(copy.with_suffix(".OP2"))
            res["results"] = await results_summary(res["op2"])
    return res


# ---------------------------------------------------------------- dynamics
def _work_path(deck_path: str, suffix: str) -> Path:
    d = Path(deck_path).resolve()
    w = d.parent / "mcp"
    w.mkdir(exist_ok=True)
    return w / f"{d.stem}_{suffix}.nas"


@mcp.tool()
async def inventor_prepare_model(part_path: str, material: dict, mesh_size_mm: float,
                                 constraints: list[dict], parabolic: bool = True) -> dict:
    """動的解析用のモデルを Inventor Nastran で作り、デッキ（.nas）のパスを返す。
    材料・メッシュ・拘束を設定する（拘束した面が加振の基礎になる）。引数は inventor_static_analysis と同じ。
    返る deck を modal_analysis / sine_vibration などに渡す。"""
    import inventor_bridge as ib
    res = await asyncio.to_thread(ib.prepare_model, part_path, material, mesh_size_mm, constraints, parabolic)
    return {k: res.get(k) for k in ("part", "deck", "status", "faces", "fatal")}


def _mode_directions(op2) -> list[dict]:
    out = []
    for sc, obj in getattr(op2, "eigenvectors", {}).items():
        for i in range(obj.data.shape[0]):
            t = obj.data[i, :, :3]
            e = (t ** 2).sum(axis=0)
            share = e / e.sum() if e.sum() > 0 else e
            out.append({"mode": i + 1, "dominant": "XYZ"[int(np.argmax(share))],
                        "share_xyz": [round(float(x), 3) for x in share]})
        break
    return out


@mcp.tool()
async def modal_analysis(deck_path: str, n_modes: int | None = 10, f_max_hz: float | None = None) -> dict:
    """固有値解析（SOL 103）。deck_path は静解析デッキ（Inventor の出力や inventor_prepare_model の deck）。
    拘束（SPC 1）はそのまま使う。固有振動数と、モードごとに主に動く方向（並進の割合）を返す。"""
    import dynamics as dy
    dst = _work_path(deck_path, "modal")
    dy.write_modal(deck_path, dst, n_modes, f_max_hz)
    rep = await run_deck(str(dst), wait_seconds=3600)
    out = {"deck": str(dst), "terminated": rep.get("terminated"), "fatal_messages": rep.get("fatal_messages")}
    if rep.get("terminated") != "NORMALLY":
        return out
    op2 = await asyncio.to_thread(_read_op2, str(dst.with_suffix(".OP2")))
    summ = await results_summary(str(dst.with_suffix(".OP2")))
    freqs = next(iter(summ.get("frequencies_hz", {}).values()), [])
    dirs = _mode_directions(op2)
    out["modes"] = [{"mode": i + 1, "freq_hz": f, **({k: v for k, v in dirs[i].items() if k != "mode"}
                                                     if i < len(dirs) else {})} for i, f in enumerate(freqs)]
    return out


def _interp_profile(profile, f):
    xs = np.array([p[0] for p in profile], float)
    ys = np.array([p[1] for p in profile], float)
    return np.interp(f, xs, ys)


def _curve(freqs, vals, n=80):
    """曲線を n 点程度に間引く（ピークは残す）。"""
    idx = set(np.linspace(0, len(freqs) - 1, min(n, len(freqs))).astype(int).tolist())
    idx.add(int(np.argmax(vals)))
    return [[round(float(freqs[i]), 3), round(float(vals[i]), 5)] for i in sorted(idx)]


@mcp.tool()
async def sine_vibration(deck_path: str, direction: str, profile_g: list[list[float]],
                         damping_ratio: float = 0.02, response_points_mm: list[list[float]] | None = None,
                         n_freq: int = 200) -> dict:
    """正弦波の基礎加振（モード周波数応答、SOL 111）。
    - 拘束（SPC 1）した節点すべてを基礎として、direction（X/Y/Z）に強制加速度を与える
    - profile_g: [[周波数 Hz, 加速度 g（片振幅）], ...]（2 点以上、間は線形補間）
    - damping_ratio: 全モード一定の臨界減衰比（Q = 1/(2ζ)）
    - response_points_mm: 応答を見たい点（最寄り節点を使う）。加振方向成分の曲線を返す
    - 返り値: 全節点での最大応答（g）とその周波数・節点、各応答点のピークと伝達率、最大変位（mm）
    """
    import dynamics as dy
    direction = direction.upper()
    prof = sorted((float(f), float(a)) for f, a in profile_g)
    dst = _work_path(deck_path, f"sine_{direction}")
    dy.write_frequency_response(deck_path, dst, direction, prof, damping_ratio, n_freq=n_freq)
    rep = await run_deck(str(dst), wait_seconds=3600)
    out: dict[str, Any] = {"deck": str(dst), "terminated": rep.get("terminated"),
                           "fatal_messages": rep.get("fatal_messages"),
                           "input": {"direction": direction, "profile_g": prof, "damping_ratio": damping_ratio}}
    if rep.get("terminated") != "NORMALLY":
        return out
    _, cards = dy.split_deck(dst)
    model = await asyncio.to_thread(_read_op2, str(dst.with_suffix(".OP2")))
    G = model.g_accel                                           # 読み込み時に mm 系へ換算済み
    acc = next(iter(model.accelerations.values()))
    freqs = np.asarray(acc._times, float)
    nids = acc.node_gridtype[:, 0]
    comp = "XYZ".index(direction)
    a_dir = np.abs(acc.data[:, :, comp]) / G                    # g
    a_tot = np.linalg.norm(np.abs(acc.data[:, :, :3]), axis=2) / G
    inp = _interp_profile(prof, freqs)
    i, j = np.unravel_index(int(np.argmax(a_dir)), a_dir.shape)
    out["max_response"] = {"accel_g": round(float(a_dir[i, j]), 4), "freq_hz": round(float(freqs[i]), 3),
                           "node": int(nids[j]), "transmissibility": round(float(a_dir[i, j] / inp[i]), 3),
                           "component": direction}
    i2, j2 = np.unravel_index(int(np.argmax(a_tot)), a_tot.shape)
    out["max_response_total"] = {"accel_g": round(float(a_tot[i2, j2]), 4),
                                 "freq_hz": round(float(freqs[i2]), 3), "node": int(nids[j2])}
    if getattr(model, "displacements", None):
        dsp = next(iter(model.displacements.values()))
        dm = np.linalg.norm(np.abs(dsp.data[:, :, :3]), axis=2)    # mm（絶対変位、基礎の動きを含む）
        k, l = np.unravel_index(int(np.argmax(dm)), dm.shape)
        out["max_displacement_mm"] = {"value": round(float(dm[k, l]), 6), "freq_hz": round(float(freqs[k]), 3),
                                      "node": int(nids[l])}
    pts = []
    for p, (nid, xyz) in zip(response_points_mm or [], dy.nearest_nodes(cards, response_points_mm or [])):
        col = int(np.where(nids == nid)[0][0])
        v = a_dir[:, col]
        m = int(np.argmax(v))
        pts.append({"point_mm": p, "node": nid, "node_mm": xyz, "peak_g": round(float(v[m]), 4),
                    "peak_freq_hz": round(float(freqs[m]), 3),
                    "peak_transmissibility": round(float(v[m] / inp[m]), 3),
                    "curve_hz_g": _curve(freqs, v)})
    if pts:
        out["response_points"] = pts
    return out


def _loglog_psd(psd, f):
    """入力 PSD（両対数で折れ線）を周波数 f で評価。範囲外は 0。"""
    xs = np.log10([p[0] for p in psd])
    ys = np.log10([p[1] for p in psd])
    lf = np.log10(np.clip(f, 1e-12, None))
    v = 10 ** np.interp(lf, xs, ys)
    return np.where((f >= psd[0][0]) & (f <= psd[-1][0]), v, 0.0)


def _psd_grms(psd) -> float:
    """両対数折れ線の PSD の RMS（区間ごとに解析的に積分）。"""
    tot = 0.0
    for (f1, s1), (f2, s2) in zip(psd[:-1], psd[1:]):
        n = np.log10(s2 / s1) / np.log10(f2 / f1)
        tot += (s1 * f1 * np.log(f2 / f1) if abs(n + 1) < 1e-9
                else s1 * f1 / (n + 1) * ((f2 / f1) ** (n + 1) - 1))
    return float(np.sqrt(tot))


@mcp.tool()
async def random_vibration(deck_path: str, direction: str, psd_g2hz: list[list[float]],
                           damping_ratio: float = 0.02, response_points_mm: list[list[float]] | None = None,
                           n_freq: int = 200) -> dict:
    """ランダム基礎加振。拘束（SPC 1）した節点すべてを基礎として、direction（X/Y/Z）に加振する。
    - psd_g2hz: [[Hz, g²/Hz], ...]（両対数で折れ線補間。例 [[20,0.01],[80,0.04],[800,0.04],[2000,0.01]]）
    - 1 g の単位加振でモード周波数応答（SOL 111）を解き、応答 PSD = |H|²×入力 PSD を積分して RMS を出す
    - 返り値: 入力 Grms、全節点での最大応答 Grms（加振方向成分と合成）、最大変位 RMS（mm）、
      指定点の Grms・応答 PSD 曲線（g²/Hz）。3σ 値は RMS の 3 倍
    """
    import dynamics as dy
    direction = direction.upper()
    psd = sorted((float(f), float(v)) for f, v in psd_g2hz)
    dst = _work_path(deck_path, f"random_{direction}")
    dy.write_frequency_response(deck_path, dst, direction, [(psd[0][0], 1.0), (psd[-1][0], 1.0)],
                                damping_ratio, n_freq=n_freq)
    rep = await run_deck(str(dst), wait_seconds=3600)
    out: dict[str, Any] = {"deck": str(dst), "terminated": rep.get("terminated"),
                           "fatal_messages": rep.get("fatal_messages"),
                           "input": {"direction": direction, "psd_g2hz": psd, "damping_ratio": damping_ratio,
                                     "grms": round(_psd_grms(psd), 4)}}
    if rep.get("terminated") != "NORMALLY":
        return out
    _, cards = dy.split_deck(dst)
    model = await asyncio.to_thread(_read_op2, str(dst.with_suffix(".OP2")))
    G = model.g_accel
    acc = next(iter(model.accelerations.values()))
    f = np.asarray(acc._times, float)
    order = np.argsort(f)
    f = f[order]
    S = _loglog_psd(psd, f)
    nids = acc.node_gridtype[:, 0]
    H = np.abs(acc.data[order, :, :3]) / G                        # g / g
    psd_xyz = H ** 2 * S[:, None, None]                           # g²/Hz
    rms_xyz = np.sqrt(np.trapezoid(psd_xyz, f, axis=0))           # (nnode, 3)
    comp = "XYZ".index(direction)
    rms_dir = rms_xyz[:, comp]
    rms_tot = np.sqrt((rms_xyz ** 2).sum(axis=1))
    j = int(np.argmax(rms_dir))
    j2 = int(np.argmax(rms_tot))
    out["max_response"] = {"grms": round(float(rms_dir[j]), 4), "node": int(nids[j]), "component": direction}
    out["max_response_total"] = {"grms": round(float(rms_tot[j2]), 4), "node": int(nids[j2])}
    if getattr(model, "displacements", None):
        dsp = next(iter(model.displacements.values()))
        Hd = np.abs(dsp.data[order, :, :3])                        # mm（1 g 加振あたり）
        drms = np.sqrt(np.trapezoid((Hd ** 2).sum(axis=2) * S[:, None], f, axis=0))
        k = int(np.argmax(drms))
        out["max_displacement_rms_mm"] = {"value": round(float(drms[k]), 6), "node": int(nids[k]),
                                          "note": "絶対変位（基礎の動きを含む）"}
    pts = []
    for p, (nid, xyz) in zip(response_points_mm or [], dy.nearest_nodes(cards, response_points_mm or [])):
        col = int(np.where(nids == nid)[0][0])
        pts.append({"point_mm": p, "node": nid, "node_mm": xyz, "grms": round(float(rms_dir[col]), 4),
                    "grms_total": round(float(rms_tot[col]), 4),
                    "psd_curve_hz_g2hz": _curve(f, psd_xyz[:, col, comp])})
    if pts:
        out["response_points"] = pts
    return out


def _num(s: str) -> float:
    return float(re.sub(r"(?<=[0-9.])([+-])(\d+)$", r"e\1\2", s))


def _parse_modal_out(out_path: Path) -> dict:
    """.OUT から固有振動数・有効質量（T1-T3）・構造質量（CONM2 などを除く PART の合計）を読む。"""
    lines = out_path.read_text(errors="replace").splitlines()
    freqs: dict[int, float] = {}
    eff: dict[int, list[float]] = {}
    mass = 0.0
    sec = None
    row = re.compile(r"^\s+(\d+)\s+([-+0-9.E]+(?:\s+[-+0-9.E]+){5,})\s*$")
    for l in lines:
        if "R E A L   E I G E N V A L U E S" in l:
            sec = "eig"; continue
        if "M O D A L   E F F E C T I V E   M A S S" in l and "P E R C E N T" not in l:
            sec = "eff"; continue
        if "P A R T   D E F I N I T I O N" in l:
            sec = "part"; continue
        if sec == "part":
            m = re.match(r"^\s+\d+\s+\d+\s+[A-Z]+\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)", l)
            if m:
                mass += _num(m.group(4))
            elif l.strip().startswith("TOTAL"):
                sec = None
            continue
        m = row.match(l)
        if not m or sec not in ("eig", "eff"):
            if sec in ("eig", "eff") and l.strip().startswith(("MAXIMUM", "TOTAL")):
                sec = None
            continue
        v = [_num(x) for x in m.group(2).split()]
        if sec == "eig":
            freqs[int(m.group(1))] = v[2]
        else:
            eff[int(m.group(1))] = v[:3]
    return {"freqs": freqs, "eff": eff, "mass": mass}


@mcp.tool()
async def response_spectrum(deck_path: str, direction: str, spectrum_g: list[list[float]],
                            damping_ratio: float = 0.02, combination: str = "SRSS",
                            f_max_hz: float | None = None, n_modes: int | None = None,
                            response_points_mm: list[list[float]] | None = None) -> dict:
    """応答スペクトル解析（衝撃応答スペクトル SRS など）。拘束（SPC 1）した節点すべてを基礎として direction（X/Y/Z）に加振。
    - spectrum_g: [[Hz, 応答加速度 g], ...]（間は線形補間、範囲外は端の値）
    - damping_ratio: スペクトルの減衰比（Q=10 なら 0.05）。モード減衰も同じ値
    - combination: モード合成 SRSS / ABS / NRL / CQC
    - f_max_hz / n_modes: 使うモード（既定はスペクトルの上限周波数まで）
    - 仕組み: 基礎を RBE2 で 1 点にまとめ、大質量＋SUPORT で加振（固定基礎のモードと一致）
    - 返り値: モードごとの振動数と有効質量比、最大加速度（g、モード寄与の合成。剛体分＝ZPA は含まない）、
      最大相対変位（mm）、最大 von Mises（MPa）、指定点の応答
    """
    import dynamics as dy
    direction = direction.upper()
    combination = combination.upper()
    if combination not in ("SRSS", "ABS", "NRL", "CQC"):
        raise ValueError("combination は SRSS / ABS / NRL / CQC")
    spec = sorted((float(f), float(a)) for f, a in spectrum_g)
    dst = _work_path(deck_path, f"rspec_{direction}")
    _, base = dy.write_response_spectrum(deck_path, dst, direction, spec, damping_ratio,
                                         n_modes=n_modes, f_max=f_max_hz, combination=combination)
    rep = await run_deck(str(dst), wait_seconds=3600)
    out: dict[str, Any] = {"deck": str(dst), "terminated": rep.get("terminated"),
                           "fatal_messages": rep.get("fatal_messages"),
                           "input": {"direction": direction, "spectrum_g": spec,
                                     "damping_ratio": damping_ratio, "combination": combination}}
    if rep.get("terminated") != "NORMALLY":
        return out
    comp = "XYZ".index(direction)
    info = _parse_modal_out(dst.with_suffix(".OUT"))
    M = info["mass"] or 1.0
    modes = []
    for k in sorted(info["freqs"]):
        e = info["eff"].get(k, [0.0, 0.0, 0.0])
        modes.append({"mode": k, "freq_hz": round(info["freqs"][k], 4),
                      "eff_mass_pct_xyz": [round(100 * x / M, 2) for x in e]})
    out["modes"] = modes
    out["eff_mass_pct_total_in_direction"] = round(sum(m["eff_mass_pct_xyz"][comp] for m in modes), 2)

    _, cards = dy.split_deck(dst)
    model = await asyncio.to_thread(_read_op2, str(dst.with_suffix(".OP2")))
    G = model.g_accel
    acc = next(iter(model.accelerations.values()))
    nids = acc.node_gridtype[:, 0]
    keep = nids != base
    a = np.abs(acc.data[0, :, :3]) / G
    a_tot = np.linalg.norm(a, axis=1)
    j = int(np.argmax(np.where(keep, a[:, comp], -1)))
    j2 = int(np.argmax(np.where(keep, a_tot, -1)))
    out["max_accel"] = {"g": round(float(a[j, comp]), 4), "node": int(nids[j]), "component": direction}
    out["max_accel_total"] = {"g": round(float(a_tot[j2]), 4), "node": int(nids[j2])}
    d = None
    if getattr(model, "displacements", None):
        dsp = next(iter(model.displacements.values()))
        d = np.abs(dsp.data[0, :, :3])
        dm = np.linalg.norm(d, axis=1)
        k = int(np.argmax(np.where(keep, dm, -1)))
        out["max_displacement_mm"] = {"value": round(float(dm[k]), 6), "node": int(nids[k]),
                                      "note": "基礎に対する相対変位"}
    summ = await results_summary(str(dst.with_suffix(".OP2")))
    vm = next(iter(summ.get("max_stress", {}).values()), {})
    if vm:
        out["max_stress_mpa"] = {n.split(".")[-1]: {"von_mises": round(v["max"], 4), "element": v["element"]}
                                 for n, v in vm.items()}
    pts = []
    for p, (nid, xyz) in zip(response_points_mm or [], dy.nearest_nodes(cards, response_points_mm or [])):
        col = int(np.where(nids == nid)[0][0])
        pts.append({"point_mm": p, "node": nid, "node_mm": xyz, "accel_g": round(float(a[col, comp]), 4),
                    "accel_total_g": round(float(a_tot[col]), 4),
                    **({"disp_mm": round(float(np.linalg.norm(d[col])), 6)} if d is not None else {})})
    if pts:
        out["response_points"] = pts
    out["note"] = ("各応答はモード寄与の合成値（符号なし）。加速度は基礎の剛体運動（ZPA）を含まないので、"
                   "高い周波数のモードを取りきれない点では ZPA を足して見る")
    return out


# ---------------------------------------------------------------- heat
HEAT_BC_DOC = """
    - boundary_conditions: 境界条件のリスト。面は "faces": [[x, y, z], ...]（面上の点 mm）で選ぶ
      - {"type": "temperature", "faces": [...], "value_c": 20}            温度固定
      - {"type": "heat_flux", "faces": [...], "w_m2": 1000}               熱流束（正で流入）
      - {"type": "heat_load", "faces": [...], "w": 2.0}                   面全体への熱量（面積で割る）
      - {"type": "convection", "faces": [...], "h_w_m2k": 10, "ambient_c": 25}
      - {"type": "radiation", "faces": [...], "emissivity": 0.8, "ambient_c": -270, "view_factor": 1.0}
        （absorptivity も指定可。放射があると非線形で解く）
      - {"type": "cavity_radiation", "faces": [...], "emissivity": 0.8, "cavity": 1}
        面どうしの放射（形態係数はソルバが計算）。同じ cavity の面どうしでやりとりする
        - 開口から抜ける分は 0 K（宇宙）へ。周囲温度は取れない（要るなら囲う面をモデルに入れて温度固定）
        - 面ごとに別の条件にしてよい（放射率が違う面など）。absorptivity、shadow（既定 true）も指定可
        - シェルは "facing_point_mm": [x, y, z]（放射する側の点）が要る
        - 返り値の view_factor_sum は面ごとの形態係数の和（閉じたキャビティなら 1）
        - 物体の表と裏を両方入れると、その物体による遮蔽がすり抜けることがある（ソルバの制限、README 参照）
      - {"type": "heat_generation", "w": 1.5}  または {"w_m3": ...}      全体の発熱
      - 面は点に最も近い境界要素面から、折れ角 feature_angle_deg 未満でつながる範囲を選ぶ
        （平面・円筒面はひとまとまり。接線でつながるフィレットは同じ面になる）。返り値の area_mm2 で確認する
    - conductivity_w_mk: 熱伝導率 W/(m·K)。密度はデッキの MAT1 のもの"""


def _heat_setup(deck_path: str, suffix: str, conductivity_w_mk, boundary_conditions, specific_heat_j_kgk,
                transient, feature_angle_deg):
    import thermal as th
    dst = _work_path(deck_path, suffix)
    info = th.write_heat(deck_path, dst, conductivity_w_mk, boundary_conditions, specific_heat_j_kgk,
                         transient, feature_angle_deg)
    return dst, info


def _heat_results(dst: Path, info: dict, response_points_mm, steady: bool) -> dict:
    """温度・熱流束・熱収支。"""
    import dynamics as dy
    import thermal as th
    from pyNastran.op2.op2 import OP2
    op2_path = dst.with_suffix(".OP2")
    m = OP2(debug=None, mode="autodesk")
    m.stop_on_unclosed_file = False
    m.read_op2(str(op2_path), build_dataframe=False)
    _, cards = dy.split_deck(dst)
    mesh = th.Mesh(cards)
    u = th._units(mesh.units)
    L = u["length_mm"]
    amb = set(info["ambient_grids"].values())
    # 非定常は時刻ごとに別の表（別キー）になるので、時刻順に積み直す
    objs = list(m.temperatures.values())
    tobj = objs[0]
    nids = tobj.node_gridtype[:, 0]
    keep = np.array([n not in amb for n in nids])
    times = np.concatenate([np.asarray(getattr(o, "_times", [0.0]), float) for o in objs])
    Tall = np.concatenate([o.data[:, :, 0] for o in objs], axis=0)
    order = np.argsort(times, kind="stable")
    times, Tall = times[order], Tall[order]
    out: dict[str, Any] = {}

    def loc(n):
        return [round(v * L, 4) for v in mesh.xyz[int(n)]]

    T = Tall[-1]
    jmax = int(np.argmax(np.where(keep, T, -np.inf)))
    jmin = int(np.argmin(np.where(keep, T, np.inf)))
    out["max_temperature"] = {"c": round(float(T[jmax]), 4), "node": int(nids[jmax]), "node_mm": loc(nids[jmax])}
    out["min_temperature"] = {"c": round(float(T[jmin]), 4), "node": int(nids[jmin]), "node_mm": loc(nids[jmin])}
    if not steady:
        out["max_temperature"]["note"] = "最終時刻の値"
        out["min_temperature"]["note"] = "最終時刻の値"
        Tk = np.where(keep[None, :], Tall, -np.inf)
        i, j = np.unravel_index(int(np.argmax(Tk)), Tk.shape)
        out["peak_temperature_over_time"] = {"c": round(float(Tall[i, j]), 4), "time_s": float(times[i]),
                                             "node": int(nids[j]), "node_mm": loc(nids[j])}
    try:   # 要素の熱流束（ソリッド）
        best = None
        for name in m.get_table_types():
            if not name.startswith("thermal_load."):
                continue
            for obj in (m.get_result(name) or {}).values():
                fl = np.linalg.norm(obj.data[-1, :, 3:6], axis=1) / u["flux"]
                k = int(np.argmax(fl))
                if best is None or fl[k] > best["w_m2"]:
                    best = {"w_m2": round(float(fl[k]), 4), "element": int(np.ravel(obj.element)[k])}
        if best:
            out["max_heat_flux"] = best
    except Exception:
        pass

    # 熱収支（W、正で流入）。対流・放射は面ごとの節点平均温度から計算
    idx = {int(n): k for k, n in enumerate(nids)}
    bal = []
    total = 0.0
    for r in info["regions"]:
        faces = r.pop("_faces", [])
        for k in [k for k, v in r.items() if v is None]:
            del r[k]
        if not steady:
            continue
        if r["type"] in ("heat_flux", "heat_load", "heat_generation"):
            q = float(r["total_w"])
        elif r["type"] == "convection":
            q = -sum(r["h_w_m2k"] * a * 1e-6 * (np.mean([T[idx[g]] for g in nd]) - r["ambient_c"])
                     for nd, a in faces)
        elif r["type"] == "radiation":
            eps, F, ta = r["emissivity"], r["view_factor"], r["ambient_c"] + th.TABS
            q = -sum(eps * F * th.SIGMA_SI * a * 1e-6 * ((np.mean([T[idx[g]] for g in nd]) + th.TABS) ** 4 - ta ** 4)
                     for nd, a in faces)
        else:
            continue
        r["heat_w"] = round(float(q), 6)
        total += q
        bal.append(r)
    if steady:
        note = "正で流入。温度固定面の出入りは残りから求めた値"
        if any(r["type"] == "cavity_radiation" and r.get("view_factor_sum", {}).get("min", 1.0) < 0.99
               for r in info["regions"]):
            note += "。キャビティの開口から 0 K へ抜ける放射は入っていない（温度固定面の値はその分ずれる）"
        out["heat_balance_w"] = {"into_model_by_bc": round(float(total), 6),
                                 "through_fixed_temperature": round(-float(total), 6), "note": note}
    pts = []
    for p, (nid, xyz) in zip(response_points_mm or [], dy.nearest_nodes(cards, response_points_mm or [])):
        k = idx[nid]
        d = {"point_mm": p, "node": nid, "node_mm": xyz, "c": round(float(T[k]), 4)}
        if not steady:
            d["curve_s_c"] = _curve(times, Tall[:, k])
        pts.append(d)
    if pts:
        out["response_points"] = pts
    return out


def _cavity_check(dst: Path, regions: list[dict]) -> str | None:
    """キャビティ面ごとの形態係数の和（.OUT の SUM-J）を regions に入れる。1 を超える面があれば警告を返す。
    和は「面積×和」の列を自前の面積で割って出す（三角形の面ではソルバの「和」の列が面積を取り違えている）。"""
    regs = [r for r in regions if r["type"] == "cavity_radiation" and "chbdy" in r]
    path = dst.with_suffix(".OUT")
    if not regs or not path.exists():
        return None
    sums: dict[int, float] = {}
    with open(path, errors="replace") as f:     # 形態係数の表は面の数の 2 乗の行になるので 1 行ずつ読む
        for line in f:
            if "SUM-J" in line:
                p = line.split()     # 要素 ID、SUM-J、面積×和、和、（SHADES などの印）
                try:
                    sums[int(p[0])] = float(p[2])
                except (ValueError, IndexError):
                    pass
    worst = (0.0, None)
    for i, r in enumerate(regions):
        if not any(r is q for q in regs):
            continue
        a, b = r["chbdy"]
        area = r.pop("_cav_area", None) or []
        v = [sums[e] / ar for e, ar in zip(range(a, b + 1), area) if e in sums and ar > 0]
        if v:
            r["view_factor_sum"] = {"min": round(min(v), 4), "mean": round(float(np.mean(v)), 4),
                                    "max": round(max(v), 4)}
            if max(v) > worst[0]:
                worst = (max(v), i)
    if worst[0] > 1.01:
        return (f"形態係数の和が 1 を超える面がある（最大 {worst[0]:.3f}、boundary_conditions[{worst[1]}]）。"
                "物体の表と裏を両方キャビティに入れると、その物体による遮蔽がすり抜けることがある（ソルバの制限）")
    return None


async def heat_steady(deck_path: str, conductivity_w_mk: float, boundary_conditions: list[dict],
                      response_points_mm: list[list[float]] | None = None,
                      feature_angle_deg: float = 45.0) -> dict:
    dst, info = _heat_setup(deck_path, "heat", conductivity_w_mk, boundary_conditions, None, None,
                            feature_angle_deg)
    rep = await run_deck(str(dst), wait_seconds=3600)
    out: dict[str, Any] = {"deck": str(dst), "solution": info["solution"], "terminated": rep.get("terminated"),
                           "fatal_messages": rep.get("fatal_messages")}
    warn = [w for w in [await asyncio.to_thread(_cavity_check, dst, info["regions"])] if w]
    if rep.get("terminated") != "NORMALLY":
        out["regions"] = [{k: v for k, v in r.items() if not k.startswith("_")} for r in info["regions"]]
        if warn:
            out["warning"] = " / ".join(warn)
        return out
    log = dst.with_suffix(".LOG").read_text(errors="replace")
    if "E5074" in log or "E5078" in log:
        warn.insert(0, "非線形の反復が収束していない（E5074/E5078）。結果は信用できない")
    if warn:
        out["warning"] = " / ".join(warn)
    res = await asyncio.to_thread(_heat_results, dst, info, response_points_mm, True)
    out["regions"] = info["regions"]
    out.update(res)
    return out


heat_steady.__doc__ = """定常熱伝導解析（放射が無ければ線形、あれば非線形 SOL 153）。温度は ℃。
    deck_path は静解析デッキ（inventor_prepare_model の deck など。拘束は無視する）。""" + HEAT_BC_DOC + """
    - 返り値: 境界条件ごとの選んだ面の面積・熱量（キャビティ面は形態係数の和）、最高・最低温度（節点と位置）、
      最大熱流束、熱収支、指定点の温度
    """
mcp.tool()(heat_steady)


async def heat_transient(deck_path: str, conductivity_w_mk: float, specific_heat_j_kgk: float,
                         boundary_conditions: list[dict], end_time_s: float, dt_s: float,
                         initial_c: float = 20.0, output_every: int = 1,
                         response_points_mm: list[list[float]] | None = None,
                         feature_angle_deg: float = 45.0) -> dict:
    if specific_heat_j_kgk <= 0:
        raise ValueError("specific_heat_j_kgk（比熱 J/(kg·K)）が必要")
    tr = {"end_time_s": end_time_s, "dt_s": dt_s, "initial_c": initial_c, "output_every": output_every}
    dst, info = _heat_setup(deck_path, "heat_tr", conductivity_w_mk, boundary_conditions, specific_heat_j_kgk,
                            tr, feature_angle_deg)
    rep = await run_deck(str(dst), wait_seconds=7200)
    out: dict[str, Any] = {"deck": str(dst), "solution": info["solution"], "terminated": rep.get("terminated"),
                           "fatal_messages": rep.get("fatal_messages")}
    warn = [w for w in [await asyncio.to_thread(_cavity_check, dst, info["regions"])] if w]
    if rep.get("terminated") != "NORMALLY":
        out["regions"] = [{k: v for k, v in r.items() if not k.startswith("_")} for r in info["regions"]]
        if warn:
            out["warning"] = " / ".join(warn)
        return out
    log = dst.with_suffix(".LOG").read_text(errors="replace")
    if "E5074" in log or "E5078" in log:
        warn.insert(0, "非線形の反復が収束していない時刻がある（E5074/E5078）。dt_s を小さくして確かめる")
    if warn:
        out["warning"] = " / ".join(warn)
    res = await asyncio.to_thread(_heat_results, dst, info, response_points_mm, False)
    out["regions"] = info["regions"]
    out.update(res)
    return out


heat_transient.__doc__ = """非定常熱伝導解析（NONLINEAR TRANSIENT HEAT TRANSFER、SOL 159）。温度は ℃、時間は s。
    deck_path は静解析デッキ（inventor_prepare_model の deck など。拘束は無視する）。""" + HEAT_BC_DOC + """
    - specific_heat_j_kgk: 比熱 J/(kg·K)
    - end_time_s / dt_s: 解析時間と時間刻み（固定刻み）。output_every ステップごとに出力
    - initial_c: 初期温度（全節点）
    - 時間変化
      - 荷重（heat_flux / heat_load / heat_generation）に "time_profile": [[s, 倍率], ...]（例: ヒータの ON/OFF）
      - 温度固定の value_c、対流・放射の ambient_c の代わりに "profile_c": [[s, ℃], ...]（例: シュラウド温度）
      - 表の点の間は線形補間
    - 返り値: 最終時刻の最高・最低温度、全時刻での最高温度とその時刻、指定点の温度履歴 [[s, ℃], ...]
    """
mcp.tool()(heat_transient)


if __name__ == "__main__":
    mcp.run()
