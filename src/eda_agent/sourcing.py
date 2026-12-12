"""Exact catalog lookup and bounded, per-item handoff of incomplete material research."""

import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, model_validator

from .materials import LCSC_PATTERN, MaterialLibrary, properties
from .schematic_ai import PartCandidate, PartEvidence, Text, check_document_url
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


class MaterialSubstitution(DrawingRecord):
    """Explicit engineering proposal for one unsaved block, never a catalog alias."""
    block: str = Field(pattern=r"^[a-z][a-z0-9_]{0,24}$")
    from_mpn: Text = Field(max_length=160)
    mpn: Text = Field(max_length=160)
    lcsc_part: str = Field(pattern=LCSC_PATTERN, max_length=32)
    datasheet_url: Text = Field(max_length=2048)
    basis: Text = Field(max_length=4000)

    @model_validator(mode="after")
    def check_source(self) -> "MaterialSubstitution":
        if self.from_mpn.casefold() == self.mpn.casefold():
            raise ValueError("换型须提供不同的完整订货型号")
        check_document_url(self.datasheet_url, self.lcsc_part)
        return self


class MaterialConfirmation(DrawingRecord):
    """An exact missing order code with full evidence; not permission to change the part."""
    block: str = Field(pattern=r"^[a-z][a-z0-9_]{0,24}$")
    part: PartEvidence


def _retry_gap(saved: dict, block: str, mpn: str) -> tuple[dict, dict]:
    if (saved.get("status") != "failed" or saved.get("failed_stage") != "resolve_block_materials"
            or saved.get("block_queue", [])[:1] != [block]):
        raise DesignError("只能为当前物料核验失败的功能块补充证据或指定换型")
    record = saved.get("block_records", {}).get(block, {})
    gaps = [g for g in record.get("pending_materials", []) if g["mpn"].casefold() == mpn.casefold()]
    if len(gaps) != 1 or record.get("sheets") or record.get("pending_confirmation"):
        raise DesignError("须唯一匹配未保存功能块内尚未处理的缺件型号")
    return record, gaps[0]


def bind_confirmation(saved: dict, proposal: dict) -> None:
    try:
        confirmation = MaterialConfirmation.model_validate(proposal)
    except ValidationError as error:
        raise DesignError("补充物料证据无效：" + error.errors(include_url=False, include_input=False)[0]["msg"]) from error
    part = confirmation.part
    record, gap = _retry_gap(saved, confirmation.block, part.mpn)
    check_substitution_claim(record, part)
    if part.lcsc_part in record.get("codes", []) or part.lcsc_part in gap.get("already_accepted", []):
        raise DesignError("不能用本块已验收的料号抵消缺件")
    # Lock an explicit prior import (refs · C-number ...), not arbitrary numbers in the explanation.
    previous = re.match(r"^([A-Za-z]+[1-9][0-9]*(?:, [A-Za-z]+[1-9][0-9]*)*) · (C[0-9]+) ", gap["requirement"])
    if previous and (previous[2] != part.lcsc_part or set(previous[1].split(", ")) != set(part.refs)):
        raise DesignError("补充证据须沿用原缺件的位号和立创料号")
    record["pending_confirmation"] = {**confirmation.model_dump(mode="json"),
                                      "original_requirement": gap["requirement"], "kind": gap["kind"]}


