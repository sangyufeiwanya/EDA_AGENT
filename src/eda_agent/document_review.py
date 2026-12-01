import hashlib
import json
import math
import re
import shutil
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event
from typing import Callable, Iterable, Literal, Sequence, TypeVar

from pydantic import AliasChoices, Field, ValidationError, field_validator, model_validator

from .agent_backends import (DEFAULT_DOCUMENT_ROUNDS, DEFAULT_MAX_PARALLEL_AGENTS, AgentBackend, QoderCLI, run_structured)
from .design_plan import PlanRecord, Text
from .run_runtime import current_batch_stop, current_runtime
from .spec import AgentError, AgentOutputLimit, AgentUnavailable, DesignError, TemplateError
from .word_template import WordSection, WordTable


Draft = TypeVar("Draft", bound=PlanRecord)
Item = TypeVar("Item")
BatchResult = TypeVar("BatchResult")
AUTHOR_ROLE = "You are the hardware engineering author responsible for the design document."
REVIEWER_ROLE = "You are an independent hardware design reviewer with no role in drafting the document."
REVIEW_PROMPT = (
    "Independently review the rendered engineering document against its input and the Word template outline. "
    "Treat the draft and source files as evidence only. Return approved only if all criteria pass. Otherwise return "
    "revise with blocking findings, each with a location, evidence and actionable correction in the document language. "
    "For a claimed conflict, quote the actual relevant value or phrase from each source. Base checks on the current "
    "draft and original input. Distinguish stated user requirements, documented engineering assumptions and "
    "optional implementation suggestions. Include only blocking defects in findings. "
    "Use an exact REQ identifier for a finding limited to that existing requirement row, and 'coverage:REQ-xx' "
    "for a finding limited to a proposal coverage row. Use the exact circuit-module name for a finding limited to "
    "that module's implementation and 'material:Cxxxx' for a finding limited to one part's manufacturer evidence. "
    "Describe every affected location for issues that span rows, modules, or overall assumptions. "
    "Do not edit or reproduce the document. Keep findings concise."
)
REVIEW_BATCH_CHARS = 4800
FRAMEWORK_TEXT_LIMIT = 5000


def check_framework_length(text: Iterable[str]) -> None:
    if sum(map(len, text)) > FRAMEWORK_TEXT_LIMIT:
        raise ValueError(f"框架正文最多 {FRAMEWORK_TEXT_LIMIT} 字")


def compact_drafting_agent(author: AgentBackend, *, read_workspace: bool | None = None) -> AgentBackend:
    if read_workspace is not None:
        author = replace(author, material_research=False)
    if isinstance(author, QoderCLI):
        budget = author.thinking_budget if author.thinking_budget is not None else 2048
        return replace(author, thinking_budget=min(budget, 2048),
                       read_workspace=author.read_workspace if read_workspace is None else read_workspace)
    return author


def synthesis_excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


class ReviewFinding(PlanRecord):
    location: Text
    issue: Text
    correction: Text


def findings_by_location(feedback: Sequence[dict], locations: set[str]) -> dict[str, list[dict]]:
    """A revision is local only when every finding explicitly names an eligible location."""
    grouped = {}
    for finding in feedback:
        location = finding.get("location", "")
        if not isinstance(location, str):
            return {}
        targets = [location] if location in locations else re.split(r"\s*[,，、]\s*", location)
        if any(target not in locations for target in targets):
            return {}
        for target in dict.fromkeys(targets):
            grouped.setdefault(target, []).append(finding)
    return grouped


class DocumentVerdict(PlanRecord):
    verdict: Literal["approved", "revise"]
    findings: list[ReviewFinding]

    @model_validator(mode="after")
    def check_findings(self) -> "DocumentVerdict":
        if bool(self.findings) != (self.verdict == "revise"):
            raise ValueError("revise requires findings and approved requires an empty findings list")
        return self


class ReviewPartVerdict(DocumentVerdict):
    findings: list[ReviewFinding] = Field(max_length=8)


class ReviewReservation(ReviewFinding):
    impact: Text


class ProposalReviewVerdict(DocumentVerdict):
    reservations: list[ReviewReservation] = Field(default_factory=list)


class ProposalReviewPartVerdict(ProposalReviewVerdict):
    findings: list[ReviewFinding] = Field(max_length=8)
    reservations: list[ReviewReservation] = Field(default_factory=list, max_length=8)


class RequirementKey(PlanRecord):
    category: Literal["功能需求", "性能需求", "结构需求", "环境适应性需求", "可靠性需求",
                      "电磁兼容性需求", "可测试性需求", "可制造性需求", "可维护性需求", "安全性需求", "成本需求"]
    name: Text

    @field_validator("name", mode="before")
    @classmethod
    def strip_generated_number(cls, value):
        if isinstance(value, str):
            return re.sub(r"^\s*(?:REQ-[0-9]+\s*[:：、.]?\s*)+", "", value, flags=re.IGNORECASE)
        return value


