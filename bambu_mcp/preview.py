"""Plates that show the finished object: every part where Bambu Studio's Assembly view puts it (or as
an assembled object holds them), gathered in one object (one part per piece, each with its own
filament) on a new plate. The exploded view pulls the same parts apart, so each one can be seen."""
import math
import re
import shutil
import uuid
import zipfile
from pathlib import Path

import numpy as np

from . import geometry, layout, stretch

GAP = 1 / 5         # Bambu Studio leaves a fifth of the bed between plates
VIEWS = ("assembled", "exploded")
CENTRED = 0.02      # a piece whose centre is this close to the core's (in core half-sizes) leaves upwards
WRAP = 0.1          # a piece reaching this close (in core half-sizes) to both faces of the core on an axis wraps it
POST = 2.0          # width (mm) of the posts that fill the empty heights of the exploded view
POST_OVERLAP = 0.5  # how far (mm) a post goes into the pieces it joins


def _cols(count: int) -> int:
    return max(1, math.ceil(math.sqrt(count) - 1e-9))


def _bed(project: dict) -> tuple[float, float, float, float, float]:
    """(x min, y min, width, depth, height) of the project's printer bed."""
    try:
        xs, ys = zip(*(map(float, c.split("x")) for c in project["printable_area"]))
        height = float(project.get("printable_height") or geometry.bed()[2])
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), height
    except (KeyError, ValueError, TypeError):
        w, d, h = geometry.bed()
        return 0.0, 0.0, w, d, h


