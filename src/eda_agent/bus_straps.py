"""Check deterministic strap addresses on the instance-expanded native KiCad netlist."""
from collections import defaultdict
from dataclasses import dataclass
from re import fullmatch


@dataclass(frozen=True)
class StrapProfile:
    # Physical pad numbers for an exact package, not inferred from CAD pin labels.
    footprint_pattern: str
    scl: str
    sda: str
    vdd: str
    gnd: str
    bits_lo_first: tuple[str, ...]
    base: int
    source: str


PROFILES = {
    "PCA9535PWR": StrapProfile(r"TSSOP-24(?:[_-].*)?", "22", "23", "24", "12", ("21", "2", "3"), 0x20,
                                "https://www.ti.com/lit/ds/symlink/pca9535.pdf#page=4"),
    "PCF8574DWR": StrapProfile(r"SOIC-16(?:[_-].*)?", "14", "15", "16", "8", ("1", "2", "3"), 0x20,
                               "https://www.ti.com/lit/ds/symlink/pcf8574.pdf#page=3"),
}


def profile_for_part(part):
    profile = PROFILES.get(part.mpn)
    if profile and fullmatch(profile.footprint_pattern, part.footprint_id.split(":")[-1]):
        return profile


def applicable(materials) -> bool:
    return any(profile_for_part(part) for part in materials.parts.values())


def inspect(xml, materials, owners: dict) -> dict:
    """Never equate label spelling with electrical identity or assume an unknown strap is low."""
    nodes, names = defaultdict(list), {}
    rows = xml.findall("./components/comp")
    seen = defaultdict(list)
    for row in rows:
        seen[row.get("ref")].append(row)
    for identity, net in enumerate(xml.findall("./nets/net")):
        names[identity] = net.get("name")
        for node in net.findall("./node"):
            if "no_connect" not in node.get("pintype", "").split("+"):
                nodes[(node.get("ref"), node.get("pin"))].append(identity)

    def pin(ref, p):
        matches = nodes[(ref, p)]
        return matches[0] if len(matches) == 1 else None

    evidence = []
    segments = defaultdict(list)
    for ref, found in seen.items():
        if not ref or len(found) != 1 or ref not in owners:
            continue
        row = found[0]
        if row.find("./property[@name='dnp']") is not None:
            continue
        code = row.findtext("./fields/field[@name='LCSC Part']")
        part = materials.parts.get(code)
        if not part or not (profile := profile_for_part(part)):
            continue
        # Stale BOM text/footprint names cannot be used to authorize a pin-level conclusion.
        if (row.findtext("./fields/field[@name='MPN']") != part.mpn
                or row.findtext("./footprint") != part.footprint_id):
            continue
        scl, sda, high, low = (pin(ref, p) for p in (profile.scl, profile.sda, profile.vdd, profile.gnd))
        straps = [pin(ref, p) for p in profile.bits_lo_first]
        item = {"ref": ref, "sheet": owners[ref], "mpn": part.mpn, "source": profile.source,
                "package": part.footprint_id, "scl": names.get(scl), "sda": names.get(sda),
                "bus_and_supply_physical_pins": {"SCL": profile.scl, "SDA": profile.sda,
                                                  "VDD": profile.vdd, "GND": profile.gnd},
                "strap_pins_low_first": list(profile.bits_lo_first),
                "strap_networks": [names.get(net) for net in straps]}
        evidence.append(item)
        if None in (scl, sda, high, low) or len({scl, sda, high, low}) != 4 or any(n not in (high, low) for n in straps):
            item["state"] = "unknown"
            continue
        bits = [int(n == high) for n in straps]
        logical = profile.base + sum(bit << index for index, bit in enumerate(bits))
        item.update(state="verified_direct_straps", straps=bits, address_7bit=f"0x{logical:02X}")
        segments[(scl, sda, logical)].append(item)
    collisions = [{"scl": names[scl], "sda": names[sda], "address_7bit": f"0x{addr:02X}",
                   "devices": pins}
                  for (scl, sda, addr), pins in segments.items() if len(pins) > 1]
    return {"devices": evidence, "collisions": collisions}
