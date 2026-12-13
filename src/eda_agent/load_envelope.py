"""Source-stage operating-envelope evidence for explicitly requested LDO rails.

The conservative idle floor is zero unless a separately verified permanent-load
contract exists. This gate does not qualify a circuit, parse a manufacturer's
PDF, supply base-load resistors, or turn a reviewer example into a requirement.
"""
import re

from pydantic import BaseModel, ConfigDict, Field

from .schematic_drawing import symbol_pins

LDO = re.compile(r"\bLDO\b|linear regulator|low[- ]dropout|线性稳压|低压差稳压", re.I)
PRELOAD = re.compile(r"permanent (?:preload|load)|guaranteed (?:minimum |idle )?load|永久负载|保证(?:的)?最小负载|强制预负载", re.I)


class OperatingEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lcsc_part: str = Field(pattern=r"^C[0-9]+$")
    mpn: str = Field(min_length=1)
    datasheet_url: str = Field(min_length=1)
    minimum_continuous_output_load_ma: float = Field(ge=0, le=1000, allow_inf_nan=False)
    recommended_input_min_v: float = Field(ge=0, le=1000, allow_inf_nan=False)
    recommended_input_max_v: float = Field(gt=0, le=1000, allow_inf_nan=False)
    source_locator: str = Field(min_length=3, max_length=320)
    continuous_guarantee: bool


def needed(task, block):
    # This initial gate is for explicitly specified LDOs, not all power or
    # analog chips. A genuine, specifically requested permanent-load design
    # continues through the standard engineering review and its own checks.
    scope = f"{block.title} {block.scope}"
    return bool(LDO.search(task or "") and LDO.search(scope) and not PRELOAD.search(task or ""))


def regulator_like(imported, evidence):
    roles = set()
    for pin in symbol_pins(imported):
        name = re.sub(r"[^A-Z0-9]", "", str(pin["name"]).upper())
        roles.add(re.sub(r"[0-9]+$", "", name))
    has_pin_role = all(roles & set(group) for group in (
        ("IN", "VIN", "INPUT"), ("OUT", "VOUT", "OUTPUT"), ("GND", "GROUND", "VSS")))
    text = " ".join((evidence.ratings, evidence.package_and_pads))
    return bool((has_pin_role or LDO.search(text)) and any(ref.upper().startswith("U") for ref in evidence.refs))


def validate(evidence, claims, vin=None):
    hit = [row for row in claims if row.lcsc_part == evidence.lcsc_part]
    if not hit:
        return "没有该器件准确型号的连续轻载工作条件"
    if len(hit) != 1:
        return "同一器件提交了多份不唯一的连续轻载证据"
    proof = hit[0]
    if proof.mpn != evidence.mpn or proof.datasheet_url != evidence.datasheet_url:
        return "轻载证据未绑定同一订货型号和已核验的厂家文档"
    if not proof.continuous_guarantee or proof.minimum_continuous_output_load_ma > 0:
        return "本功能块尚无可证明的持续预负载；须选择手册明确保证 0 mA 外部输出负载的稳压器"
    if proof.recommended_input_min_v >= proof.recommended_input_max_v or (vin is not None and not
            proof.recommended_input_min_v <= vin <= proof.recommended_input_max_v):
        return "指定输入电压超出连续轻载证据的推荐输入范围"
    return None


def nominal_input(task):
    # Only use an explicit single number labelled as the input in the user
    # task, not a nearby output, an arbitrary maximum, or an inferred source.
    choices = re.findall(r"(?:输入[：:为是 ]{0,4}|输入\s*额定[：: ]*|\binput\s*(?:of|:|is)?\s*)"
                         r"(\d+(?:\.\d+)?)\s*V\b", task or "", re.I)
    return float(choices[0]) if len(set(choices)) == 1 else None


def export_missing(xml, owners, scopes):
    # A current native component, C-number and exact MPN must be on each
    # governed sheet. A saved structure or an old page hash is not enough.
    seen = set()
    for node in xml.findall("./components/comp"):
        page = owners.get(node.get("ref"))
        if page not in scopes:
            continue
        code = node.findtext("./fields/field[@name='LCSC Part']")
        mpn = node.findtext("./fields/field[@name='MPN']")
        proof = scopes[page].get(code)
        if proof and proof.get("mpn") == mpn and proof.get("lcsc_part") == code:
            seen.add(page)
    return sorted(scopes.keys() - seen)