def _origin(index: int, count: int, bed: tuple) -> np.ndarray:
    """World position of plate number index (0-based) when the project has count plates."""
    cols = _cols(count)
    return np.array([(index % cols) * bed[2] * (1 + GAP), -(index // cols) * bed[3] * (1 + GAP), 0.0])


def _translate(m: np.ndarray, d: np.ndarray) -> np.ndarray:
    m = m.copy()
    m[:3, 3] += d
    return m


def _explode(lo: np.ndarray, hi: np.ndarray, gap: float) -> tuple[np.ndarray, list]:
    """Offsets (n, 3) that pull the pieces apart, and the direction each one left in.

    The biggest piece (the core) stays. Every other piece leaves along the axis where its centre is
    furthest from the core's, measured in core half-sizes (a lid goes up, a tray down, a buckle out to
    the front), but never along an axis where it wraps the core, reaching both faces: a ring around a
    box goes up or down, a U-shaped band slides off its open side. A piece centred on the core leaves
    upwards. Pieces leave in order, the nearest first, each just far enough to clear by `gap` every
    piece already placed in its way."""
    n = len(lo)
    core = int(np.argmax(np.prod(hi - lo, axis=1)))
    half = np.maximum((hi[core] - lo[core]) / 2, 1e-6)
    r = ((lo + hi) / 2 - (lo[core] + hi[core]) / 2) / half
    off = np.zeros((n, 3))
    way = [None] * n
    placed = [core]
    for i in sorted(range(n), key=lambda k: np.abs(r[k]).max()):
        if i == core:
            continue
        wraps = (lo[i] <= lo[core] + WRAP * half) & (hi[i] >= hi[core] - WRAP * half)
        free = [k for k in range(3) if not wraps[k]] or [0, 1, 2]
        a = max(free, key=lambda k: abs(r[i, k]))
        s = 1.0 if r[i, a] >= 0 else -1.0
        if abs(r[i, a]) < CENTRED:
            a, s = (2 if 2 in free else free[0]), 1.0
        others = [k for k in range(3) if k != a]
        busy = True
        while busy:
            busy = False
            li, hi_i = lo[i] + off[i], hi[i] + off[i]
            for j in placed:
                lj, hj = lo[j] + off[j], hi[j] + off[j]
                if not all(li[k] < hj[k] - 1e-6 and lj[k] < hi_i[k] - 1e-6 for k in others):
                    continue      # not in the way
                if li[a] >= hj[a] + gap - 1e-6 or hi_i[a] <= lj[a] - gap + 1e-6:
                    continue      # already clear
                off[i, a] += (hj[a] + gap - li[a]) if s > 0 else (lj[a] - gap - hi_i[a])
                busy = True
                break
        way[i] = ("+" if s > 0 else "-") + "xyz"[a]
        placed.append(i)
    return off, way


def _fit_gap(lo: np.ndarray, hi: np.ndarray, gap: float, height: float) -> float:
    """The gap, made smaller (to the tenth of a mm) if the exploded view would be taller than the printer
    can slice."""
    def tall(g):
        off = _explode(lo, hi, g)[0]
        return float((hi[:, 2] + off[:, 2]).max() - (lo[:, 2] + off[:, 2]).min())
    if tall(gap) <= height:
        return gap
    a, b = 0.0, gap
    while b - a > 0.05:
        a, b = ((a + b) / 2, b) if tall((a + b) / 2) <= height else (a, (a + b) / 2)
    return math.floor(a * 10) / 10


def _post(x: float, y: float, z0: float, z1: float, w: float = POST) -> tuple[np.ndarray, np.ndarray]:
    """A thin square post from z0 to z1 centred on (x, y): vertices and outward-facing triangles."""
    h = w / 2
    v = np.array([(x - h, y - h, z0), (x + h, y - h, z0), (x + h, y + h, z0), (x - h, y + h, z0),
                  (x - h, y - h, z1), (x + h, y - h, z1), (x + h, y + h, z1), (x - h, y + h, z1)])
    t = np.array([(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
                  (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)])
    return v, t


def _posts(lo: np.ndarray, hi: np.ndarray) -> list:
    """(piece above, vertices, triangles) of the posts that fill every height where no piece is: Bambu
    Studio refuses to slice an object with empty layers. Each one stands under the piece just above the
    gap, on its centre (the explosion axis)."""
    order = np.argsort(lo[:, 2])
    out, top = [], hi[order[0], 2]
    for i in order[1:]:
        if lo[i, 2] > top + 1e-6:
            x, y = (lo[i, :2] + hi[i, :2]) / 2
            out.append((int(i), *_post(x, y, top - POST_OVERLAP, lo[i, 2] + POST_OVERLAP)))
        top = max(top, hi[i, 2])
    return out


def _is_copy(data: dict, oid: str, names: set) -> bool:
    """An object made of copies of the others (an earlier preview, an assembly made by hand)."""
    obj = data["objects"].get(oid, {})
    parts = [p for p in obj.get("parts", []) if p["subtype"] == "normal_part"]
    others = names - {obj.get("name")}
    return len(parts) > 1 and all(p["name"] in others for p in parts)


def _pieces(data: dict, comps: dict, meshes: dict, objects: list | None, assembly: str | None) -> list:
    """(part name, extruder, transform in the assembly, vertices, triangles) of every piece."""
    settings = data["settings"].decode("utf-8")
    names_of = {oid: (o.get("name") or f"object {oid}") for oid, o in data["objects"].items()}

    def parts(oid, place):
        obj = data["objects"].get(oid, {})
        out = []
        for i, (fp, sub, c) in enumerate(comps.get(oid, [])):
            part = obj.get("parts", [])[i] if i < len(obj.get("parts", [])) else {}
            if part.get("subtype", "normal_part") != "normal_part" or (fp, sub) not in meshes:
                continue
            v, t = meshes[(fp, sub)]
            out.append((part.get("name") or names_of.get(oid), part.get("extruder") or obj.get("extruder") or "1",
                        place @ c, v, t))
        return out

    if assembly:
        item = layout._match(data, [assembly])[0]
        pieces = parts(item["object_id"], np.eye(4))
        if len(pieces) < 2:
            raise ValueError(f"{names_of.get(item['object_id'])!r} has fewer than two parts: it is not an "
                             "assembly. Name the object that holds a copy of every part, in place.")
        return pieces

    view = {m.group(1): geometry._transform(m.group(2)) for m in re.finditer(
        r'<assemble_item object_id="(\d+)" instance_id="0" transform="([^"]+)"', settings)}
    names = set(names_of.values())
    chosen = (layout._match(data, objects) if objects
              else [it for it in data["items"] if it["object_id"] in view
                    and not _is_copy(data, it["object_id"], names)])
    missing = [names_of.get(it["object_id"]) for it in chosen if it["object_id"] not in view]
    if missing or not chosen:
        raise ValueError(f"No position in Bambu Studio's Assembly view for: {missing or 'any object'}. "
                         "Arrange the parts there (Assembly view) and save the project first, or pass "
                         "`assembly`: an object that holds a copy of every part, in place.")
    boxes = {it["object_id"]: layout._bbox(layout._world(it, view[it["object_id"]])) for it in chosen}
    ids = list(boxes)
    meets = any(np.all(boxes[a]["min"] < boxes[b]["max"]) and np.all(boxes[b]["min"] < boxes[a]["max"])
                for i, a in enumerate(ids) for b in ids[i + 1:])
    if len(ids) > 1 and not meets:
        raise ValueError("The parts are not assembled: in Bambu Studio's Assembly view no part touches another. "
                         "Place them as in the finished object there and save, or pass `assembly`: an object "
                         "that holds a copy of every part, in place.")
    return [p for it in chosen for p in parts(it["object_id"], view[it["object_id"]])]


def assemble(path: str, objects: list | None = None, name: str = "Assembled",
             plate_name: str = "Assembled - do not print", output_path: str | None = None,
             views: list | None = None, assembly: str | None = None, gap: float | None = None,
             exploded_plate_name: str = "Exploded - do not print") -> dict:
    """Write a copy of the 3MF with new plates showing the assembled object. See server.assemble_preview."""
    src = Path(path)
    data = layout._read(path)
    if not data["settings"]:
        raise ValueError("Not a Bambu Studio project (no Metadata/model_settings.config).")
    views = list(dict.fromkeys(views or VIEWS))
    if not views or any(v not in VIEWS for v in views):
        raise ValueError(f"views: one or both of {list(VIEWS)}.")
    if gap is not None and gap < 0:
        raise ValueError("gap: a distance in mm, 0 or more.")
    settings = data["settings"].decode("utf-8")
    names_of = {oid: (o.get("name") or f"object {oid}") for oid, o in data["objects"].items()}
    obj_names = {"assembled": name, "exploded": f"{name} (exploded)"}
    for v in views:
        if obj_names[v] in names_of.values():
            raise ValueError(f"The project already has an object named {obj_names[v]!r}: choose another `name`.")

    with zipfile.ZipFile(src) as z:
        names = z.namelist()
        files = {n: z.read(n).decode("utf-8") for n in names if n.startswith("3D/") and n.endswith(".model")}
        rels_name = "3D/_rels/3dmodel.model.rels"
        rels = z.read(rels_name).decode("utf-8") if rels_name in names else None
    meshes = stretch._meshes(files)
    comps = stretch._components(data["text"], layout.MODEL)
    pieces = _pieces(data, comps, meshes, objects, assembly)

    boxes = [layout._bbox(stretch._apply(m, v)) for _, _, m, v, _ in pieces]
    lo = np.array([b["min"] for b in boxes])
    hi = np.array([b["max"] for b in boxes])
    bed = _bed(data["project"])
    offsets, ways = np.zeros((len(pieces), 3)), [None] * len(pieces)
    if "exploded" in views:
        if gap is None:
            gap = _fit_gap(lo, hi, max(5.0, round(0.1 * float((hi.max(0) - lo.min(0)).max()))), bed[4])
        offsets, ways = _explode(lo, hi, gap)

    # ---- the new plates, and the old plates moved if Bambu Studio lays them out on more columns ----
    plate_ids = [int(x) for x in re.findall(r'<metadata key="plater_id" value="(\d+)"', settings)]
    count = max(plate_ids, default=0)
    total = count + len(views)
    shifts = {str(p): _origin(p - 1, total, bed) - _origin(p - 1, count, bed) for p in range(1, count + 1)}
    on_plate = {oid: p["plate"] for oid, p in data["plates"].items()}

    model = data["text"]
    uuids = "p:UUID" in model
    uid = (lambda: f' p:UUID="{uuid.uuid4()}"') if uuids else (lambda: "")
    head = next((t.split("<resources>")[0] for n, t in files.items() if n != layout.MODEL and "<resources>" in t),
                None) or model.split("<resources>")[0]
    next_id = max(int(x) for x in re.findall(r'<object id="(\d+)"', model + "".join(files.values()))) + 1
    ident = max((int(x) for x in re.findall(r'identify_id" value="(\d+)"', settings)), default=0) + 100

    new_files, objects_xml, items_xml, rels_xml, obj_cfgs, plate_cfgs, asm_xml, report = {}, [], [], [], [], [], [], []
    for k, view_name in enumerate(views):
        shown = list(pieces)
        mats = [m if view_name == "assembled" else _translate(m, offsets[i]) for i, (_, _, m, _, _) in enumerate(pieces)]
        posts = _posts(lo + offsets, hi + offsets) if view_name == "exploded" else []
        for i, v, t in posts:     # in the assembly's frame already, in the colour of the piece above
            shown.append(("explosion axis (preview only)", pieces[i][1], np.eye(4), v, t))
            mats.append(np.eye(4))
        pts = np.concatenate([stretch._apply(m, p[3]) for m, p in zip(mats, shown)])
        plo, phi = pts.min(0), pts.max(0)
        centre = np.array([-(plo[0] + phi[0]) / 2, -(plo[1] + phi[1]) / 2, -plo[2]])
        plate_no = count + 1 + k
        item = np.eye(4)
        item[:3, 3] = _origin(plate_no - 1, total, bed) + [bed[0] + bed[2] / 2, bed[1] + bed[3] / 2, 0]

        new = next_id
        next_id += 1 + len(shown)
        path_new = f"3D/Objects/object_{new}.model"
        mesh_xml, comp_xml, part_cfg = [], [], []
        for i, ((pname, ext, _, v, t), m) in enumerate(zip(shown, mats)):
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
        new_files[path_new] = head + "<resources>\n" + "\n".join(mesh_xml) + "\n </resources>\n <build/>\n</model>\n"
        objects_xml.append(f' <object id="{new}"{uid()} type="model">\n  <components>\n'
                           + "\n".join(comp_xml) + "\n  </components>\n </object>\n")
        items_xml.append(f'  <item objectid="{new}"{uid()} transform="{layout._matrix_attr(item)}" printable="1"/>\n')
        rels_xml.append(f' <Relationship Target="/{path_new}" Id="rel-{new}" '
                        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n')
        obj_cfgs.append(f'  <object id="{new}">\n    <metadata key="name" value="{obj_names[view_name]}"/>\n'
                        f'    <metadata key="extruder" value="1"/>\n' + "\n".join(part_cfg) + "\n  </object>\n")
        pname = plate_name if view_name == "assembled" else exploded_plate_name
        plate_cfgs.append(f'  <plate>\n    <metadata key="plater_id" value="{plate_no}"/>\n'
                          f'    <metadata key="plater_name" value="{pname}"/>\n    <metadata key="locked" value="false"/>\n'
                          f'    <model_instance>\n      <metadata key="object_id" value="{new}"/>\n'
                          f'      <metadata key="instance_id" value="0"/>\n'
                          f'      <metadata key="identify_id" value="{ident + k}"/>\n'
                          "    </model_instance>\n  </plate>\n")
        asm_xml.append(f'   <assemble_item object_id="{new}" instance_id="0" '
                       f'transform="{layout._matrix_attr(item)}" offset="0 0 0" />\n')
        size = phi - plo
        warnings = []
        if size[0] > bed[2] or size[1] > bed[3]:
            warnings.append(f"The {view_name} object ({' x '.join(map(str, layout._r(size)))} mm) is larger than "
                            "the plate: it is only a preview.")
        if size[2] > bed[4]:
            warnings.append(f"The {view_name} object is {layout._r([size[2]])[0]} mm tall, more than the printer's "
                            f"{bed[4]:g} mm: Bambu Studio will refuse to slice that plate"
                            + (" (try a smaller `gap`)." if view_name == "exploded" else "."))
        entry = {"view": view_name, "plate": plate_no, "plate_name": pname, "object": obj_names[view_name],
                 "size_mm": layout._r(size), "warnings": warnings}
        if view_name == "exploded":
            entry["gap_mm"] = gap
            entry["posts"] = len(posts)
            entry["moves"] = [{"part": p[0], "direction": w or "stays",
                               "offset_mm": layout._r(offsets[i])} for i, (p, w) in enumerate(zip(pieces, ways))]
        report.append(entry)

    # ---- 3D model ----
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
    model = model.replace("</resources>", "".join(objects_xml) + " </resources>", 1)
    model = model.replace("</build>", "".join(items_xml) + " </build>", 1)
    if rels is not None:
        rels = rels.replace("</Relationships>", "".join(rels_xml) + "</Relationships>")

    # ---- Bambu settings: the objects, their plates, their place in the Assembly view ----
    first = settings.find("<plate>")
    obj_cfg = "".join(obj_cfgs)
    settings = (settings[:first] + obj_cfg.lstrip() + "  " + settings[first:] if first >= 0
                else settings.replace("</config>", obj_cfg + "</config>"))
    last = settings.rfind("</plate>")
    plate_cfg = "".join(plate_cfgs)
    settings = (settings[:last + 8] + "\n" + plate_cfg + settings[last + 8:] if last >= 0
                else settings.replace("</config>", plate_cfg + "</config>"))
    asm = "".join(asm_xml)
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
        for n, text in new_files.items():
            w.writestr(n, text.encode("utf-8"))
    if out.resolve() == src.resolve():
        shutil.copy2(src, src.with_name(f"{src.stem}.backup{src.suffix}"))
    tmp.replace(out)

    shows = {"assembled": "the finished object", "exploded": "its parts pulled apart (exploded view)"}
    note = "; ".join(f"plate {r['plate']} shows {shows[r['view']]}" for r in report)
    return {"output": str(out), "plates": report, "parts": [p[0] for p in pieces],
            "warnings": [w for r in report for w in r["warnings"]],
            "note": note[0].upper() + note[1:] + ", each part in its own filament colour. These are previews: "
                    "don't print them (skip them, or delete them before 'Print all')."
                    + (" Thin posts (\"explosion axis\") join the parts pulled apart vertically: Bambu Studio "
                       "refuses to slice an object with empty layers." if any(r.get("posts") for r in report) else "")}
