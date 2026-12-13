"""Check the unambiguous form of a ground-referenced LED indicator.

The imported symbol and numbered pads are CAD evidence, not a manufacturer
pinout. This guard does not infer polarity for GPIO sinks, clamps, negative
rails, or general diode circuits, and never silently swaps an endpoint.
"""
import re
from collections import Counter, defaultdict
from hashlib import sha256
from types import SimpleNamespace

from . import load_envelope, reviewed_documents, sexp
from .materials import properties
from .schematic_drawing import symbol_pins
from .spec import DesignError


def _pins(part):
    pins = [p for p in symbol_pins(part) if p["style"] <= 1]
    numbers = [str(p["number"]) for p in pins]
    pads = Counter(str(row[1]) for row in part.footprint_geometry.elements()
                   if str(row[0]) == "pad" and row[1])
    if len(set(numbers)) != 2 or len(numbers) != 2 or pads != Counter(numbers):
        return {}
    return {str(p["number"]): str(p["name"]).strip().upper() for p in pins}


def _diode_role(name):
    if name in {"A", "ANODE", "+", "阳极"}:
        return "A"
    if name in {"K", "C", "CATHODE", "-", "阴极"}:
        return "K"
    return None


def is_led(part, evidence=None):
    """Use CAD pin roles plus component evidence; vendor designators are not a type system."""
    if part is None:
        return False
    if properties(part.symbol).get("Reference", "").upper() == "LED":
        return True
    pins = _pins(part)
    if len(pins) != 2 or {_diode_role(name) for name in pins.values()} != {"A", "K"}:
        return False
    if reviewed_documents.lookup(SimpleNamespace(lcsc_part=part.code, mpn=part.mpn), "indicator_pad_polarity"):
        return True
    if not evidence:
        return False
    if not isinstance(evidence, dict):
        evidence = evidence.model_dump()
    if evidence.get("mpn", "").casefold() != part.mpn.casefold() or evidence.get("lcsc_part") != part.code:
        return False
    descriptions = " ".join(evidence.get(field, "") for field in ("ratings", "package_and_pads"))
    return bool(re.search(r"\b(?:chip LED|light[- ]emitting diode|(?:red|blue|green|yellow|white|amber) LED)\b|发光二极管",
                          descriptions, re.I))


def _rail(name):
    name = name.rsplit("/", 1)[-1].upper()
    if name in {"GND", "0V"}:
        return -1
    # Require an explicit positive, numeric supply; not arbitrary VCC/VOUT or LED net names.
    if re.fullmatch(r"(?:\+|V|VDD_|VCC_)(?:[1-9][0-9]*V[0-9]|[1-9][0-9]*(?:\.[0-9]+)?V)(?:_[A-Z0-9]+)*", name):
        return 1
    return 0


def reversed_indicators(drawing, materials, witnessed=()):
    by_ref = defaultdict(list)
    for placed in drawing.placements:
        by_ref[placed.ref].append(placed)
    owners = defaultdict(list)
    for index, net in enumerate(drawing.nets):
        for endpoint in net.pins:
            owners[endpoint].append(index)
    no_connects = set(drawing.no_connects)

    def network(endpoint):
        hits = owners[endpoint]
        return hits[0] if len(hits) == 1 and endpoint not in no_connects else None

    def through_resistor(index, endpoint):
        path = drawing.nets[index]
        if path.shared or _rail(path.name) or len(path.pins) != 2:
            return 0
        peer = next((other for other in path.pins if other != endpoint), None)
        if not peer or network(peer) != index or len(by_ref[peer[0]]) != 1:
            return 0
        resistor = materials.parts.get(by_ref[peer[0]][0].part)
        if resistor is None or properties(resistor.symbol).get("Reference", "").upper() != "R":
            return 0
        pins = _pins(resistor)
        if len(pins) != 2 or peer[1] not in pins:
            return 0
        far = network((peer[0], next(p for p in pins if p != peer[1])))
        return _rail(drawing.nets[far].name) if far is not None else 0

    for ref, placed in by_ref.items():
        if len(placed) != 1:
            continue
        part = materials.parts.get(placed[0].part)
        if part is None or (part.code not in witnessed and not is_led(part)):
            continue
        pins = _pins(part)
        anode = [p for p, name in pins.items() if _diode_role(name) == "A"]
        cathode = [p for p, name in pins.items() if _diode_role(name) == "K"]
        if len(anode) != 1 or len(cathode) != 1:
            continue
        a, k = (ref, anode[0]), (ref, cathode[0])
        left, right = network(a), network(k)
        if left is None or right is None or left == right:
            continue
        lnet, rnet = drawing.nets[left], drawing.nets[right]
        if ((_rail(lnet.name), through_resistor(right, k)) == (-1, 1)
                or (through_resistor(left, a), _rail(rnet.name)) == (-1, 1)):
            yield ref, (f"{ref} {part.code} {part.mpn}：导入符号与封装的物理脚 {a[1]} (A) 接 {lnet.name}，"
                   f"脚 {k[1]} (K) 接 {rnet.name}；串联电阻路径使 A 在低侧、K 在正电源侧。"
                   "请先复核准确厂家型号的极性图与焊盘编号；若一致，只修正这两个端点以正向偏置，"
                   "不要改变共享接口、邻居或料号。若证据冲突，明确返回具体证据缺口，不得按通用脚序猜测。")


