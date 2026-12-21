# Smooth U/J-shaped hook. The open lower ends are separated to avoid self-intersection.
hook_path = [
    (8.0, 0.0, 5.0),
    (12.0, 0.0, 11.0),
    (16.0, 0.0, 20.0),
    (19.0, 0.0, 30.0),
    (20.0, 0.0, 41.0),
    (18.0, 0.0, 49.0),
    (13.0, 0.0, 54.0),
    (5.0, 0.0, 55.0),
    (-3.0, 0.0, 54.0),
    (-8.0, 0.0, 49.0),
    (-10.0, 0.0, 41.0),
    (-10.0, 0.0, 30.0),
    (-10.0, 0.0, 19.0),
    (-9.0, 0.0, 11.0),
    (-6.0, 0.0, 6.0),
    (-2.0, 0.0, 4.0),
]
hook = sweep(hook_path, 6.0, 3.0, profile='rect', corner_radius=1.0, thickness_direction=(0,1,0))

# Rounded shell overlaps the lower inside of the hook.
body = ellipsoid(10.5, 6.0, 12.0, (0.0, -5.0, 12.0))
axis = (0.0, -0.94, 0.342)
nozzle = cylinder(7.5, 6.0, (0.0, -11.5, 17.5), axis=axis)
port = tube(2.5, 1.5, 2.0, (0.0, -15.15, 18.526), axis=axis)
button = fillet(box(2.5, 1.5, 14.0, (-10.0, -2.0, 27.0)), 0.7)

right_shift = 38.0
left_shift = -38.0
part('RightEarHook', move(hook, right_shift, 0, 0), 'Smooth 6 x 3 mm band; target envelope 29 x 58 mm')
part('RightBody', move(body, right_shift, 0, 0), '21 x 24 x 12 mm rounded shell')
part('RightNozzle', move(nozzle, right_shift, 0, 0), 'Diameter 15 mm, length 6 mm')
part('RightSoundPort', move(port, right_shift, 0, 0), 'Coaxial tube: OD 5, ID 3, depth 2 mm')
part('RightButton', move(button, right_shift, 0, 0), '14 x 2.5 x 1.5 mm rounded button')
part('LeftEarHook', move(mirror(hook, 'yz'), left_shift, 0, 0), 'Mirrored left hook')
part('LeftBody', move(mirror(body, 'yz'), left_shift, 0, 0), 'Mirrored left shell')
part('LeftNozzle', move(mirror(nozzle, 'yz'), left_shift, 0, 0), 'Mirrored left nozzle')
part('LeftSoundPort', move(mirror(port, 'yz'), left_shift, 0, 0), 'Mirrored left sound port')
part('LeftButton', move(mirror(button, 'yz'), left_shift, 0, 0), 'Mirrored left button')