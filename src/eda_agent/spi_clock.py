"""Evidence-limited check for two serial ADCs received by two SPI ports of one MCU.

We check a direct clock net only. A buffer, series component, GPIO sampling,
different package or unproven mode is not authority to edit either sheet.
"""

import json
import re
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from .board import load_netlist_xml
from .materials import pin_signature
from .schematic_blocks import BlockPlan, accepted_drawing
from .spec import DesignError


_MCU = ("C28730", "STM32F407VET6")
_ADCS = {"C575544": "ADS8588SIPMR", "C1543171": "ADS8588SIPM"}
# ST DS8626 Rev 12 Tables 8, 9. PI1/PI2 are NOT bonded on the LQFP100.
_SCK1, _SCK2 = {"30": "PA5", "89": "PB3"}, {"52": "PB13", "47": "PB10"}
_MISO = ({"31", "90"}, {"53", "17"})
_MOSI2 = {"54", "18"}
_SOURCES = ["https://www.st.com/resource/en/datasheet/stm32f407ve.pdf#page=54",
            "https://www.st.com/resource/en/reference_manual/rm0090-stm32f407-advanced-armbased-32bit-mcus-stmicroelectronics.pdf#page=887",
            "https://www.ti.com/lit/ds/symlink/ads8588s.pdf#page=37"]
_FIRMWARE = ("仅验证时钟端点。SPI1 为唯一时钟源，SPI2 的 SCK 必须为输入。SPI2 从机用 MISO 接收需验证"
             "单线双向接收模式（BIDIMODE=1、BIDIOE=0），常规双线从机接收用 MOSI。须另验 NSS 选通、"
             "与片选的帧同步及有效采样边沿；不得由两路 SPI 同时驱动时钟。")


def _verified(part, code, mpn, count):
    if not part or part.code != code or part.mpn.upper() != mpn:
        return False
    pins = Counter(p[-1] for p in pin_signature(part.symbol).elements())
    pads = Counter(p[1] for p in part.footprint_geometry.elements() if str(p[0]) == "pad" and p[1])
    return pins == pads == Counter(map(str, range(1, count + 1)))


def _declared(plan, scope, clock, data, spi2_pin="MISO"):
    # Explicit positive assignments to the actual two DOUT nets are necessary,
    # not sufficient. Do not treat an AF list or a software reader as a contract.
    agreement = "；".join([scope, plan.interface, *(d.decision for d in plan.decisions)])
    if re.search(r"bit[ -]?bang|GPIO\s*(?:模拟|串行读|采样读)|(?:软件|模拟)\s*SPI"
                 r"|SPI2\s*(?:为|作|作为|配置为|=)?\s*(?:主机|主模式|master)", agreement, re.I):
        return False
    clauses = re.split(r"[。；;，,\n]", scope)
    if any(re.search(r"GPIO|软件|模拟|可选|不用|不使用|备选", row, re.I)
           and re.search(r"DOUT|M[IO]SO|MOSI|SPI[12]", row, re.I) for row in clauses):
        return False
    if not re.search(rf"(?<!\w){re.escape(clock)}(?!\w)", scope, re.ASCII):
        return False
    return all(re.search(rf"(?<!\w)SPI{i}[_ ]{role}\s*(?:收|接收|接|←|<-|:|：|receives?)\s*"
                         rf"{re.escape(name)}(?!\w)", scope, re.ASCII | re.I) for i, (name, role) in enumerate(zip(data, ("MISO", spi2_pin), strict=True), 1))