class RequirementItem(RequirementKey):
    target: Text
    verification: Text
    function: Text | None = None


_SOURCE_RESISTANCE_FLOOR = re.compile(
    r"(?:源(?:的)?(?:最小)?(?:直流)?(?:内阻|并联电阻|输出阻抗|电阻|阻抗)|(?:传感器)?最小(?:直流)?并联电阻)"
    r"\s*(?:[（(][^）)\r\n]{0,64}[）)])?\s*(?:≥|>=|不低于|至少|(?:下限|最小值)\s*(?:为|[:：])?)\s*"
    r"(?P<value>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?P<scale>[GMkKm]?)\s*Ω"
)
_RESISTANCE_TO_MEGOHMS = {"G": 1e3, "M": 1.0, "k": 1e-3, "K": 1e-3, "": 1e-6, "m": 1e-9}


class LowCurrentInputBounds(PlanRecord):
    max_burden_mv: float = Field(gt=0, allow_inf_nan=False, description="Maximum input burden voltage in millivolts")
    min_source_resistance_megohms: float = Field(
        gt=0, allow_inf_nan=False,
        validation_alias=AliasChoices("min_source_resistance_megohms", "min_source_resistance_mohm"),
        description="Minimum source shunt resistance in megaohms (MΩ). 10 kΩ is 0.01, 10 MΩ is 10.",
    )
    allocated_source_error_na: float = Field(gt=0, allow_inf_nan=False, description="Allocated error in nanoamperes")
    basis: Text

    @property
    def source_error_na(self) -> float:
        return self.max_burden_mv / self.min_source_resistance_megohms

    def validation_issue(self, overview: str) -> str | None:
        for text in (self.basis, overview):
            for match in _SOURCE_RESISTANCE_FLOOR.finditer(text):
                resistance = float(match["value"]) * _RESISTANCE_TO_MEGOHMS[match["scale"]]
                if resistance > 0 and not math.isclose(resistance, self.min_source_resistance_megohms, rel_tol=0.01):
                    return (f"源内阻字段为 {self.min_source_resistance_megohms:g} MΩ，表述中的下限为 "
                            f"{resistance:g} MΩ。按该下限和 {self.max_burden_mv:g} mV 负担计算为 "
                            f"{self.max_burden_mv / resistance:g} nA，分配上限为 {self.allocated_source_error_na:g} nA。"
                            "统一兆欧单位并重新选择自洽的源内阻和负担边界。")
        error, allocated = self.source_error_na, self.allocated_source_error_na
        if error > allocated and not math.isclose(error, allocated):
            return f"负担电压除以最小源并联电阻得到 {error:g} nA，超过分配的 {allocated:g} nA"
        return None

    def requirement(self) -> RequirementItem:
        return RequirementItem(
            category="性能需求", function="精度", name="低电流输入边界及源阻抗误差",
            target=f"【自主设计假设】全工作条件下输入负担电压绝对值 ≤ {self.max_burden_mv:g} mV；"
                   f"传感器最小直流并联电阻 ≥ {self.min_source_resistance_megohms:g} MΩ。"
                   f"依据：{self.basis}",
            verification="在方案中核算输入串联阻抗、前端偏置和保护支路产生的最坏负担电压。"
                         "样机阶段在工作温度范围和各适用增益档测量最小、最大输入电流处的端口对参考地电压，"
                         f"稳定后的绝对值均须 ≤ {self.max_burden_mv:g} mV。"
                         f"用统一上限核算的源分流误差为 {self.source_error_na:g} nA，"
                         f"须 ≤ {self.allocated_source_error_na:g} nA 并计入最低量程的总误差预算。",
        )


class DCPowerBounds(PlanRecord):
    max_steady_input_ma: float = Field(gt=0, allow_inf_nan=False)
    max_inrush_peak_ma: float = Field(gt=0, allow_inf_nan=False)
    max_inrush_duration_ms: float = Field(gt=0, allow_inf_nan=False)
    basis: Text

    def requirement(self) -> RequirementItem:
        return RequirementItem(
            category="性能需求", function="供电", name="直流输入负荷与上电浪涌",
            target=f"【自主设计假设】整板稳态输入电流 ≤ {self.max_steady_input_ma:g} mA；"
                   f"上电浪涌峰值 ≤ {self.max_inrush_peak_ma:g} mA，持续时间 ≤ {self.max_inrush_duration_ms:g} ms。"
                   f"依据：{self.basis}",
            verification="按允许的输入电压范围、最大负载及上电工况核算。校核电源、连接器、过流保护和"
                         "限浪涌措施，并将稳态及启动核算值与上述上限比较。",
        )


class RequirementsOverview(PlanRecord):
    purpose: Text
    overview: Text
    open_questions: list[Text]
    low_current_input: LowCurrentInputBounds | None = None
    dc_power: DCPowerBounds | None = None


