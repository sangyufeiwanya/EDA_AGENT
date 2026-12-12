from xml.etree import ElementTree as ET
import unittest

from eda_agent.device_witness import inspect


def fixture():
    root = ET.Element("export")
    parts = ET.SubElement(root, "components")
    nets = ET.SubElement(root, "nets")
    for ref, code, mpn in [("U1", "C5219334", "LMR38020FSDDAR"),
                           ("U39", "C575544", "ADS8588SIPMR"), ("U41", "C1543171", "ADS8588SIPM"),
                           ("C10", "C14663", "CC0603KRX7R9BB104")]:
        fields = ET.SubElement(ET.SubElement(parts, "comp", ref=ref), "fields")
        ET.SubElement(fields, "field", name="LCSC Part").text = code
        ET.SubElement(fields, "field", name="MPN").text = mpn
    seen = {}

    def add(net, ref, pin, kind="input"):
        if net not in seen:
            seen[net] = ET.SubElement(nets, "net", name=net)
        return ET.SubElement(seen[net], "node", ref=ref, pin=str(pin), pintype=kind)

    for name, ref, pin in (("BOOT_LOCAL", "U1", 7), ("SW_LOCAL", "U1", 8), ("VIN24", "U1", 3),
                           ("BOOT_LOCAL", "C10", 1), ("SW_LOCAL", "C10", 2)):
        add(name, ref, pin)
    for n, ref in enumerate(("U39", "U41"), 1):
        for name, pin in (("+3V3", 6), ("+3V3", 7), ("GND", 33), (f"DOUT{n}", 24),
                          ("CLOCK", 12), (f"CHIP_SELECT{n}", 13)):
            add(name, ref, pin)
        add(f"unused{n}", ref, 25, "output+no_connect")
        for pin in range(49, 64, 2):
            add(f"{ref}_CH_{pin}", ref, pin)
    return root, {"U1": "regulator", "C10": "regulator", "U39": "bank_a", "U41": "bank_b"}, seen


class DeviceWitnessTests(unittest.TestCase):
    def test_real_boot_and_two_exact_package_codes_produce_independent_witnesses(self):
        xml, owners, _ = fixture()
        found = inspect(xml, owners)
        cap, = found["regulator"]
        self.assertEqual((cap["BOOT_pin7"], cap["SW_pin8"], cap["VIN_pin3"]), ("BOOT_LOCAL", "SW_LOCAL", "VIN24"))
        self.assertEqual((cap["capacitor"], cap["abs_max_boot_to_sw_v"], cap["capacitor_rating_v"]), ("C10", 5.5, 50))
        for page in ("bank_a", "bank_b"):
            adc, = found[page]
            self.assertEqual(adc["SCLK_per_full_frame"], 128)
            self.assertTrue(adc["CS_pin13"].startswith("CHIP_SELECT"))
            self.assertEqual(adc["channel_order"], list(range(1, 9)))

    def test_wrong_differential_network_or_changed_byte_mode_remains_unverified(self):
        xml, owners, pools = fixture()
        for ref, pin, old, new in [("C10", "2", "SW_LOCAL", "VIN24"), ("U39", "33", "GND", "+3V3")]:
            node = pools[old].find(f"./node[@ref='{ref}'][@pin='{pin}']")
            pools[old].remove(node)
            pools[new].append(node)
        self.assertEqual(set(inspect(xml, owners)), {"bank_b"})

    def test_duplicate_endpoint_does_not_establish_correct_mode(self):
        xml, owners, pools = fixture()
        ET.SubElement(pools["DOUT1"], "node", ref="U39", pin="25", pintype="output")
        self.assertNotIn("bank_a", inspect(xml, owners))
