# STM32F103C8T6 最小系统板

用 KiCad 10.99 打开 [stm32f103_minimal.kicad_pro](stm32f103_minimal.kicad_pro) 即可查看原理图和 36 × 28 mm 双层 PCB。电路使用外部稳压 3.3 V 和片内 8 MHz HSI，并引出 SWD、复位及 USART1。PA8 驱动板上红色 LED。 [设计需求](design_requirements.md) · [设计方案](design_proposal.md)

## 接口

| 接口 | 1 脚 | 2 脚 | 3 脚 | 4 脚 | 5 脚 |
| --- | --- | --- | --- | --- | --- |
| J1 电源输入 | 3.3 V | GND |  |  |  |
| J2 SWD | VTREF（3.3 V） | SWDIO | SWCLK | GND | NRST |
| J3 USART1 | TX（PA9） | RX（PA10） | GND |  |  |

从 J1 给板供电。J2.1 为调试器的目标电压参考，接线按各脚功能对应。串口使用 3.3 V 逻辑电平，TX 与 RX 交叉连接并共地。BOOT0 默认拉低，上电从主 Flash 启动。

## 验证

板上有 15 个器件，B.Cu 为接地覆铜。KiCad 10.99 的 ERC 和开启原理图一致性检查的 DRC 均为零错误、零警告。 [ERC 报告](reports/erc.json) · [DRC 报告](reports/drc.json) · [网表](reports/netlist.xml)

在工作区根目录运行以下命令复查。若 `kicad-cli` 不在 PATH 中，先将 `$env:KICAD_CLI` 设为本机 KiCad 10.99 CLI 的完整路径。

```powershell
$cli = if ($env:KICAD_CLI) { $env:KICAD_CLI } else { (Get-Command kicad-cli -ErrorAction Stop).Source }
New-Item -ItemType Directory -Force .\runs\stm32-recheck | Out-Null
& $cli sch erc --exit-code-violations --output .\runs\stm32-recheck\erc.rpt .\examples\stm32\stm32f103_minimal.kicad_sch
& $cli pcb drc --schematic-parity --exit-code-violations --output .\runs\stm32-recheck\drc.rpt .\examples\stm32\stm32f103_minimal.kicad_pcb
```
