"""静解析デッキ（Inventor Nastran が出力したもの）を動的解析のデッキに書き換える。

- 形状・メッシュ・材料・拘束（SPC）はそのまま使い、荷重カードと Case Control を差し替える
- 拘束した節点を「基礎」とみなし、基礎加振は SPCD ＋ RLOAD1(TYPE=ACCE) の強制加速度で与える
- Inventor のデッキは PARAM,UNITS,CM（cm・g・s・dyn）。加速度の入力 1 g = 980.665 cm/s²
"""
from __future__ import annotations

import re
from pathlib import Path

from pyNastran.bdf.field_writer_8 import print_card_8

G_MM = 9806.65            # 1 g [mm/s²]
LOAD_CARDS = {"FORCE", "FORCE1", "FORCE2", "MOMENT", "MOMENT1", "MOMENT2", "PLOAD", "PLOAD1",
              "PLOAD2", "PLOAD4", "LOAD", "GRAV", "RFORCE", "TEMP", "TEMPD", "SPCD", "DLOAD",
              "RLOAD1", "RLOAD2", "TLOAD1", "TLOAD2", "EIGRL", "EIGR", "FREQ", "FREQ1", "FREQ2",
              "FREQ3", "FREQ4", "TABDMP1", "RANDPS", "TABRND1"}
SET_IDS = {"method": 9001, "freq": 9002, "sdamp": 9003, "dload": 9004, "spcd": 9005,
           "tabled": 9006, "random": 9007, "tabrnd": 9008, "spec": 9009, "spectab": 9010}


# ------------------------------------------------------------------ parse
def _card_name(line: str) -> str | None:
    if not line or line[0] in "$+* \t,":
        return None
    m = re.match(r"([A-Za-z][A-Za-z0-9]*)", line)
    return m.group(1).upper() if m else None


def split_deck(path: str | Path) -> tuple[list[str], list[list[str]]]:
    """(Case Control 部分の行, Bulk のカード（継続行を含む行のまとまり）のリスト)"""
    lines = Path(path).read_text(errors="replace").splitlines()
    i = next(k for k, l in enumerate(lines) if l.strip().upper().startswith("BEGIN BULK"))
    head, bulk = lines[:i], lines[i + 1:]
    cards: list[list[str]] = []
    for l in bulk:
        if l.strip().upper().startswith("ENDDATA"):
            break
        if l.startswith("$") or not l.strip():
            continue
        if _card_name(l) is None and cards:      # 継続行
            cards[-1].append(l)
        else:
            cards.append([l])
    return head, cards


def _fields(card: list[str]) -> list[str]:
    """小さい固定書式・大きい固定書式・自由書式のカードを欄のリストにする（継続欄は除く）。"""
    out: list[str] = []
    for k, l in enumerate(card):
        l = l.rstrip("\n")
        if "," in l:
            f = [x.strip() for x in l.split(",")]
            out += f[1:] if k else f
            continue
        large = (k == 0 and l[:8].rstrip().endswith("*")) or (k > 0 and l.startswith("*"))
        if large:
            body = [l[8 + 16 * j: 24 + 16 * j].strip() for j in range(4)]
        else:
            body = [l[8 + 8 * j: 16 + 8 * j].strip() for j in range(8)]
        out += ([l[:8].strip().rstrip("*")] if k == 0 else []) + body
    return out


def deck_units(cards: list[list[str]]) -> str:
    for c in cards:
        if _card_name(c[0]) == "PARAM":
            f = _fields(c)
            if len(f) > 2 and f[1].upper() == "UNITS":
                return f[2].upper()
    return "MM"


def base_grids(cards: list[list[str]], spc_id: int = 1) -> list[int]:
    """SPC1（拘束）に入っている節点。THRU にも対応。"""
    grids: list[int] = []
    for c in cards:
        if _card_name(c[0]) != "SPC1":
            continue
        f = [x for x in _fields(c) if x != ""]
        if int(f[1]) != spc_id:
            continue
        rest = f[3:]
        if len(rest) >= 3 and rest[1].upper() == "THRU":
            grids += list(range(int(rest[0]), int(rest[2]) + 1))
        else:
            grids += [int(x) for x in rest]
    return sorted(set(grids))


