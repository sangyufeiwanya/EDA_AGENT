"""Apply a bounded I²C address correction to exactly one physical sheet instance."""
import json
import re
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from . import bus_straps, decoupling, sexp
from .board import load_netlist_xml
from .kicad import KiCad
from .reviewed_led_repair import _pin_networks
from .schematic import blank_schematic, parse_schematic
from .schematic_drawing import render_drawing
from .spec import DesignError


REPORT = "reports/i2c-straps.json"


def normalize(proposal):
    if (not isinstance(proposal, dict) or proposal.keys() != {"ref", "address", "report_sha256"}
            or any(not isinstance(v, str) for v in proposal.values())
            or not re.fullmatch(r"[A-Z]+[1-9][0-9]*", proposal["ref"])
            or not re.fullmatch(r"0x[0-7][0-9A-Fa-f]", proposal["address"])
            or not re.fullmatch(r"[a-f0-9]{64}", proposal["report_sha256"])):
        raise DesignError("地址修订须指定实体位号、两位十六进制地址和原检查报告摘要")
    return {**proposal, "address": f"0x{int(proposal['address'], 16):02X}"}


def bind_revision(saved, *, proposal):
    if (saved.get("status") != "needs_human_review" or saved.get("failed_stage") != "review_schematic"
            or saved.get("artifacts", {}).get("i2c_straps") != REPORT or saved.get("block_queue")):
        raise DesignError("仅可复用已保存的 I²C 地址冲突检查点")
    saved["pending_address_revision"] = normalize(proposal)


def apply_moves(drawing, moves):
    if not moves:
        return drawing
    result = drawing.model_copy(deep=True)
    nets = {net.name: net for net in result.nets if net.shared}
    for move in moves:
        pin = tuple(move["endpoint"])
        old, new = nets.get(move["from"]), nets.get(move["to"])
        if (not old or not new or old is new or old.pins.count(pin) != 1 or len(old.pins) < 2
                or any(pin in n.pins for n in result.nets if n is not old)):
            raise DesignError("实例地址修订与已验收模板端点或已有供电网络不符")
        old.pins.remove(pin)
        new.pins.append(pin)
    return result


