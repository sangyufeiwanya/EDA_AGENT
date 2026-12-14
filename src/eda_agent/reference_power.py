"""Check a reviewed reference power topology against physical native net identities."""
from collections import defaultdict
from dataclasses import dataclass
from re import fullmatch


@dataclass(frozen=True)
class Inverter:
    mpn: str
    package: str
    source: str
    roles: dict[str, str]


INVERTERS = {
    "C54792": Inverter("TPS63700DRCR", r"VSON-10(?:[_-].*)?",
        "https://www.ti.com/lit/ds/symlink/tps63700.pdf#page=9",
        {"IN": "5", "SW": "6", "OUT": "8", "PS_GND": "7", "GND": "2", "PAD": "11",
         "VIN": "3", "EN": "4", "FB": "9", "VREF": "10", "COMP": "1"}),
}
# NH A/1 p1 polarity-band figure; exact project CAD band matches physical pad 1.
DIODES = {
    ("C7428237", "SS36(SMA)"): (r"DO-214AC(?:[_-].*)?", "1", "2",
        "https://datasheet.lcsc.com/datasheet/pdf/6bc5ac69c89c7ca9c9db37afd73f537d.pdf?productCode=C7428237#page=1")
}
REPORT = "reports/reference-power-topology.json"


def applicable(materials):
    return bool(materials and INVERTERS.keys() & materials.parts.keys())


def inspect(xml, materials, owners):
    components, nodes, names, peers = defaultdict(list), defaultdict(list), {}, defaultdict(set)
    for row in xml.findall("./components/comp"):
        components[row.get("ref")].append(row)
    for group, net in enumerate(xml.findall("./nets/net")):
        names[group] = net.get("name")
        for node in net.findall("node"):
            if "no_connect" in node.get("pintype", "").split("+"):
                continue
            pair = node.get("ref"), node.get("pin")
            nodes[pair].append(group)
            peers[group].add(pair)

    def pin(ref, number):
        found = nodes[ref, number]
        return found[0] if len(found) == 1 else None

    def item(ref):
        rows = components[ref]
        if len(rows) != 1:
            return None, None
        row = rows[0]
        code = row.findtext("./fields/field[@name='LCSC Part']")
        part = materials.parts.get(code)
        if (not part or row.find("./property[@name='dnp']") is not None
                or row.findtext("./fields/field[@name='MPN']") != part.mpn
                or row.findtext("footprint") != part.footprint_id):
            return code, None
        return code, part

    result = []
    for ref in list(components):
        code, part = item(ref)
        profile = INVERTERS.get(code)
        if not profile:
            continue
        file = owners.get(ref)
        finding = {"ref": ref, "sheet": file, "mpn": profile.mpn, "source": profile.source,
                   "issues": [], "moves": []}
        result.append(finding)
        issues = finding["issues"]

        def issue(key, message):
            issues.append({"id": key, "reason": message})

        if (not file or not part or part.mpn != profile.mpn
                or not fullmatch(profile.package, part.footprint_id.split(":")[-1])):
            issue("unverified_identity", "导出料号、封装或图页与已审原厂拓扑条件不符")
            continue
        rails = {role: pin(ref, number) for role, number in profile.roles.items()}
        finding["physical_nets"] = {role: {"pin": profile.roles[role], "net": names.get(group)}
                                    for role, group in rails.items()}
        sw, gnd, out, supply = (rails[role] for role in ("SW", "PS_GND", "OUT", "IN"))
        if (None in (sw, gnd, out, supply) or len({sw, gnd, out, supply}) != 4
                or rails["GND"] != gnd or rails["PAD"] != gnd):
            issue("unverified_power_roles", "功率 IN、SW、OUT 或同一地参考无法从原生网表唯一定位")
            continue

        def move(endpoint, before, after):
            finding["moves"].append({"endpoint": list(endpoint), "from": names[before], "to": names[after]})

        partners = {r for r, _ in peers[sw] if r != ref and owners.get(r) == file}
        inductors = [r for r in partners if r.startswith("L")]
        diodes = [r for r in partners if r.startswith("D")]
        if len(inductors) != 1:
            issue("unverified_inductor", "不能在 SW 确认唯一同页电感")
        else:
            ind = inductors[0]
            _, imported = item(ind)
            attached = [p for p in ("1", "2") if pin(ind, p) == sw]
            remote = "2" if attached == ["1"] else "1"
            if not imported or len(attached) != 1 or pin(ind, remote) is None:
                issue("unverified_inductor", f"{ind} 未确认两个真实端点")
            elif (other := pin(ind, remote)) != gnd:
                issue("inductor_return", f"{ind}.{remote} 应接功率地，实接 {names[other]}")
                move((ind, remote), other, gnd)
        if len(diodes) != 1:
            issue("unverified_rectifier", "不能在 SW 确认唯一同页整流二极管")
        else:
            diode = diodes[0]
            dcode, dpart = item(diode)
            info = DIODES.get((dcode, dpart.mpn)) if dpart else None
            if not info or not fullmatch(info[0], dpart.footprint_id.split(":")[-1]):
                issue("unverified_rectifier", f"{diode} 的精确封装与阴阳极数字脚未核验")
            else:
                _, cathode, anode, source = info
                ck, ak = pin(diode, cathode), pin(diode, anode)
                finding["rectifier_evidence"] = {"ref": diode, "source": source,
                    "cathode_pin": cathode, "anode_pin": anode,
                    "cathode_net": names.get(ck), "anode_net": names.get(ak)}
                if ck != sw or ak != out:
                    issue("rectifier_direction", f"{diode}: K{cathode} 应接 SW，A{anode} 应接 OUT")
                    if ck == out and ak == sw:
                        move((diode, cathode), ck, sw)
                        move((diode, anode), ak, out)
    return result