def grid_coords(cards: list[list[str]]) -> dict[int, tuple[float, float, float]]:
    """GRID / GRID* の座標（デッキ単位、基本座標系のみ想定）。"""
    out = {}
    for c in cards:
        if _card_name(c[0]) != "GRID":
            continue
        f = _fields(c)
        def num(x):
            x = x.strip()
            if not x:
                return 0.0
            x = re.sub(r"(?<=[0-9.])([+-])(\d+)$", r"e\1\2", x)   # 1.0+3 → 1.0e+3
            return float(x)
        out[int(f[1])] = (num(f[3]), num(f[4]), num(f[5]))
    return out


def nearest_nodes(cards, points_mm: list[list[float]]) -> list[tuple[int, list[float]]]:
    """点(mm) に最も近い節点（ID と座標 mm）。"""
    import numpy as np
    units = deck_units(cards)
    L = _scale(units)["length"]
    g = grid_coords(cards)
    ids = np.array(list(g.keys()))
    xyz = np.array(list(g.values())) * L
    out = []
    for p in points_mm:
        i = int(np.argmin(((xyz - np.asarray(p, float)) ** 2).sum(axis=1)))
        out.append((int(ids[i]), [round(float(v), 4) for v in xyz[i]]))
    return out


def _scale(units: str) -> dict:
    """デッキ単位 → mm・N・MPa への倍率。加速度の 1 g をデッキ単位で。"""
    if units == "CM":
        return {"length": 10.0, "g": 980.665, "stress": 1e-7}
    if units in ("M", "SI"):
        return {"length": 1000.0, "g": 9.80665, "stress": 1e-6}
    return {"length": 1.0, "g": G_MM, "stress": 1.0}


def _card(fields: list) -> str:
    return print_card_8(fields).rstrip("\n")


def _write(path: Path, sol: str, case: list[str], cards: list[list[str]], extra: list[str]) -> Path:
    keep = [c for c in cards if _card_name(c[0]) not in LOAD_CARDS]
    out = [f"SOL {sol}", "CEND", "ECHO = NONE", *case, "BEGIN BULK"]
    for c in keep:
        out += c
    out += extra + ["ENDDATA"]
    path.write_text("\n".join(out) + "\n")
    return path


def _eigrl(n_modes: int | None, f_max: float | None, f_min: float | None = None) -> str:
    return _card(["EIGRL", SET_IDS["method"], f_min, f_max, n_modes])


# ------------------------------------------------------------------ writers
def write_modal(src: str | Path, dst: str | Path, n_modes: int | None = 10,
                f_max: float | None = None) -> Path:
    """固有値解析（SOL 103）。拘束はそのまま。n_modes か f_max（Hz）の少なくとも一方。"""
    head, cards = split_deck(src)
    case = ["TITLE = MODAL", f"METHOD = {SET_IDS['method']}", "SPC = 1",
            "DISPLACEMENT(PLOT) = ALL", "SPCFORCES(PLOT) = ALL"]
    return _write(Path(dst), "103", case, cards, [_eigrl(n_modes, f_max)])


def _base_motion(cards, units, direction: str, amplitude_g: float) -> list[str]:
    """拘束節点に強制加速度（SPCD）。direction は X/Y/Z。"""
    comp = {"X": 1, "Y": 2, "Z": 3}[direction.upper()]
    a = amplitude_g * _scale(units)["g"]
    grids = base_grids(cards)
    if not grids:
        raise ValueError("SPC1（拘束）が無い。基礎になる面を拘束しておく")
    return [_card(["SPCD", SET_IDS["spcd"], g, comp, a]) for g in grids]


def _table(tid: int, kind: str, pts: list[tuple[float, float]], log: bool = False) -> str:
    fields: list = [kind, tid, "LOG" if log else "LINEAR", "LOG" if log else "LINEAR", None, None, None, None, None]
    for x, y in pts:
        fields += [float(x), float(y)]
    fields.append("ENDT")
    return _card(fields)


def _tabdmp1(zeta: float) -> str:
    """一定のモード減衰（臨界減衰比）。"""
    return _card(["TABDMP1", SET_IDS["sdamp"], "CRIT", None, None, None, None, None, None,
                  0.0, float(zeta), 1e5, float(zeta), "ENDT"])


