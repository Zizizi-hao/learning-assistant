import re


_LABEL_CHARS = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ee5f\U00030000-\U000323afA-Za-z0-9 、，（）+\-/"
_NODE = rf'([A-Z])(?:\["([{_LABEL_CHARS}]+)"\])?'
_EDGE = re.compile(rf"{_NODE} --> {_NODE}")
FLOWCHART_WARNING = "仅全课流程图未生成，汇总文字已保留。"


def normalize_flowchart(value: object) -> str | None:
    """Return an empty string for an omitted diagram and None for an invalid one."""
    if not isinstance(value, str):
        return None
    diagram = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not diagram:
        return ""
    if len(diagram) > 1000:
        return None
    header, *edges = diagram.split("\n")
    if header not in ("flowchart TD", "flowchart LR") or not 1 <= len(edges) <= 10:
        return None

    neighbors: dict[str, set[str]] = {}
    for edge in edges:
        match = _EDGE.fullmatch(edge)
        if not match:
            return None
        source, source_label, target, target_label = match.groups()
        for node, label in ((source, source_label), (target, target_label)):
            if node in neighbors:
                if label is not None:
                    return None
            elif label is None or not 1 <= len(label.strip()) <= 20:
                return None
            else:
                neighbors[node] = set()
        neighbors[source].add(target)
        neighbors[target].add(source)

    if not 2 <= len(neighbors) <= 8:
        return None
    pending = {next(iter(neighbors))}
    reached = set()
    while pending:
        node = pending.pop()
        reached.add(node)
        pending.update(neighbors[node] - reached)
    return diagram if reached == neighbors.keys() else None