def _inspect(plan, records, materials, parts, groups, nc, *, exported=False):
    """Group identity, not equal labels, determines connectivity. NC requires explicit evidence."""
    mcus = [r for r, code in parts.items() if code == _MCU[0]]
    adcs = [r for r, code in parts.items() if code in _ADCS]
    if len(mcus) != 1 or len(adcs) != 2 or not _verified(materials.parts.get(_MCU[0]), *_MCU, 100):
        return {}
    mcu = mcus[0]
    owners = [(b, f, local) for b in plan.blocks if b.copies == 1
              for f, refs in records.get(b.id, {}).get("references", {}).items()
              for local, ref in refs.items() if ref == mcu]
    if len(owners) != 1:
        return {}
    block, file, local = owners[0]
    nets = {ep: key for key, ends in groups.items() for ep in ends}
    if len(nets) != sum(map(len, groups.values())) or set(nets) & nc:
        return {}
    for adc in adcs:
        code = parts[adc]
        if not _verified(materials.parts.get(code), code, _ADCS[code], 64):
            return {}
        if any((adc, p) not in nets for p in ("2", "6", "7", "12", "23", "24", "33")):
            return {}
        # Serial rather than parallel or byte mode: §8.4.1.4 and .12.
        if not (nets[adc, "6"] == nets[adc, "7"] == nets[adc, "23"] != nets[adc, "2"] == nets[adc, "33"]):
            return {}
    sck = nets[adcs[0], "12"]
    if nets[adcs[1], "12"] != sck or sck[1] not in block.shared:
        return {}
    source = [p for p in _SCK1 if nets.get((mcu, p)) == sck]
    receive = [p for p in _SCK2 if nets.get((mcu, p)) == sck]
    if len(source) != 1 or groups[sck] != ({(r, "12") for r in adcs} | {(mcu, p) for p in source + receive}):
        return {}  # Not a direct, dedicated bus (could include a clock buffer or series resistor).
    if any((mcu, p) not in nc and (mcu, p) not in nets for p in _SCK2):
        return {}  # Absence of evidence is not evidence of an NC pin.
    data = {}
    for adc in adcs:
        key = nets[adc, "24"]
        for i, candidates in enumerate((_MISO[0], _MISO[1] | _MOSI2), 1):
            for p in candidates:
                if groups[key] == {(adc, "24"), (mcu, p)} and key[1] in block.shared:
                    data[i] = {"adc": adc, "pin": p, "net": key[1]}
    if len(data) != 2:
        return {}
    data_nets = [data[i]["net"] for i in (1, 2)]
    spi2_pin = "MOSI" if data[2]["pin"] in _MOSI2 else "MISO"
    matched = _declared(plan, block.scope, sck[1], data_nets, spi2_pin)
    # A drafted former MISO assignment is not evidence for automatic edits. The
    # native audit may report the actual alternative, with plan drift explicit.
    if not matched and not (exported and spi2_pin == "MOSI" and _declared(plan, block.scope, sck[1], data_nets)):
        return {}
    available = [p for p in _SCK2 if (mcu, p) in nc]
    advisory = _FIRMWARE if spi2_pin == "MISO" else (
        "SPI1 为唯一时钟源；SPI2 为标准从机，SCK 与 MOSI 都是输入，MISO 不接 ADC2。"
        "须另验 NSS 选通、与片选的帧同步及有效采样边沿。"
        + (" 原计划 MISO 叙述已过时，以实际 MOSI 端点更新固件说明。" if not matched else ""))
    return dict(block=block.id, file=file, mcu=mcu, template_ref=local, clock=sck[1],
                source=source[0], receivers=receive, available=available, miso=data,
                spi2_input=spi2_pin, plan_matches_data_input=matched,
                advisory=advisory, sources=_SOURCES)


def _digest(drawing, ref, allowed):
    """Freeze every placement identity and unrelated net, including the existing SCK driver."""
    skip = {(ref, p) for p in allowed}
    graph = (sorted((p.ref, p.part, p.unit, p.value) for p in drawing.placements),
             sorted((n.name, n.shared, sorted(set(n.pins) - skip)) for n in drawing.nets),
             sorted(set(drawing.no_connects) - skip), sorted(drawing.power_flags))
    return sha256(json.dumps(graph).encode()).hexdigest()


def validate_guard(record, drawing):
    if not (guard := record.get("spi_clock_guard")):
        return
    ref, allowed = guard["ref"], guard["available"]
    clock = next((n for n in drawing.nets if n.shared and n.name == guard["clock"]), None)
    pins = {(ref, p) for p in allowed}
    if (not clock or len(pins.intersection(clock.pins)) != 1
            or pins - set(clock.pins) != pins.intersection(drawing.no_connects)
            or _digest(drawing, ref, allowed) != guard["digest"]):
        raise DesignError("仅允许将一个已确认未接的 SPI2_SCK 输入并入原共享时钟，保留其他所有器件、网络和 NC。")


