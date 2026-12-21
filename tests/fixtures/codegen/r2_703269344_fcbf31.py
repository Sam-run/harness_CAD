# 左右对称的耳挂式无线耳机，单位 mm
hook_path = [
    (22, 0, 48),(19, 0, 59),(12, 0, 69),(1, 0, 76),
    (-12, 0, 77),(-24, 0, 71),(-31, 0, 59),(-33, 0, 43),
    (-31, 0, 26),(-25, 0, 10),(-17, 0, -5),(-10, 0, -17),(-7, 0, -23)
]
hook = sweep(hook_path, 10.5, 5.2, end_width=7.0, end_thickness=4.2,
             profile='ellipse', thickness_direction=(0,1,0))
part('RightEarHook', hook, '右耳柔性耳挂')

stem = sweep([(22,0,49),(22,0,39),(22,0,27),(22,0,17)],
             11.5, 6.4, end_width=12.5, end_thickness=7.0,
             profile='ellipse', thickness_direction=(0,1,0))
part('RightUpperStem', stem, '右耳上端长条外壳')

body = ellipsoid(15.5, 8.0, 18.0, (25,-1,4))
neck = cylinder(5.2, 14.0, (22,0,15), axis='z')
body = fuse(body, neck)
part('RightMainBody', body, '右耳耳机主体')

nozzle_base = cylinder(11.8, 5.0, (31,-9,13), axis=(0,-1,0.18))
part('RightNozzleBase', nozzle_base, '右耳圆形耳塞底座')

tip = ellipsoid(10.8, 5.0, 10.8, (31,-13.0,13.9))
part('RightSiliconeTip', tip, '右耳圆形硅胶耳塞')

hole_ring = tube(3.5, 2.4, 0.8, (31,-18.0,14.1), axis=(0,-1,0.18))
part('RightSoundPortRing', hole_ring, '右耳出音孔口')

# 用扫掠做圆角长条按键，避免小盒体全边倒圆造成无效几何
button = sweep([(16.8,-4.0,24.0),(16.8,-4.0,31.0),(16.8,-4.0,38.0)],
               2.8, 1.8, profile='rect', corner_radius=0.7,
               thickness_direction=(0,1,0))
part('RightSideButton', button, '右耳细长多功能按键')

sensor1 = cylinder(1.5, 0.7, (20.0,-8.4,2.0), axis='y')
sensor2 = cylinder(1.5, 0.7, (28.0,-8.7,-5.0), axis='y')
part('RightSensorA', sensor1, '右耳主体圆形感应点一')
part('RightSensorB', sensor2, '右耳主体圆形感应点二')

# 长圆触控标记，用胶囊形扫掠代替倒圆盒体
mark = sweep([(22.4,-8.8,-3.0),(24.0,-8.8,-0.5),(25.6,-8.8,2.0)],
             3.8, 0.7, profile='ellipse', thickness_direction=(0,1,0))
part('RightTouchMark', mark, '右耳主体长圆触控标记')

part('LeftEarHook', mirror(hook, 'yz'), '左耳柔性耳挂')
part('LeftUpperStem', mirror(stem, 'yz'), '左耳上端长条外壳')
part('LeftMainBody', mirror(body, 'yz'), '左耳耳机主体')
part('LeftNozzleBase', mirror(nozzle_base, 'yz'), '左耳圆形耳塞底座')
part('LeftSiliconeTip', mirror(tip, 'yz'), '左耳圆形硅胶耳塞')
part('LeftSoundPortRing', mirror(hole_ring, 'yz'), '左耳出音孔口')
part('LeftSideButton', mirror(button, 'yz'), '左耳细长多功能按键')
part('LeftSensorA', mirror(sensor1, 'yz'), '左耳主体圆形感应点一')
part('LeftSensorB', mirror(sensor2, 'yz'), '左耳主体圆形感应点二')
part('LeftTouchMark', mirror(mark, 'yz'), '左耳主体长圆触控标记')
