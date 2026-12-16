"""Inventor + Inventor Nastran アドインを COM / iLogic 経由で操作する。

Inventor Nastran の自動化 API（NINIlogic.InCadAddin）は Inventor のプロセス内でしか動かないので、
VB の iLogic ルールを生成し、iLogic アドインの RunExternalRule で実行する。
ルールの出力は一時ファイル経由で受け取る。

単位: Inventor 内部は cm。Inventor Nastran の API は SI（m, N, Pa, kg/m^3）。
このモジュールの公開関数は mm・N・MPa・kg/m^3 で受け取り、内部で換算する。
"""
from __future__ import annotations

import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pythoncom
import win32com.client

ILOGIC_ID = "{3BDD8D79-2179-4B11-8A5A-257B1C0263AC}"
NASTRAN_ADDIN_ID = "{4E5B55CA-564E-472F-8310-04F21EFC1399}"
NASTRAN_ROOT = Path(os.environ.get(
    "NASTRAN_DIR", r"C:\Program Files\Autodesk\Inventor Nastran 2026\Nastran")).parent
INCAD_SYSTEM = NASTRAN_ROOT / "In-CAD" / "System"
DEFAULT_ILOGIC_ADDIN_DIR = r"C:\Program Files\Autodesk\Inventor 2026\bin\iLogicAdd"

GEOM_TYPE = {"vertex": 0, "edge": 1, "face": 2}
# 生成した iLogic ルールの置き場所。iLogic の「信頼できるフォルダ」に入れておくと確認ダイアログが出ない
RULE_DIR = Path(os.environ.get("NASTRAN_MCP_RULE_DIR",
                               Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "nastran_mcp" / "rules"))

# ------------------------------------------------------------------ Inventor
def app(start: bool = True):
    pythoncom.CoInitialize()
    try:
        return win32com.client.GetActiveObject("Inventor.Application")
    except pythoncom.com_error:
        if not start:
            raise RuntimeError("Inventor が起動していない")
    a = win32com.client.Dispatch("Inventor.Application")
    a.Visible = True
    t0 = time.time()
    while not a.Ready and time.time() - t0 < 300:
        time.sleep(1)
    return a


def open_doc(path: str):
    a = app()
    p = str(Path(path).resolve())
    for i in range(1, a.Documents.Count + 1):
        d = a.Documents.Item(i)
        if os.path.normcase(d.FullFileName) == os.path.normcase(p):
            d.Activate()
            return d
    d = a.Documents.Open(p, True)
    d.Activate()
    return d


# ------------------------------------------------------------------ iLogic
RULE_HEAD = r'''AddReference "NINIlogic"
Imports System.Text
Imports System.Globalization

Sub Main()
    Dim OUT As String = "__OUT__"
    Dim log As New StringBuilder()
    Try
        Dim oDoc As Inventor.Document = ThisDoc.Document
        Dim oAddin As Inventor.ApplicationAddIn = ThisApplication.ApplicationAddIns.ItemById("__NASTRAN_ID__")
        If Not oAddin.Activated Then oAddin.Activate()
        Dim oEnv As Inventor.Environment = ThisApplication.UserInterfaceManager.Environments.Item("NEi:InCAD:Environment")
        oDoc.EnvironmentManager.SetCurrentEnvironment(oEnv)
        Dim AddinObj As New NINIlogic.InCadAddin
        Dim inv As CultureInfo = CultureInfo.InvariantCulture
'''

RULE_TAIL = r'''
    Catch ex As Exception
        log.AppendLine("ERROR" & vbTab & ex.ToString().Replace(vbCrLf, " | "))
    End Try
    System.IO.File.WriteAllText(OUT, log.ToString(), Encoding.UTF8)
End Sub
'''


