from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from eda_agent import erc_reconcile as erc, sexp


class SwitchMetadataTests(unittest.TestCase):
    def fixture(self):
        c=object.__new__(erc._Circuit)
        c.codes={"J8":erc.INPUT_HEADER,"F7":erc.INPUT_FUSE,"Q9":erc.INPUT_PMOS,"U32":erc.LEGACY_BUCK,
                 "L6":erc.BUCK_COIL,"D3":erc.RECTIFIER,"U33":erc.INVERTER,"L2":erc.INV_COIL,
                 "D8":erc.RECTIFIER,"R77":erc.FILTER_R,"C2":"C14663"}
        c.owner={r:"power.kicad_sch" for r in c.codes}
        c.parts={r:SimpleNamespace(ref=r) for r in c.codes}
        c.actions=[]
        c.flags=defaultdict(list)
        c.nets={}
        c.groups=defaultdict(set)
        for label, value in {"g":"J8.2 U32.9 U32.11 D3.2 L2.2 U33.2 U33.7 U33.11 C2.2",
                 "terminal":"J8.1 F7.2","limit":"F7.1 Q9.3","shielded":"Q9.2 U32.2",
                 "buck_sw":"U32.10 D3.1 L6.2","supply":"L6.1 R77.2 U33.5",
                 "filter":"R77.1 U33.3 U33.4 C2.1","inv_sw":"U33.6 D8.1 L2.1","neg":"D8.2 U33.8"}.items():
            key=erc.GND if label=="g" else ("power.kicad_sch",label)
            for endpoint in value.split():
                ref,pin=endpoint.split(".")
                c.nets[ref,pin]=key
                c.groups[key].add((ref,pin))
        return c

    def test_follows_passive_directions_but_never_licenses_reversed_diode(self):
        names={"U32":"10","U33":"6"}
        def roles(part):
            return [{"number":names.get(part.ref,"0"),"type":"power_in"}]
        c=self.fixture()
        with patch.object(erc,"symbol_pins",side_effect=roles):
            c.switch_variants()
            self.assertEqual({(a["ref"],a["pins"][0]) for a in c.actions},
                 {("U32","2"),("U32","10"),("U33","3"),("U33","6")})
            c.actions=[]
            before,after=c.nets["D8","1"],c.nets["D8","2"]
            c.groups[before].remove(("D8","1"));c.groups[before].add(("D8","2"))
            c.groups[after].remove(("D8","2"));c.groups[after].add(("D8","1"))
            c.nets["D8","1"],c.nets["D8","2"]=after,before
            c.switch_variants()
        self.assertEqual({a["ref"] for a in c.actions},{"U32"})

    def test_only_exact_generated_flag_can_repair_warning_pair(self):
        grp=("p.kicad_sch","input")
        sheet=SimpleNamespace(root_id="uid")
        context={"snapshot":SimpleNamespace(files={Path("p.kicad_sch"):sheet},
                    pages=[SimpleNamespace(instance_path="/uuid",file=Path("p.kicad_sch"))]),
                 "schematic_project":SimpleNamespace(name="demo")}
        graph=SimpleNamespace(nets={("U2","2"):grp},groups={grp:{("Q1","2"),("D2","3"),("U2","2")}})
        change={"action":"filtered_supply","file":"p.kicad_sch","ref":"U2","pins":["2"],"network":"input"}
        key=sexp.uid("demo","uid","input","power-flag")
        name=f"#FLG{int(key[:8],16):010d}"
        kept={"description":"Symbol Q1 Pin 2 [S, Unspecified, Line]","uuid":"keep"}
        old={"description":"Symbol D2 Pin 3 [K, Passive, Line]","uuid":"old"}
        new={"description":f"Symbol {name} Pin 1 [Power output, Line]","uuid":"new"}
        def row(peer, severity="warning"):
            return ("/uuid",{"severity":severity,"type":"pin_to_pin","description":peer["description"],
                              "items":[kept,peer]})
        before=[row(old)]
        self.assertEqual(len(erc._verified_flag_warning_transitions(context,graph,[change],before,[row(new)])[2]),1)
        for mutated in (row(new,"error"),row({**new,"description":new["description"].replace(name,"#FLG999")})):
            a,b,log=erc._verified_flag_warning_transitions(context,graph,[change],before,[mutated])
            self.assertEqual((a,b,log),(before,[mutated],[]))
