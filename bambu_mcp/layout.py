"""Objects of a Bambu 3MF project in space: their real size and position, resizing, open projects."""
import csv
import datetime
import io
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np

from . import config, geometry

MODEL = "3D/3dmodel.model"
PROJECT = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"
AXES = "xyz"

# Reference colours for naming a filament colour in words.
COLOURS = {
    "white": (255, 255, 255), "black": (0, 0, 0), "grey": (128, 128, 128), "red": (220, 30, 30),
    "dark red": (130, 20, 30), "orange": (255, 130, 0), "yellow": (255, 230, 0), "green": (0, 160, 60),
    "dark green": (30, 80, 50), "blue": (0, 90, 220), "light blue": (110, 180, 240), "purple": (130, 50, 170),
    "pink": (255, 130, 180), "brown": (120, 70, 30), "beige": (215, 190, 160), "gold": (200, 160, 60),
    "silver": (190, 190, 195),
}


def colour_name(hex_colour: str | None) -> str | None:
    if not hex_colour or not re.fullmatch(r"#?[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", hex_colour):
        return None
    h = hex_colour.lstrip("#")
    rgb = np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], dtype=float)
    return min(COLOURS, key=lambda n: float(np.sum((rgb - np.array(COLOURS[n])) ** 2)))


def _matrix_attr(m: np.ndarray) -> str:
    """4x4 homogeneous matrix to a 3MF transform (12 numbers, row vectors)."""
    vals = list(m[:3, :3].T.reshape(-1)) + list(m[:3, 3])
    return " ".join(f"{v:.10g}" for v in vals)


def _meta(el) -> dict:
    return {m.get("key"): m.get("value") for m in el.findall("metadata") if m.get("key")}


def _read(path: str) -> dict:
    """Everything needed to place the project's objects: meshes, items, names, plates, colours."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"File not found: {p}")
    with zipfile.ZipFile(p) as z:
        names = z.namelist()
        main = z.read(MODEL)
        files = {"/" + n: z.read(n) for n in names
                 if n.startswith("3D/") and n.endswith(".model")}
        settings = z.read(MODEL_SETTINGS) if MODEL_SETTINGS in names else None
        project = json.loads(z.read(PROJECT)) if PROJECT in names else {}
    meshes = {(fp, oid): tris for fp, xml in files.items() for oid, tris in geometry._mesh_objects(xml).items()}
    text = main.decode("utf-8", "replace")
    components = {}
    for match in re.finditer(r'<object id="(\d+)"[^>]*>(.*?)</object>', text, re.S):
        comps = re.findall(r"<component ([^>]*)/>", match.group(2))
        components[match.group(1)] = [
            (re.search(r'p:path="([^"]+)"', c).group(1) if 'p:path="' in c else "/" + MODEL,
             re.search(r'objectid="(\d+)"', c).group(1),
             geometry._transform(geometry._MATRIX.search(c).group(1) if geometry._MATRIX.search(c) else None))
            for c in comps]
    objects, plates = {}, {}
    if settings:
        root = ET.fromstring(settings)
        for obj in root.findall("object"):
            meta = _meta(obj)
            objects[obj.get("id")] = {
                "name": meta.get("name"), "extruder": meta.get("extruder"),
                "parts": [{"name": _meta(part).get("name"), "subtype": part.get("subtype") or "normal_part",
                           "extruder": _meta(part).get("extruder")} for part in obj.findall("part")]}
        for plate in root.findall("plate"):
            pmeta = _meta(plate)
            for inst in plate.findall("model_instance"):
                imeta = _meta(inst)
                plates[imeta.get("object_id")] = {"plate": pmeta.get("plater_id"),
                                                  "plate_name": pmeta.get("plater_name") or None}
    items = []
    for index, attrs in enumerate(re.findall(r"<item ([^>]*)/>", text)):
        oid = re.search(r'objectid="(\d+)"', attrs).group(1)
        build = geometry._transform(geometry._MATRIX.search(attrs).group(1) if geometry._MATRIX.search(attrs) else None)
        refs = components.get(oid) or [("/" + MODEL, oid, np.eye(4))]
        parts_info = objects.get(oid, {}).get("parts", [])
        local = []
        for i, (fp, sub, comp) in enumerate(refs):
            tris = meshes.get((fp, sub))
            if tris is None:
                continue
            subtype = parts_info[i]["subtype"] if i < len(parts_info) else "normal_part"
            local.append((tris, comp, subtype))
        items.append({"index": index, "object_id": oid, "build": build, "local": local})
    return {"text": text, "settings": settings, "project": project, "objects": objects,
            "plates": plates, "items": items}


def _world(item: dict, build: np.ndarray | None = None) -> np.ndarray | None:
    """World vertices of the item's printed parts (modifiers and negative volumes left out)."""
    build = item["build"] if build is None else build
    pts = [(tris @ (build @ comp)[:3, :3].T + (build @ comp)[:3, 3]).reshape(-1, 3)
           for tris, comp, subtype in item["local"] if subtype == "normal_part"]
    if not pts:  # Only modifiers: fall back to everything.
        pts = [(tris @ (build @ comp)[:3, :3].T + (build @ comp)[:3, 3]).reshape(-1, 3)
               for tris, comp, _ in item["local"]]
    return np.concatenate(pts) if pts else None