def run_rule(doc, body: str, timeout_s: float = 600) -> list[str]:
    """body（VB 文）を iLogic で実行し、log に書かれた行を返す。"""
    a = app()
    il = a.ApplicationAddIns.ItemById(ILOGIC_ID)
    if not il.Activated:
        il.Activate()
    auto = il.Automation
    tmp = RULE_DIR
    tmp.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    out = tmp / f"out_{tag}.txt"
    rule = tmp / f"rule_{tag}.iLogicVb"
    code = (RULE_HEAD.replace("__OUT__", str(out)).replace("__NASTRAN_ID__", NASTRAN_ADDIN_ID)
            + body + RULE_TAIL)
    rule.write_text(code, encoding="utf-8-sig")
    fo = auto.FileOptions
    old = fo.AddinDirectory
    if os.path.normcase(old.rstrip("\\")) == os.path.normcase(str(INCAD_SYSTEM)):
        old = DEFAULT_ILOGIC_ADDIN_DIR       # 前回の実行が中断して戻せていない場合
    fo.AddinDirectory = str(INCAD_SYSTEM)      # AddReference "NINIlogic" の解決用。終わったら戻す
    try:
        auto.RunExternalRule(doc, str(rule))
    finally:
        fo.AddinDirectory = old
    t0 = time.time()
    while not out.exists() and time.time() - t0 < timeout_s:
        time.sleep(0.5)
    if not out.exists():
        raise RuntimeError(f"iLogic ルールの出力が無い（構文エラーの可能性）: {rule}")
    lines = out.read_text(encoding="utf-8-sig").splitlines()
    errs = [l for l in lines if l.startswith("ERROR")]
    if errs:
        raise RuntimeError("iLogic ルールでエラー:\n" + "\n".join(lines) + f"\n(rule: {rule})")
    out.unlink(missing_ok=True)
    rule.unlink(missing_ok=True)
    return lines


# ------------------------------------------------------------------ geometry
# 面の参照キー → Nastran の GeometryID。キーコンテキストはメッシュを一度切るまで -1 のまま
CTX_BODY = r"""
        Dim keyCtx As Integer = -1
        AddinObj.GetContextID(keyCtx)
        If keyCtx < 0 Then
            AddinObj.Run("<GenerateMesh/>")
            AddinObj.GetContextID(keyCtx)
        End If
"""

FACES_BODY = CTX_BODY + r"""
        For Each oBody As Inventor.SurfaceBody In oDoc.ComponentDefinition.SurfaceBodies
            For Each oFace As Inventor.Face In oBody.Faces
                Dim refKey() As Byte = New Byte() {}
                oFace.GetReferenceKey(refKey, keyCtx)
                Dim gid As Integer = -1
                Dim gtype As Integer = -1
                Dim comp As New StringBuilder(512)
                AddinObj.GetNastranEntityParams(oDoc.ReferenceKeyManager.KeyToString(refKey), gid, gtype, comp)
                Dim pt As Inventor.Point = oFace.PointOnFace
                Dim p() As Double = {pt.X, pt.Y, pt.Z}
                Dim n(2) As Double
                oFace.Evaluator.GetNormalAtPoint(p, n)
                Dim rb As Inventor.Box = oFace.Evaluator.RangeBox
                Dim vals() As Double = {oFace.Evaluator.Area, pt.X, pt.Y, pt.Z, n(0), n(1), n(2), rb.MinPoint.X, rb.MinPoint.Y, rb.MinPoint.Z, rb.MaxPoint.X, rb.MaxPoint.Y, rb.MaxPoint.Z}
                Dim sv As New System.Collections.Generic.List(Of String)
                For Each v As Double In vals
                    sv.Add(v.ToString("R", inv))
                Next
                log.AppendLine("FACE" & vbTab & gid & vbTab & gtype & vbTab & comp.ToString() & vbTab & oBody.Name & vbTab & CInt(oFace.SurfaceType) & vbTab & String.Join(vbTab, sv))
            Next
        Next
"""

SURFACE_TYPE = {5890: "plane", 5891: "cylinder", 5892: "cone", 5893: "sphere", 5894: "torus",
                5895: "bspline", 5889: "unknown"}


