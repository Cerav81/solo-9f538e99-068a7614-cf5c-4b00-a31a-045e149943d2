"""A tiny, dependency-free YAML emitter for the fixed-shape overlay documents.

Only the structures produced by :mod:`svcdir.planner` need to be serialized
(``dict``/``str``/``None``), so instead of taking on a third-party dependency
we emit block mappings where every scalar is double-quoted using JSON escaping
(which is valid YAML) and ``None`` is rendered as ``null``.  The output is
deterministic: callers pass already-ordered keys.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

_SPACE = "  "


def _emit_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"yaml_lite 无法序列化类型: {type(value).__name__}")


def _emit_mapping(data: Mapping[str, Any], indent: int) -> list[str]:
    lines: list[str] = []
    pad = _SPACE * indent
    for key, value in data.items():
        rendered_key = json.dumps(str(key), ensure_ascii=False)
        if isinstance(value, Mapping):
            if not value:
                lines.append(f"{pad}{rendered_key}: {{}}")
                continue
            lines.append(f"{pad}{rendered_key}:")
            lines.extend(_emit_mapping(value, indent + 1))
        else:
            lines.append(f"{pad}{rendered_key}: {_emit_scalar(value)}")
    return lines


def dumps(data: Mapping[str, Any], *, header: str | None = None) -> str:
    """Serialize a mapping to YAML text ending in a single trailing newline."""
    if not isinstance(data, Mapping):
        raise TypeError("yaml_lite.dumps 仅支持映射类型")
    lines: list[str] = []
    if header:
        for line in header.strip().splitlines():
            lines.append(f"# {line}")
    lines.extend(_emit_mapping(data, 0))
    return "\n".join(lines) + "\n"
