"""Deterministic nominal resistance for explicitly reviewed Uni-Royal ordering series."""
from decimal import Decimal
import re


SOURCE = "https://datasheet.lcsc.com/lcsc/2206010130_UNI-ROYAL-Uniroyal-Elec-0603WAF1000T5E_C22775.pdf#page=2"
REPORT = "reports/resistor-order-values.json"


def nominal_mpn(mpn):
    # Only this exact manufacturer series and supported code variants. Never
    # guess for arbitrary four digits appearing in semiconductor suffixes.
    m = re.fullmatch(r"0603WAF(?:(\d{4})|(100)J)T5E", mpn.upper())
    if not m:
        return None
    digits = m[1] or m[2]
    return Decimal(digits[:-1]) * (Decimal(10) ** int(digits[-1]))


def nominal_label(value):
    s = str(value or "").strip().replace("Ω", "").replace("Ω", "")
    s = re.sub(r"\s*±\s*\d+(?:\.\d+)?%\s*$", "", s).strip()
    units = {"r": 1, "R": 1, "k": 1000, "K": 1000, "m": Decimal("0.001"), "M": 1000000}
    m = re.fullmatch(r"(\d+)([rRkKmM])(\d+)", s)
    if m:
        return Decimal(f"{m[1]}.{m[3]}") * units[m[2]]
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([rRkKmM]?)", s)
    return Decimal(m[1]) * units.get(m[2], 1) if m else None


def inspect(xml, parts, owners):
    rows={}
    for comp in xml.findall("./components/comp"):
        ref=comp.get("ref")
        code=comp.findtext("./fields/field[@name='LCSC Part']")
        part=parts.get(code)
        if (ref not in owners or not part or not ref.startswith("R")
                or comp.find("./property[@name='dnp']") is not None
                or comp.findtext("./fields/field[@name='MPN']")!=part.mpn
                or comp.findtext("footprint")!=part.footprint_id):
            continue
        marked=nominal_mpn(part.mpn)
        label=comp.findtext("value")
        shown=nominal_label(label)
        if marked is not None and shown is not None and marked!=shown:
            if ref in rows:
                raise ValueError(f"{ref} 实体位号不唯一")
            rows[ref]={"ref":ref,"sheet":owners[ref],"code":code,"mpn":part.mpn,
                       "drawn":label,"schematic_ohm":format(shown,"f"),
                       "order_ohm":format(marked,"f"),"source":SOURCE}
    return [rows[k] for k in sorted(rows)]


def applicable(materials):
    return bool(materials and any(nominal_mpn(p.mpn) is not None for p in materials.parts.values()))
