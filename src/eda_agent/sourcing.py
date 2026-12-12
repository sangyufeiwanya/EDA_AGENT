"""Exact catalog lookup and bounded, per-item handoff of incomplete material research."""

import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .materials import LCSC_PATTERN, MaterialLibrary, properties
from .schematic_ai import PartCandidate, Text
from .schematic_drawing import DrawingRecord
from .spec import DesignError


# Leads, not accepted design evidence. Never infer a C-number from a value or series.
CATALOG = {
    "C185323": {
        "mpn": "RC0603FR-0752K3L",
        "catalog": "https://www.lcsc.com/zh-CN/product-detail/C185323.html",
        "datasheet": "https://datasheet.lcsc.com/datasheet/pdf/b426be3ce22c6de3e0c3a2248e49159e.pdf?productCode=C185323",
        "reference": "YAGEO RC_L V.12, ordering and RC0603 ratings; 52.3 kΩ ±1%, 0603",
    },
}


class MissingMaterial(DrawingRecord):
    mpn: Annotated[str, StringConstraints(strip_whitespace=True)]
    requirement: Text
    kind: Literal["resistor", "capacitor", "other"] = "other"


class MaterialResolution(DrawingRecord):
    gap: int = Field(ge=1)
    lcsc_part: str = Field(pattern=LCSC_PATTERN)
    basis: Text


def catalog(materials: MaterialLibrary) -> dict[str, dict]:
    local = materials.catalog() if isinstance(materials, MaterialLibrary) else {}
    parts = {code: {"mpn": mpn, "origin": "local library"} for code, mpn in local.items()}
    parts.update(CATALOG)
    return parts


def mentions(text: str, mpn: str) -> bool:
    # Preserve punctuation internal to a model. Never truncate -A, /TR or + suffixes.
    return bool(re.search(r"(?<![a-z0-9._+/#-])" + re.escape(mpn.casefold()) +
                          r"(?![a-z0-9_+/#-]|\.[a-z0-9])", text.casefold()))


def exact_codes(parts: dict, mpn: str) -> list[str]:
    return [code for code, item in parts.items() if item["mpn"].casefold() == mpn.casefold()]


def with_catalog_number(candidate: PartCandidate, parts: dict) -> PartCandidate:
    """Only fill a blank field for a unique, exact MPN. Never rewrite a claimed code."""
    if candidate.lcsc_part.strip():
        return candidate
    codes = exact_codes(parts, candidate.mpn)
    if len(codes) != 1:
        detail = "存在多个候选：" + ", ".join(codes) if codes else "无完整型号对应的本地候选"
        raise DesignError(f"{candidate.mpn} 缺少立创料号，{detail}；请核对完整订货型号和封装")
    return candidate.model_copy(update={"lcsc_part": codes[0]})


def material_gaps(missing: list, parts: dict, accepted: list[str], *, legacy: bool = False) -> list[dict]:
    result = []
    for item in missing:
        gap = item if isinstance(item, MissingMaterial) else MissingMaterial(mpn="", requirement=item)
        # Older Web checkpoints contain only prose. Match complete catalog identities,
        # never nearby C-numbers (often the *other* leg of the same divider).
        models = [gap.mpn] if gap.mpn else sorted({data["mpn"] for code, data in parts.items()
                                                  if code not in accepted and mentions(gap.requirement, data["mpn"])})
        if not models and (not legacy or isinstance(item, MissingMaterial)):
            models = [""]
        for mpn in models:
            result.append({**gap.model_dump(), "mpn": mpn, "already_accepted": list(accepted)})
    return result


def recovery_context(record: dict, context: dict, parts: dict) -> dict:
    if "pending_materials" not in record:
        # Persist before the call: even an intervening tool error must not erase an old gap.
        record["pending_materials"] = material_gaps(context["findings"], parts, context["accepted_for_block"],
                                                    legacy=True)
    task = context["task"] or ""
    gaps = []
    for index, gap in enumerate(record["pending_materials"], 1):
        mpn = gap["mpn"]
        codes = exact_codes(parts, mpn) if mpn else []
        gaps.append({**gap, "id": index, "exact_candidates": codes})
    text = " ".join([context["block"]["scope"], *context["findings"], *context["requested"],
                     *(gap["mpn"] for gap in gaps), task])
    known = {code: item for code, item in parts.items() if mentions(text, item["mpn"])}
    return {"pending_materials": gaps, "catalog_candidates": known}


def reconcile_gaps(record: dict, context: dict, reply, parts: dict, materials: MaterialLibrary,
                   failed: list[MissingMaterial], fresh: set[str]) -> list[str]:
    """Do not let an already accepted companion part or unrelated new import clear a missing item."""
    outstanding, errors = [], []
    gaps = context["pending_materials"]
    for gap in gaps:
        mpn = gap["mpn"]
        candidates = {code: materials.parts[code] for code in record["codes"]
                      if (code not in gap["already_accepted"] or code in fresh) and code in materials.parts}
        matches = [code for code, part in candidates.items() if mpn and part.matches_mpn(mpn)]
        if len(matches) == 1:
            continue
        # For a need without a selected MPN require explicit assignment, not any new code.
        claims = [r for r in reply.resolutions if r.gap == gap["id"] and r.lcsc_part in candidates]
        if len(claims) == 1:
            claim = claims[0]
            prefix = {"resistor": "R", "capacitor": "C"}.get(gap["kind"])
            correct_kind = not prefix or properties(candidates[claim.lcsc_part].symbol).get("Reference") == prefix
            if claim.lcsc_part in matches or (not mpn and correct_kind):
                record["material_resolutions"] = [*record.get("material_resolutions", []),
                                                  {"requirement": gap["requirement"], **claim.model_dump()}]
                continue
        outstanding.append(record["pending_materials"][gap["id"] - 1])
        errors.append(f"缺件 {gap['id']} 未收到对应的新增或修正物料证据：{mpn or gap['requirement']}")
    # Generic retry prose is not another part; structured missing items remain independent.
    new = [*reply.missing, *failed]
    for gap in material_gaps(new, parts, record["codes"], legacy=bool(gaps)):
        if not any((gap["mpn"] or gap["requirement"]).casefold() == (old["mpn"] or old["requirement"]).casefold()
                   for old in outstanding):
            outstanding.append(gap)
    errors.extend(item.requirement if isinstance(item, MissingMaterial) else item for item in new)
    record["pending_materials"] = outstanding
    return errors
