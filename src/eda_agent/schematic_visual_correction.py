"""Stage geometry changes on copies; release only a native-equivalent, strictly checked candidate."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import re
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from . import decoupling_addition, erc_reconcile, final_bom, sexp, schematic_replay
from .board import load_netlist_xml
from .kicad import KiCad
from .reviewed_led_repair import _pin_networks
from .schematic import blank_schematic, parse_schematic
from .schematic_blocks import BlockPlan, accepted_drawing, instantiated_drawing
from .schematic_drawing import render_drawing
from .schematic_geometry_ink import adjust_stubs, adjust_text
from .schematic_preview import render_and_inspect, rendered_page
from .spec import DesignError


def _id(item):
    return (sexp.child(item, "uuid") or [None,None])[1]


def _at(item):
    return sexp.child(item, "at")


def _move(item, dx, dy):
    if at := _at(item):
        at[1:3] = [sexp.mm(at[1]+dx), sexp.mm(at[2]+dy)]


def _wire_points(item):
    return sexp.children(sexp.child(item,"pts"),"xy")


def overlay_geometry(source, expanded):
    """Keep the original symbols, pin roles, properties and connectivity declarations."""
    old, new = sexp.parse(source), sexp.parse(expanded)
    index = {_id(n):n for kind in ("wire","label","global_label","symbol","no_connect")
             for n in sexp.children(new, kind)}
    foreign = []
    anchors = {}
    for wire in sexp.children(old,"wire"):
        if (target := index.get(_id(wire))) and target[0] == wire[0]:
            a,b = _wire_points(wire)
            c,d = _wire_points(target)
            anchors.setdefault(tuple(b[1:3]),set()).add(tuple(d[1:3]))
            a[1:3],b[1:3] = c[1:3],d[1:3]
        else:
            raise DesignError("旧导线无法按原 UUID 匹配，不做重排")
    for kind in ("label","global_label","no_connect","symbol"):
        for item in sexp.children(old,kind):
            target = index.get(_id(item))
            if target and target[0] == item[0]:
                at, dest = _at(item), _at(target)
                if kind == "symbol":
                    if at[3] != dest[3]:
                        raise DesignError("重排期间器件方向改变")
                    dx,dy = dest[1]-at[1],dest[2]-at[2]
                    for field in sexp.children(item,"property"):
                        _move(field,dx,dy)
                # Preserve all other fields, including UUID and symbol instance.
                at[1:] = dest[1:]
            elif kind == "symbol" and (sexp.child(item,"lib_id") or [None,None])[1] == "power:PWR_FLAG":
                foreign.append(item)
            else:
                raise DesignError(f"旧 {kind} 无法按原 UUID 匹配，不做重排")
    for symbol in foreign:
        a = _at(symbol)
        options = anchors.get(tuple(a[1:3]), ())
        if len(options) != 1:
            raise DesignError("已有 ERC 电源标记没有唯一匹配的引线锚点")
        (x,y), = options
        dx,dy = x-a[1],y-a[2]
        _move(symbol,dx,dy)
        for field in sexp.children(symbol,"property"):
            _move(field,dx,dy)
    sexp.set_child(old,"paper",*sexp.child(new,"paper")[1:])
    return parse_schematic(sexp.dumps(old))


def _native_roles(xml):
    return {(node.get("ref"),node.get("pin")):
            (net.get("name"),node.get("pintype"),node.get("pinfunction"))
            for net in xml.findall("./nets/net") for node in net.findall("node")}


def _warning_contract(snapshot, path, roles):
    """Ignore only which already-connected pin KiCad chose to display on the same sheet/net."""
    findings = erc_reconcile._issues(snapshot,path)
    normalized, exact = Counter(), Counter()
    for sheet,item in findings:
        descriptions = tuple(sorted(d.get("description","") for d in item.get("items", [])))
        signature = (sheet,item["severity"],item["type"],item.get("description"),descriptions)
        exact[signature] += 1
        if item["severity"] == "warning" and item["type"] == "pin_to_pin" and len(descriptions) == 2:
            matches = [re.match(r"^Symbol (\S+) \S+ ([0-9A-Za-z]+) \[", d) for d in descriptions]
            if all(m and m.groups() in roles for m in matches):
                nets = {roles[m.groups()][0] for m in matches}
                if len(nets) == 1:
                    signature = (sheet,"warning","pin_to_pin",next(iter(nets)))
        normalized[signature] += 1
    return normalized,exact

def _errors(view):
    return [f for f in view.findings if f.severity == "error"]


def _affected(view):
    return {f.sheet for f in _errors(view)}


def _stage_pages(project, source, stage):
    for file,item in source.files.items():
        stage.write_schematic(file, item)
    config = project.primary.with_suffix(".kicad_pro")
    if (project.output / config).is_file():
        shutil.copyfile(project.output / config, stage.output / config)


def prepare(state, preview, stage):
    """Returns validated candidate/proof objects, with no mutation to source."""
    project, source, material, tool = (state[k] for k in ("schematic_project","snapshot","materials","kicad"))
    selected = _affected(preview)
    if (not selected or {f.check for f in _errors(preview)} != {"text_overlap"}
            or state["inputs"].schematic is not None or state["inputs"].layout_only):
        raise DesignError("只有新建且已验收原理图的文字重叠支持此受控修复")
    records = deepcopy(state["block_records"])
    plan = BlockPlan.model_validate(state["block_plan"])
    blocks = {Path(file):(block,index) for block in plan.blocks
              for index,file in enumerate(records[block.id].get("sheets",[]))}
    if not selected <= {f.as_posix() for f in blocks}:
        raise DesignError("视觉报告未定位到唯一已验收的功能图页")
    original_net = project.output / state["artifacts"]["netlist"]
    original_erc = project.output / state["artifacts"]["erc_report"]
    before = load_netlist_xml(original_net)
    roles = _native_roles(before)
    before_erc, before_raw = _warning_contract(source, original_erc, roles)
    _stage_pages(project, source, stage)
    candidate_tool = KiCad(tool.executable, stage.output, tool.library_root)
    files = [page for page in source.pages if page.file.as_posix() in selected]
    if len(files) != len(selected):
        raise DesignError("重复使用的图页不能自动独立重排")
    baseline = {p.file:sha256(source.files[p.file].source.encode()).hexdigest() for p in files}
    for page in files:
        path = page.file
        block,index = blocks[path]
        row = records[block.id]
        old = source.files[path]
        drawing = accepted_drawing(project.output,block,row)
        if not drawing or row["sheet_digests"].get(path.as_posix()) != baseline[path]:
            raise DesignError("已验收图页内容与回执不符")
        refs = row["references"][path.as_posix()]
        blank = sexp.parse(blank_schematic(project.name).source)
        sexp.set_child(blank,"uuid",old.root_id)
        sexp.set_child(blank,"paper","A2")
        concrete = instantiated_drawing(drawing,block,index,refs,row.get("instance_strap_moves",{}).get(path.as_posix()))
        expanded = render_drawing(parse_schematic(sexp.dumps(blank)),project.name,concrete,material,
                instance=page.instance_path,reference_labels={v:k for k,v in refs.items()},
                geometry_scale=1.8,stub_steps=9)
        stage.write_schematic(path,overlay_geometry(old.source,expanded.source))
    view = render_and_inspect(candidate_tool,stage,stage.snapshot())
    actions = {}
    for step, adjust in enumerate((adjust_stubs,adjust_text),2):
        affected = _affected(view)
        if not affected:
            break
        for rendered in view.pages:
            file = Path(rendered.page["file"])
            if file.as_posix() not in affected or file not in baseline:
                continue
            fixed,n = adjust((stage.output/file).read_text(encoding="utf-8-sig"), rendered_page(rendered.svg))
            stage.write_schematic(file,fixed)
            actions.setdefault(file.as_posix(),[]).append(n)
        view = render_and_inspect(candidate_tool,stage,stage.snapshot(),attempt=step)
    if problems := _errors(view):
        raise DesignError(f"候选仍有 {len(problems)} 项阻断图面问题，未替换已验证图纸")
    final = stage.snapshot()
    if final.pages != source.pages:
        raise DesignError("图页 UUID、层级标签或实例编号变化")
    net = candidate_tool.export_netlist(stage.output / stage.primary)
    after = load_netlist_xml(net)
    a,b = _pin_networks(before),_pin_networks(after)
    if (a != b or roles != _native_roles(after)
            or decoupling_addition._part_index(before) != decoupling_addition._part_index(after)):
        raise DesignError("原生端点或实物采购/选装信息发生变化")
    erc_reconcile._tables(material.library, final, stage.output)
    erc = candidate_tool.check("erc",stage.output / stage.primary)
    after_erc, after_raw = _warning_contract(final,stage.output / erc.report,roles)
    if not erc.passed or before_erc != after_erc:
        raise DesignError("ERC 有新的阻断或警告签名变化，不替换已验收原图")
    for page in files:
        row = records[blocks[page.file][0].id]
        row["sheet_digests"][page.file.as_posix()] = sha256(final.files[page.file].source.encode()).hexdigest()
    proof = {"native_endpoints_unchanged":len(a),"bom_unchanged":True,"erc_types_and_network_counts_retained":True,
             "erc_reported_pin_pairs_reselected":sum((before_raw-after_raw).values()),
             "erc_warnings":erc.warnings,
             "before_visual_blockers":len(_errors(preview)),"after_visual_blockers":0,
             "after_visual_warnings":len(view.findings),
             "sheets":{p.as_posix():{"before":h,"after":sha256(final.files[p].source.encode()).hexdigest()}
                       for p,h in baseline.items()},
             "ink_moves":actions,
             "source_netlist_sha256":sha256(original_net.read_bytes()).hexdigest(),
             "candidate_netlist_sha256":sha256(net.read_bytes()).hexdigest()}
    return view,final,records,proof

def _reseal_geometry(records, proof, report):
    """Only advance digest fields already bound to the same proven original pages."""
    for row in records.values():
        for kind in ("design_revision","rail_revision"):
            if not (seal := row.get(kind)):
                continue
            for evidence in seal.get("owner_evidence",{}).values():
                for name,old in list(evidence.get("sheet_digests",{}).items()):
                    if name not in proof["sheets"]:
                        continue
                    item = proof["sheets"][name]
                    if old != item["before"]:
                        raise DesignError("设计批准页的原图摘要与图面修复来源不匹配")
                    evidence["sheet_digests"][name] = item["after"]
    for row in records.values():
        if set(row.get("sheets",())) & proof["sheets"].keys():
            row["geometry_review"] = report


def complete(state, preview, attempt):
    project, source, tool = (state[k] for k in ("schematic_project","snapshot","kicad"))
    output = project.output
    directory = Path("preview") / f"attempt-{attempt:02d}"
    changed_proof = Path("reports") / f"geometry-proof-{attempt:02d}.json"
    with TemporaryDirectory(prefix=".shape-",dir=output) as scratch:
        stage = replace(project,output=Path(scratch))
        view,final,records,proof = prepare(state,preview,stage)
        _reseal_geometry(records,proof,changed_proof.as_posix())
        target = output / directory
        if target.exists() or target.is_symlink() or not target.parent.resolve().is_relative_to(output.resolve()):
            raise DesignError("候选预览目标已存在或在工程外")
        if (output/changed_proof).exists() or (output/changed_proof).is_symlink():
            raise DesignError("候选证明记录已存在")
        actual = view.report.parent.relative_to(stage.output).as_posix()
        requested = directory.as_posix()
        def mapped(path):
            return path.relative_to(stage.output).as_posix().replace(actual+"/",requested+"/",1)
        payload = json.loads(view.report.read_text(encoding="utf-8"))
        payload.update(attempt=attempt,pdf=mapped(view.pdf))
        for entry,item in zip(payload["pages"],view.pages,strict=True):
            entry["svg"] = mapped(item.svg)
        view.report.write_text(json.dumps(payload,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        proof["visual_report"] = mapped(view.report)
        proof["basis_erc"] = state["artifacts"]["erc_report"]
        proof["basis_native_netlist"] = state["artifacts"]["netlist"]
        changed = [Path(file) for file in proof["sheets"]]
        artifacts = {"schematic_pdf":mapped(view.pdf),
                     "schematic_previews":str(Path(mapped(view.pages[0].svg)).parent.as_posix()),
                     "visual_review":mapped(view.report),"geometry_review":changed_proof.as_posix()}
        # Preserve native verification and audit outputs from the verified staged final pages.
        proof_dir = view.report.parent/"native-proof"
        proof_dir.mkdir()
        stage_tool = KiCad(tool.executable,stage.output,tool.library_root)
        published_bom = final_bom.export(stage_tool, stage.output/stage.primary, stage.output/"reports"/"netlist.xml")
        for name in ("erc.json","netlist.xml",*(Path(p).name for p in published_bom.values())):
            shutil.copyfile(stage.output/"reports"/name, proof_dir/name)
        for name,path in published_bom.items():
            artifacts[name] = (directory/"native-proof"/Path(path).name).as_posix()
        artifacts["geometry_erc_report"] = (directory/"native-proof"/"erc.json").as_posix()
        artifacts["geometry_netlist"] = (directory/"native-proof"/"netlist.xml").as_posix()
        proof["geometry_erc_report"] = artifacts["geometry_erc_report"]
        proof["geometry_netlist"] = artifacts["geometry_netlist"]
        artifacts["netlist"] = artifacts["geometry_netlist"]
        artifacts["erc_report"] = artifacts["geometry_erc_report"]
        created_preview = created_proof = False
        try:
            view.report.parent.rename(target)
            created_preview = True
            with (output/changed_proof).open("x",encoding="utf-8") as log:
                created_proof = True
                json.dump(proof,log,ensure_ascii=False,indent=2)
            if any((output / file).read_text(encoding="utf-8-sig") != sheet.source
                   for file,sheet in source.files.items()):
                raise DesignError("图纸在图面核查期间被修改")
            schematic_replay._publish(project,stage,source,changed)
        except BaseException:
            if created_proof:
                (output/changed_proof).unlink(missing_ok=True)
            if created_preview and target.is_dir():
                shutil.rmtree(target)
            raise
    return final,records,artifacts,{"attempt":attempt,"report":artifacts["visual_review"],
        "pages":len(final.pages),"errors":0,"warnings":proof["after_visual_warnings"],
        "repair_route":"native_equivalent_geometry"}
