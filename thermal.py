"""静解析デッキ（Inventor の出力など）を熱伝導解析のデッキに書き換える。

- メッシュ・材料（MAT1 の密度）はそのまま使い、熱伝導率などは MAT4 を同じ MID で足す
- 面は「面上の点」で選ぶ。境界の要素面のうち点に最も近いものから、折れ角が feature_angle 未満で
  つながる範囲を広げる（Inventor の B-rep 面とほぼ一致する。接線連続のフィレットはつながる）
- 境界条件
  - temperature: 温度固定（TEMPBC STAT、SPC で選ぶ）
  - heat_flux / heat_load: 面への熱流束（QBDY1、CHBDYG）。heat_load は面全体の W を面積で割る
  - convection: 対流（CONV＋PCONV＋MAT4 の H、周囲温度は温度固定の補助節点）
  - radiation: 放射（RADBC＋RADM、PARAM SIGMA・TABS）。非線形になるので SOL 153 で解く
  - heat_generation: 全体の発熱（QVOL、W を体積で割る）
- 入力は SI（W、W/m²、W/(m·K)、J/(kg·K)、℃）。デッキ単位への換算は _units
"""
from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

import numpy as np

import dynamics as dy

SIGMA_SI = 5.670374419e-8
TABS = 273.15
CAVITY_GROUND = 1e-6   # キャビティ面から 0 K への形態係数（定常の収束用）
VIEW3D_RECURSION = 16
IDS = {"tempbc": 9101, "load": 9102, "nlparm": 9103, "tstep": 9104, "tinit": 9105,
       "dload": 9106, "pconv": 9200, "radm": 9300, "hmat": 9400}

