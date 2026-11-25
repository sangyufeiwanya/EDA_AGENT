from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from importlib.resources import files
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree as ET

from .design_docs import markdown_text
from .spec import DesignError, TemplateError


REQUIREMENTS_DOCX = "design_requirements.docx"
PROPOSAL_DOCX = "design_proposal.docx"
TEMPLATE_NAMES = {
    REQUIREMENTS_DOCX: "R.FM000042 电路板设计需求V04.docx",
    PROPOSAL_DOCX: "R.FM000043 电路板设计方案V04.docx",
}
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
DOCUMENT_XML = "word/document.xml"
SETTINGS_XML = "word/settings.xml"
METADATA_XML = "docProps/custom.xml"


@dataclass(frozen=True)
class WordTable:
    prototype: int
    caption: str
    headings: tuple[str, ...]
    rows: list[tuple[str, ...]]
    column_weights: tuple[int, ...] = ()


@dataclass(frozen=True)
class WordSection:
    title: str
    level: int
    blocks: tuple[str | WordTable, ...] = ()


def word_template(document: str, directory: Path | None) -> Path:
    name = TEMPLATE_NAMES[document]
    if directory is not None and (override := directory / name).is_file():
        return override
    workspace_template = Path(__file__).resolve().parents[2] / "模板" / name
    if workspace_template.is_file():
        return workspace_template
    packaged = files("eda_agent").joinpath("templates", "v04", name)
    if not packaged.is_file():
        raise DesignError(f"找不到工作区 Word 模板 {name}")
    return Path(str(packaged))


def paragraph_text(element) -> str:
    return "".join(node.text or "" for node in element.iter(W + "t"))


def set_text(element, value: str) -> None:
    nodes = list(element.iter(W + "t"))
    if not nodes:
        run = ET.SubElement(element, W + "r")
        nodes = [ET.SubElement(run, W + "t")]
    nodes[0].text = value
    nodes[0].set(XML_SPACE, "preserve")
    for node in nodes[1:]:
        node.text = None


def paragraph(value: str, prototype=None, *, style: str | None = None, keep_with_next: bool = False):
    node = ET.Element(W + "p")
    if prototype is not None:
        if (properties := prototype.find(W + "pPr")) is not None:
            node.append(deepcopy(properties))
        if (properties := prototype.find(W + "r/" + W + "rPr")) is not None:
            run = ET.SubElement(node, W + "r")
            run.append(deepcopy(properties))
            ET.SubElement(run, W + "t")
    if style:
        properties = ET.SubElement(node, W + "pPr")
        ET.SubElement(properties, W + "pStyle", {W + "val": style})
    if keep_with_next:
        properties = node.find(W + "pPr")
        if properties is None:
            properties = ET.Element(W + "pPr")
            node.insert(0, properties)
        keep = properties.find(W + "keepNext")
        if keep is None:
            keep = ET.Element(W + "keepNext")
            properties.insert(1 if properties.find(W + "pStyle") is not None else 0, keep)
        keep.set(W + "val", "true")
    set_text(node, value)
    return node


def render_table(spec: WordTable, template):
    table = deepcopy(template)
    originals = table.findall(W + "tr")
    width = len(spec.headings)
    suitable = [row for row in originals if len(row.findall(W + "tc")) == width]
    if not suitable:
        raise DesignError(f"Word 模板缺少 {width} 列的 {spec.caption} 表格")
    grid = table.findall(W + "tblGrid/" + W + "gridCol")
    widths = [int(column.get(W + "w")) for column in grid]
    if spec.column_weights:
        total, weight = sum(widths), sum(spec.column_weights)
        widths = [round(total * share / weight) for share in spec.column_weights]
        for column, size in zip(grid, widths, strict=True):
            column.set(W + "w", str(size))
    body_row = next((row for row in suitable if row is not originals[0]), suitable[0])
    header = originals[0] if originals[0] in suitable else body_row
    for row in originals:
        table.remove(row)
    for index, values in enumerate([spec.headings, *spec.rows]):
        row = deepcopy(header if index == 0 else body_row)
        if (properties := row.find(W + "trPr")) is not None:
            for name in ("trHeight", "tblHeader"):
                for element in properties.findall(W + name):
                    properties.remove(element)
        if index == 0:
            if properties is None:
                properties = ET.Element(W + "trPr")
                row.insert(0, properties)
            ET.SubElement(properties, W + "tblHeader")
        for cell, value, size in zip(row.findall(W + "tc"), values, widths, strict=True):
            if (properties := cell.find(W + "tcPr")) is not None:
                for name in ("vMerge", "gridSpan"):
                    for element in properties.findall(W + name):
                        properties.remove(element)
                if (cell_width := properties.find(W + "tcW")) is not None:
                    cell_width.set(W + "w", str(size))
                    cell_width.set(W + "type", "dxa")
                borders = properties.find(W + "tcBorders")
                if borders is not None:
                    for direction in ("tl2br", "tr2bl"):
                        if (diagonal := borders.find(W + direction)) is not None:
                            borders.remove(diagonal)
            paragraphs = cell.findall(W + "p")
            content = paragraph(value, paragraphs[0] if paragraphs else None, keep_with_next=index == 0)
            run = content.find(W + "r")
            if (properties := run.find(W + "rPr")) is None:
                properties = ET.Element(W + "rPr")
                run.insert(0, properties)
            for name in ("color", "i", "iCs", "b"):
                for formatting in properties.findall(W + name):
                    properties.remove(formatting)
            if index == 0:
                ET.SubElement(properties, W + "b")
            ET.SubElement(properties, W + "color", {W + "val": "000000"})
            cell.append(content)
            for old in paragraphs:
                cell.remove(old)
        table.append(row)
    return table