def bind_substitution(saved: dict, proposal: dict, task: str) -> None:
    """Mutate only the copied, final material checkpoint of a failed child retry."""
    try:
        sub = MaterialSubstitution.model_validate(proposal)
    except ValidationError as error:
        raise DesignError("换型参数无效：" + error.errors(include_url=False, include_input=False)[0]["msg"]) from error
    record, gap = _retry_gap(saved, sub.block, sub.from_mpn)
    if gap.get("substitution"):
        raise DesignError("不能再次修改已指定的换型")

    def compact(value: str) -> str:
        return re.sub(r"[^a-z0-9]", "", value.casefold())

    if compact(sub.from_mpn) in compact(task) or re.search(r"(?<![a-z0-9])C[0-9]+(?![a-z0-9])", task, re.I | re.ASCII):
        raise DesignError("用户明确指定型号或立创编号时，不能通过缺料重试换型")
    evidence = saved.get("schematic_design", {}).get("materials", {})
    if (sub.lcsc_part in record.get("codes", []) or any(
            evidence.get(code, {}).get("mpn", "").casefold() == sub.from_mpn.casefold()
            for code in record.get("codes", []))):
        raise DesignError("缺料换型不能更改已核验物料或用已验收的其他器件抵消缺件")
    data = {**sub.model_dump(), "original_requirement": gap["requirement"]}
    record.setdefault("material_substitutions", []).append(data)
    gap.update(mpn=sub.mpn, substitution=data, requirement=sub.basis)
    # The old failure remains available in parent history. It describes a superseded
    # proposal, not a second part to source alongside the replacement.
    record["materials_findings"] = [f"{sub.from_mpn} 已撤回，改为核验 {sub.lcsc_part} {sub.mpn}：{sub.basis}",
                                    *(s for s in record.get("materials_findings", []) if not mentions(s, sub.from_mpn))]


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


def check_substitution_claim(record: dict, candidate: PartCandidate) -> None:
    """Reject crossed identities before registering them as verified project evidence."""
    for sub in record.get("material_substitutions", []):
        mpn = candidate.mpn.casefold()
        if mpn == sub["from_mpn"].casefold():
            raise DesignError(f"请勿重新提交已撤回的初选型号 {candidate.mpn}")
        if (candidate.lcsc_part == sub["lcsc_part"]) != (mpn == sub["mpn"].casefold()):
            raise DesignError(f"换型须使用配对的立创编号和完整型号：{sub['lcsc_part']} {sub['mpn']}")
        if candidate.lcsc_part == sub["lcsc_part"] and candidate.datasheet_url.strip() != sub["datasheet_url"]:
            raise DesignError(f"换型须核实并引用指定的厂家文档：{sub['datasheet_url']}")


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
    gaps, leads = [], {}
    for index, gap in enumerate(record["pending_materials"], 1):
        mpn = gap["mpn"]
        if sub := gap.get("substitution"):
            codes = [sub["lcsc_part"]]
            leads[codes[0]] = {"mpn": sub["mpn"], "datasheet": sub["datasheet_url"],
                               "reference": sub["basis"], "origin": "explicit retry proposal"}
        else:
            codes = exact_codes(parts, mpn) if mpn else []
        gaps.append({**gap, "id": index, "exact_candidates": codes})
    text = " ".join([context["block"]["scope"], *context["findings"], *context["requested"],
                     *(gap["mpn"] for gap in gaps), task])
    known = {code: item for code, item in parts.items() if mentions(text, item["mpn"])}
    return {"pending_materials": gaps, "catalog_candidates": {**known, **leads}}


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
        if sub := gap.get("substitution"):
            code = sub["lcsc_part"]
            evidence = context["verified_parts"].get(code, {})
            prefix = {"resistor": "R", "capacitor": "C"}.get(gap["kind"])
            if (code in matches and any(p.mpn.casefold() == mpn.casefold() for p in reply.materials)
                    and candidates[code].mpn.casefold() == sub["mpn"].casefold()
                    and evidence.get("datasheet_url") == sub["datasheet_url"]
                    and (not prefix or properties(candidates[code].symbol).get("Reference") == prefix)):
                continue
            outstanding.append(record["pending_materials"][gap["id"] - 1])
            errors.append(f"换型缺件须核验 {code} {mpn} 并提供指定文档 {sub['datasheet_url']}")
            continue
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
        if any(gap["mpn"].casefold() == sub["from_mpn"].casefold() for sub in record.get("material_substitutions", [])):
            continue
        if not any((gap["mpn"] or gap["requirement"]).casefold() == (old["mpn"] or old["requirement"]).casefold()
                   for old in outstanding):
            outstanding.append(gap)
    errors.extend(item.requirement if isinstance(item, MissingMaterial) else item for item in new)
    record["pending_materials"] = outstanding
    return errors