def verify_delta(base, candidate, moves):
    before, after = _pin_networks(base), _pin_networks(candidate)
    expected = {tuple(move["endpoint"]): ((move["from"], False), (move["to"], False)) for move in moves}
    actual = {p: (before.get(p), after.get(p)) for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    # In addition to named edges, refuse duplicate net names; otherwise a split could go unnoticed.
    for xml in (base, candidate):
        names = [x.get("name") for x in xml.findall("./nets/net")
                 if any(not n.get("ref", "").startswith("#") for n in x.findall("node"))]
        if len(set(names)) != len(names):
            raise DesignError("实际网表网络名重复，不能证明其余端点分组不变")
    if expected != actual:
        raise DesignError("实际网表变化与指定地址管脚不符，未替换任何图页")
    return len(after)


def plan_moves(checked, proposal, native):
    ref, desired = proposal["ref"], proposal["address"]
    matched = [hit for hit in checked["collisions"] if ref in {d["ref"] for d in hit["devices"]}]
    if len(matched) != 1 or len(matched[0]["devices"]) != 2:
        raise DesignError("实体位号未匹配一组恰含两颗器件的实际地址冲突")
    hit = matched[0]
    target = next(d for d in hit["devices"] if d["ref"] == ref)
    netmap = _pin_networks(native)
    rails = {}
    for bit, role in enumerate(("GND", "VDD")):
        pin = target["bus_and_supply_physical_pins"][role]
        name, nc = netmap[(ref, pin)]
        if not name or nc:
            raise DesignError("地址修订要求地址脚直连器件自身供电网")
        rails[bit] = name
    prior = sum(bit << i for i, bit in enumerate(target["straps"]))
    base = int(target["address_7bit"], 16) - prior
    wanted = int(desired, 16) - base
    pins = target["strap_pins_low_first"]
    if wanted == prior or not 0 <= wanted < (1 << len(pins)):
        raise DesignError("目标地址未变化或超出精确料号的可配置区间")
    moves = []
    for i, pin in enumerate(pins):
        old, new = target["straps"][i], (wanted >> i) & 1
        if old != new:
            moves.append({"endpoint": [ref, pin], "from": rails[old], "to": rails[new]})
    return target, moves


def complete(state, proposal):
    from .schematic_blocks import BlockPlan, accepted_drawing, instantiated_drawing, properties

    project, snapshot, materials, tool = (state[k] for k in ("schematic_project", "snapshot", "materials", "kicad"))
    output = project.output
    prior = (output / REPORT).read_bytes()
    if sha256(prior).hexdigest() != proposal["report_sha256"]:
        raise DesignError("原地址检查报告摘要不匹配")
    owners = decoupling.component_owners(snapshot, project.name)
    base = load_netlist_xml(tool.export_netlist(output / project.primary, name="before-address-revision"))
    checked = bus_straps.inspect(base, materials, owners)
    if checked != json.loads(prior):
        raise DesignError("实际网表地址检查与原检查点不匹配")
    target, moves = plan_moves(checked, proposal, base)
    file = target["sheet"].replace("\\", "/")
    plan = BlockPlan.model_validate(state["block_plan"])
    records = deepcopy(state["block_records"])
    matching = [b for b in plan.blocks if file in records[b.id].get("sheets", [])]
    if len(matching) != 1:
        raise DesignError("地址端点没有唯一功能块归属")
    block = matching[0]
    record = records[block.id]
    pages = [page for page in snapshot.pages if page.file.as_posix() == file]
    draft = accepted_drawing(output, block, record)
    original = snapshot.files[Path(file)]
    path = output / file
    if (len(pages) != 1 or not draft or record.get("design_revision") or record.get("rail_revision")
            or record.get("instance_strap_moves", {}).get(file)
            or sha256(original.source.encode()).hexdigest() != record.get("sheet_digests", {}).get(file)
            or path.is_symlink() or path.read_text(encoding="utf-8-sig") != original.source):
        raise DesignError("实体图页未匹配原封签或已有实例地址修订，未改动")
    page = pages[0]
    refs = record["references"][file]
    expanded = instantiated_drawing(draft, block, record["sheets"].index(file), refs)
    candidate = apply_moves(expanded, moves)
    tree = sexp.parse(blank_schematic(f"{project.name}/{Path(file).stem}").source)
    sexp.set_child(tree, "uuid", original.root_id)
    title = sexp.child(sexp.parse(original.source), "title_block")
    if title:
        tree.append(title)
    rendered = materials.embed(render_drawing(parse_schematic(sexp.dumps(tree)), project.name, candidate,
        materials, instance=page.instance_path, reference_labels={v: k for k, v in refs.items()}))
    result = project.snapshot({Path(file): rendered})
    if result.pages != snapshot.pages:
        raise DesignError("实例路径或图页意外改变")

    def fixed_components(sch):
        return sorted((properties(s).get("Reference", ""), str(sexp.child(s, "at")),
                       str(sexp.child(s, "unit")), properties(s).get("LCSC Part"),
                       properties(s).get("Footprint"), properties(s).get("Value"))
            for s in sexp.children(sexp.parse(sch.source), "symbol")
            if sexp.child(s, "lib_id")[1] != "power:PWR_FLAG")

    if fixed_components(original) != fixed_components(rendered):
        raise DesignError("地址修订改变器件标识、参数或放置，未替换图页")
    with TemporaryDirectory(prefix=".address-proof-", dir=output) as directory:
        root = Path(directory)
        for name, sheet in result.files.items():
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(sheet.source, encoding="utf-8")
        native = KiCad(tool.executable, root, tool.library_root)
        candidate_xml = load_netlist_xml(native.export_netlist(root / project.primary, name="candidate"))
        count = verify_delta(base, candidate_xml, moves)
        verified = bus_straps.inspect(candidate_xml, materials, owners)
    changed_ref = proposal["ref"]
    if ([d["address_7bit"] for d in verified["devices"] if d["ref"] == changed_ref] != [proposal["address"]]
            or [h for h in verified["collisions"] if any(d["ref"] == changed_ref for d in h["devices"])]
            or [d for d in checked["devices"] if d["ref"] != changed_ref]
                != [d for d in verified["devices"] if d["ref"] != changed_ref]):
        raise DesignError("目标地址未实现或仍冲突，或其他总线器件发生改变")
    if path.read_text(encoding="utf-8-sig") != original.source:
        raise DesignError("图页在核验期间被修改，拒绝覆盖")
    report = f"reports/i2c-address-revision-{changed_ref.lower()}.json"
    audit = {"snapshot_report_sha256": proposal["report_sha256"], "sheet": file, "device": target,
             "new_address": proposal["address"], "moves": moves, "native_endpoint_count": count,
             "after": verified}
    temp = (output / report).with_suffix(".json.tmp")
    temp.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        project.write_schematic(Path(file), rendered)
        temp.replace(output / report)
    except Exception:
        if path.read_text(encoding="utf-8-sig") != original.source:
            project.write_schematic(Path(file), original)
        raise
    record.setdefault("instance_strap_moves", {})[file] = moves
    record["sheet_digests"][file] = sha256(rendered.source.encode()).hexdigest()
    return result, records, report
