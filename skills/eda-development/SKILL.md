---
name: eda-development
description: 使用 EDA Agent CLI 在指定目录新建或修改 KiCad 电路板工程，执行原理图逐页审核、ERC 或 PCB 生成与 DRC。适用于通过 EDA_DEV 发起电路开发、原理图整理或工程验证。
---

# EDA 工程开发

从 `E:/AI_WS/EDA_DEV` 接收工程任务，调用同级 `E:/AI_WS/EDA_AGENT` 中的 EDA Agent CLI。使用该仓库的 `uv.lock`、`.venv`、`agents.toml` 和 `模板/`。从任务所在目录解析相对路径，再把源文件和输出目录作为绝对路径传给 CLI。

## 选择运行方式

| 用户任务 | CLI 参数 |
| --- | --- |
| 从需求新建工程 | `run --new PROJECT --project-dir DIR --task TEXT` |
| 修改已有工程 | `run SOURCE --project-dir DIR --task TEXT` |
| 只整理已有原理图版面 | 在修改命令上加 `--layout-only --schematic-only` |
| 验证已有工程 | `run SOURCE --project-dir DIR`。按需加 `--review` 启用 AI 逐页审核 |

- 新建和修改都需要明确的新建或空工程目录。以用户指定的目录为准。用户明确在 `EDA_DEV` 下新建命名工程时，可用同名子目录。源工程与输出目录分开。验证任务未指定目录时，可在 `EDA_DEV/runs` 下选择新的结果目录。
- 平铺多页工程以 `.kicad_pro` 为输入。仅交付或验证原理图时加 `--schematic-only`。需要 PCB 时，按任务使用 `--width`、`--height` 等板规参数。
- 将用户提供的功能、接口、约束、保留范围和验收条件纳入 `--task`。缺少会影响设计的关键输入时，请用户确认。

## 运行和检查

```powershell
$edaEngine = 'E:/AI_WS/EDA_AGENT'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $edaEngine '.uv-python'
uv run --directory $edaEngine --locked eda-agent run --new my_indicator --project-dir 'E:/AI_WS/EDA_DEV/my_indicator' --task '设计 5 V 红色 LED 指示灯，使用两针输入排针和 330 Ω 串联电阻' --schematic-only
```

使用 `uv run --directory $edaEngine --locked eda-agent run --help` 查参数。KiCad CLI 或库未自动找到时，使用 `--kicad-cli` 或 `--library-root` 指定本机路径。AI 阶段使用 `agents.toml` 指定的已登录后端，按需使用 `--agent-config` 指定用户提供的配置。

- 让 CLI 使用 V04 模板完成独立的需求和方案起草与审核。需求通过后才起草方案，方案通过后才进入原理图设计。每份文档默认最多三轮，可通过 `agents.toml` 的 `max_document_rounds` 调整。单次 AI 调用的额外重试次数由 `max_retries` 控制，默认一次。
- 电路中的全部实体器件使用实际制造商订货型号和立创商城 C 编号。符号和封装从同一编号导入，并按制造商数据手册核对引脚和封装。来源审核通过后才运行 ERC。
- 等待流程结束，读取工程目录内的 `summary.json`，按 `status` 和 `artifacts` 报告正式交付或草稿、审核及验证报告。退出码 `1` 为验证未通过，`2` 为输入或工具错误。默认 `--autonomy 2`。无人值守流水线可用 `--autonomy 3`，由 AI 为规格缺口给出设计取值和依据并自动修订，必需检查仍未通过时以失败结束。需要逐节点人工确认时用 `--autonomy 1`，需交互式终端。
- 1、2 档退出码 `3` 或状态 `needs_human_review` 时，读取对应的 `reports/design_requirements/review.json` 或 `reports/design_proposal/review.json`，报告阻塞项、最后一轮草稿和需要补充的输入。若用户确认接受最后一轮草稿，可用 `--approve requirements|proposal` 在同一目录继续。带 `--task` 的开发任务在审核或验证失败后，重新运行应保留原任务和交付范围。