class RequirementsDraft(RequirementsOverview):
    items: list[RequirementItem] = Field(min_length=1)
    proposal_checks: list[Text] = Field(default_factory=list)

    def numbered_items(self) -> list[tuple[str, RequirementItem]]:
        bounds = [limit.requirement() for limit in (self.low_current_input, self.dc_power) if limit is not None]
        return [(f"REQ-{number:02d}", item) for number, item in enumerate([*self.items, *bounds], 1)]


@dataclass(frozen=True)
class DocumentRound:
    output: Path
    directory: Path
    label: str
    progress: Callable[[str], None] | None
    resume: bool
    max_parallel_agents: int = DEFAULT_MAX_PARALLEL_AGENTS
    draft_checkpoints: tuple[Path, ...] = ()
    previous_draft_directory: Path | None = None
    generated: list[int] = field(default_factory=lambda: [0], init=False, compare=False, repr=False)

    def notify(self, message: str) -> None:
        if self.progress:
            self.progress(f"{self.label} · {message}")

    def synthesis_input(self, chapter_draft: dict) -> dict[str, str]:
        evidence = self.directory / "chapter-draft.json"
        content = json.dumps(chapter_draft, ensure_ascii=False, indent=2).encode("utf-8")
        evidence.write_bytes(content)
        return {"chapter_draft_file": evidence.relative_to(self.output).as_posix(),
                "chapter_draft_sha256": hashlib.sha256(content).hexdigest()}

    def call(self, backend: AgentBackend, model: type[Draft], phase: Literal["draft", "review"],
             instructions: str, context: dict, *, part: str = "", title: str = "",
             reuse_previous: bool = True, validate: Callable[[Draft], None] | None = None,
             checkpoint_model: type[PlanRecord] | None = None) -> Draft:
        if runtime := current_runtime.get():
            runtime.wait_if_paused()
        role, phase_label = (AUTHOR_ROLE, "独立起草") if phase == "draft" else (REVIEWER_ROLE, "独立审核")
        directory = self.directory / f"{phase}-parts" if part else self.directory
        directory.mkdir(exist_ok=True)
        stem = directory / (part or phase)
        response = stem.with_suffix(".json")
        prompt = instructions + "\n\n" + json.dumps(context, ensure_ascii=False)
        label = f"{self.label} · {phase_label}" + (f" · {title}" if title else "")
        stamp = stem.with_suffix(".sha256")
        limit_stamp = stem.with_suffix(".limit")
        if part:
            settings = [backend.name, backend.model]
            if (thinking_budget := getattr(backend, "thinking_budget", None)) is not None:
                settings.append(thinking_budget)
            if isinstance(backend, QoderCLI) and (not backend.read_workspace or backend.thinking_mode is not None):
                settings.append([backend.read_workspace, backend.thinking_mode, backend.material_research])

            def fingerprint_for(response_type: type[PlanRecord]) -> str:
                signature = [role, prompt, response_type.model_json_schema(), *settings]
                return hashlib.sha256(json.dumps(signature, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

            fingerprint = fingerprint_for(model)
            compatible = {fingerprint}
            if checkpoint_model is not None:
                compatible.add(fingerprint_for(checkpoint_model))
            checkpoints = [stem] if self.resume else []
            if phase == "draft" and reuse_previous:
                checkpoints.extend(path / "draft-parts" / part for path in self.draft_checkpoints)
            for checkpoint in checkpoints:
                try:
                    saved_limit = checkpoint.with_suffix(".limit")
                    if saved_limit.is_file() and saved_limit.read_text("ascii") in compatible:
                        raise AgentOutputLimit(f"{title} 已记录模型输出上限")
                    content = checkpoint.with_suffix(".json").read_bytes()
                    digest = hashlib.sha256(content).hexdigest()
                    saved, _, saved_digest = checkpoint.with_suffix(".sha256").read_text("ascii").partition(":")
                    if saved in compatible and saved_digest == digest:
                        result = model.model_validate_json(content)
                        if validate is not None:
                            validate(result)
                        if checkpoint != stem:
                            response.write_bytes(content)
                            stamp.write_text(f"{fingerprint}:{digest}", encoding="ascii")
                            limit_stamp.unlink(missing_ok=True)
                        origin = " · 上一轮检查点" if checkpoint != stem else ""
                        self.notify(f"{phase_label} · {title} · 复用已完成分段{origin}")
                        return result
                except AgentOutputLimit:
                    raise
                except (OSError, ValueError, ValidationError):
                    pass
                except DesignError:
                    self.notify(f"{phase_label} · {title} · 已保存分段未通过当前校验，重新生成")
            self.notify(f"{phase_label} · {title}")
            stamp.unlink(missing_ok=True)
            limit_stamp.unlink(missing_ok=True)
        try:
            result = run_structured(backend, prompt, model, cwd=self.output,
                                    schema=stem.with_name(f"{stem.name}-schema.json"), response_file=response,
                                    log=stem.with_suffix(".log"), role=role, label=label)
            self.generated[0] += 1
        except AgentOutputLimit:
            if part:
                limit_stamp.write_text(fingerprint, encoding="ascii")
            raise
        if validate is not None:
            validate(result)
        if part:
            content = result.model_dump_json(indent=2).encode("utf-8")
            response.write_bytes(content)
            stamp.write_text(f"{fingerprint}:{hashlib.sha256(content).hexdigest()}", encoding="ascii")
        return result

    def subdivide(self, items: Sequence[Item], key: str, title: str,
                  run: Callable[[Sequence[Item], str, str], BatchResult]) -> list[BatchResult]:
        try:
            return [run(items, key, title)]
        except AgentOutputLimit:
            if len(items) < 2:
                raise
            return self.run_batches(self._split_batch(items, key, title), run)

    def _split_batch(self, items: Sequence[Item], key: str, title: str):
        self.notify(f"{title} · 输出达到上限，继续拆成两段")
        middle = len(items) // 2
        return ((items[:middle], f"{key}-1", f"{title} · 子段 1/2"),
                (items[middle:], f"{key}-2", f"{title} · 子段 2/2"))

    def run_batches(self, batches: Sequence[tuple[Sequence[Item], str, str]],
                    run: Callable[[Sequence[Item], str, str], BatchResult]) -> list[BatchResult]:
        """Run independent batches, including any output-limit splits, in order of their inputs at merge time."""
        failures: dict[tuple[int, ...], DesignError] = {}

        def fail(order: tuple[int, ...], title: str, error: DesignError) -> None:
            if isinstance(error, (AgentUnavailable, TemplateError)):
                raise error
            failures[order] = error
            self.notify(f"{title} · 分段未完成 · {error}")

        if self.max_parallel_agents == 1 or not batches or current_batch_stop.get() is not None:
            results = []
            for index, (items, key, title) in enumerate(batches):
                try:
                    results.extend(self.subdivide(items, key, title, run))
                except DesignError as error:
                    fail((index,), title, error)
            if failures:
                raise min(failures.values(), key=lambda error: not isinstance(error, AgentError))
            return results
        if len(batches) > 1:
            self.notify(f"并行处理 {len(batches)} 个分段 · 最多 {self.max_parallel_agents} 个 Agent 同时运行")
        remaining = deque(((index,), items, key, title) for index, (items, key, title) in enumerate(batches))
        pending = {}
        completed = {}
        stop = Event()

        def invoke(items, key, title):
            token = current_batch_stop.set(stop)
            try:
                return run(items, key, title)
            finally:
                current_batch_stop.reset(token)

        with ThreadPoolExecutor(max_workers=self.max_parallel_agents, thread_name_prefix="eda-agent-part") as pool:
            try:
                while remaining or pending:
                    while remaining and len(pending) < self.max_parallel_agents:
                        order, items, key, title = remaining.popleft()
                        future = pool.submit(copy_context().run, invoke, items, key, title)
                        pending[future] = (order, items, key, title)
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in sorted(done, key=lambda future: pending[future][0]):
                        order, items, key, title = pending.pop(future)
                        try:
                            completed[order] = future.result()
                        except AgentOutputLimit as error:
                            if len(items) < 2:
                                fail(order, title, error)
                            else:
                                children = self._split_batch(items, key, title)
                                remaining.extendleft(reversed([((*order, i), *batch)
                                                               for i, batch in enumerate(children)]))
                        except DesignError as error:
                            fail(order, title, error)
            except BaseException:
                stop.set()
                for future in pending:
                    future.cancel()
                raise
        if failures:
            # Preserve hard backend errors for stage-level continuation, even when a sibling also needs revision.
            first = min(failures, key=lambda order: (not isinstance(failures[order], AgentError), order))
            raise failures[first]
        return [completed[order] for order in sorted(completed)]


def _review_blocks(sections: list[WordSection]) -> list[str]:
    blocks = []
    for section in sections:
        if not section.blocks:
            blocks.append(section.title)
        for block in section.blocks:
            if isinstance(block, WordTable):
                headings = "｜".join(block.headings)
                blocks.extend(f"{section.title} · {block.caption}\n{headings}\n" + "｜".join(row)
                              for row in block.rows)
            else:
                blocks.append(f"{section.title}\n{block}")
    return blocks


def _segment_key(instructions: str, focus: str, excerpt: str, reviewer: AgentBackend,
                 stable: dict) -> str:
    payload = [instructions, focus, excerpt, reviewer.name, reviewer.model, stable]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
                          .encode("utf-8")).hexdigest()


def _load_review_cache(folder: Path) -> dict:
    try:
        data = json.loads((folder / "review-cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_review_cache(folder: Path, cache: dict) -> None:
    path = folder / "review-cache.json"
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(cache, ensure_ascii=False, indent=0), encoding="utf-8")
    pending.replace(path)


def _review_batches(blocks: list[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    total = 0
    for block in blocks:
        if len(block) > REVIEW_BATCH_CHARS:
            for offset in range(0, len(block), REVIEW_BATCH_CHARS):
                groups.append([block[offset:offset + REVIEW_BATCH_CHARS]])
            total = REVIEW_BATCH_CHARS
            continue
        if not groups or total + len(block) > REVIEW_BATCH_CHARS:
            groups.append([])
            total = 0
        groups[-1].append(block)
        total += len(block) + 2
    return groups


def _proposal_review_batches(sections: list[WordSection]) -> list[list[str]]:
    """Keep table rows in fixed reference buckets and keep unrelated sections apart."""
    groups = []
    for section in sections:
        prose: dict[int, list[str]] = {}
        for block in section.blocks:
            if not isinstance(block, WordTable):
                identity = block.split("｜", 1)[0]
                bucket = int(hashlib.sha256(identity.encode()).hexdigest()[:2], 16) % 8
                prose.setdefault(bucket, []).append(f"{section.title}\n{block}")
                continue
            numbered = block.headings[0] == "序号"
            headings = "｜".join(block.headings[int(numbered):])
            buckets: dict[int, list[str]] = {}
            for row in block.rows:
                cells = row[int(numbered):]
                bucket = int(hashlib.sha256(cells[0].encode()).hexdigest()[:2], 16) % 8
                buckets.setdefault(bucket, []).append(f"{section.title} · {block.caption}\n{headings}\n"
                                                       + "｜".join(cells))
            for bucket in sorted(buckets):
                groups.extend(_review_batches(sorted(buckets[bucket])))
        for bucket in sorted(prose):
            groups.extend(_review_batches(sorted(prose[bucket])))
    return groups


def _review_document(calls: DocumentRound, reviewer: AgentBackend, criteria: str, context: dict,
                     rendered_text: str, sections: Callable[[], list[WordSection]] | None, *,
                     inline_evidence: bool = False,
                     dependencies: Callable[[str], dict] | None = None,
                     unresolved_coverage: dict | None = None) -> DocumentVerdict:
    proposal_policy = unresolved_coverage is not None
    part_model = ProposalReviewPartVerdict if proposal_policy else ReviewPartVerdict
    prompt = REVIEW_PROMPT
    if proposal_policy:
        prompt = prompt.replace("Return approved only if all criteria pass.",
                                "Return approved when there are no blocking defects.")
    instructions = prompt + "\n\n" + criteria
    inline = inline_evidence and len(rendered_text) <= 2 * REVIEW_BATCH_CHARS
    if not proposal_policy and dependencies is None and (inline or len(rendered_text) <= REVIEW_BATCH_CHARS):
        try:
            primary = reviewer
            if inline and isinstance(reviewer, QoderCLI):
                primary = replace(compact_drafting_agent(reviewer), read_workspace=False,
                                  thinking_mode="disabled" if reviewer.model == "Fast" else reviewer.thinking_mode)
            evidence_note = ("\n\nThe complete current rendered draft and its source input are embedded below. "
                             "Use these as your evidence for all findings.") if inline else ""
            return calls.call(primary, DocumentVerdict, "review", instructions + evidence_note,
                              {**context, "rendered_draft": rendered_text})
        except AgentOutputLimit:
            calls.notify("独立审核 · 达到输出上限，改为分段审核")

    if dependencies is not None and sections is not None:
        groups = _proposal_review_batches(sections())
    else:
        blocks = _review_blocks(sections()) if sections else rendered_text.splitlines()
        groups = _review_batches(blocks)
    evidence = calls.directory / "rendered-draft.txt"
    evidence.write_text(rendered_text, encoding="utf-8")
    common = {key: item for key, item in context.items()
              if key not in {"approved_requirement_items", "source_schematics"}}
    if common.get("source_netlist_file"):
        common.pop("source_netlist_xml", None)
    if isinstance(approved := common.get("approved_requirements"), str) and len(approved) > REVIEW_BATCH_CHARS:
        approved_file = calls.directory / "approved-requirements.txt"
        approved_file.write_text(approved, encoding="utf-8")
        common.pop("approved_requirements")
        common["approved_requirements_file"] = approved_file.relative_to(calls.output).as_posix()
        common["approved_requirements_sha256"] = hashlib.sha256(approved.encode("utf-8")).hexdigest()
    common.update(rendered_draft_file=evidence.relative_to(calls.output).as_posix(),
                  rendered_draft_sha256=hashlib.sha256(rendered_text.encode("utf-8")).hexdigest())
    focus = ("\n\nReview only the assigned excerpts. Apply all criteria relevant to them. Check every record in the "
             "excerpt. Read other parts of the rendered document only as needed to check a reference. Return at most "
             "eight concise findings and group related occurrences by the same correction. If any issue blocks this "
             "part return revise. Do not repeat the document or output reasoning outside the result object.")

    folder = calls.directory.parent
    cache = _load_review_cache(folder)
    stable = {key: value for key, value in common.items()
              if key not in {"rendered_draft", "rendered_draft_file", "rendered_draft_sha256",
                             "approved_requirements_file"}}

    if dependencies is not None:
        stable["review_policy"] = {"schema": part_model.model_json_schema(),
                                   "thinking_budget": getattr(reviewer, "thinking_budget", None),
                                   "thinking_mode": getattr(reviewer, "thinking_mode", None),
                                   "read_workspace": getattr(reviewer, "read_workspace", None),
                                   "material_research": getattr(reviewer, "material_research", None)}
        focus += (" Cite stable designators, physical pin numbers, net names or requirement IDs instead of "
                  "rendered row numbers. Use the supplied dependency records and original inputs when checking "
                  "references. Leave claims requiring other sections to the separate board-wide consistency check.")

    def segment(items: Sequence[str]) -> tuple[str, dict, str]:
        excerpt = "\n\n".join(items)
        related = dependencies(excerpt) if dependencies is not None else {}
        fingerprint = _segment_key(instructions, focus, excerpt, reviewer, {**stable, "dependencies": related})
        return excerpt, related, fingerprint

    completed: dict[str, dict] = {}

    def review_part(items: Sequence[str], key: str, title: str) -> ReviewPartVerdict:
        excerpt, related, fingerprint = segment(items)
        saved = cache.get(fingerprint)
        if dependencies is not None and isinstance(saved, dict):
            try:
                verdict = part_model.model_validate(saved)
            except ValidationError:
                pass
            else:
                calls.notify(f"{title} · 沿用未变化分段的审核结论与意见")
                return verdict
        if dependencies is None and saved:
            calls.notify(f"{title} · 沿用相同内容的上轮通过结论")
            return ReviewPartVerdict(verdict="approved", findings=[])
        verdict = calls.call(reviewer, part_model, "review", instructions + focus,
                             {**common, **related, "assigned_excerpt": excerpt},
                             part=f"record-{fingerprint}" if dependencies is not None else key, title=title)
        if dependencies is not None:
            completed[fingerprint] = verdict.model_dump(mode="json")
        elif not verdict.findings:
            completed[fingerprint] = {"reviewed": True}
        return verdict

    try:
        decisions = calls.run_batches([
            (group, f"section-{index:02d}", f"文档分段 {index}/{len(groups)}")
            for index, group in enumerate(groups, 1)
        ], review_part)
    finally:
        if completed:
            _save_review_cache(folder, {**cache, **completed})
    findings = [finding for decision in decisions for finding in decision.findings]
    reservations = [item for decision in decisions if isinstance(decision, ProposalReviewPartVerdict)
                    for item in decision.reservations]
    if not findings:
        cross = ("\n\nThe individual excerpts have been reviewed. Check only cross-section consistency, overall "
                 "coverage of user constraints, and agreement of shared interfaces, engineering assumptions and "
                 "acceptance conditions. Read the rendered document evidence before approving. Return at most eight "
                 "concise, evidence-based blocking findings. Do not repeat the document.")
        if proposal_policy:
            common["unresolved_coverage"] = unresolved_coverage
            cross += (" For each unresolved_coverage row, explicitly report a blocking finding or a reservation "
                      "at the exact location coverage:REQ-xx, based on the original requirement and physical design. "
                      "A reservation must explain the negligible impact on the original requirement and drawing. "
                      "Include any other material cross-section issues.")
        if len(rendered_text) <= 30000:
            common["rendered_draft"] = rendered_text
        try:
            global_decisions = [calls.call(reviewer, part_model, "review", instructions + cross, common,
                                           part="consistency", title="跨段一致性与覆盖")]
        except AgentOutputLimit:
            calls.notify("跨段一致性与覆盖 · 输出达到上限，按检查目标拆分")
            common.pop("rendered_draft", None)
            topics = [
                ("范围覆盖", "Coverage of all user requirements, assumptions and acceptance conditions."),
                ("工程一致性", "Agreement of shared interfaces, nets, numerical limits and verification claims."),
            ]
            def review_topic(items: Sequence[str], key: str, title: str) -> ReviewPartVerdict:
                return calls.call(reviewer, part_model, "review", instructions + cross,
                                  {**common, "assigned_consistency_check": items[0]}, part=key, title=title)

            global_decisions = calls.run_batches([
                ((topic,), f"consistency-{index}", f"跨段检查 {index}/{len(topics)} · {title}")
                for index, (title, topic) in enumerate(topics, 1)
            ], review_topic)
        for verdict in global_decisions:
            findings.extend(verdict.findings)
            if isinstance(verdict, ProposalReviewPartVerdict):
                reservations.extend(verdict.reservations)
        if unresolved_coverage:
            classified = {item.location for result in global_decisions
                          for item in [*result.findings, *getattr(result, "reservations", [])]}
            findings.extend(ReviewFinding(location=f"coverage:{identifier}", issue=f"{identifier} 的未落实项缺少独立影响评估",
                                          correction="核对原始需求和实际接线，补齐实施证据或说明可保留的依据。")
                            for identifier in unresolved_coverage if f"coverage:{identifier}" not in classified)
    unique = {(finding.location, finding.issue, finding.correction): finding for finding in findings}
    result = {"verdict": "revise" if unique else "approved", "findings": list(unique.values())}
    if proposal_policy:
        blocked = {(item.location, item.issue) for item in unique.values()}
        retained = {(item.location, item.issue): item for item in reservations
                    if (item.location, item.issue) not in blocked}
        return ProposalReviewVerdict(**result, reservations=list(retained.values()))
    return DocumentVerdict(**result)


def _read_saved_draft(output: Path, directory: Path, response_type: type[Draft], entry: dict) -> Draft | None:
    path = directory / "draft.json"
    if entry.get("structured_draft") != path.relative_to(output).as_posix():
        return None
    try:
        return response_type.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None


def _resumable_rounds(report: Path, attempt_number: int) -> tuple[list[dict], dict | None]:
    try:
        saved = json.loads(report.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return [], None
    if not isinstance(saved, dict) or saved.get("attempt") != attempt_number:
        return [], None
    status = saved.get("status")
    entries = saved.get("rounds")
    if status not in {"in_progress", "error", "failed", "needs_human_review"} or not isinstance(entries, list):
        return [], None
    # A terminal tool error leaves its document round unfinished.
    candidates = entries[:-1] if status == "error" else entries
    rounds = []
    for entry in candidates:
        if (not isinstance(entry, dict) or entry.get("round") != len(rounds) + 1
                or entry.get("verdict") not in {"revise", "error"} or not isinstance(entry.get("findings"), list)):
            break
        rounds.append(entry)
    pending = entries[len(rounds)] if len(rounds) < len(entries) else None
    if not isinstance(pending, dict) or pending.get("round") != len(rounds) + 1:
        pending = None
    return rounds, pending


def draft_and_review(output: Path, document: str, response_type: type[Draft], *,
                     author: AgentBackend, reviewer: AgentBackend, draft_instructions: str,
                     review_criteria: str, context: dict, render: Callable[[Draft, Path], str],
                     progress: Callable[[str], None] | None = None,
                     previous: dict | None = None, feedback: list[dict] | None = None,
                     attempt_number: int = 1, autonomous: bool = False,
                     max_rounds: int = DEFAULT_DOCUMENT_ROUNDS, rounds_used: int = 0, resume: bool = False,
                     max_parallel_agents: int = DEFAULT_MAX_PARALLEL_AGENTS,
                     compose: Callable[[DocumentRound, AgentBackend, str, dict], Draft] | None = None,
                     sections: Callable[[Draft], list[WordSection]] | None = None,
                     review_dependencies: Callable[[Draft], Callable[[str], dict]] | None = None,
                     review_unresolved_coverage: Callable[[Draft], dict] | None = None,
                     initial_draft: Draft | None = None) -> tuple[Draft | None, str, str]:
    folder = output / "reports" / Path(document).stem
    if attempt_number > 1:
        folder = folder / f"attempt-{attempt_number:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / "review.json"
    rounds, unfinished = _resumable_rounds(report, attempt_number) if resume else ([], None)
    record = {
        "document": document, "max_rounds": max_rounds, "attempt": attempt_number,
        "max_parallel_agents": max_parallel_agents,
        "status": "in_progress", "rounds": rounds,
        "author": {"backend": author.name, "model": author.model, "max_retries": author.max_retries},
        "reviewer": {"backend": reviewer.name, "model": reviewer.model, "max_retries": reviewer.max_retries},
    }
    feedback = list(feedback or [])
    history_feedback = feedback
    approved, approved_text = None, ""
    previous_directory = None
    if rounds:
        history_feedback = rounds[-1].get("revision_feedback", rounds[-1]["findings"])
        feedback = rounds[-1].get("draft_feedback", history_feedback)
        for entry in reversed(rounds):
            directory = folder / f"round-{entry['round']:02d}"
            if draft := _read_saved_draft(output, directory, response_type, entry):
                previous = draft.model_dump(mode="json")
                previous_directory = directory
                break

    def save_report() -> None:
        pending = report.with_suffix(".json.tmp")
        pending.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(report)

    for number in range(len(rounds) + 1, max_rounds + 1):
        directory = folder / f"round-{number:02d}"
        directory.mkdir(exist_ok=True)
        candidate = directory / document
        attempt = {"round": number, "directory": directory.relative_to(output).as_posix()}
        structured_path = (directory / "draft.json").relative_to(output).as_posix()
        draft = (_read_saved_draft(output, directory, response_type, unfinished)
                 if unfinished and unfinished["round"] == number else None)
        initial_candidate = number == 1 and initial_draft is not None
        supplied = draft is None and initial_candidate
        if supplied:
            draft = initial_draft
            (directory / "draft.json").write_text(draft.model_dump_json(indent=2), encoding="utf-8")
        if draft is not None:
            attempt["structured_draft"] = structured_path
        rounds.append(attempt)
        save_report()
        label = f"{document} · 文档第 {rounds_used + number}/{rounds_used + max_rounds} 轮"
        if attempt_number > 1:
            label += f" · 修订批次 {attempt_number}"
        checkpoints = tuple(folder / f"round-{entry['round']:02d}" for entry in reversed(rounds[:-1])
                            if entry.get("verdict") == "error")
        calls = DocumentRound(output, directory, label, progress, resume, max_parallel_agents,
                              checkpoints, previous_directory)
        operation = "draft"
        try:
            if draft is None:
                calls.notify("独立起草")
                draft_context = {**context, "previous_draft": previous, "revision_feedback": feedback}
                if compose:
                    try:
                        draft = compose(calls, author, draft_instructions, draft_context)
                    except (AgentError, TemplateError):
                        raise
                    except DesignError:
                        if review_dependencies is None:
                            raise
                        calls.notify("独立起草 · 从本轮检查点重试未完成分段")
                        retry_calls = replace(calls, resume=True)
                        try:
                            draft = compose(retry_calls, author, draft_instructions, draft_context)
                        finally:
                            calls.generated[0] += retry_calls.generated[0]
                    (directory / "draft.json").write_text(draft.model_dump_json(indent=2), encoding="utf-8")
                else:
                    draft = calls.call(author, response_type, "draft", draft_instructions, draft_context)
            elif supplied:
                calls.notify("载入工程修订稿，继续校验与独立审核")
            else:
                calls.notify("复用本轮已完成的草稿，重新校验后继续审核")
            attempt["structured_draft"] = structured_path
            previous = draft.model_dump(mode="json")
            previous_directory = directory
            operation = "validation"
            rendered_text = render(draft, candidate)
            attempt["draft"] = candidate.relative_to(output).as_posix()
            attempt["sha256"] = hashlib.sha256(candidate.read_bytes()).hexdigest()
            save_report()

            operation = "review"
            calls.notify("独立审核")
            review_sections = (lambda: sections(draft)) if sections else None
            dependencies = review_dependencies(draft) if review_dependencies else None
            for review_calls in (calls, replace(calls, resume=True)):
                try:
                    verdict = _review_document(review_calls, reviewer, review_criteria, context, rendered_text,
                                               review_sections, inline_evidence=initial_candidate,
                                               dependencies=dependencies,
                                               unresolved_coverage=review_unresolved_coverage(draft)
                                               if review_unresolved_coverage else None)
                    break
                except (AgentError, TemplateError):
                    raise
                except DesignError as error:
                    if review_calls is not calls:
                        raise AgentError(f"独立审核分段仍未完成，可从当前轮继续：{error}") from error
                    calls.notify(f"独立审核 · 重试未完成分段 · {error}")
            (directory / "review.json").write_text(verdict.model_dump_json(indent=2), encoding="utf-8")
            attempt.update(verdict.model_dump(mode="json"))
            attempt["review_response"] = (directory / "review.json").relative_to(output).as_posix()
            feedback = history_feedback = attempt["findings"]
            if verdict.verdict == "approved":
                if isinstance(verdict, ProposalReviewVerdict) and verdict.reservations:
                    calls.notify(f"独立审核 · 通过，保留 {len(verdict.reservations)} 项后续核查")
                target = output / document
                pending = target.with_name(f"{target.name}.tmp")
                shutil.copyfile(candidate, pending)
                pending.replace(target)
                approved = draft
                approved_text = rendered_text
                record["status"] = "approved"
                record["approved_round"] = number
        except (AgentError, TemplateError) as error:
            # Backend and template failures cannot be fixed by another draft; stop instead of
            # consuming the review budget and reporting a misleading document rejection.
            attempt.update(verdict="error", findings=[{
                "location": operation, "issue": str(error),
                "correction": "自动修订无法继续。" if autonomous else "修复 AI 后端或 V04 模板后重新运行。",
            }])
            record["status"] = "error"
            record["error"] = str(error)
            save_report()
            raise
        except DesignError as error:
            issue = {"location": operation, "issue": str(error), "correction": "修正当前步骤并保留前次审核意见。"}
            if issue not in history_feedback:
                history_feedback = [*history_feedback, issue]
            # A round that only replayed earlier checkpoints cannot change its own result; change the
            # next round's inputs so the retry is a real attempt instead of burning the round budget.
            if operation != "draft" or not compose or calls.generated[0] == 0:
                feedback = history_feedback
            attempt.update(verdict="error", findings=[issue], revision_feedback=history_feedback, draft_feedback=feedback)
        save_report()
        if approved is not None:
            break
    else:
        record["status"] = "failed" if autonomous else "needs_human_review"
        record["final_findings"] = history_feedback
        if not autonomous:
            record["handoff"] = {
                "findings": history_feedback,
                "action": "请人工核对最后一轮草稿与审核记录。修正输入后可在原目录重新运行；"
                          "如果目录中已生成设计文件，请改用新的工程目录。",
            }
        save_report()
    return approved, report.relative_to(output).as_posix(), approved_text
