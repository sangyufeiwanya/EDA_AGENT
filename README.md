# EDA Agent

提交任务后，EDA Agent 直接创建或修改 KiCad 原理图，按功能块保存草图，并把器件选型、参数和接口约束落实到图纸。逐页审核、ERC 和视觉复核的发现会送回当前草图修订。所需的记录随工程一起交付。

## 通过 Codex Skill 运行

将 [eda-development](skills/eda-development/SKILL.md) 放在开发工作区的 `.agents/skills/eda-development/SKILL.md`。在 `E:\AI_WS\EDA_DEV` 中打开 Codex 并调用 `$eda-development`，提供设计任务和工程目录。Skill 会通过 `uv` 调用 `E:\AI_WS\EDA_AGENT` 的 CLI。 [Codex Skill 发现路径](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)

例如，输入「`$eda-development` 在 `E:\AI_WS\EDA_DEV\led_indicator` 新建 5 V 红色 LED 指示灯工程，使用两针输入排针和 330 Ω 限流电阻，只交付原理图。」

## 快速开始

克隆仓库后，在检出根目录用 uv 同步 `uv.lock` 中的依赖。环境建在 `.venv/`，uv 下载的 Python 3.12 放在 `.uv-python/`。最后一条命令输出 LangGraph 的 Mermaid 流程图，可以用来确认 CLI 和工作流已安装。 [uv](https://docs.astral.sh/uv/)

```powershell
$env:UV_PYTHON_INSTALL_DIR = Join-Path $PWD '.uv-python'
uv sync --locked
uv run --locked eda-agent graph
```

运行 EDA 任务需要本机安装 KiCad 10.0.x 或 10.99.x 及其符号库和封装库。若 CLI 未被自动发现，用 `--kicad-cli` 指定本机可执行文件。若库未被自动发现，用 `--library-root` 指定包含 `symbols/` 和 `footprints/` 的目录。本机原生器件库未命中时，导入立创物料需要访问 EasyEDA 接口，AI 阶段还需要已登录的 Codex CLI 或 Qoder CLI。 [KiCad](https://www.kicad.org/download/)

[STM32F103 最小系统板](examples/stm32/README.md) 是用 KiCad 10.99 验证的双层板示例，可直接打开查看并用 KiCad 复查 ERC 和 DRC。它使用通用库，可用于观察 EDA Agent 的立创物料来源拦截。开发任务需要提供工程目录，直接验证已有工程仍可使用 `runs/` 下的默认目录。

## 提交任务

```powershell
uv run --locked eda-agent run --new led_indicator --project-dir 'E:/AI_WS/EDA_DEV/led_indicator' --task '设计 5 V 红色 LED 指示灯，使用两针输入排针和 330 Ω 串联电阻' --schematic-only

uv run --locked eda-agent run 'E:/AI_WS/EDA_DEV/board/board.kicad_pro' --project-dir 'E:/AI_WS/EDA_DEV/board-layout' --task '整理功能分区和标注' --layout-only --schematic-only

uv run --locked eda-agent run 'E:/AI_WS/EDA_DEV/board/board.kicad_pro' --schematic-only
```

- 新建用 `--new PROJECT`，修改或验证用源 `.kicad_pro`、`.kicad_sch`。平铺多页工程使用 `.kicad_pro`。开发任务通过 `--task` 提供功能、接口、固定参数和修改范围，使用 `--project-dir` 指定新建或空的输出目录。
- `--schematic-only` 在原理图交付后停止。PCB 任务可用 `--width`、`--height` 等板规参数，或用 `--place REF X Y ANGLE` 固定封装位置。自动布局布线支持 2 至 16 个单单元封装器件。
- `--layout-only` 核对修改前后的位号、器件值、物理引脚、已命名网络、端点和明确的未连接标记。
- 验证任务同样执行逐页来源核查，按需用 `--review` 增加独立 AI 审核。
- `uv run --locked eda-agent run --help` 列出完整参数。

## 原理图迭代与交付

新建或修改任务载入工程后直接进入绘图。AI 对未固定的工程参数给出取值依据和验证方法，将绘图结果和可核对的证据写入项目。较大的任务可分轮补齐功能块。需要的新料号按 [easyeda2kicad skill](skills/easyeda2kicad/SKILL.md) 导入，后续绘制读取真实符号与封装文件。

新建工程按功能块执行。当前块先核验并导入所需立创物料，再用实际库中的引脚数据绘图。绘图调用关闭网页检索，缺少器件时返回该块补查。工作流在每块完成后保存 KiCad 图页和物料状态。多块工程从根页链接子页，重复通道按模板展开。阶段检查点记录已完成的块，当前块重试可以复用已核验的器件。

功能块选料时，若已知完整订货型号（MPN），会反查本地公共库及内置目录线索，优先把精确候选和可用的厂家文档交给 Agent。遇到搜索页不可用时，改查不同的官方产品来源，不反复请求同一页面。若回执只缺 C 编号，只有完整型号唯一命中时才补号；型号后缀不同、候选不唯一或已有冲突编号时，不自动替换。候选仍需经过厂家证据、实际导入和型号核对。缺件逐项保存在 `reports/schematic-blocks.json` 的 `pending_materials`，已验收的其他器件不能替代缺件。旧版 Web 的失败记录可在更新并重启后从“核验当前功能块物料”重试。

同一功能块内，若多次导入失败的候选明确指向完全相同的一组模板位号，原型号仍是待核验项，后续未验收的失败候选只作为 `material_candidate_observations` 保留，不增加器件需求或视为成功换型。位号范围、部分重叠、手工指定的替代料和已验收料不会被自动合并。补证时须提供完整位号集合；绘图按一份模板中独立器件数量校验，封装的多个单元不重复计数。

同型号补证：自主度 3 的新建任务在物料核验失败后，可向 `POST /api/runs/{id}/retry` 提交 `stage: "resolve_block_materials"` 和 `material_confirmation: {block, part}`，其中 `part` 包含 `refs, lcsc_part, mpn, datasheet_url, ratings, pin_mapping, package_and_pads`。仅针对当前未绘制块中唯一匹配的完整型号，不能同时换型。程序在重试子工程中重新核对文档、导入符号和封装、比对实际料号及型号，并在 `material_confirmations` 记录来源。只有该缺件解决且无其他待核验项时才直接进入绘图，绘图仍须使用该器件。补证资料的技术内容须事先核实。

已保存图页接线补证：同一连接器在不同页的用途不同。厂家引脚名称、额定值与工程接线分开记录；`project_usage` 只适用于指定图页与位号。自主度 3 新建任务中，若原审查指出连接器的 `pin_mapping` 矛盾，且旧检查点错误地把明确撤回的用途说明作为缺件，可单独通过同一重试接口提交 `stage: "resolve_block_materials"` 和 `material_usage: {block, ref, lcsc_part, mpn, pending_sha256, drawing_digest, pins}`。位号、网络填写模板原名，`pins` 是完整的脚号到网名映射。取原记录的 `drawing_digest`；`pending_sha256` 为对唯一原始缺件项执行 `json.dumps(gap, ensure_ascii=False, sort_keys=True, separators=(",", ":"))` 后按 UTF-8 计算的 SHA-256。未识别的说明、未解决的采购需求或物理连接不符均不能撤回。

无其他修改时只复核原图，不重画。若同一审查另有已核验且明确批准的双端同焊盘换型，须在 `material_usage` 内另列 `redraw: [{ref, from_lcsc, to_lcsc, mpn}]`。事前必须独立核实电气功能、极性、额定值和适用性；同焊盘不代表电气等效。换型保留其他器件、位号、位置、网络及未连接标记，逐页用 KiCad 实测网表后保存，仍须通过独立审图和 ERC。审计记录见功能块 `material_usages`。

同条审查另有未解决的电气问题时，不能把候选料视为已批准。用 `defer_design: [{ref, from_lcsc, to_lcsc, mpn, owners, reason}]` **代替** `redraw`，其中 `owners` 是包含当前块的责任块 ID 列表，`reason` 说明还要核实的约束。工作流只改接线证据，保留已装器件与候选料的不同身份，并在 `pending_design_findings` 记录原审查、图纸摘要和相关端点。未决设计在绘图阶段暂停；普通重试不会重新选料、自动换型或判定合格。

**跨页电源拓扑修订。** 对上述流程保留的唯一 24V 输入 / 5V 降压双页待审项，使用原任务、原后端、自主度 3、新建原理图模式，在 `needs_human_review` 暂停点向已认证的重试接口提交 `stage: "draw_function_block"` 和 `design_revision`。不能合并其他修复、换配置或提交自动执行脚本。字段如下：

- `finding_sha256`：对完整的 `pending_design_findings[0]` 用上述规范 JSON 算摘要，不是其中原始缺件的摘要。两页须恰为 `VIN_24V` 的原责任页。
- `owners`：两项，按原块 ID 分别填写 `{drawing_digest, drawing, materials}`。摘要取原记录；`drawing` 是完整的单页 `CompactDrawing`（模板位号）；`materials` 仅填新增的同型号证据格式。跨页共用的新料各填本页位号，技术证据必须一致。已核验物料直接复用。新料优先从公共缓存按原导入规则核验。
- `rail` 为 `VIN_24V`；`producer` 和 `converter_vin` 各为 `["模板位号","脚号"]`。保留端子接线，通过保险、保险后局部网的对地双向 TVS 和串联防反二极管供电。降压页须直接接该受保护轨，就地去耦，无第二输入保护链。
- `limits` 必须列出 `vin_max_v, tvs_standoff_v, tvs_clamp_v, pulse_a, waveform_us, converter_max_v, converter_abs_v`；除波形 `"8/20"` 或 `"10/1000"` 外均为正数，须核对同一脉冲下的数据。它们是待核验的设计假设，不是认证、温升或实测结论。
- `schematic_assumptions` 为原理图样机工况（LMR38020 必填）：`operating_case`、输入下限 `vin_min_v`、路径压降 `input_drop_v`、效率下限 `efficiency_floor`（0 到 1 之间）、外部连续供电能力 `source_available_a`、输出电压上限 `vout_max_v`、输出预算 `buck_output_budget_a`。分组 `load_budget: [{blocks, current_ma, basis, sources}]` 要覆盖 +5V 下游，`current_ma` 是该组全部副本、损耗折算到 +5V 的合计；`support_basis: [{basis, sources}]` 说明选型、降额、有效容量及环路等依据。每组附说明和 HTTPS 技术文档数组。独立复核会对照实际器件和副本计数检查估算；原理图通过不等于实板热、环路、瞬态或保护验证通过。

**样机分支与硬件放行分开。** 未指定浪涌、环境或认证要求的纯原理图任务，可在上述 `schematic_assumptions` 中提供 `prototype: {vout_min_v, ambient_max_c, clamp_reference: {basis, sources}, branches}`。钳位曲线的电流是 TVS 自身的厂家测试条件，不代表整板受到该脉冲，也不代表串联器件承受相同电流。分支共用字段 `ref`（实际位号）、`output_rail`、`group`（从 1 计的预算分组）、`input_budget_ma`、`load_ma`（输出负载）、`basis`、`sources`。已支持的 `kind`：

- `linear_regulator`：C6186，另填 `iq_ma`、`theta_ja_c_per_w`。检查压差、静态电流、室温与铜面积假设下的结温敏感性。
- `inverting_pump`：C11338，另填 `source_min_v`、`source_max_v`、`running_light_ma`、`effective_r_ohm`、`required_magnitude_v`。对照真实 XML 供电关系，估算带载负压幅值并检查开关轻载供电跨度。网名不保证电压。

独立审核须确认上游正常工作、钳位电压筛查、降压支撑与容量、原有问题、各支路，并逐项说明后续实板测量方法、判据及失败处置。只有确定的独立负轨不足且审核也明确判定该支路未通过时，才能单独保存通过的上游两页，按原图摘要在真实负轨责任块生成 `pending_branch_findings`，保留其他页和原队列，整图暂停且不得交付。其他未决项仍拒绝更新两页。样机的 `summary.json` 中 `release_status: "blocked"` 和 `power_validation` 独立于原理图状态；实板验证前不表示硬件合格。

若上游的容量结论取决于仍不合格的下游负轨，不能用“先通过上游”作为修订下游的前提。在同一个 `design_revision` 内可附 `regulated_branch`，字段沿用下文的负轨修订，唯 `finding_sha256` 指向同一份原始供电设计待审项。工作流先从未发布的网表计算并定位真实不足，再把负轨候选加入临时工程，对同一份完整网表验证端点、ERC 和所有负载。负轨独立审核及供电联合复审均通过才一次发布所有责任页；任何失败都保留原页和证据。只有不属于明确任务要求、且原理图矛盾已消除的实板浪涌配合，可作为明确未决的验证项保留；不视为批准，`release_status` 继续为 `blocked`。

排查失败时区分流程契约、真实设计与外部依赖。流程问题先定位哪个阶段接受、拒绝或丢失了证据，用原失败、同类变体和不得放行的反例验证通用修复。真实设计问题要更改电路并重新审核；外部依赖先核对环境、来源或接口。相同输入导致的确定性错误，不靠继续消耗重试次数解决。

审核按本页实际引脚、位号及未连接标识生成项目用途，不从复用料的旧用途推断接线。联合复核另存原始物料证据和全部旧问题；仅将已确认的旧接法示例与器件固有参数分开，不改公共库或其他工程。

只在新子工程中暂存两页。将原图、候选图分别用 KiCad 导出 XML 和 ERC，按所有图页的实体端点比对；其他页既有问题原样保留，最终全局 ERC 仍必须通过。只有通过完整引脚契约核验的指定器件才可沿用原有 Unspecified 告警规则。独立工程审核逐项确认旧问题后，才同时发布两页、记录 `reports/power-revision-*/audit.json` 并按原队列继续。拒绝时保留两张旧图和未决项，不回退到自由重绘。完整测试载荷见 `tests/test_design_revision.py`，其中模拟物料不可用于生产。

**单页稳压负轨续审。** 上游两页已通过、唯一旧负压泵仍因带载余量不足处于 `branch_pending` 时，可在同一认证重试接口单独提交 `stage: "draw_function_block"` 与 `rail_revision: {block, profile: "tps63700-4529", prototype_only: true, finding_sha256, drawing_digest, candidate_digest, drawing, materials}`。分别绑定原始 `pending_branch_findings[0]` 的规范 JSON 摘要、原模板摘要、完整新模板的 `schematic_blocks.drawing_digest`。只列新增物料证据，使用模板位号。不得混提换料、改配置或调整其他图页。示例见 `tests/test_rail_revision.py`。

该剖面只替换 TPS60403 及其专用支持件，保留磁珠、基准和负载接线。新支路从磁珠前 +5V 取电，TPS63700 使用 150 kΩ / 560 kΩ 反馈。按原始符号和厂家引脚表复核 SW 类型，禁止用 SW 电源标志消除 ERC。新子工程须通过单页与全图物理网表、ERC 差异、负载预算和独立工程复核；任一未过保留原图和未决问题。审计在 `reports/rail-revision-*/audit.json`。静态计算不保证断续模式稳压、启动或瞬态表现，仍须按样机清单实测，`release_status` 保持 `blocked`。

可拆附件：自主度 3 新建任务在当前未绘制块物料核验失败后，也可单独使用经认证的重试接口提交以下安装关系。只接受已复核的附件与排针组合、完整的原候选位号，以及本块已核验的排针和终端电阻。程序还会检查供应商原始符号、非焊接标记及排针实际间距。普通器件、仅文字声称的附件或不匹配的料号不会放行。

```json
{
  "stage": "resolve_block_materials",
  "material_accessory": {
    "block": "can_conn", "lcsc_part": "C5305", "mpn": "2.54",
    "mounts": [
      {"ref":"SH1","header":"JP1","resistor":"RT1","line1":"CAN1_H","line3":"CAN1_L"},
      {"ref":"SH2","header":"JP2","resistor":"RT2","line1":"CAN2_H","line3":"CAN2_L"}
    ]
  }
}
```

当前安装方案为 [C5305 可拆短路帽](https://www.lcsc.com/product-detail/C5305.html) 配 [C49257 三针排针](https://www.lcsc.com/product-detail/C49257.html) 和 [C114640 终端电阻](https://www.lcsc.com/product-detail/C114640.html)。短路帽不进 KiCad 原理图或 PCB；原始占位封装仅为核查证据。图纸保留排针、跨接 2–3 脚的 120 Ω 电阻和两条独立总线。另见 `reports/assembly-accessories.json` 的附件清单、实际安装位号及装配说明；仅按总线末端位置决定是否插接 1–2 脚。

自主度 3 的新建任务因物料核验失败时，可在原有 Web 重试接口 `POST /api/runs/{id}/retry` 的请求体中同时传入 `stage: "resolve_block_materials"` 和 `material_substitution` 对象。后者须给出当前未绘制块的 `block`、缺件原型号 `from_mpn`、拟用新型号 `mpn`、`lcsc_part`、厂家文档 `datasheet_url` 及比较参数和适用性依据 `basis`。仅限已经核对过的明确换型提案，不允许更改任务中指定的原型号、沿用旧器件的资料或把不同型号当作别名。换型只记录在本次重试子工程的 `material_substitutions`；原任务、原检查点、其他块和公共目录映射不变。新器件仍需提交完整证据、实际导入并在该块绘图时使用。该功能不自动判定两个型号电气等效。

来源审核逐位号核对全部实体器件，包括 DNP、测试点和沿用器件。每个器件的符号、封装和 `LCSC Part` 字段来自同一立创料号。开发任务逐料号记录厂家型号、额定参数、引脚和封装尺寸证据。来源或技术审核留有阻断项时，工作流先处理当前草图。审核通过后，执行 ERC 和网表导出，再生成 PDF、逐页 SVG 与视觉检查报告。需要 PCB 时，后续执行布局布线、DRC 和原理图一致性检查。

`agents.toml` 的 `max_schematic_rounds` 默认 5 轮，可设置 1 至 20。新建工程分别限制规划、各功能块的物料核验、绘图和接口修订，以及单页审核回执的重试。出现物理引脚与跨块接口冲突时，Agent 会修改相关块共享的网络定义，校验配对后重画受影响图页。已核验物料和其他图页可继续使用。已有工程的绘图和修订使用工程级轮数。每次运行的辅助程度由 `--autonomy` 或 Web 表单设置。

| 档位 | 行为 |
| --- | --- |
| 1 | 在完成原理图和 PCB 检查后人工确认，可填写意见打回。CLI 需要交互式终端。 |
| 2 | 默认。自动绘图与修订，遇到必须补齐的输入或修订用尽时交接。 |
| 3 | 自主尝试采用有依据的设计取值和有限修订，仍有阻断项时保留草图并以失败结束。 |

绘图结果与功能块的共享网络不一致时，首次校验失败就交给接口 Agent。它会看到实际草图的引脚连接、缺少或多出的网络，以及重复图页对应的其他功能块。若计划正确，只返修当前草图；若计划有误，先核对涉及的接口，再重绘受影响图页。修订后仍须通过原校验，未通过的图页不会交付。原计划未变时，重绘不会重置轮数上限。

仅重绘和修改共享计划是两种互斥的回执。仅重绘只返回具体绘图意见，不要求 Agent 复述接口描述或设计决策；程序保留已接受的计划。修改共享计划才允许提交功能块变更，仍须校验整份计划。

重复图页里，不带占位符的共享网络会在每个副本上使用同一个名字。缺少这类网络时，接口 Agent 若要保留计划重绘，必须逐网给出本模板上已放置器件的实际位号和引脚；空导线、孤立标签或其他网络已占用的引脚都不能补足端点。若各副本实际使用不同信号，应依据器件和对端证据修订接口计划，再对各图页重新校验。

接口修订被拒时，已接受的计划和图页不变。若某些共享网络只有一张图页，接口 Agent 会收到这几条网络修改前后所属的功能块及图页副本。下一轮可显式选择在被拒候选上补改对应块，或从已接受计划重新提交完整修订；两种方式都要重新校验整份计划。次数用尽时，失败原因会标明已用轮数。

`summary.json` 记录结果、失败阶段、反馈、轮数、后端及工程内文件路径。新建工程的 `reports/schematic-blocks.json` 记录功能块进度、已保存的图页、设计取值和厂家证据。已有工程使用 `reports/schematic-design.json` 记录设计取值、厂家证据和剩余工作。`reports/schematic-review.json` 记录逐页核查结果。CLI 退出码为 0（通过）、1（验证失败）、2（工具或输入错误）、3（需要人工介入）。

## AI 后端

在工作区修改 `agents.toml`，或通过 `--agent-config` 指定配置。支持已登录的 Codex CLI 和 Qoder CLI。Qoder 模型最高使用 `auto`。用 `--model` 覆盖当次运行使用的模型。

```toml
backend = "qodercli"
max_schematic_rounds = 5
max_retries = 1

[stages.schematic_design]

[stages.schematic_review]
backend = "codexcli"
```

每个后端可配置 `executable`、`model`、`timeout` 和 `max_retries`。各阶段可覆盖后端、模型、超时和重试次数。

## 跨项目复用立创器件

按完整立创料号（例如 `C8734`）精确查找，不按相近型号替代。先查同一用户的原生 KiCad 库，校验料号、符号关联封装及文件散列。仅画原理图时，也兼容读取以前配置的 `EDA_LCSC_CACHE` 或 CLI 的 `.local-run/lcsc-cache` 中的 JSON；验证通过即迁入新库。两者都未命中或损坏才调用 EasyEDA。项目复制自己的符号、封装及本次需要的模型，使用工程相对库表，不依赖公共库一直在线。完整导出不能由仅含符号/封装的旧记录冒充；供应商明确未提供模型，与封装引用了模型却没拿到文件，分别处理。数据手册、联网选型和 AI 调用不在此离线承诺内。

默认位置：
- Windows：`%LOCALAPPDATA%\EDA-Agent\kicad-parts`
- Linux：`${XDG_DATA_HOME:-~/.local/share}/EDA-Agent/kicad-parts`
- macOS：`~/Library/Application Support/EDA-Agent/kicad-parts`

例如在 PowerShell 中运行 `$env:EDA_KICAD_PARTS_DIR = 'D:\EDA\shared-parts'`，再从同一终端启动 CLI 或 Web 服务。每个料号下的 `schematic` / `full` 文件首个冒号前是当前版本目录名。版本目录中有 `lcsc_Cxxxx.kicad_sym` 和 `lcsc_Cxxxx.pretty`，`source/` 保留原始导出。新版本不会覆盖旧版本。

稳压器电容校核另存 `reports/regulator-cap-evidence.json`。原厂标称容量和直流偏置曲线按完整型号独立缓存，网络失败或无效响应不会入库。共享 KiCad 库已有符号和封装不等同于已有原厂曲线。原厂明确规定有效电容下限、但无法确认当前电压或对应型号曲线时，不放行；仅有典型曲线且未发现冲突会单独标记，不代表全温度和容差条件已通过。曲线快照位于共享库目录下的 `.electrical-evidence`，同一偏置曲线可用于重算不同实际电压。 目前自动取证支持三星 MLCC 的对应型号曲线；其他型号缺证时不冒用近似料号。

**手动在 KiCad 中使用**：在符号与封装库管理器中分别添加该版本的符号文件和 `.pretty` 目录，两个昵称均用 `lcsc_Cxxxx`；需要在其他工程中显示公共库的 3D 模型时，选 `full` 版本，并在 KiCad「配置路径」定义 `EDA_AGENT_PARTS` 为上述库根目录。软件不会修改用户全局库表。每个工程的复用、拒绝本机记录或远程导出情况可在 `reports/easyeda2kicad-Cxxxx.log` 核对。

## Web 界面

```powershell
uv run --locked eda-agent web --open
```

默认监听 `127.0.0.1:8420`，可用 `--port` 更换端口。Windows 下也可用 `start-web.bat` 和 `stop-web.bat`。界面和 CLI 共用工作流，支持新建、修改及验证工程，查看草图、逐页预览、报告和后端详细日志。

运行中可以暂停并继续。暂停期间中断的 AI 调用会在恢复时重做。Web 兼容旧运行的空白原理图检查点，继续时进入分块流程。功能块失败后可在新输出目录从该块的检查点重试，已核验的器件和已保存的图页随检查点恢复。含有既有电路的编辑继续按原图执行。QoderCLI 使用自身的上下文管理。在配置允许的重试次数内，工作流会尝试续接本次调用的会话，无法续接时按当前阶段的输入重试。历史记录位于 `.local-run/history.sqlite3`。“打开已有运行”可读取既有目录中的 `summary.json`。

### 已电气复核的原理图如何修整排版

若封签工程的视觉检查仍有错误，流程保留原图并在「渲染与视觉复核」停住，不再把文字重叠交给电气重绘。请在独立工程副本中调整文字位置、标签朝向或引线外观。分别从原工程与候选工程导出 KiCad XML 网表：

```shell
kicad-cli sch export netlist --format kicadxml --output before.xml original/BOARD.kicad_sch
kicad-cli sch export netlist --format kicadxml --output after.xml candidate/BOARD.kicad_sch
eda-agent verify-visual-netlist before.xml after.xml
```

退出码 0 表示器件和引脚网络等价；1 表示有差异，输出会列出位号和网络；2 表示输入无法核验。不覆盖原工程，也不把等价检查当作 ERC 或图面通过。候选还须重新检查 ERC 和 PDF/SVG，再单独交付。


### 功能块绘图失败如何分流

- 厂家引脚合同核查会区分确定的候选接线问题和证据缺口。接反、短接、飞跨电容未跨接等问题可交给绘图 Agent；电源角色无法识别或命名标记互相矛盾时，不把它伪装成接反，也不判通过，保留检查点等待核验。
- 对接线问题，流程记录规则、器件及物理端点。相同失败证据再次出现（含 A→B→A），即停止无效重绘；移动图元或改成同类电源网名不算进展。核验后可用 Web 原阶段重试，已保存图页不重新规划（如另有架构阻塞则另行处理）。
- 明确的电源网名只是设计声明，不是电压测量，也不是供电带载能力的证据。这个分流已接入厂家引脚合同；其他检验仍使用各自的修订机制。

### 冻结接线后如何修复排版

- 新建原理图首次渲染前，用实物位号、单元、料号、值、封装、物理引脚、网络和 NC 固化草稿；原始与冻结草稿各自保留。冻结表示后续排版不能改这些输入，不表示电气审查或硬件验证已经通过。
- 引线干涉先尝试确定性的局部避让；失败后只允许 Agent 提交已存在图元的坐标与旋转，不能换型、接线、改网络名或改接口。每个实际实例在写入前重新导出 KiCad 网表。冻结内容、物料或接口版本不匹配，不用旧草稿强行继续。
- 对有精确原厂封装绑定的 I²C 地址器件，逐页审核前从整套原生网表核对实例的 SCL/SDA 和地址脚。已证实同一对总线上的相同地址先停在地址分配检查；未知绑带状态只作为待核实证据，不猜成低电平，也不自动改线。证据见 `reports/i2c-straps.json`。

### 已验收器件的库符号极性修订

已验收立创料号与原厂引脚图不一致时，不应把它当成缺件反复选型。只有精确料号、原厂文档字节、旧符号和封装均匹配复核记录时，才允许在原物料检查点创建新副本进行审核修订。复核器保留实际物理焊盘和连接，仅校正符号编号；写入前对比整套 KiCad 原生网表，任何位号端点变化均拒绝保存。修订后重新进行电气审核，其他未决问题不会随之通过。
