# EDA Agent 工作区

- 使用 `uv` 管理 Python。环境默认置于工作区，优先使用根目录 `.venv`。
- 所有实体器件和封装必须来自立创商城，包含阻容、连接器、测试点、DNP 和沿用的器件。按实际订货型号、参数和封装确认唯一的 LCSC C 编号。纯虚拟的 KiCad 电源和电源旗标可使用标准库。
- 按 [easyeda2kicad skill](skills/easyeda2kicad/SKILL.md) 使用同一 C 编号导入符号和封装。原理图保留 `LCSC Part` 字段，工程库表引用导入文件。使用制造商数据手册核对引脚映射、焊盘和机械尺寸。
- 原理图审查逐页核对实体器件的 C 编号、符号和实际封装。来源缺失、导入失败或与导入结果不一致时，按位号报告，并在 ERC 和 PCB 阶段之前阻止交付。
- 当仓库根目录存在 `.codegraph/` 时，定位或理解代码先使用 `codegraph_explore` 或 `codegraph explore`。未索引的仓库直接检索文件。
