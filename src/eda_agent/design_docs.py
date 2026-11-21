import re
from html import escape
from importlib.resources import files
from pathlib import Path
from urllib.parse import quote

from . import sexp
from .design_plan import DesignProposal
from .materials import LCSC_FIELD, MaterialLibrary, properties
from .spec import BoardRules, DesignError, Point


REQUIREMENTS = "design_requirements.md"
PROPOSAL = "design_proposal.md"
PLACEHOLDER = re.compile(r"\{\{\s*([^{}\r\n]+?)\s*\}\}")
COMMON_FIELDS = {"project", "scope", "board_constraints", "acceptance", "requested_work", "source_schematic"}
TEMPLATE_FIELDS = {
    REQUIREMENTS: COMMON_FIELDS,
    PROPOSAL: COMMON_FIELDS | {"requirements_link", "schematic_plan", "component_table", "pcb_plan", "erc_plan",
                              "module_circuits", "critical_connections",
                              "schematic_link", "netlist_link", "design_changes", "net_table", "erc_result"},
}


def load_templates(directory: Path | None) -> dict[str, str]:
    if directory is not None:
        if not directory.is_dir():
            raise DesignError(f"template directory does not exist: {directory}")
        if not any((directory / name).is_file() for name in TEMPLATE_FIELDS):
            raise DesignError(f"template directory must contain {REQUIREMENTS} or {PROPOSAL}")
    defaults = files("eda_agent").joinpath("templates")
    templates = {}
    for name, fields in TEMPLATE_FIELDS.items():
        override = directory / name if directory is not None else None
        template = override if override is not None and override.is_file() else defaults.joinpath(name)
        content = template.read_text(encoding="utf-8-sig")
        if not content.strip():
            raise DesignError(f"design document template is empty: {template}")
        unknown = {match.group(1) for match in PLACEHOLDER.finditer(content)} - fields
        if unknown:
            raise DesignError(f"unknown placeholders in {template}: {', '.join(sorted(unknown))}")
        templates[name] = content
    return templates


def write_document(path: Path, template: str, values: dict[str, str]) -> None:
    content = PLACEHOLDER.sub(lambda match: values[match.group(1)], template)
    path.write_text(content, encoding="utf-8")


def markdown_text(value: str) -> str:
    return re.sub(r"([\\`*_[\]|])", r"\\\1", escape(" ".join(value.splitlines()), quote=False))


def quote_block(value: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in value.splitlines())


def common_fields(project: str, schematic_only: bool, rules: BoardRules,
                  placements: dict[str, tuple[Point, int]]) -> dict[str, str]:
    fields = {
        "project": markdown_text(project),
        "scope": "KiCad 原理图、网表和 ERC 报告。",
        "board_constraints": "本次交付范围为原理图。",
        "acceptance": "- 所有实体器件和封装通过立创商城来源核查。\n- KiCad ERC 未发现错误或警告。",
    }
    if schematic_only:
        return fields
    constraints = [
        f"- 矩形双层 PCB，板框 {rules.width:g} × {rules.height:g} mm。",
        f"- 线宽 {rules.track_width:g} mm，铜间距 {rules.clearance:g} mm，铜到板边 {rules.edge_clearance:g} mm。",
        f"- 贯通孔外径 {rules.via_diameter:g} mm，钻径 {rules.via_drill:g} mm。",
    ]
    constraints.extend(f"- {markdown_text(ref)} 固定在 ({x:g}, {y:g}) mm，旋转 {angle}°。"
                       for ref, ((x, y), angle) in placements.items())
    fields.update({
        "scope": "KiCad 原理图、双层 PCB、网表、ERC 和 DRC 报告。",
        "board_constraints": "\n".join(constraints),
        "acceptance": fields["acceptance"] + "\n- KiCad DRC 与原理图一致性检查未发现错误或警告，网络全部布通。",
    })
    return fields


def source_components(sources: list[str]) -> str:
    symbols = [symbol for source in sources for symbol in sexp.children(sexp.parse(source), "symbol")]
    if not symbols:
        return "按设计需求选定立创商城器件，并从同一料号导入符号和封装。"
    rows = ["以下为输入原理图的器件字段，设计任务涉及的器件按需求更新。", "",
            "| 位号 | 值 | 立创料号 | 封装 |", "| --- | --- | --- | --- |"]
    for symbol in symbols:
        fields = properties(symbol)
        cells = (markdown_text(str(fields.get(key, ""))) or "—" for key in ("Reference", "Value", LCSC_FIELD, "Footprint"))
        rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def plan_document_fields(plan: DesignProposal, materials: MaterialLibrary) -> dict[str, str]:
    components = ["| 位号 | 型号 | 立创料号 | 原理图值 | KiCad 符号 | 封装 | 选型依据 |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
    for component in plan.components:
        part = materials.parts[component.lcsc_part]
        cells = (component.ref, part.mpn, part.code, component.value, part.symbol_id, part.footprint_id, component.reason)
        components.append("| " + " | ".join(markdown_text(cell) or "—" for cell in cells) + " |")
    modules = []
    for module in plan.modules:
        refs = markdown_text(", ".join(module.component_refs))
        modules.extend([f"**{markdown_text(module.name)}**（{refs}）", markdown_text(module.circuit)])
    connections = ["| 网络 | 引脚连接 | 用途 |", "| --- | --- | --- |"]
    for net in plan.critical_connections:
        pins = ", ".join(f"{endpoint.ref}.{endpoint.pin}" for endpoint in net.endpoints)
        cells = (net.name, pins, net.purpose)
        connections.append("| " + " | ".join(map(markdown_text, cells)) + " |")
    return {"schematic_plan": markdown_text(plan.summary), "component_table": "\n".join(components),
            "module_circuits": "\n\n".join(modules), "critical_connections": "\n".join(connections)}


def complete_plan_template(template: str) -> str:
    present = {match.group(1) for match in PLACEHOLDER.finditer(template)}
    if "net_table" in present:
        present.add("critical_connections")
    sections = (("component_table", "器件选型"), ("module_circuits", "模块电路方案"),
                ("critical_connections", "关键连接"))
    return template + "".join(f"\n\n## {heading}\n\n{{{{ {key} }}}}\n" for key, heading in sections if key not in present)


def artifact_link(label: str, path: str) -> str:
    return f"[{label}]({quote(path)})"
