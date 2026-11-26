import sys, FreeCAD, Part
print("FreeCAD", ".".join(FreeCAD.Version()[:3]), "build", FreeCAD.Version()[3])
print("python", sys.version.split()[0])
doc = FreeCAD.newDocument("T")
cyl = doc.addObject("Part::Cylinder", "Hub")
cyl.Radius = 250; cyl.Height = 120
doc.recompute()
s = cyl.Shape
print("valid", s.isValid(), "solids", len(s.Solids), "vol", round(s.Volume, 1), "bbox", [round(v,1) for v in (s.BoundBox.XLength, s.BoundBox.YLength, s.BoundBox.ZLength)])
import Mesh, MeshPart
print("modules ok: Part Mesh MeshPart")
for m in ("Spreadsheet", "PartDesign", "Sketcher", "Import", "Draft"):
    try:
        __import__(m); print("import", m, "ok")
    except Exception as e:
        print("import", m, "FAIL", e)
