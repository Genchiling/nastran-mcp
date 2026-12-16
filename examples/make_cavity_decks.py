"""キャビティ放射（面どうしの放射）の確認用デッキを examples/cavity/ に作る。単位は mm・t・s、Al。

- box.nas: 中空の箱（外 0..120、壁 10）の中に立方体（40..80）。CHEXA
    heat_steady(box.nas, 167, [
      {"type": "temperature", "faces": 箱の外 6 面, "value_c": 20},
      {"type": "cavity_radiation", "faces": 箱の内 6 面, "emissivity": 1.0},
      {"type": "cavity_radiation", "faces": 立方体の 6 面, "emissivity": 0.8},
      {"type": "heat_load", "faces": [[40, 60, 60]], "w": 10}])
- plates.nas: 板 A（100×100、z −10..0）、遮蔽板 C（130×130、z 20..30、ずらして置く）、板 B（z 50..60）。CHEXA
    A の下面を 200 ℃、A の上面・C の下面・B の下面を cavity_radiation（ε = 1）、B の上面に 1 W
- shells.nas: 平行な 2 枚のシェル（100×100、z = 0 と 50、CQUAD4 板厚 1）
    z = 0 を 200 ℃、両方を cavity_radiation（facing_point_mm = [50, 50, 25]）
"""
from pathlib import Path

from pyNastran.bdf.field_writer_8 import print_card_8

OUT = Path(__file__).parent / "cavity"


def hexmesh(cells, h, nid0, eid0, origin):
    """格子 (i, j, k) の集合を一辺 h の CHEXA にする。"""
    nodes: dict = {}
    lines = []

    def nid(*key):
        return nodes.setdefault(key, nid0 + len(nodes))

    for e, (i, j, k) in enumerate(sorted(cells)):
        ns = [nid(i, j, k), nid(i + 1, j, k), nid(i + 1, j + 1, k), nid(i, j + 1, k),
              nid(i, j, k + 1), nid(i + 1, j, k + 1), nid(i + 1, j + 1, k + 1), nid(i, j + 1, k + 1)]
        lines.append(print_card_8(["CHEXA", eid0 + e, 1, *ns]))
    for (i, j, k), n in nodes.items():
        lines.append(print_card_8(["GRID", n, None, origin[0] + i * h, origin[1] + j * h, origin[2] + k * h]))
    return lines, nid0 + len(nodes), eid0 + len(cells)


def deck(name, lines, prop="PSOLID,1,1"):
    head = ["SOL 101", "CEND", "BEGIN BULK", "MAT1,1,70000.,,0.33,2.7-9", prop]
    (OUT / name).write_text("\n".join(head + [l.rstrip("\n") for l in lines] + ["ENDDATA"]) + "\n")


def main():
    OUT.mkdir(exist_ok=True)
    box = {(i, j, k) for i in range(12) for j in range(12) for k in range(12)
           if not (1 <= i <= 10 and 1 <= j <= 10 and 1 <= k <= 10)}
    cube = {(i, j, k) for i in range(4) for j in range(4) for k in range(4)}
    a, n, e = hexmesh(box, 10.0, 1, 1, (0.0, 0.0, 0.0))
    b, n, e = hexmesh(cube, 10.0, n, e, (40.0, 40.0, 40.0))
    deck("box.nas", a + b)

    plate = {(i, j, 0) for i in range(10) for j in range(10)}
    big = {(i, j, 0) for i in range(13) for j in range(13)}
    a, n, e = hexmesh(plate, 10.0, 1, 1, (0.0, 0.0, -10.0))
    c, n, e = hexmesh(big, 10.0, n, e, (-13.7, -13.7, 20.0))     # 辺が A・B とそろわないようにずらす
    b, n, e = hexmesh(plate, 10.0, n, e, (0.0, 0.0, 50.0))
    deck("plates.nas", a + c + b)

    lines, nid, eid = [], 1, 1
    for z in (0.0, 50.0):
        g0 = nid
        for j in range(11):
            for i in range(11):
                lines.append(print_card_8(["GRID", nid, None, i * 10.0, j * 10.0, z]))
                nid += 1
        for j in range(10):
            for i in range(10):
                g = g0 + j * 11 + i
                lines.append(print_card_8(["CQUAD4", eid, 1, g, g + 1, g + 12, g + 11]))
                eid += 1
    deck("shells.nas", lines, "PSHELL,1,1,1.,1")
    print("wrote", *sorted(p.name for p in OUT.glob("*.nas")))


if __name__ == "__main__":
    main()
