"""Prove a narrow set of electrical metadata corrections without editing a circuit.

An imported power input does not justify a flag. Follow an actual converter
through one approved DC link, or identify a regulator capacitor / active output
from its manufacturer pin table. Unknown topologies stay in ordinary ERC.
"""

import json
import re
import shutil
from collections import Counter, defaultdict
from copy import copy
from dataclasses import replace
from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory

from . import pin_contracts, sexp
from .kicad import KiCad
from .materials import LCSC_FIELD, pin_signature, properties
from .net_partition import exported_partition_findings
from .schematic_blocks import (BlockPlan, BlockReply, accepted_drawing, commit_block, drawing_digest,
                               drawing_report, review_block_drawings, write_block_report)
from .schematic_drawing import symbol_pins
from .spec import DesignError


MCU, VCAP, BEAD, LDO = "C28730", "C377773", "C14709", "C6186"
BUCK, COIL, PUMP, AMP, REF = "C5219334", "C2041333", "C11338", "C24460", "C11341"
ADCS = {"C575544", "C1543171"}
CAPS = {VCAP: "CL21A225KBQNNNE", "C116808": "1210B106K500NT", "C14663": "CC0603KRX7R9BB104",
        "C45783": "CL21A226MAQNNNE", "C559769": "CC0603KRX7R9BB105", "C100042": "CC0603KRX7R9BB103"}
DEVICES = {
    **{code: (mpn, 2) for code, mpn in CAPS.items()},
    "C3656802": ("74HCT4051PW-Q100118", 16),
    MCU: ("STM32F407VET6", 100), BEAD: ("BLM18PG121SN1D", 2),
    LDO: ("AMS1117-3.3", 4), BUCK: ("LMR38020FSDDAR", 9), COIL: ("SRR1260-150M", 2),
    PUMP: ("TPS60403DBVR", 5), AMP: ("OPA2277UA/2K5", 8), REF: ("REF5025AIDR", 8),
    "C575544": ("ADS8588SIPMR", 64), "C1543171": ("ADS8588SIPM", 64), "C110074": ("OPA2192IDR", 8),
}
SOURCES = {
    "ST DS8626 Rev 12 §3.16, Tables 8,16, Fig 21": "https://www.st.com/resource/en/datasheet/stm32f407ve.pdf",
    **{mpn: f"https://www.lcsc.com/product-detail/{code}.html" for code, mpn in CAPS.items()},
    "Nexperia 74HCT4051-Q100 §6": "https://assets.nexperia.com/documents/data-sheet/74HC_HCT4051_Q100.pdf",
    "Murata BLM18PG121SN1D": "https://www.lcsc.com/product-detail/C14709.html",
    "Bourns SRR1260-150M": "https://www.lcsc.com/product-detail/C2041333.html",
    "AMS1117 SOT-223 p1": "https://datasheet.lcsc.com/datasheet/pdf/e6935943fc6b1bbf350a1a0f3e90dc4a.pdf?productCode=C6186",
    "TI SNVSC40E Table 6-1": "https://www.ti.com/lit/ds/symlink/lmr38020.pdf",
    "TI SLVS324C Table 6-1": "https://www.ti.com/lit/ds/symlink/tps60403.pdf",
    "TI SBOS079C Table 5-2": "https://www.ti.com/lit/ds/symlink/opa2277.pdf",
    "TI SBOS410O Table 5-1": "https://www.ti.com/lit/ds/symlink/ref50.pdf",
    "TI SBAS642A §8.3.8.2": "https://www.ti.com/lit/ds/symlink/ads8588s.pdf",
    "TI SBOS620E §5": "https://www.ti.com/lit/ds/symlink/opa2192.pdf",
}
GND = ("", "GND")


def _require(ok, why):
    if not ok:
        raise DesignError(why)


def _identity(part, code):
    if not part or part.code != code or code not in DEVICES:
        return False
    mpn, count = DEVICES[code]
    pins = Counter(p[-1] for p in pin_signature(part.symbol).elements())
    pads = Counter(p[1] for p in part.footprint_geometry.elements() if str(p[0]) == "pad" and p[1])
    return (part.mpn.upper() == mpn and properties(part.symbol).get(LCSC_FIELD) == code
            and pins == pads == Counter(map(str, range(1, count+1))))


