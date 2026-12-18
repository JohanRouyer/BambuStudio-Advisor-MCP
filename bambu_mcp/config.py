"""Bambu Studio paths and the connector's local configuration (config.json)."""
import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
# Bambu Studio as distributed on Flathub (the usual way to install it on Linux).
FLATPAK_ID = "com.bambulab.BambuStudio"

ROOT = Path(__file__).resolve().parent.parent
# Where config.json, output\ and backups\ live. The Claude plugin points it at its data folder,
# which survives plugin updates; a plain clone keeps everything in the project folder.
HOME = Path(os.environ.get("BAMBU_ADVISOR_HOME") or ROOT)
CONFIG_FILE = HOME / "config.json"

# Fallback target printer and a compatible starting process (P1S presets reuse the X1C processes).
DEFAULT_MACHINE = "Bambu Lab P1S 0.4 nozzle"
DEFAULT_PROCESS = "0.20mm Standard @BBL X1C"


def load() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    return {}


def save(updates: dict) -> None:
    """Merge `updates` into config.json (other keys, `printer` included, are kept)."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps({**load(), **updates}, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")


def setup_needed() -> bool:
    """First use: the default printer has not been chosen yet."""
    return not load().get("default_machine")


def default_machine() -> str:
    return load().get("default_machine") or DEFAULT_MACHINE


def default_process() -> str:
    return load().get("default_process") or DEFAULT_PROCESS


def default_filament() -> str | None:
    return load().get("default_filament")


@functools.lru_cache(maxsize=1)
def _flatpak_files() -> Path | None:
    """Folder of the installed Bambu Studio Flatpak (its `files`), or None."""
    if IS_WINDOWS or not shutil.which("flatpak"):
        return None
    try:
        out = subprocess.run(["flatpak", "info", "--show-location", FLATPAK_ID],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    files = Path(out.stdout.strip()) / "files"
    return files if out.returncode == 0 and files.is_dir() else None


def uses_flatpak() -> bool:
    """Linux: no explicit path or command configured, no native install, but the Flatpak is there."""
    cfg = load()
    if IS_WINDOWS or cfg.get("bambu_studio_cmd") or cfg.get("bambu_studio_dir") or shutil.which("bambu-studio"):
        return False
    return _flatpak_files() is not None


def install_dir() -> Path:
    custom = load().get("bambu_studio_dir")
    if custom:
        return Path(custom)
    if IS_WINDOWS:
        return Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Bambu Studio"
    native = shutil.which("bambu-studio")
    if native:
        return Path(native).resolve().parent
    return _flatpak_files() or Path("/usr/bin")


def executable() -> Path:
    """The Bambu Studio binary (checked for existence, its date versions the slice cache)."""
    if IS_WINDOWS:
        return install_dir() / "bambu-studio.exe"
    if uses_flatpak():
        return _flatpak_files() / "bin" / "bambu-studio"
    d = install_dir()
    for name in ("bambu-studio", "BambuStudio", "bambu-studio.AppImage"):
        if (d / name).exists():
            return d / name
    return d / "bambu-studio"


def slicer_command(work: Path | None = None) -> list[str]:
    """Command that starts the Bambu Studio CLI: `bambu_studio_cmd` in config.json (e.g. an AppImage
    or a wrapper script), the Flatpak on Linux when that is how Bambu Studio is installed, else the binary.
    `work`: the slice's own folder. Every Flatpak instance runs in its own PID namespace, so parallel
    slices get the same PID and would share Bambu Studio's temporary folders: each gets its own TMPDIR."""
    custom = load().get("bambu_studio_cmd")
    if custom:
        return list(custom) if isinstance(custom, list) else shlex.split(custom)
    if uses_flatpak():
        env = []
        if work is not None:
            (work / "tmp").mkdir(parents=True, exist_ok=True)
            env = [f"--env=TMPDIR={work / 'tmp'}"]
        return ["flatpak", "run", *env, "--command=bambu-studio", FLATPAK_ID]
    return [str(executable())]


def slicer_available() -> bool:
    if load().get("bambu_studio_cmd"):
        return True
    return executable().exists()


def system_profiles_dir() -> Path:
    custom = load().get("bambu_profiles_dir")
    if custom:
        return Path(custom)
    d = install_dir()
    candidates = [d / "resources" / "profiles" / "BBL"]
    if not IS_WINDOWS:
        candidates += [d / "share" / "BambuStudio" / "profiles" / "BBL",          # Flatpak
                       d.parent / "share" / "BambuStudio" / "profiles" / "BBL",   # /usr/bin + /usr/share
                       d.parent / "share" / "bambu-studio" / "profiles" / "BBL",
                       data_dir() / "system" / "BBL"]                              # copy kept by Bambu Studio
    return next((c for c in candidates if c.is_dir()), candidates[0])


def data_dir() -> Path:
    custom = load().get("bambu_data_dir")
    if custom:
        return Path(custom)
    if IS_WINDOWS:
        return Path(os.environ["APPDATA"]) / "BambuStudio"
    flatpak = Path.home() / ".var" / "app" / FLATPAK_ID / "config" / "BambuStudio"
    if flatpak.is_dir():
        return flatpak
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "BambuStudio"


def temp_root() -> Path | None:
    """Where the slicing work folders go. Linux: under the home folder, because the Bambu Studio
    Flatpak has its own private /tmp and cannot see the system one. Windows: the usual TEMP."""
    if IS_WINDOWS:
        return None
    d = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "bambu-studio-advisor"
    d.mkdir(parents=True, exist_ok=True)
    return d


def user_id() -> str | None:
    custom = load().get("user_id")
    if custom:
        return str(custom)
    user_root = data_dir() / "user"
    if not user_root.is_dir():
        return None
    # The numeric folder is the signed-in Bambu account; "default" is used offline.
    numeric = sorted(p.name for p in user_root.iterdir() if p.is_dir() and p.name.isdigit())
    if numeric:
        return numeric[0]
    return "default" if (user_root / "default").is_dir() else None


def user_presets_dir() -> Path | None:
    uid = user_id()
    return data_dir() / "user" / uid if uid else None


def output_dir() -> Path:
    d = Path(load().get("output_dir") or HOME / "output")
    d.mkdir(parents=True, exist_ok=True)
    return d


def backup_dir() -> Path:
    d = HOME / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


# Printer connection given through the environment (the plugin's settings), over config.json.
PRINTER_ENV = {"host": "BAMBU_PRINTER_HOST", "serial": "BAMBU_PRINTER_SERIAL", "access_code": "BAMBU_PRINTER_ACCESS_CODE"}


def printer() -> dict:
    cfg = dict(load().get("printer", {}))
    for key, var in PRINTER_ENV.items():
        value = os.environ.get(var, "").strip()
        if value and not value.startswith("${"):  # An unset plugin setting may arrive unsubstituted.
            cfg[key] = value
    return cfg


def bambu_studio_running() -> bool:
    """Is the Bambu Studio app open (not a CLI slice started by this connector)?"""
    if not IS_WINDOWS:
        try:
            out = subprocess.run(["pgrep", "-a", "-f", "bambu-studio|BambuStudio"],
                                 capture_output=True, text=True, timeout=10).stdout
        except Exception:
            return False
        for line in out.splitlines():
            if "pgrep" in line or "--slice" in line or "--export-3mf" in line or "--command=bambu-studio" in line:
                continue
            return True
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq bambu-studio.exe", "/NH"],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception:
        return False
    return "bambu-studio.exe" in out.lower()