def list_faces(doc) -> list[dict]:
    """面ごとに Nastran の GeometryID・部品名・面積(mm²)・面上の点(mm)・法線・範囲(mm)。"""
    faces = []
    for l in run_rule(doc, FACES_BODY):
        f = l.split("\t")
        if f[0] != "FACE":
            continue
        v = [float(x) for x in f[6:]]
        faces.append({
            "geometry_id": int(f[1]), "component": f[3], "body": f[4],
            "surface": SURFACE_TYPE.get(int(f[5]), f[5]),
            "area_mm2": round(v[0] * 100, 4),
            "point_mm": [round(x * 10, 4) for x in v[1:4]],
            "normal": [round(x, 6) for x in v[4:7]],
            "range_mm": [[round(x * 10, 4) for x in v[7:10]], [round(x * 10, 4) for x in v[10:13]]],
        })
    return faces


def _locate_body(points_mm: list[list[float]]) -> str:
    """点(mm) に最も近い面を探して GeometryID を返す VB。"""
    rows = ", ".join("{%r, %r, %r}" % tuple(c / 10.0 for c in p) for p in points_mm)
    return CTX_BODY + f"""
        Dim pts(,) As Double = {{{rows}}}
        For i As Integer = 0 To pts.GetLength(0) - 1
            Dim p As Inventor.Point = ThisApplication.TransientGeometry.CreatePoint(pts(i, 0), pts(i, 1), pts(i, 2))
            Dim found As Boolean = False
            For Each oBody As Inventor.SurfaceBody In oDoc.ComponentDefinition.SurfaceBodies
                Dim o As Object = Nothing
                Try
                    o = oBody.LocateUsingPoint(Inventor.ObjectTypeEnum.kFaceObject, p, 0.001)
                Catch
                End Try
                If o Is Nothing Then Continue For
                Dim f As Inventor.Face = CType(o, Inventor.Face)
                Dim refKey() As Byte = New Byte() {{}}
                f.GetReferenceKey(refKey, keyCtx)
                Dim gid As Integer = -1
                Dim gtype As Integer = -1
                Dim comp As New StringBuilder(512)
                AddinObj.GetNastranEntityParams(oDoc.ReferenceKeyManager.KeyToString(refKey), gid, gtype, comp)
                log.AppendLine("PT" & vbTab & i & vbTab & gid & vbTab & comp.ToString())
                found = True
                Exit For
            Next
            If Not found Then log.AppendLine("PT" & vbTab & i & vbTab & "-1" & vbTab & "")
        Next
"""


def locate_faces(doc, points_mm: list[list[float]]) -> list[tuple[int, str]]:
    """点(mm) → (GeometryID, ComponentName)。面から 0.01 mm 以内の点を指定する。"""
    res: dict[int, tuple[int, str]] = {}
    for l in run_rule(doc, _locate_body(points_mm)):
        f = l.split("\t")
        if f[0] == "PT":
            res[int(f[1])] = (int(f[2]), f[3])
    out = [res.get(i, (-1, "")) for i in range(len(points_mm))]
    bad = [points_mm[i] for i, (g, _) in enumerate(out) if g < 0]
    if bad:
        raise ValueError(f"面が見つからない点(mm): {bad}（面上の点を指定する。list_faces で確認）")
    return out


# ------------------------------------------------------------------ commands
def _xml(tag: str, attrs: dict, children: list[tuple[str, dict]] | None = None) -> str:
    a = " ".join(f'{k}="{v}"' for k, v in attrs.items())
    if not children:
        return f"<{tag} {a}/>"
    inner = "".join(f"<{t} " + " ".join(f'{k}="{v}"' for k, v in c.items()) + "/>" for t, c in children)
    return f"<{tag} {a}>{inner}</{tag}>"


def _g(x: float) -> str:
    return repr(float(x))


