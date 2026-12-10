"""Repair the verified ADS8588S and STM32F103 serial interface before saving its sheets."""

import re

from .materials import VERIFIED_PINOUTS
from .schematic_ai import DesignDecision, PartEvidence
from .schematic_blocks import Block, BlockPlan, BlockReply, concrete_net
from .schematic_drawing import Net


ADC_CODE = "C1543171"
RESET = "ADC_RESET_ALL"
DOUTB = "ADC{copy}_DOUTB"
DIN = "ADC{copy}_DIN"
SERIAL_LOW = {str(pin) for pin in (*range(16, 23), *range(27, 32))}
CAP_1UF = "C86020"
CAP_10UF = "C2959727"
CAPACITORS = {
    CAP_1UF: ("GRM188R71E105KA12D", "1 µF ±10%, 25 V, X7R",
              "https://datasheet.lcsc.com/datasheet/pdf/a4d1e2744bd5d44ba57842651a3fd598.pdf#page=105"),
    CAP_10UF: ("GRM188Z71A106KA73D", "10 µF ±10%, 10 V, X7R",
               "https://search.murata.co.jp/Ceramy/image/img/A01X/G101/ENG/GRM188Z71A106KA73-01.pdf"),
}
SERIAL = ("Both ADCs use CONVST_ALL on pins 9/10 and active-high ADC_RESET_ALL on pin 11. "
          "Each ADC uses SCLK on pin 12, CS on pin 13, BUSY on pin 14 and DOUTA on pin 24. "
          "DOUTA sends channels 1–8 in order over 128 clocks; DOUTB pin 25 is unused. "
          "Ground DB0–DB6 and DB9–DB15 in serial mode.")
MCU = ("STM32F103C8T6 LQFP-48. SPI1 SCLK1=PA5 and ADC1_DOUTA=PA6, ADC1_CS=PA4. "
       "SPI2 SCLK2=PB13 and ADC2_DOUTA=PB14, ADC2_CS=PB12. Leave SPI MOSI unwired; clock with dummy writes. "
       "CONVST_ALL=PB0 (TIM3_CH3), ADC_RESET_ALL=PB1 (10 kΩ pull-down), BUSY1=PB10 and BUSY2=PB11. "
       "Gain GA1–GA4=PA0–PA3 and GB1–GB4=PB5–PB8. UART_TX=PA9, UART_RX=PA10, SWDIO=PA13, SWCLK=PA14. "
       "STATUS_LED, when present, is active-low on PC13. Use 100 nF at each supply and observe ST's VDDA/VBAT/BOOT0 rules.")


def repair_serial_plan(plan: BlockPlan, adc: Block, codes: list[str], saved: set[str]) -> BlockPlan | None:
    """Change the unsaved endpoints together when a two-SPI plan contains an impossible ADC DIN."""
    if (ADC_CODE not in codes or adc.id in saved or adc.copies != 2
            or {DIN, DOUTB, "ADC{copy}_DOUTA", "ADC{copy}_CS", "SCLK{copy}", "BUSY{copy}", "CONVST_ALL"}
            - set(adc.shared)):
        return None
    removed = {concrete_net(name, adc, copy) for copy in range(adc.copies) for name in (DIN, DOUTB)}
    controllers = [block for block in plan.blocks if removed <= set(block.shared) and block.copies == 1
                   and block.id not in saved and "STM32F103C8T6" in f"{block.title} {block.scope}".upper()]
    if len(controllers) != 1:
        return None
    controller = controllers[0]
    blocks = {block.id: block for block in plan.blocks}
    scope = adc.scope.split("Serial mode:", 1)[0].strip()
    blocks[adc.id] = adc.model_copy(update={"scope": f"{scope} {SERIAL}",
                                           "shared": [net for net in adc.shared if net not in {DIN, DOUTB}] + [RESET]})
    controller_nets = [net for net in controller.shared if net not in removed] + [RESET]
    for block in plan.blocks:
        if (block.id not in saved and block.id != controller.id and block.copies == 1
                and re.search(r"\bLED\b", f"{block.title} {block.scope}", re.I)
                and {"UART_TX", "UART_RX", "SWDIO", "SWCLK"} <= set(block.shared)):
            blocks[block.id] = block.model_copy(update={
                "scope": block.scope + " Connect the indicator from +3V3 through its resistor and LED to shared STATUS_LED (PC13 sink).",
                "shared": list(dict.fromkeys([*block.shared, "STATUS_LED"])),
            })
            controller_nets.append("STATUS_LED")
    blocks[controller.id] = controller.model_copy(update={"scope": MCU, "shared": list(dict.fromkeys(controller_nets))})

    interface = re.sub(r"Digital: .*?(?= Debug:|$)", f"Digital: {SERIAL}", plan.interface)
    if interface == plan.interface:
        interface += f" Corrected ADC interface: {SERIAL}"
    decisions = [item for item in plan.decisions if not ("ADS8588S" in item.decision and "DOUTB" in item.decision)]
    decisions = [item.model_copy(update={"decision": item.decision.replace(
        "10 ADC interface + CONVST + 2 BUSY", "6 SPI + CONVST + RESET + 2 BUSY").replace("= 26 of", "= 23 of")})
        for item in decisions]
    decisions.append(DesignDecision(
        decision="Two ADS8588S ADCs sample together at 50 kSPS/channel with one CONVST edge and separate SPI1/SPI2 readback on DOUTA. Set the hardware input range to ±5 V.",
        basis="TI SBAS642A §§7.10, 7.15, 8.4 and ST DS5319 Table 43. With no oversampling, conversion is at most 3.9 µs. Each SPI at 16 MHz transfers 128 bits in 8 µs, leaving about 8 µs of the 20 µs frame for control overhead. A 64 MHz HSI/PLL configuration permits 16 MHz on both SPIs.",
        verification="After rails and references settle, assert reset on both ADCs. Verify CONVST alignment, both BUSY falling edges and eight 16-bit results per ADC before the next trigger. Inspect REFIN/REFCAP capacitance at its operating DC bias and check the gain boundaries against the ±5 V range.",
    ))
    return BlockPlan(blocks=list(blocks.values()), interface=interface, decisions=decisions)