def validate(drawing, materials, witnessed=()):
    if issues := [message for _, message in reversed_indicators(drawing, materials, witnessed)]:
        raise DesignError("电源指示支路物理引脚不符：" + "；".join(issues))


def exported_issues(xml, materials, witnessed=()):
    # Use XML instance references and physical endpoints, never the agent's report prose.
    components = defaultdict(list)
    for comp in xml.findall("./components/comp"):
        ref = comp.get("ref")
        code = comp.findtext("./fields/field[@name='LCSC Part']")
        mpn = comp.findtext("./fields/field[@name='MPN']")
        if ref:
            components[ref].append((code, mpn))
    placements = []
    for ref, rows in components.items():
        if len(rows) != 1:
            continue
        code, mpn = rows[0]
        part = materials.parts.get(code)
        if part is not None and part.mpn == mpn:
            placements.append(SimpleNamespace(ref=ref, part=code))
    # Virtual symbols are not series components. Unknown physical peers are still
    # in the graph, so they prevent identifying ambiguous intermediate branches.
    nets, no_connects = [], []
    for net in xml.findall("./nets/net"):
        name = net.get("name", "")
        nodes = []
        for node in net.findall("node"):
            ref, pin = node.get("ref", ""), node.get("pin", "")
            if not ref or not pin or ref.startswith("#"):
                continue
            endpoint = ref, pin
            if "no_connect" in node.get("pintype", "").split("+"):
                no_connects.append(endpoint)
            else:
                nodes.append(endpoint)
        nets.append(SimpleNamespace(name=name, pins=nodes, shared=not name.startswith("/")))
    drawing = SimpleNamespace(placements=placements, nets=nets, no_connects=no_connects)
    return list(reversed_indicators(drawing, materials, witnessed))


PIN_NOTE = "Physical pads"


def requested(task):
    return bool(re.search(r"(?<![A-Za-z0-9])LED(?![A-Za-z0-9])|发光二极管", task or "", re.I) and re.search(
        r"(?:原理图|图面).{0,30}(?:极性|阳极|阴极)|"
        r"(?:极性|阳极|阴极).{0,30}(?:原理图|图面)|"
        r"(?:schematic|drawing).{0,55}(?:pad polarity|anode|cathode)|"
        r"(?:pad polarity|anode|cathode).{0,55}(?:schematic|drawing)",
        task or "", re.I))


def owns_indicator(block):
    if (role := getattr(block, "indicator_role", None)) is not None:
        return role == "local"
    return bool(re.search(r"(?<![A-Za-z0-9])LED(?![A-Za-z0-9])|发光二极管|电源指示灯",
                          f"{block.title} {block.scope}", re.I))


def numbered_roles(text):
    """Explicit co-located named pad assignments; not a package-position guess."""
    number = r"(?P<p>[1-9][0-9]{0,2})"
    role = r"(?P<r>anode|cathode|阳极|阴极)"
    variants = (
        rf"(?<![.\w])(?:pin|pad|terminal|引脚|焊盘)\s*{number}\s*[:=–—-]?\s*{role}\b",
        rf"\b{role}\s*(?:[:=–—-]\s*|\(\s*)(?:pin|pad|terminal|引脚|焊盘)\s*{number}\b",
        rf"(?im)^\s*{number}(?:[.):=]\s*|\s+){role}\s*$",
        rf"(?im)^\s*{role}\s+{number}\s*$",
    )
    hits = []
    for pattern in variants:
        for m in re.finditer(pattern, text, re.I):
            role_name = "A" if m["r"].casefold() in {"anode", "阳极"} else "K"
            hits.append((role_name, m["p"], m.start(), m.end()))
    pairs = {role: {p for r, p, _, _ in hits if r == role} for role in ("A", "K")}
    if not all(len(v) == 1 for v in pairs.values()):
        return None
    found = {role: next(iter(v)) for role, v in pairs.items()}
    if found["A"] == found["K"] or not any(abs(a[2]-k[2]) <= 220 for a in hits for k in hits
                                           if a[0] == "A" and k[0] == "K"):
        return None
    return found


