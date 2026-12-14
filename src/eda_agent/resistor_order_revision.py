"""Replace only a verified mismatched resistor BOM entry, retaining every native connection."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from . import decoupling, resistor_order_values as values, sexp
from .board import load_netlist_xml
from .i2c_address_revision import verify_delta
from .kicad import KiCad
from .materials import pin_signature
from .reference_power_application import _comp_index
from .schematic import blank_schematic, parse_schematic
from .schematic_blocks import BlockPlan, BlockReply, accepted_drawing, drawing_digest, drawing_report, instantiated_drawing
from .schematic_drawing import render_drawing
from .spec import DesignError


def normalize(proposal):
    if (not isinstance(proposal, dict) or proposal.keys() != {"ref","replacement","mpn","report_sha256"}
            or any(not isinstance(v,str) for v in proposal.values()) or not re.fullmatch(r"R[1-9][0-9]*",proposal["ref"])
            or not re.fullmatch(r"C[1-9][0-9]*",proposal["replacement"])
            or values.nominal_mpn(proposal["mpn"]) is None
            or not re.fullmatch(r"[a-f0-9]{64}",proposal["report_sha256"])):
        raise DesignError("订货码回修必须指定实体电阻、可解析的原厂订货型号、C号和原报告摘要")
    return dict(proposal)


def bind_revision(saved, *, proposal):
    if (saved.get("status")!="needs_human_review" or saved.get("failed_stage")!="review_schematic"
            or saved.get("artifacts",{}).get("resistor_order_values")!=values.REPORT or saved.get("block_queue")):
        raise DesignError("当前不是原始BOM数值核验停点")
    saved["pending_resistor_order_revision"]=normalize(proposal)


def complete(state, proposal):
    project,snapshot,materials,tool=(state[k] for k in ("schematic_project","snapshot","materials","kicad"))
    output=project.output
    raw=(output/values.REPORT).read_bytes()
    if sha256(raw).hexdigest()!=proposal["report_sha256"]:
        raise DesignError("原BOM核验报告摘要不符")
    owners=decoupling.component_owners(snapshot,project.name)
    before=load_netlist_xml(tool.export_netlist(output/project.primary,name="before-order-resistor"))
    problems=values.inspect(before,materials.parts,owners)
    if problems!=json.loads(raw)["mismatches"]:
        raise DesignError("实际BOM与保存的问题清单不同")
    same=[r for r in problems if r["ref"]==proposal["ref"]]
    if len(same)!=1:
        raise DesignError("原报告没有唯一目标电阻")
    err=same[0]
    if values.nominal_label(err["drawn"])!=values.nominal_mpn(proposal["mpn"]):
        raise DesignError("替代订货型号的电阻值与图示不符")
    path=Path(err["sheet"])
    matching=[p for p in snapshot.pages if p.file==path]
    plan=BlockPlan.model_validate(state["block_plan"])
    records=deepcopy(state["block_records"])
    blocks=[b for b in plan.blocks if path.as_posix() in records[b.id].get("sheets",[])]
    if len(matching)!=1 or len(blocks)!=1 or blocks[0].copies!=1:
        raise DesignError("只允许对独立的已保存物理图页做订货替换")
    block=blocks[0]; page=matching[0]; record=records[block.id]
    draft=accepted_drawing(output,block,record)
    src=snapshot.files[path]
    disk=output/path
    if (not draft or record.get("design_revision") or record.get("rail_revision") or record.get("instance_strap_moves")
            or disk.is_symlink() or not disk.resolve(strict=True).is_relative_to(output.resolve())
            or sha256(src.source.encode()).hexdigest()!=record["sheet_digests"].get(path.as_posix())
            or disk.read_text(encoding="utf-8-sig")!=src.source):
        raise DesignError("已封存的工程源图或核准草稿不匹配")
    refs=record["references"][path.as_posix()]
    physical=proposal["ref"]
    hit=[u for u in draft.placements if refs.get(u.ref)==physical and u.part==err["code"]]
    if len(hit)!=1:
        raise DesignError("核准位号与当前草稿物料不一致")
    old=materials.parts[err["code"]]
    part=materials.import_part(proposal["replacement"])
    if ((part.code,part.mpn)!=(proposal["replacement"],proposal["mpn"])
            or part.footprint_id.partition(":")[2]!=old.footprint_id.partition(":")[2]
            or sorted(p[-1] for p in pin_signature(part.symbol).elements())!=["1","2"]
            or sorted(p[-1] for p in pin_signature(old.symbol).elements())!=["1","2"]
            or part.footprint_geometry!=old.footprint_geometry):
        raise DesignError("新料实际订货型号、焊盘或封装几何不匹配")
    draft=draft.model_copy(update={"placements":[u.model_copy(update={"part":part.code}) if u.ref==hit[0].ref else u
                                                for u in draft.placements]})
    drawing=instantiated_drawing(draft,block,0,refs)
    root=sexp.parse(blank_schematic(f"{project.name}/{path.stem}").source)
    sexp.set_child(root,"uuid",src.root_id)
    if title:=sexp.child(sexp.parse(src.source),"title_block"):
        root.append(title)
    rendered=materials.embed(render_drawing(parse_schematic(sexp.dumps(root)),project.name,drawing,materials,
                             instance=page.instance_path,reference_labels={v:k for k,v in refs.items()}))
    result=project.snapshot({path:rendered})
    if result.pages!=snapshot.pages:
        raise DesignError("图页结构或实例已改变")
    with TemporaryDirectory(prefix=".resistor-order-",dir=output) as temp:
        folder=Path(temp)
        for name,schematic in result.files.items():
            target=folder/name
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_text(schematic.source,encoding="utf-8")
        trial=KiCad(tool.executable,folder,tool.library_root)
        native=load_netlist_xml(trial.export_netlist(folder/project.primary,name="order-replacement"))
        count=verify_delta(before,native,[])
        old_parts,new_parts=_comp_index(before),_comp_index(native)
        if (new_parts.keys()!=old_parts.keys() or {q for q in old_parts if old_parts[q]!=new_parts[q]}!={physical}
                or new_parts[physical][0]!=part.code or old_parts[physical][1]!=new_parts[physical][1]
                or values.inspect(native,{**materials.parts,part.code:part},owners)!=[r for r in problems if r!=err]):
            raise DesignError("除目标的准确订单号外发生其他BOM变化")
    seq=max(record.get("drawing_attempt",0),record.get("drawing_response",0))+1
    revision={**record,"drawing_attempt":seq,"drawing_response":seq,"canonical_drawing_response":seq,
              "drawing_digest":drawing_digest(draft),"sheet_digests":{path.as_posix():sha256(rendered.source.encode()).hexdigest()},
              "codes":list(dict.fromkeys([*record["codes"],part.code]))}
    receipt=drawing_report(output,block,revision)
    audit=output/"reports"/f"resistor-order-revision-{physical.lower()}.json"
    if (receipt.exists() or audit.exists() or disk.read_text(encoding="utf-8-sig")!=src.source):
        raise DesignError("写入前输出已经改变")
    changed=[]
    try:
        with receipt.open("x",encoding="utf-8") as f:
            changed.append(receipt)
            f.write(BlockReply(summary="只纠正原厂订货码，不改图示阻值、端点或布局",
                              drawing=draft,missing_materials=[]).model_dump_json(indent=2))
        with audit.open("x",encoding="utf-8") as f:
            changed.append(audit)
            json.dump({"before":err,"after":{"code":part.code,"mpn":part.mpn},
                       "native_endpoint_count":count,"changed_endpoints":0,
                       "report_sha256":proposal["report_sha256"]},f,ensure_ascii=False,indent=2)
        project.write_schematic(path,rendered)
    except Exception:
        for f in reversed(changed):
            f.unlink(missing_ok=True)
        raise
    materials.register(part)
    design=deepcopy(state["schematic_design"])
    design["materials"][part.code]={"lcsc_part":part.code,"mpn":part.mpn,"refs":[physical],
        "datasheet_url":values.SOURCE,"ratings":f"{err['drawn']} ±1% UNI-ROYAL thick-film resistor, 0603",
        "pin_mapping":"物理引脚1和2，非极性，保留原电连接","package_and_pads":"0603 / two pads"}
    revision["resistor_order_revision"]=audit.relative_to(output).as_posix()
    records[block.id]=revision
    return result,records,design,revision["resistor_order_revision"]