def material_cmd(mid: int, m: dict) -> str:
    """m: name, E_MPa, nu, density_kg_m3, yield_MPa, tensile_MPa, alpha_per_K, k_W_mK, cp_J_kgK（SI に換算）"""
    return _xml("NewMaterial", {
        "Name": m.get("name", "Material"), "ID": mid, "Type": 0, "IdealisationIDList": "",
        "DENS": _g(m.get("density_kg_m3", 0)), "GE": 0, "REFT": 0,
        "EX": _g(m["E_MPa"] * 1e6), "GXY": 0, "NUXY": _g(m.get("nu", 0.3)),
        "ALPX": _g(m.get("alpha_per_K", 0)), "SIGXT": _g(m.get("tensile_MPa", 0) * 1e6), "SIGXC": 0,
        "SIGYLD": _g(m.get("yield_MPa", 0) * 1e6), "C": _g(m.get("cp_J_kgK", 0)), "KX": _g(m.get("k_W_mK", 0)),
        "FailureTheory_Type": 1, "HasConductivityTable": 0, "ConductivityTableID": 0,
        "HasYoungsModulusTable": 0, "YoungsModulusTableID": 0,   # 付けないと MATT1 が未定義テーブルを参照する
        "NonLinearType": 0, "SN_B": 0, "SN_Smu": 0, "SN_N0": 0, "SN_KF": 0, "SN_Be": 0, "SN_Se": 0,
        "EN_SF": 0, "EN_EF": 0, "EN_B": 0, "EN_C": 0, "HasPPFA": 0})


def solid_idealization_cmd(iid: int, mid: int, name: str = "Solid") -> str:
    # ドキュメントの綴り CoodinateSystemID でないと PSOLID の座標系が不定値になる
    return _xml("NewIdealization", {"Name": name, "ID": iid, "Type": 2, "AddToFEModel": 1, "Color": 11087083,
                                     "CoodinateSystemID": 0, "MaterialID": mid, "EntitiesCount": 0})


def mesh_cmd(size_mm: float, parabolic: bool = True, analysis_id: int = 1) -> str:
    return _xml("MeshModel", {
        "AnalysisID": analysis_id, "HasContiniousMeshing": 0, "HasMeshTable": 0,
        "ElementSize": _g(size_mm / 1000), "Tolerance": _g(size_mm / 1000 * 2e-5),
        "ElementOrder": 3 if parabolic else 2, "HasRefinmentRatio": 0, "RefinmentRatio": 0.6,
        "MinTriangleAngle": 0.349066, "MaxTriangleAngle": 0.523599, "MaxElementGrowthRate": 1.5,
        "SuppressShortFeature": 0.02, "MinFeatureAngle": 0.0349066, "HasProjectMidsideNodes": 0})


def _entities(ids: list[tuple[int, str]]) -> list[tuple[str, dict]]:
    return [(f"Entity{i + 1}", {"GeometryType": 2, "GeometryID": g, "ComponentName": c})
            for i, (g, c) in enumerate(ids)]


def constraint_cmd(cid: int, name: str, ids: list[tuple[int, str]], dofs: str = "123456") -> str:
    fl = {k: int(str(i) in dofs) for i, k in zip(range(1, 7), ("Tx", "Ty", "Tz", "Rx", "Ry", "Rz"))}
    return _xml("Constraint", {"Name": name, "ID": cid, "Type": 0, "CoordinateSystemID": 0, **fl,
                               "EntitiesCount": len(ids), "ArrowLength": 50, "ArrowColor": 14803200,
                               "DisplayDensity": 4, "SubcaseCount": 1, "Subcases": 1}, _entities(ids))


LOAD_FLAGS = {k: 0 for k in ("HasVariableLoad", "HasHeatGenTable", "HadConvCoeffTable", "HasRadTable",
                             "HasTransTable", "HasVelTransTable", "HasAccTransTable", "HasVelFreqTable",
                             "HasAccFreqTable", "HasFreqTable", "HasFreqPhaseTable", "HasAccFreqPhaseTable")}


def force_cmd(lid: int, name: str, ids: list[tuple[int, str]], fx=0.0, fy=0.0, fz=0.0) -> str:
    """面に合計 (fx, fy, fz) N の力。"""
    return _xml("Load", {"Name": name, "ID": lid, "Type": 0, "SubType": 0, "EntitiesCount": len(ids),
                         "Subcases": 1, "ArrowLength": 50, "ArrowColor": 65280, "DisplayDensity": 4,
                         "Direction": 0, "CoordinateSystemID": 0, "Display": 1,
                         "Fx": _g(fx), "Fy": _g(fy), "Fz": _g(fz), **LOAD_FLAGS}, _entities(ids))


