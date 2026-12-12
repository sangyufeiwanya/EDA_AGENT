"""Read-only native audit for a separate schematic geometry candidate."""

from hashlib import sha256

from .board import load_netlist_xml
from .spec import DesignError


def _item(node):
    return (node.tag, tuple(sorted(node.attrib.items())), (node.text or "").strip(),
            tuple(sorted(_item(child) for child in node)))


def signature(xml):
    components, nets, pins = {}, {}, set()
    for node in xml.findall("./components/comp"):
        ref = node.get("ref")
        if not ref or ref in components:
            raise DesignError("网表中的器件位号为空或不唯一")
        components[ref] = (tuple(sorted(node.attrib.items())), tuple(sorted(_item(child) for child in node)))
    for net in xml.findall("./nets/net"):
        name = net.get("name")
        if not name or name in nets:
            raise DesignError("网表中的网络名称为空或不唯一")
        members = []
        for node in net.findall("node"):
            ep = node.get("ref"), node.get("pin")
            if None in ep or ep in pins:
                raise DesignError("网表中存在空引脚或重复引脚归属")
            pins.add(ep)
            members.append(_item(node))
        if not members:
            raise DesignError("网表中存在无端点网络")
        nets[name] = tuple(sorted(members))
    if not components or not nets:
        raise DesignError("需要两份含实体器件和网络的完整 KiCad XML 网表")
    return components, nets


def compare(before, after):
    """Allow different export order, checkout paths and net code numbers only."""
    original = signature(load_netlist_xml(before))
    candidate = signature(load_netlist_xml(after))
    parts, nets = ({key for key in set(a) | set(b) if a.get(key) != b.get(key)}
                   for a, b in zip(original, candidate, strict=True))
    return {"same_electrical_signature": not (parts or nets),
            "before_sha256": sha256(before.read_bytes()).hexdigest(),
            "after_sha256": sha256(after.read_bytes()).hexdigest(),
            "parts": len(candidate[0]), "nets": len(candidate[1]),
            "changed_refs": sorted(parts), "changed_nets": sorted(nets),
            "scope": "网表等价只证明电气连接未变；仍须独立运行 ERC、渲染及图面复核。"}
