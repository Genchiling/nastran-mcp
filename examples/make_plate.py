"""片持ち板（Al, 100x20x1 mm, CQUAD4）の静解析・モード解析デッキを作る。単位 mm-N-t-s。"""
from pathlib import Path

NX, NY, L, W = 20, 4, 100.0, 20.0
here = Path(__file__).parent


def bulk():
    lines = []
    nid = lambda i, j: j * (NX + 1) + i + 1
    for j in range(NY + 1):
        for i in range(NX + 1):
            lines.append(f"GRID,{nid(i, j)},,{L * i / NX:.4f},{W * j / NY:.4f},0.")
    eid = 1
    for j in range(NY):
        for i in range(NX):
            lines.append(f"CQUAD4,{eid},1,{nid(i, j)},{nid(i + 1, j)},{nid(i + 1, j + 1)},{nid(i, j + 1)}")
            eid += 1
    lines += ["PSHELL,1,1,1.0,1", "MAT1,1,70000.,,0.33,2.7-9",
              "SPC1,1,123456," + ",".join(str(nid(0, j)) for j in range(NY + 1))]
    return lines, [nid(NX, j) for j in range(NY + 1)]


b, tip = bulk()
static = ["SOL 101", "CEND", "TITLE = plate static", "DISPLACEMENT = ALL", "STRESS = ALL",
          "SPCFORCES = ALL", "SPC = 1", "LOAD = 2", "BEGIN BULK", *b,
          *[f"FORCE,2,{n},,{-10.0 / len(tip)},0.,0.,1." for n in tip], "ENDDATA"]
modal = ["SOL 103", "CEND", "TITLE = plate modal", "DISPLACEMENT = ALL", "SPC = 1",
         "METHOD = 10", "BEGIN BULK", *b, "EIGRL,10,,,5", "ENDDATA"]
(here / "plate_static.nas").write_text("\n".join(static) + "\n")
(here / "plate_modal.nas").write_text("\n".join(modal) + "\n")
print("ok")