def repair_serial_draft(reply: BlockReply, adc: Block) -> tuple[BlockReply, list[PartEvidence]] | None:
    """Reuse the prior draft if its physical endpoints agree with the known serial wiring."""
    drawing = reply.drawing
    if drawing is None or reply.missing_materials:
        return None
    refs = {item.ref for item in drawing.placements if item.part == ADC_CODE}
    nets = {net.name: net for net in drawing.nets}
    if (len(refs) != 1 or len(nets) != len(drawing.nets)
            or {net.name for net in drawing.nets if net.shared} != set(adc.shared) - {DIN}):
        return None
    ref = next(iter(refs))
    reset = (ref, "11")
    unused = {(ref, pin) for pin in SERIAL_LOW}
    if (nets[DOUTB].pins != [(ref, "25")] or "GND" not in nets or "+5V_A" not in nets
            or reset not in nets["GND"].pins or not unused <= set(drawing.no_connects)):
        return None
    avdd = {ref for ref, _pin in nets["+5V_A"].pins}
    vref = {other for net in drawing.nets if any((ref, pin) in net.pins for pin in ("42", "44", "45"))
            for other, _pin in net.pins if other != ref}
    updates = {}
    for item in drawing.placements:
        if item.part == "C15849" or (item.ref in avdd and item.part == "C14663"):
            updates[item.ref] = (CAP_1UF, "1uF")
        elif item.ref in vref and item.part == "C15850":
            updates[item.ref] = (CAP_10UF, "10uF")
    if (sum(code == CAP_1UF for code, _ in updates.values()) != 7 or len(vref) != 2
            or not all(updates.get(ref) == (CAP_10UF, "10uF") for ref in vref)):
        return None
    placements = []
    for item in drawing.placements:
        if item.ref in updates:
            part, value = updates[item.ref]
            item = item.model_copy(update={"part": part, "value": value})
        placements.append(item)
    ground = [pin for pin in nets["GND"].pins if pin != reset] + sorted(unused, key=lambda item: int(item[1]))
    nets["GND"] = nets["GND"].model_copy(update={"pins": ground})
    nets.pop(DOUTB)
    nets[RESET] = Net(name=RESET, pins=[reset], shared=True)
    revised = drawing.model_copy(update={"placements": placements, "nets": list(nets.values()),
                                         "no_connects": [pin for pin in drawing.no_connects if pin not in unused] + [(ref, "25")]})
    evidence = [PartEvidence(refs=[ref for ref, (part, _) in updates.items() if part == code], lcsc_part=code,
                             mpn=mpn, datasheet_url=url, ratings=rating, pin_mapping="Non-polarised pads 1 and 2",
                             package_and_pads="Murata GRM18, 1608 metric / 0603, two surface-mount pads")
                for code, (mpn, rating, url) in CAPACITORS.items()]
    return reply.model_copy(update={"drawing": revised, "summary": SERIAL}), evidence


def serial_evidence() -> str:
    return (f"{SERIAL} TI SBAS642A ({VERIFIED_PINOUTS[ADC_CODE].source}). "
            "Serial mode uses PAR/SER=1, DB15=0. Tie OS[2:0] low for no oversampling and AIN_nGND to GND. "
            "With REFSEL high, use a 10 µF X7R 0603 capacitor at pin 42 and a second at pins 44/45 tied together. "
            "Use 1 µF X7R 0603 at REGCAP1/2 and at the supply pins.")
