"""Object sizes and resizing in a Bambu-style 3MF project."""
import json
import zipfile

import pytest
from conftest import box

from bambu_mcp import layout

NS = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
      'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"')


def mesh_xml(tris) -> str:
    verts = [tuple(p) for t in tris for p in t]
    return ("<mesh><vertices>" + "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
            + "</vertices><triangles>"
            + "".join(f'<triangle v1="{3 * i}" v2="{3 * i + 1}" v3="{3 * i + 2}"/>' for i in range(len(tris)))
            + "</triangles></mesh>")


def project(path, objs):
    """objs: [(name, tris centred on 0, build transform, extruder, plate)]."""
    resources, items, settings, assemble = [], [], [], []
    with zipfile.ZipFile(path, "w") as z:
        for i, (name, tris, transform, ext, plate) in enumerate(objs, start=1):
            mid, oid = 100 + i, i
            z.writestr(f"3D/Objects/object_{oid}.model",
                       f'<model {NS}><resources><object id="{mid}" type="model">{mesh_xml(tris)}</object>'
                       "</resources></model>")
            resources.append(f'<object id="{oid}" type="model"><components><component '
                             f'p:path="/3D/Objects/object_{oid}.model" objectid="{mid}" '
                             'transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>')
            items.append(f'<item objectid="{oid}" transform="{transform}" printable="1"/>')
            settings.append(f'<object id="{oid}"><metadata key="name" value="{name}"/>'
                            f'<metadata key="extruder" value="{ext}"/><part id="1" subtype="normal_part">'
                            f'<metadata key="name" value="{name}"/></part></object>')
            assemble.append(f'<assemble_item object_id="{oid}" instance_id="0" transform="{transform}" '
                            'offset="0 0 0" />')
        plates = "".join(f'<plate><metadata key="plater_id" value="{p}"/><model_instance>'
                         f'<metadata key="object_id" value="{i}"/></model_instance></plate>'
                         for i, (*_, p) in enumerate(objs, start=1))
        z.writestr("3D/3dmodel.model", f'<model {NS}><resources>{"".join(resources)}</resources>'
                                       f'<build>{"".join(items)}</build></model>')
        z.writestr("Metadata/model_settings.config",
                   f'<?xml version="1.0" encoding="UTF-8"?>\n<config>{"".join(settings)}{plates}'
                   f'<assemble>{"".join(assemble)}</assemble></config>')
        z.writestr("Metadata/project_settings.config",
                   json.dumps({"filament_colour": ["#FFFFFF", "#E02020"], "filament_type": ["PLA", "PLA"]}))
    return path


def centred(sx, sy, sz):
    return box(sx, sy, sz) - [sx / 2, sy / 2, sz / 2]


@pytest.fixture
def boxes(tmp_path):
    return project(tmp_path / "p.3mf", [
        ("body", centred(100, 100, 50), "1 0 0 0 1 0 0 0 1 128 128 25", 1, 1),
        ("lid", centred(104, 104, 10), "1 0 0 0 1 0 0 0 1 400 128 5", 1, 2),
        ("guide", centred(120, 80, 2), "1 0 0 0 1 0 0 0 1 128 128 1", 2, 1),
    ])


def sizes(path):
    return {o["name"]: o for o in layout.objects(str(path))["objects"]}


def test_objects_report_size_and_colour(boxes):
    s = sizes(boxes)
    assert s["body"]["size_mm"] == [100, 100, 50]
    assert s["body"]["center_mm"] == [128, 128, 25]
    assert s["guide"]["filament"]["colour_name"] == "red"
    assert s["lid"]["plate"] == "2"


def test_rotated_scaled_object_size(tmp_path):
    p = project(tmp_path / "r.3mf", [("bar", centred(40, 10, 5), "0 2 0 -1 0 0 0 0 1 50 50 2.5", 1, 1)])
    o = sizes(p)["bar"]
    assert o["size_mm"] == [10, 80, 5]  # turned 90° and doubled along its length
    assert o["scale"] == [2, 1, 1]  # along the object's own axes


def test_resize_to_size_keeps_centre_and_bed(boxes, tmp_path):
    out = tmp_path / "o.3mf"
    layout.resize(str(boxes), ["body"], size=[120, None, 60], output_path=str(out))
    o = sizes(out)["body"]
    assert o["size_mm"] == [120, 100, 60]
    assert o["center_mm"][:2] == [128, 128] and o["min_mm"][2] == 0


def test_fit_to_guide_and_align(boxes, tmp_path):
    out = tmp_path / "o.3mf"
    layout.resize(str(boxes), ["body"], fit_to="guide", axes="xy", align_to_target=True, output_path=str(out))
    o, g = sizes(out)["body"], sizes(out)["guide"]
    assert o["size_mm"] == [120, 80, 50]
    assert o["center_mm"][:2] == g["center_mm"][:2]
    assert sizes(out)["guide"]["size_mm"] == [120, 80, 2]  # the target is never changed


def test_group_mode_shares_factors(boxes, tmp_path):
    out = tmp_path / "o.3mf"
    r = layout.resize(str(boxes), ["*"], fit_to="guide", reference="body", axes="xy", output_path=str(out))
    assert {o["name"] for o in r["objects"]} == {"body", "lid"}
    s = sizes(out)
    assert s["body"]["size_mm"][:2] == [120, 80]
    assert s["lid"]["size_mm"][:2] == [124.8, 83.2]  # same 1.2 x 0.8 factors
    assert s["lid"]["center_mm"][:2] == [400, 128]  # other plate: resized in place


def test_keep_proportions_and_assembly_updated(boxes, tmp_path):
    out = tmp_path / "o.3mf"
    layout.resize(str(boxes), ["body"], fit_to="guide", axes="xy", keep_proportions=True, output_path=str(out))
    assert sizes(out)["body"]["size_mm"] == [80, 80, 40]
    with zipfile.ZipFile(out) as z:
        settings = z.read("Metadata/model_settings.config").decode()
    assert 'object_id="1" instance_id="0" transform="0.8 0 0 0 0.8 0 0 0 0.8' in settings


def test_bad_arguments(boxes):
    with pytest.raises(ValueError):
        layout.resize(str(boxes), ["body"], size=[1, 1, 1], scale=2)
    with pytest.raises(KeyError):
        layout.resize(str(boxes), ["nothing"], scale=2)


def test_colour_names():
    assert layout.colour_name("#792B36") == "dark red"
    assert layout.colour_name("#FFFF00") == "yellow"
    assert layout.colour_name("bad") is None
