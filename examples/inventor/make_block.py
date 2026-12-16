"""Inventor で 100x20x10 mm のブロック部品を作って保存する（テスト用）。Inventor 内部単位は cm。"""
import sys
from pathlib import Path
import win32com.client

out = Path(__file__).with_name("block.ipt")
app = win32com.client.GetActiveObject("Inventor.Application")
doc = app.Documents.Add(12290)                    # kPartDocumentObject
cd = doc.ComponentDefinition
tg = app.TransientGeometry
sk = cd.Sketches.Add(cd.WorkPlanes.Item(3))       # XY 平面
sk.SketchLines.AddAsTwoPointRectangle(tg.CreatePoint2d(0, 0), tg.CreatePoint2d(10, 2))
prof = sk.Profiles.AddForSolid()
ext = cd.Features.ExtrudeFeatures
ext.AddByDistanceExtent(prof, 1.0, 20993, 20481)  # 1 cm, 正方向, 結合
doc.SaveAs(str(out), False)
print(out, "faces:", cd.SurfaceBodies.Item(1).Faces.Count, "vol cm3:", cd.MassProperties.Volume)