def _bbox(pts: np.ndarray) -> dict:
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    return {"min": lo, "max": hi, "size": hi - lo, "center": (lo + hi) / 2}


def _r(v) -> list:
    return [round(float(x), 2) for x in v]


def _describe(data: dict, item: dict) -> dict:
    oid = item["object_id"]
    obj = data["objects"].get(oid, {})
    colours = data["project"].get("filament_colour") or []
    types = data["project"].get("filament_type") or []

    def filament(ext):
        try:
            i = int(ext) - 1
        except (TypeError, ValueError):
            return None
        if not 0 <= i < len(colours):
            return None
        return {"slot": i + 1, "colour": colours[i], "colour_name": colour_name(colours[i]),
                "type": types[i] if i < len(types) else None}

    pts = _world(item)
    box = _bbox(pts) if pts is not None else None
    scale = np.linalg.norm(item["build"][:3, :3], axis=0)
    out = {"object_id": oid, "name": obj.get("name"), **data["plates"].get(oid, {}),
           "size_mm": _r(box["size"]) if box else None,
           "min_mm": _r(box["min"]) if box else None, "max_mm": _r(box["max"]) if box else None,
           "center_mm": _r(box["center"]) if box else None,
           "scale": [round(float(s), 4) for s in scale],
           "filament": filament(obj.get("extruder"))}
    parts = obj.get("parts") or []
    if len(parts) > 1 or any(p["subtype"] != "normal_part" or p.get("extruder") for p in parts):
        out["parts"] = [{"name": p["name"], "subtype": p["subtype"], "filament": filament(p.get("extruder"))}
                        for p in parts]
    return out


def objects(path: str) -> dict:
    """Every object of the project with its real size (mm), position, plate and filament colour."""
    data = _read(path)
    rows = [_describe(data, it) for it in data["items"]]
    return {"file": path, "count": len(rows), "objects": rows,
            "note": "Sizes are the printed parts' bounding box, with the object's scale and rotation applied. "
                    "Positions are in Bambu Studio's plate layout (each plate has its own offset)."}


def _match(data: dict, wanted: list[str], exclude: set[int] = frozenset()) -> list[dict]:
    """Items matching names or ids: exact name/id first, then case-insensitive substring."""
    def name(it):
        return (data["objects"].get(it["object_id"], {}).get("name") or "")

    found = []
    for w in wanted:
        if w == "*":
            hits = [it for it in data["items"] if it["index"] not in exclude]
        else:
            hits = [it for it in data["items"] if it["object_id"] == str(w) or name(it) == w]
            if not hits:
                hits = [it for it in data["items"] if name(it).lower() == w.lower()]
            if not hits:
                hits = [it for it in data["items"] if w.lower() in name(it).lower()]
        if not hits:
            raise KeyError(f"Object not found: {w!r}. Objects: {sorted({name(it) for it in data['items']})}")
        found += [h for h in hits if h not in found]
    return found


def _factors(axes: str, ref_size: np.ndarray, target: list | None, scale, keep_proportions: bool) -> np.ndarray:
    f = np.ones(3)
    if scale is not None:
        s = [scale] * 3 if isinstance(scale, (int, float)) else list(scale)
        if len(s) != 3:
            raise ValueError("scale: one number or [x, y, z].")
        f = np.array([float(v) if v is not None else 1.0 for v in s])
    if target is not None:
        for a in range(3):
            if AXES[a] in axes and target[a] is not None:
                if ref_size[a] <= 0:
                    raise ValueError(f"Zero size on {AXES[a]}: cannot resize along it.")
                f[a] = float(target[a]) / float(ref_size[a])
    mask = np.array([a in axes for a in AXES])
    f[~mask] = 1.0
    if keep_proportions:
        chosen = f[mask] if mask.any() else f
        f[:] = float(chosen.min())
    if (f <= 0).any():
        raise ValueError("Sizes and scale factors must be positive.")
    return f


