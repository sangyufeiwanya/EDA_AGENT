"""Source-stage operating-envelope evidence for explicitly requested LDO rails.

The conservative inlet is a zero external load. The source witness is a
bounded PDF extraction, not a certificate of circuit accuracy, sufficient
headroom across all corners, or permission to add a load resistor.
"""
import json
import math
import re
from hashlib import sha256
from io import BytesIO
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .evidence_cache import MAX_SOURCE_BYTES, source_snapshot
from .schematic_drawing import symbol_pins
from .spec import DesignError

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

    @field_validator("source_locator", mode="before")
    @classmethod
    def compact_display_locator(cls, value):
        # An advisory display string, not the manufacturer witness. Keep the
        # original response artifact and the independently verified excerpt.
        if not isinstance(value, str) or len(value) > 4096:
            return value
        compact = " ".join(value.split())
        if len(compact) <= 320:
            return compact
        end = compact.rfind(" ", 240, 319)
        return compact[:end if end >= 240 else 319] + "…"


def task_requires_proof(task):
    # A specifically requested permanent-load design has its own review.
    return bool(LDO.search(task or "") and not PRELOAD.search(task or ""))


def local_owner(block):
    role = getattr(block, "ldo_role", None)
    if role is not None:
        return role == "local"
    # Legacy plans have only prose. A mention as a rail destination or
    # upstream/downstream reference is not a promise to place that device.
    if LDO.search(block.title):
        return True
    for hit in LDO.finditer(block.scope):
        prefix = block.scope[max(0, hit.start() - 100):hit.start()]
        suffix = block.scope[hit.end():hit.end() + 80]
        external = re.search(
            r"(?:feeds?|powers?|supplies|to|from|before|after)\s+(?:(?:the|an?|downstream|upstream|external)\s+)*$"
            r"|(?:为|给|馈入|送往|来自|供给|连接|外部|下游|上游)\s*$", prefix, re.I)
        positive = re.search(
            r"(?:include|place|mount|integrate|use|implement|with|using)\s+(?:(?:the|an?|on.board)\s+)*$"
            r"|(?:采用|使用|放置|安装|集成|板载|包含)\s*$", prefix, re.I) or re.match(
                r"\s*(?:generat\w*|regulat\w*|converts?|provides?|produces?|生成|输出|稳压)", suffix, re.I)
        if positive and not external:
            return True
    return False


def needed(task, block):
    return task_requires_proof(task) and local_owner(block)


# Research leads, not approvals. All still go through exact SKU/CAD and PDF gates.
# Keep variants separate: the P-option changes behavior even in the same package.
_OPERATING_LEADS = {
    "C5142805": ("TPS7A0233DBVR", "https://www.ti.com/lit/ds/symlink/tps7a02.pdf", 3.3, 1.5, 6.0, "§6.3 0–200 mA; check non-P enable/discharge"),
    "C2887324": ("TPS7A0233PDBVR", "https://www.ti.com/lit/ds/symlink/tps7a02.pdf", 3.3, 1.5, 6.0, "§6.3 0–200 mA; check P-option output discharge"),
    "C26833": ("TLV70233DBVR", "https://www.ti.com/lit/ds/symlink/tlv702.pdf", 3.3, 2.0, 5.5, "Current revision §6.3 0–300 mA; check effective capacitance"),
    "C88419": ("MIC5504-3.3YM5-TR", "https://datasheet.lcsc.com/datasheet/pdf/c98548f6fd360db5200b25efc9432615.pdf?productCode=C88419",
                3.3, 2.5, 5.5, "§4.3 stable/in regulation with no load; check enable and startup"),
}


def operating_leads(scope, vin):
    """Match known voltage and documented input range; never infer a missing output target."""
    stated = {float(v) for v in re.findall(r"(?<![\d.])([0-9]+(?:\.[0-9]+)?)\s*v\b", scope, re.I)}
    stated.update(float(x + "." + y) for x, y in re.findall(r"\b([0-9]+)v([0-9]+)\b", scope, re.I))
    if vin is None:
        return {}
    outputs = {v for v in stated if v < vin}
    if len(outputs) != 1:
        return {}
    return {sku: {"mpn": mpn, "datasheet": document, "reference": reference,
                  "origin": "operating-envelope lead; verify source, variant and application again"}
            for sku, (mpn, document, out, vmin, vmax, reference) in _OPERATING_LEADS.items()
            if out in outputs and vmin <= vin <= vmax and out < vin}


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