class _Circuit:
    def __init__(self, pages, materials):
        self.parts, self.owner, self.nets, self.flags = {}, {}, {}, defaultdict(list)
        self.groups = defaultdict(set)
        for file, page in pages.items():
            for placement in page["placements"]:
                ref = placement["ref"]
                self.parts[ref] = materials.parts[placement["part"]]
                self.owner[ref] = file
            for n in page["nets"]:
                key = ("" if n["shared"] else file, n["name"])
                if n["name"] in page["power_flags"]:
                    self.flags[key].append(file)
                for ep in map(tuple, n["pins"]):
                    self.groups[key].add(ep)
                    self.nets[ep] = key
        self.codes = {ref: p.code for ref, p in self.parts.items() if _identity(p, p.code)}
        self.actions = []

    def bridges(self, code, dest):
        for ref, other in self.groups[dest]:
            if self.codes.get(ref) == code:
                source = self.nets.get((ref, "2" if other == "1" else "1"))
                if source and source not in {dest, GND}:
                    yield ref, source

    def capacitor(self, ref, pin):
        return (self.codes.get(ref) in CAPS and self.nets.get((ref, "2" if pin == "1" else "1")) == GND)

    def action(self, kind, ref, pins, evidence):
        group = self.nets[ref, pins[0]]
        if kind == "filtered_supply" and any(a["action"] == kind and self.nets[a["ref"], a["pins"][0]] == group
                                             for a in self.actions):
            return
        self.actions.append(dict(action=kind, file=self.owner[ref], ref=ref, pins=pins,
                                 network=group[1], evidence=evidence))

    def vcap(self, ref):
        # LQFP100 has no BYPASS_REG. Both regulator outputs require separate capacitors.
        roles = {p["number"]: p for p in symbol_pins(self.parts[ref])}
        caps = {}
        for i, pin in enumerate(("49", "73"), 1):
            p = roles[pin]
            key = self.nets.get((ref, pin))
            if (not key or not key[0] or self.flags[key] or len(self.groups[key]) != 2 or
                    not re.fullmatch(rf"VCAP_?{i}", p["name"].upper()) or p["type"] not in {"power_in", "power_out"}):
                return False
            (cap, contact), = self.groups[key] - {(ref, pin)}
            if self.codes.get(cap) != VCAP or not self.capacitor(cap, contact):
                return False
            caps[pin] = cap
        if len(set(caps.values())) != 2 or self.nets.get((ref, "99")) != GND:
            return False
        for pin, cap in caps.items():
            if roles[pin]["type"] == "power_in":
                self.action("vcap_output", ref, [pin], f"{ref}.{pin} → {cap} 2.2 µF → GND；内部稳压器独立输出")
        return True

    def buck(self, supply):
        if not supply or supply[0] or len(self.flags[supply]) != 1:
            return None
        paths = []
        for coil, sw in self.bridges(COIL, supply):
            for u, pin in self.groups[sw]:
                if (pin == "8" and self.codes.get(u) == BUCK and sw[0]
                        and self.nets.get((u, "2")) == ("", "VIN_24V")
                        and self.nets.get((u, "1")) == self.nets.get((u, "9")) == GND
                        and self.nets.get((u, "3")) == ("", "VIN_24V") and self.flags["", "VIN_24V"]
                        and supply == ("", "+5V")):
                    paths.append(f"{u}.8 SW → {coil} → {supply[1]}")
        return paths[0] if len(paths) == 1 else None

    def filtered(self, ref, pins, vdda):
        output = self.nets.get((ref, pins[0]))
        if not output or output == GND or self.flags[output] or any(self.nets.get((ref, p)) != output for p in pins):
            return
        links = list(self.bridges(BEAD, output))
        if len(links) != 1:
            return
        bead, source = links[0]
        allowed = {MCU: {"21", "22"}} if vdda else {
            PUMP: {"2"}, REF: {"2"}, AMP: {"8"}, "C110074": {"8"}, "C3656802": {"16"},
            **{c: {"1", "37", "38", "48"} for c in ADCS}}
        for r, p in self.groups[output]:
            if r == bead or self.capacitor(r, p):
                continue
            if p not in allowed.get(self.codes.get(r), ()):
                return
        if vdda:
            refs = [u for u, pin in self.groups[source] if self.codes.get(u) == LDO and pin == "2"
                    and self.nets.get((u, "4")) == source and self.nets.get((u, "1")) == GND
                    and self.buck(self.nets.get((u, "3")))]
            if (len(refs) != 1 or source != self.nets.get((ref, "50")) or self.nets.get((ref, "20")) != GND
                    or self.nets.get((ref, "99")) != GND or not output[0]):
                return
            path = f"{refs[0]}.2 VOUT → {source[1]}"
            caps = {self.codes.get(r) for r, p in self.groups[output] if self.capacitor(r, p)}
            if "C100042" in caps and "C14663" not in caps:
                path += "（当前 10 nF 不能替代图21 的 100 nF，需另核去耦）"
        else:
            path = self.buck(source)
            if not path or self.nets.get((ref, "4")) != GND:
                return
        self.action("filtered_supply", ref, pins, f"{path} → {bead} → {output[1]}")

    def follower(self, ref):
        out, vin = self.nets.get((ref, "1")), self.nets.get((ref, "3"))
        if (not out or not vin or len({out, vin, GND, self.nets.get((ref, "8"))}) != 4
                or self.flags[out] != [self.owner[ref]] or self.nets.get((ref, "2")) != out
                or self.nets.get((ref, "4")) != GND or (ref, "8") not in self.nets):
            return
        sources = [u for u, p in self.groups[vin] if self.codes.get(u) == REF and p == "6"
                   and self.nets.get((u, "4")) == GND and self.nets.get((u, "2")) == self.nets[ref, "8"]]
        if len(sources) != 1:
            return
        for r, p in self.groups[out]:
            if (r == ref and p in {"1", "2", "5"}) or self.capacitor(r, p):
                continue
            if not (self.codes.get(r) in ADCS and p == "42" and self.nets.get((r, "34")) == GND
                    and self.nets.get((r, "2")) == GND):
                return  # REFSEL high would turn this supposed load into a second source.
        self.action("remove_flag", ref, ["1"], f"{sources[0]}.6 → {ref}.3；{ref}.1 OUTA 回接 .2，已有真实驱动")

    def proposals(self):
        mcus = [r for r, p in self.parts.items() if p.code == MCU]
        verified = len(mcus) == 1 and self.codes.get(mcus[0]) == MCU
        vcap_ok = verified and self.vcap(mcus[0])
        if any((self.parts[r].revision_report or "").startswith("reports/erc-reconciliation-") for r in mcus):
            _require(vcap_ok, "已核验的 VCAP 独立去耦拓扑发生变化，不能沿用原引脚角色")
        if verified:
            self.filtered(mcus[0], ["21", "22"], True)
        for ref, code in self.codes.items():
            if code == PUMP:
                self.filtered(ref, ["2"], False)
            if code == AMP:
                self.follower(ref)
        return self.actions


