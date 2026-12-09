"""Lengthen or shorten an assembled project without distorting its details.

The parts are taken where they sit in the finished object (Bambu Studio's Assembly view, or an object
whose parts are the assembled pieces). One piecewise-linear map per axis is applied to the whole
assembly: it changes length only in slices where every surface is flat along that axis and where no
small part (a band, a buckle...) lies. Fits between parts are therefore kept exactly, details keep
their size, and parts that only rest on the assembly (a bow on top) are moved, not deformed."""
import re
import shutil
import zipfile
from pathlib import Path

import numpy as np

from . import geometry, layout

VERTEX = re.compile(r'<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"\s*/>')
TRIANGLE = re.compile(r'<triangle v1="(\d+)" v2="(\d+)" v3="(\d+)"')
OBJECT = re.compile(r'<object id="(\d+)"[^>]*>(.*?)</object>', re.S)
COMPONENT = re.compile(r"<component ([^>]*)/>")


def _components(text: str, default_path: str) -> dict:
    out = {}
    for m in OBJECT.finditer(text):
        comps = COMPONENT.findall(m.group(2))
        if comps:
            out[m.group(1)] = [
                ((re.search(r'p:path="([^"]+)"', c).group(1) if 'p:path="' in c else default_path).lstrip("/"),
                 re.search(r'objectid="(\d+)"', c).group(1),
                 geometry._transform(geometry._MATRIX.search(c).group(1) if geometry._MATRIX.search(c) else None))
                for c in comps]
        elif "<mesh" in m.group(2):
            out[m.group(1)] = [(default_path.lstrip("/"), m.group(1), np.eye(4))]
    return out


def _meshes(files: dict) -> dict:
    """{(file, object id): (vertices (n, 3), triangles (m, 3))} of every mesh object."""
    out = {}
    for name, text in files.items():
        for m in OBJECT.finditer(text):
            if "<mesh" not in m.group(2):
                continue
            v = np.array(VERTEX.findall(m.group(2)), dtype=np.float64).reshape(-1, 3)
            t = np.array(TRIANGLE.findall(m.group(2)), dtype=np.int64).reshape(-1, 3)
            out[(name, m.group(1))] = (v, t)
    return out


def _apply(m: np.ndarray, pts: np.ndarray) -> np.ndarray:
    return pts @ m[:3, :3].T + m[:3, 3]


def _replace_vertices(text: str, sub: str, verts: np.ndarray) -> str:
    """Rewrite the vertex list of one mesh object of a .model file, keeping everything else."""
    for m in OBJECT.finditer(text):
        if m.group(1) != sub:
            continue
        body, it = m.group(2), iter(verts)

        def one(_):
            x, y, z = next(it)
            return f'<vertex x="{x:.7g}" y="{y:.7g}" z="{z:.7g}"/>'
        new_body = VERTEX.sub(one, body)
        start = m.start(2)
        return text[:start] + new_body + text[m.end(2):]
    raise KeyError(f"Mesh object {sub} not found.")


def _merge(intervals: list) -> list:
    out = []
    for lo, hi in sorted(intervals):
        if out and lo <= out[-1][1] + 1e-6:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out


def _zones(lo: float, hi: float, blocked: list, min_zone: float) -> list:
    """Free slices of [lo, hi] outside the blocked intervals, at least min_zone long."""
    zones, cur = [], lo
    for a, b in _merge(blocked):
        if b <= cur or a >= hi:
            continue
        if a > cur:
            zones.append((cur, min(a, hi)))
        cur = max(cur, b)
    if cur < hi:
        zones.append((cur, hi))
    return [(a, b) for a, b in zones if b - a >= min_zone]


def _fmap(pts: np.ndarray, plan: dict) -> np.ndarray:
    out = pts.copy()
    for ax, (zones, k) in plan.items():
        for a, b in zones:
            out[:, ax] += (k - 1) * np.clip(pts[:, ax] - a, 0, b - a)
    return out


def _scale_rot(lin: np.ndarray, what: str) -> tuple[np.ndarray, np.ndarray]:
    s = np.linalg.norm(lin, axis=0)
    r = lin / s
    if np.abs(r.T @ r - np.eye(3)).max() > 1e-4:
        raise ValueError(f"{what}: its transform is skewed (rotated at an angle that is not a multiple of 90° "
                         "and scaled unevenly); this tool cannot keep its shape.")
    return s, r


