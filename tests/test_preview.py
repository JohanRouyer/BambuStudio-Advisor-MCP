"""A plate that shows the assembled object."""
import json
import re
import zipfile

import pytest
from test_stretch import PARTS, project, sizes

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
        {"filament_colour": ["#FFFFFF"], "printable_area": ["0x0", "256x0", "256x256", "0x256"]}).encode()
    with zipfile.ZipFile(path, "w") as z:
        for n, b in files.items():
            z.writestr(n, b)
    return path


def test_new_plate_with_the_finished_object(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"))
    assert r["plate"] == 4 and r["parts"] == ["body", "band", "knob"]
    assert r["size_mm"] == [100, 101.5, 60]          # the band stands proud, the knob sits on top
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
    r = preview.assemble(str(src), ["body", "band", "knob"], output_path=str(tmp_path / "o.3mf"))
    assert r["plate"] == 5
    s = sizes(r["output"])
    assert s["extra"]["center_mm"][:2] == [128, -256 * 1.2 + 128]   # same place on its plate


def test_parts_keep_their_filament(tmp_path):
    src = with_plates(project(tmp_path / "p.3mf"), 3)
    r = preview.assemble(str(src), output_path=str(tmp_path / "o.3mf"), name="Gift")
    with zipfile.ZipFile(r["output"]) as z:
        text = z.read("Metadata/model_settings.config").decode()
    block = re.search(r'<object id="(\d+)">\s*<metadata key="name" value="Gift"/>(.*?)</object>', text, re.S)
    assert re.findall(r'key="extruder" value="(\d)"', block.group(2)) == ["1", "1", "1", "1"]
    assert 'plater_name" value="Assembled - do not print"' in text


def test_refuses_an_unassembled_project(tmp_path):
    with pytest.raises(ValueError, match="not assembled"):
        preview.assemble(str(project(tmp_path / "p.3mf", assemble_view=False)))