def _issues(snapshot, path):
    report = json.loads(path.read_text(encoding="utf-8-sig"))
    _require({s["uuid_path"].rstrip("/") for s in report["sheets"]} == {p.instance_path for p in snapshot.pages},
             "ERC 未覆盖全部原始实例")
    return [(s["uuid_path"], hit) for s in report["sheets"] for hit in s["violations"]]


def _fingerprints(issues):
    # KiCad may regenerate a virtual flag pin UUID. Its symbol, text and location are stable.
    def identity(item):
        return json.dumps({k: v for k, v in item.items() if k != "uuid" or "#FLG" not in item.get("description", "")},
                          sort_keys=True)
    return Counter((path, h["severity"], h["type"], h.get("description"), tuple(sorted(map(identity, h["items"]))))
                   for path, h in issues)


def _match(state, actions, issues):
    """Only an actual blocking KiCad diagnostic at the exact proposed pin authorizes an edit."""
    original = state["snapshot"]
    unmatched, approved = list(issues), []
    for change in actions:
        sheet = original.files[Path(change["file"])]
        tree = sexp.parse(sheet.source)
        refs = [s for s in sexp.children(tree, "symbol") if properties(s).get("Reference") == change["ref"]]
        pins = {str(sexp.child(p, "uuid")[1]) for s in refs for p in sexp.children(s, "pin")
                if str(p[1]) in change["pins"]}
        flag = sexp.uid(state["schematic_project"].name, sheet.root_id, change["network"], "power-flag")
        label = f"#FLG{int(flag[:8], 16):010d}"
        remove = change["action"] == "remove_flag"
        matches = [(path, h) for path, h in unmatched if h["severity"] == "error"
                   and h["type"] == ("pin_to_pin" if remove else "power_pin_not_driven")
                   and any(i.get("uuid") in pins for i in h["items"])
                   and (not remove or (len(h["items"]) == 2 and any(label in i.get("description", "")
                                                                    for i in h["items"])))]
        if len(matches) == 1:
            unmatched.remove(matches[0])
            approved.append({**change, "diagnostic": matches[0][1]})
    return approved, unmatched


