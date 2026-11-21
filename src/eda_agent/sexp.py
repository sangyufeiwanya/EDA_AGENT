from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import sexpdata
from sexpdata import Symbol


def node(name: str, *values):
    return [Symbol(name), *values]


def children(parent: list, name: str) -> list[list]:
    token = Symbol(name)
    return [item for item in parent if isinstance(item, list) and item and item[0] == token]


def child(parent: list, name: str) -> list | None:
    return next(iter(children(parent, name)), None)


def set_child(parent: list, name: str, *values) -> None:
    existing = child(parent, name)
    if existing is None:
        parent.append(node(name, *values))
    else:
        existing[1:] = values


def parse(source: str) -> list:
    return sexpdata.loads(source, nil=None, true=None, false=None)


def read(path: Path) -> list:
    return parse(path.read_text(encoding="utf-8-sig"))


def dumps(content: list) -> str:
    def render(item: list, depth: int) -> str:
        if not any(isinstance(part, list) for part in item):
            return sexpdata.dumps(item)
        indent = "  " * depth
        parts = []
        for part in item:
            if isinstance(part, list):
                parts.append(f"\n{indent}  {render(part, depth + 1)}")
            else:
                parts.append((" " if parts else "") + sexpdata.dumps(part))
        return f"({''.join(parts)}\n{indent})"

    return render(content, 0) + "\n"


def write(path: Path, content: list) -> None:
    path.write_text(dumps(content), encoding="utf-8")


def uid(project: str, *parts: object) -> str:
    key = "/".join(str(part) for part in parts)
    return str(uuid5(NAMESPACE_URL, f"eda-agent/{project}/{key}"))


def mm(value: float) -> float:
    return round(value, 6) + 0.0
