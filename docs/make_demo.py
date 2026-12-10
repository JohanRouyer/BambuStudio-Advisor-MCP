"""Build the demo gift of the README and run the assembly tools on it.

    .venv\\Scripts\\python.exe docs\\make_demo.py [output folder]          (default: output\\demo)

Writes, in the output folder:
- gift.3mf: a Bambu Studio project, one part per plate, with the Assembly view set to the finished gift;
- gift_preview.3mf: assemble_preview on it (assembled and exploded plates);
- gift_long.3mf, gift_long_preview.3mf: stretch_assembly to 180 mm long, then its assembled preview;
- scene.json: every part's triangles, assembled, exploded and stretched, for docs/render_demo.py.

The meshes are generated here (rounded boxes, a ring, a ribbon, a bow): no file to provide.
"""
import json
import math
import sys
import zipfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bambu_mcp import layout, preview, stretch  # noqa: E402

WHITE, RED, GOLD = 1, 2, 3
COLOURS = ["#F4F1EA", "#B3202A", "#D9A441"]
LONG = 180          # length of the stretched gift (mm)
GAP = 18            # space between the parts of the exploded view (mm)


# ---------------------------------------------------------------- meshes (vertices, faces), outward

def _fix(v, f):
    """Turn the faces outward (positive volume)."""
    v, f = np.asarray(v, float), np.asarray(f, int)
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    if np.einsum("ij,ij->i", a, np.cross(b, c)).sum() < 0:
        f = f[:, ::-1]
    return v, f


def _rounded_rect(sx, sy, r, seg=8):
    """Counter-clockwise outline of a rectangle with rounded corners."""
    r = max(min(r, sx / 2 - 0.01, sy / 2 - 0.01), 0.3)
    pts = []
    for k, (cx, cy) in enumerate([(1, 1), (-1, 1), (-1, -1), (1, -1)]):
        for j in range(seg + 1):
            a = math.pi / 2 * (k + j / seg)
            pts.append((cx * (sx / 2 - r) + r * math.cos(a), cy * (sy / 2 - r) + r * math.sin(a)))
    return np.array(pts)


def _loft(rings):
    """Closed solid through outlines [(points (n, 2), z)], bottom to top, with flat caps."""
    n = len(rings[0][0])
    v = [np.c_[p, np.full(n, z)] for p, z in rings]
    f = []
    for k in range(len(rings) - 1):
        a, b = k * n, (k + 1) * n
        for i in range(n):
            j = (i + 1) % n
            f += [(a + i, a + j, b + j), (a + i, b + j, b + i)]
    m = len(rings) * n
    v += [[[*rings[0][0].mean(0), rings[0][1]]], [[*rings[-1][0].mean(0), rings[-1][1]]]]
    top = (len(rings) - 1) * n
    for i in range(n):
        j = (i + 1) % n
        f += [(m, j, i), (m + 1, top + i, top + j)]
    return _fix(np.concatenate(v), f)


def rounded_box(sx, sy, z0, z1, r, bevel=1.0, x=0.0, y=0.0):
    """Box with rounded vertical edges and rounded top and bottom edges."""
    rings = []
    for k in range(4):        # bottom fillet
        a = math.pi / 2 * (1 - k / 3)
        rings.append((bevel * (1 - math.cos(a)), z0 + bevel * (1 - math.sin(a))))
    for k in range(4):        # top fillet
        a = math.pi / 2 * k / 3
        rings.append((bevel * (1 - math.cos(a)), z1 - bevel * (1 - math.cos(math.pi / 2 - a))))
    rings = [(_rounded_rect(sx - 2 * i, sy - 2 * i, r - i) + [x, y], z) for i, z in rings]
    return _loft(rings)


def ring(sx, sy, r, t, z0, z1):
    """Band all around a rounded box: outer size sx x sy, thickness t."""
    out, inn = _rounded_rect(sx, sy, r), _rounded_rect(sx - 2 * t, sy - 2 * t, r - t)
    n = len(out)
    v = np.concatenate([np.c_[out, np.full(n, z0)], np.c_[out, np.full(n, z1)],
                        np.c_[inn, np.full(n, z0)], np.c_[inn, np.full(n, z1)]])
    f = []
    for i in range(n):
        j = (i + 1) % n
        f += [(i, j, n + j), (i, n + j, n + i)]                          # outside
        f += [(2 * n + j, 2 * n + i, 3 * n + i), (2 * n + j, 3 * n + i, 3 * n + j)]  # inside
        f += [(3 * n + i, n + i, n + j), (3 * n + i, n + j, 3 * n + j)]      # top
        f += [(2 * n + i, 2 * n + j, j), (2 * n + i, j, i)]               # bottom
    return v, np.array(f)


def box(x0, x1, y0, y1, z0, z1):
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    return _fix(v, f)


