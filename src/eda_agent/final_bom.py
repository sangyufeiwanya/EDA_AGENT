"""Compare an ungrouped KiCad BOM with the accepted native physical instances."""
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
from re import fullmatch
from tempfile import TemporaryDirectory
from unicodedata import normalize

from .board import load_netlist_xml
from .spec import DesignError

FIELDS = ("Reference","Value","Footprint","MPN","LCSC Part","DNP")
NAME = "reports/verified-schematic-bom.csv"
AUDIT = "reports/verified-schematic-bom.json"


def _display(value):
    return " ".join(normalize("NFC", value or "").split())


def _key(values):
    return (_display(values[0]), _display(values[1]), values[2].strip(), values[3].strip(),
            values[4].strip(), values[5])


def native_rows(xml):
    rows={}
    for comp in xml.findall("./components/comp"):
        ref=comp.get("ref")
        if not ref or ref.startswith("#") or comp.find("./property[@name='exclude_from_bom']") is not None:
            continue
        key=_key((ref, comp.findtext("value") or "", comp.findtext("footprint") or "",
                  comp.findtext("./fields/field[@name='MPN']") or "",
                  comp.findtext("./fields/field[@name='LCSC Part']") or "",
                  comp.find("./property[@name='dnp']") is not None))
        if ref in rows:
            raise DesignError(f"KiCad 原生物料位号重复：{ref}")
        if not key[2] or not key[3] or not fullmatch(r"C[1-9][0-9]*",key[4]):
            raise DesignError(f"物料 {ref} 缺少已核验的封装、完整订货码或立创料号")
        rows[ref]=key
    if not rows:
        raise DesignError("没有可核验的原生物料")
    return rows


def compare(csv_file, xml):
    baseline=native_rows(xml)
    exported={}
    with Path(csv_file).open(encoding="utf-8-sig",newline="") as stream:
        reader=csv.DictReader(stream)
        if tuple(reader.fieldnames or ())!=FIELDS:
            raise DesignError("导出的可采购 BOM 缺少完整字段")
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise DesignError("BOM 字段数量不一致")
            ref=row["Reference"].strip()
            dnp=row["DNP"].strip().upper()
            if ref in exported or not fullmatch(r"[A-Za-z][A-Za-z0-9_]*[1-9][0-9]*",ref) or dnp not in {"","DNP"}:
                raise DesignError(f"BOM 不是可核验的单实例物料行：{ref}")
            exported[ref]=_key(tuple(row[k] for k in FIELDS[:-1])+(bool(dnp),))
    diff=[]
    for ref in sorted(baseline.keys()|exported.keys()):
        a,b=baseline.get(ref),exported.get(ref)
        if a!=b:
            if a and b:
                diff.append(ref+" "+"/".join(k for k,x,y in zip(FIELDS,a,b,strict=True) if x!=y))
            else:
                diff.append(ref+(" 缺失" if a else " 多余"))
    if diff:
        raise DesignError("导出的 BOM 与该版原生网表不符："+ "、".join(diff[:12]))
    return {"instances":len(baseline),"dnp":sum(row[-1] for row in baseline.values()),
            "distinct_parts":len({row[4] for row in baseline.values() if not row[-1]})}


def export(tool, schematic, netlist):
    """Read back KiCad's own export before publishing a procurement artifact."""
    output=tool.output
    fields=",".join(FIELDS)
    with TemporaryDirectory(prefix=".bom-",dir=output) as stage:
        path=Path(stage)/"confirmed.csv"
        tool.run("verified-bom",["sch","export","bom","--output",str(path),
                 "--fields",fields,"--labels",fields,"--group-by","","--ref-range-delimiter","","--keep-tabs",
                 "--keep-line-breaks",str(schematic)])
        proof=compare(path,load_netlist_xml(netlist))
        proof.update(native_netlist_sha256=sha256(netlist.read_bytes()).hexdigest(),
                     bom_sha256=sha256(path.read_bytes()).hexdigest())
        dest=output/NAME
        audit=output/AUDIT
        payload=Path(stage)/"proof.json"
        payload.write_text(json.dumps(proof,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        path.replace(dest)
        payload.replace(audit)
    return {"verified_bom": NAME,"verified_bom_audit":AUDIT}