def manufacturer_witness(part, resolver):
    from pypdf.errors import DependencyError, PdfReadError
    code = part.lcsc_part
    if figure := reviewed_documents.lookup(part, "indicator_pad_polarity"):
        try:
            return reviewed_documents.verify(figure)
        except (OSError, ValueError) as error:
            raise DesignError(f"已复核原厂图示暂时无法读取：{type(error).__name__}") from error
    linked = resolver(part.model_copy(update={"datasheet_url": f"https://www.lcsc.com/datasheet/{code}.pdf"}))
    if not re.fullmatch(r"https://datasheet\.lcsc\.com/datasheet/pdf/[a-f0-9]{32}\.pdf\?productCode="
                        + re.escape(code), linked):
        raise DesignError("无同料号原厂 PDF 链接，不能生成已核验焊盘标注")
    try:
        data = load_envelope._download(linked)
        pages = load_envelope._pages(data)
        extracted = [page.extract_text() or "" for page in pages]
        # Never use an unbound mirror or a PDF for a same-family order code.
        order = re.compile(r"(?<![a-z0-9/-])" + re.escape(part.mpn) + r"(?![a-z0-9/-])", re.I)
        sources = [(linked, data, pages, extracted)]
        if load_envelope.original_publisher(extracted, part.datasheet_url) and part.datasheet_url != linked:
            direct = load_envelope._download(part.datasheet_url)
            direct_pages = load_envelope._pages(direct)
            sources.append((part.datasheet_url, direct, direct_pages, [x.extract_text() or "" for x in direct_pages]))
        for source, content, document, texts in sources:
            if not any(order.search(text) for text in texts):
                continue
            matches = []
            for n, (page, text) in enumerate(zip(document, texts, strict=True), 1):
                for representation in (text, page.extract_text(extraction_mode="layout") or ""):
                    if roles := numbered_roles(representation):
                        matches.append((n, roles))
            if matches and all(roles == matches[0][1] for _, roles in matches):
                return {"lcsc_part": code, "mpn": part.mpn, "pdf": source, "sku_pdf": linked,
                        "sha256": sha256(content).hexdigest(), "page": matches[0][0], "roles": matches[0][1]}
    except (OSError, ValueError, PdfReadError, DependencyError, NotImplementedError) as error:
        raise DesignError(f"同料号极性 PDF 无法核读：{type(error).__name__}") from error
    raise load_envelope.NoAffirmativeEvidence("原厂文档未找到绑定准确型号的数字焊盘极性，不能从封装标记猜编号")


def text_for(part, witness):
    pins = _pins(part)
    roles = witness.get("roles", {})
    if (witness.get("lcsc_part") != part.code or witness.get("mpn") != part.mpn or
            set(roles) != {"A", "K"} or not all(isinstance(v, str) and v.isdigit() for v in roles.values()) or
            {roles.get("A"), roles.get("K")} != set(pins) or
            _diode_role(pins[roles["A"]]) != "A" or _diode_role(pins[roles["K"]]) != "K"):
        raise DesignError(f"{part.code} 原厂数字焊盘极性与当前符号、物理封装或型号不一致")
    return f"PAD A={roles['A']} K={roles['K']}"


def annotate(drawing, materials, verified, *, required):
    notes = {}
    if required:
        for placed in drawing.placements:
            part = materials.parts.get(placed.part)
            if placed.part in verified or is_led(part):
                if placed.part not in verified:
                    raise DesignError(f"{placed.ref} 缺少原厂数字焊盘极性，不能只在摘要填入极性")
                notes[placed.ref] = text_for(part, verified[placed.part])
        if not notes:
            raise DesignError("本功能块须放置已核验极性的 LED，并在原理图中显示物理焊盘")
    return drawing.model_copy(update={"verified_pin_notes": notes})


