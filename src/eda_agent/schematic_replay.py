"""Re-render proven legacy templates without changing a single component or intended connection."""

import shutil
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from . import pin_contracts, sexp
from .kicad import KiCad
from .net_partition import exported_partition_findings
from .schematic_blocks import BlockPlan, accepted_drawing, commit_block
from .schematic_drawing import _sch_units
from .spec import DesignError


RENDERER_REVISION = 2  # v1 used fixed 5.08 mm stubs, even when neighboring labels touched.


def legacy_blocks(state: dict) -> set[str]:
    if (state.get("block_queue") or not state.get("block_plan") or state["inputs"].schematic is not None
            or state["inputs"].layout_only):
        return set()
    return {key for key, row in state.get("block_records", {}).items()
            if row.get("sheets") and row.get("drawing_digest") and row.get("renderer_revision", 1) < RENDERER_REVISION}


def _fixed_objects(source: str) -> list:
    """Hold everything fixed except stub geometry, associated labels and power-flag positions."""
    tree = sexp.parse(source)
    # The updated renderer rounds the pin offsets to KiCad schematic units.
    # Even a half-unit tie can shift rounding at negative offsets. The exported
    # partition below still has to prove that every actual pin remains attached.
    anchors = [sexp.child(item, "at") for item in sexp.children(tree, "no_connect")]
    for wire in sexp.children(tree, "wire"):
        points = sexp.children(sexp.child(wire, "pts"), "xy")
        if len(points) != 2:
            raise DesignError("旧图页含非标准引线，不能自动重渲染")
        anchors.append(points[0])
        points[1][1:3] = []
    for anchor in anchors:
        anchor[1:3] = [_sch_units(v) for v in anchor[1:3]]
    moved = sexp.children(tree, "label") + sexp.children(tree, "global_label")
    for symbol in sexp.children(tree, "symbol"):
        if sexp.child(symbol, "lib_id")[1] == "power:PWR_FLAG":
            moved.extend([symbol, *sexp.children(symbol, "property")])
    for item in moved:
        if at := sexp.child(item, "at"):
            at[1:3] = []
    return tree


def _publish(project, stage, original, changed: list[Path]) -> None:
    """Use same-volume replacements, retaining rollback copies until all pages succeed."""
    backups = {}
    for file in changed:
        target = project.output / file
        if (target.is_symlink() or not target.resolve().is_relative_to(project.output.resolve())
                or target.read_text(encoding="utf-8-sig") != original.files[file].source):
            raise DesignError(f"{file} 与检查点不一致，拒绝覆盖")
        backup = stage.output / ".before" / file
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(target, backup)
        backups[file] = backup
    written = []
    try:
        for file in changed:
            target = project.output / file
            if target.read_bytes() != backups[file].read_bytes():
                raise DesignError(f"{file} 在重渲染期间被修改，拒绝覆盖")
            (stage.output / file).replace(target)
            written.append(file)
    except BaseException:
        for file in reversed(written):
            backups[file].replace(project.output / file)
        raise


def replay_geometry(state: dict) -> dict:
    """Stage all changed pages together. A draft error goes through ordinary targeted repair first."""
    pending = legacy_blocks(state)
    if not pending:
        return {}
    project, original, materials = state["schematic_project"], state["snapshot"], state["materials"]
    plan = BlockPlan.model_validate(state["block_plan"])
    records = dict(state["block_records"])
    progress = state["inputs"].review_progress
    eligible = []
    for block in plan.blocks:
        if block.id not in pending:
            continue
        row = records[block.id]
        drawing = accepted_drawing(project.output, block, row)
        files = row["sheets"]
        hashes = row.get("sheet_digests", {})
        if (not drawing or len(files) != block.copies or set(files) != hashes.keys()
                or any(Path(f) not in original.files or
                       sha256(original.files[Path(f)].source.encode()).hexdigest() != hashes[f] for f in files)):
            if progress:
                progress(f"{block.id} · 草稿或图页摘要不匹配，保留原页，不自动重渲染")
            continue
        if any(check["errors"] for check in pin_contracts.check_drawing(drawing, materials).values()):
            return {}  # review_schematic identifies and queues just this electrical correction.
        eligible.append((block, drawing))
    if not eligible:
        return {}
    if progress:
        progress(f"按已核验回执在临时工程重放 {len(eligible)} 个旧功能块，保留器件、位号及网络")
    with TemporaryDirectory(prefix=".redraw-", dir=project.output) as directory:
        stage = replace(project, output=Path(directory))
        for path, page in original.files.items():
            stage.write_schematic(path, page)
        pro = project.primary.with_suffix(".kicad_pro")
        if (project.output / pro).is_file():
            shutil.copyfile(project.output / pro, stage.output / pro)
        snapshot, changed = original, []
        for block, drawing in eligible:
            old = records[block.id]
            snapshot, refs = commit_block(stage, snapshot, plan, block, drawing, materials,
                                          previous_refs=old["references"], instance_strap_moves=old.get("instance_strap_moves"))
            if refs != old["references"] or list(refs) != old["sheets"] or snapshot.pages != original.pages:
                raise DesignError(f"{block.id} 的实际位号、图页或实例路径改变，未替换原图")
            hashes, updated = {}, []
            for file in old["sheets"]:
                path = Path(file)
                before, after = original.files[path].source, snapshot.files[path].source
                hashes[file] = sha256(after.encode()).hexdigest()
                if before == after:
                    continue
                if _fixed_objects(before) != _fixed_objects(after):
                    raise DesignError(f"{file} 出现超出引线几何范围的变化，未替换原图")
                changed.append(path)
                updated.append(file)
            records[block.id] = {**old, "renderer_revision": RENDERER_REVISION, "sheet_digests": hashes,
                                 "geometry_replay": {"previous_sheet_digests": old["sheet_digests"],
                                                     "changed_sheets": updated}}
        if not changed:
            return {"block_records": records}
        # Keep all untouched sheets byte-identical, including the original root.
        snapshot = project.snapshot({**original.files, **{path: snapshot.files[path] for path in changed}})
        for path in original.files.keys() - set(changed):
            stage.write_schematic(path, original.files[path])
        kicad = state["kicad"]
        tool = KiCad(kicad.executable, stage.output, kicad.library_root)
        xml = tool.export_netlist(stage.output / stage.primary, name="geometry-replay")
        trial = {**state, "snapshot": snapshot, "block_records": records}
        issues = exported_partition_findings(trial, xml)
        checks = pin_contracts.check_export(project, snapshot, materials, xml)
        reasons = [message for _, message, _ in issues]
        reasons.extend(pin_contracts.finding(check) for check in checks.values() if check["errors"])
        if reasons:
            raise DesignError("重渲染临时网表未通过，原图保持不变：" + "；".join(reasons[:8]))
        _publish(project, stage, original, changed)
    if progress:
        progress(f"临时网表已按真实端点、未连接标记和器件引脚表核验，仅更新 {len(changed)} 张图页的引线几何")
    return {"block_records": records, "snapshot": snapshot, "erc": None, "schematic_review": None}
