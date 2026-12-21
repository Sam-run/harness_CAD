
# 耳挂式耳机，右耳 + 左耳镜像
# 坐标：X 向右，Y 向里，Z 向上。耳挂在 XZ 平面内弯曲，厚度沿 Y。

# ---------- 右耳挂 ----------
# 整体高 58、宽 29，条带宽 6（平面内）、厚 3（Y 方向）
# 用一条光滑样条路径扫掠，截面 rect 6x3
# 路径：从下端(前侧) 上行 -> 顶部倒U -> 后侧下行 -> 底部回弯
hook_path = [
    (10.0, 0, 2.0),     # 前下尖端
    (11.5, 0, 10.0),
    (12.0, 0, 22.0),
    (12.0, 0, 34.0),
    (11.0, 0, 46.0),
    (7.0, 0, 54.0),
    (0.0, 0, 55.0),     # 顶部
    (-7.0, 0, 54.0),
    (-11.0, 0, 46.0),
    (-12.0, 0, 34.0),
    (-12.0, 0, 22.0),
    (-11.5, 0, 12.0),
    (-9.0, 0, 5.0),
    (-4.0, 0, 2.5),     # 后下回弯端
]
hook = sweep(hook_path, width=6, thickness=3, profile='rect',
             corner_radius=1.2, thickness_direction=(0,1,0))

# ---------- 右壳体 ----------
# 椭球 高24(Z) 宽21(X) 深12(Y)，挂在耳挂前下端
body = ellipsoid(10.5, 6.0, 12.0, (9.0, -4.0, 12.0))

# ---------- 出音嘴 ----------
# 圆柱 直径15 长6，从壳体前上方凸出，轴向朝前(-Y)略上
nozzle = cylinder(7.5, 6.0, center=(9.0, -11.0, 17.0), axis=(0,-1,0.35))

# ---------- 出声孔 ----------
# 圆管 外5 内3 深2，与出音嘴同轴，位于出音嘴前端
port = tube(2.5, 1.5, 2.0, center=(9.0, -14.6, 17.7), axis=(0,-1,0.35))

# ---------- 侧面长条按键 ----------
# 长14(Z) 宽2.5 厚1.5，贴在耳挂前侧
button = box(2.5, 1.5, 14.0, center=(12.0, -2.2, 22.0))
button = fillet(button, 0.6)

part('RightEarHook', hook)
part('RightBody', body)
part('RightNozzle', nozzle)
part('RightSoundPort', port)
part('RightButton', button)

# ---------- 左耳：整体镜像 ----------
left_hook   = mirror(hook,   'yz', offset=60)
left_body   = mirror(body,   'yz', offset=60)
left_nozzle = mirror(nozzle, 'yz', offset=60)
left_port   = mirror(port,   'yz', offset=60)
left_button = mirror(button, 'yz', offset=60)

part('LeftEarHook', left_hook)
part('LeftBody', left_body)
part('LeftNozzle', left_nozzle)
part('LeftSoundPort', left_port)
part('LeftButton', left_button)