# Require affirmative operating evidence. Neither absence of a contrary clause
# nor 'no minimum ESR', Iq, a typical plot or a test caption can prove this.
NO_MINIMUM = re.compile(r"(?:there is |has |with )?no (?:required )?minimum (?:external )?(?:output )?"
                        r"load(?: current)?(?: requirement(?:s)?| (?:is )?(?:required|needed))")
DOES_NOT_NEED = re.compile(r"(?:does|do) not require (?:a |any )?(?:minimum|external) "
                           r"(?:external )?(?:output )?load(?: current)?\b")
REGULATED_WITHOUT_LOAD = re.compile(r"\bstable and in regulation (?:with no load|without (?:a )?load)\b")
STABLE_AT_ZERO = re.compile(r"\bstable (?:at|with|down to) 0(?:[.,]0+)?\s*ma(?: of)? "
                            r"(?:external |output )?load current\b")


def affirmative_excerpt(text):
    normalized = " ".join(text.casefold().split())
    for pattern in (NO_MINIMUM, DOES_NOT_NEED, STABLE_AT_ZERO, REGULATED_WITHOUT_LOAD):
        for hit in pattern.finditer(normalized):
            prefix = normalized[max(0, hit.start() - 35):hit.start()]
            if pattern in (STABLE_AT_ZERO, REGULATED_WITHOUT_LOAD) and re.search(r"(?:not|never|unstable|not guaranteed)\s*$", prefix):
                continue
            return hit[0]
    return None



class NoAffirmativeEvidence(DesignError):
    """Document was read but had no admissible operating evidence."""