def torus(R, a, b, nu=48, nv=14):
    """Ribbon loop in the XZ plane: radius R, section a thick (in plane) and b wide (along y)."""
    u, w = np.meshgrid(np.linspace(0, 2 * np.pi, nu, endpoint=False), np.linspace(0, 2 * np.pi, nv, endpoint=False),
                       indexing="ij")
    v = np.c_[((R + a * np.cos(w)) * np.cos(u)).ravel(), (b * np.sin(w)).ravel(),
              ((R + a * np.cos(w)) * np.sin(u)).ravel()]
    f = []
    for i in range(nu):
        for j in range(nv):
            p, q, s, t = i * nv + j, ((i + 1) % nu) * nv + j, ((i + 1) % nu) * nv + (j + 1) % nv, i * nv + (j + 1) % nv
            f += [(p, q, s), (p, s, t)]
    return _fix(v, f)


def sphere(r, nu=32, nv=16):
    v, f = [(0, 0, -r)], []
    for j in range(1, nv):
        t = -np.pi / 2 + np.pi * j / nv
        v += [(r * np.cos(t) * np.cos(2 * np.pi * i / nu), r * np.cos(t) * np.sin(2 * np.pi * i / nu), r * np.sin(t))
              for i in range(nu)]
    v.append((0, 0, r))
    top = len(v) - 1
    for i in range(nu):
        k = (i + 1) % nu
        f.append((0, 1 + k, 1 + i))
        f.append((top, 1 + (nv - 2) * nu + i, 1 + (nv - 2) * nu + k))
        for j in range(nv - 2):
            a, b = 1 + j * nu, 1 + (j + 1) * nu
            f += [(a + i, a + k, b + k), (a + i, b + k, b + i)]
    return _fix(v, f)


def moved(mesh, scale=(1, 1, 1), rot_y=0.0, rot_z=0.0, at=(0, 0, 0)):
    v, f = mesh
    v = v * scale
    cy, sy, cz, sz = math.cos(math.radians(rot_y)), math.sin(math.radians(rot_y)), math.cos(math.radians(rot_z)), \
        math.sin(math.radians(rot_z))
    v = v @ np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]]).T
    v = v @ np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]]).T
    return v + at, f


def merge(*meshes):
    vs, fs, n = [], [], 0
    for v, f in meshes:
        vs.append(v)
        fs.append(f + n)
        n += len(v)
    return np.concatenate(vs), np.concatenate(fs)


def gift() -> list:
    """(name, filament, (vertices, faces)) of every part, where they sit in the finished gift."""
    top = 67.0                                  # top of the lid
    w, t = 14.0, 1.4                            # ribbon width and thickness
    ribbon = merge(box(-53.4, 53.4, -w / 2, w / 2, top, top + t),                      # along x, over the top
                   box(-w / 2, w / 2, w / 2, 53.4, top, top + t),                      # along y, in two halves
                   box(-w / 2, w / 2, -53.4, -w / 2, top, top + t),
                   box(52, 53.4, -w / 2, w / 2, 48, top), box(-53.4, -52, -w / 2, w / 2, 48, top),
                   box(-w / 2, w / 2, 52, 53.4, 48, top), box(-w / 2, w / 2, -53.4, -52, 48, top))
    base = top + t
    loop = moved(torus(12, 1.6, w / 2 - 1), (1.7, 1, 1.05))
    d, tilt = 19.0, 32.0                        # loops: centre distance from the knot, lean outwards
    tail = box(-w / 2 + 1.5, w / 2 - 1.5, -30, 0, 0, 1.2)
    bow = merge(moved(loop, rot_y=tilt, at=(-d * math.cos(math.radians(tilt)), 0, base + 4 + d * math.sin(math.radians(tilt)))),
                moved(loop, rot_y=-tilt, at=(d * math.cos(math.radians(tilt)), 0, base + 4 + d * math.sin(math.radians(tilt)))),
                rounded_box(14, w - 1, base - 0.2, base + 10, 4, bevel=2.5),
                moved(tail, rot_z=-28, at=(-3, -4, base)), moved(tail, rot_z=28, at=(3, -4, base)))
    lo = bow[0][:, 2].min()
    bow = (bow[0] + [0, 0, base - lo - 0.2], bow[1])                    # resting on the ribbon
    return [
        ("base", WHITE, rounded_box(108, 108, 0, 6, 9, bevel=1.5)),
        ("box", RED, rounded_box(100, 100, 5, 62, 6, bevel=1.0)),
        ("ring", WHITE, ring(102.8, 102.8, 7.4, 1.6, 18, 30)),
        ("tag", GOLD, rounded_box(26, 3, 15, 33, 1.4, bevel=0.6, y=-52.7)),
        ("lid", RED, rounded_box(104.4, 104.4, 46, top, 8.2, bevel=2.0)),
        ("ribbon", GOLD, ribbon),
        ("bow", GOLD, bow),
    ]


# ---------------------------------------------------------------- the Bambu Studio project

NS = ('unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
      'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p"')


def _mesh_xml(v, f):
    return ("<mesh><vertices>" + "".join(f'<vertex x="{x:.4f}" y="{y:.4f}" z="{z:.4f}"/>' for x, y, z in v)
            + "</vertices><triangles>" + "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
            + "</triangles></mesh>")


def _t(x, y, z):
    return f"1 0 0 0 1 0 0 0 1 {x:.4f} {y:.4f} {z:.4f}"