def resize(path: str, objects_: list[str], size: list | None = None, scale=None, fit_to: str | None = None,
           reference: str | None = None, axes: str = "xyz", keep_proportions: bool = False,
           margin: float = 0.0, align_to_target: bool = False, output_path: str | None = None) -> dict:
    """Write a copy of the 3MF with objects resized (and optionally moved). See server.resize_objects."""
    axes = "".join(a for a in axes.lower() if a in AXES) or AXES
    if sum(x is not None for x in (size, scale, fit_to)) != 1:
        raise ValueError("Give exactly one of size, scale or fit_to.")
    if align_to_target and not fit_to:
        raise ValueError("align_to_target needs fit_to.")
    data = _read(path)
    target_item = _match(data, [fit_to])[0] if fit_to else None
    exclude = {target_item["index"]} if target_item else set()
    chosen = [it for it in _match(data, objects_, exclude) if it is not target_item]
    if not chosen:
        raise ValueError("No object to resize.")
    target_box = _bbox(_world(target_item)) if target_item else None
    if size is not None:
        if len(size) != 3:
            raise ValueError("size: [x, y, z] in mm, null to leave an axis as is.")
        wanted = list(size)
    elif target_box is not None:
        wanted = [float(target_box["size"][a]) - 2 * margin if AXES[a] in axes else None for a in range(3)]
    else:
        wanted = None
    ref_item = _match(data, [reference])[0] if reference else None
    ref_box = _bbox(_world(ref_item)) if ref_item else None
    group = ref_item is not None

    # Group mode: one set of factors (from the reference) and one pivot (the reference's) for all, so
    # the pieces keep fitting together. Otherwise each object is resized on its own, around itself.
    shared = _factors(axes, ref_box["size"], wanted, scale, keep_proportions) if group else None
    shift = np.zeros(3)
    if align_to_target and group:
        new_center = ref_box["center"].copy()
        new_bottom = ref_box["min"][2]
        shift = target_box["center"] - new_center
        shift[2] = (target_box["min"][2] - new_bottom) if "z" in axes else 0.0

    new_builds, report = {}, []
    for it in chosen:
        box = _bbox(_world(it))
        f = shared if group else _factors(axes, box["size"], wanted, scale, keep_proportions)
        # Objects on the reference's plate share its pivot (they stay assembled); the others, laid out
        # on other plates, are resized around themselves so they do not leave their plate.
        same_plate = group and data["plates"].get(it["object_id"]) == data["plates"].get(ref_item["object_id"])
        pivot_box = ref_box if same_plate else box
        # Pivot: centre in X/Y, bottom in Z, so objects stay on the plate.
        pivot = np.array([pivot_box["center"][0], pivot_box["center"][1], pivot_box["min"][2]])
        move = shift.copy() if same_plate else np.zeros(3)
        if align_to_target and not group:
            move = target_box["center"] - box["center"]
            move[2] = (target_box["min"][2] - box["min"][2]) if "z" in axes else 0.0
        a = np.eye(4)
        a[:3, :3] = np.diag(f)
        a[:3, 3] = pivot - f * pivot + move
        build = a @ it["build"]
        new_builds[it["index"]] = build
        after = _bbox(_world(it, build))
        report.append({"object_id": it["object_id"], "name": data["objects"].get(it["object_id"], {}).get("name"),
                       "factors": [round(float(x), 4) for x in f], "size_before_mm": _r(box["size"]),
                       "size_after_mm": _r(after["size"]), "center_after_mm": _r(after["center"])})

    # Rewrite the build items, then the matching instance transforms of the assembly view.
    counter = iter(range(len(data["items"])))

    def repl(m):
        i = next(counter)
        attrs = m.group(1)
        if i not in new_builds:
            return m.group(0)
        attr = _matrix_attr(new_builds[i])
        if geometry._MATRIX.search(attrs):
            attrs = geometry._MATRIX.sub(f'transform="{attr}"', attrs, count=1)
        else:
            attrs = attrs.rstrip() + f' transform="{attr}"'
        return f"<item {attrs}/>"

    model = re.sub(r"<item ([^>]*)/>", repl, data["text"])
    replaced = {MODEL: model.encode("utf-8")}
    if data["settings"]:
        text = data["settings"].decode("utf-8")
        for it in chosen:
            lin = new_builds[it["index"]][:3, :3] @ np.linalg.inv(it["build"][:3, :3])

            def asm(m, lin=lin):
                t = geometry._transform(m.group(2))
                t[:3, :3] = lin @ t[:3, :3]
                return f'{m.group(1)}transform="{_matrix_attr(t)}"'
            text = re.sub(rf'(<assemble_item object_id="{it["object_id"]}" instance_id="0" )transform="([^"]+)"',
                          asm, text)
        replaced[MODEL_SETTINGS] = text.encode("utf-8")

    src = Path(path)
    out = Path(output_path) if output_path else src.with_name(f"{src.stem}_claude{src.suffix}")
    tmp = out.with_suffix(out.suffix + ".tmp")
    with zipfile.ZipFile(src) as z, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as w:
        has_gcode = any(n.endswith(".gcode") for n in z.namelist())
        for info in z.infolist():
            payload = replaced.get(info.filename)
            w.writestr(info, payload if payload is not None else z.read(info.filename))
    if out.resolve() == src.resolve():
        shutil.copy2(src, src.with_name(f"{src.stem}.backup{src.suffix}"))
    tmp.replace(out)

    bed = geometry.bed()
    warnings = [f"{r['name']}: {' x '.join(map(str, r['size_after_mm']))} mm is larger than the plate "
                f"({' x '.join(f'{b:g}' for b in bed)} mm)."
                for r in report if any(s > b for s, b in zip(r["size_after_mm"], bed))]
    for it in chosen:
        lin = new_builds[it["index"]][:3, :3]
        gram = lin.T @ lin
        if np.abs(gram - np.diag(np.diag(gram))).max() > 1e-6 * np.abs(gram).max():
            warnings.append(f"{data['objects'].get(it['object_id'], {}).get('name')}: rotated at an angle that is "
                            "not a multiple of 90°, an uneven resize would skew it; Bambu Studio may not keep "
                            "it exactly. Prefer keep_proportions for this object.")
    if group and len({round(float(x), 6) for x in shared}) > 1:
        warnings.append("Factors are applied along the plate axes: a part printed in another orientation than "
                        "the reference (lying on its side) is stretched along different directions of the "
                        "assembled object. Check those parts, or use keep_proportions.")
    if has_gcode:
        warnings.append("The G-code already in this file is out of date: slice again before printing.")
    result = {"output": str(out), "objects": report, "warnings": warnings,
              "note": "Open the output file in Bambu Studio to check the result."}
    if target_item:
        result["target"] = {"name": data["objects"].get(target_item["object_id"], {}).get("name"),
                            "size_mm": _r(target_box["size"]), "center_mm": _r(target_box["center"])}
    return result


