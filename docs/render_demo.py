"""Render the README animations of the demo gift with Blender (run docs/make_demo.py first).

    blender -b --factory-startup -P docs/render_demo.py -- output/demo/scene.json output/demo/frames [1,38]

(with a list of frames, only those are rendered, as stills: to check the framing)

Renders transparent PNG frames of two loops, each part in its filament colour, with a soft shadow:
- explode/: the gift assembled, pulled apart as assemble_preview's exploded plate, and back;
- stretch/: the square gift lengthened as stretch_assembly does it, and back.
Then turn each folder into an animated WebP (ffmpeg with libwebp):

    ffmpeg -framerate 24 -i output/demo/frames/explode/%04d.png -loop 0 -quality 82 -compression_level 6 docs/explode.webp
"""
import json
import math
import sys
from pathlib import Path

import bpy
from mathutils import Vector

args = sys.argv[sys.argv.index("--") + 1:]
SCENE, OUT = Path(args[0]).resolve(), Path(args[1]).resolve()
STILLS = [int(f) for f in args[2].split(",")] if len(args) > 2 else []
FPS = 24


def linear(hex_colour: str) -> tuple:
    c = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    return tuple(x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c) + (1.0,)


def material(name: str, colour: str):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes["Principled BSDF"]
    bsdf.inputs["Base Color"].default_value = linear(colour)
    bsdf.inputs["Roughness"].default_value = 0.38
    bsdf.inputs["Specular IOR Level"].default_value = 0.45
    return mat


def setup():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 40
    scene.cycles.use_denoising = True
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.view_settings.view_transform = "Standard"
    scene.render.fps = FPS
    world = bpy.data.worlds.new("World")
    scene.world = world
    world.use_nodes = True
    world.node_tree.nodes["Background"].inputs["Color"].default_value = (1, 1, 1, 1)
    world.node_tree.nodes["Background"].inputs["Strength"].default_value = 0.55
    sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", "SUN"))
    sun.data.energy = 3.2
    sun.data.angle = math.radians(12)
    sun.rotation_euler = (math.radians(38), math.radians(-12), math.radians(-35))
    scene.collection.objects.link(sun)
    fill = bpy.data.objects.new("Fill", bpy.data.lights.new("Fill", "AREA"))
    fill.data.energy = 60000
    fill.data.size = 300
    fill.location = (260, -160, 220)
    fill.rotation_euler = (math.radians(55), 0, math.radians(58))
    scene.collection.objects.link(fill)
    ground = bpy.data.meshes.new("Ground")
    ground.from_pydata([(-2000, -2000, 0), (2000, -2000, 0), (2000, 2000, 0), (-2000, 2000, 0)], [], [(0, 1, 2, 3)])
    plane = bpy.data.objects.new("Ground", ground)
    plane.is_shadow_catcher = True
    scene.collection.objects.link(plane)
    return scene


def build(scene, parts):
    pivot = bpy.data.objects.new("Gift", None)
    scene.collection.objects.link(pivot)
    for p in parts:
        me = bpy.data.meshes.new(p["name"])
        me.from_pydata([tuple(v) for v in p["assembled"]], [], [tuple(f) for f in p["faces"]])
        me.validate()
        me.shade_smooth()
        me.set_sharp_from_angle(angle=math.radians(40))
        ob = bpy.data.objects.new(p["name"], me)
        ob.data.materials.append(material(p["name"], p["colour"]))
        ob.parent = pivot
        scene.collection.objects.link(ob)
        ob.shape_key_add(name="Basis")
        for key in ("exploded", "long"):
            sk = ob.shape_key_add(name=key)
            sk.value = 0.0      # Blender 5 starts new shape keys at 1
            for i, v in enumerate(p[key]):
                sk.data[i].co = v
    return pivot


def camera(scene, points, aspect, elevation=24, azimuth=-32, lens=85, margin=1.08):
    """A camera looking at the front-left of the points, far enough to see them all."""
    cam = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
    cam.data.lens = lens
    cam.data.clip_end = 10000
    scene.collection.objects.link(cam)
    scene.camera = cam
    lo = Vector([min(p[i] for p in points) for i in range(3)])
    hi = Vector([max(p[i] for p in points) for i in range(3)])
    centre = (lo + hi) / 2
    radius = (hi - lo).length / 2
    el, az = math.radians(elevation), math.radians(azimuth)
    direction = Vector((math.sin(az) * math.cos(el), -math.cos(az) * math.cos(el), math.sin(el)))
    # the sensor width spans the longer side of the image: the shorter one sets how much is seen
    fov = 2 * math.atan(cam.data.sensor_width / 2 / lens * min(aspect, 1 / aspect))
    cam.location = centre + direction * radius * margin / math.sin(fov / 2)
    cam.rotation_euler = (centre - cam.location).to_track_quat("-Z", "Y").to_euler()
    return cam


def keys(parts, name, frames):
    """frames: [(frame, value)] of shape key `name` on every part, eased."""
    for p in parts:
        sk = bpy.data.objects[p["name"]].data.shape_keys.key_blocks[name]
        for f, v in frames:
            sk.value = v
            sk.keyframe_insert("value", frame=f)


def sway(pivot, length, degrees=9):
    for f, a in ((1, -degrees), (length // 2 + 1, degrees), (length + 1, -degrees)):
        pivot.rotation_euler = (0, 0, math.radians(a))
        pivot.keyframe_insert("rotation_euler", frame=f)


def render(scene, folder: Path, length, size):
    scene.render.resolution_x, scene.render.resolution_y = size
    scene.frame_start, scene.frame_end = 1, length
    scene.render.filepath = str(folder / "####")
    bpy.ops.render.render(animation=True)


def main():
    parts = json.loads(SCENE.read_text())["parts"]
    for anim in ("explode", "stretch"):
        scene = setup()
        pivot = build(scene, parts)
        length = 96
        if anim == "explode":
            keys(parts, "exploded", [(1, 0), (14, 0), (38, 1), (62, 1), (86, 0)])
            pts = [v for p in parts for v in p["assembled"] + p["exploded"]]
            size = (480, 600)
        else:
            keys(parts, "long", [(1, 0), (14, 0), (38, 1), (62, 1), (86, 0)])
            pts = [v for p in parts for v in p["assembled"] + p["long"]]
            size = (640, 420)
        sway(pivot, length)
        camera(scene, pts, size[0] / size[1], elevation=16 if anim == "explode" else 24)
        if STILLS:      # quick check: a few frames only
            scene.render.resolution_x, scene.render.resolution_y = size
            for f in STILLS:
                scene.frame_set(f)
                scene.render.filepath = str(OUT / f"{anim}_{f:04d}.png")
                bpy.ops.render.render(write_still=True)
        else:
            render(scene, OUT / anim, length, size)


main()
