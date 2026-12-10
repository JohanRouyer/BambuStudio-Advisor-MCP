"""A plate that shows the assembled object."""
import json
import re
import zipfile

import pytest
from test_stretch import PARTS, T, centred, project, sizes

from bambu_mcp import preview


def with_plates(path, count=1):
    """Put each object on its own plate, as Bambu Studio does."""
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist()}
    text = files["Metadata/model_settings.config"].decode()
    plates = "".join(f'<plate><metadata key="plater_id" value="{p}"/><model_instance>'
                     f'<metadata key="object_id" value="{p}"/><metadata key="instance_id" value="0"/>'
                     f'<metadata key="identify_id" value="{100 + p}"/></model_instance></plate>'
                     for p in range(1, count + 1))
    files["Metadata/model_settings.config"] = text.replace("<assemble>", plates + "<assemble>").encode()
    files["Metadata/project_settings.config"] = json.dumps(
        {"filament_colour": ["#FFFFFF"], "printable_area": ["0x0", "256x0", "256x256", "0x256"],
         "printable_height": "256"}).encode()
    with zipfile.ZipFile(path, "w") as z:
        for n, b in files.items():
            z.writestr(n, b)
    return path


def test_new_plate_with_the_finished_object(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), views=["assembled"])
    assert r["plates"][0]["plate"] == 4 and r["parts"] == ["body", "band", "knob"]
    assert r["plates"][0]["size_mm"] == [100, 101.5, 60]          # the band stands proud, the knob sits on top
    s = sizes(r["output"])
    assert s["Assembled"]["size_mm"] == [100, 101.5, 60]
    assert s["Assembled"]["plate"] == "4"
    # 4 plates take 2 columns, like 3: plate 4 is the second one of the second row
    assert s["Assembled"]["center_mm"][:2] == [256 * 1.2 + 128, -256 * 1.2 + 128]
    assert s["body"]["center_mm"][:2] == [128, 128]   # the other objects stay where they were


def test_plates_move_when_the_layout_widens(tmp_path):
    # 4 plates sit on 2 columns, 5 on 3: plate 4 moves from the second column to the first
    parts = PARTS + [("extra", PARTS[2][1], "1 0 0 0 1 0 0 0 1 435.2 -179.2 5", "1 0 0 0 1 0 0 0 1 0 0 55")]
    src = with_plates(project(tmp_path / "p.3mf", parts), 4)
    r = preview.assemble(str(src), ["body", "band", "knob"], output_path=str(tmp_path / "o.3mf"),
                         views=["assembled"])
    assert r["plates"][0]["plate"] == 5
    s = sizes(r["output"])
    assert s["extra"]["center_mm"][:2] == [128, -256 * 1.2 + 128]   # same place on its plate


def test_parts_keep_their_filament(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), name="Gift", views=["assembled"])
    with zipfile.ZipFile(r["output"]) as z:
        text = z.read("Metadata/model_settings.config").decode()
    block = re.search(r'<object id="(\d+)">\s*<metadata key="name" value="Gift"/>(.*?)</object>', text, re.S)
    assert re.findall(r'key="extruder" value="(\d)"', block.group(2)) == ["1", "1", "1", "1"]
    assert 'plater_name" value="Assembled - do not print"' in text


def test_refuses_an_unassembled_project(tmp_path):
    with pytest.raises(ValueError, match="not assembled"):
        preview.assemble(str(project(tmp_path / "p.3mf", assemble_view=False)))


def test_exploded_view_pulls_the_parts_apart(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), gap=10)
    assert [p["plate"] for p in r["plates"]] == [4, 5]
    exploded = r["plates"][1]
    assert exploded["plate_name"] == "Exploded - do not print" and exploded["object"] == "Assembled (exploded)"
    moves = {m["part"]: m for m in exploded["moves"]}
    assert moves["body"]["direction"] == "stays"
    assert moves["band"]["direction"] == "-y" and moves["band"]["offset_mm"] == [0, -10.5, 0]   # its back 10 mm off the body
    assert moves["knob"]["direction"] == "+z" and moves["knob"]["offset_mm"] == [0, 0, 10]
    assert exploded["size_mm"] == [100, 112, 70]
    s = sizes(r["output"])
    assert s["Assembled (exploded)"]["plate"] == "5" and s["Assembled (exploded)"]["size_mm"] == [100, 112, 70]
    assert s["Assembled"]["size_mm"] == [100, 101.5, 60]
    # 5 plates take 3 columns: plate 5 is the second one of the second row
    assert s["Assembled (exploded)"]["center_mm"][:2] == [256 * 1.2 + 128, -256 * 1.2 + 128]