def stretch(path: str, size: list, reference: str, assembly: str | None = None, rigid: list | None = None,
            keep: list | None = None, keep_ratio: float = 0.3, min_zone: float = 5.0,
            slope_tolerance: float = 0.01, output_path: str | None = None) -> dict:
    """Write a copy of the 3MF with the assembly resized around its details. See server.stretch_assembly."""
    if len(size) != 3:
        raise ValueError("size: [x, y, z] in mm, null to leave an axis as is.")
    src = Path(path)
    data = layout._read(path)
    with zipfile.ZipFile(src) as z:
        names = z.namelist()
        files = {n: z.read(n).decode("utf-8") for n in names if n.startswith("3D/") and n.endswith(".model")}
    meshes = _meshes(files)
    comps = _components(data["text"], layout.MODEL)
    settings = data["settings"].decode("utf-8") if data["settings"] else ""
    names_of = {oid: (o.get("name") or "") for oid, o in data["objects"].items()}
    items = {it["object_id"]: it for it in data["items"]}

    # ---- where each part sits in the finished object: G maps object coordinates to the assembly ----
    G, link = {}, {}
    asm_item = None
    if assembly:
        asm_item = layout._match(data, [assembly])[0]
        aid = asm_item["object_id"]
        part_names = [p["name"] for p in data["objects"].get(aid, {}).get("parts", [])]
        if len(part_names) != len(comps.get(aid, [])):
            raise ValueError(f"{assembly!r} is not an object whose parts are the assembled pieces.")
        for i, ((fp, sub, cpart), pname) in enumerate(zip(comps[aid], part_names)):
            oid = next((o for o in items if o != aid and names_of.get(o) == pname), None)
            if oid is None:
                continue
            own = comps.get(oid, [])
            if len(own) != 1 or len(meshes[own[0][:2]][0]) != len(meshes[(fp, sub)][0]):
                raise ValueError(f"Part {pname!r} of {assembly!r} is not a copy of the object {pname!r}.")
            G[oid] = asm_item["build"] @ cpart @ np.linalg.inv(own[0][2])
            link[oid] = i
    else:
        for m in re.finditer(r'<assemble_item object_id="(\d+)" instance_id="0" transform="([^"]+)"', settings):
            if m.group(1) in items:
                G[m.group(1)] = geometry._transform(m.group(2))
    ref = layout._match(data, [reference])[0]["object_id"]
    if ref not in G:
        raise ValueError(f"{reference!r} is not in the assembly.")

    def placed(oid, g=None):
        g = G[oid] if g is None else g
        return [(_apply(g @ c, meshes[(fp, sub)][0]), meshes[(fp, sub)][1]) for fp, sub, c in comps[oid]]

    P = {oid: placed(oid) for oid in G}
    box = {oid: (np.min([v.min(0) for v, _ in P[oid]], axis=0), np.max([v.max(0) for v, _ in P[oid]], axis=0))
           for oid in P}
    rlo, rhi = box[ref]
    touching = [o for o in P if o != ref and np.all(box[o][0] < rhi - 0.01) and np.all(box[o][1] > rlo + 0.01)]
    if not touching:
        raise ValueError("The parts are not assembled: no other part meets the reference. Place them as in the "
                         "finished object in Bambu Studio's Assembly view (and save), or pass `assembly`: an "
                         "object whose parts are the assembled pieces.")

    rigid_ids = {layout._match(data, [r])[0]["object_id"] for r in (rigid or [])}
    rigid_ids |= {o for o in P if o != ref and not (np.all(box[o][0] < rhi - 0.01) and np.all(box[o][1] > rlo + 0.01))}
    keep_ids = {layout._match(data, [k])[0]["object_id"] for k in (keep or [])}
    rigid_ids.discard(ref)

    # ---- one plan per axis: free slices, one common factor ----
    plan, zones_report = {}, []
    deform = [o for o in P if o not in rigid_ids]
    for ax in range(3):
        if size[ax] is None:
            continue
        change = float(size[ax]) - float(rhi[ax] - rlo[ax])
        if abs(change) < 1e-9:
            continue
        blocked = []
        for o in deform:
            ext = box[o][1][ax] - box[o][0][ax]
            if o in keep_ids or (o != ref and ext < keep_ratio * (rhi[ax] - rlo[ax])):
                blocked.append((box[o][0][ax], box[o][1][ax]))
            for v, t in P[o]:
                tri = v[t]
                n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
                n /= np.linalg.norm(n, axis=1)[:, None] + 1e-15
                sel = np.abs(n[:, ax]) > slope_tolerance
                blocked += list(zip(tri[sel][:, :, ax].min(1), tri[sel][:, :, ax].max(1)))
        zones = _zones(float(rlo[ax]), float(rhi[ax]), blocked, min_zone)
        total = sum(b - a for a, b in zones)
        k = (total + change) / total if total > 0 else 0.0
        if total <= 0 or k < 0.2:
            raise ValueError(f"{layout.AXES[ax]}: not enough plain length to change it by {change:+.1f} mm "
                             f"(plain slices: {[(round(a, 1), round(b, 1)) for a, b in zones]}). Choose a size "
                             "closer to the current one, or lower min_zone / keep_ratio.")
        plan[ax] = (zones, k)
        zones_report.append({"axis": layout.AXES[ax], "factor": round(k, 4),
                             "slices_mm": [[round(a, 2), round(b, 2)] for a, b in zones]})
    if not plan:
        raise ValueError("Nothing to change: the reference already has this size.")

    # ---- new meshes, print transforms and assembly positions ----
    new_files = dict(files)
    model = data["text"]
    report, warnings = [], []
    G2 = {}
    for oid in P:
        g = G[oid]
        if oid in rigid_ids:
            lo, hi = box[oid]
            anchor = np.array([(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, lo[2]])
            d = np.eye(4)
            d[:3, 3] = _fmap(anchor[None], plan)[0] - anchor
            G2[oid] = d @ g
            continue
        G2[oid] = g
        for (fp, sub, c), (v, _) in zip(comps[oid], P[oid]):
            raw = _apply(np.linalg.inv(g @ c), _fmap(v, plan))
            new_files[fp] = _replace_vertices(new_files[fp], sub, raw)
            meshes[(fp, sub)] = (raw, meshes[(fp, sub)][1])
            if asm_item is not None and oid in link:
                afp, asub, _ = comps[asm_item["object_id"]][link[oid]]
                new_files[afp] = _replace_vertices(new_files[afp], asub, raw)
                meshes[(afp, asub)] = (raw, meshes[(afp, asub)][1])

    new_builds = {}
    for oid in P:
        it = items[oid]
        name = names_of.get(oid)
        before = layout._bbox(layout._world(it))
        s_g, _ = _scale_rot(G2[oid][:3, :3], name)
        s_b, r_b = _scale_rot(it["build"][:3, :3], name)
        b = np.eye(4)
        b[:3, :3] = r_b @ np.diag(s_g)          # same print orientation, the assembly's scale
        pts = np.concatenate([_apply(b @ c, meshes[(fp, sub)][0]) for fp, sub, c in comps[oid]])
        b[:3, 3] = [before["center"][0] - (pts[:, 0].min() + pts[:, 0].max()) / 2,
                    before["center"][1] - (pts[:, 1].min() + pts[:, 1].max()) / 2, -pts[:, 2].min()]
        new_builds[oid] = b
        after = np.concatenate([_apply(b @ c, meshes[(fp, sub)][0]) for fp, sub, c in comps[oid]])
        report.append({"object_id": oid, "name": name,
                       "role": "moved" if oid in rigid_ids else ("kept" if oid in keep_ids else "stretched"),
                       "size_before_mm": layout._r(before["size"]),
                       "size_after_mm": layout._r(after.max(0) - after.min(0))})

    if asm_item is not None:      # the assembled object: moved parts, and stay centred on its plate
        aid = asm_item["object_id"]
        ab = asm_item["build"]
        before = layout._bbox(layout._world(asm_item))
        new_c = []
        for i, (fp, sub, c) in enumerate(comps[aid]):
            oid = next((o for o, j in link.items() if j == i), None)
            if oid in rigid_ids:
                c = np.linalg.inv(ab) @ (G2[oid] @ np.linalg.inv(G[oid])) @ ab @ c
            new_c.append(c)
        pts = np.concatenate([_apply(ab @ c, meshes[(fp, sub)][0]) for (fp, sub, _), c in zip(comps[aid], new_c)])
        nb = ab.copy()
        nb[:3, 3] += [before["center"][0] - (pts[:, 0].min() + pts[:, 0].max()) / 2,
                      before["center"][1] - (pts[:, 1].min() + pts[:, 1].max()) / 2, before["min"][2] - pts[:, 2].min()]
        new_builds[aid] = nb
        blk = OBJECT.search(model, re.search(rf'<object id="{aid}"', model).start())
        body, counter = blk.group(2), iter(new_c)

        def comp(m):
            attr = f'transform="{layout._matrix_attr(next(counter))}"'
            attrs = m.group(1)
            attrs = geometry._MATRIX.sub(attr, attrs, count=1) if geometry._MATRIX.search(attrs) else attrs + " " + attr
            return f"<component {attrs}/>"
        body = COMPONENT.sub(comp, body)
        model = model[:blk.start(2)] + body + model[blk.end(2):]
        sblk = re.search(rf'<object id="{aid}">(.*?)</object>', settings, re.S)
        if sblk:
            counter = iter(new_c)
            sbody = re.sub(r'(<part [^>]*>(?:(?!</part>).)*?)(<metadata key="matrix" value=")[^"]*(")',
                           lambda m: m.group(1) + m.group(2) + " ".join(f"{v:.10g}" for v in next(counter).reshape(-1))
                           + m.group(3), sblk.group(1), flags=re.S)
            settings = settings[:sblk.start(1)] + sbody + settings[sblk.end(1):]

    index = {it["index"]: it["object_id"] for it in data["items"]}
    counter = iter(range(len(data["items"])))

    def repl(m):
        oid = index[next(counter)]
        attrs = m.group(1)
        if oid not in new_builds:
            return m.group(0)
        attr = f'transform="{layout._matrix_attr(new_builds[oid])}"'
        attrs = geometry._MATRIX.sub(attr, attrs, count=1) if geometry._MATRIX.search(attrs) else attrs + " " + attr
        return f"<item {attrs}/>"
    model = re.sub(r"<item ([^>]*)/>", repl, model)
    new_files[layout.MODEL] = model
    for oid, g in G2.items():     # Bambu Studio's Assembly view now shows the finished object
        settings = re.sub(rf'(<assemble_item object_id="{oid}" instance_id="0" transform=")[^"]+(")',
                          lambda m, g=g: m.group(1) + layout._matrix_attr(g) + m.group(2), settings)

    out = Path(output_path) if output_path else src.with_name(f"{src.stem}_claude{src.suffix}")
    tmp = out.with_suffix(out.suffix + ".tmp")
    with zipfile.ZipFile(src) as z, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as w:
        has_gcode = any(n.endswith(".gcode") for n in z.namelist())
        for info in z.infolist():
            if info.filename == layout.MODEL_SETTINGS and settings:
                w.writestr(info, settings.encode("utf-8"))
            elif info.filename in new_files:
                w.writestr(info, new_files[info.filename].encode("utf-8"))
            else:
                w.writestr(info, z.read(info.filename))
    if out.resolve() == src.resolve():
        shutil.copy2(src, src.with_name(f"{src.stem}.backup{src.suffix}"))
    tmp.replace(out)

    bed = geometry.bed()
    warnings += [f"{r['name']}: {' x '.join(map(str, r['size_after_mm']))} mm is larger than the plate."
                 for r in report if any(s > b for s, b in zip(r["size_after_mm"], bed))]
    if has_gcode:
        warnings.append("The G-code already in this file is out of date: slice again before printing.")
    return {"output": str(out), "reference": names_of.get(ref), "axes": zones_report, "objects": report,
            "warnings": warnings,
            "note": "Only the listed slices change length; every fit between parts is kept. 'kept' parts keep "
                    "their size, 'moved' parts (resting on the assembly) are only moved. Open the file in "
                    "Bambu Studio's Assembly view to see the result."}