# 要素の隅節点数と、中間節点の並び（辺）
SOLIDS = {
    "CTETRA": (4, [(0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3)],
               [(0, 1, 2), (0, 1, 3), (1, 2, 3), (0, 2, 3)]),
    "CPENTA": (6, [(0, 1), (1, 2), (2, 0), (0, 3), (1, 4), (2, 5), (3, 4), (4, 5), (5, 3)],
               [(0, 1, 2), (3, 4, 5), (0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5)]),
    "CHEXA": (8, [(0, 1), (1, 2), (2, 3), (3, 0), (0, 4), (1, 5), (2, 6), (3, 7), (4, 5), (5, 6), (6, 7), (7, 4)],
              [(0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]),
}
SHELLS = {"CTRIA3": 3, "CTRIA6": 3, "CQUAD4": 4, "CQUAD8": 4, "CTRIAR": 3, "CQUADR": 4}


def _units(units: str) -> dict:
    """SI → デッキ単位の倍率。E: エネルギー[J]、L: 長さ[m]、M: 質量[kg]（時間は s）。"""
    E, L, M = {"CM": (1e-7, 1e-2, 1e-3), "MM": (1e-3, 1e-3, 1e3)}.get(units, (1.0, 1.0, 1.0))
    return {"k": L / E, "flux": L * L / E, "qvol": L ** 3 / E, "power": 1 / E, "cp": M / E,
            "sigma": SIGMA_SI * L * L / E, "length_mm": L * 1e3}


# ------------------------------------------------------------------ mesh
def _flip(nodes: list[int]) -> list[int]:
    """要素面の節点の並びを裏返す（隅 a,b,c,(d) → a,(d),c,b、中間節点も対応させる）。"""
    nc = 4 if len(nodes) in (4, 8) else 3
    c, m = nodes[:nc], nodes[nc:]
    return [c[0]] + c[1:][::-1] + m[::-1]


class Mesh:
    def __init__(self, cards):
        self.cards = cards
        self.units = dy.deck_units(cards)
        self.xyz = dy.grid_coords(cards)
        self.elems: list[tuple[int, str, list[int], int]] = []   # (eid, type, nodes, pid)
        for c in cards:
            name = dy._card_name(c[0])
            if name in SOLIDS or name in SHELLS:
                f = [x for x in dy._fields(c)]
                ids = [int(x) for x in f[3:] if x.strip()]
                self.elems.append((int(f[1]), name, ids, int(f[2])))
        self._faces = None

    def max_eid(self) -> int:
        return dy._max_id(self.cards, set(SOLIDS) | set(SHELLS) | {"CBAR", "CBEAM", "CROD", "CONM2", "RBE2",
                                                                    "RBE3", "CELAS1", "CELAS2", "CBUSH", "CHBDYG"})

    def max_grid(self) -> int:
        return max(self.xyz)

    def boundary_faces(self) -> list[dict]:
        """境界の要素面: {"nodes": [隅..., 中間...], "c": 重心(mm), "n": 法線, "a": 面積(mm²)}"""
        if self._faces is not None:
            return self._faces
        L = _units(self.units)["length_mm"]
        count: dict[frozenset, list] = defaultdict(list)
        cen: dict[frozenset, np.ndarray] = {}
        for eid, name, nodes, _ in self.elems:
            if name in SHELLS:
                nc = SHELLS[name]
                count[("S", eid)].append(nodes[:nc] + nodes[nc:2 * nc])
                continue
            nc, edges, faces = SOLIDS[name]
            corner = nodes[:nc]
            mid = {}
            if len(nodes) >= nc + len(edges):
                for (a, b), m in zip(edges, nodes[nc:nc + len(edges)]):
                    mid[frozenset((a, b))] = m
            for fc in faces:
                cn = [corner[i] for i in fc]
                mids = [mid[frozenset((fc[i], fc[(i + 1) % len(fc)]))] for i in range(len(fc))] if mid else []
                count[frozenset(cn)].append(cn + mids)
                cen[frozenset(cn)] = np.mean([self.xyz[g] for g in corner], axis=0) * L
        out = []
        for key, lst in count.items():
            if len(lst) != 1:
                continue
            nodes = lst[0]
            nc = 4 if len(nodes) in (4, 8) else 3
            p = np.array([self.xyz[g] for g in nodes[:nc]]) * L
            if nc == 3:
                n = np.cross(p[1] - p[0], p[2] - p[0])
            else:
                n = np.cross(p[2] - p[0], p[3] - p[1])
            a = float(np.linalg.norm(n)) / 2
            if key in cen and np.dot(n, p.mean(axis=0) - cen[key]) < 0:   # ソリッドは外向きにそろえる
                n = -n
                nodes = _flip(nodes)    # CHBDYG は節点の右ねじの向きが表面（放射する側）
            out.append({"nodes": nodes, "c": p.mean(axis=0), "n": n / (2 * a) if a else n, "a": a})
        self._faces = out
        return out

    def select_faces(self, point_mm, feature_angle: float = 45.0) -> list[int]:
        """点に最も近い境界要素面から、折れ角 feature_angle 未満でつながる範囲（インデックス）。"""
        faces = self.boundary_faces()
        C = np.array([f["c"] for f in faces])
        start = int(np.argmin(((C - np.asarray(point_mm, float)) ** 2).sum(axis=1)))
        edge_map: dict[frozenset, list[int]] = defaultdict(list)
        for i, f in enumerate(faces):
            nc = 4 if len(f["nodes"]) in (4, 8) else 3
            cn = f["nodes"][:nc]
            for k in range(nc):
                edge_map[frozenset((cn[k], cn[(k + 1) % nc]))].append(i)
        cos_lim = math.cos(math.radians(feature_angle))
        seen = {start}
        stack = [start]
        while stack:
            i = stack.pop()
            f = faces[i]
            nc = 4 if len(f["nodes"]) in (4, 8) else 3
            cn = f["nodes"][:nc]
            for k in range(nc):
                for j in edge_map[frozenset((cn[k], cn[(k + 1) % nc]))]:
                    if j in seen:
                        continue
                    # シェルは表裏の向きが揃わないことがあるので絶対値、ソリッドは向きを見る
                    d = float(np.dot(f["n"], faces[j]["n"]))
                    if (abs(d) if self.is_shell else d) >= cos_lim:
                        seen.add(j)
                        stack.append(j)
        return sorted(seen)

    @property
    def is_shell(self) -> bool:
        return any(name in SHELLS for _, name, _, _ in self.elems)

    def volume_mm3(self) -> float:
        """ソリッドは隅節点の四面体分割、シェルは面積×板厚（PSHELL の T）。"""
        L = _units(self.units)["length_mm"]
        thick = {}
        for c in self.cards:
            if dy._card_name(c[0]) == "PSHELL":
                f = dy._fields(c)
                thick[int(f[1])] = dy._num(f[3]) if f[3].strip() else 0.0
        split = {"CTETRA": [(0, 1, 2, 3)],
                 "CPENTA": [(0, 1, 2, 3), (1, 2, 3, 4), (2, 3, 4, 5)],
                 "CHEXA": [(0, 1, 3, 4), (1, 2, 3, 6), (1, 4, 5, 6), (3, 4, 6, 7), (1, 3, 4, 6)]}
        v = 0.0
        for eid, name, nodes, pid in self.elems:
            p = np.array([self.xyz[g] for g in nodes]) * L
            if name in SHELLS:
                nc = SHELLS[name]
                q = p[:nc]
                a = (np.linalg.norm(np.cross(q[1] - q[0], q[2] - q[0])) if nc == 3
                     else np.linalg.norm(np.cross(q[2] - q[0], q[3] - q[1]))) / 2
                v += a * thick.get(pid, 0.0) * L
            else:
                for t in split[name]:
                    a, b, c_, d = (p[i] for i in t)
                    v += abs(np.dot(b - a, np.cross(c_ - a, d - a))) / 6
        return float(v)


# ------------------------------------------------------------------ writer
def write_heat(src, dst, conductivity: float, bcs: list[dict], specific_heat: float | None = None,
               transient: dict | None = None, feature_angle: float = 45.0) -> dict:
    """熱伝導解析のデッキを書く。transient=None なら定常。
    transient: {"end_time_s", "dt_s", "initial_c", "output_every"}
    非定常では、荷重（heat_flux / heat_load / heat_generation）に "time_profile": [[s, 倍率], ...]、
    温度（temperature の value_c、convection / radiation の ambient_c）に "profile_c": [[s, ℃], ...] を付けられる
    戻り値: {"deck", "solution", "regions": [{bc, faces, area_mm2, ...}], "ambient_grids": {...}}"""
    head, cards = dy.split_deck(src)
    mesh = Mesh(cards)
    u = _units(mesh.units)
    eid = mesh.max_eid() + 1
    gid = mesh.max_grid() + 1
    extra: list[str] = []
    regions = []
    tempbc: dict[float, list[int]] = defaultdict(list)
    loads = False
    nonlinear = transient is not None
    radm_id = IDS["radm"]
    conv_id = IDS["pconv"]
    ambient: dict[str, int] = {}
    tloads: list[int] = []      # 非定常の TLOAD1 の ID
    n_dyn = 0
    cavities: dict[int, bool] = {}   # キャビティ ID → 第三の面による遮蔽を計算するか
    cavity_faces: list[int] = []     # キャビティに入れた CHBDYG
    view_id = 9900

    def table(points) -> int:
        """時間の表（TABLED1）を作って ID を返す。"""
        nonlocal n_dyn
        tid = 9700 + n_dyn
        pts = sorted((float(t), float(v)) for t, v in points)
        if len(pts) == 1:
            pts = [pts[0], (pts[0][0] + 1e9, pts[0][1])]
        extra.append(dy._table(tid, "TABLED1", pts))
        return tid

    def tload(excite: int, points) -> None:
        nonlocal n_dyn
        tl = 9600 + n_dyn
        extra.append(dy._card(["TLOAD1", tl, excite, None, 0, table(points)]))
        tloads.append(tl)
        n_dyn += 1

    def fixed(nodes: list[int], b: dict, key: str, lead: float = 0.0) -> None:
        """温度を決める節点。profile_c があれば時間変化（TEMPBC TRAN）、無ければ一定（STAT）。"""
        if b.get("profile_c"):
            if transient is None:
                raise ValueError("profile_c は非定常（heat_transient）だけで使える")
            sid = 9800 + n_dyn
            extra.extend(dy._card(["TEMPBC", sid, "TRAN", 1.0, g]) for g in nodes)
            # lead: 表を前にずらす時間（対流の周囲温度は 1 ステップ遅れて効くので dt）
            tload(sid, [(float(t) - lead, v) for t, v in b["profile_c"]])
        else:
            tempbc[float(b[key])] += nodes

    def amb_grid(b: dict, lead: float = 0.0) -> int:
        nonlocal gid
        k = str(b["ambient_c"]) if not b.get("profile_c") else f"profile{gid}"
        if k not in ambient:
            ambient[k] = gid
            extra.append(dy._card(["GRID", gid, None, 0.0, 0.0, 0.0]))
            fixed([gid], b, "ambient_c", lead)
            gid += 1
        return ambient[k]

    def load_sid(b: dict) -> int:
        """荷重の set ID。定常は全部 1 つ、非定常は条件ごとに分けて TLOAD1 を付ける。"""
        if transient is None:
            return IDS["load"]
        sid = 9500 + n_dyn
        tload(sid, b.get("time_profile") or [(0.0, 1.0), (1e9, 1.0)])
        return sid

    faces_all = mesh.boundary_faces() if any(b.get("faces") for b in bcs) else []
    for b in bcs:
        kind = b["type"]
        sel: list[int] = []
        for p in b.get("faces", []):
            sel += mesh.select_faces(p, b.get("feature_angle", feature_angle))
        sel = sorted(set(sel))
        area = sum(faces_all[i]["a"] for i in sel)
        reg = {"type": kind, "n_faces": len(sel), "area_mm2": round(area, 4),
               "_faces": [(faces_all[i]["nodes"], faces_all[i]["a"]) for i in sel]}   # 熱収支の計算用
        if kind == "temperature":
            nodes = sorted({g for i in sel for g in faces_all[i]["nodes"]})
            fixed(nodes, b, "value_c")
            reg.update({"n_nodes": len(nodes), "value_c": b.get("value_c"), "profile_c": b.get("profile_c")})
        elif kind == "heat_generation":
            vol = mesh.volume_mm3()
            q = (b["w"] / (vol * 1e-9)) if "w" in b else b["w_m3"]
            ids = [e[0] for e in mesh.elems]
            extra.append(dy._card(["QVOL", load_sid(b), q * u["qvol"], *ids]))
            reg.update({"volume_mm3": round(vol, 3), "w_m3": q, "total_w": q * vol * 1e-9,
                        "time_profile": b.get("time_profile")})
            loads = True
        else:
            if not sel:
                raise ValueError(f"{kind}: faces（面上の点 mm）が必要")
            radmid = iview = None
            if kind == "cavity_radiation":
                if b.get("ambient_c") is not None or b.get("profile_c"):
                    # 周囲の要素（RADCAV の ELEAMB）は、このソルバでは周囲温度に張りついて使えない
                    raise ValueError("cavity_radiation は周囲温度を取らない（キャビティの外へ抜ける分は 0 K へ）。"
                                     "周囲の温度が要るときは、囲う面（シュラウドなど）もモデルに入れて温度を固定する")
                icav = int(b.get("cavity", 1))
                cavities[icav] = cavities.get(icav, True) and bool(b.get("shadow", True))
                iview = view_id
                extra.append(dy._card(["VIEW", view_id, icav, b.get("shade", "BOTH").upper()]))
                view_id += 1
            if kind in ("radiation", "cavity_radiation"):
                radmid = radm_id
                extra.append(dy._card(["RADM", radm_id, float(b.get("absorptivity", b["emissivity"])),
                                       float(b["emissivity"])]))
                radm_id += 1
                nonlinear = True
            first = eid
            for i in sel:
                nd = faces_all[i]["nodes"]
                if kind == "cavity_radiation" and mesh.is_shell:
                    # シェルは表裏が決まらないので、放射する側の点 facing_point_mm で向きを決める
                    fp = b.get("facing_point_mm")
                    if fp is None:
                        raise ValueError("シェルのキャビティ放射には facing_point_mm（放射する側の点）が要る")
                    if np.dot(faces_all[i]["n"], np.asarray(fp, float) - faces_all[i]["c"]) < 0:
                        nd = _flip(nd)
                typ = {3: "AREA3", 4: "AREA4", 6: "AREA6", 8: "AREA8"}[len(nd)]
                # 欄 5 が IVIEW、欄 7 が RADMID（MSC の IVIEWF・RADMIDF と同じ位置）。表面は節点の右ねじの向き
                extra.append(dy._card(["CHBDYG", eid, None, typ, iview, None, radmid, None, None, *nd]))
                eid += 1
            hb = list(range(first, eid))
            reg["chbdy"] = [first, eid - 1]
            if kind == "cavity_radiation":
                cavity_faces.extend(hb)
            if kind in ("heat_flux", "heat_load"):
                q = b["w_m2"] if kind == "heat_flux" else b["w"] / (area * 1e-6)
                sid = load_sid(b)
                extra += [dy._card(["QBDY1", sid, q * u["flux"], h]) for h in hb]
                reg.update({"w_m2": q, "total_w": q * area * 1e-6, "time_profile": b.get("time_profile")})
                loads = True
            elif kind == "convection":
                ta = amb_grid(b, float(transient["dt_s"]) if transient else 0.0)
                extra.append(dy._card(["MAT4", IDS["hmat"] + conv_id - IDS["pconv"], 1.0, None, None,
                                       float(b["h_w_m2k"]) * u["flux"]]))
                extra.append(dy._card(["PCONV", conv_id, IDS["hmat"] + conv_id - IDS["pconv"]]))
                extra += [dy._card(["CONV", h, conv_id, None, None, ta]) for h in hb]
                conv_id += 1
                reg.update({"h_w_m2k": b["h_w_m2k"], "ambient_c": b.get("ambient_c"), "profile_c": b.get("profile_c")})
            elif kind == "radiation":
                ta = amb_grid(b)
                extra += [dy._card(["RADBC", ta, float(b.get("view_factor", 1.0)), None, h]) for h in hb]
                reg.update({"emissivity": b["emissivity"], "ambient_c": b.get("ambient_c"), "profile_c": b.get("profile_c"),
                            "view_factor": b.get("view_factor", 1.0)})
            elif kind == "cavity_radiation":
                reg.update({"cavity": icav, "emissivity": b["emissivity"], "absorptivity": b.get("absorptivity"),
                            "_cav_area": [faces_all[i]["a"] / u["length_mm"] ** 2 for i in sel]})  # デッキ単位
            else:
                raise ValueError(f"未対応の境界条件: {kind}")
        regions.append(reg)

    # キャビティ（VIEW で面をまとめ、RADCAV・RADSET で有効にする）。開口から抜ける分は 0 K へ
    for icav, shadow in cavities.items():
        extra.append(dy._card(["RADCAV", icav, None, "YES" if shadow else "NO"]))
        # 形態係数の適応積分の再帰上限（既定 8）。近い面（隅で接する三角形など）は 8 では収束せず G3040 になる
        extra.append(dy._card(["VIEW3D", icav, VIEW3D_RECURSION, VIEW3D_RECURSION]))
    if cavities:
        extra.append(dy._card(["RADSET", *sorted(cavities)]))
        if transient is None:
            # キャビティ放射だけでつながる物体があると、定常の反復が特異（E5049）になって止まる（E5076）。
            # 0 K へのごく弱い放射（F = 1e-6、放射量の 1e-6 倍）を足すと解ける
            g0 = amb_grid({"ambient_c": -TABS})
            extra += [dy._card(["RADBC", g0, CAVITY_GROUND, None, h]) for h in cavity_faces]

    if not tempbc and not ambient and transient is None:
        raise ValueError("定常解析には温度固定・対流・放射のどれかが要る（温度が決まらない）")
    for t, nodes in tempbc.items():
        nodes = sorted(set(nodes))
        extra += [dy._card(["TEMPBC", IDS["tempbc"], "STAT", t, g]) for g in nodes]

    # 熱伝導率・比熱（MAT1 と同じ MID に MAT4。密度は MAT1 のもの）
    for c in cards:
        if dy._card_name(c[0]) == "MAT1":
            f = dy._fields(c)
            rho = dy._num(f[5]) if len(f) > 5 and f[5].strip() else None
            cp = specific_heat * u["cp"] if specific_heat else None
            extra.append(dy._card(["MAT4", int(f[1]), conductivity * u["k"], cp, rho]))
    if any(r["type"] in ("radiation", "cavity_radiation") for r in regions):
        nonlinear = True
        extra += [f"PARAM,SIGMA,{u['sigma']:.6E}", f"PARAM,TABS,{TABS}"]

    case = ["TITLE = HEAT TRANSFER", "THERMAL(PLOT) = ALL", "FLUX(PLOT) = ALL", "SPCFORCES(PLOT) = ALL"]
    if tempbc:
        case.insert(1, f"SPC = {IDS['tempbc']}")
    if transient is not None:
        sol = "NONLINEAR TRANSIENT HEAT TRANSFER"
        dt = float(transient["dt_s"])
        n = max(1, int(round(float(transient["end_time_s"]) / dt)) - 1)   # t=0 もステップ 1 に数えるので 1 つ減らす
        # 初期温度は IC＋TEMPD（TEMPERATURE(INITIAL) は T2266 になる）。
        # 熱流束（OEF1X）は時刻 2 以降を pyNastran が読めないので出さない
        case = [c for c in case if not c.startswith(("FLUX", "SPCFORCES"))]
        case += [f"TSTEPNL = {IDS['tstep']}", f"IC = {IDS['tinit']}"]
        extra += [dy._card(["TSTEPNL", IDS["tstep"], n, dt, int(transient.get("output_every", 1)), "TSTEP"]),
                  dy._card(["TEMPD", IDS["tinit"], float(transient["initial_c"])])]
        if tloads:
            case.append(f"DLOAD = {IDS['dload']}")
            fl: list = ["DLOAD", IDS["dload"], 1.0]
            for t in tloads:
                fl += [1.0, t]
            extra.append(dy._card(fl))
    elif nonlinear:
        sol = "NONLINEAR STEADY STATE HEAT TRANSFER"
        case.append(f"NLPARM = {IDS['nlparm']}")
        extra.append(dy._card(["NLPARM", IDS["nlparm"]]))
        if any(r["type"] in ("radiation", "cavity_radiation") for r in regions):
            # 放射の反復の出発点（周囲温度と固定温度の平均。どちらも無ければ 20 ℃）
            ts = [r[k] for r in regions for k in ("ambient_c", "value_c") if r.get(k) is not None]
            t0 = np.mean(ts) if ts else 20.0
            case.append(f"TEMPERATURE(INITIAL) = {IDS['tinit']}")
            extra.append(dy._card(["TEMPD", IDS["tinit"], float(t0)]))
    else:
        sol = "LINEAR STEADY STATE HEAT TRANSFER"
    if loads and transient is None:
        case.insert(1, f"LOAD = {IDS['load']}")
    dy._write(Path(dst), sol, case, cards, extra)
    return {"deck": str(dst), "solution": sol, "regions": regions,
            "ambient_grids": {str(t): g for t, g in ambient.items()}}
