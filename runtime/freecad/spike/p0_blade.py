import math, time, FreeCAD, Part, Spreadsheet
from FreeCAD import Vector, Placement, Rotation

def airfoil_wire(chord, thick_ratio, r, twist_deg, z_shift=0.0, n=14):
    """对称翼型截面（NACA 00xx 厚度分布），位于半径 r 的圆柱面切平面内：
    截面在 YZ 平面内（弦向沿 Z，厚度沿 Y），整体沿 +X 方向放置在 x=r，再绕 X 轴扭转。"""
    t = thick_ratio
    xs = [ (1 - math.cos(math.pi * i / n)) / 2 for i in range(n + 1) ]  # 0..1，前缘密
    def yt(x):
        return 5*t*(0.2969*math.sqrt(x) - 0.1260*x - 0.3516*x**2 + 0.2843*x**3 - 0.1036*x**4)  # 闭合尾缘
    upper = [(x, yt(x)) for x in xs]
    lower = [(x, -yt(x)) for x in reversed(xs[1:-1])]
    pts2d = upper + lower
    a = math.radians(twist_deg)
    pts = []
    for x, y in pts2d:
        c = (x - 0.5) * chord   # 弦向，以半弦为中心
        th = y * chord          # 厚度向
        # 绕 X 轴旋转 a
        yy = th*math.cos(a) - c*math.sin(a)
        zz = th*math.sin(a) + c*math.cos(a)
        pts.append(Vector(r, yy, zz + z_shift))
    pts.append(pts[0])
    return Part.makePolygon(pts)

def make_blade(hub_r, tip_r, root_c, tip_c, ratio, twist, sections=5, overlap=5.0):
    wires = []
    for i in range(sections):
        f = i / (sections - 1)
        r = (hub_r - overlap) + f * (tip_r - hub_r + overlap)
        chord = root_c + f * (tip_c - root_c)
        wires.append(airfoil_wire(chord, ratio, r, twist * f))
    return Part.makeLoft(wires, True, False, False)   # solid=True, ruled=False, closed=False

t0 = time.time()
blade = make_blade(250, 900, 120, 80, 0.12, 25)
print("blade valid", blade.isValid(), "type", blade.ShapeType, "solids", len(blade.Solids), "vol", round(blade.Volume,1), "t", round(time.time()-t0,2))
bb = blade.BoundBox
print("blade bbox X", round(bb.XMin,1), round(bb.XMax,1), "Y", round(bb.YMin,1), round(bb.YMax,1), "Z", round(bb.ZMin,1), round(bb.ZMax,1))

# ---------- 参数化文档：Params 表格 + FeaturePython 叶片 + Draft/Part 阵列 ----------
import os, tempfile
doc = FreeCAD.newDocument("Fan")
sheet = doc.addObject("Spreadsheet::Sheet", "Params")
params = {"fan_diameter": 1800, "hub_diameter": 500, "hub_height": 120, "blade_count": 24, "twist": 25}
for i, (k, v) in enumerate(params.items(), start=1):
    sheet.set(f"A{i}", k); sheet.set(f"B{i}", str(v)); sheet.setAlias(f"B{i}", k)
doc.recompute()

hub = doc.addObject("Part::Cylinder", "Hub")
hub.setExpression("Radius", "Params.hub_diameter / 2")
hub.setExpression("Height", "Params.hub_height")
hub.Placement = Placement(Vector(0, 0, -60), Rotation())
shaft = doc.addObject("Part::Cylinder", "Shaft")
shaft.Radius = 60; shaft.Height = 400
shaft.Placement = Placement(Vector(0, 0, -200), Rotation())

# 叶片：FeaturePython，几何由参数生成，重算时读取 Params
class BladeProxy:
    def __init__(self, obj):
        obj.Proxy = self
        for name, default in (("HubRadius", 250.0), ("TipRadius", 900.0), ("RootChord", 120.0), ("TipChord", 80.0), ("ThicknessRatio", 0.12), ("Twist", 25.0)):
            obj.addProperty("App::PropertyFloat", name, "Blade", name); setattr(obj, name, default)
        obj.addProperty("App::PropertyInteger", "Sections", "Blade", "sections"); obj.Sections = 5
    def execute(self, obj):
        obj.Shape = make_blade(obj.HubRadius, obj.TipRadius, obj.RootChord, obj.TipChord, obj.ThicknessRatio, obj.Twist, obj.Sections)
    def dumps(self): return None
    def loads(self, state): return None

blade_obj = doc.addObject("Part::FeaturePython", "Blade")
BladeProxy(blade_obj)
blade_obj.setExpression("HubRadius", "Params.hub_diameter / 2")
blade_obj.setExpression("TipRadius", "Params.fan_diameter / 2")
blade_obj.setExpression("Twist", "Params.twist")
doc.recompute()

# 圆周阵列：Part::Compound 是不够参数化的，用 Draft 的 PolarArray（参数 NumberPolar 可表达式驱动）
import Draft
arr = Draft.make_polar_array(blade_obj, number=24, angle=360, use_link=False)
arr.Label = "BladePattern"
arr.Fuse = False
arr.setExpression("NumberPolar", "Params.blade_count")
doc.recompute()
print("pattern valid", arr.Shape.isValid(), "solids", len(arr.Shape.Solids), "recompute errors:", [o.Name for o in doc.Objects if "Invalid" in o.State or "Error" in o.State])

# 融合：轮毂 + 主轴 + 叶片阵列
t0 = time.time()
fuse = doc.addObject("Part::MultiFuse", "Rotor")
fuse.Shapes = [hub, shaft, arr]
doc.recompute()
s = fuse.Shape
print("fuse valid", s.isValid(), "solids", len(s.Solids), "vol", round(s.Volume,0), "t", round(time.time()-t0,2))
bb = s.BoundBox
print("bbox X", round(bb.XLength,1), "Y", round(bb.YLength,1), "Z", round(bb.ZLength,1))

# ---------- 改叶片数量后重算 ----------
t0 = time.time()
sheet.set("B4", "20"); doc.recompute()
s2 = fuse.Shape
print("after count=20: valid", s2.isValid(), "solids", len(s2.Solids), "vol", round(s2.Volume,0), "NumberPolar", arr.NumberPolar, "t", round(time.time()-t0,2))
sheet.set("B4", "24"); doc.recompute()

# ---------- 导出三种格式并重新导入 ----------
d = tempfile.mkdtemp()
fc, st, sl = os.path.join(d, "fan.FCStd"), os.path.join(d, "fan.step"), os.path.join(d, "fan.stl")
doc.saveAs(fc)
import Part, Mesh, MeshPart
Part.export([fuse], st)
mesh = MeshPart.meshFromShape(Shape=fuse.Shape, LinearDeflection=0.5, AngularDeflection=0.3)
mesh.write(sl)
print("sizes KB", {os.path.basename(p): round(os.path.getsize(p)/1024) for p in (fc, st, sl)})
FreeCAD.closeDocument("Fan")
d2 = FreeCAD.openDocument(fc)
print("reopen FCStd objects", [o.Name for o in d2.Objects], "expr kept", d2.getObject("Hub").ExpressionEngine)
d2.recompute()
print("reopen recompute solids", len(d2.getObject("Rotor").Shape.Solids), "valid", d2.getObject("Rotor").Shape.isValid())
shp = Part.read(st)
print("STEP reimport solids", len(shp.Solids), "valid", shp.isValid(), "vol", round(shp.Volume,0))
m = Mesh.Mesh(sl)
print("STL reimport facets", m.CountFacets, "points", m.CountPoints, "solid", m.isSolid())
