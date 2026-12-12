"""Separate drawing-specific assignments from intrinsic evidence without rewriting the catalogue."""

from .spec import DesignError


# Reviewed legacy application examples. Match the exact ordering code AND source;
# never truncate unknown prose at punctuation, which could hide a part limit.
_EXAMPLES = {
    ("C14663", "CC0603KRX7R9BB104"): (
        "23ccee80ee542e7cf156a772bb589942",
        "; 50V rating sufficient because SMBJ26A clamps VIN_24V to 42.1V max",
        "Pad 1 to VIN_24V rail, Pad 2 to GND; local high-frequency bypass at the protection chain output",
        ""),
    ("C395868", "DB128L-5.08-2P-GN-S"): (
        "774f77501d8e260538e3ee59c3ecee93",
        "; CAN bus signal levels are far below these limits",
        "Three instances of the same verified terminal block. J1: pin1 = CAN1_H, pin2 = CAN1_L (bus 1 field wiring). "
        "J2: pin1 = CAN2_H, pin2 = CAN2_L (bus 2 field wiring). J3: pin1 = GND, pin2 = GND "
        "(common reference exit for both buses, physical GND endpoint of this copy).",
        ", 3 instances in this block"),
}


def _intrinsic(entry, part):
    code = entry["lcsc_part"]
    profile = _EXAMPLES.get((code, entry["mpn"]))
    if not profile or (part["mpn"] != entry["mpn"] or entry.get("datasheet_url") !=
                       f"https://datasheet.lcsc.com/datasheet/pdf/{profile[0]}.pdf?productCode={code}"):
        return entry
    _, rating_example, assignment, count = profile
    pins = part["pins"]
    if len(pins) != 2 or {p["number"] for p in pins} != {"1", "2"} or any(p["type"] != "passive" for p in pins):
        raise DesignError(f"{code} 与已核对的双端无源引脚不符")
    result = dict(entry)
    if entry["pin_mapping"] == assignment:
        result["pin_mapping"] = "Imported passive terminals (number/name): " + ", ".join(
            f"{p['number']}/{p['name']}" for p in pins)
    result["ratings"] = entry["ratings"].removesuffix(rating_example)
    result["package_and_pads"] = entry["package_and_pads"].removesuffix(count)
    return result


def scope_drawn_parts(context, key, drawing, *, references=None, originals=None):
    """Use only this accepted drawing. References are local to its enclosing block or instantiated page."""
    devices = {p.ref: p.part for p in drawing.placements}
    refs = references if references is not None else {ref: ref for ref in devices}
    if set(refs) != set(devices) or len(set(refs.values())) != len(devices):
        raise DesignError("项目用途位号与当前页实体不对应")
    local = {}
    for code, entry in context[key].items():
        names = [ref for ref, part in devices.items() if part == code]
        if not names or entry["lcsc_part"] != code:
            raise DesignError(f"{code} 没有对应的本页实体或物料证据")
        row = _intrinsic(entry, context["library_pins"][code])
        if originals and code in originals and row is not entry:
            # Connector usage evidence can supply the actual imported footprint.
            # Keep its original physical dimensions as well, excluding only the old quantity.
            original = _intrinsic(originals[code], context["library_pins"][code])
            if original["package_and_pads"] != row["package_and_pads"]:
                row["package_and_pads"] += "; " + original["package_and_pads"]
        local[code] = {**row, "refs": names}
    usage = {ref: {"lcsc_part": code, "physical_ref": refs[ref], "pins": {}, "no_connects": []}
             for ref, code in devices.items()}
    for net in drawing.nets:
        for ref, pin in net.pins:
            if pin in usage[ref]["pins"]:
                raise DesignError(f"{ref}.{pin} 接入多个网络")
            usage[ref]["pins"][pin] = net.name
    for ref, pin in drawing.no_connects:
        if pin in usage[ref]["pins"]:
            raise DesignError(f"{ref}.{pin} 同时接线并标记未连接")
        usage[ref]["no_connects"].append(pin)
    for ref, old in context.get("project_usage", {}).items():
        if ref not in usage or any(old[k] != usage[ref][k] for k in ("pins", "lcsc_part")):
            raise DesignError(f"{ref} 现有接线证据与本页图纸不符")
    context.update({key: local, "project_usage": usage})
