"""Reusable reviewed graphic evidence. The drawing agent cannot add or alter these facts."""
from functools import lru_cache
from importlib.resources import files
from hashlib import sha256
import json
import re

from . import load_envelope
from .spec import DesignError


def _valid(row):
    code, role = row.get("lcsc_part", ""), row.get("roles", {})
    return (row.get("capability") == "indicator_pad_polarity" and
            bool(re.fullmatch(r"C[0-9]+", code)) and isinstance(row.get("mpn"), str) and row["mpn"] and
            bool(re.fullmatch(r"[a-f0-9]{64}", row.get("sha256", ""))) and
            bool(re.fullmatch(r"https://datasheet\.lcsc\.com/datasheet/pdf/[a-f0-9]{32}\.pdf\?productCode="
                              + re.escape(code), row.get("pdf", ""))) and
            isinstance(row.get("page"), int) and 1 <= row["page"] <= 48 and
            set(role) == {"A", "K"} and all(isinstance(p, str) and p.isdigit() for p in role.values()) and
            len(set(role.values())) == 2)


@lru_cache(maxsize=1)
def _rows():
    raw = files("eda_agent").joinpath("reviewed_component_documents.json").read_text(encoding="utf-8")
    rows = json.loads(raw)
    return tuple(row for row in rows if _valid(row))


def leads(capability):
    return {row["lcsc_part"]: {"mpn": row["mpn"], "datasheet": row["pdf"], "catalog": row["supplier"],
                              "color": row["color"], "origin": "reviewed manufacturer figure, still verifies CAD"}
            for row in _rows() if row["capability"] == capability}


def lookup(part, capability):
    hits = [r for r in _rows() if r["lcsc_part"] == part.lcsc_part and r["mpn"] == part.mpn
            and r["capability"] == capability]
    return hits[0] if len(hits) == 1 else None


def verify(row):
    # Re-fetch the exact canonical part-bound document, not a PDF supplied by
    # the drawing agent. A changed file invalidates the visual review.
    data = load_envelope._download(row["pdf"])
    if sha256(data).hexdigest() != row["sha256"]:
        raise DesignError("已复核原厂图示的文档版本发生变化，需要重新核对后才能采用")
    return {"lcsc_part": row["lcsc_part"], "mpn": row["mpn"], "pdf": row["pdf"],
            "sku_pdf": row["pdf"], "sha256": row["sha256"], "page": row["page"], "roles": dict(row["roles"]),
            "method": "reviewed_figure", "revision": row["revision"], "evidence": row["evidence"],
            "supplier": row["supplier"]}
