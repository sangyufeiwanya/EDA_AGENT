"""Prove and add a missing capacitor without changing any previously approved circuit."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from . import decoupling, erc_reconcile, sexp, schematic_replay
from .board import load_netlist_xml
from .kicad import KiCad
from .reviewed_led_repair import _pin_networks
from .schematic import blank_schematic, parse_schematic
from .schematic_blocks import BlockPlan, BlockReply, accepted_drawing, drawing_digest, drawing_report
from .schematic_drawing import CompactDrawing, Net, Placement, render_drawing
from .spec import DesignError


def _allocate(refs):
    return f"C{1 + max((int(ref[1:]) for ref in refs if re.fullmatch('C[1-9][0-9]*', ref)), default=0)}"


def _part_index(xml):
    """All physical rows (including flags), independent of ordering in XML."""
    result = {}
    for component in xml.findall("./components/comp"):
        ref = component.get("ref")
        if not ref or ref in result:
            raise DesignError("原生器件位号不唯一")
        result[ref] = (
            tuple(component.findtext(tag) for tag in ("value", "footprint", "datasheet")),
            tuple(sorted((n.get("name"), n.text or "") for n in component.findall("./fields/field"))),
            tuple(sorted((n.get("name"), n.get("value", "")) for n in component.findall("property"))),
            tuple(sorted((component.find("sheetpath").attrib if component.find("sheetpath") is not None else {}).items())),
        )
    return result


def verify_delta(before, after, ref, supply, ground, code, mpn):
    old, new = _pin_networks(before), _pin_networks(after)
    expected = {(ref, "1"): (supply, False), (ref, "2"): (ground, False)}
    if (set(new) - set(old) != set(expected) or
            any(new.get(pin) != net for pin, net in (old | expected).items())):
        raise DesignError("原生网表除新增两脚外有变化，不替换原图：" + repr((set(new)-set(old), [(k,v,new.get(k)) for k,v in (old|expected).items() if new.get(k)!=v][:8])))
    orig, candidate = _part_index(before), _part_index(after)
    if candidate.keys() - orig.keys() != {ref} or any(candidate.get(k) != v for k, v in orig.items()):
        raise DesignError("原有采购身份或实物标志改变，不替换原图")
    fields = dict(candidate[ref][1])
    flags = dict(candidate[ref][2])
    if (fields.get("LCSC Part") != code or fields.get("MPN") != mpn or
            {"dnp", "exclude_from_board", "exclude_from_bom"} & flags.keys()):
        raise DesignError("新增去耦的实物身份不匹配")
    return len(old)


def _owner(path, rows, plan, snapshot):
    blocks = [b for b in plan.blocks if path.as_posix() in rows.get(b.id, {}).get("sheets", ())]
    pages = [p for p in snapshot.pages if p.file == path]
    if len(blocks) != 1 or len(pages) != 1 or blocks[0].copies != 1:
        raise DesignError("自动补料只适用于唯一绑定的单实例图页")
    return blocks[0], pages[0]


def eligible(state, audit):
    gaps = [g for g in audit["groups"] if len(g["verified_capacitors"]) < g["required"]]
    return (state.get("block_plan") and not state.get("block_queue") and not state["inputs"].layout_only
            and state["inputs"].schematic is None and len(gaps) == len(audit["errors"]) == 1
            and gaps[0]["file"] == audit["errors"][0]["file"]
            and gaps[0]["required"] - len(gaps[0]["verified_capacitors"]) == 1
            and gaps[0]["verified_capacitors"] and gaps[0])


def complete(state, native_path, erc_report, target):
    project, source, material, tool = (state[k] for k in ("schematic_project", "snapshot", "materials", "kicad"))
    out = project.output
    path = Path(target["file"])
    records = deepcopy(state["block_records"])
    block, page = _owner(path, records, BlockPlan.model_validate(state["block_plan"]), source)
    record = records[block.id]
    if any(record.get(flag) for flag in ("design_revision", "rail_revision", "instance_strap_moves",
                                        "decoupling_addition", "pending_design_findings")):
        raise DesignError("目标页已有人工封存或去耦补料回执，不能自动再改")
    original = source.files[path]
    digest = lambda s: sha256(s.encode()).hexdigest()
    drawing = accepted_drawing(out, block, record)
    if not drawing or record["sheet_digests"].get(path.as_posix()) != digest(original.source):
        raise DesignError("原图与已验收绘图回执不匹配")
    before = load_netlist_xml(native_path)
    owner_map = decoupling.component_owners(source, project.name)
    if target not in decoupling.inventory(before, owner_map).get("groups", []):
        raise DesignError("去耦缺项报告与当前原生网表不匹配")
    idx = _part_index(before)
    # Reuse the exact verified identity used by capacitors already on this pair.
    approved = {tuple(dict(idx[r][1]).get(k) for k in ("LCSC Part", "MPN"))
                for r in target["verified_capacitors"]}
    if len(approved) != 1 or not approved <= decoupling.CERAMIC_100NF:
        raise DesignError("没有唯一可复用的已核实 100nF 陶瓷器件")
    code, mpn = next(iter(approved))
    known = material.parts.get(code)
    if not known or (known.code, known.mpn) != (code, mpn):
        raise DesignError("现有项目库中无精确匹配的已确认去耦器件")
    nets = {n.name: n for n in drawing.nets if n.shared}
    actual = (target["supply"], target["ground"])
    if len(set(actual)) != 2 or any(name not in nets for name in actual):
        raise DesignError("实体电源、地不是唯一可证明的既有全局网络")
    refs = record["references"][path.as_posix()]
    local, physical = _allocate(refs.keys()), _allocate(idx.keys())
    refs[local] = physical
    expected = erc_reconcile._fingerprints(erc_reconcile._issues(source, out / erc_report))
    old_tree = sexp.parse(original.source)
    cap_value = "100nF"
    # Search bounded empty locations; native netlist and ERC, not geometry heuristics, decide.
    occupied = {tuple(sexp.child(s, "at")[1:3]) for s in sexp.children(old_tree, "symbol")}
    choices = [(x, y) for y in (165, 149, 134, 117, 100, 83, 63, 45, 29)
               for x in (236, 218, 200, 182, 164, 144, 124, 105, 85, 65, 45)
               if all(abs(x-float(a)) >= 17 or abs(y-float(b)) >= 13 for a,b in occupied)]
    last = "没有空余位置"
    baseline_sha = sha256(native_path.read_bytes()).hexdigest()
    with TemporaryDirectory(prefix=".cap-", dir=out) as temp:
        stage = replace(project, output=Path(temp))
        kicad = KiCad(tool.executable, stage.output, tool.library_root)
        for file, sheet in source.files.items():
            stage.write_schematic(file, sheet)
        config = project.primary.with_suffix(".kicad_pro")
        if (out / config).is_file():
            shutil.copyfile(out / config, stage.output / config)
        for x,y in choices[:18]:
            placed = Placement(ref=physical, part=code, value=cap_value, x=x, y=y, rotation=0)
            mini = CompactDrawing(placements=[placed], no_connects=[], nets=[
                Net(name=name, shared=True, pins=[(physical, str(i))])
                for i,name in enumerate(actual, 1)])
            base = sexp.parse(blank_schematic(project.name).source)
            sexp.set_child(base, "uuid", original.root_id)
            fragment = sexp.parse(material.embed(render_drawing(parse_schematic(sexp.dumps(base)), project.name, mini,
                material, instance=page.instance_path, reference_labels={physical:local})).source)
            tree = deepcopy(old_tree)
            definitions = sexp.child(tree,"lib_symbols")
            existing = {s[1] for s in sexp.children(definitions,"symbol")}
            for definition in sexp.children(sexp.child(fragment,"lib_symbols"),"symbol"):
                if definition[1] not in existing:
                    definitions.append(definition)
            for kind in ("wire", "global_label", "symbol"):
                tree.extend(sexp.children(fragment, kind))
            sheet = parse_schematic(sexp.dumps(tree))
            stage.write_schematic(path, sheet)
            try:
                candidate = stage.snapshot()
                if candidate.pages != source.pages:
                    raise DesignError("图页实例变化")
                net = kicad.export_netlist(stage.output / project.primary, name="after-decoupling")
                native = load_netlist_xml(net)
                count = verify_delta(before, native, physical, *actual, code, mpn)
                after = decoupling.inventory(native, owner_map | {physical:path.as_posix()})
                if after["errors"]:
                    raise DesignError("去耦缺项仍存在")
                erc_reconcile._tables(material.library, candidate, stage.output)
                erc = kicad.check("erc",stage.output / project.primary)
                actual_issues = erc_reconcile._fingerprints(erc_reconcile._issues(candidate,stage.output / erc.report))
                if not erc.passed or expected != actual_issues:
                    raise DesignError(f"候选 ERC 未通过或诊断变化（错误 {erc.errors}，"
                                      f"新增 {sum((actual_issues-expected).values())}，"
                                      f"减少 {sum((expected-actual_issues).values())}）")
                break
            except DesignError as error:
                last = str(error)
        else:
            raise DesignError("未能证明自动补料：" + last)
        changed = drawing.model_copy(deep=True)
        changed.placements.append(placed.model_copy(update={"ref":local}))
        for i,name in enumerate(actual,1):
            next(n for n in changed.nets if n.shared and n.name == name).pins.append((local,str(i)))
        seq = max(record.get("drawing_attempt",0), record.get("drawing_response",0)) + 1
        record.update(drawing_attempt=seq, drawing_response=seq, canonical_drawing_response=seq,
                      drawing_digest=drawing_digest(changed))
        record["sheet_digests"][path.as_posix()] = digest(sheet.source)
        receipt = drawing_report(out,block,record)
        audit = out/"reports"/f"decoupling-addition-{physical.lower()}.json"
        proof = {"file":path.as_posix(),"original_netlist_sha256":baseline_sha,
                 "candidate_netlist_sha256":sha256(net.read_bytes()).hexdigest(),
                 "original_sheet_sha256":digest(original.source),"candidate_sheet_sha256":digest(sheet.source),
                 "original_endpoints_unchanged":count,"new_ref":physical,"code":code,"mpn":mpn,
                 "pin_networks":dict(zip(("1","2"),actual,strict=True)),
                 "prior_and_after_erc_identical":True,"from":target,"after":after["groups"],
                 "scope":"仅证明原理图，不代表 PCB 去耦距离或样机实测。"}
        if sha256(native_path.read_bytes()).hexdigest() != baseline_sha:
            raise DesignError("原生基线在校验途中改变")
        created = []
        try:
            with receipt.open("x",encoding="utf-8") as file:
                created.append(receipt)
                file.write(BlockReply(summary="仅补齐已核实的供电去耦缺项",
                                      missing_materials=[],drawing=changed).model_dump_json(indent=2))
            with audit.open("x",encoding="utf-8") as file:
                created.append(audit)
                json.dump(proof,file,ensure_ascii=False,indent=2)
            # Stage all real sheets. Only the one additive change is eligible for publication.
            for other, item in source.files.items():
                if other != path and (out / other).read_text(encoding="utf-8-sig") != item.source:
                    raise DesignError("其他工作图页在校验途中改变")
            schematic_replay._publish(project, stage, source, [path])
        except BaseException:
            for item in reversed(created):
                item.unlink(missing_ok=True)
            raise
    record["decoupling_addition"] = audit.relative_to(out).as_posix()
    return project.snapshot(), records, record["decoupling_addition"]