def _set_roles(symbol, pins, role):
    changed = []
    for unit in sexp.children(symbol, "symbol"):
        for item in sexp.children(unit, "pin"):
            number = sexp.child(item, "number")[1]
            if number in pins:
                item[1] = sexp.Symbol(role)
                changed.append(number)
    _require(Counter(changed) == Counter(pins), "VCAP 原始引脚号不唯一")


def _review_symbol(state, materials, stage, actions, audit, report):
    part = materials.parts[MCU]
    pins = [a["pins"][0] for a in actions if a["action"] == "vcap_output"]
    raw = part.symbol_path
    _require(raw.resolve().is_relative_to(state["inputs"].output.resolve()) and not raw.is_symlink(),
             "只能修订工程内的符号副本")
    lib = sexp.read(raw)
    symbol, = sexp.children(lib, "symbol")
    _require(symbol == part.symbol, "工程库 MCU 与导入记录不符")
    _set_roles(symbol, pins, "power_out")
    file = Path("libraries/reviewed") / Path(report).stem / raw.name
    target = stage / file
    target.parent.mkdir(parents=True, exist_ok=True)
    sexp.write(target, lib)
    audit["symbol"] = dict(original=raw.relative_to(state["inputs"].output).as_posix(),
                           original_sha256=sha256(raw.read_bytes()).hexdigest(), reviewed=file.as_posix(),
                           reviewed_sha256=sha256(target.read_bytes()).hexdigest(),
                           previous_revision=part.revision_report, pins=pins, before="power_in", after="power_out")
    materials.parts[MCU] = replace(part, symbol_path=target, symbol=symbol, revision_report=report)
    materials.register(materials.parts[MCU])
    return file


def _physical(page, materials, changes, project):
    tree = sexp.parse(page.source)
    defs = sexp.child(tree, "lib_symbols")
    authorized = {sexp.uid(project, page.root_id, a["network"], "power-flag")
                  for a in changes if a["action"] != "vcap_output"}
    for item in sexp.children(tree, "symbol"):
        if (sexp.child(item, "lib_id")[1] == "power:PWR_FLAG" and
                str(sexp.child(item, "uuid")[1]) in authorized):
            tree.remove(item)
    for symbol in sexp.children(defs, "symbol"):
        if symbol[1] == "power:PWR_FLAG":
            defs.remove(symbol)
        elif MCU in materials.parts and symbol[1] == materials.parts[MCU].symbol_id:
            _set_roles(symbol, [a["pins"][0] for a in changes if a["action"] == "vcap_output"], "power_in")
    return tree


def _tables(library, snapshot, directory):
    pages = snapshot.files.values()
    library.write_symbol_table(directory, tuple(dict.fromkeys(n for p in pages for n in p.library_ids)))
    library.write_footprint_references(directory, tuple(dict.fromkeys(n for p in pages for n in p.footprint_ids)))


def _publish(state, stage, materials, records, snapshot, files):
    """Replace only verified pages, new receipts and library metadata as a unit."""
    output, backups, written = state["inputs"].output, {}, []
    for file, page in state["snapshot"].files.items():
        path = output / file
        _require(not path.is_symlink() and path.resolve().is_relative_to(output.resolve()) and
                 path.read_text(encoding="utf-8-sig") == page.source, f"{file} 已变更，不覆盖")
    tables = [Path("sym-lib-table"), Path("fp-lib-table"), Path("reports/schematic-blocks.json")]
    for file in [*files, *tables]:
        path = output / file
        _require(not path.is_symlink() and path.resolve().is_relative_to(output.resolve()), f"不安全的路径：{file}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            _require(file in state["snapshot"].files or file in tables, f"{file} 已存在，不能覆盖")
            backup = stage / ".rollback" / file
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, backup)
            backups[file] = backup
    try:
        for file in files:
            path = output / file
            _require(path.read_bytes() == backups[file].read_bytes() if file in backups else not path.exists(),
                     f"{file} 在核验过程中改变")
            (stage / file).replace(path)
            written.append(file)
        written.extend(tables)
        _tables(materials.library, snapshot, output)
        write_block_report(output, state["block_plan"], records, None, state["schematic_design"]["materials"])
    except BaseException:
        for file in reversed(written):
            if file in backups:
                backups[file].replace(output / file)
            else:
                (output / file).unlink(missing_ok=True)
        raise


