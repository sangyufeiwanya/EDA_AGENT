"""Draft requirements from a short framework, independent chapters and a lead synthesis."""

import re
from typing import Annotated, Literal, Sequence

from pydantic import Field, model_validator

from .agent_backends import AgentBackend
from .design_plan import PlanRecord, Text
from .document_review import (FRAMEWORK_TEXT_LIMIT, DocumentRound, RequirementKey, RequirementsDraft,
                              RequirementsOverview, check_framework_length, compact_drafting_agent,
                              findings_by_location, synthesis_excerpt)
from .spec import AgentOutputLimit, DesignError

_REQUIREMENT_ID = re.compile(r"(?<![A-Z0-9])REQ[-‐‑–—\s]*(\d+)", re.IGNORECASE)
_BOUND_FIELDS = ("low_current_input", "dc_power")


class RequirementOutlineItem(RequirementKey):
    name: Text = Field(max_length=60)
    intent: Text = Field(max_length=100)


class RequirementChapter(PlanRecord):
    title: Text = Field(max_length=60)
    scope: Text
    previous_ids: list[Text] = Field(default_factory=list)
    entries: list[RequirementOutlineItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_entries(self) -> "RequirementChapter":
        if not (self.previous_ids or self.entries):
            raise ValueError("each chapter must own at least one requirement")
        return self


class RequirementOutline(RequirementsOverview):
    chapters: list[RequirementChapter] = Field(min_length=1)

    @model_validator(mode="after")
    def check_length(self) -> "RequirementOutline":
        text = [self.purpose, self.overview, *self.open_questions]
        text.extend(bound.basis for bound in (self.low_current_input, self.dc_power) if bound is not None)
        for chapter in self.chapters:
            text.extend((chapter.title, chapter.scope))
            text.extend(value for item in chapter.entries for value in (item.name, item.intent))
        check_framework_length(text)
        if self.low_current_input and (issue := self.low_current_input.validation_issue(self.overview)):
            raise ValueError(issue)
        return self


class RequirementDetail(PlanRecord):
    requirement_id: Text
    target: Text
    verification: Text
    function: Text | None = None


class RequirementDetails(PlanRecord):
    items: list[RequirementDetail] = Field(min_length=1)


class RequirementContent(PlanRecord):
    target: Text
    verification: Text
    function: Text | None = None


class RequirementEdit(PlanRecord):
    requirement_id: Text
    field: Literal["name", "target", "verification", "function"]
    before: str = Field(min_length=1, max_length=120)
    after: str = Field(max_length=180)


class RequirementsSummary(PlanRecord):
    purpose: Text = Field(max_length=120)
    overview: Text = Field(max_length=500)
    resolved_questions: list[Annotated[int, Field(ge=1, strict=True)]] = Field(default_factory=list)
    proposal_check_questions: list[Annotated[int, Field(ge=1, strict=True)]] = Field(default_factory=list)
    proposal_checks: list[Annotated[Text, Field(max_length=180)]] = Field(default_factory=list, max_length=8)
    new_questions: list[Annotated[Text, Field(max_length=160)]] = Field(default_factory=list, max_length=6)


class RequirementsSynthesis(RequirementsSummary):
    overview: Text = Field(max_length=1100)
    edits: list[RequirementEdit] = Field(default_factory=list, max_length=6)


def _replace_requirement_ids(value, identifiers: dict[str, str]):
    if isinstance(value, str):
        return _REQUIREMENT_ID.sub(lambda match: identifiers.get(f"REQ-{int(match[1]):02d}", match[0]), value)
    if isinstance(value, list):
        return [_replace_requirement_ids(item, identifiers) for item in value]
    if isinstance(value, dict):
        return {key: _replace_requirement_ids(item, identifiers) for key, item in value.items()}
    return value


def _bound_ids(baseline: dict, item_count: int) -> dict[str, str]:
    return {key: f"REQ-{i:02d}" for i, key in enumerate(
        (field for field in _BOUND_FIELDS if baseline.get(field) is not None), item_count + 1
    )}


def draft_requirements(calls: DocumentRound, author: AgentBackend, instructions: str, context: dict) -> RequirementsDraft:
    previous = context.get("previous_draft") or {}
    prior_items = {f"REQ-{i:02d}": item for i, item in enumerate(previous.get("items", []), 1)}
    prior_baseline = {key: value for key, value in previous.items() if key not in {"items", "proposal_checks"}}
    base = {key: value for key, value in context.items() if key != "previous_draft"}
    compact = compact_drafting_agent(author)
    inline = compact_drafting_agent(author, read_workspace=False)
    synthesis_agent = compact_drafting_agent(author, read_workspace=True)
    local_feedback = findings_by_location(context.get("revision_feedback") or [], set(prior_items))
    if local_feedback:
        calls.notify(f"按审核意见修订 {'、'.join(local_feedback)} · 沿用其他已完成条款")

        def revise_row(group: Sequence[str], key: str, title: str) -> tuple[str, RequirementContent]:
            identifier = group[0]
            revised = calls.call(inline, RequirementContent, "draft", instructions + """

Revise only the target, verification and function of the assigned existing requirement. Use the supplied review
findings and shared limits. Keep the requirement's scope and identity. Return the full corrected row fields.
""", {**base, "revision_feedback": local_feedback[identifier], "assigned_requirement": prior_items[identifier],
       "requirement_id": identifier, "shared_baseline": prior_baseline}, part=key, title=title)
            return identifier, revised

        updates = calls.run_batches([
            ((identifier,), f"revision-{identifier.lower()}", f"单条修订 {identifier}") for identifier in local_feedback
        ], revise_row)
        for identifier, revised in updates:
            prior_items[identifier] = {**prior_items[identifier], **revised.model_dump(exclude_unset=True)}
        return RequirementsDraft.model_validate({**previous, "items": list(prior_items.values())})

    def validate_framework(outline: RequirementOutline) -> None:
        assigned = [identifier for chapter in outline.chapters for identifier in chapter.previous_ids]
        titles = [chapter.title for chapter in outline.chapters]
        if len(set(titles)) != len(titles):
            raise DesignError("需求框架中的章节名称必须唯一")
        if len(assigned) != len(prior_items) or set(assigned) != prior_items.keys():
            raise DesignError("需求框架必须将每条已有需求唯一分配到一个章节")
        seen = {(item["category"], item["name"]) for item in prior_items.values()}
        for chapter in outline.chapters:
            for item in chapter.entries:
                pair = item.category, item.name
                if pair in seen:
                    raise DesignError(f"需求框架重复定义 {item.category} · {item.name}")
                seen.add(pair)

    outline = calls.call(compact, RequirementOutline, "draft", instructions + f"""

Step 1 of 3. Write only a concise requirements framework in Chinese, with at most {FRAMEWORK_TEXT_LIMIT}
characters of prose across the overview, assumption rationale, chapter scopes and new entry names and intents.
Partition by engineering direction, for example acquisition, accuracy, supply or interfaces. Separate large
directions into coherent chapters that can be assigned to different authors. Give each chapter a short title
and scope. For a new design create the minimum set of distinct board-level requirements for the requested
functions, operating bounds and deliverables. Keep implementation choices for the proposal. Assign each
existing ordinary REQ ID under previous_ids exactly once, without restating its text.
Use entries only for new requirements. They are concise category, name and intent records. Do not write target
or acceptance paragraphs. Record shared engineering assumptions and requested structured numerical bounds
once. Use names for generated engineering-bound rows. They have no previous_ids entry. Keep a genuine blocker
explicit in open_questions. Use the task and review feedback to set chapter scope.
""", {**base, "framework_max_chars": FRAMEWORK_TEXT_LIMIT, "previous_baseline": prior_baseline,
       "previous_requirements": {identifier: {"name": item["name"], "category": item["category"]}
                                 for identifier, item in prior_items.items()}},
                         part="framework", title=f"起草步骤 1/3 · 需求框架（正文最多 {FRAMEWORK_TEXT_LIMIT} 字）",
                         reuse_previous=True, validate=validate_framework)

    entries = {identifier: {key: item[key] for key in ("category", "name", "function") if key in item}
               for identifier, item in prior_items.items()}
    chapter_index: dict[str, list[str]] = {}
    chapter_by_id: dict[str, RequirementChapter] = {}
    for chapter in outline.chapters:
        identifiers = chapter_index[chapter.title] = list(chapter.previous_ids)
        for item in chapter.entries:
            identifier = f"REQ-{len(entries) + 1:02d}"
            entries[identifier] = item.model_dump(mode="json")
            identifiers.append(identifier)
        chapter_by_id.update((identifier, chapter) for identifier in identifiers)

    shared = outline.model_dump(mode="json", exclude={"chapters"})
    for field in _BOUND_FIELDS:
        if shared[field] is None and field in prior_baseline:
            shared[field] = prior_baseline[field]
    previous_bounds = _bound_ids(prior_baseline, len(prior_items))
    generated_ids = _bound_ids(shared, len(entries))
    shifted = {identifier: generated_ids[field] for field, identifier in previous_bounds.items()
               if generated_ids[field] != identifier}
    if shifted:
        shared = _replace_requirement_ids(shared, shifted)
        prior_items = _replace_requirement_ids(prior_items, shifted)
        base = {**base, "revision_feedback": _replace_requirement_ids(base.get("revision_feedback"), shifted)}

    def write_chapter(group: Sequence[str], key: str, title: str) -> RequirementDetails:
        chapter = chapter_by_id[group[0]]
        chapter_context = {**base, "chapter": chapter.title, "chapter_scope": chapter.scope, "shared_baseline": shared,
                           "generated_bound_ids": generated_ids,
                           "requirement_index": {identifier: item["name"] for identifier, item in entries.items()},
                           "assigned_requirements": [{"requirement_id": identifier, **entries[identifier]}
                                                     for identifier in group],
                           "previous_rows": {identifier: prior_items[identifier] for identifier in group
                                             if identifier in prior_items}}
        result = calls.call(author, RequirementDetails, "draft", instructions + """

Step 2 of 3. Draft only the assigned chapter and return one detailed row per assigned REQ. Keep the
shared engineering assumptions and numerical limits. Preserve applicable requirements in previous_rows.
Resolve assigned review findings and account for related chapters without modifying their rows. Target
and verification must be measurable and consistent. Use only the identifiers assigned by the program.
""", chapter_context, part=key, title=title, reuse_previous=True)

        assigned, accepted, conflicts, ignored = set(group), {}, set(), set()
        for item in result.items:
            match = _REQUIREMENT_ID.fullmatch(item.requirement_id)
            identifier = f"REQ-{int(match[1]):02d}" if match else item.requirement_id
            if identifier not in assigned:
                ignored.add(identifier)
                continue
            item = item.model_copy(update={"requirement_id": identifier})
            if identifier in accepted and accepted[identifier] != item:
                conflicts.add(identifier)
            accepted[identifier] = item
        if ignored:
            calls.notify(f"{title} · 忽略未分配条款 {'、'.join(sorted(ignored))}")

        for identifier in group:
            if identifier in accepted and identifier not in conflicts:
                continue
            repaired = calls.call(inline, RequirementContent, "draft", instructions + """

Step 2 of 3. Supply only the complete target, measurable verification and short function label for the one
assigned requirement. The program assigns its ID. Keep the shared numerical bounds and do not add other rows.
""", {**{key: value for key, value in chapter_context.items() if key != "requirement_index"},
       "assigned_requirements": [{"requirement_id": identifier, **entries[identifier]}],
       "previous_rows": {identifier: prior_items[identifier]} if identifier in prior_items else {}},
                                  part=f"{key}-{identifier.lower()}", title=f"{title} · 补写 {identifier}",
                                  reuse_previous=True)
            accepted[identifier] = RequirementDetail(requirement_id=identifier, **repaired.model_dump())
        return RequirementDetails(items=[accepted[identifier] for identifier in group])

    results = calls.run_batches([
        (identifiers, f"chapter-{index:02d}", f"起草步骤 2/3 · 需求章节 {index}/{len(chapter_index)} · {title}")
        for index, (title, identifiers) in enumerate(chapter_index.items(), 1)
    ], write_chapter)
    details = {item.requirement_id: item.model_dump(mode="json", exclude={"requirement_id"}, exclude_none=True)
               for chapter in results for item in chapter.items}

    rows = {identifier: {**{key: item[key] for key in ("category", "name", "function") if key in item},
                         **details[identifier]} for identifier, item in entries.items()}
    evidence = calls.synthesis_input({"chapters": chapter_index, "baseline": shared,
                                      "generated_bound_ids": generated_ids, "requirements": rows})
    questions = {i: question for i, question in enumerate(shared["open_questions"], 1)}
    excerpt_limit = max(32, min(160, 4800 // len(rows)))
    digest = {chapter: [{"id": identifier, "name": rows[identifier]["name"],
                         "target": synthesis_excerpt(rows[identifier]["target"], excerpt_limit),
                         "verification": synthesis_excerpt(rows[identifier]["verification"], excerpt_limit // 2)}
                        for identifier in identifiers] for chapter, identifiers in chapter_index.items()}
    summary_context = {key: base[key] for key in ("user_task", "autonomy", "deliverables", "board_constraints",
                                                 "engineering_acceptance") if key in base}
    summary_context.update(
        current_overview=synthesis_excerpt(shared["overview"], 950), open_questions_by_number=questions,
        previous_proposal_checks=previous.get("proposal_checks", []),
        chapters=chapter_index,
        engineering_bounds={field: {key: value for key, value in shared[field].items() if key != "basis"}
                            for field in _BOUND_FIELDS if shared[field] is not None},
    )
    title = "起草步骤 3/3 · 汇总全部需求章节"
    summary_instructions = """
Step 3 of 3. Write only a concise integrated purpose and overview in Chinese. Retain the framework's numerical
engineering bounds. In resolved_questions return the numbers of existing questions actually resolved by the chapter evidence.
If the board-level limit and its acceptance test are already defined, move remaining implementation checks
to proposal_check_questions by number. Specify newly identified implementation checks in proposal_checks.
Examples include selecting models or packages, validating the timing of a named ADC, confirming controller
pin multiplexing, and calculating the margin of a proposed power or interface circuit. These checks must be
completed in the proposal. In a schematic-only project, mechanical dimensions and mounting holes are outside
schematic acceptance unless explicitly required. Connector electrical interfaces remain in scope, with the exact
connector picked in the proposal. Keep actual contradictions in mandatory limits open if they cannot be fixed or justified.
Use new_questions only for deficiencies that prevent specifying the requested function or measurable acceptance.
At autonomy level 3, prefer feasible assumptions within the user's scope with measurable verification.
Shared gain must support the full requested range across the channels, or use independent gain.
"""
    try:
        synthesis = calls.call(synthesis_agent, RequirementsSynthesis, "draft", summary_instructions + """
Use chapter_digest as your working evidence. The complete chapter_draft_file is available for targeted checks.
If needed, locate the ID and use offset with a limit of at most 30 lines; do not read the whole file.
Return at most six essential literal replacements of a short span, with its existing ID and field, and before
matching exactly once. Leave the rest of each chapter to the program and independent reviewer. Do not rewrite rows.
""", {**summary_context, **evidence, "chapter_digest": digest},
                               part="synthesis", title=title)
    except AgentOutputLimit:
        calls.notify(f"{title} · 输出达到上限，切换为简要汇总")
        synthesis = calls.call(inline, RequirementsSummary, "draft", summary_instructions + """
Use the supplied chapter index and target excerpts as your evidence. Keep the overview within 500 Chinese
characters. Return only purpose, overview and question updates. The original chapter rows remain verbatim.
""", {**summary_context, "chapter_targets": {chapter: [
            {"id": row["id"], "name": row["name"], "target": synthesis_excerpt(row["target"], 48)} for row in group
        ] for chapter, group in digest.items()}}, part="synthesis-brief", title=f"{title} · 简要汇总")

    if isinstance(synthesis, RequirementsSynthesis):
        for edit in synthesis.edits:
            row = rows.get(edit.requirement_id)
            text = row.get(edit.field) if row is not None else None
            if (isinstance(text, str) and text.count(edit.before) == 1
                    and (updated := text.replace(edit.before, edit.after, 1)).strip()):
                row[edit.field] = updated
            else:
                calls.notify(f"{title} · {edit.requirement_id} 的短文本修改无法唯一定位，保留原文交由审核")
    keys = {(item["category"], item["name"]) for item in rows.values()}
    if len(keys) != len(rows):
        raise DesignError("需求汇总后存在重复的类别和需求名称")

    deferred = [question for number, question in questions.items() if number in synthesis.proposal_check_questions]
    unresolved = [question for number, question in questions.items()
                  if number not in synthesis.resolved_questions and number not in synthesis.proposal_check_questions]
    return RequirementsDraft.model_validate({
        **shared, "purpose": synthesis.purpose, "overview": synthesis.overview,
        "open_questions": list(dict.fromkeys([*unresolved, *synthesis.new_questions])), "items": list(rows.values()),
        "proposal_checks": list(dict.fromkeys([*previous.get("proposal_checks", []), *deferred, *synthesis.proposal_checks])),
    })