def refresh_contents(body, sections: list[WordSection]) -> None:
    toc = body.find(W + "sdt/" + W + "sdtContent")
    if toc is None or len(toc) < 2:
        raise DesignError("Word 模板缺少目录字段")
    first = toc[1]
    field_runs = [deepcopy(run) for run in first.findall(W + "r") if
                  run.find(W + "fldChar") is not None or run.find(W + "instrText") is not None]
    if len(field_runs) != 3:
        raise DesignError("Word 模板目录字段的结构无效")
    field_runs[0].find(W + "fldChar").set(W + "dirty", "true")
    for old in list(toc)[1:]:
        toc.remove(old)
    for section in [WordSection("升版记录", 1), *sections]:
        if section.level <= 3:
            toc.append(paragraph(section.title, style=f"TOC{section.level}"))
    for index, run in enumerate(field_runs, start=1):
        toc[1].insert(index, run)
    end = ET.SubElement(toc[-1], W + "r")
    ET.SubElement(end, W + "fldChar", {W + "fldCharType": "end"})


def clean_revision_page(body, revision, overview) -> None:
    toc = body.find(W + "sdt")
    heading = next(p for p in body if p.tag == W + "p" and paragraph_text(p) == "升版记录")
    for empty in list(body)[body.index(toc) + 1:body.index(heading)]:
        if empty.tag == W + "p" and not paragraph_text(empty) and empty.find(".//" + W + "sectPr") is None:
            body.remove(empty)
    heading.find(W + "pPr").append(ET.Element(W + "pageBreakBefore"))
    for empty in list(body)[body.index(revision) + 1:body.index(overview)]:
        if empty.tag == W + "p" and not paragraph_text(empty) and not list(empty.iter(W + "br")):
            if empty.find(".//" + W + "sectPr") is None:
                body.remove(empty)


def _fill_front_matter(body, revision, project: str, doc_title: str) -> None:
    cover = {"XXX": project, "（项目代号）": f"（{project}）", f"XXX{doc_title}": f"{project}{doc_title}",
             "无/XXXX": "待分配", "《XX电路板设计需求》": f"《{project}电路板设计需求》"}
    for p in body.iter(W + "p"):
        content = paragraph_text(p)
        if content in cover:
            set_text(p, cover[content])
        elif content.startswith("RD2-YYYY-"):
            set_text(p, "待分配")
        elif "共" in content and content.replace(" ", "") == "共页":
            set_text(p, "共 ")
            field = ET.SubElement(p, W + "fldSimple", {W + "instr": "NUMPAGES"})
            ET.SubElement(ET.SubElement(field, W + "r"), W + "t").text = "–"
            ET.SubElement(ET.SubElement(p, W + "r"), W + "t").text = " 页"

    revision_rows = revision.findall(W + "tr")
    for row in revision_rows[1:]:
        revision.remove(row)
    for p in revision_rows[0].iter(W + "p"):
        if "xxxx年" in paragraph_text(p):
            set_text(p, date.today().isoformat())


