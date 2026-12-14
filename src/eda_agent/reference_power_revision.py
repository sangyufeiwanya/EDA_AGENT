"""Reapply a reviewed inverting power topology without moving any unrelated pin."""
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from re import fullmatch
from tempfile import TemporaryDirectory

from . import decoupling, reference_power, sexp
from .board import load_netlist_xml
from .i2c_address_revision import verify_delta
from .kicad import KiCad
from .schematic import blank_schematic, parse_schematic
from .schematic_blocks import BlockPlan, BlockReply, accepted_drawing, drawing_digest, drawing_report, instantiated_drawing
from .schematic_drawing import render_drawing
from .spec import DesignError


def normalize(proposal):
    if (not isinstance(proposal, dict) or proposal.keys() != {"ref", "report_sha256"}
            or any(not isinstance(v, str) for v in proposal.values())
            or not fullmatch(r"[A-Z]+[1-9][0-9]*", proposal["ref"])
            or not fullmatch(r"[a-f0-9]{64}", proposal["report_sha256"])):
        raise DesignError("功率回路回修须指定实体位号及原生拓扑报告摘要")
    return dict(proposal)


def bind_revision(saved, *, proposal):
    if (saved.get("status") != "needs_human_review" or saved.get("failed_stage") != "review_schematic"
            or saved.get("artifacts", {}).get("reference_power_topology") != reference_power.REPORT
            or saved.get("block_queue")):
        raise DesignError("无可绑定的完整原生功率拓扑停点")
    saved["pending_power_topology_revision"] = normalize(proposal)


def apply(drawing, references, moves, owner):
    """Translate resolved physical endpoints back into the sealed local draft."""
    work = drawing.model_copy(deep=True)
    reverse = {physical: local for local, physical in references.items()}
    if len(reverse) != len(references):
        raise DesignError("实体位号映射不唯一")
    pending = []
    for move in moves:
        ref, physical_pin = move["endpoint"]
        if ref not in reverse:
            raise DesignError("功率回修不能改动其他页端点")
        pin = (reverse[ref], physical_pin)
        nets = {f"/{owner}/{n.name}" if not n.shared else n.name: n for n in work.nets}
        if len(nets) != len(work.nets):
            raise DesignError("功率回修模板的网络名不唯一")
        src, dst = nets.get(move["from"]), nets.get(move["to"])
        if (not src or not dst or src is dst or src.pins.count(pin) != 1
                or any(pin in n.pins for n in work.nets if n is not src)
                or any(p == pin for p, _, _ in pending)):
            raise DesignError("原电端点、页内标签与量产网表不一致")
        pending.append((pin, src, dst))
    for pin, src, _ in pending:
        src.pins.remove(pin)
    for pin, _, dst in pending:
        dst.pins.append(pin)
    if any(not net.pins for net in work.nets):
        raise DesignError("功率局部回修不得删除任何已验收网络")
    return work


