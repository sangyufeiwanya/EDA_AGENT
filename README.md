# EDA Agent

LangGraph 编排电路分析、功能分区、原理图布局规划及绘制验证。工作流直接读写 KiCad `.kicad_sch`。所有运行均在 ERC 前逐页核查实体器件和封装的立创商城来源。通过原理图验证后，KiCad 导出网表、PDF 和逐页 SVG。需要 PCB 时，工作流继续执行布局布线和 DRC。

## KiCad 插件（Windows）

在工作区根目录运行一次安装脚本。脚本使用 uv 建立工作区内的 `.venv-kicad-plugin`，并在当前用户的 KiCad 插件目录注册 EDA Agent。KiCad 文档目录自定义时可传入 `-PluginsDir` 指向实际的 `10.0/plugins`。

```powershell
.\install-kicad-plugin.ps1
```

使用自己的 KiCad 10.99 安装时，用 `-KiCadBin` 指定安装目录。插件会注册到对应版本，并使用该目录里的 KiCad CLI 运行工作流。

```powershell
.\install-kicad-plugin.ps1 -KiCadBin 'D:\Program Files\KiCad\10.99\bin'
```

1. KiCad 10.99 使用 IPC 入口。在「首选项 → 插件」中启用 KiCad API，再打开 PCB 编辑器，从工具栏启动 **EDA Agent**。KiCad 10.0 也可直接从「工具 → 外部插件 → EDA Agent」启动。 [KiCad 插件开发文档](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/for-addon-developers/)
2. 插件会尝试识别当前 PCB 对应的工程。保存原理图后运行，或通过「浏览」选择其他 `.kicad_pro` 或 `.kicad_sch`。平铺多页工程请选择 `.kicad_pro`。
3. 选择 AI 修改、新建、逐页审核或 KiCad 验证，按需要输入设计需求和板尺寸，再点「运行工作流」。勾选「在原理图验证后结束」可在 ERC 和网表核对后结束。后端配置继续读取工作区的 `agents.toml`，可用窗口中的「后端配置」打开。
4. 在窗口查看当前阶段和逐项审核进度。运行结束后，点「打开结果工程」或「打开输出目录」查看 `runs/` 中的工程副本、设计文档和验证报告。

## 快速开始