def pressure_cmd(lid: int, name: str, ids: list[tuple[int, str]], pressure_mpa: float) -> str:
    """面に垂直な圧力（MPa、正で面を押す向き）。"""
    return _xml("Load", {"Name": name, "ID": lid, "Type": 2, "SubType": 0, "EntitiesCount": len(ids),
                         "Subcases": 1, "ArrowLength": 50, "ArrowColor": 65280, "DisplayDensity": 4,
                         "Direction": 1, "CoordinateSystemID": 0, "Display": 1,
                         "Magnitude": _g(pressure_mpa * 1e6), **LOAD_FLAGS}, _entities(ids))


def run_commands(doc, cmds: list[str]) -> list[int]:
    """InCadAddin.Run を順に呼び、戻り値（0 が成功）を返す。"""
    q = lambda c: c.replace('"', '""')
    body = "\n".join(f'        log.AppendLine("RUN" & vbTab & {i} & vbTab & AddinObj.Run("{q(c)}"))'
                     for i, c in enumerate(cmds))
    rc = {}
    for l in run_rule(doc, body):
        f = l.split("\t")
        if f[0] == "RUN":
            rc[int(f[1])] = int(f[2])
    return [rc.get(i, None) for i in range(len(cmds))]


# ------------------------------------------------------------------ prompts
PROMPT_KEY = r"Software\Autodesk\Autodesk Inventor Nastran 2026\NEiCAD\Solution Settings"


class quiet_solution_prompt:
    """自動実行中だけ「解析が完了しました」ダイアログ（警告があると出る）を止める。終わったら元に戻す。"""

    def __enter__(self):
        import winreg
        self.old = None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROMPT_KEY, 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                self.old = winreg.QueryValueEx(k, "PromptForSolutionComplete")
                winreg.SetValueEx(k, "PromptForSolutionComplete", 0, self.old[1], 0)
        except OSError:
            self.old = None
        return self

    def __exit__(self, *exc):
        import winreg
        if self.old is not None:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROMPT_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, "PromptForSolutionComplete", 0, self.old[1], self.old[0])
        return False


# ------------------------------------------------------------------ workflow
MAX_ITEMS = 20      # 作り直す前に消す荷重・拘束の ID 範囲


def fea_dir(part_path: str) -> Path:
    p = Path(part_path).resolve()
    return p.parent / p.stem / "InCAD" / "FEA"


def _wait_solution(folder: Path, t_start: float, timeout_s: float) -> Path | None:
    """FEA フォルダの .LOG に EXECUTION TERMINATED が出るまで待つ。"""
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        for log in folder.glob("*.LOG"):
            if log.stat().st_mtime >= t_start:
                txt = log.read_text(errors="replace")
                if "EXECUTION TERMINATED" in txt:
                    return log
        time.sleep(2)
    return None


