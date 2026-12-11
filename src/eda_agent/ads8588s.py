"""Remove an impossible native-serial ADS8588S DIN without designing the rest of the circuit."""

from .materials import VERIFIED_PINOUTS
from .schematic_blocks import Block, BlockPlan, concrete_net, shared_sheet_owners


ADC_CODE = "C1543171"
DIN = "ADC{copy}_DIN"


def repair_serial_plan(plan: BlockPlan, adc: Block, codes: list[str], saved: set[str]) -> BlockPlan | None:
    """Correct only the known, exclusive two-ended contract; ambiguous/saved endpoints need agent review."""
    serial_nets = {DIN, "ADC{copy}_DOUTA", "ADC{copy}_CS", "SCLK{copy}"}
    if (ADC_CODE not in codes or adc.id in saved or adc.copies != 2 or not serial_nets <= set(adc.shared)
            or "ADS8588S" not in f"{adc.title} {adc.scope}".upper()):
        return None
    removed = [concrete_net(DIN, adc, i) for i in range(adc.copies)]
    controllers = [b for b in plan.blocks if b.id != adc.id and b.copies == 1 and b.id not in saved
                   and set(removed) <= set(b.shared) and "STM32F103C8T6" in f"{b.title} {b.scope}".upper()]
    if len(controllers) != 1:
        return None
    controller = controllers[0]
    owners = shared_sheet_owners(plan.blocks)
    if any(owners[name] != {(adc.id, i), (controller.id, 1)} for i, name in enumerate(removed, 1)):
        return None

    # This pinout proves absence of an ADC data input, NOT a choice of SPI buses, MCU GPIOs,
    # gain controls, reset circuit, data-output lane count, bypass parts or measurement range.
    exclude = {adc.id: {DIN}, controller.id: set(removed)}
    correction = (f"ADS8588S native serial is read-only: {', '.join(removed)} have no ADC DIN/MOSI "
                  f"endpoint and must not be connected ({VERIFIED_PINOUTS[ADC_CODE].reference}).")
    blocks = [b.model_copy(update={"shared": [name for name in b.shared if name not in exclude[b.id]],
                                    "scope": f"{b.scope} Correction: {correction}"}) if b.id in exclude else b
              for b in plan.blocks]
    return BlockPlan(blocks=blocks, interface=f"{plan.interface} Correction: {correction}", decisions=plan.decisions)
