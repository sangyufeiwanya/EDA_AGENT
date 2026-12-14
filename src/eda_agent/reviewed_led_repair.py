"""Apply reviewed LED pin numbers without renumbering physical footprint pads."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

from . import indicator_polarity, reviewed_documents, sexp
from .spec import DesignError


def corrected(part, row, proof):
    """Return a candidate, leaving the material and all input files untouched."""
    expected = row.get("symbol_number_repair", {})
    old_roles = expected.get("old_roles")
    new_roles = row.get("roles", {})
    if (not expected or (part.code, part.mpn) != (row.get("lcsc_part"), row.get("mpn"))
            or (proof.get("lcsc_part"), proof.get("mpn")) != (part.code, part.mpn)
            or proof.get("roles") != new_roles or proof.get("sha256") != row.get("sha256")
            or proof.get("page") != row.get("page")):
        raise DesignError("器件身份、原厂图示或复核记录与库修订不匹配")
    if sha256(part.footprint_path.read_bytes()).hexdigest() != expected.get("footprint_sha256"):
        raise DesignError("封装极性标记及版本未核对，不改动符号")
    observed = indicator_polarity._pins(part)
    physical = {indicator_polarity._diode_role(name): pin for pin, name in observed.items()}
    # An already corrected CAD export must not be reversed.
    if physical == new_roles and set(physical) == {"A", "K"}:
        return part
    actual_hash = sha256(part.symbol_path.read_bytes()).hexdigest()
    if (not isinstance(expected.get("symbol_sha256"), list)
            or actual_hash not in expected["symbol_sha256"] or physical != old_roles
            or set(physical) != {"A", "K"} or set(new_roles.values()) != set(observed)):
        raise DesignError("旧符号定义或物理脚号不在已复核的可修订范围，不自动翻转")
    symbol = deepcopy(part.symbol)
    for unit in sexp.children(symbol, "symbol"):
        for pin in sexp.children(unit, "pin"):
            number = sexp.child(pin, "number")
            name = sexp.child(pin, "name")[1]
            role = indicator_polarity._diode_role(str(name).strip().upper())
            if role not in new_roles:
                raise DesignError("符号内有非预期焊盘标记")
            number[1] = new_roles[role]
    fixed = replace(part, symbol=symbol)
    indicator_polarity.text_for(fixed, proof)
    return fixed


def reviewed_candidate(part, evidence):
    row = reviewed_documents.lookup(evidence, "indicator_pad_polarity")
    if not row or not row.get("symbol_number_repair"):
        raise DesignError("该已验收器件没有原厂图示和可复核的符号版本修订")
    proof = reviewed_documents.verify(row)
    return corrected(part, row, proof), proof


def bind_revision(saved: dict, *, proposal: dict) -> None:
    """Bind a reviewed library correction to a single accepted, pending part."""
    import re
    if (not isinstance(proposal, dict) or set(proposal) != {"block", "part"}
            or not all(isinstance(proposal[k], str) for k in proposal)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,24}", proposal["block"])
            or not re.fullmatch(r"C[1-9][0-9]*", proposal["part"])):
        raise DesignError("已验收库修订只接受当前功能块及原料号")
    block, code = proposal["block"], proposal["part"]
    record = saved.get("block_records", {}).get(block, {})
    gaps = record.get("pending_materials") or []
    evidence = saved.get("schematic_design", {}).get("materials", {}).get(code, {})
    if (saved.get("status") != "failed" or saved.get("failed_stage") != "resolve_block_materials"
            or saved.get("block_queue", [])[:1] != [block] or code not in record.get("codes", [])
            or not record.get("drawing_digest") or len(gaps) != 1 or code not in gaps[0].get("already_accepted", [])
            or gaps[0].get("mpn") != evidence.get("mpn")):
        raise DesignError("未匹配当前已保存图页中待核验的原器件，不能通过此路由改变物料")
    from types import SimpleNamespace
    part = SimpleNamespace(lcsc_part=code, mpn=evidence.get("mpn"))
    if not (row := reviewed_documents.lookup(part, "indicator_pad_polarity")) or not row.get("symbol_number_repair"):
        raise DesignError("当前料号无经复核的旧库版本与原厂物理焊盘证据")
    record["pending_reviewed_symbol_revision"] = {"part": code}


def _pin_networks(xml):
    by_pin = {}
    for net in xml.findall("./nets/net"):
        name = net.get("name")
        for node in net.findall("node"):
            ref, pin = node.get("ref"), node.get("pin")
            if not ref or ref.startswith("#"):
                continue
            if not pin or not name or (ref, pin) in by_pin:
                raise DesignError("原生网表物理位号／引脚不唯一")
            nc = "no_connect" in node.get("pintype", "").split("+")
            by_pin[ref, pin] = (None if nc else name, nc)
    if not by_pin:
        raise DesignError("原生网表没有可核对的端点")
    return by_pin


def complete(state, plan, block, record, proposal):
    """Re-render the sealed source with a new symbol and verify the whole network in scratch."""
    import json
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from .board import load_netlist_xml
    from .kicad import KiCad
    from .schematic_blocks import accepted_drawing, commit_block
    from .schematic_clearance import verify_candidate_pages

    code = proposal["part"]
    inputs, project, tool, materials = (state[k] for k in ("inputs", "schematic_project", "kicad", "materials"))
    old = materials.parts[code]
    snapshot = state["snapshot"]
    drawing = accepted_drawing(inputs.output, block, record)
    present = {f.as_posix() for f, page in snapshot.files.items() if old.symbol_id in page.library_ids}
    current = set(record.get("sheets", []))
    if (drawing is None or present != current or not current
            or not any(place.part == code for place in drawing.placements)
            or any(sha256(snapshot.files[Path(file)].source.encode("utf-8")).hexdigest()
                   != record.get("sheet_digests", {}).get(file) for file in current)):
        raise DesignError("实际图页未绑定到最后核验的图纸或还有其他引用，拒绝局部修订")
    # Internal review establishes only pin number mapping. Never change circuit topology here.
    fixed, proof = reviewed_candidate(old, SimpleNamespace(lcsc_part=old.code, mpn=old.mpn))
    if fixed is old:
        raise DesignError("原库已符合复核证据；无需修改符号，不跳过原待核验问题")
    before = _pin_networks(load_netlist_xml(tool.export_netlist(inputs.output / project.primary, name="before-symbol-proof")))
    audit = {"verified_sheets": [], "source": proof, "raw_symbol_sha256": sha256(old.symbol_path.read_bytes()).hexdigest(),
             "footprint_sha256": sha256(old.footprint_path.read_bytes()).hexdigest()}
    old_library = old.symbol_path.read_bytes()
    tree = sexp.read(old.symbol_path)
    matches = [n for n in sexp.children(tree, "symbol") if n[1] == old.symbol[1]]
    if len(matches) != 1:
        raise DesignError("工程库中不存在唯一待校正符号定义")
    tree[tree.index(matches[0])] = fixed.symbol
    slug = code.lower()
    audit_path = inputs.output / "reports" / f"reviewed-symbol-{slug}.json"
    parent = old.symbol_path.parent
    raw_archive = parent / "raw" / f"{old.symbol_path.stem}-before-reviewed-polarity.kicad_sym"
    raw_archive.parent.mkdir(parents=True, exist_ok=True)
    if raw_archive.exists() and raw_archive.read_bytes() != old_library:
        raise DesignError("历史原符号不能覆盖")
    if not raw_archive.exists():
        raw_archive.write_bytes(old_library)
    revised_bytes = sexp.dumps(tree).encode("utf-8")
    audit["revised_symbol_sha256"] = sha256(revised_bytes).hexdigest()
    staged = old.symbol_path.with_suffix(".reviewed-symbol.tmp")

    def verify(candidate, refs):
        verify_candidate_pages(tool, candidate, refs, block, drawing, audit, record.get("instance_strap_moves"))
        with TemporaryDirectory(prefix=".reviewed-symbol-", dir=inputs.output) as tmp:
            isolated = Path(tmp)
            for name, sheet in candidate.files.items():
                p = isolated / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(sheet.source, encoding="utf-8")
            probe = KiCad(tool.executable, isolated, tool.library_root)
            after = _pin_networks(load_netlist_xml(probe.export_netlist(isolated / project.primary, name="native")))
        diffs = [f"{r}.{p}" for r,p in before.keys() | after.keys() if before.get((r,p)) != after.get((r,p))]
        if diffs:
            raise DesignError("符号修订意外改变整套网表的物理端点：" + "、".join(sorted(diffs)[:8]))
        audit["native_endpoint_count"] = len(after)
        audit["changed_endpoints"] = 0

    materials.parts[code] = fixed
    old_page_bytes = {Path(f): (inputs.output / f).read_bytes() for f in current}
    old_page_bytes[project.primary] = (inputs.output / project.primary).read_bytes()
    try:
        result, refs = commit_block(project, snapshot, plan, block, drawing, materials,
                                    previous_refs=record["references"], before_write=verify, instance_strap_moves=record.get("instance_strap_moves"))
        staged.write_bytes(revised_bytes)
        staged.replace(old.symbol_path)
        audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        materials.parts[code] = old
        for path, content in old_page_bytes.items():
            relative = inputs.output / path
            if relative.read_bytes() != content:
                relative.write_bytes(content)
        if old.symbol_path.read_bytes() != old_library:
            old.symbol_path.write_bytes(old_library)
        raise
    materials.parts[code] = replace(fixed, revision_report=audit_path.relative_to(inputs.output).as_posix())
    record["sheet_digests"] = {file: sha256(result.files[Path(file)].source.encode("utf-8")).hexdigest() for file in refs}
    record["reviewed_symbol_revision"] = audit_path.relative_to(inputs.output).as_posix()
    record.setdefault("verified_led_pad_sources", {})[code] = proof
    return result, audit_path.relative_to(inputs.output).as_posix()
