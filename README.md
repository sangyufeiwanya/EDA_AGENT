# EDA Agent

LangGraph 编排电路分析、功能分区、原理图布局规划及绘制验证。工作流直接读写 KiCad `.kicad_sch`。所有运行均在 ERC 前逐页核查实体器件和封装的立创商城来源。通过原理图验证后，KiCad 导出网表、PDF 和逐页 SVG。需要 PCB 时，工作流继续执行布局布线和 DRC。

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

运行 EDA 任务需要本机安装 KiCad 10.0.x 或 10.99.x 及其符号库和封装库。若 CLI 未被自动发现，用 `--kicad-cli` 指定本机可执行文件。若库未被自动发现，用 `--library-root` 指定包含 `symbols/` 和 `footprints/` 的目录。导入立创物料时需要访问 EasyEDA 接口，AI 阶段还需要已登录的 Codex CLI 或 Qoder CLI。 [KiCad](https://www.kicad.org/download/)

[STM32F103 最小系统板](examples/stm32/README.md) 是用 KiCad 10.99 验证的双层板示例，可直接打开查看并用 KiCad 复查 ERC 和 DRC。它使用通用库，可用于观察 EDA Agent 的立创物料来源拦截。开发任务需要提供工程目录，直接验证已有工程仍可使用 `runs/` 下的默认目录。

## Web 界面

不安装 KiCad 插件也能操作工作流。启动本地 Web 界面：

```powershell
uv run --locked eda-agent web --open
```

默认监听 `127.0.0.1:8420`，可在浏览器打开操作页。界面提供新建设计、修改已有工程和验证已有工程三种模式。表单里的源工程、输出目录、模板目录和 KiCad 路径都带服务器端目录浏览，也可以填写板规、固定封装位置、后端配置路径和模型覆盖。任务提交后在后台运行同一个 LangGraph 工作流。

进度区分别显示文档审核轮次、当前分段、AI 首次调用和单段重试次数。并行任务的详细日志带有分段名称。“展开详细日志”可按阶段查看器件查询、后端返回的工具结果、公开的模型进度或推理摘要，以及 KiCad 和器件导入输出。详细程度取决于后端实际发出的事件。

每个正在运行的 AI 调用约每 30 秒记录一次状态。心跳显示正在等待的工具、最近一次可见活动或会话等待状态，并记录这段时间收到的可见事件数和 CLI 输出字节数。

Web 运行会请求 Qoder CLI 的增量回复。「展开详细日志」随页面轮询追加公开文本，约每 1–2 秒可看到新内容。工具事件、整段回复及 30 秒状态也会继续记录。旧版 CLI 拒绝增量选项时，自动使用整段消息输出。

运行中可暂停和继续。暂停会中断正在等待结果的所有 AI 调用，继续时重做被中断的调用，沿用各自的重试次数和已完成分段。本地工具在安全的阶段或工具边界暂停。暂停后或运行结束后可选择已保存的阶段重试。新运行从该阶段的检查点恢复，在新的输出目录继续，并读取当前后端配置。需求或方案阶段因服务中断或工具错误结束后，使用“继续”可保留已完成的审核轮次，从未完成的轮次恢复，并复用可重新校验的草稿及输入一致的已完成分段。

运行记录、详细日志和阶段检查点保存在工作流目录的 `.local-run/history.sqlite3`，启动时自动加载。“打开已有运行”可以导入包含 `summary.json` 的旧目录。删除已结束的运行记录会移除历史条目、日志和检查点，工程文件仍在原输出目录。同一时间只运行一个任务。

运行结束后可在页面查看 `summary.json`、ERC/DRC 报告、设计需求与设计方案 Word 文档，以及 PDF 和逐页 SVG 预览。运行目录中的文件可以浏览和下载。修改状态和读取详细日志需要页面令牌。可用 `--port` 更换端口，`--open` 在启动后打开浏览器。需要局域网访问时可指定 `--host 0.0.0.0`。

### 一键启动与停止（Windows）

双击 `start-web.bat` 在后台启动，默认端口 8420，就绪后自动打开浏览器；也可在命令行运行 `start-web.bat 8421` 指定端口。服务进程位于最小化的“EDA Agent Web”控制台窗口，PID 和端口记录在 `.local-run/` 下；重复运行只会打开已有实例。

双击 `stop-web.bat` 停止服务。停止脚本只会结束 PID 记录中且命令行确认属于本项目的进程，不会误杀其他程序；若服务不是由启动脚本拉起的，会提示端口占用情况。

### 运行失败后的报告与处理

运行未通过时，Web 端在“运行文件”下显示草稿、审核记录和验证报告。1、2 档的 `summary.json` 可包含带问题说明和处理步骤的 `handoff`，CLI 和 Web 都会显示这些步骤。3 档以失败或工具错误结束并保留报告。

- **需求或方案达到审核轮次上限仍未通过**。1、2 档以退出码 3 交接，3 档以退出码 1 结束。审核报告列出阻塞项和末轮草稿。1、2 档可通过面板或 CLI 的 `--approve requirements`、`--approve proposal` 明确接受末轮草稿，或者按修订输入重新起草和审核。
- **原理图审核或工程验证未通过**（退出码 1）。开发任务从原任务和交付范围重新运行，保留需求和方案核对。已有工程的独立验证可以在 KiCad 中修正工作副本后使用“用修复后的工程继续验证”。
- **后端、模板或环境错误**（退出码 2）。根据日志定位出错的 CLI、模板或 KiCad 配置。

“重新运行”和“继续验证”使用新的输出目录，避免覆盖上一次运行的证据；面板会自动填入上次的任务、板规、固定位置和高级路径，提交前仍可修改。“接受草稿并继续”在原运行目录内继续，因为需要读取该目录中的审核记录和结构化草稿。

### AI 辅助程度

每次运行可以选择 1 至 3 档，Web 表单的“AI 辅助程度”和 CLI 的 `--autonomy` 均可设置，默认 2 档。`summary.json` 记录 `autonomy`、`human_approvals` 和 `autonomy_notes`，供核对运行配置、人工确认和自动修订。

| 档位 | 行为 |
| --- | --- |
| 1 | 在需求、方案、原理图、PCB 四个交付节点暂停等待人工确认。可通过、填写意见打回或取消运行；打回必须填写修改意见，并重做当前节点：需求/方案带意见重新起草，原理图带意见重新绘制，PCB 换用下一种布线策略。连续打回超过上限时以 `needs_human_review` 结束。CLI 使用 1 档需要交互式终端。 |
| 2 | 默认档位。只在 AI 无法完成时请求人工，例如文档审核轮次用尽、原理图审核或工程验证未通过。 |
| 3 | 全自主。AI 为未明确的规格给出可验证的设计取值和依据，按审核发现自动修订。需求、方案、物料来源和电气检查通过后才推进，重试用尽时以 `failed` 结束并保留报告。 |

### 选择 AI 后端

在项目根目录的 [agents.toml](agents.toml) 中，顶层 `backend` 是全局默认后端，可选 `codexcli` 或 `qodercli`。每个 AI 阶段可在自己的 `stages` 表里覆盖 `backend` 或 `model`，并复用该 CLI 已保存的登录状态。 [Codex CLI](https://learn.chatgpt.com/docs/non-interactive-mode) · [Qoder CLI](https://docs.qoder.com/cli/run-in-scripts)

```toml
backend = "codexcli"
max_document_rounds = 5
max_parallel_agents = 3
max_retries = 1

[backends.qodercli]
# executable = "qodercli"
model = "auto"
# timeout = 1200

[stages.design_plan]
backend = "qodercli"
model = "auto"
timeout = 1800
max_retries = 2

[stages.schematic_review]
backend = "qodercli"
```

| 阶段 | 配置表 |
| --- | --- |
| 设计需求起草 | `[stages.design_requirements]` |
| 设计需求审核 | `[stages.requirements_review]` |
| 设计方案起草 | `[stages.design_plan]` |
| 设计方案审核 | `[stages.proposal_review]` |
| 原理图布局规划 | `[stages.schematic_layout]` |
| 原理图设计 | `[stages.schematic_design]` |
| 逐条审核 | `[stages.schematic_review]` |

省略阶段配置时，使用全局 `backend` 和该后端在 `[backends.<后端>]` 中的默认模型。只填阶段 `model` 时，后端沿用全局默认。只填阶段 `backend` 时，模型取所选后端的默认配置。后端也省略 `model` 时，由 CLI 选择默认模型。上例中，原理图设计阶段使用全局 Codex 设置，审核阶段使用 Qoder 的 `auto` 模型。

需求和方案在每个文档审核轮次都按三个步骤起草。

1. 一个 Agent 生成正文最多 5,000 字的框架，确定章节、共有约束及归属。需求框架分配已有需求编号，方案框架确定模块接口和位号归属。
2. 每个章节由独立 Agent 起草，章节并发量受 `max_parallel_agents` 限制。需求章节写明目标及验收条款，方案章节完成器件选型及引脚网络，再补齐需求覆盖。大章节可以继续拆分。
3. 等全部章节结束后，一个 Agent 根据各章摘要汇总全局设计，必要时定点读取条款，协调少量跨章节表述。汇总触及输出上限时，自动用更小的输入完成简要汇总。工作流将章节及汇总结果合成完整 Markdown 文档，再交独立 Agent 审核。

长文档各段并行审核，各段通过后再核对跨段一致性及总体覆盖。框架、章节响应、汇总输入与日志随每轮报告保存，继续运行时可复用输入一致的已完成步骤。

方案起草和方案审核阶段可检索立创商城及制造商的公开资料。新选或替换的实体器件在方案中记录厂家资料链接、订货封装及参数、管脚和机械尺寸的核对位置。选型所需证据缺失会阻止绘图。

`timeout` 控制每次 AI 调用尝试允许的秒数，默认 900 秒。`max_retries` 控制单次 AI 调用的额外重试次数，默认 `1`，设置为 `0` 时只调用一次。普通超时、CLI 失败、响应缺失和校验失败共用该次调用的重试预算。后端明确报告输出达到上限时，可拆分的文档段会继续细分，最小分段仍超限时记录为工具错误。这两个设置都按阶段、后端、全局的顺序取值。

顶层 `max_document_rounds` 设置设计需求和设计方案各自的审核轮次上限，含首次起草和审核，默认 `3`，最小为 `1`。审核结论为 `revise` 时进入下一轮。原理图审核触发的自动方案修订沿用方案剩余轮次。运行摘要和审核报告会记录轮次上限。

顶层 `max_parallel_agents` 控制同一阶段独立分段同时运行的 Agent 数，默认 `3`，设为 `1` 时按分段顺序执行。每个分段沿用所属阶段的后端、模型、超时和重试设置。

`executable` 可填 PATH 中的命令、完整路径或相对于配置文件的路径，例如 `./tools/qodercli.exe`。省略时自动查找 CLI，也可通过 `EDA_CODEX_CLI` 或 `EDA_QODER_CLI` 指定命令。`--model` 会覆盖本次运行所有 AI 阶段的模型。`--agent-config` 可指定另一份 TOML 配置。直接验证已有工程时，可省略 `--task` 和 `--review`，程序执行物料来源审核和 KiCad 验证。

### 修改现有原理图并生成 PCB

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --project-dir .\projects\r1_update --task "把 R1 的阻值改为 470R，保留现有连接"
```

使用 `--task` 修改现有工程时，需求通过后将原理图工作副本放到指定目录，KiCad 导出源网表供方案审核和电路分析使用。用 KiCad 打开指定目录中的 `.kicad_pro`。`summary.json` 的 `agent_backends` 记录各阶段的后端和模型，模型值为 `null` 时沿用对应 CLI 的默认模型。

原理图布局、绘制和逐页审核使用内置的工程级电子原理图绘制规范。现有设计缺陷写入阶段结果供评审。 [原理图角色规范](src/eda_agent/templates/schematic_role.md)

仅优化现有版面时，使用 `--layout-only`。工作流逐网比较源网表和最终网表，核对实体器件、参数、引脚、明确命名的网络和显式 NC。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --project-dir .\projects\layout_update --task "整理功能分区，缩短局部连线" --layout-only --schematic-only
```

### 从自然语言新建原理图

```powershell
uv run --locked eda-agent run --new my_indicator --project-dir .\projects\my_indicator --task "设计 5 V 红色 LED 指示灯。用两针输入排针、330 欧串联电阻和红色 LED，分配实际 KiCad 封装。" --schematic-only
```

`--schematic-only` 在网表核对、PDF 和逐页预览导出及视觉复核后结束。要从已使用立创物料的现有原理图直接验证并生成 PCB，可以省略 `--task`。需要追加 AI 逐页检查时，传入 `--review`。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --width 32 --height 18
uv run --locked eda-agent graph
```

## 逐页审核

设计方案按制造商完整型号和立创商城 `C` 编号选型。工作流按照 [easyeda2kicad skill](skills/easyeda2kicad/SKILL.md) 将相同编号的符号和封装导入输出工程的 `libraries/`，并在原理图中保留 `LCSC Part`。导入需要访问 EasyEDA 的物料接口。

`C8734` 有经厂家资料校核的工程库修订。原始导入文件保存在 `libraries/`，修订版保存在 `libraries/reviewed/`，库表和原理图使用同一修订版。`reports/lcsc-C8734-revision.json` 记录修订依据和文件哈希。

使用 `--task` 的设计运行会在原理图生成后自动进行 AI 审核。对于已有工程，可以启用 AI 审核与后续验证。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --review --schematic-only
```

使用 AI 审核时，每个 KiCad 页实例按页码执行检查。每项独立启动会话，读取当前页、设计文档及相关页接口。合法修改写入工作副本。已有布局规划时，布局一致性校验与渲染复核负责版面检查。 [逐页检查清单](src/eda_agent/templates/schematic_checklist.json)

所有运行都对最终原理图逐页执行来源检查。程序以每个实体器件的 `LCSC Part` 核对导入结果、工程库和实际分配的封装，纯虚拟电源符号与旗标除外。缺少料号、找不到对应库、无法导入或符号与封装不匹配时，报告列出失败位号并阻止 ERC。已有工程需提供工程库表并使用导入的库。仓库中使用通用库的旧样例可用于观察来源审查失败报告。

审核支持层次页、重复实例及 KiCad 10 平铺页。共享子页的每个实例分别审核，物理文件上的修改会反映到全部实例。导入平铺工程时使用 `.kicad_pro` 入口，以读取工程声明的顶层页。 [KiCad 多页说明](https://docs.kicad.org/10.0/en/eeschema/eeschema.html)

`reports/schematic-review.json` 随进度更新，记录每次审核的页码、实例路径、检查项、结论及日志位置。3 档会尝试自动修订。审核指出器件、电路或网络在方案中缺失时，可在剩余的方案审核轮次内自动返回一次方案修订和独立审核。原理图审核仍有阻断时在 ERC 前结束。审核通过后执行 ERC、方案核对和所选交付范围的后续检查。

## 阶段文档

开发时，工作流按 `模板/` 下的 V04 模板结构生成 Markdown 文档，保留章节、表格、编号和验收内容，并在 `summary.json` 的 `artifacts` 中登记相对路径。每份文档由独立会话起草和审核，两种角色可在 `agents.toml` 中分别选择后端和模型。需求审核通过后才起草方案，方案逐项对应已审核的 `REQ` 编号。方案审核通过后进入原理图设计。

起草 Agent 根据上一轮发现修订，草稿通过程序校验后，由独立审核 Agent 审阅正文并给出结论。后端或模板出错时按工具错误结束，调用日志记录尝试次数。结构化响应校验在同一轮内用尽重试次数后，当前轮记录校验错误。达到文档审核轮次上限仍未通过时保留审核报告和末轮 Markdown 草稿。1、2 档结束于 `needs_human_review`，3 档结束于 `failed`。

| 阶段 | 输出 | 内容 |
| --- | --- | --- |
| 需求审核通过 | `design_requirements.md` | 功能、性能、结构和环境要求、验收标准与待确认事项 |
| 方案审核通过 | `design_proposal.md` | 器件选型、模块电路、管脚网络、PCB 约束和逐条需求验证 |
| 文档各轮审核 | `reports/design_requirements/review.json`、`reports/design_proposal/review.json` | 每轮记录、草稿路径、审核结论及阻断项 |
| 电路理解 | `reports/circuit-analysis.json` | 实体器件、符号单元、引脚坐标、源网表与计划网络 |
| 功能分区 | `reports/functional-partition.json` | 主模块归属、模块间网络及其端点 |
| 布局规划 | `reports/schematic-layout.json` | 图纸方向、网格与间距、模块边界、器件坐标与朝向、引脚出线方向、导线、标签及 NC |
| 绘制与验证 | `reports/layout-conformance-*.json`、`reports/erc.json`、`reports/netlist.xml` | 每轮布局差异、ERC 和最终连通关系 |
| 渲染复核 | `preview/attempt-*/schematic.pdf`、`svg/`、`visual-review.json` | 完整 PDF、逐页 SVG 和渲染后检查结果 |

布局候选须通过程序校验，绘图节点才会执行。规划中的坐标以 KiCad 页面左上角为原点，单位为毫米。程序根据导入符号和元件姿态计算引脚坐标及出线方向，并核对成图的器件位置、模块框、导线、标签和 NC。

布局不一致时按当前规划重绘。渲染复核发现文字重叠或越界等错误时，把问题坐标反馈给布局规划节点。1、2 档自动绘制最多三稿，3 档最多五稿。各稿保留布局校验和产生的预览报告。视觉检查基于 KiCad 的 SVG 字形和图纸几何，并记录导线交叉等提示。直接验证已有工程时，工作流同样导出预览并记录视觉结果。

### 使用自定义模板

开发任务从工作区 [模板](模板) 中的 `R.FM000042 电路板设计需求V04.docx` 和 `R.FM000043 电路板设计方案V04.docx` 读取封面和升版记录字段。可在 `--templates-dir` 指定的目录中提供保留 V04 表格结构的同名文件。

后续 Agent 采用审核通过的 Markdown 文档作为设计依据。直接验证现有工程时，可通过同一参数覆盖 Markdown 基线模板。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --project-dir .\projects\verification --templates-dir .\my-templates
```

使用 `{{ 字段名 }}` 插入内容。模板可以选择所需字段。

| 模板 | 可用字段 |
| --- | --- |
| 两份共用 | `project`、`scope`、`board_constraints`、`acceptance`、`requested_work`、`source_schematic` |
| 设计方案 | `requirements_link`、`schematic_plan`、`component_table`、`module_circuits`、`critical_connections`、`pcb_plan`、`erc_plan` |

已有验证用方案模板可继续使用 `schematic_link`、`netlist_link`、`design_changes`、`net_table` 和 `erc_result`。`net_table` 可承载关键连接。

## 工作流和参数

```mermaid
flowchart LR
    directory[初始化指定工程目录] -->|开发任务| requirements[起草设计需求]
    requirements --> reqReview[独立审核需求]
    reqReview -->|退回且还有轮次| requirements
    reqReview -->|通过| source[读取或初始化 KiCad 工程]
    source --> proposal[按通过的需求起草设计方案]
    proposal --> planReview[独立审核方案]
    planReview -->|退回且还有轮次| proposal
    reqReview -->|轮次用尽| blocked[1、2 档交接，3 档结束]
    planReview -->|轮次用尽| blocked
    blocked --> result[运行摘要]
    planReview -->|通过| analysis[发布电路与引脚网络分析]
    analysis --> partition[建立功能分区]
    partition --> layout[生成并校验布局规划]
    layout --> ai[按规划绘制原理图]
    directory -->|直接验证现有原理图| baseline[输出基线文档]
    baseline --> review[逐页审核并核查立创物料来源]
    ai --> review
    review -->|3 档且方案可修订| proposal
    review -->|3 档且原理图可修订| ai
    review -->|通过| erc[布局一致性、KiCad ERC 与网表核对]
    erc -->|布局不一致且可重试| ai
    erc -->|通过| preview[PDF、逐页 SVG 与视觉复核]
    preview -->|视觉错误且可重试| layout
    preview -->|通过且需要 PCB| place[根据网表放置封装]
    place --> route[双层布线]
    route --> drc[DRC 和原理图一致性检查]
    drc -->|可重试的布线问题| route
    erc -->|校验失败| result
    review -->|仍有问题或执行失败| result
    preview -->|仅原理图或视觉复核失败| result
    drc --> result
```

| 参数 | 用途 |
| --- | --- |
| `--project-dir`、`--out` | 指定新建或空的工程目录，使用 `--task` 时必填。两者为同一参数 |
| `--templates-dir` | 覆盖同名的 V04 源模板或现有工程验证用 Markdown 模板 |
| `--review` | 对已有原理图或工程追加 AI 逐页检查 |
| `--autonomy 1\|2\|3` | AI 辅助程度：1 逐交付节点人工确认，2 仅阻塞时请求人工（默认），3 全自主 |
| `--approve requirements`、`--approve proposal` | 1、2 档接受人工审核交接目录中最后一轮文档草稿并继续，需同时提供 `--task` |
| `--layout-only` | 与现有工程和 `--task` 一起使用，要求保留源网表电气设计 |
| `--agent-config` | 指定 AI 后端配置文件，默认读取 `agents.toml` |
| `--codex-cli` | 覆盖使用 `codexcli` 的阶段的可执行文件路径 |
| `--model` | 覆盖配置中的模型，适用于本次运行的各个 AI 阶段 |
| `--kicad-cli` | 指定 KiCad 10.0 或 10.99 的 CLI，也可用 `KICAD_CLI` |
| `--library-root` | 指定包含 `symbols/` 和 `footprints/` 的 KiCad 数据目录，也可用 `KICAD_LIBRARY_ROOT` |
| `--width`、`--height` | 板宽和板高，默认 32 × 18 mm |
| `--track-width`、`--clearance`、`--edge-clearance` | 线宽、铜间距和铜到板边间距，单位为 mm |
| `--via-diameter`、`--via-drill` | 贯通孔外径和钻径，单位为 mm |
| `--place REF X Y ANGLE` | 固定某个封装的位置和旋转角，可重复传入。角度支持 0、90、180、270 |

Web 界面使用 `eda-agent web [--host ADDR] [--port PORT] [--open] [--pid-file PATH]` 启动，调用同一套工作流和默认参数；界面中的三种模式分别对应 `--new`、带 `--task` 的现有工程和省略 `--task` 的现有工程。

程序会查找工作区内的 `.eda-tools/kicad/bin`、`PATH` 和 Windows 默认的 KiCad 10.0 安装位置。使用自定义 KiCad 库时，源工程旁的 `sym-lib-table` 和 `fp-lib-table` 可引用本地 KiCad 格式的库。生成工程的符号库表保留对源库的引用。

退出码 `0` 表示通过，`1` 表示规则检查未通过，`2` 表示输入、环境或工具错误，`3` 表示文档审核需要人工接入。后端配置、模板、KiCad CLI 和符号库在写入设计文件前完成预检；预检或文档阶段失败后，如果输出目录中只有 `reports/`、`summary.json` 和文件工具生成的 `.kicad-config/`，可直接复用该目录重新运行，其余情况仍需新建目录。AI 修改稿由程序检查 S 表达式和根 UUID，再写入新工程。ERC 和 DRC 的错误或警告都会阻止通过。可在 `reports/` 查看模型提出的文本修改、KiCad 原始报告及网表。

PCB 生成功能面向 2 至 16 个单单元器件的小型矩形双层板，支持顶层 SMD 和常见通孔封装。平铺工程使用 KiCad 导出的完整 XML 网表核对 PCB 的器件、字段、实例路径和焊盘网络，并运行 KiCad DRC。
