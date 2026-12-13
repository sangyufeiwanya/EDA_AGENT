"""Source-stage operating-envelope evidence for explicitly requested LDO rails.

The conservative inlet is a zero external load. The source witness is a
bounded PDF extraction, not a certificate of circuit accuracy, sufficient
headroom across all corners, or permission to add a load resistor.
"""
import re
from hashlib import sha256
from io import BytesIO
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field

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
                    "pdf_page": number, "excerpt": excerpt, "method": method}
        if original_publisher(texts, part.datasheet_url):
            direct = _download(part.datasheet_url)
            new_pages = _pages(direct)
            new_texts = [page.extract_text() or "" for page in new_pages]
            order = re.compile(r"(?<![a-z0-9-])" + re.escape(part.mpn) + r"(?![a-z0-9-])", re.I)
            if any(order.search(page) for page in new_texts) and (match := _extract(new_pages, new_texts)):
                number, excerpt, method = match
                return {"source_pdf": part.datasheet_url, "pdf_sha256": sha256(direct).hexdigest(),
                        "pdf_page": number, "excerpt": excerpt, "method": method,
                        "sku_linked_pdf": linked, "sku_linked_sha256": sha256(data).hexdigest()}
    except (OSError, ValueError, PdfReadError, DependencyError, NotImplementedError) as error:
        raise DesignError(f"同料号原厂 PDF 无法读取：{type(error).__name__}") from error
    raise NoAffirmativeEvidence("同料号原厂 PDF 未找到可复核的连续零负载肯定条款或推荐范围")