def check_visible(project, owners, native, materials, verified):
    expected = {}
    for comp in native.findall("./components/comp"):
        ref = comp.get("ref", "")
        code = comp.findtext("./fields/field[@name='LCSC Part']")
        part = materials.parts.get(code)
        if not part or (code not in verified and not is_led(part)):
            continue
        if code not in verified or comp.findtext("./fields/field[@name='MPN']") != part.mpn:
            raise DesignError(f"{ref} 最终网表缺少准确型号的极性证据")
        expected[ref] = text_for(part, verified[code])
    if not expected:
        raise DesignError("最终网表没有用户要求带焊盘极性标注的 LED")
    for sheet in {owners.get(ref) for ref in expected}:
        if not sheet:
            raise DesignError("无法定位 LED 实际图页")
        tree = sexp.read(project / sheet)
        seen = set()
        for symbol in sexp.children(tree, "symbol"):
            ref = properties(symbol).get("Reference", "")
            if ref not in expected:
                continue
            for prop in sexp.children(symbol, "property"):
                if (prop[1:3] == [PIN_NOTE, expected[ref]] and (fx := sexp.child(prop, "effects")) and
                        not any(str(item) == "hide" for item in fx[1:] if not isinstance(item, list)) and
                        not sexp.child(fx, "hide")):
                    seen.add(ref)
        if seen != {ref for ref in expected if owners.get(ref) == sheet}:
            raise DesignError("最终原理图缺少可见、与原厂核验一致的物理焊盘极性标注：" + str(sheet))


def review_witnesses(owners, native, materials, verified):
    """Pair the exact approved document with the current native pin/net evidence."""
    connections = defaultdict(list)
    for net in native.findall("./nets/net"):
        for pin in net.findall("node"):
            if not (pin.get("ref") or "").startswith("#"):
                connections[pin.get("ref"), pin.get("pin")].append(net.get("name"))
    sheets = defaultdict(list)
    for comp in native.findall("./components/comp"):
        ref = comp.get("ref")
        code = comp.findtext("./fields/field[@name='LCSC Part']")
        if ref not in owners or code not in verified or code not in materials.parts:
            continue
        part = materials.parts[code]
        if comp.findtext("./fields/field[@name='MPN']") != part.mpn:
            continue  # Never apply a witness to a changed order code.
        proof = verified[code]
        try:
            note = text_for(part, proof)
        except DesignError:
            continue  # Final verifier still refuses this inconsistency.
        sheet = owners[ref]
        sheets[sheet].append({"ref": ref, "lcsc_part": code, "mpn": part.mpn, "expected_visible_note": note,
                              "manufacturer_pin_roles": dict(proof["roles"]),
                              "native_pad_nets": {name: connections[ref, pin] for name, pin in proof["roles"].items()},
                              "manufacturer_source": {k: proof.get(k) for k in
                                  ("pdf", "page", "sha256", "method", "revision", "evidence")}})
    return dict(sheets)


def review_contradictions(checks, witnesses):
    """A contradictory factual statement is a review defect, not a wire-edit authorization."""
    names = r"anode|cathode|阳极|阴极|[ak]"
    number = r"[1-9][0-9]{0,2}"
    first = rf"(?:\b(?:pin|pad)|引脚|焊盘)\s*(?P<n1>{number})\s*(?:[:=：]|is|为|是)?\s*(?P<r1>{names})(?![a-z])"
    second = first.replace("n1", "n2").replace("r1", "r2")
    pair = re.compile(first + r"[^。;；\n]{0,36}?" + second, re.I)
    source = re.compile(r"厂家|厂商|原厂|手册|图示|manufacturer|datasheet", re.I)
    conflicts = {}
    for check in checks:
        if check.verdict not in {"error", "unresolved"}:
            continue
        for row in witnesses:
            if not any(tag and re.search(r"(?<![\w])"+re.escape(tag)+r"(?![\w])", check.finding, re.I)
                       for tag in (row["ref"], row["lcsc_part"], row["mpn"])):
                continue
            for m in pair.finditer(check.finding):
                surrounding = check.finding[max(0, m.start()-100):m.end()+45]
                if not source.search(surrounding):
                    continue
                labels = [("A" if m[f"r{i}"].casefold() in {"a","anode","阳极"} else "K", m[f"n{i}"])
                          for i in (1,2)]
                if len({role for role,_ in labels}) != 2:
                    continue
                declared = dict(labels)
                if declared != row["manufacturer_pin_roles"]:
                    conflicts.setdefault((row["ref"], row["lcsc_part"]), {"ref":row["ref"],
                        "lcsc_part":row["lcsc_part"], "mpn":row["mpn"],
                        "witness":row["manufacturer_pin_roles"], "reported":declared, "checks":[]})
                    item = conflicts[row["ref"], row["lcsc_part"]]
                    if check.check_id not in item["checks"]:
                        item["checks"].append(check.check_id)
    return list(conflicts.values())
