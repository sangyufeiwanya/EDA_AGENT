"""Install a checked application-support branch without re-designing the switched loop."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from re import fullmatch
from tempfile import TemporaryDirectory

from . import decoupling, reference_power, sexp
from .board import load_netlist_xml
from .kicad import KiCad
from .reviewed_led_repair import _pin_networks
from .schematic import blank_schematic, parse_schematic
from .schematic_blocks import BlockPlan, BlockReply, accepted_drawing, drawing_digest, drawing_report, instantiated_drawing
from .schematic_drawing import Net, Placement, render_drawing
from .spec import DesignError


SOURCE = "https://www.ti.com/lit/ds/symlink/tps63700.pdf"
PARTS = {
    "input_replacement": ("C20416420", "TCC0805X5R226M250FT", "22uF/25V"),
    "output_parallel": ("C15850", "CL21A106KAYNNNE", "10uF/25V"),
    "feedforward_cap": ("C1634", "CL10C100JB8NNNC", "10pF"),
    "feedforward_res": ("C25803", "0603WAF1003T5E", "100k"),
    "old_input": ("C19666", "CL10A475KO8NNNC", "4.7uF"),
}


def normalize(proposal):
    required = {"ref", "input_ref", "output_ref", "feedforward_ref", "report_sha256"}
    if (not isinstance(proposal, dict) or proposal.keys() != required
            or any(not isinstance(v, str) for v in proposal.values())
            or any(not fullmatch(r"[A-Z]+[1-9][0-9]*", v) for k, v in proposal.items() if k != "report_sha256")
            or not fullmatch(r"[0-9a-f]{64}", proposal["report_sha256"])
            or len({proposal[k] for k in required - {"report_sha256"}}) != 4):
        raise DesignError("应用回修须指定唯一器件、三个实际元件及核心功率回修报告摘要")
    return dict(proposal)


def bind_revision(saved, *, proposal):
    if (saved.get("status") != "needs_human_review" or saved.get("failed_stage") != "review_schematic"
            or not saved.get("artifacts", {}).get("reference_power_revision") or saved.get("block_queue")):
        raise DesignError("当前检查点没有已验证的功率开关回路")
    saved["pending_power_application_revision"] = normalize(proposal)


def audit_identity(parts, key):
    code, mpn, value = PARTS[key]
    part = parts.get(code)
    if not part or part.mpn != mpn or part.code != code:
        raise DesignError(f"原厂参考元件 {mpn} 未在现有工程器件库核验")
    return code, value


def resolve_named_nets(drawing, owner):
    return {n.name if n.shared else f"{owner}{n.name}": n for n in drawing.nets}


def _allocate(existing, prefix):
    used = {int(v[len(prefix):]) for v in existing if fullmatch(prefix + r"[1-9][0-9]*", v)}
    return f"{prefix}{max(used, default=0) + 1}"


def _candidate(draft, refs, all_refs, proposal, role_nets, owner, parts, new_xy):
    drawing = draft.model_copy(deep=True)
    refs = refs.copy()
    inverse = {v:k for k,v in refs.items()}
    if len(inverse) != len(refs):
        raise DesignError("图页位号不是一对一")
    nets = resolve_named_nets(drawing, owner)
    placed = {c.ref:c for c in drawing.placements}
    lookup = [(proposal[k], part) for k,part in (("input_ref","old_input"),
              ("output_ref","output_parallel"),("feedforward_ref","feedforward_cap"))]
    local = {}
    for ref, role in lookup:
        code, value = audit_identity(parts, role)
        if ref not in inverse or inverse[ref] not in placed or placed[inverse[ref]].part != code:
            raise DesignError(f"{ref} 不匹配该参考回路的原有物料与图页")
        local[role] = inverse[ref]
    if any(role_nets[role] not in nets for role in ("IN","OUT","PS_GND","VIN","FB")):
        raise DesignError("原生功率引脚网络不能唯一映射回绘图")
    get = lambda role: nets[role_nets[role]]
    for role, a,b in (("old_input","IN","PS_GND"),("output_parallel","OUT","PS_GND"),
                     ("feedforward_cap","IN","VIN")):
        if not ((local[role], "1") in get(a).pins and (local[role], "2") in get(b).pins):
            raise DesignError(f"{role} 的原始电容端点与经审核方案不符")
    fb_cap = local["feedforward_cap"]
    get("IN").pins.remove((fb_cap,"1"))
    get("VIN").pins.remove((fb_cap,"2"))
    get("FB").pins.append((fb_cap,"1"))
    input_code, input_value = audit_identity(parts, "input_replacement")
    replaced = next(i for i,c in enumerate(drawing.placements) if c.ref==local["old_input"])
    drawing.placements[replaced] = drawing.placements[replaced].model_copy(update={"part":input_code,"value":input_value})
    # Place only the new components. Existing component locations are immutable.
    if len(new_xy) != 2:
        raise DesignError("回修只能放置一电阻和一电容")
    fresh = {}
    local_taken = set(placed)
    used = set(all_refs)
    for (kind, prefix), (x,y) in zip((("feedforward_res","R"),("output_parallel","C")),new_xy,strict=True):
        ref, physical = _allocate(local_taken,prefix), _allocate(used,prefix)
        local_taken.add(ref)
        used.add(physical)
        code, value = audit_identity(parts, kind)
        drawing.placements.append(Placement(ref=ref,part=code,value=value,x=x,y=y,rotation=0))
        refs[ref] = physical
        fresh[kind] = ref
    junction = f"FWD_{proposal['ref']}"
    if any(n.name == junction for n in drawing.nets):
        raise DesignError("反馈局部网络名称已占用")
    new_r, new_cap = fresh["feedforward_res"],fresh["output_parallel"]
    drawing.nets.append(Net(name=junction, pins=[(fb_cap,"2"),(new_r,"1")]))
    get("OUT").pins.extend([(new_r,"2"),(new_cap,"1")])
    get("PS_GND").pins.append((new_cap,"2"))
    expected = {(proposal["feedforward_ref"],"1"): role_nets["FB"],
                (proposal["feedforward_ref"],"2"): owner+junction,
                (refs[new_r],"1"): owner+junction, (refs[new_r],"2"): role_nets["OUT"],
                (refs[new_cap],"1"):role_nets["OUT"],(refs[new_cap],"2"):role_nets["PS_GND"]}
    return drawing,refs,expected,{refs[new_r]:PARTS["feedforward_res"][0],refs[new_cap]:PARTS["output_parallel"][0]}


def _comp_index(xml):
    rows={}
    for c in xml.findall("./components/comp"):
        ref=c.get("ref")
        if not ref or ref in rows:
            raise DesignError("原生网表器件位号重复")
        rows[ref]=(c.findtext("./fields/field[@name='LCSC Part']"), c.findtext("value"), c.findtext("footprint"))
    return rows


def _verify(before, after, expected, fresh, input_ref, original_parts):
    old,new=_pin_networks(before),_pin_networks(after)
    changed={k for k in old.keys()|new.keys() if old.get(k)!=new.get(k)}
    if changed!=expected.keys() or any(new[k]!=(v,False) for k,v in expected.items()):
        raise DesignError("除指定反馈端点和新增支路外另有原生网络变化")
    a,b=_comp_index(before),_comp_index(after)
    if (a.keys()-b.keys() or b.keys()-a.keys()!=fresh.keys()
            or any(b[ref][0]!=code for ref,code in fresh.items())
            or {ref for ref in a if a[ref]!=b[ref]}!={input_ref}
            or b[input_ref][0]!=original_parts["input_replacement"][0]):
        raise DesignError("实际变更器件不匹配核准的原厂参考应用")
    return len(new)


def complete(state, proposal):
    project,snapshot,material,tool=(state[k] for k in ("schematic_project","snapshot","materials","kicad"))
    output=project.output
    old_audit=state["artifacts"]["reference_power_revision"]
    data=(output/old_audit).read_bytes()
    if sha256(data).hexdigest()!=proposal["report_sha256"]:
        raise DesignError("核心功率回修审计摘要已改变")
    proof=json.loads(data)
    if proof["ref"]!=proposal["ref"] or not proof.get("checked_power_topology"):
        raise DesignError("应用回修与核准的核心功率回路不匹配")
    owners=decoupling.component_owners(snapshot,project.name)
    before=load_netlist_xml(tool.export_netlist(output/project.primary,name="before-power-application"))
    source=[row for row in reference_power.inspect(before,material,owners)
            if row["ref"]==proposal["ref"] and not row["issues"]]
    if len(source)!=1 or source[0]["sheet"]!=proof["sheet"]:
        raise DesignError("已验收的核心功率回路不再与检查点匹配")
    role_nets={k:v["net"] for k,v in source[0]["physical_nets"].items()}
    path=Path(proof["sheet"])
    pages=[p for p in snapshot.pages if p.file==path]
    records=deepcopy(state["block_records"])
    plan=BlockPlan.model_validate(state["block_plan"])
    target=[b for b in plan.blocks if path.as_posix() in records[b.id].get("sheets", [])]
    if len(pages)!=1 or len(target)!=1 or target[0].copies!=1:
        raise DesignError("只能绑定唯一已验收功率图页")
    page,block=pages[0],target[0]
    record=records[block.id]
    draft=accepted_drawing(output,block,record)
    original=snapshot.files[path]
    source_path=output/path
    if (not draft or record.get("reference_power_revision")!=old_audit or record.get("instance_strap_moves")
            or source_path.is_symlink() or source_path.resolve(strict=True)!=source_path
            or sha256(original.source.encode()).hexdigest()!=record["sheet_digests"].get(path.as_posix())
            or source_path.read_text(encoding="utf-8-sig")!=original.source):
        raise DesignError("功率应用页与验收回执不匹配")
    source_comp=next(c for c in before.findall("./components/comp") if c.get("ref")==proposal["ref"])
    owner=source_comp.find("sheetpath").get("names").rstrip("/") + "/"
    # Prefer nearby empty locations; a native graph proof rejects any accidental bridge.
    occupied=[(c.x,c.y) for c in draft.placements]
    def free(x,y):
        return all(abs(x-a)>=17 or abs(y-b)>=11 for a,b in occupied)
    options=[]
    for y in (164,150,135,120,104,88,72,56,40,24):
        for x in range(34,264,18):
            if free(x,y):
                options.append((x,y))
    if len(options)<2:
        raise DesignError("此页没有可验证的新增无源器件位置")
    tried=0
    matched=None
    last="同页缺少互不干扰的空位"
    for x in sorted(options,key=lambda p: (abs(p[0]-205)+abs(p[1]-159),p))[:8]:
        for y in sorted(options,key=lambda p:(abs(p[0]-102)+abs(p[1]-168),p))[:8]:
            if abs(x[0]-y[0])<17 and abs(x[1]-y[1])<11:
                continue
            tried+=1
            if tried>16:
                break
            try:
                d,refs,expected,fresh=_candidate(draft,record["references"][path.as_posix()],_comp_index(before),
                          proposal,role_nets,owner,material.parts,(x,y))
                concrete=instantiated_drawing(d,block,0,refs)
                tree=sexp.parse(blank_schematic(f"{project.name}/{path.stem}").source)
                sexp.set_child(tree,"uuid",original.root_id)
                if title:=sexp.child(sexp.parse(original.source),"title_block"):
                    tree.append(title)
                rendered=material.embed(render_drawing(parse_schematic(sexp.dumps(tree)),project.name,concrete,material,
                               instance=page.instance_path,reference_labels={v:k for k,v in refs.items()}))
                candidate=project.snapshot({path:rendered})
                if candidate.pages!=snapshot.pages:
                    raise DesignError("图页实例在候选中改变")
                with TemporaryDirectory(prefix=".power-app-",dir=output) as temp:
                    root=Path(temp)
                    for name,sheet in candidate.files.items():
                        dest=root/name
                        dest.parent.mkdir(parents=True,exist_ok=True)
                        dest.write_text(sheet.source,encoding="utf-8")
                    kk=KiCad(tool.executable,root,tool.library_root)
                    native=load_netlist_xml(kk.export_netlist(root/project.primary,name="power-application"))
                    count=_verify(before,native,expected,fresh,proposal["input_ref"],PARTS)
                    if any(r["issues"] for r in reference_power.inspect(native,material,owners)):
                        raise DesignError("候选破坏任何已核实功率开关回路")
                matched=(d,refs,expected,fresh,rendered,candidate,count)
                break
            except DesignError as error:
                last=str(error)
        if matched or tried>16:
            break
    if not matched:
        raise DesignError("没有候选通过布局和原生网表核查：" + last)
    d,refs,expected,fresh,rendered,candidate,count=matched
    seq=max(record.get("drawing_attempt",0),record.get("drawing_response",0))+1
    updated={**record,"drawing_attempt":seq,"drawing_response":seq,"canonical_drawing_response":seq,
              "drawing_digest":drawing_digest(d),"references":{path.as_posix():refs},
              "sheet_digests":{path.as_posix():sha256(rendered.source.encode()).hexdigest()}}
    receipt=drawing_report(output,block,updated)
    audit=output/"reports"/f"reference-power-application-{proposal['ref'].lower()}.json"
    if (receipt.exists() or audit.exists() or source_path.read_text(encoding="utf-8-sig")!=original.source):
        raise DesignError("写入前任务已变化；拒绝替换原图")
    info={"source":[SOURCE+"#page=9",SOURCE+"#page=11",SOURCE+"#page=12"],
          "sheet":path.as_posix(),"previous_power_audit_sha256":proposal["report_sha256"],
          "expected_changes":[{"endpoint":list(k),"network":v} for k,v in expected.items()],
          "input_ref":proposal["input_ref"],"output_ref":proposal["output_ref"],
          "new_parts":fresh,"input_nominal_uF":22,"output_nominal_uF":20,"native_total_endpoints":count,
          "bench_scope":"原理图拓扑已核对；PCB局部置放、DC偏压和温漂下有效电容、负载跃变与纹波需实测。"}
    created=[]
    try:
        with receipt.open("x",encoding="utf-8") as rh:
            created.append(receipt)
            rh.write(BlockReply(summary="依原厂应用修订局部输入输出与反馈，不改变原开关功率回路",
                                 missing_materials=[],drawing=d).model_dump_json(indent=2))
        with audit.open("x",encoding="utf-8") as fh:
            created.append(audit)
            json.dump(info,fh,ensure_ascii=False,indent=2)
        project.write_schematic(path,rendered)
    except Exception:
        for f in reversed(created):
            f.unlink(missing_ok=True)
        raise
    updated["reference_power_application"]=audit.relative_to(output).as_posix()
    records[block.id]=updated
    return candidate,records,updated["reference_power_application"]


def witness(state, native):
    """Return audited nominal facts only if the current native sheet still matches them."""
    result={}
    out=state["inputs"].output
    endpoints=_pin_networks(native)
    parts=_comp_index(native)
    for row in state.get("block_records", {}).values():
        if not (path:=row.get("reference_power_application")):
            continue
        if not fullmatch(r"reports/reference-power-application-[a-z]+[1-9][0-9]*\.json", path):
            raise DesignError("原厂应用回执路径无效")
        info=json.loads((out/path).read_text(encoding="utf-8"))
        if (info["sheet"] not in row.get("sheets", [])
                or any(endpoints.get(tuple(item["endpoint"]))!=(item["network"],False)
                       for item in info["expected_changes"])
                or any(ref not in parts or parts[ref][0]!=code for ref,code in info["new_parts"].items())
                or parts.get(info["input_ref"],(None,))[0]!=PARTS["input_replacement"][0]
                or parts.get(info["output_ref"],(None,))[0]!=PARTS["output_parallel"][0]):
            raise DesignError("当前原生网表与已核验的参考应用回执不符")
        result[info["sheet"]]=info
    return result