def _markdown_table(headings: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    def row(cells: tuple[str, ...]) -> str:
        return "| " + " | ".join("<br>".join(markdown_text(line) for line in cell.split("\n"))
                                  for cell in cells) + " |"

    return "\n".join([row(headings), row(("---",) * len(headings)), *(row(cells) for cells in rows)])


def render_markdown(template: Path, target: Path, project: str, sections: list[WordSection]) -> str:
    doc_title = "电路板设计需求" if target.stem == Path(REQUIREMENTS_DOCX).stem else "电路板设计方案"
    try:
        with ZipFile(template) as reference:
            body = ET.fromstring(reference.read(DOCUMENT_XML)).find(W + "body")
        if body is None:
            raise ValueError("缺少正文")
        cover, revision = body.findall(W + "tbl")[:2]
        _fill_front_matter(body, revision, project, doc_title)

        def table_rows(table) -> list[tuple[str, ...]]:
            return [tuple(paragraph_text(cell) for cell in row.findall(W + "tc"))
                    for row in table.findall(W + "tr")]

        document, people, dates, related, related_headings, *references = table_rows(cover)
        related_title = related[0]
        metadata = [(label, value) for row in (document, people, dates)
                    for label, value in zip(row[::2], row[1::2])]
        metadata.append((people[-1], dates[-1]))
        version = table_rows(revision)[0]
    except (OSError, BadZipFile, ET.XMLSyntaxError, KeyError, IndexError, ValueError) as error:
        raise TemplateError(f"无法读取 V04 模板 {template.name}：{error}") from error

    parts = [
        f"# {markdown_text(project + doc_title)}",
        _markdown_table(("字段", "内容"), metadata),
        f"**{markdown_text(related_title)}**",
        _markdown_table(related_headings, [row for row in references if any(row)]),
        "## 目录",
        "\n".join(["- 升版记录", *("    " * (section.level - 1) + "- " + markdown_text(section.title)
                                 for section in sections)]),
        "## 升版记录",
        _markdown_table(version[::2], [version[1::2]]),
    ]
    for section in sections:
        parts.append("#" * (section.level + 1) + " " + markdown_text(section.title))
        for block in section.blocks:
            if isinstance(block, WordTable):
                parts.extend([f"**{markdown_text(block.caption)}**", _markdown_table(block.headings, block.rows)])
            else:
                parts.extend(markdown_text(line) for line in block.splitlines() if line.strip())

    content = "\n\n".join(parts) + "\n"
    target.write_text(content, encoding="utf-8", newline="\n")
    return content


def render_word(template: Path, target: Path, project: str, sections: list[WordSection]) -> str:
    try:
        with ZipFile(template) as reference:
            root = ET.fromstring(reference.read(DOCUMENT_XML))
            body = root.find(W + "body")
            if body is None:
                raise DesignError(f"Word 模板缺少正文 {template.name}")
            headings = {p.find(W + "pPr/" + W + "pStyle").get(W + "val"): deepcopy(p) for p in reversed(list(body))
                        if p.tag == W + "p" and p.find(W + "pPr/" + W + "pStyle") is not None}
            start = next((p for p in body if p.tag == W + "p" and paragraph_text(p) == sections[0].title), None)
            if start is None or not all(f"HE{level}" in headings for level in {s.level for s in sections}):
                raise DesignError(f"Word 模板章节结构不匹配 {template.name}")
            tables = body.findall(W + "tbl")
            is_requirements = target.name == REQUIREMENTS_DOCX
            doc_title = "电路板设计需求" if is_requirements else "电路板设计方案"
            _fill_front_matter(body, tables[1], project, doc_title)

            clean_revision_page(body, tables[1], start)
            for old in list(body)[body.index(start):]:
                if old.tag != W + "sectPr":
                    body.remove(old)
            insert_at = body.index(body.find(W + "sectPr"))
            for section in sections:
                content = [paragraph(section.title, headings[f"HE{section.level}"])]
                for block in section.blocks:
                    if isinstance(block, WordTable):
                        content.extend([paragraph(block.caption, keep_with_next=True),
                                        render_table(block, tables[block.prototype])])
                    else:
                        content.extend(paragraph(line) for line in block.splitlines())
                for element in content:
                    body.insert(insert_at, element)
                    insert_at += 1
            refresh_contents(body, sections)
            for name in ("commentRangeStart", "commentRangeEnd", "commentReference", "bookmarkStart", "bookmarkEnd"):
                for node in list(root.iter(W + name)):
                    node.getparent().remove(node)
            settings = ET.fromstring(reference.read(SETTINGS_XML))
            if (update := settings.find(W + "updateFields")) is None:
                update = ET.Element(W + "updateFields")
                anchor = settings.find(W + "compat")
                settings.insert(settings.index(anchor) if anchor is not None else len(settings), update)
            update.set(W + "val", "true")
            metadata = ET.fromstring(reference.read(METADATA_XML))
            properties = {"item_id": "待分配", "item_revision_id": "01"}
            for prop in metadata:
                if prop.get("name") in properties:
                    prop[0].text = properties[prop.get("name")]
            replacements = {DOCUMENT_XML: root, SETTINGS_XML: settings, METADATA_XML: metadata}
            with ZipFile(target, "w") as rendered:
                for member in reference.infolist():
                    data = (ET.tostring(replacements[member.filename], encoding="UTF-8", xml_declaration=True,
                                        standalone=True) if member.filename in replacements else reference.read(member))
                    rendered.writestr(member, data)
    except (BadZipFile, ET.XMLSyntaxError, KeyError, IndexError, StopIteration, ValueError) as error:
        raise DesignError(f"无法填充 Word 模板 {template.name}：{error}") from error
    lines = (paragraph_text(p) for element in list(body)[body.index(tables[1]) + 1:] for p in element.iter(W + "p"))
    return "\n".join(line for line in lines if line.strip())
