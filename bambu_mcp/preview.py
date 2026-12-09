"""A plate that shows the finished object: every part where Bambu Studio's Assembly view puts it,
gathered in one object (one part per piece, each with its own filament) on a new plate."""
import math
import re
import shutil
import uuid
import zipfile
from pathlib import Path

import numpy as np

from . import geometry, layout, stretch

GAP = 1 / 5     # Bambu Studio leaves a fifth of the bed between plates


def _cols(count: int) -> int:
    return max(1, math.ceil(math.sqrt(count) - 1e-9))


def _bed(project: dict) -> tuple[float, float, float, float]:
    """(x min, y min, width, depth) of the project's printer bed."""
    try:
        xs, ys = zip(*(map(float, c.split("x")) for c in project["printable_area"]))
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
    except (KeyError, ValueError, TypeError):
        w, d, _ = geometry.bed()
        return 0.0, 0.0, w, d


def _origin(index: int, count: int, bed: tuple) -> np.ndarray:
    """World position of plate number index (0-based) when the project has count plates."""
    cols = _cols(count)
    return np.array([(index % cols) * bed[2] * (1 + GAP), -(index // cols) * bed[3] * (1 + GAP), 0.0])


def _translate(m: np.ndarray, d: np.ndarray) -> np.ndarray:
    m = m.copy()
    m[:3, 3] += d
    return m


def assemble(path: str, objects: list | None = None, name: str = "Assembled",
             plate_name: str = "Assembled - do not print", output_path: str | None = None) -> dict:
    """Write a copy of the 3MF with a new plate showing the assembled object. See server.assemble_preview."""
    src = Path(path)
    data = layout._read(path)
    if not data["settings"]:
        raise ValueError("Not a Bambu Studio project (no Metadata/model_settings.config).")
    settings = data["settings"].decode("utf-8")
    names_of = {oid: (o.get("name") or f"object {oid}") for oid, o in data["objects"].items()}
    if name in names_of.values():
        raise ValueError(f"The project already has an object named {name!r}: choose another `name`.")
    view = {m.group(1): geometry._transform(m.group(2)) for m in re.finditer(
        r'<assemble_item object_id="(\d+)" instance_id="0" transform="([^"]+)"', settings)}
    chosen = (layout._match(data, objects) if objects
              else [it for it in data["items"] if it["object_id"] in view])
    missing = [names_of.get(it["object_id"]) for it in chosen if it["object_id"] not in view]
    if missing or not chosen:
        raise ValueError(f"No position in Bambu Studio's Assembly view for: {missing or 'any object'}. "
                         "Arrange the parts there (Assembly view) and save the project first.")

    boxes = {it["object_id"]: layout._bbox(layout._world(it, view[it["object_id"]])) for it in chosen}
    ids = list(boxes)
    meets = any(np.all(boxes[a]["min"] < boxes[b]["max"]) and np.all(boxes[b]["min"] < boxes[a]["max"])
                for i, a in enumerate(ids) for b in ids[i + 1:])
    if len(ids) > 1 and not meets:
        raise ValueError("The parts are not assembled: in Bambu Studio's Assembly view no part touches another. "
                         "Place them as in the finished object there, save, and try again.")

    with zipfile.ZipFile(src) as z:
        names = z.namelist()
        files = {n: z.read(n).decode("utf-8") for n in names if n.startswith("3D/") and n.endswith(".model")}
        rels_name = "3D/_rels/3dmodel.model.rels"
        rels = z.read(rels_name).decode("utf-8") if rels_name in names else None
    meshes = stretch._meshes(files)
    comps = stretch._components(data["text"], layout.MODEL)

    pieces = []        # (part name, extruder, transform in the assembly, vertices, triangles)
    for it in chosen:
        oid = it["object_id"]
        obj = data["objects"].get(oid, {})
        for i, (fp, sub, c) in enumerate(comps.get(oid, [])):
            part = obj.get("parts", [])[i] if i < len(obj.get("parts", [])) else {}
            if part.get("subtype", "normal_part") != "normal_part" or (fp, sub) not in meshes:
                continue
            v, t = meshes[(fp, sub)]
            pieces.append((part.get("name") or names_of.get(oid), part.get("extruder") or obj.get("extruder") or "1",
                           view[oid] @ c, v, t))
    pts = np.concatenate([stretch._apply(m, v) for _, _, m, v, _ in pieces])
    lo, hi = pts.min(0), pts.max(0)
    centre = np.array([-(lo[0] + hi[0]) / 2, -(lo[1] + hi[1]) / 2, -lo[2]])

    # ---- the new plate, and the old plates moved if Bambu Studio lays them out on more columns ----
    plate_ids = [int(x) for x in re.findall(r'<metadata key="plater_id" value="(\d+)"', settings)]
    count = max(plate_ids, default=0)
    bed = _bed(data["project"])
    shifts = {str(p): _origin(p - 1, count + 1, bed) - _origin(p - 1, count, bed) for p in range(1, count + 1)}
    on_plate = {oid: p["plate"] for oid, p in data["plates"].items()}
    plate_centre = _origin(count, count + 1, bed) + [bed[0] + bed[2] / 2, bed[1] + bed[3] / 2, 0]
    item = np.eye(4)
    item[:3, 3] = plate_centre

    # ---- 3D model: one object, one component per piece ----
    model = data["text"]
    uuids = "p:UUID" in model
    uid = (lambda: f' p:UUID="{uuid.uuid4()}"') if uuids else (lambda: "")
    new = max(int(x) for x in re.findall(r'<object id="(\d+)"', model + "".join(files.values()))) + 1
    path_new = f"3D/Objects/object_{new}.model"
    head = next((t.split("<resources>")[0] for n, t in files.items() if n != layout.MODEL and "<resources>" in t),
                None) or model.split("<resources>")[0]
    mesh_xml, comp_xml, part_cfg = [], [], []
    for i, (pname, ext, m, v, t) in enumerate(pieces):
        sub = new + 1 + i
        a = _translate(m, centre)
        verts = "".join(f'<vertex x="{x:.7g}" y="{y:.7g}" z="{z:.7g}"/>' for x, y, z in v)
        tris = "".join(f'<triangle v1="{p}" v2="{q}" v3="{r}"/>' for p, q, r in t)
        mesh_xml.append(f'  <object id="{sub}"{uid()} type="model">\n   <mesh><vertices>{verts}</vertices>'
                        f"<triangles>{tris}</triangles></mesh>\n  </object>")
        comp_xml.append(f'    <component p:path="/{path_new}" objectid="{sub}"{uid()} '
                        f'transform="{layout._matrix_attr(a)}"/>')
        part_cfg.append(f'    <part id="{sub}" subtype="normal_part">\n      <metadata key="name" value="{pname}"/>\n'
                        f'      <metadata key="matrix" value="{" ".join(f"{x:.10g}" for x in a.reshape(-1))}"/>\n'
                        f'      <metadata key="extruder" value="{ext}"/>\n    </part>')
    obj_file = head + "<resources>\n" + "\n".join(mesh_xml) + "\n </resources>\n <build/>\n</model>\n"

    index = {i: it["object_id"] for i, it in enumerate(data["items"])}
    counter = iter(range(len(data["items"])))

    def move(m):      # items keep their place on their own plate
        oid = index[next(counter)]
        d = shifts.get(on_plate.get(oid) or "")
        if d is None or not np.any(d):
            return m.group(0)
        attrs = m.group(1)
        mm = geometry._transform(geometry._MATRIX.search(attrs).group(1) if geometry._MATRIX.search(attrs) else None)
        attr = f'transform="{layout._matrix_attr(_translate(mm, d))}"'
        attrs = geometry._MATRIX.sub(attr, attrs, count=1) if geometry._MATRIX.search(attrs) else attrs + " " + attr
        return f"<item {attrs}/>"
    model = re.sub(r"<item ([^>]*)/>", move, model)
    model = model.replace("</resources>", f' <object id="{new}"{uid()} type="model">\n  <components>\n'
                          + "\n".join(comp_xml) + "\n  </components>\n </object>\n </resources>", 1)
    model = model.replace("</build>", f'  <item objectid="{new}"{uid()} transform="{layout._matrix_attr(item)}" '
                          'printable="1"/>\n </build>', 1)
    if rels is not None:
        rels = rels.replace("</Relationships>", f' <Relationship Target="/{path_new}" Id="rel-{new}" '
                            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n</Relationships>')

    # ---- Bambu settings: the object, its plate, its place in the Assembly view ----
    ident = max((int(x) for x in re.findall(r'identify_id" value="(\d+)"', settings)), default=0) + 100
    obj_cfg = (f'  <object id="{new}">\n    <metadata key="name" value="{name}"/>\n'
               f'    <metadata key="extruder" value="1"/>\n' + "\n".join(part_cfg) + "\n  </object>\n")
    plate_cfg = (f'  <plate>\n    <metadata key="plater_id" value="{count + 1}"/>\n'
                 f'    <metadata key="plater_name" value="{plate_name}"/>\n    <metadata key="locked" value="false"/>\n'
                 f'    <model_instance>\n      <metadata key="object_id" value="{new}"/>\n'
                 f'      <metadata key="instance_id" value="0"/>\n      <metadata key="identify_id" value="{ident}"/>\n'
                 "    </model_instance>\n  </plate>\n")
    first = settings.find("<plate>")
    settings = (settings[:first] + obj_cfg.lstrip() + "  " + settings[first:] if first >= 0
                else settings.replace("</config>", obj_cfg + "</config>"))
    last = settings.rfind("</plate>")
    settings = (settings[:last + 8] + "\n" + plate_cfg + settings[last + 8:] if last >= 0
                else settings.replace("</config>", plate_cfg + "</config>"))
    asm = f'   <assemble_item object_id="{new}" instance_id="0" transform="{layout._matrix_attr(item)}" offset="0 0 0" />\n'
    settings = (settings.replace("</assemble>", asm + "  </assemble>", 1) if "</assemble>" in settings
                else settings.replace("</config>", f"  <assemble>\n{asm}  </assemble>\n</config>"))

    out = Path(output_path) if output_path else src.with_name(f"{src.stem}_claude{src.suffix}")
    tmp = out.with_suffix(out.suffix + ".tmp")
    with zipfile.ZipFile(src) as z, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as w:
        for info in z.infolist():
            n = info.filename
            if n == layout.MODEL:
                w.writestr(info, model.encode("utf-8"))
            elif n == layout.MODEL_SETTINGS:
                w.writestr(info, settings.encode("utf-8"))
            elif n == rels_name and rels is not None:
                w.writestr(info, rels.encode("utf-8"))
            else:
                w.writestr(info, z.read(n))
        w.writestr(path_new, obj_file.encode("utf-8"))
    if out.resolve() == src.resolve():
        shutil.copy2(src, src.with_name(f"{src.stem}.backup{src.suffix}"))
    tmp.replace(out)

    size = hi - lo
    warnings = [f"The assembled object ({' x '.join(map(str, layout._r(size)))} mm) is larger than the plate: "
                "it is only a preview."] if size[0] > bed[2] or size[1] > bed[3] else []
    return {"output": str(out), "object": name, "plate": count + 1, "plate_name": plate_name,
            "size_mm": layout._r(size), "parts": [p[0] for p in pieces], "warnings": warnings,
            "note": f"Plate {count + 1} shows the finished object, each part in its own filament colour. It is a "
                    "preview: don't print that plate (skip it, or delete it before 'Print all')."}
