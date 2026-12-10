---
name: eda-development
description: 使用 EDA Agent CLI 在指定目录新建或修改 KiCad 电路板工程，执行原理图逐页审核、ERC 或 PCB 生成与 DRC。适用于通过 EDA_DEV 发起电路开发、原理图整理或工程验证。
---

# EDA 工程开发

从 `E:/AI_WS/EDA_DEV` 接收工程任务，调用同级 `E:/AI_WS/EDA_AGENT` 中的 EDA Agent CLI。使用该仓库的 `uv.lock`、`.venv` 和 `agents.toml`。从任务所在目录解析相对路径，再把源文件和输出目录作为绝对路径传给 CLI。

## 选择运行方式

| 用户任务 | CLI 参数 |
| --- | --- |
| 从需求新建工程 | `run --new PROJECT --project-dir DIR --task TEXT` |
| 修改已有工程 | `run SOURCE --project-dir DIR --task TEXT` |
| 只整理已有原理图版面 | 在修改命令上加 `--layout-only --schematic-only` |
| 验证已有工程 | `run SOURCE --project-dir DIR`。按需加 `--review` 启用 AI 逐页审核 |

- 新建和修改都需要明确的新建或空工程目录。以用户指定的目录为准。用户明确在 `EDA_DEV` 下新建命名工程时，可用同名子目录。源工程与输出目录分开。验证任务未指定目录时，可在 `EDA_DEV/runs` 下选择新的结果目录。
- 平铺多页工程以 `.kicad_pro` 为输入。仅交付或验证原理图时加 `--schematic-only`。需要 PCB 时，按任务使用 `--width`、`--height` 等板规参数。
- 将用户提供的功能、接口、约束、保留范围和验收条件纳入 `--task`。录入现有任务信息后即可启动。绘图遇到无法合理推断的约束时，根据报告补充具体输入。

## 运行和检查

```powershell
$edaEngine = 'E:/AI_WS/EDA_AGENT'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $edaEngine '.uv-python'
uv run --directory $edaEngine --locked eda-agent run --new my_indicator --project-dir 'E:/AI_WS/EDA_DEV/my_indicator' --task '设计 5 V 红色 LED 指示灯，使用两针输入排针和 330 Ω 串联电阻' --schematic-only
```

使用 `uv run --directory $edaEngine --locked eda-agent run --help` 查参数。KiCad CLI 或库未自动找到时，使用 `--kicad-cli` 或 `--library-root` 指定本机路径。AI 阶段使用 `agents.toml` 指定的已登录后端，按需使用 `--agent-config` 指定用户提供的配置。

- CLI 载入或创建 KiCad 原理图后直接绘制。绘图过程中确定器件和参数，记录设计依据、验证方法及剩余工作。逐页审核、ERC 和视觉复核发现的问题用于修订当前草图。总绘图轮数由 `max_schematic_rounds` 控制，默认 5 轮。单次 AI 调用的额外重试次数由 `max_retries` 控制，默认 1。
- 全部实体器件使用实际制造商订货型号和立创商城 C 编号。符号和封装从同一编号导入，并按制造商数据手册核对引脚和封装。来源审核通过后运行 ERC。
- 等待结束后读取 `summary.json`，根据 `status` 和 `artifacts` 报告工程、绘图记录、逐页审核及验证结果。退出码 0 为通过，1 为验证失败，2 为工具或输入错误，3 为需要人工介入。
- 默认 2 档，在设计输入或有限修订无法解决的问题上交接。1 档增加原理图与 PCB 的人工确认，需要交互式终端。3 档会尝试有依据的自主修订，必需检查仍未通过时结束并保留草图。继续修改时遵守原任务的设计约束和交付范围。