def static_analysis(part_path: str, material: dict, mesh_size_mm: float, constraints: list[dict],
                    loads: list[dict], parabolic: bool = True, solve: bool = True,
                    timeout_s: float = 1800) -> dict:
    """部品に材料・メッシュ・拘束・荷重を設定し（既存の設定は作り直す）、解析 1（線形静解析）を解く。

    constraints: [{"name", "points_mm": [[x,y,z],...] または "face_ids": [...], "dofs": "123456"}]
    loads: [{"name", "type": "force"|"pressure", "points_mm"/"face_ids", "fx","fy","fz"(N) | "pressure_MPa"}]
    """
    doc = open_doc(part_path)
    # 1) 既存の荷重・拘束・要素特性・材料を消して作り直す（無い ID の削除はエラーコードが返るだけ）
    cmds = [f'<DeleteAnalysis ID="{i}"/>' for i in range(2, 6)]     # 解析 1 だけにして有効にする
    cmds += [f'<DeleteLoad ID="{i}"/>' for i in range(1, MAX_ITEMS + 1)]
    cmds += [f'<DeleteConstraint ID="{i}"/>' for i in range(1, MAX_ITEMS + 1)]
    cmds += ['<DeleteIdealization ID="1"/>'] + [f'<DeleteMaterial ID="{i}"/>' for i in range(1, 11)]
    cmds += [material_cmd(10, material), solid_idealization_cmd(1, 10, material.get("name", "Solid")),
             mesh_cmd(mesh_size_mm, parabolic), "<GenerateMesh/>"]
    rc = run_commands(doc, cmds)
    setup_rc = rc[-4:]
    if any(r != 0 for r in setup_rc):
        raise RuntimeError(f"材料・要素特性・メッシュの設定に失敗: 戻り値 {setup_rc}")

    # 2) 点 → 面 ID
    items = constraints + loads
    pts = [p for it in items for p in it.get("points_mm", [])]
    located = iter(locate_faces(doc, pts) if pts else [])
    comp_default = None
    resolved = []
    for it in items:
        ids = [next(located) for _ in it.get("points_mm", [])]
        if ids:
            comp_default = comp_default or ids[0][1]
        resolved.append(ids)
    for it, ids in zip(items, resolved):
        for g in it.get("face_ids", []):
            if comp_default is None:
                comp_default = list_faces(doc)[0]["component"]
            ids.append((int(g), comp_default))
        if not ids:
            raise ValueError(f"{it.get('name')}: points_mm か face_ids が必要")

    # 3) 拘束・荷重・実行
    cmds = []
    for i, (c, ids) in enumerate(zip(constraints, resolved[:len(constraints)]), 1):
        cmds.append(constraint_cmd(i, c.get("name", f"Constraint {i}"), ids, str(c.get("dofs", "123456"))))
    for i, (l, ids) in enumerate(zip(loads, resolved[len(constraints):]), 1):
        kind = l.get("type", "force")
        name = l.get("name", f"Load {i}")
        if kind == "force":
            cmds.append(force_cmd(i, name, ids, l.get("fx", 0), l.get("fy", 0), l.get("fz", 0)))
        elif kind == "pressure":
            cmds.append(pressure_cmd(i, name, ids, l["pressure_MPa"]))
        else:
            raise ValueError(f"未対応の荷重: {kind}")
    t_start = time.time()
    if solve:
        cmds.append("<RunAnalysis/>")
    with quiet_solution_prompt():
        rc = run_commands(doc, cmds)
        if any(r != 0 for r in rc):
            raise RuntimeError(f"拘束・荷重・実行コマンドに失敗: 戻り値 {rc}")
        result = {"part": str(Path(part_path).resolve()), "fea_dir": str(fea_dir(part_path)),
                  "faces": {it.get("name"): [g for g, _ in ids] for it, ids in zip(items, resolved)}}
        if not solve:
            return result
        log = _wait_solution(fea_dir(part_path), t_start - 1, timeout_s)
        time.sleep(3)          # 完了処理（結果の読み込み）が終わってから設定を戻す
    if log is None:
        result["status"] = "timeout"
        return result
    txt = log.read_text(errors="replace")
    result["status"] = "normal" if "TERMINATED NORMALLY" in txt else "error"
    result["deck"] = str(log.with_suffix(".nas"))
    result["fatal"] = [l.strip() for l in txt.splitlines() if re.search(r"FATAL ERROR \w+:", l)][:10]
    rsf = log.with_suffix(".RSF")
    if rsf.exists():
        result["rsf_summary_cgs"] = [l.strip() for l in rsf.read_text(errors="replace").splitlines()
                             if "MAXIMUM" in l and ("DISPLACEMENT" in l or "VON MISES" in l)]
    return result


def prepare_model(part_path: str, material: dict, mesh_size_mm: float, constraints: list[dict],
                  parabolic: bool = True, timeout_s: float = 1800) -> dict:
    """材料・メッシュ・拘束だけを設定し、Inventor にデッキ（静解析）を書き出させる。
    動的解析はこのデッキを書き換えて解く。荷重が無いと解析が通らないので、
    最初の拘束面にごく小さい力（1e-9 N）を置く（拘束面なので結果に影響しない）。"""
    if not constraints:
        raise ValueError("拘束（基礎）が必要")
    c0 = constraints[0]
    dummy = {"name": "dummy", "type": "force", "fz": 1e-9,
             **({"points_mm": c0["points_mm"][:1]} if c0.get("points_mm") else {"face_ids": c0["face_ids"][:1]})}
    return static_analysis(part_path, material, mesh_size_mm, constraints, [dummy], parabolic, True, timeout_s)
