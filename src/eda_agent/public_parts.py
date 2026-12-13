"""User-local, KiCad-readable library. One atomic pointer per part and export capability."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

from sexpdata import ExpectClosingBracket, ExpectNothing

from . import sexp
from .library import library_parts
from .spec import DesignError


def public_parts_dir() -> Path:
    if configured := os.getenv("EDA_KICAD_PARTS_DIR"):
        return Path(configured).expanduser().resolve()
    if sys.platform == "win32":
        root = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support"
    else:
        root = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    return root / "EDA-Agent" / "kicad-parts"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def asset_name(name: str) -> str:
    library_parts(f"asset:{name}")  # Validate a single portable KiCad filename, even on POSIX.
    return name


def export_shapes(base: Path) -> dict[str, bytes]:
    folder = base.with_suffix(".3dshapes")
    return {asset_name(p.name): p.read_bytes() for p in folder.iterdir() if p.is_file()} if folder.is_dir() else {}


def publish(root: Path, code: str, full: bool, source: tuple[bytes, bytes], part, models: dict[str, bytes], footprint_tree: list):
    """Save originals for replay and reviewed native files for use from KiCad."""
    prefix = f"lcsc_{code}"
    footprint = asset_name(part.footprint_path.name)
    sym, fp = f"{prefix}.kicad_sym", f"{prefix}.pretty/{footprint}"
    revision = uuid4().hex
    # The raw source stays byte-for-byte intact. Its project-relative model paths are not
    # usable when a user opens the shared footprint in a different KiCad project.
    for model in sexp.children(footprint_tree, "model"):
        if full:
            name = asset_name(str(model[1]).replace("\\", "/").rsplit("/", 1)[-1])
            if not models.get(name):
                raise DesignError(f"{code} 封装引用的 3D 模型未由完整导出提供：{name}")
            model[1] = "${EDA_AGENT_PARTS}/" + f"{code}/{revision}/{prefix}.3dshapes/{name}"
    files = {sym: part.symbol_path.read_bytes(), fp: sexp.dumps(footprint_tree).encode("utf-8"),
             "source/" + sym: source[0], "source/" + fp: source[1]}
    files.update({f"{prefix}.3dshapes/{asset_name(name)}": data for name, data in models.items()})
    metadata = {"code": code, "full": full, "footprint": footprint, "models": sorted(models),
                "files": {key: digest(data) for key, data in files.items()}}
    manifest = json.dumps(metadata, sort_keys=True).encode("utf-8")
    directory = root / code
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as tmp:
        staging = Path(tmp) / "revision"
        for name, data in files.items():
            dest = staging / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        (staging / "manifest.json").write_bytes(manifest)
        staging.rename(directory / revision)
        pointer = Path(tmp) / "pointer"
        pointer.write_text(revision + ":" + digest(manifest), encoding="ascii")
        _publish_pointer(pointer, directory / ("full" if full else "schematic"))


def _publish_pointer(pointer: Path, target: Path) -> None:
    # On Windows a racing reader or filter briefly prevents ReplaceFile.
    # Keep both immutable revisions and retry only known sharing/access errors.
    # Never delete the current pointer or fall back to a partial overwrite.
    for delay in (0.01, 0.04, 0.10, 0.25, None):
        try:
            pointer.replace(target)
            return
        except PermissionError as error:
            if delay is None or getattr(error, "winerror", None) not in {5, 32, 33}:
                raise
            sleep(delay)


_INVALID_SNAPSHOT = (OSError, ValueError, KeyError, IndexError, TypeError, AssertionError,
                     ExpectClosingBracket, ExpectNothing, DesignError)


def _snapshot(directory: Path, capability: str, *, full: bool):
    """Read and validate the same immutable snapshot for discovery and for import."""
    code = directory.name
    prefix = f"lcsc_{code}"
    pointer = directory / capability
    revision, checksum = pointer.read_text(encoding="ascii").split(":")
    if not re.fullmatch("[0-9a-f]{32}", revision):
        raise ValueError("invalid revision")
    version = directory / revision
    manifest = (version / "manifest.json").read_bytes()
    if checksum != digest(manifest):
        raise ValueError("manifest hash mismatch")
    meta = json.loads(manifest)
    if meta["code"] != code or meta["full"] is not (capability == "full"):
        raise ValueError("wrong code or export capability")
    footprint = asset_name(meta["footprint"])
    if not footprint.endswith(".kicad_mod"):
        raise ValueError("invalid footprint filename")
    sym, fp = f"{prefix}.kicad_sym", f"{prefix}.pretty/{footprint}"
    model_files = [f"{prefix}.3dshapes/{asset_name(n)}" for n in meta["models"]]
    names = {sym, fp, "source/" + sym, "source/" + fp, *model_files}
    if names != set(meta["files"]):
        raise ValueError("incomplete manifest")
    needed = names if full else names.difference(model_files)
    files = {name: (version / name).read_bytes() for name in needed}
    if any(digest(data) != meta["files"][name] for name, data in files.items()):
        raise ValueError("file hash mismatch")
    for path in ("", "source/"):
        symbols = sexp.children(sexp.parse(files[path + sym].decode("utf-8-sig")), "symbol")
        fields = [{p[1]: p[2] for p in sexp.children(s, "property")} for s in symbols]
        fps = sexp.parse(files[path + fp].decode("utf-8-sig"))
        if (len(fields) != 1 or fields[0].get("LCSC Part") != code
            or fields[0].get("Footprint") != prefix + ":" + Path(footprint).stem
            or {p[1]: p[2] for p in sexp.children(fps, "property")}.get("LCSC Part") != code):
            raise ValueError("wrong native part identity")
    return revision, sym, fp, model_files, files, fields[0]


def catalog(root: Path) -> dict[str, str]:
    """Exact MPN hints only; neither a directory nor a filename proves part identity."""
    try:
        folders = sorted(p for p in root.iterdir() if re.fullmatch(r"C[0-9]+", p.name))
    except OSError:
        return {}
    result = {}
    for folder in folders:
        for capability in ("schematic", "full"):
            try:
                *_, fields = _snapshot(folder, capability, full=False)
                # KiCad Value may be only a nominal value (e.g. 10k), not an orderable MPN.
                mpn = fields.get("MPN")
                if isinstance(mpn, str) and mpn.strip():
                    result[folder.name] = mpn.strip()
                    break
            except _INVALID_SNAPSHOT:
                continue
    return result


def restore(root: Path, code: str, full: bool, base: Path, transcript) -> bool:
    """Never trust directory names alone; copy only a complete, checked immutable snapshot."""
    directory = root / code
    for capability in (("full",) if full else ("schematic", "full")):
        pointer = directory / capability
        if not pointer.exists():
            continue
        try:
            revision, sym, fp, model_files, files, _ = _snapshot(directory, capability, full=full)
        except _INVALID_SNAPSHOT as err:
            transcript.write(f"\n[Rejected public library {code}/{capability}: {err}]\n".encode())
            continue
        for name in (sym, fp, *(model_files if full else [])):
            target = base.parent / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(files[("source/" if name in (sym, fp) else "") + name])
        transcript.write(f"\n[Reuse verified easyeda2kicad export: public library {code}/{revision}]\n".encode())
        return True
    return False
