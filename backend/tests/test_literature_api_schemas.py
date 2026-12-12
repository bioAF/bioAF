"""The Literature API keeps its Pydantic schemas in the ``app.schemas`` layer.

``app.api.literature`` once declared every request/response model inline, unlike every other
router. The rule kept from that cleanup: no module in the package defines a ``BaseModel`` subclass,
so a sub-router cannot reintroduce inline schemas. Where each schema is re-exported is not a
contract; the HTTP surface is pinned by test_literature_router_structure.py and the internal
OpenAPI artifact.
"""

from __future__ import annotations

import ast
from pathlib import Path

import app.api.literature as lit_api


def _inline_models(source: str) -> list[str]:
    return [
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ClassDef)
        and any(isinstance(base, ast.Name) and base.id == "BaseModel" for base in node.bases)
    ]


def test_no_module_in_the_literature_api_declares_a_schema_inline():
    package_dir = Path(lit_api.__file__).resolve().parent
    offenders = {
        py.relative_to(package_dir).as_posix(): found
        for py in sorted(package_dir.rglob("*.py"))
        if (found := _inline_models(py.read_text()))
    }
    assert offenders == {}, f"Literature API modules define schemas inline: {offenders}"


def test_the_detector_finds_a_nested_inline_schema():
    source = "from pydantic import BaseModel\n\ndef f():\n    class Inline(BaseModel):\n        x: int\n"
    assert _inline_models(source) == ["Inline"]
