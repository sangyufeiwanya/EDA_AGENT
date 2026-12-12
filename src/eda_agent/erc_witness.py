"""Identity of two narrowly defined KiCad ERC witnesses, not a violation filter."""

import re
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from . import sexp
from .board import load_netlist_xml
from .materials import instance_reference, pin_signature, properties


@dataclass(frozen=True)
class Contact:
    path: str
    ref: str
    number: str
    net: str
    role: str
    function: str
    position: tuple
    fixed: bool


def _xy(node):
    return tuple(node[1:3])


def _pos(item):
    pos = item.get("pos", {})
    return pos.get("x"), pos.get("y")


def _generated(identifier):
    try:
        return not identifier or UUID(str(identifier)).version == 4
    except ValueError:
        return False


class Witnesses:
    """Index an independently partition-checked export and its exact native sheets."""

    def __init__(self, snapshot, other, owned, project, netlist):
        nodes, pins, flags = defaultdict(list), defaultdict(list), defaultdict(list)
        self.owned_paths = {page.instance_path for page in snapshot.pages if page.file.as_posix() in owned}
        for net in load_netlist_xml(netlist).findall("./nets/net"):
            for n in net.findall("node"):
                nodes[n.get("ref"), n.get("pin")].append((net.get("name"), n.get("pintype"), n.get("pinfunction")))
        for page in snapshot.pages:
            sheet = snapshot.files[page.file]
            fixed = page.file.as_posix() not in owned and sheet.source == other.files[page.file].source
            tree = sexp.parse(sheet.source)
            labels = defaultdict(set)
            for label in sexp.children(tree, "global_label"):
                labels[_xy(sexp.child(label, "at"))].add(label[1])
            wires = {sexp.child(w, "uuid")[1]: sexp.children(sexp.child(w, "pts"), "xy")
                     for w in sexp.children(tree, "wire") if sexp.child(w, "uuid")}
            for symbol in sexp.children(tree, "symbol"):
                ref = instance_reference(symbol, page, project)
                if not ref:
                    continue
                if fixed and sexp.child(symbol, "lib_id")[1] == "power:PWR_FLAG":
                    pos = _xy(sexp.child(symbol, "at"))
                    if sexp.children(symbol, "pin") or len(labels[pos]) != 1:
                        continue  # Only KiCad-generated, unstored pin UUIDs may be substituted.
                    net, = labels[pos]
                    parent = sexp.uid(project, sheet.root_id, net, "power-flag")
                    if (str(sexp.child(symbol, "uuid")[1]) != parent or ref != f"#FLG{int(parent[:8], 16):010d}"
                            or properties(symbol).get("Reference") != ref):
                        continue
                    lib = [s for s in sexp.children(sexp.child(tree, "lib_symbols"), "symbol") if s[1] == "power:PWR_FLAG"]
                    contacts = pin_signature(lib[0]).elements() if len(lib) == 1 else []
                    roles = [(str(p[1]), p[3], p[4], p[-1]) for p in contacts]
                    if roles == [("power_out", 0, 0, "1")]:
                        flags[page.instance_path, ref, pos].append((parent, net))
                for pin in sexp.children(symbol, "pin"):
                    number = str(pin[1])
                    if len(nodes[ref, number]) != 1 or not sexp.child(pin, "uuid"):
                        continue
                    net, role, function = nodes[ref, number][0]
                    points = wires.get(sexp.uid(project, sheet.root_id, ref, number, "wire"))
                    if not points or len(points) != 2 or labels[_xy(points[1])] != {net}:
                        continue  # Require the native stub and its global label to agree with XML.
                    pins[sexp.child(pin, "uuid")[1]].append(Contact(page.instance_path, ref, number, net,
                                                                   role, function, _xy(points[0]), fixed))
        self.pins = {key: values[0] for key, values in pins.items() if len(values) == 1}
        self.flags = {key: values[0] for key, values in flags.items() if len(values) == 1}

    def identity(self, path, hit, entries):
        """Keep severity, descriptions, both real UUIDs and all untouched coordinates in the key."""
        if hit["type"] != "pin_to_pin" or len(entries) != 2:
            return entries, False
        for a, b in (entries, entries[::-1]):
            victim = self.pins.get(a.get("uuid"))
            if not victim or not victim.fixed or victim.path != path or _pos(a) != victim.position:
                continue
            refs = re.findall(r"(?<![\w#])#FLG[0-9]{10}(?!\w)", b.get("description", ""))
            if len(refs) == 1 and _generated(b.get("uuid")):
                flag = self.flags.get((path, refs[0], _pos(b)))
                if flag and flag[1] == victim.net:
                    # KiCad 10 creates a fresh UUID on every load for this virtual pin.
                    return [a, {**b, "uuid": ("power:PWR_FLAG", *flag)}], False
            peer = self.pins.get(b.get("uuid"))
            if (hit["severity"] == "warning" and "unspecified" in hit.get("description", "").casefold()
                    and victim.role == "unspecified" and peer and peer.path in self.owned_paths and peer.path != path
                    and peer.role == "passive" and peer.net == victim.net and _pos(b) == peer.position):
                # A relocated passive can still witness the same external warning.
                # The key requires the same original pin UUID, ref, pad, function and rail.
                marker = (peer.path, peer.ref, peer.number, peer.role, peer.function, peer.net,
                          victim.ref, victim.number, victim.role, victim.function)
                return [a, {**b, "pos": marker}], True
        return entries, False
