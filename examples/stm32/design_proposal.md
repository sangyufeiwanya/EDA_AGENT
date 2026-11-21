# STM32F103 最小系统板设计方案

按 [设计需求](design_requirements.md) 选用 STM32F103C8T6。电气连接依据 ST 的 LQFP48 引脚表和 STM32F10xxx 硬件应用笔记。 [STM32F103 数据手册](https://www.st.com/resource/en/datasheet/stm32f103c8.pdf) · [AN2586](https://www.st.com/resource/en/application_note/an2586-getting-started-with-stm32f10xxx-hardware-development-stmicroelectronics.pdf)

## 器件选型

| 位号 | 规格 | 封装与用途 |
| --- | --- | --- |
| U1 | STM32F103C8T6 | LQFP48，7 × 7 mm，间距 0.5 mm |
| C1–C3 | 100 nF，X7R | 0603，分别靠近三组 VDD/VSS |
| C4 | 10 µF，X5R 或 X7R | 0805，选用 3.3 V 直流偏压下有效容值满足至少 4.7 µF 的型号 |
| C5、C6 | 100 nF、1 µF，X7R | 0603，VDDA 去耦 |
| C7 | 100 nF，X7R | 0603，VBAT 去耦 |
| C8 | 100 nF，X7R | 0603，NRST 对地 |
| R1、R2 | 10 kΩ、560 Ω | 0603，BOOT0 下拉与 LED 限流 |
| D1 | 红色 LED | 0603，由 PA8 驱动，高电平点亮 |
| J1、J2、J3 | 单排 2.54 mm 排针 | 2、5、3 针，分别用于电源、SWD、USART1 |

## 模块电路和关键连接

| 模块 | MCU 引脚 | 连接 |
| --- | --- | --- |
| 数字供电 | 24、36、48 为 VDD，23、35、47 为 VSS | VDD 接 3.3 V，VSS 接地。C1–C3 分别旁路三组电源对，C4 提供储能 |
| 模拟供电 | 9 为 VDDA，8 为 VSSA | VDDA 接 3.3 V，VSSA 接地，C5 和 C6 在引脚侧去耦 |
| 备份域 | 1 为 VBAT | 接 3.3 V，C7 对地 |
| 复位 | 7 为 NRST | C8 对地，NRST 引到 J2.5，使用芯片内部上拉 |
| 启动 | 44 为 BOOT0 | R1 将 BOOT0 拉低，默认从主 Flash 启动 |
| 调试 | 34 为 PA13，37 为 PA14 | PA13 接 J2.2 SWDIO，PA14 接 J2.3 SWCLK |
| 串口 | 30 为 PA9，31 为 PA10 | PA9 接 J3.1 TX，PA10 接 J3.2 RX |
| 指示灯 | 29 为 PA8 | PA8 经 R2 到 D1 阳极，D1 阴极接地 |

## PCB 与验证

U1 居中，C1–C3 分别贴近相应的电源脚，C5–C7 贴近 U1 的 VDDA 或 VBAT。电源接口放在左侧，SWD 和串口放在右侧。对照 KiCad 网表逐项核对电源与外部接口，并启用 DRC 的原理图一致性检查。