def _freq_cards(f_min: float, f_max: float, n_log: int, damping_ratio: float = 0.02,
                n_cluster: int = 31) -> list[str]:
    """対数等間隔の周波数＋固有振動数まわりの細かい点（半値幅 2ζf の中に数点入るように）。"""
    spread = min(0.1, max(10 * damping_ratio, 0.02))
    return [_card(["FREQ2", SET_IDS["freq"], float(f_min), float(f_max), n_log]),
            _card(["FREQ4", SET_IDS["freq"], float(f_min), float(f_max), spread, n_cluster])]


def write_frequency_response(src: str | Path, dst: str | Path, direction: str,
                             profile_g: list[tuple[float, float]], damping_ratio: float = 0.02,
                             f_max_modes: float | None = None, n_freq: int = 200,
                             outputs: tuple[str, ...] = ("ACCELERATION", "DISPLACEMENT")) -> Path:
    """正弦波基礎加振（SOL 111、モード周波数応答）。profile_g: [(Hz, 加速度 g)]（片振幅）。"""
    head, cards = split_deck(src)
    units = deck_units(cards)
    f_lo, f_hi = profile_g[0][0], profile_g[-1][0]
    case = ["TITLE = SINE BASE EXCITATION", f"METHOD = {SET_IDS['method']}", "SPC = 1",
            f"FREQUENCY = {SET_IDS['freq']}", f"SDAMPING = {SET_IDS['sdamp']}", f"DLOAD = {SET_IDS['dload']}"]
    case += [f"{o}(PLOT,PHASE) = ALL" for o in outputs]
    extra = [_eigrl(None, f_max_modes or 2.0 * f_hi),
             *_freq_cards(f_lo, f_hi, n_freq, damping_ratio),
             _tabdmp1(damping_ratio),
             *_base_motion(cards, units, direction, 1.0),
             _card(["RLOAD1", SET_IDS["dload"], SET_IDS["spcd"], None, None, SET_IDS["tabled"], None, "ACCE"]),
             _table(SET_IDS["tabled"], "TABLED1", profile_g)]
    return _write(Path(dst), "111", case, cards, extra)


def write_random(src: str | Path, dst: str | Path, direction: str, psd_g2hz: list[tuple[float, float]],
                 damping_ratio: float = 0.02, n_freq: int = 200,
                 outputs: tuple[str, ...] = ("ACCELERATION", "DISPLACEMENT")) -> Path:
    """ランダム基礎加振（SOL 111 ＋ RANDPS）。psd_g2hz: [(Hz, g²/Hz)]（両対数で補間）。
    単位加振 1 g の周波数応答に入力 PSD を掛けて応答 PSD と RMS を出す。"""
    head, cards = split_deck(src)
    units = deck_units(cards)
    f_lo, f_hi = psd_g2hz[0][0], psd_g2hz[-1][0]
    case = ["TITLE = RANDOM BASE EXCITATION", f"METHOD = {SET_IDS['method']}", "SPC = 1",
            f"FREQUENCY = {SET_IDS['freq']}", f"SDAMPING = {SET_IDS['sdamp']}",
            f"DLOAD = {SET_IDS['dload']}", f"RANDOM = {SET_IDS['random']}"]
    case += [f"{o}(PLOT,PSDF) = ALL" for o in outputs]
    extra = [_eigrl(None, 2.0 * f_hi), *_freq_cards(f_lo, f_hi, n_freq), _tabdmp1(damping_ratio),
             *_base_motion(cards, units, direction, 1.0),
             _card(["RLOAD1", SET_IDS["dload"], SET_IDS["spcd"], None, None, SET_IDS["tabled"], None, "ACCE"]),
             _table(SET_IDS["tabled"], "TABLED1", [(0.0, 1.0), (1e5, 1.0)]),
             _card(["RANDPS", SET_IDS["random"], 1, 1, 1.0, 0.0, SET_IDS["tabrnd"]]),
             _table(SET_IDS["tabrnd"], "TABRND1", psd_g2hz, log=True)]
    return _write(Path(dst), "111", case, cards, extra)
