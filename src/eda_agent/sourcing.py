"""Exact catalog lookup and bounded, per-item handoff of incomplete material research."""

import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, model_validator
from sexpdata import ExpectClosingBracket, ExpectNothing

from . import sexp
from .materials import LCSC_PATTERN, MaterialLibrary, properties
from .schematic_ai import PartCandidate, PartEvidence, Text, check_document_url
from .schematic_drawing import DrawingRecord, symbol_pins
from .spec import DesignError


# Leads, not accepted design evidence. Never infer a C-number from a value or series.
CATALOG = {
    "C6186": {
        "mpn": "AMS1117-3.3",
        "catalog": "https://www.lcsc.com/product-detail/C6186.html",
        "datasheet": "https://datasheet.lcsc.com/datasheet/pdf/e6935943fc6b1bbf350a1a0f3e90dc4a.pdf?productCode=C6186",
        "reference": "Advanced Monolithic Systems DS1117, p.1: AMS1117-3.3 SOT-223 ordering and physical pins; does not establish light-load stability",
    },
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
    refs: list[Text] | None = None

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


def _refs(values: list[str]) -> frozenset[str]:
    if (not isinstance(values, list) or not values
            or not all(isinstance(ref, str) and re.fullmatch(r"[A-Za-z]+[1-9][0-9]*", ref) for ref in values)
            or len(set(values)) != len(values)):
        return frozenset()
    return frozenset(values)


def _slot(gap: dict) -> frozenset[str]:
    """Only whole, unique template designators from a rejected candidate identify a slot."""
    if not gap["mpn"] or gap.get("substitution"):
        return frozenset()
    if "candidate_refs" in gap:
        return _refs(gap["candidate_refs"])
    # Old checkpoints stored the candidate in the workflow's own error prefix. Do not
    # infer refs from free-form prose, ranges, part numbers, or a subset of a list.
    prefix, sep, reason = gap["requirement"].partition(" · ")
    if sep and (reason.startswith(gap["mpn"] + " 缺少立创料号") or re.match(r"C[0-9]+ (?:导入|· )", reason)):
        return _refs(prefix.split(", "))
    return frozenset()


def exact_recovery_candidates(gaps: list[dict], *, retry_import: bool = False) -> list[PartCandidate]:
    """Recover the same rejected SKU/evidence, never synthesize a replacement or waive gates."""
    output = []
    counts = {}
    for gap in gaps:
        code = _candidate_code(gap)
        counts[code] = counts.get(code, 0) + 1
    for gap in gaps:
        code = _candidate_code(gap)
        old = gap.get("document_failure_candidate") or gap.get("cad_failure_candidate")
        if not old or not code or counts[code] != 1 or gap.get("substitution"):
            continue
        if old["lcsc_part"] != code or old["mpn"].casefold() != gap["mpn"].casefold():
            continue
        if gap.get("document_failure_candidate"):
            # Only an independently reviewed, part-bound lead. Vendor inventory
            # URLs and HTTP-to-HTTPS rewrites are not manufacturer evidence.
            lead = CATALOG.get(code, {})
            if lead.get("mpn", "").casefold() != old["mpn"].casefold():
                continue
            url = lead.get("datasheet", "")
        elif retry_import:
            url = old["datasheet_url"]
        else:
            continue
        try:
            check_document_url(url, code)
            output.append(PartCandidate.model_validate({**old, "datasheet_url": url}))
        except (ValidationError, ValueError):
            continue
    return output


def _exact_slot(gap: dict) -> frozenset[str]:
    refs = _slot(gap)
    if refs:
        return refs
    # A historical structured logical slot (e.g. CN_SWD) can pin a recheck
    # of the original exact SKU, but it is not substitution authority.
    old = gap.get("cad_failure_candidate") or gap.get("document_failure_candidate") or {}
    refs = old.get("refs", [])
    if (old.get("lcsc_part") == _candidate_code(gap) and old.get("mpn", "").casefold() == gap["mpn"].casefold()
            and isinstance(refs, list) and refs
            and all(isinstance(ref, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", ref) for ref in refs)
            and len(set(refs)) == len(refs)):
        return frozenset(refs)
    return frozenset()



def _candidate_code(gap: dict) -> str:
    if "candidate_code" in gap:
        return gap["candidate_code"]
    detail = gap["requirement"].partition(" · ")[2]
    match = re.match(r"(C[0-9]+) ", detail)
    return match[1] if match else ""


def _retry_gap(saved: dict, block: str, mpn: str, refs: list[str] | None = None) -> tuple[dict, dict]:
    if (saved.get("status") != "failed" or saved.get("failed_stage") != "resolve_block_materials"
            or saved.get("block_queue", [])[:1] != [block]):
        raise DesignError("只能为当前物料核验失败的功能块补充证据或指定换型")
    record = saved.get("block_records", {}).get(block, {})
    gaps = [g for g in record.get("pending_materials", []) if g["mpn"].casefold() == mpn.casefold()]
    if refs is not None:
        gaps = [gap for gap in gaps if not _slot(gap) or _slot(gap) == _refs(refs)]
    if len(gaps) != 1 or record.get("sheets") or record.get("pending_confirmation"):
        raise DesignError("须唯一匹配未保存功能块内尚未处理的缺件型号")
    return record, gaps[0]


def _pinned(task: str, gap: dict) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", gap["mpn"].casefold())
    code = _candidate_code(gap)
    return bool((compact and compact in re.sub(r"[^a-z0-9]", "", task.casefold())) or (code and mentions(task, code)))


def bind_confirmation(saved: dict, proposal: dict, task: str = "") -> None:
    try:
        confirmation = MaterialConfirmation.model_validate(proposal)
    except ValidationError as error:
        raise DesignError("补充物料证据无效：" + error.errors(include_url=False, include_input=False)[0]["msg"]) from error
    part = confirmation.part
    record, gap = _retry_gap(saved, confirmation.block, part.mpn, part.refs)
    if slot := _slot(gap):
        first = True
        for other in record["pending_materials"]:
            if other is gap:
                first = False
            elif _slot(other) == slot and other["mpn"].casefold() != part.mpn.casefold():
                if first or _pinned(task, other):
                    raise DesignError("补证不能用同一组位号的失败候选替换原始或指定型号")
    check_substitution_claim(record, part)
    if part.lcsc_part in record.get("codes", []) or part.lcsc_part in gap.get("already_accepted", []):
        raise DesignError("不能用本块已验收的料号抵消缺件")
    # Lock an explicit prior import (refs · C-number ...), not arbitrary numbers in the explanation.
    previous = re.match(r"^([A-Za-z]+[1-9][0-9]*(?:, [A-Za-z]+[1-9][0-9]*)*) · (C[0-9]+) ", gap["requirement"])
    if previous and (previous[2] != part.lcsc_part or set(previous[1].split(", ")) != set(part.refs)):
        raise DesignError("补充证据须沿用原缺件的位号和立创料号")
    record["pending_confirmation"] = {**confirmation.model_dump(mode="json"), "minimum_placements": len(slot) or 1,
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
    slot = _slot(gap)
    supplied_refs = _refs(sub.refs) if sub.refs is not None else frozenset()
    if sub.refs is not None and (not supplied_refs or supplied_refs != slot):
        raise DesignError("换型必须明确对应原缺件的完整位号，不得漏项、增项或重复")
    reused = sub.lcsc_part in record.get("codes", [])
    stored = evidence.get(sub.lcsc_part, {})
    if any(evidence.get(code, {}).get("mpn", "").casefold() == sub.from_mpn.casefold()
           for code in record.get("codes", [])):
        raise DesignError("缺料换型不能更改已核验原件")
    if reused:
        # Later-imported evidence can be rechecked only for the exact pending
        # slot to which it was offered, never an already accepted companion.
        found = any(row["candidate"] == sub.lcsc_part and row["original"] in {_candidate_code(gap), gap["mpn"]}
                    and _refs(row["refs"]) == slot for row in record.get("material_resolution_rejections", []))
        if (not supplied_refs or not all(ref.startswith(("R", "C")) for ref in supplied_refs)
                or not found or sub.lcsc_part in gap.get("already_accepted", [])
                or _refs(stored.get("refs", [])) != supplied_refs
                or stored.get("mpn", "").casefold() != sub.mpn.casefold()
                or stored.get("datasheet_url") != sub.datasheet_url):
            raise DesignError("不能用已验收器件抵消缺件；只可复核较晚导入且与完整无源器件位号和原厂文档一致的候选")
    data = {**sub.model_dump(exclude_none=True), "original_requirement": gap["requirement"]}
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


class FailedCandidate(MissingMaterial):
    # Internal provenance only. The model cannot invent this field in reply.missing.
    candidate_refs: list[str]
    candidate_code: str
    cad_failure_candidate: dict | None = None
    document_failure_candidate: dict | None = None


def candidate_failure(part: PartCandidate, reason: str, *, cad_failure: bool = False,
                      document_failure: bool = False) -> FailedCandidate:
    return FailedCandidate(mpn=part.mpn, requirement=f"{', '.join(part.refs)} · {reason}",
                           candidate_refs=part.refs if _refs(part.refs) else [], candidate_code=part.lcsc_part,
                           cad_failure_candidate=part.model_dump() if cad_failure else None,
                           document_failure_candidate=part.model_dump() if document_failure else None)


def _observe_alternative(record: dict, context: dict, original: dict, other: dict) -> bool:
    """A failed alternative is not a second requirement or permission to substitute."""
    slot = _slot(original)
    if (not slot or slot != _slot(other) or original["kind"] != other["kind"]
            or original["mpn"].casefold() == other["mpn"].casefold()):
        return False
    code, model = _candidate_code(other), other["mpn"].casefold()
    accepted = set(record.get("codes", [])) | set(other.get("already_accepted", []))
    if (code in accepted or code in context["verified_parts"] or _pinned(context.get("task") or "", other)
            or any(item.get("mpn", "").casefold() == model for item in context["verified_parts"].values())):
        return False
    observation = {"original_mpn": original["mpn"], "refs": sorted(slot), "mpn": other["mpn"],
                   "lcsc_part": code, "failure": other["requirement"]}
    history = record.get("material_candidate_observations", [])
    if observation not in history:
        record["material_candidate_observations"] = [*history, observation]
    return True


def complete_confirmation(record: dict, context: dict, confirmation: dict, attempt: int) -> None:
    """Called only after the exact C-number and manufacturer model were imported and verified."""
    part, pending = confirmation["part"], record["pending_materials"]
    owner = next(gap for gap in pending if gap["mpn"].casefold() == part["mpn"].casefold()
                 and gap["requirement"] == confirmation["original_requirement"])
    remaining, resolved = [], set()
    for index, gap in enumerate(pending, 1):
        if gap is owner or _observe_alternative(record, context, owner, gap):
            resolved.update([gap["requirement"], f"缺件 {index} 未收到对应的新增或修正物料证据：{gap['mpn']}"])
        else:
            remaining.append(gap)
    clear_findings(record, context, resolved)
    record["pending_materials"] = remaining
    record["material_confirmations"] = [*record.get("material_confirmations", []),
                                        {**confirmation, "attempt": attempt}]


def clear_findings(record: dict, context: dict, resolved: set[str]) -> None:
    # One checkpoint finding may join several diagnostics. Match complete emitted messages
    # only, including requirements which themselves contain Chinese semicolons.
    tokens = "|".join(re.escape(s) for s in sorted(resolved, key=len, reverse=True))
    cleared = re.compile(rf"(?:^|；)(?:{tokens})(?=；|$)")
    record["materials_findings"] = [left for msg in context["findings"] if (left := cleared.sub("", msg).strip("；"))]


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


def identity_conflict(record, part, imported, parts, task):
    requested, observed, code = part.mpn, imported.mpn, part.lcsc_part
    alternatives = sorted(k for k in exact_codes(parts, requested) if k != code)
    if not alternatives or mentions(task or "", code):
        return None
    item = {"lcsc_part": code, "requested_mpn": requested, "unverified_cad_name": observed,
            "refs": sorted(_refs(part.refs)), "verified_lookup_alternatives": alternatives}
    if not item["refs"]:
        return None
    rows = record.setdefault("material_identity_conflicts", [])
    if item not in rows:
        rows.append(item)
    return identity_guidance(item)


def identity_guidance(item):
    return (f"{item['lcsc_part']} 的 CAD 名称 {item['unverified_cad_name']} 未证实为完整订货型号；"
            f"保留原要求 {item['requested_mpn']}，改核验完整型号对应目录号 "
            + "、".join(item["verified_lookup_alternatives"]) + "，不要重复用已冲突目录号或删除后缀")


def identity_echo(record, part, task):
    if mentions(task or "", part.lcsc_part):
        return None
    return next((identity_guidance(item) for item in record.get("material_identity_conflicts", [])
                 if item["lcsc_part"] == part.lcsc_part and
                 frozenset(item["refs"]) == _refs(part.refs) and
                 part.mpn.casefold() in {item["requested_mpn"].casefold(),
                                         item["unverified_cad_name"].casefold()}), None)


def check_substitution_claim(record: dict, candidate: PartCandidate) -> None:
    """Reject crossed identities before registering them as verified project evidence."""
    for sub in record.get("material_substitutions", []):
        mpn = candidate.mpn.casefold()
        if mpn == sub["from_mpn"].casefold():
            raise DesignError(f"请勿重新提交已撤回的初选型号 {candidate.mpn}")
        if (candidate.lcsc_part == sub["lcsc_part"]) != (mpn == sub["mpn"].casefold()):
            raise DesignError(f"换型须使用配对的立创编号和完整型号：{sub['lcsc_part']} {sub['mpn']}")
        if candidate.lcsc_part == sub["lcsc_part"]:
            if candidate.datasheet_url.strip() != sub["datasheet_url"]:
                raise DesignError(f"换型须核实并引用指定的厂家文档：{sub['datasheet_url']}")
            if sub.get("refs") and _refs(candidate.refs) != _refs(sub["refs"]):
                raise DesignError("换型回执没有覆盖已核准的完整位号")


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
            data = gap.model_dump()
            if not isinstance(gap, FailedCandidate):
                data["candidate_refs"] = []  # Explicitly reported needs are not failed alternative imports.
            result.append({**data, "mpn": mpn, "already_accepted": list(accepted)})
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
        excluded = {row["lcsc_part"] for row in record.get("material_identity_conflicts", [])
                    if row["requested_mpn"].casefold() == mpn.casefold()
                    and frozenset(row["refs"]) == _slot(gap) and not mentions(task, row["lcsc_part"])}
        alternate = set(codes) - excluded
        gaps.append({**gap, "id": index, "exact_candidates": sorted(alternate),
                     **({"rejected_identity_codes": sorted(excluded)} if excluded else {})})
    text = " ".join([context["block"]["scope"], *context["findings"], *context["requested"],
                     *(gap["mpn"] for gap in gaps), task])
    known = {code: item for code, item in parts.items() if mentions(text, item["mpn"])}
    return {"pending_materials": gaps, "catalog_candidates": {**known, **leads}}


def _passive_header_contract(evidence: dict) -> tuple | None:
    """Only a deliberately verifiable class of interchangeable, unkeyed headers."""
    text = " ".join(evidence.get(key, "") for key in ("ratings", "package_and_pads")).casefold()
    count = {int(v) for v in re.findall(r"(?<!\d)1\s*[x×*]\s*(\d{1,2})(?:p\b|\b)", text)}
    pitch = {float(v) for v in re.findall(r"(\d+(?:\.\d+)?)\s*mm\s*(?:pin\s*)?pitch", text)}
    gender = {v for v in ("female", "male") if re.search(r"\b" + v + r"\b", text)}
    if (len(count) != 1 or len(pitch) != 1 or len(gender) != 1 or
            not re.search(r"\bthrough[ -]hole\b", text) or not re.search(r"\bheader\b", text) or
            re.search(r"\b(?:keyed|shrouded|right.angle|locking|latch|differential)\b", text)):
        return None
    return next(iter(count)), next(iter(pitch)), next(iter(gender))


def _header_pads(part, expected: tuple) -> bool:
    count, pitch, _ = expected
    if not 2 <= count <= 32 or not 0.5 <= pitch <= 12:
        return False
    numbers = [str(n) for n in range(1, count + 1)]
    try:
        pins = [p for p in symbol_pins(part) if p["style"] <= 1]
        if sorted(p["number"] for p in pins) != sorted(numbers) or any(p["type"] != "passive" for p in pins):
            return False
        rows = [p for p in sexp.children(sexp.read(part.footprint_path), "pad") if p[1]]
        pads = {str(p[1]): p for p in rows}
        if len(rows) != count or set(pads) != set(numbers) or any(str(p[2]) != "thru_hole" for p in pads.values()):
            return False
        locations = [sexp.child(pads[n], "at")[1:3] for n in numbers]
        x, y = locations[0]
        dx, dy = locations[1][0] - x, locations[1][1] - y
        return abs((dx*dx + dy*dy)**0.5 - pitch) <= 0.03 and all(
            abs(a - (x + idx*dx)) <= 0.03 and abs(b - (y + idx*dy)) <= 0.03
            for idx, (a, b) in enumerate(locations))
    except (OSError, TypeError, ValueError, IndexError, KeyError, ExpectClosingBracket, ExpectNothing):
        return False


def _accept_cad_replacement(record, context, gap, candidates, claim, diagnostics: list[str]) -> bool:
    # Do not interpret ordinary missing evidence as change authority, and never
    # use a pre-existing companion, a saved sheet, an exact user lock, or partial refs.
    old = gap.get("cad_failure_candidate") or gap.get("document_failure_candidate")
    slot = _slot(gap)
    code = claim.lcsc_part
    task = context.get("task") or ""
    def reject(reason):
        diagnostics.append(f"缺件 {gap['id']} · 候选 {code} 未验收：{reason}")
        record.setdefault("material_resolution_rejections", []).append({
            "original": _candidate_code(gap) or gap["mpn"], "refs": sorted(_exact_slot(gap)),
            "candidate": code, "reason": reason,
        })
        return False

    if record.get("sheets") or _pinned(task, gap):
        return reject("原料由用户锁定或已用于已保存图页；须补同型号证据或走经确认的换型")
    if not old:
        return reject("未保存原候选的失败证据，不能将型号变化当作同件补证")
    if not slot:
        return reject("原挂起项没有可唯一核对的完整物理位号，须补位号及实际接口约束")
    if code == _candidate_code(gap) or code in gap["already_accepted"] or code not in candidates or not claim.basis.strip():
        return reject("缺少独立的替代件或明确的替代依据")
    evidence = context["verified_parts"].get(code, {})
    part = candidates[code]
    if (_refs(evidence.get("refs", [])) != slot or not isinstance(evidence.get("mpn"), str) or
            part.mpn.casefold() != evidence["mpn"].casefold() or not evidence.get("datasheet_url") or
            part.mpn.casefold() == gap["mpn"].casefold()):
        return reject("完整位号集合、目录型号或原厂文档未匹配")
    contract = _passive_header_contract(old)
    if not contract:
        return reject("不属于可自动验证的单排无键排针；须核实实际器件工况、引脚或机械接口后走换型")
    if _passive_header_contract(evidence) != contract or not _header_pads(part, contract):
        return reject("排针结构、间距、性别或实际焊盘布局与原接口不一致")
    ratings: dict[str, float] = {}
    for v, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([av])\b", old.get("ratings", "").casefold()):
        ratings[unit] = max(ratings.get(unit, 0), float(v))
    for unit, minimum in ratings.items():
        clauses = re.split(r"[;,；，]", evidence.get("ratings", "").casefold())
        values = [float(v) for clause in clauses
                  if not re.search(r"\b(?:bench|application|used (?:as|at|for)|load current|input duty)\b|台架|应用|用于", clause)
                  for v in re.findall(r"(\d+(?:\.\d+)?)\s*" + unit + r"\b", clause)]
        # Duplicated identical ratings in a summary are unambiguous; distinct
        # values could be an application voltage, not the contact rating.
        if len(set(values)) != 1 or values[0] < minimum:
            diagnostics.append(f"{code}：替代件未给出单一且不低于 {minimum:g} {unit.upper()} 的"
                               "原厂连接器额定值；额定值字段不要混入应用电压或负载电流")
            return False
    record.setdefault("cad_candidate_replacements", []).append({
        "refs": sorted(slot), "original_mpn": gap["mpn"], "original_code": _candidate_code(gap),
        "original_failure": gap["requirement"],
        "failed_gate": "cad_import" if gap.get("cad_failure_candidate") else "manufacturer_document",
        "lcsc_part": code, "mpn": part.mpn,
        "datasheet_url": evidence["datasheet_url"], "contract": list(contract), "basis": claim.basis,
    })
    return True


def reconcile_gaps(record: dict, context: dict, reply, parts: dict, materials: MaterialLibrary,
                   failed: list[MissingMaterial], fresh: set[str]) -> list[str]:
    """Do not let an already accepted companion part or unrelated new import clear a missing item."""
    outstanding, errors = [], []
    record.pop("material_resolution_rejections", None)
    gaps = context["pending_materials"]
    for gap in gaps:
        mpn = gap["mpn"]
        candidates = {code: materials.parts[code] for code in record["codes"]
                      if (code not in gap["already_accepted"] or code in fresh) and code in materials.parts}
        slot = _slot(gap)
        exact_slot = _exact_slot(gap)
        exact_sku = _candidate_code(gap) if exact_slot and not slot else None
        def matching_refs(code):
            refs = context["verified_parts"].get(code, {}).get("refs", [])
            if not exact_slot:
                return True
            return len(refs) == len(exact_slot) and frozenset(refs) == exact_slot

        matches = [code for code, part in candidates.items() if mpn and part.matches_mpn(mpn)
                   and (not exact_sku or code == exact_sku) and matching_refs(code)]
        if sub := gap.get("substitution"):
            code = sub["lcsc_part"]
            evidence = context["verified_parts"].get(code, {})
            prefix = {"resistor": "R", "capacitor": "C"}.get(gap["kind"])
            if (code in matches and any(p.mpn.casefold() == mpn.casefold() for p in reply.materials)
                    and candidates[code].mpn.casefold() == sub["mpn"].casefold()
                    and evidence.get("datasheet_url") == sub["datasheet_url"]
                    and (not sub.get("refs") or _refs(evidence.get("refs", [])) == _refs(sub["refs"]))
                    and (not prefix or properties(candidates[code].symbol).get("Reference") == prefix)):
                continue
            outstanding.append(record["pending_materials"][gap["id"] - 1])
            errors.append(f"换型缺件须核验 {code} {mpn} 并提供指定文档 {sub['datasheet_url']}")
            continue
        if len(matches) == 1:
            part = matches[0]
            record.setdefault("material_resolutions", []).append({
                "gap": gap["id"], "requirement": gap["requirement"], "lcsc_part": part,
                "basis": "同一订货型号及完整位号已通过文档和 CAD 核验",
                "resolution_type": "exact_identity",
            })
            continue
        # For a need without a selected MPN require explicit assignment, not any new code.
        claims = [r for r in reply.resolutions if r.gap == gap["id"]]
        if len(claims) > 1:
            errors.append(f"缺件 {gap['id']} 有多条互斥的候选指派，须明确唯一候选")
        elif len(claims) == 1 and claims[0].lcsc_part not in candidates:
            errors.append(f"缺件 {gap['id']} · 候选 {claims[0].lcsc_part} 尚未通过本块物料/导入核验，不能关闭缺件")
        elif len(claims) == 1:
            claim = claims[0]
            prefix = {"resistor": "R", "capacitor": "C"}.get(gap["kind"])
            correct_kind = not prefix or properties(candidates[claim.lcsc_part].symbol).get("Reference") == prefix
            if (claim.lcsc_part in matches or (not mpn and correct_kind)
                    or _accept_cad_replacement(record, context, gap, candidates, claim, errors)):
                record["material_resolutions"] = [*record.get("material_resolutions", []),
                                                  {"requirement": gap["requirement"], **claim.model_dump()}]
                continue
        outstanding.append(record["pending_materials"][gap["id"] - 1])
        if not claims:
            errors.append(f"缺件 {gap['id']} 未收到对应的新增或修正物料证据：{mpn or gap['requirement']}")
        elif len(claims) == 1 and not any(message.startswith((f"缺件 {gap['id']} ", claims[0].lcsc_part + "："))
                                          for message in errors):
            errors.append(f"缺件 {gap['id']} · 候选 {claims[0].lcsc_part} 类型与缺件要求不符")
    # Generic retry prose is not another part; structured missing items remain independent.
    new = [*reply.missing, *failed]
    observed = set()
    for gap in material_gaps(new, parts, record["codes"], legacy=bool(gaps)):
        if any(gap["mpn"].casefold() == sub["from_mpn"].casefold() for sub in record.get("material_substitutions", [])):
            continue
        slot = _slot(gap)
        owners = [old for old in record["pending_materials"] if slot and _slot(old) == slot]
        if len(owners) == 1 and _observe_alternative(record, context, owners[0], gap):
            observed.add(gap["requirement"])
            continue
        duplicate = next((old for old in outstanding
                          if (gap["mpn"] or gap["requirement"]).casefold() ==
                             (old["mpn"] or old["requirement"]).casefold() and slot == _slot(old)), None)
        if duplicate is None:
            outstanding.append(gap)
        elif (slot and _candidate_code(gap) and _candidate_code(gap) == _candidate_code(duplicate)
              and gap.get("document_failure_candidate") and not duplicate.get("document_failure_candidate")):
            # A corrected identity can still fail the document gate in a later
            # round. Preserve that typed observation on the same physical slot;
            # never grant substitution authority from a different code or refs.
            duplicate["document_failure_candidate"] = gap["document_failure_candidate"]
    errors.extend(item.requirement if isinstance(item, MissingMaterial) else item for item in new
                  if not isinstance(item, FailedCandidate) or item.requirement not in observed)
    record["pending_materials"] = outstanding
    return errors


def verified_drawing_reuse(context: dict, reused: set[str], materials: MaterialLibrary) -> PartEvidence | None:
    """Recognize a single request for an exact, already-approved type, never a substitute."""
    requested = context["requested"]
    if len(requested) != 1 or context["pending_materials"]:
        return None
    text = requested[0]
    tokens = re.findall(r"(?<![a-z0-9])C[0-9]+", text, re.I | re.ASCII)
    if len(tokens) != 1 or not mentions(text, tokens[0]):
        return None
    code = tokens[0]
    if code not in reused or code not in context["accepted_for_block"]:
        return None
    # Do not treat a code used for comparison, re-verification or a mixed request as authorization.
    if re.search(r"[;；\n+]|\b(?:and|or|plus|replace|instead|wrong|incompatible|mismatch|recheck|different)\b"
                 r"|另需|还需|以及|替换|不符|不适用|更正|复核|重查", text, re.I):
        return None
    imported = materials.parts.get(code)
    try:
        evidence = PartEvidence.model_validate(context["verified_parts"].get(code))
    except ValidationError:
        return None
    if (not imported or imported.code != code or evidence.lcsc_part != code
            or not imported.matches_mpn(evidence.mpn)):
        return None

    # Refuse contradictory explicit passive values/packages rather than infer equivalence.
    def specs(value: str) -> set[str]:
        value = value.replace("µ", "u").replace("μ", "u").replace("Ω", "ohm")
        return {re.sub(r"\s+", "", item).casefold() for item in re.findall(
            r"(?<![a-z0-9.])(?:[0-9]+(?:\.[0-9]+)?\s*(?:[pnum]?F|[kM]?ohms?|V)|"
            r"0201|0402|0603|0805|1206|1210|1812|X7R|X5R|C0G|NP0)(?![a-z0-9])", value, re.I)}

    if not specs(text) <= specs(evidence.ratings + " " + evidence.package_and_pads):
        return None
    # Reuse the same symbol/pin/footprint audit as delivery. No importer or supplier calls.
    try:
        materials.verify_part(imported, imported.symbol_id, imported.footprint_id,
                              imported.symbol, properties(imported.symbol))
    except (OSError, ValueError, IndexError, TypeError, AssertionError, ExpectClosingBracket, ExpectNothing, DesignError):
        return None
    return evidence