克隆仓库后，在检出根目录用 uv 同步 `uv.lock` 中的依赖。环境建在 `.venv/`，uv 下载的 Python 3.12 放在 `.uv-python/`。最后一条命令输出 LangGraph 的 Mermaid 流程图，可以用来确认 CLI 和工作流已安装。 [uv](https://docs.astral.sh/uv/)

```powershell
$env:UV_PYTHON_INSTALL_DIR = Join-Path $PWD '.uv-python'
uv sync --locked
uv run --locked eda-agent graph
```

运行 EDA 任务需要本机安装 KiCad 10.0.x 或 10.99.x 及其符号库和封装库。若 CLI 未被自动发现，用 `--kicad-cli` 指定本机可执行文件。若库未被自动发现，用 `--library-root` 指定包含 `symbols/` 和 `footprints/` 的目录。导入立创物料时需要访问 EasyEDA 接口，AI 阶段还需要已登录的 Codex CLI 或 Qoder CLI。Windows 的 KiCad 插件在每份检出中按上文注册。 [KiCad](https://www.kicad.org/download/)

[STM32F103 最小系统板](examples/stm32/README.md) 是用 KiCad 10.99 验证的双层板示例，可直接打开查看并用 KiCad 复查 ERC 和 DRC。它使用通用库，可用于观察 EDA Agent 的立创物料来源拦截。运行自己的工程时，默认产物写入本机 `runs/`。

### 选择 AI 后端

在项目根目录的 [agents.toml](agents.toml) 中，顶层 `backend` 是全局默认后端，可选 `codexcli` 或 `qodercli`。每个 AI 阶段可在自己的 `stages` 表里覆盖 `backend` 或 `model`，并复用该 CLI 已保存的登录状态。 [Codex CLI](https://learn.chatgpt.com/docs/non-interactive-mode) · [Qoder CLI](https://docs.qoder.com/cli/run-in-scripts)

```toml
backend = "codexcli"

[backends.qodercli]
# executable = "qodercli"
model = "auto"

[stages.design_plan]
backend = "qodercli"
model = "auto"

[stages.schematic_review]
backend = "qodercli"
```

| 阶段 | 配置表 |
| --- | --- |
| 设计方案 | `[stages.design_plan]` |
| 原理图布局规划 | `[stages.schematic_layout]` |
| 原理图设计 | `[stages.schematic_design]` |
| 逐条审核 | `[stages.schematic_review]` |

省略阶段配置时，使用全局 `backend` 和该后端在 `[backends.<后端>]` 中的默认模型。只填阶段 `model` 时，后端沿用全局默认。只填阶段 `backend` 时，模型取所选后端的默认配置。后端也省略 `model` 时，由 CLI 选择默认模型。上例中，原理图设计阶段使用全局 Codex 设置，审核阶段使用 Qoder 的 `auto` 模型。

`executable` 可填 PATH 中的命令、完整路径或相对于配置文件的路径，例如 `./tools/qodercli.exe`。省略时自动查找 CLI，也可通过 `EDA_CODEX_CLI` 或 `EDA_QODER_CLI` 指定命令。`--model` 会覆盖本次运行所有 AI 阶段的模型。`--agent-config` 可指定另一份 TOML 配置。直接验证已有工程时，可省略 `--task` 和 `--review`，程序执行物料来源审核和 KiCad 验证。

### 修改现有原理图并生成 PCB

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --task "把 R1 的阻值改为 470R，保留现有连接"
```

使用 `--task` 修改现有工程时，KiCad 先导出源网表，供设计方案和电路分析使用。修改后的工程写入 `runs/` 下的新目录。用 KiCad 打开输出中的 `.kicad_pro`。`summary.json` 的 `agent_backends` 记录各阶段解析得到的后端和模型，模型值为 `null` 表示沿用对应 CLI 的默认模型。

四个 AI 节点共用内置的工程级电子原理图绘制规范。现有设计缺陷写入阶段结果供评审。 [原理图角色规范](src/eda_agent/templates/schematic_role.md)

仅优化现有版面时，使用 `--layout-only`。工作流逐网比较源网表和最终网表，核对实体器件、参数、引脚、明确命名的网络和显式 NC。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --task "整理功能分区，缩短局部连线" --layout-only --schematic-only
```

### 从自然语言新建原理图

```powershell
uv run --locked eda-agent run --new my_indicator --task "设计 5 V 红色 LED 指示灯。用两针输入排针、330 欧串联电阻和红色 LED，分配实际 KiCad 封装。" --schematic-only
```

`--schematic-only` 在网表核对、PDF 和逐页预览导出及视觉复核后结束。要从已使用立创物料的现有原理图直接验证并生成 PCB，可以省略 `--task`。需要追加 AI 逐页检查时，传入 `--review`。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --width 32 --height 18
uv run --locked eda-agent graph
```

## 逐页审核

设计方案按制造商完整型号和立创商城 `C` 编号选型。工作流按照 [easyeda2kicad skill](skills/easyeda2kicad/SKILL.md) 将相同编号的符号和封装导入输出工程的 `libraries/`，并在原理图中保留 `LCSC Part`。导入需要访问 EasyEDA 的物料接口。

使用 `--task` 的设计运行会在原理图生成后自动进行 AI 审核。对于已有工程，可以启用 AI 审核与后续验证。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --review --schematic-only
```

使用 AI 审核时，每个 KiCad 页实例按页码执行检查。每项独立启动会话，读取当前页、设计文档及相关页接口。合法修改写入工作副本。已有布局规划时，布局一致性校验与渲染复核负责版面检查。 [逐页检查清单](src/eda_agent/templates/schematic_checklist.json)

所有运行都对最终原理图逐页执行来源检查。程序以每个实体器件的 `LCSC Part` 核对导入结果、工程库和实际分配的封装，纯虚拟电源符号与旗标除外。缺少料号、找不到对应库、无法导入或符号与封装不匹配时，报告列出失败位号并阻止 ERC。已有工程需提供工程库表并使用导入的库。仓库中使用通用库的旧样例可用于观察来源审查失败报告。

审核支持层次页、重复实例及 KiCad 10 平铺页。共享子页的每个实例分别审核，物理文件上的修改会反映到全部实例。导入平铺工程时使用 `.kicad_pro` 入口，以读取工程声明的顶层页。 [KiCad 多页说明](https://docs.kicad.org/10.0/en/eeschema/eeschema.html)

`reports/schematic-review.json` 随进度更新，记录每次审核的页码、实例路径、检查项、结论及日志位置。审核存在未解决问题或执行失败时，工作流保留报告与已接受的修改，在 ERC 前结束。审核通过后按原流程执行 ERC、方案核对、PCB 和 DRC。

## 阶段文档

工作流在每次运行的新工程目录写入阶段文档，并将相对路径登记在 `summary.json` 的 `artifacts` 中。

| 阶段 | 输出 | 内容 |
| --- | --- | --- |
| 读取输入后 | `design_requirements.md` | 原始任务、输入、交付范围、板规和验收标准 |
| 需求文件生成后、原理图设计前 | `design_proposal.md` | AI 选型及依据、各模块电路、关键网络与引脚、PCB 和验证计划 |
| 电路理解 | `reports/circuit-analysis.json` | 实体器件、符号单元、引脚坐标、源网表与计划网络 |
| 功能分区 | `reports/functional-partition.json` | 主模块归属、模块间网络及其端点 |
| 布局规划 | `reports/schematic-layout.json` | 图纸方向、网格与间距、模块边界、器件坐标与朝向、引脚出线方向、导线、标签及 NC |
| 绘制与验证 | `reports/layout-conformance-*.json`、`reports/erc.json`、`reports/netlist.xml` | 每轮布局差异、ERC 和最终连通关系 |
| 渲染复核 | `preview/attempt-*/schematic.pdf`、`svg/`、`visual-review.json` | 完整 PDF、逐页 SVG 和渲染后检查结果 |

布局候选须通过程序校验，绘图节点才会执行。规划中的坐标以 KiCad 页面左上角为原点，单位为毫米。程序根据导入符号和元件姿态计算引脚坐标及出线方向，并核对成图的器件位置、模块框、导线、标签和 NC。

布局不一致时按当前规划重绘。渲染复核发现文字重叠或越界等错误时，把问题坐标反馈给布局规划节点。每次任务最多绘制三稿，各稿保留布局校验和产生的预览报告。视觉检查基于 KiCad 的 SVG 字形和图纸几何，报告也会记录导线交叉和版面疏松等提示。直接验证已有工程时，工作流导出预览并记录视觉结果。

### 使用自定义模板

复制 [设计需求模板](src/eda_agent/templates/design_requirements.md) 或 [设计方案模板](src/eda_agent/templates/design_proposal.md)，调整标题、顺序或固定文字，保存为 UTF-8 Markdown。把要覆盖的模板按原文件名放到同一个目录，再传给 `--templates-dir`。只提供一份时，另一份使用内置模板。

```powershell
uv run --locked eda-agent run PATH_TO_PROJECT.kicad_pro --templates-dir .\my-templates
```

使用 `{{ 字段名 }}` 插入内容。模板可以选择所需字段。

| 模板 | 可用字段 |
| --- | --- |
| 两份共用 | `project`、`scope`、`board_constraints`、`acceptance`、`requested_work`、`source_schematic` |
| 设计方案 | `requirements_link`、`schematic_plan`、`component_table`、`module_circuits`、`critical_connections`、`pcb_plan`、`erc_plan` |

已有方案模板可继续使用 `schematic_link`、`netlist_link`、`design_changes`、`net_table` 和 `erc_result`。`net_table` 可承载关键连接。AI 设计时，如果模板缺少器件选型、模块电路或关键连接的占位符，工作流会在文档末尾补齐对应章节。

## 工作流和参数

```mermaid
flowchart LR
    source[读取或初始化 .kicad_sch] --> requirements[输出设计需求]
    requirements -->|有任务| proposal[AI 读取需求并按模板生成设计方案]
    proposal --> analysis[解析符号引脚和网表]
    analysis --> partition[建立功能分区]
    partition --> layout[生成并校验布局规划]
    layout --> ai[按规划绘制原理图]
    requirements -->|直接验证现有原理图| baseline[输出基线方案]
    baseline --> review[逐页审核并核查立创物料来源]
    ai --> review
    review -->|通过| erc[布局一致性、KiCad ERC 与网表核对]
    erc -->|布局不一致且可重试| ai
    erc -->|通过| preview[PDF、逐页 SVG 与视觉复核]
    preview -->|视觉错误且可重试| layout
    preview -->|通过且需要 PCB| place[根据网表放置封装]
    place --> route[双层布线]
    route --> drc[DRC 和原理图一致性检查]
    drc -->|可重试的布线问题| route
    erc -->|校验失败| result[运行摘要]
    review -->|仍有问题或执行失败| result
    preview -->|仅原理图或视觉复核失败| result
    drc --> result
```

| 参数 | 用途 |
| --- | --- |
| `--out` | 指定一个尚不存在的输出目录 |
| `--templates-dir` | 覆盖设计需求和设计方案的模板目录 |
| `--review` | 对已有原理图或工程追加 AI 逐页检查 |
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

程序会查找工作区内的 `.eda-tools/kicad/bin`、`PATH` 和 Windows 默认的 KiCad 10.0 安装位置。使用自定义 KiCad 库时，源工程旁的 `sym-lib-table` 和 `fp-lib-table` 可引用本地 KiCad 格式的库。生成工程的符号库表保留对源库的引用。

退出码 `0` 表示通过，`1` 表示规则检查未通过，`2` 表示输入、环境或工具错误。AI 修改稿由程序检查 S 表达式和根 UUID，再写入新工程。ERC 和 DRC 的错误或警告都会阻止通过。可在 `reports/` 查看模型提出的文本修改、KiCad 原始报告及网表。

PCB 生成功能面向 2 至 16 个单单元器件的小型矩形双层板，支持顶层 SMD 和常见通孔封装。平铺工程使用 KiCad 导出的完整 XML 网表核对 PCB 的器件、字段、实例路径和焊盘网络，并运行 KiCad DRC。