def saved_contract(plan, records, drawings, materials):
    """Use only a complete set of accepted digest-matched physical pages."""
    if _MCU[0] not in materials.parts or not _ADCS.keys() & materials.parts.keys():
        return {}
    if len(drawings) != sum(b.copies for b in plan.blocks) or any(
            records.get(b.id, {}).get("status") != "saved" or len(records[b.id]["sheets"]) != b.copies
            or not set(records[b.id]["sheets"]) <= drawings.keys() for b in plan.blocks):
        return {}
    parts, groups, nc = {}, defaultdict(set), set()
    for file, page in drawings.items():
        for p in page["placements"]:
            parts[p["ref"]] = p["part"]
        for n in page["nets"]:
            groups["" if n["shared"] else file, n["name"]].update(map(tuple, n["pins"]))
        nc.update(map(tuple, page["no_connects"]))
    result = _inspect(plan, records, materials, parts, groups, nc)
    if not result or result["receivers"]:
        return {}
    key, ref, clock = result["block"], result["template_ref"], result["clock"]
    block = next(b for b in plan.blocks if b.id == key)
    row = records[key]
    drawing = accepted_drawing(materials.output, block, row)
    if drawing is None:
        return {}
    allowed = result["available"]
    if not allowed:
        return {"blocked": f"{result['mcu']} 的 PB10、PB13 都未接 {clock}，且均已占用，不能自动改接 SPI2_SCK。"}
    options = " 或 ".join(f"{ref}.{p} ({_SCK2[p]})" for p in allowed)
    message = (f"按原模板位号：两片 ADC 的时钟 {clock} 仅接 {ref}.{result['source']}，SPI2_{result['spi2_input']} 有数据却无同步时钟。"
               f"仅将 {options} 中的一只从 NC 移到已有 {clock}，作为 SPI2 从机时钟输入，优先第一项。"
               "保留 SPI1 唯一时钟驱动、其余 NC、CAN、NSS、片选、数据及所有无关端点，不新增器件或网络。"
               "ST DS8626 Rev 12 表 8、9；RM0090 §28.3.4。")
    guard = dict(ref=ref, available=allowed, clock=clock, digest=_digest(drawing, ref, allowed),
                 response=row.get("drawing_response") or row["drawing_attempt"], finding=message)
    return {"block": key, "guard": guard, "repair": (result["file"], message, False)}


def export_report(state: dict, netlist: Path):
    materials = state["materials"]
    if not applicable(materials):
        return {}
    xml = load_netlist_xml(netlist)
    parts = {c.get("ref"): c.findtext("./fields/field[@name='LCSC Part']") for c in xml.findall("./components/comp")}
    groups, nc = {}, set()
    for index, net in enumerate(xml.findall("./nets/net")):
        nodes = net.findall("node")
        endpoints = {(node.get("ref"), node.get("pin")) for node in nodes}
        if (len(nodes) == 1 and "no_connect" in nodes[0].get("pintype", "").split("+")
                and "/unconnected-(" in "/" + net.get("name", "")):
            nc.update(endpoints)
        else:
            groups[index, net.get("name")] = endpoints
    return _inspect(BlockPlan.model_validate(state["block_plan"]), state["block_records"], materials,
                    parts, groups, nc, exported=True)


def applicable(materials):
    return _MCU[0] in materials.parts and bool(_ADCS.keys() & materials.parts.keys())


def review_witness(state, netlist, task):
    """Expose current native link evidence, never treat a stale plan as hardware proof."""
    link = export_report(state, netlist)
    if not link or link["spi2_input"] != "MOSI" or len(link["receivers"]) != 1:
        return {}
    # A generated assumption may change; an explicit user's SPI constraint may not.
    if re.search(r"\bSPI[12]\b|\bM[IO]SO\b|\bMOSI\b|\bPB1[345]\b", task or "", re.I):
        return {}
    receiver, = link["receivers"]
    return {link["file"]: {"ref": link["mcu"], "clock_net": link["clock"],
            "clock_source": {"peripheral": "SPI1", "pin": link["source"], "direction": "output"},
            "clock_receiver": {"peripheral": "SPI2", "pin": receiver, "direction": "input"},
            "adc1_receive": {**link["miso"][1], "peripheral": "SPI1", "signal": "MISO"},
            "adc2_receive": {**link["miso"][2], "peripheral": "SPI2", "signal": "MOSI"},
            "historical_spi2_miso_assignment": not link["plan_matches_data_input"],
            "firmware_and_bench_note": link["advisory"], "sources": link["sources"]}}
