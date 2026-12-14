"""Local snapshots of successful, independently parsed manufacturer evidence."""
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from .public_parts import public_parts_dir

MAX_SOURCE_BYTES = 3 * 1024 * 1024


def source_snapshot(provider, key, parse, fetch):
    """Return parsed values and raw source digest; never retain failed fetches."""
    # Provider and key are internal canonical identifiers, not input paths.
    identity = sha256(f"{provider}\0{key}".encode("utf-8")).hexdigest()
    path = public_parts_dir() / ".electrical-evidence" / f"{identity}.snapshot"
    try:
        with path.open("rb") as cached:
            checksum = cached.read(65)
            raw = cached.read(MAX_SOURCE_BYTES + 1)
        digest = sha256(raw).hexdigest()
        if checksum == (digest + "\n").encode("ascii") and (values := _parse(raw, parse)):
            return values, digest
    except OSError:
        pass
    # Retry transport errors once; invalid documents are not persisted either.
    for _ in range(2):
        try:
            raw = fetch()
            break
        except OSError:
            continue
    else:
        return None
    if not (values := _parse(raw, parse)):
        return None
    digest = sha256(raw).hexdigest()
    _save(path, (digest + "\n").encode("ascii"), raw)
    return values, digest


def _parse(raw, parse):
    if 0 < len(raw) <= MAX_SOURCE_BYTES:
        try:
            return parse(raw)
        except ValueError:
            return None
    return None


def _save(path, checksum, raw):
    staging = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as out:
            staging = Path(out.name)
            out.write(checksum)
            out.write(raw)
        staging.replace(path)
    except OSError:
        # A read-only cache or a concurrent Windows reader must not erase good evidence.
        pass
    finally:
        if staging is not None:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