def _validate(state, tool, path, name):
    xml = tool.export_netlist(path, name=name)
    errors = [m for _, m, _ in exported_partition_findings(state, xml)]
    checks = pin_contracts.check_export(state["schematic_project"], state["snapshot"], state["materials"], xml)
    errors.extend(pin_contracts.finding(c) for c in checks.values() if c["errors"])
    _require(not errors, "实际端点与已核验回执不符，不改 ERC 元数据：" + "；".join(errors[:3]))
    return sha256(xml.read_bytes()).hexdigest()


def _next_audit(output, snapshot, approved):
    """Use physical generation evidence; even identical replays never replace history."""
    proof = {"changes": approved, "source_digests": {
        file.as_posix(): sha256(sheet.source.encode("utf-8")).hexdigest()
        for file, sheet in snapshot.files.items()}}
    fingerprint = sha256(json.dumps(proof, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    for attempt in count(1):
        stem = f"erc-reconciliation-{fingerprint}" + (f"-{attempt:02d}" if attempt > 1 else "")
        candidate = Path("reports") / f"{stem}.json"
        path = output / candidate
        if not path.exists() and not path.is_symlink():
            return candidate.as_posix(), proof["source_digests"]


def _stage(state, stage, plan, actions):
    original, output = state["snapshot"], state["inputs"].output
    tool = KiCad(state["kicad"].executable, stage.output, state["kicad"].library_root)
    for file, page in original.files.items():
        stage.write_schematic(file, page)
    pro = stage.primary.with_suffix(".kicad_pro")
    if (output / pro).is_file():
        shutil.copyfile(output / pro, stage.output / pro)
    _tables(state["library"], original, stage.output)
    path = stage.output / stage.primary
    baseline = tool.check("erc", path)
    approved, remaining = _match(state, actions, _issues(original, stage.output / baseline.report))
    if not approved:
        return {}
    audit = dict(sources=SOURCES, changes=approved, baseline=baseline.summary(), sheets={},
                 baseline_xml=_validate(state, tool, path, "before"),
                 note="仅证实引脚角色和直流路径；不等同于负载、稳压环路或去耦达标。"
                      "DS8626 表16 每个 VCAP 需 2.2 µF、ESR < 2 Ω；图21 VDDA/VREF+ 去耦为 100 nF 加 1 µF。")
    report, audit["source_digests"] = _next_audit(output, original, approved)
    files, records = [], dict(state["block_records"])
    materials = copy(state["materials"])
    materials.parts = dict(materials.parts)
    materials.library = copy(state["library"])
    materials.library.symbol_paths = dict(materials.library.symbol_paths)
    materials.library.footprint_paths = dict(materials.library.footprint_paths)
    if any(a["action"] == "vcap_output" for a in approved):
        files.append(_review_symbol(state, materials, stage.output, approved, audit, report))
    snapshot = original
    for block in plan.blocks:
        old = records[block.id]
        changes = [a for a in approved if a["file"] in old["sheets"]]
        if not changes:
            continue
        _require(block.copies == 1 and not old.get("design_revision") and not old.get("pending_design_findings")
                 and not old.get("instance_strap_moves"),
                 "不能改动复用页或封签页的 ERC 元数据")
        file = Path(old["sheets"][0])
        drawing = accepted_drawing(output, block, old)
        _require(drawing is not None, f"{file} 原始回执已变化")
        flags = list(drawing.power_flags)
        for change in changes:
            if change["action"] == "filtered_supply":
                flags.append(change["network"])
            elif change["action"] == "remove_flag":
                flags.remove(change["network"])
        candidate = drawing.model_copy(update={"power_flags": flags})
        snapshot, refs = commit_block(stage, snapshot, plan, block, candidate, materials, previous_refs=old["references"])
        _require(refs == old["references"] and snapshot.pages == original.pages
                 and _physical(snapshot.files[file], materials, changes, stage.name)
                     == _physical(original.files[file], materials, changes, stage.name),
                 f"{file} 除标记和已核验引脚类型外还有变化，原图保持不变")
        page = next(p for p in snapshot.pages if p.file == file)
        rows = materials.audit(snapshot.files[file], page, stage.name)
        _require(rows and all(r["verdict"] == "pass" for r in rows), f"{file} 器件库验证失败")
        after = sha256(snapshot.files[file].source.encode()).hexdigest()
        row = records[block.id] = {**old, "sheet_digests": {file.as_posix(): after}, "erc_reconciliation": report,
                                   "drawing_digest": drawing_digest(candidate)}
        if flags != drawing.power_flags:
            row["erc_response"] = old.get("drawing_response") or old["drawing_attempt"]
            row["erc_receipt_tag"] = Path(report).stem.removeprefix("erc-reconciliation-")
            row["erc_markers"] = [a for a in changes if a["action"] != "vcap_output"]
            receipt = drawing_report(stage.output, block, row)
            receipt.parent.mkdir(parents=True, exist_ok=True)
            reply = BlockReply(summary="仅按实际供电路径修订 ERC 标记；器件和所有网络不变", missing_materials=[],
                               drawing=candidate)
            receipt.write_text(reply.model_dump_json(indent=2), encoding="utf-8")
            files.append(receipt.relative_to(stage.output))
        audit["sheets"][file.as_posix()] = dict(before=old["sheet_digests"][file.as_posix()], after=after,
            original_receipt=drawing_report(output, block, old).relative_to(output).as_posix(),
            original_digest=old["drawing_digest"], reviewed_digest=row["drawing_digest"])
        files.append(file)

    if stage.primary not in files:
        stage.write_schematic(stage.primary, original.files[stage.primary])
    snapshot = stage.snapshot()
    _tables(materials.library, snapshot, stage.output)
    # Retain the *original* receipts as the independent authority for every physical pin.
    audit["reviewed_xml"] = _validate({**state, "snapshot": snapshot, "materials": materials}, tool, path, "reviewed")
    after = tool.check("erc", path)
    _require(_fingerprints(_issues(snapshot, stage.output / after.report)) == _fingerprints(remaining),
             "ERC 变化超出已核验引脚；不接受新增、转移或意外消失的问题")
    audit["reviewed"] = after.summary()
    (stage.output / report).write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    files.append(Path(report))
    if "symbol" in audit:
        info = audit["symbol"]
        _require(sha256((output / info["original"]).read_bytes()).hexdigest() == info["original_sha256"],
                 "核验过程中原符号库已变化")
        materials.parts[MCU] = replace(materials.parts[MCU], symbol_path=output / info["reviewed"])
        materials.register(materials.parts[MCU])
    _publish(state, stage.output, materials, records, snapshot, files)
    if state["inputs"].review_progress:
        state["inputs"].review_progress(f"核验供电链路与引脚角色，修正 {len(approved)} 项 ERC 元数据，不改接线。{audit['note']}")
    return {"materials": materials, "library": materials.library, "block_records": records, "snapshot": snapshot,
            "erc": None, "schematic_review": None, "artifacts": {**state["artifacts"], "erc_reconciliation": report}}


def reconcile(state):
    inputs, records = state["inputs"], state.get("block_records", {})
    if (not records or state.get("block_queue") or not state.get("block_plan") or inputs.schematic is not None
            or inputs.layout_only or not ({BEAD, VCAP, AMP} & state["materials"].parts.keys())):
        return {}
    plan = BlockPlan.model_validate(state["block_plan"])
    pages = review_block_drawings(inputs.output, plan, records, state["snapshot"])
    if len(pages) != sum(b.copies for b in plan.blocks) or any(records.get(b.id, {}).get("status") != "saved"
                                                              for b in plan.blocks):
        return {}
    graph = _Circuit(pages, state["materials"])
    actions = graph.proposals()
    # Check the continued authority of prior annotations. A later redesign
    # must not inherit an old PWR_FLAG if its physical source disappeared.
    for record in records.values():
        if not record.get("erc_markers") or record.get("erc_response") != record.get("drawing_response"):
            continue
        check = _Circuit(pages, state["materials"])
        for marker in record["erc_markers"]:
            group = check.nets.get((marker["ref"], marker["pins"][0]))
            remove = marker["action"] == "remove_flag"
            _require(group and group[1] == marker["network"] and check.flags[group] == ([] if remove else [marker["file"]]),
                     "原 ERC 标记的归属或网络已改变")
            check.flags[group] = [marker["file"]] if remove else []
        eligible = check.proposals()
        for marker in record["erc_markers"]:
            _require(any(all(marker[k] == a[k] for k in ("ref", "pins", "action", "network")) for a in eligible),
                     "原 ERC 标记依赖的供电或输出拓扑已改变，不能沿用原标记")
    if not actions:
        return {}
    with TemporaryDirectory(prefix=".erc-", dir=inputs.output) as work:
        return _stage(state, replace(state["schematic_project"], output=Path(work)), plan, actions)