def test_exploded_parts_are_stacked_without_touching(tmp_path):
    # a tray under the body, a lid on it and a ribbon on the lid: each one clears the last by the gap
    parts = PARTS[:1] + [("tray", centred(110, 110, 10), T(400, 400, 5), T(0, 0, 3)),
                         ("lid", centred(104, 104, 12), T(400, 128, 6), T(0, 0, 46)),
                         ("ribbon", centred(10, 104, 14), T(128, 400, 7), T(0, 0, 47))]
    src = with_plates(project(tmp_path / "p.3mf", parts), 4)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), views=["exploded"], gap=5)
    moves = {m["part"]: m for m in r["plates"][0]["moves"]}
    assert moves["tray"]["direction"] == "-z" and moves["tray"]["offset_mm"] == [0, 0, -13]   # top at -5
    assert moves["lid"]["direction"] == "+z" and moves["lid"]["offset_mm"] == [0, 0, 15]     # bottom at 55
    assert moves["ribbon"]["direction"] == "+z" and moves["ribbon"]["offset_mm"] == [0, 0, 32]  # on the lid + 5
    assert r["plates"][0]["size_mm"] == [110, 110, 101]       # -15 .. 86


def test_a_band_never_leaves_along_an_axis_it_wraps(tmp_path):
    # a U-shaped band (front and sides, open at the back) slides off to the front, even barely off centre;
    # a ring all around the body can only leave up or down: it is below the body's middle, so down
    parts = PARTS[:1] + [("u band", centred(102, 90, 10), T(400, 400, 5), T(0, 6, 25)),
                         ("ring", centred(104, 104, 6), T(400, 128, 3), T(0, 0, 10))]
    src = with_plates(project(tmp_path / "p.3mf", parts), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), views=["exploded"], gap=5)
    moves = {m["part"]: m for m in r["plates"][0]["moves"]}
    assert moves["u band"]["direction"] == "+y" and moves["u band"]["offset_mm"] == [0, 94, 0]   # back at 55
    assert moves["ring"]["direction"] == "-z"


def test_default_gap_fits_the_printer_height(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), views=["exploded"])
    assert r["plates"][0]["gap_mm"] == 10                       # 10% of 101.5 mm
    tall = PARTS[:1] + [(f"layer {i}", centred(50, 50, 30.2), T(400, 400, 15), T(0, 0, 50 + 30 * i + 15))
                        for i in range(6)]                     # 50 + 6 x 30 = 230 mm stacked on the body
    src = with_plates(project(tmp_path / "t.3mf", tall), 7)
    r = preview.assemble(str(src), output_path=str(tmp_path / "t_o.3mf"), views=["exploded"])
    plate = r["plates"][0]
    assert plate["gap_mm"] < 23 and 250 < plate["size_mm"][2] <= 256 and not plate["warnings"]
    assert plate["posts"] == 6                                  # one in every gap between layers


def test_exploded_view_from_an_assembled_object(tmp_path):
    # the Assembly view is not assembled, but an object holds a copy of every part in place
    src = with_plates(project(tmp_path / "p.3mf", assembled=True, assemble_view=False), 4)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), assembly="assembled", gap=10)
    assert r["parts"] == ["body", "band", "knob"]
    assert r["plates"][0]["size_mm"] == [100, 101.5, 60] and r["plates"][1]["size_mm"] == [100, 112, 70]


def test_earlier_previews_are_left_out(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    first = preview.assemble(str(src), output_path=str(tmp_path / "a.3mf"), views=["assembled"])
    r = preview.assemble(first["output"], output_path=str(tmp_path / "b.3mf"), views=["exploded"], name="Again")
    assert r["parts"] == ["body", "band", "knob"] and r["plates"][0]["plate"] == 5


def test_refuses_a_bad_view(tmp_path):
    with pytest.raises(ValueError, match="views"):
        preview.assemble(str(with_plates(project(tmp_path / "p.3mf"), 3)), views=["side"])