def _recent_projects() -> list[str]:
    conf = config.data_dir() / "BambuStudio.conf"
    if not conf.exists():
        return []
    text = conf.read_text(encoding="utf-8", errors="replace")
    block = re.search(r'"recent_projects"\s*:\s*\{(.*?)\}', text, re.S)
    found = re.findall(r'"\d+"\s*:\s*"([^"]+)"', block.group(1) if block else "")
    return [json.loads(f'"{p}"') for p in found]


def _windows() -> list[dict]:
    if not config.IS_WINDOWS:
        return []  # Window titles are read with tasklist: Windows only.
    try:
        out = subprocess.run(["tasklist", "/V", "/FO", "CSV", "/FI", "IMAGENAME eq bambu-studio.exe"],
                             capture_output=True, text=True, encoding="oem", errors="replace", timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = list(csv.reader(io.StringIO(out)))
    return [{"pid": r[1], "title": r[-1]} for r in rows[1:] if len(r) > 2 and r[0].lower() == "bambu-studio.exe"]


def open_projects() -> dict:
    """Bambu Studio windows that are open, the project file each one shows and whether it is saved."""
    recent = _recent_projects()
    backups = Path(os.environ.get("TEMP", "")) / "bamboo_model"
    projects = []
    for w in _windows():
        m = re.match(r"(\*?)\s*(.*?) - BambuStudio$", w["title"].strip())
        if not m:
            continue
        name = m.group(2)
        origin = None
        if backups.is_dir():
            for d in backups.glob(f"*/*#{w['pid']}#*"):
                o = d / "origin.txt"
                if o.exists():
                    origin = o.read_text(encoding="utf-8", errors="replace").strip() or None
        path = origin or next((p for p in recent if Path(p).stem == name), None)
        saved = Path(path).stat().st_mtime if path and Path(path).exists() else None
        projects.append({"window": w["title"], "project": name, "path": path,
                         "unsaved_changes": bool(m.group(1)),
                         "file_exists": bool(path and Path(path).exists()),
                         "file_saved_at": datetime.datetime.fromtimestamp(saved).isoformat(
                             timespec="seconds") if saved else None})
    if not config.IS_WINDOWS:
        return {"count": 0, "projects": [], "recent_projects": recent[:10],
                "note": "Open windows cannot be detected on Linux. recent_projects lists the files last "
                        "opened in Bambu Studio; ask the user to save (Ctrl+S) before using one."}
    note = ("Tools read the file on disk: if unsaved_changes is true, ask the user to save in Bambu Studio "
            "(Ctrl+S) first, otherwise their latest changes are missing.")
    return {"count": len(projects), "projects": projects, "note": note}