def write_project(parts, out: Path):
    stride, cols = 256 * 1.2, math.ceil(math.sqrt(len(parts)))
    res, items, objs, plates, asm, rels, files = [], [], [], [], [], [], {}
    for i, (name, ext, (v, f)) in enumerate(parts, start=1):
        lo, hi = v.min(0), v.max(0)
        c = [(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, lo[2]]
        files[f"3D/Objects/object_{i}.model"] = (f'<?xml version="1.0" encoding="UTF-8"?>\n<model {NS}><resources>'
                                                 f'<object id="{100 + i}" type="model">{_mesh_xml(v - c, f)}</object>'
                                                 "</resources><build/></model>")
        res.append(f'<object id="{i}" type="model"><components><component p:path="/3D/Objects/object_{i}.model" '
                   f'objectid="{100 + i}" transform="{_t(0, 0, 0)}"/></components></object>')
        col, row = (i - 1) % cols, (i - 1) // cols
        items.append(f'<item objectid="{i}" transform="{_t(col * stride + 128, -row * stride + 128, 0)}" '
                     'printable="1"/>')
        objs.append(f'<object id="{i}"><metadata key="name" value="{name}"/><metadata key="extruder" value="{ext}"/>'
                    f'<part id="1" subtype="normal_part"><metadata key="name" value="{name}"/>'
                    '<metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/></part></object>')
        plates.append(f'<plate><metadata key="plater_id" value="{i}"/><metadata key="plater_name" value="{name}"/>'
                      f'<metadata key="locked" value="false"/><model_instance><metadata key="object_id" value="{i}"/>'
                      f'<metadata key="instance_id" value="0"/><metadata key="identify_id" value="{100 + i}"/>'
                      "</model_instance></plate>")
        asm.append(f'<assemble_item object_id="{i}" instance_id="0" transform="{_t(*c)}" offset="0 0 0" />')
        rels.append(f'<Relationship Target="/3D/Objects/object_{i}.model" Id="rel-{i}" '
                    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>')
    settings = {"filament_colour": COLOURS, "filament_type": ["PLA"] * len(COLOURS),
                "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "250"}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/'
                   'vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/'
                   'vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" '
                   'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
        z.writestr("3D/3dmodel.model", f'<?xml version="1.0" encoding="UTF-8"?>\n<model {NS}><resources>'
                   f'{"".join(res)}</resources><build>{"".join(items)}</build></model>')
        z.writestr("3D/_rels/3dmodel.model.rels", '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="'
                   f'http://schemas.openxmlformats.org/package/2006/relationships">{"".join(rels)}</Relationships>')
        for n, text in files.items():
            z.writestr(n, text)
        z.writestr("Metadata/model_settings.config", '<?xml version="1.0" encoding="UTF-8"?>\n<config>'
                   f'{"".join(objs)}{"".join(plates)}<assemble>{"".join(asm)}</assemble></config>')
        z.writestr("Metadata/project_settings.config", json.dumps(settings))


def parts_of(path: Path, name: str) -> list:
    """(part name, extruder, world vertices, faces) of an object written by assemble_preview."""
    data = layout._read(str(path))
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n).decode() for n in z.namelist() if n.startswith("3D/") and n.endswith(".model")}
    meshes, comps = stretch._meshes(files), stretch._components(data["text"], layout.MODEL)
    oid = next(k for k, o in data["objects"].items() if o.get("name") == name)
    out = []
    for (fp, sub, m), part in zip(comps[oid], data["objects"][oid]["parts"]):
        v, f = meshes[(fp, sub)]
        out.append((part["name"], part["extruder"], stretch._apply(m, v), f))
    return out


def main(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    src = folder / "gift.3mf"
    write_project(gift(), src)
    shown = preview.assemble(str(src), output_path=str(folder / "gift_preview.3mf"), gap=GAP)
    long = stretch.stretch(str(src), [LONG, None, None], "box", output_path=str(folder / "gift_long.3mf"))
    preview.assemble(long["output"], views=["assembled"], output_path=str(folder / "gift_long_preview.3mf"))
    asm = parts_of(folder / "gift_preview.3mf", "Assembled")
    exp = {p[0]: p for p in parts_of(folder / "gift_preview.3mf", "Assembled (exploded)")}
    lng = {p[0]: p for p in parts_of(folder / "gift_long_preview.3mf", "Assembled")}
    scene = {"colours": COLOURS, "parts": [
        {"name": n, "colour": COLOURS[int(e) - 1], "faces": f.tolist(), "assembled": np.round(v, 3).tolist(),
         "exploded": np.round(exp[n][2], 3).tolist(), "long": np.round(lng[n][2], 3).tolist()}
        for n, e, v, f in asm]}
    (folder / "scene.json").write_text(json.dumps(scene))
    print(json.dumps({"exploded": {k: v for k, v in shown["plates"][1].items() if k != "moves"},
                      "moves": [(m["part"], m["direction"]) for m in shown["plates"][1]["moves"]],
                      "long": [(o["name"], o.get("role"), o.get("size_after_mm")) for o in long["objects"]]},
                     indent=1))


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "output" / "demo")
