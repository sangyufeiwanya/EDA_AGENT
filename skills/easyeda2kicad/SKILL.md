---
name: easyeda2kicad
description: 按 LCSC C 编号或含该编号的元件链接，将 EasyEDA（嘉立创 EDA）或 LCSC（立创商城）的元件导入 KiCad 元件库。支持批量导出符号、封装、3D 模型和 SVG 预览。
---

# EasyEDA 到 KiCad 元件库

1. 从用户提供的编号或链接提取 LCSC 元件编号，例如 `C2040`。只有型号时，先核对 LCSC 条目的完整型号和封装。存在多个符合条件的条目时，请用户选定。
2. 使用工作区 `.venv\Scripts\easyeda2kicad.exe`。如果可执行文件缺失，在工作区用 `uv venv .venv` 创建所需的环境，再用 `uv pip install --python .\.venv\Scripts\python.exe easyeda2kicad` 安装。已有 `.venv` 时直接在其中安装。
3. 按任务选择 `--symbol`、`--footprint`、`--3d` 或 `--svg`。导入完整元件时用 `--full`，它会尝试导出符号、封装和 3D 模型。多个编号可放在同一个 `--lcsc_id` 后面，以空格分隔。
4. 用 `--output` 指定库文件的基础路径，其父目录须存在。若用户未指定位置，在工作区使用单独的库，例如 `lcsc`。以该路径为基名，符号写入 `.kicad_sym`，封装写入 `.pretty`，3D 模型写入 `.3dshapes`，SVG 写入 `.svgs`。

以下 PowerShell 命令在工作区导出两个元件。

```powershell
$libraryBase = Join-Path (Get-Location).Path "lcsc"
.\.venv\Scripts\easyeda2kicad.exe --full --lcsc_id C2040 C20197 --output $libraryBase
```

需要可移植的 3D 模型路径时，从 `.kicad_pro` 所在目录运行命令，并以绝对路径调用工作区的可执行文件。将 `--output` 指向该项目目录内的绝对路径，并加上 `--project-relative`，让封装中的模型路径使用 `${KIPRJMOD}`。

明确需要替换已有元件时才使用 `--overwrite`。重复导出 SVG 会直接替换同编号的预览文件，需保留旧预览时使用新的库基名。

执行后按编号核对命令日志与实际文件。批量导出失败时，先确认哪些元件已写入，再处理失败项。3D 模型可能缺失，即使命令退出码为零。向用户报告生成的文件和缺失项。用于 PCB 设计前，按器件数据手册核对引脚映射和封装尺寸。

[easyeda2kicad 上游文档](https://github.com/uPesy/easyeda2kicad.py#-usage)
