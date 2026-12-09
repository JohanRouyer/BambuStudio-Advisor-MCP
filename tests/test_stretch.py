"""Lengthening an assembly without distorting its details."""
import json
import re
import zipfile

import pytest
from conftest import box

from bambu_mcp import geometry, layout, stretch

NS = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
      'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"')


def centred(sx, sy, sz):
    return box(sx, sy, sz) - [sx / 2, sy / 2, sz / 2]


def mesh_xml(tris) -> str:
    verts = [tuple(p) for t in tris for p in t]
    return ("<mesh><vertices>" + "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
            + "</vertices><triangles>"
            + "".join(f'<triangle v1="{3 * i}" v2="{3 * i + 1}" v3="{3 * i + 2}"/>' for i in range(len(tris)))
            + "</triangles></mesh>")


def T(x, y, z):
    return f"1 0 0 0 1 0 0 0 1 {x} {y} {z}"


# A body, a thin band stuck on its front, and a knob resting on top (assembled positions).
PARTS = [("body", centred(100, 100, 50), T(128, 128, 25), T(0, 0, 25)),
         ("band", centred(20, 2, 30), T(400, 128, 1), T(0, -50.5, 20)),
         ("knob", centred(10, 10, 10), T(128, 400, 5), T(20, 0, 55))]


def project(path, parts=PARTS, assembled=False, assemble_view=True):
    resources, items, settings, assemble = [], [], [], []
    with zipfile.ZipFile(path, "w") as z:
        for i, (name, tris, build, asm) in enumerate(parts, start=1):
            z.writestr(f"3D/Objects/object_{i}.model",
                       f'<model {NS}><resources><object id="{100 + i}" type="model">{mesh_xml(tris)}</object>'
                       "</resources></model>")
            resources.append(f'<object id="{i}" type="model"><components><component p:path="/3D/Objects/'
                             f'object_{i}.model" objectid="{100 + i}" transform="{T(0, 0, 0)}"/></components></object>')
            items.append(f'<item objectid="{i}" transform="{build}" printable="1"/>')
            settings.append(f'<object id="{i}"><metadata key="name" value="{name}"/><metadata key="extruder" '
                            f'value="1"/><part id="1" subtype="normal_part"><metadata key="name" value="{name}"/>'
                            '</part></object>')
            assemble.append(f'<assemble_item object_id="{i}" instance_id="0" '
                            f'transform="{asm if assemble_view else build}" offset="0 0 0" />')
        if assembled:   # one object holding a copy of every part, in place
            n = len(parts) + 1
            z.writestr(f"3D/Objects/object_{n}.model", f'<model {NS}><resources>' + "".join(
                f'<object id="{200 + i}" type="model">{mesh_xml(tris)}</object>'
                for i, (_, tris, _, _) in enumerate(parts)) + "</resources></model>")
            resources.append(f'<object id="{n}" type="model"><components>' + "".join(
                f'<component p:path="/3D/Objects/object_{n}.model" objectid="{200 + i}" transform="{asm}"/>'
                for i, (_, _, _, asm) in enumerate(parts)) + "</components></object>")
            items.append(f'<item objectid="{n}" transform="{T(400, 400, 0)}" printable="1"/>')
            settings.append(f'<object id="{n}"><metadata key="name" value="assembled"/>' + "".join(
                f'<part id="{200 + i}" subtype="normal_part"><metadata key="name" value="{name}"/>'
                f'<metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/></part>'
                for i, (name, *_) in enumerate(parts)) + "</object>")
        z.writestr("3D/3dmodel.model", f'<model {NS}><resources>{"".join(resources)}</resources>'
                                       f'<build>{"".join(items)}</build></model>')
        z.writestr("Metadata/model_settings.config",
                   f'<?xml version="1.0" encoding="UTF-8"?>\n<config>{"".join(settings)}'
                   f'<assemble>{"".join(assemble)}</assemble></config>')
        z.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#FFFFFF"]}))
    return path


def sizes(path):
    return {o["name"]: o for o in layout.objects(str(path))["objects"]}


def assembled_centres(path):
    """Centre of each object where Bambu Studio's Assembly view shows it."""
    with zipfile.ZipFile(path) as z:
        text = z.read("Metadata/model_settings.config").decode()
    view = {m.group(1): geometry._transform(m.group(2))
            for m in re.finditer(r'<assemble_item object_id="(\d+)" instance_id="0" transform="([^"]+)"', text)}
    data = layout._read(str(path))
    out = {}
    for it in data["items"]:
        pts = layout._world(it, view[it["object_id"]])
        out[data["objects"][it["object_id"]]["name"]] = (pts.min(0) + pts.max(0)) / 2
    return out


def test_only_plain_slices_change(tmp_path):
    out = tmp_path / "o.3mf"
    r = stretch.stretch(str(project(tmp_path / "p.3mf")), [200, None, None], "body", output_path=str(out))
    s = sizes(out)
    assert s["body"]["size_mm"] == [200, 100, 50]
    assert s["band"]["size_mm"] == [20, 2, 30]          # small along x: keeps its width
    assert s["knob"]["size_mm"] == [10, 10, 10]
    assert {o["name"]: o["role"] for o in r["objects"]}["knob"] == "moved"
    assert r["axes"][0]["slices_mm"] == [[-50, -10], [10, 50]] and r["axes"][0]["factor"] == 2.25
    assert s["body"]["center_mm"][:2] == [128, 128] and s["body"]["min_mm"][2] == 0   # stays on its plate
    c = assembled_centres(out)
    assert c["body"][0] == pytest.approx(50)            # grew from its left end: -50 .. 150
    assert c["band"][0] == pytest.approx(50)            # still in the middle of the longer body
    assert c["knob"][0] == pytest.approx(82.5)          # 20 mm off centre, 10 of them plain: now 32.5


def test_assembled_object_is_updated(tmp_path):
    out, src = tmp_path / "o.3mf", project(tmp_path / "p.3mf", assembled=True)
    before = sizes(src)["assembled"]
    stretch.stretch(str(src), [160, 80, None], "body", assembly="assembled", output_path=str(out))
    s = sizes(out)
    assert s["body"]["size_mm"] == [160, 80, 50]
    assert s["assembled"]["size_mm"][:2] == [160, 81.5]   # the band stands 1.5 mm proud of the body
    assert s["assembled"]["center_mm"][:2] == before["center_mm"][:2]   # stays where it was on its plate


def test_needs_an_assembly(tmp_path):
    with pytest.raises(ValueError, match="not assembled"):
        stretch.stretch(str(project(tmp_path / "p.3mf", assemble_view=False)), [200, None, None], "body")


def test_too_much_compression(tmp_path):
    with pytest.raises(ValueError, match="not enough plain length"):
        stretch.stretch(str(project(tmp_path / "p.3mf")), [20, None, None], "body")