class _SameHost(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        first, new = urlsplit(req.full_url), urlsplit(newurl)
        if new.scheme != "https" or new.hostname != first.hostname or new.username or new.password or new.port not in {None, 443}:
            raise DesignError("PDF 跳转出已核实发布者")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.lcsc.com/"})
    with build_opener(_SameHost()).open(request, timeout=12) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024 or not data.startswith(b"%PDF-"):
        raise DesignError("原厂文档非可读取的有界 PDF")
    return data


def _pages(data):
    from pypdf import PdfReader
    pdf = PdfReader(BytesIO(data), strict=False)
    if pdf.is_encrypted and not pdf.decrypt(""):
        raise DesignError("原厂 PDF 需要密码，保持未核验")
    return list(pdf.pages[:48])


def recommended_zero_row(text):
    rows = text.splitlines()
    for i, line in enumerate(rows):
        if not re.fullmatch(r"\s*(?:\d+(?:\.\d+)*\s+)?recommended operating conditions\s*", line, re.I):
            continue
        columns = False
        for line in rows[i+1:i+23]:
            if re.match(r"\s*\d+(?:\.\d+)+\s+\S", line):
                break
            if re.search(r"\bmin\b.*\bmax\b.*\bunit\b", line, re.I):
                columns = True
            m = re.fullmatch(r"\s*(?:i\s*(?:out|load)\s+)?(?:output|load) current\s+0(?:\.0+)?"
                             r"\s+(?:[—–-]\s+)?([0-9]+(?:\.[0-9]+)?)\s+(m?a)\s*", line, re.I)
            if columns and m and float(m[1]) > 0:
                return " ".join(line.split())
    return None


def original_publisher(texts, url):
    target = urlsplit(url)
    host = target.hostname or ""
    if (target.scheme != "https" or not re.fullmatch(r"www\.[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
            or host.endswith(".lcsc.com") or target.username or target.password
            or target.port not in {None, 443} or not target.path.strip("/")):
        return False
    # A host stated by the Agent or an MPN shared by multiple vendors is not
    # authority. Require a repeated imprint in the SKU-linked publisher PDF.
    token = re.compile(r"(?<![.a-z0-9-])" + re.escape(host) + r"(?![.a-z0-9-])", re.I)
    hits = [bool(token.search(text)) for text in texts[:5]]
    return bool(hits and hits[0] and sum(hits) >= 2)


def _extract(pages, texts):
    for i, (page, text) in enumerate(zip(pages, texts, strict=True), 1):
        if excerpt := affirmative_excerpt(text):
            return i, excerpt, "explicit_statement"
        if "recommended operating conditions" in text.casefold():
            if excerpt := recommended_zero_row(page.extract_text(extraction_mode="layout") or ""):
                return i, excerpt, "recommended_conditions"
    return None


def pdf_witness(part, resolver):
    from pypdf.errors import DependencyError, PdfReadError

    code = part.lcsc_part
    linked = resolver(part.model_copy(update={"datasheet_url": f"https://www.lcsc.com/datasheet/{code}.pdf"}))
    if not re.fullmatch(r"https://datasheet\.lcsc\.com/datasheet/pdf/[a-f0-9]{32}\.pdf\?productCode="
                        + re.escape(code), linked):
        raise DesignError("供应商没有返回可核实的同料号原厂 PDF，不能采信零负载声明")
    try:
        data = _download(linked)
        pages = _pages(data)
        texts = [page.extract_text() or "" for page in pages]
        if match := _extract(pages, texts):
            number, excerpt, method = match
            return {"source_pdf": linked, "pdf_sha256": sha256(data).hexdigest(),
                    "pdf_page": number, "excerpt": excerpt, "method": method, "output_capacitor_limits": output_esr_limit(texts),
                    "capacitance_floors": capacitance_floors(texts)}
        if original_publisher(texts, part.datasheet_url):
            direct = _download(part.datasheet_url)
            new_pages = _pages(direct)
            new_texts = [page.extract_text() or "" for page in new_pages]
            order = re.compile(r"(?<![a-z0-9-])" + re.escape(part.mpn) + r"(?![a-z0-9-])", re.I)
            if any(order.search(page) for page in new_texts) and (match := _extract(new_pages, new_texts)):
                number, excerpt, method = match
                return {"source_pdf": part.datasheet_url, "pdf_sha256": sha256(direct).hexdigest(),
                        "pdf_page": number, "excerpt": excerpt, "method": method,
                        "sku_linked_pdf": linked, "sku_linked_sha256": sha256(data).hexdigest(), "output_capacitor_limits": output_esr_limit(new_texts),
                        "capacitance_floors": capacitance_floors(new_texts)}
    except (OSError, ValueError, PdfReadError, DependencyError, NotImplementedError) as error:
        raise DesignError(f"同料号原厂 PDF 无法读取：{type(error).__name__}") from error
    raise NoAffirmativeEvidence("同料号原厂 PDF 未找到可复核的连续零负载肯定条款或推荐范围")


def output_esr_limit(pages):
    """Only explicit max ESR in an output-capacitor stability range."""
    values = []
    for index, page in enumerate(pages, 1):
        text = " ".join(page.casefold().split())
        for match in re.finditer(
                r"(?:output stability|capacitor c\s*out|output capacit(?:or|ance)).{0,115}?"
                r"(?:equivalent series resistance|esr).{0,70}?limits?\s+of\s+"
                r"\d+(?:\.\d+)?\s*m?\s*(?P<unit>ω|Ω|ohms?|/c[0-9a-f]{4})"
                r"(?:\s*\([^)]{1,12}\))?\s*(?:to|–|—)\s*(?P<max>\d+(?:\.\d+)?)"
                r"\s*(?P<m>m)?\s*(?P=unit)\s+(?:is\s+)?required", text):
            upper = float(match["max"]) * (0.001 if match["m"] else 1)
            values.append((upper, index))
    if len({v for v, _ in values}) == 1:
        value, page = values[0]
        return {"max_esr_ohm": value, "pdf_page": page}
    return None


def capacitance_floors(pages):
    """Read affirmative stability requirements, not typical BOM or nominal examples."""
    found = {}
    value = r"(?P<value>\d+(?:\.\d+)?)\s*[μµu]f"
    for n, page in enumerate(pages, 1):
        text = " ".join(page.casefold().split())
        for direction in ("input", "output"):
            lead = rf"(?P<effective>effective\s+)?{direction}\s+capacit(?:or|ance)"
            patterns = (
                rf"{lead}\s+(?:of\s+)?{value}\s*(?:or greater\s*)?(?:is\s+)?required",
                rf"requires?\s+an?\s+{lead}\s+(?:of\s+)?{value}\s+or greater\s+to maintain stability",
                rf"{lead}\s+(?:of\s+)?{value}\s+minimum\s+required for stability",
            )
            # A normative stability statement can put the I/O endpoint after
            # the numerical floor. Require affirmative stable wording and an
            # explicit "or larger" lower bound; a typical BOM is not evidence.
            patterns += (
                rf"\bstable with (?:an?\s+)?(?P<effective>effective)\s+capacitance\s+"
                rf"(?:of\s+)?{value}\s+or (?:larger|greater|more|higher)\s+"
                rf"(?:at|on|across)\s+(?:the\s+)?{direction}\b",
            )
            for pattern in patterns:
                for match in re.finditer(pattern, text):
                    # Avoid reading an explicitly negative or conditional
                    # stable-with statement as an unconditional floor.
                    if match.group().startswith("stable with"):
                        before = re.split(r"[.!?;](?!\d)", text[:match.start()])[-1]
                        after = re.split(r"[.!?;](?!\d)", text[match.end():], maxsplit=1)[0]
                        if (re.search(r"\b(?:not|never|if|unless|provided that)\b", before)
                                or re.search(r"\b(?:if|unless|provided that)\b", after)):
                            continue
                    number = float(match["value"])
                    if number <= 0:
                        continue
                    row = {"minimum_uf": number, "pdf_page": n, "explicit_effective": bool(match["effective"])}
                    current = found.get(direction)
                    if not current or (row["explicit_effective"], number) > (
                            current["explicit_effective"], current["minimum_uf"]):
                        found[direction] = row
    return found


def _rail_volts(name):
    label = name.rsplit("/", 1)[-1].upper().strip().lstrip("+")
    match = re.fullmatch(r"(?:(?:VDD|VCC|VIN|VOUT)_?)?(?:([0-9]{1,2})(?:\.([0-9]+))?V|([0-9]{1,2})V([0-9]+))(?:_(?:IN|OUT))?", label)
    if not match:
        return None
    a, b, c, d = match.groups()
    return float(f"{a or c}.{b or d or '0'}")


def _samsung_curve(data, mpn):
    html = data.decode("utf-8")
    if not re.search(r"(?<![A-Z0-9])" + re.escape(mpn) + r"(?![A-Z0-9])", html):
        return None
    matches = re.findall(
        r'"graphType"\s*:\s*"DCBias"\s*,\s*"dsDcFre"\s*:\s*1000\s*,\s*"dsDcSign"\s*:\s*1\.0\s*,'
        r'\s*"chartList"\s*:\s*\[\s*\{\s*"asixYOption"\s*:\s*"DeltaC"\s*,\s*"data"\s*:\s*(\[.*?\])',
        html, re.S)
    if len(matches) != 1:
        return None
    try:
        points = [(float(row["x"]), float(row["y"])) for row in json.loads(matches[0])]
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v >= 0 and math.isfinite(pct) and -100 <= pct <= 100 for v, pct in points):
        return None
    # Some publisher curves append selected or calculated samples after the grid.
    # Sort the same documented series; conflicting duplicate voltages are ambiguous.
    points = sorted(set(points))
    if (len(points) < 2 or points[0] != (0.0, 0.0)
            or any(left[0] >= right[0] for left, right in zip(points, points[1:]))):
        return None
    return points


def _samsung_cap_source(data, mpn):
    points = _samsung_curve(data, mpn)
    if not points:
        return None
    nominal = re.findall(
        r"<th\b[^>]*>\s*Capacitance\s*</th>\s*<td\b[^>]*>\s*"
        r"([0-9]+(?:\.[0-9]+)?)\s*([µμunp])F\s*</td>", data.decode("utf-8"), re.I)
    if len(nominal) != 1:
        return None
    value, unit = nominal[0]
    uf = float(value) * {"µ": 1, "μ": 1, "u": 1, "n": 0.001, "p": 0.000001}[unit.lower()]
    if not math.isfinite(uf) or uf <= 0:
        return None
    return {"points": points, "nominal_uf": uf}


def _bias_curve(mpn):
    # Do not follow Agent-provided URLs. Match the complete imported order code.
    if not re.fullmatch(r"CL[0-9]{2}[A-Z][0-9]{3}[A-Z0-9]{7}", mpn):
        return None
    url = f"https://product.samsungsem.com/mlcc/{mpn[:-1]}.do"

    def fetch():
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with build_opener(_SameHost()).open(request, timeout=8) as response:
                return response.read(MAX_SOURCE_BYTES + 1)
        except (ValueError, DesignError):
            return b""

    snapshot = source_snapshot("samsung-mlcc-dcbias-1khz-1v", mpn, lambda data: _samsung_cap_source(data, mpn), fetch)
    if snapshot:
        evidence, digest = snapshot
        return {"url": url, "sha256": digest, **evidence}
    return None


def _typical_at_bias(mpn, volts):
    curve = _bias_curve(mpn.upper())
    if curve:
        points = curve["points"]
        for (lo, y1), (hi, y2) in zip(points, points[1:]):
            if lo <= volts <= hi:
                change = y1 + (volts - lo) * (y2 - y1) / (hi - lo)
                nominal = curve["nominal_uf"]
                return nominal * (1 + change / 100), curve["url"], curve["sha256"], nominal
    return None


def _cap_esr(ratings):
    # Capture only an explicit ESR number in the proposed evidence; a typical
    # number above the limit does not prove suitability either. Absence or a
    # lower value is not a claim of worst-case stability.
    text = " ".join(ratings.casefold().split())
    matches = re.findall(r"\besr(?:\s+(?:max(?:imum)?|typ(?:ical)?))?\s*[:=~]?\s*(\d+(?:\.\d+)?)\s*(m)?\s*(?:ω|Ω|ohms?)",
                         text)
    return float(matches[0][0]) * (0.001 if matches[0][1] else 1) if len(matches) == 1 else None


def explicit_cap_conflicts(placements, nets, source_parts, checked, known_parts, net_names=(), evidence=None):
    from collections import defaultdict
    from .materials import properties

    bias_checks = {}
    connections = defaultdict(list)
    for net, endpoints in enumerate(nets):
        for ref, pin in endpoints:
            connections[ref, str(pin)].append(net)

    def role_nets(ref, part, names):
        numbers = [str(row["number"]) for row in symbol_pins(part) if re.sub(
            r"\d+$", "", re.sub(r"[^A-Z0-9]", "", str(row["name"]).upper())) in names]
        hits = [connections[ref, n] for n in numbers]
        return {rows[0] for rows in hits} if hits and all(len(rows) == 1 for rows in hits) else set()

    for ref, code in placements.items():
        proof = checked.get(code, {}).get("source_witness", {})
        cap_window = proof.get("output_capacitor_limits")
        floors = proof.get("capacitance_floors") or {}
        part = known_parts.get(code)
        if not (cap_window or floors) or not part:
            continue
        ground = role_nets(ref, part, {"GND", "GROUND", "VSS"})
        output = role_nets(ref, part, {"OUT", "VOUT", "OUTPUT"})
        def direct_caps(rail):
            result = []
            for other_ref, other_code in placements.items():
                other = known_parts.get(other_code)
                if not other or properties(other.symbol).get("Reference") != "C":
                    continue
                pins = {str(p["number"]) for p in symbol_pins(other) if p["style"] <= 1}
                hits = [connections[other_ref, pin] for pin in pins]
                if len(hits) == 2 and all(len(h) == 1 for h in hits) and {h[0] for h in hits} == rail | ground:
                    result.append((other_ref, other_code))
            return result

        for direction in ("input", "output"):
            rail = output if direction == "output" else role_nets(ref, part, {"IN", "VIN", "INPUT"})
            floor = floors.get(direction)
            row = None
            if floor:
                row = {
                    "ref": ref, "lcsc_part": code, "mpn": part.mpn, "direction": direction,
                    "limit": floor, "limit_source": proof.get("source_pdf"),
                    "limit_sha256": proof.get("pdf_sha256"), "status": "insufficient",
                    "capacitors": [],
                }
                if evidence is not None:
                    evidence.append(row)
            if len(ground) != 1 or len(rail) != 1 or rail == ground:
                if row is not None:
                    row["reason"] = "无法唯一确认稳压器电源脚与地的实际端点"
                continue
            capacitors = direct_caps(rail)
            if row is not None:
                index = next(iter(rail))
                name = net_names[index] if index < len(net_names) else ""
                volts = _rail_volts(name)
                row.update(net=name, volts=volts)
                if not capacitors:
                    row.update(status="conflict", reason="没有本页直接跨接稳压器电源与地的稳定电容")
                    yield f"{ref} {code} 无本页直接跨接的 {direction} 稳定电容（原厂 PDF 第 {floor['pdf_page']} 页）。"
                else:
                    for cap, cap_code in capacitors:
                        mpn = known_parts[cap_code].mpn
                        entry = {"ref": cap, "lcsc_part": cap_code, "mpn": mpn}
                        row["capacitors"].append(entry)
                        if volts is None:
                            continue
                        key = (mpn, volts)
                        if key not in bias_checks:
                            bias_checks[key] = _typical_at_bias(*key)
                        if witness := bias_checks[key]:
                            value, url, digest, nominal = witness
                            entry.update(typical_uf=value, source_url=url, source_sha256=digest, nominal_uf=nominal)
                    if volts is None:
                        row["reason"] = "未能从实际网络解析唯一数值电压"
                    elif missing := [entry["ref"] for entry in row["capacitors"] if "typical_uf" not in entry]:
                        row["reason"] = "缺少对应实际偏置的精确料号原厂曲线或原厂标称值：" + "、".join(missing)
                    else:
                        total = sum(entry["typical_uf"] for entry in row["capacitors"])
                        row.update(typical_total_uf=total, status="typical_only",
                                   reason="仅典型值未见冲突，不证明全角落稳定性")
                        if total < floor["minimum_uf"]:
                            row.update(status="conflict", reason="典型合计低于原厂稳定下限")
                            detail = "、".join(
                                f"{entry['ref']} {entry['lcsc_part']} {entry['typical_uf']:.3f} µF "
                                f"({entry['source_url']}, SHA256 {entry['source_sha256'][:12]})"
                                for entry in row["capacitors"])
                            yield (f"{ref} {code} 的 {direction} 电容在 {volts:g} V 典型合计 {total:.3f} µF，"
                                   f"低于原厂第 {floor['pdf_page']} 页 {floor['minimum_uf']:g} µF 稳定要求：{detail}。"
                                   "请按偏置、容差、温度和实际负载核对，不要只改标称值。")
            if direction != "output" or not cap_window or len(capacitors) != 1:
                continue
            cap, cap_code = capacitors[0]
            observed = _cap_esr(source_parts.get(cap_code, {}).get("ratings", ""))
            upper = cap_window["max_esr_ohm"]
            if observed is not None and observed > upper:
                yield f"{ref} {code} 的直接输出电容 {cap} {cap_code} 标注 ESR {observed:g} Ω，不能保证不超过原厂 {upper:g} Ω 上限（PDF 第 {cap_window['pdf_page']} 页）。须验证安全窗口内的支持器件，不要只增加电容量或改文字。"


def exported_cap_conflicts(xml, owners, scopes, source_parts, materials, evidence=None):
    entries = xml.findall("./nets/net")
    nets = [[(node.get("ref", ""), node.get("pin", "")) for node in entry.findall("node")
             if "no_connect" not in node.get("pintype", "").split("+")]
            for entry in entries]
    for page, checked in scopes.items():
        physical = {node.get("ref"): node.findtext("./fields/field[@name='LCSC Part']")
                    for node in xml.findall("./components/comp") if owners.get(node.get("ref")) == page}
        rows = []
        yield from explicit_cap_conflicts(physical, nets, source_parts, checked, materials.parts,
                                          [entry.get("name", "") for entry in entries], rows)
        if evidence is not None:
            evidence.extend({"sheet": page, **row} for row in rows)


def blocking_cap_evidence(rows):
    """Missing evidence is a release blocker for an explicit effective limit."""
    return [f"{row['ref']} {row['direction']}：{row['reason']}" for row in rows
            if row["status"] == "insufficient" and row["limit"]["explicit_effective"]]