def complete(state, proposal):
    project, snapshot, materials, tool = (state[k] for k in ("schematic_project", "snapshot", "materials", "kicad"))
    output = project.output
    saved = (output / reference_power.REPORT).read_bytes()
    if sha256(saved).hexdigest() != proposal["report_sha256"]:
        raise DesignError("原功率拓扑报告摘要不匹配")
    prior = json.loads(saved)
    owners = decoupling.component_owners(snapshot, project.name)
    before = load_netlist_xml(tool.export_netlist(output / project.primary, name="before-power-topology"))
    original = reference_power.inspect(before, materials, owners)
    if original != prior.get("branches"):
        raise DesignError("回修前原生网络与保存报告不一致")
    matched = [row for row in original if row["ref"] == proposal["ref"]]
    if len(matched) != 1:
        raise DesignError("未找到唯一的受审功率器件")
    source = matched[0]
    reasons = {row["id"] for row in source["issues"]}
    if (not reasons or not reasons <= {"inductor_return", "rectifier_direction"}
            or len(source["moves"]) != int("inductor_return" in reasons) + 2 * int("rectifier_direction" in reasons)):
        raise DesignError("存在不能安全自动执行的功率回路问题")
    file = source["sheet"]
    path = Path(file)
    records = deepcopy(state["block_records"])
    plan = BlockPlan.model_validate(state["block_plan"])
    matching = [block for block in plan.blocks if file in records[block.id].get("sheets", [])]
    if len(matching) != 1 or matching[0].copies != 1:
        raise DesignError("当前功率回修只允许唯一单实例功能块")
    block = matching[0]
    record = records[block.id]
    pages = [page for page in snapshot.pages if page.file == path]
    old_sch = snapshot.files[path]
    disk = output / path
    draft = accepted_drawing(output, block, record)
    if (len(pages) != 1 or not draft or record.get("design_revision") or record.get("rail_revision")
            or record.get("instance_strap_moves") or not disk.resolve(strict=True).is_relative_to(output.resolve())
            or disk.is_symlink() or disk.read_text(encoding="utf-8-sig") != old_sch.source
            or sha256(old_sch.source.encode()).hexdigest() != record.get("sheet_digests", {}).get(file)):
        raise DesignError("原功率图页或已验收回执不匹配")
    native_component = next(row for row in before.findall("./components/comp") if row.get("ref") == source["ref"])
    native_owner = (native_component.find("sheetpath").get("names") or "/").strip("/")
    draft = apply(draft, record["references"][file], source["moves"], native_owner)
    refs = record["references"][file]
    candidate = instantiated_drawing(draft, block, 0, refs)
    tree = sexp.parse(blank_schematic(f"{project.name}/{path.stem}").source)
    sexp.set_child(tree, "uuid", old_sch.root_id)
    if title := sexp.child(sexp.parse(old_sch.source), "title_block"):
        tree.append(title)
    rendered = materials.embed(render_drawing(parse_schematic(sexp.dumps(tree)), project.name, candidate,
                              materials, instance=pages[0].instance_path,
                              reference_labels={physical: local for local, physical in refs.items()}))
    result = project.snapshot({path: rendered})
    if result.pages != snapshot.pages:
        raise DesignError("功率回修改变了原根图页或层级实例")
    next_number = max(record.get("drawing_attempt", 0), record.get("drawing_response", 0)) + 1
    changes = {**record, "drawing_attempt": next_number, "drawing_response": next_number,
               "canonical_drawing_response": next_number, "drawing_digest": drawing_digest(draft),
               "sheet_digests": {file: sha256(rendered.source.encode()).hexdigest()}}
    receipt = drawing_report(output, block, changes)
    if receipt.exists() or receipt.is_symlink():
        raise DesignError("回修回执目录已有文件，拒绝覆盖")
    audit_path = output / "reports" / f"reference-power-revision-{source['ref'].lower()}.json"
    if audit_path.exists() or audit_path.is_symlink():
        raise DesignError("该实例已有回修审计，不覆盖历史")
    with TemporaryDirectory(prefix=".power-revision-", dir=output) as temp:
        root = Path(temp)
        for name, sheet in result.files.items():
            staged = root / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_text(sheet.source, encoding="utf-8")
        verify_tool = KiCad(tool.executable, root, tool.library_root)
        after = load_netlist_xml(verify_tool.export_netlist(root / project.primary, name="candidate"))
        count = verify_delta(before, after, source["moves"])
        validated = reference_power.inspect(after, materials, owners)
        if (not any(row["ref"] == source["ref"] and not row["issues"] for row in validated)
                or [row for row in original if row["ref"] != source["ref"]]
                != [row for row in validated if row["ref"] != source["ref"]]):
            raise DesignError("候选功率网表没有清除指定问题或改动了其他电源实例")
    if disk.read_text(encoding="utf-8-sig") != old_sch.source:
        raise DesignError("图页在核验期间已改变，拒绝替换")
    audit = {"source_report_sha256": proposal["report_sha256"], "ref": source["ref"], "sheet": file,
             "native_endpoint_count": count, "moves": source["moves"], "checked_power_topology": True,
             "scope_excludes": ["反馈补偿", "输入和输出电容", "PCB布局及实物测试"]}
    result_path = audit_path.relative_to(output).as_posix()
    reply = BlockReply(summary="按原厂参考拓扑修订功率回路，仅变更受审实体端点",
                       missing_materials=[], drawing=draft)
    created = []
    try:
        with receipt.open("x", encoding="utf-8") as record_file:
            created.append(receipt)
            record_file.write(reply.model_dump_json(indent=2))
        with audit_path.open("x", encoding="utf-8") as raw:
            created.append(audit_path)
            json.dump(audit, raw, ensure_ascii=False, indent=2)
        project.write_schematic(path, rendered)
    except Exception:
        if disk.read_text(encoding="utf-8-sig") != old_sch.source:
            project.write_schematic(path, old_sch)
        for created_file in reversed(created):
            created_file.unlink(missing_ok=True)
        raise
    changes["reference_power_revision"] = result_path
    records[block.id] = changes
    return result, records, result_path
