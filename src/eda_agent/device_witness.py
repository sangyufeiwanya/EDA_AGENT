"""Bind manufacturer operating modes and differential ratings to actual physical pins."""
from collections import defaultdict

from .board import load_netlist_xml
from .decoupling import component_owners


ADC_CODES = {"C575544": "ADS8588SIPMR", "C1543171": "ADS8588SIPM"}
BUCK_CODES = {"C5219334": "LMR38020FSDDAR"}
CAPS = {("C14663", "CC0603KRX7R9BB104"): (100, "X7R", 50)}
TI_ADC = "https://www.ti.com/lit/ds/symlink/ads8588s.pdf#page=43"
TI_BUCK = ["https://www.ti.com/lit/ds/symlink/lmr38020.pdf#page=4",
           "https://www.ti.com/lit/ds/symlink/lmr38020.pdf#page=15"]


def applicable(materials):
    return bool((ADC_CODES.keys() | BUCK_CODES.keys()) & materials.parts.keys())


def inspect(xml, owners):
    components, networks, nc = defaultdict(list), {}, set()
    for part in xml.findall("./components/comp"):
        ref = part.get("ref")
        if ref:
            components[ref].append(tuple(part.findtext(f"./fields/field[@name='{key}']")
                                          for key in ("LCSC Part", "MPN")))
    actual = {ref: rows[0] for ref, rows in components.items() if len(rows) == 1}
    by_pin = defaultdict(list)
    for k, net in enumerate(xml.findall("./nets/net")):
        name = net.get("name", "")
        wires = []
        for node in net.findall("node"):
            endpoint = (node.get("ref"), node.get("pin"))
            if "no_connect" in node.get("pintype", "").split("+"):
                nc.add(endpoint)
            else:
                wires.append(endpoint)
                by_pin[endpoint].append(k)
        networks[k] = name, set(wires)

    def key(ref, p):
        hits = by_pin[ref, p]
        return hits[0] if len(hits) == 1 and (ref, p) not in nc else None

    result = defaultdict(list)
    for ref, (code, mpn) in actual.items():
        if ref not in owners:
            continue
        if ADC_CODES.get(code) == mpn and code in ADC_CODES:
            mode, standby, byte, data, sck, cs = (key(ref, p) for p in ("6", "7", "33", "24", "12", "13"))
            inputs = [key(ref, str(p)) for p in range(49, 64, 2)]
            if (None in (mode, standby, byte, data, sck, cs, *inputs) or len(set(inputs)) != 8
                    or (ref, "25") not in nc or bool(by_pin[ref, "25"])
                    or networks[mode][0] != "+3V3" or mode != standby or networks[byte][0] != "GND"
                    or len({mode, byte, data, sck, cs, *inputs}) != 13):
                continue
            result[owners[ref]].append({"kind": "single_serial_lane", "device": ref, "mpn": mpn,
                "serial_mode_pin6": networks[mode][0], "byte_mode_pin33": networks[byte][0],
                "DOUTA_pin24": networks[data][0], "DOUTB_pin25": "NC",
                "SCLK_pin12": networks[sck][0], "CS_pin13": networks[cs][0],
                "analog_input_networks": [networks[i][0] for i in inputs],
                "channel_order": list(range(1, 9)), "bits_per_channel": 16, "SCLK_per_full_frame": 128,
                "source": TI_ADC, "evidence_scope": "TI SBAS642A §8.4.2.3.3 and Figure 69 and single-output recommendations; single-lane after-conversion read has a different cycle limit than dual-lane/during-conversion; verify firmware timing separately."})
        elif BUCK_CODES.get(code) == mpn and code in BUCK_CODES:
            boot, sw, vin = (key(ref, p) for p in ("7", "8", "3"))
            if None in (boot, sw, vin) or len({boot, sw, vin}) != 3:
                continue
            peers = networks[boot][1] - {(ref, "7")}
            if len(peers) != 1:
                continue
            cap, contact = next(iter(peers))
            if (owners.get(cap) != owners[ref] or not cap.startswith("C")
                    or (rating := CAPS.get(actual.get(cap))) is None or contact not in {"1", "2"}
                    or key(cap, "2" if contact == "1" else "1") != sw):
                continue
            result[owners[ref]].append({"kind": "differential_bootstrap", "device": ref, "mpn": mpn,
                "capacitor": cap, "capacitance_nf": rating[0], "dielectric": rating[1], "capacitor_rating_v": rating[2],
                "BOOT_pin7": networks[boot][0], "SW_pin8": networks[sw][0], "VIN_pin3": networks[vin][0],
                "recommended_min_cap_rating_v": 16, "abs_max_boot_to_sw_v": 5.5,
                "sources": TI_BUCK, "evidence_scope": "SNVSC40E §7.1 and §8.3.7: compare differential BOOT–SW, not VIN to ground. Neither fact qualifies a board surge."})
    return dict(result)


def export_report(state, netlist):
    if not applicable(state["materials"]):
        return {}
    return inspect(load_netlist_xml(netlist), component_owners(state["snapshot"], state["schematic_project"].name))
