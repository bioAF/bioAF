"""Locks the Literature router's public contract across the package split.

Phase 2 of the Literature cleanup splits the single 1.5k-line router module into
an ``app.api.literature`` package of sub-routers (papers, comments, sources, ...)
aggregated under the same ``/api/literature`` prefix. That split must not change
the HTTP surface at all.

``test_route_table_matches_golden`` is the guarantee: it compares the live
router against a golden snapshot captured from the pre-split module
(``tests/data/literature_route_table.golden.json``). Path, methods, endpoint
name, response model, status code, and tags must all match for every route, so
existing and new installs see a byte-for-byte identical API. The schema-layering
rule for every module in the package lives in test_literature_api_schemas.py.
"""

from __future__ import annotations

import json
import typing
from pathlib import Path

from app.api.literature import router

GOLDEN_PATH = Path(__file__).resolve().parent / "data" / "literature_route_table.golden.json"


def _model_repr(rm) -> str | None:
    """Render a response_model so that ``list[A]`` and ``list[B]`` differ.

    A plain ``__name__`` collapses every ``list[...]`` to ``"list"``, which would
    hide a swapped inner type. Keep the generic's argument names.
    """
    if rm is None:
        return None
    if isinstance(rm, type):
        return rm.__name__
    origin = typing.get_origin(rm)
    args = typing.get_args(rm)
    if origin is not None and args:
        inner = ", ".join(a.__name__ if isinstance(a, type) else str(a) for a in args)
        return f"{getattr(origin, '__name__', str(origin))}[{inner}]"
    return str(rm)


def _iter_routes(rt):
    """Yield concrete routes with their full (prefixed) paths.

    Starlette >= 1.3 keeps each ``include_router()`` as an ``_IncludedRouter``
    wrapper in ``.routes`` (with no ``.path``) instead of flattening the routes the
    way older versions did. For such a wrapper, ``effective_route_contexts()``
    yields the resolved routes carrying the full prefixed ``path`` plus the same
    ``methods`` / ``name`` / ``response_model`` / ``status_code`` / ``tags`` /
    ``endpoint`` attributes a concrete route has. This keeps the enumeration
    independent of the installed starlette version (old: flat routes with
    ``.path``; new: wrappers to resolve).
    """
    for r in getattr(rt, "routes", []):
        if hasattr(r, "path"):
            yield r
            continue
        contexts = getattr(r, "effective_route_contexts", None)
        if callable(contexts):
            yield from contexts()


def _live_route_table() -> list[dict]:
    rows = []
    for r in _iter_routes(router):
        methods = sorted(r.methods) if getattr(r, "methods", None) else []
        rows.append(
            {
                "path": r.path,
                "methods": methods,
                "name": r.name,
                "response_model": _model_repr(getattr(r, "response_model", None)),
                "status_code": getattr(r, "status_code", None),
                "tags": list(getattr(r, "tags", []) or []),
            }
        )
    rows.sort(key=lambda x: (x["path"], ",".join(x["methods"])))
    return rows


def test_route_table_matches_golden():
    """The live router exposes exactly the pre-split set of routes, unchanged."""
    golden = json.loads(GOLDEN_PATH.read_text())
    live = _live_route_table()

    # Catch an accidental duplicate registration: the dict comparison below
    # dedups by (path, methods), so a route registered twice would otherwise
    # slip through. Count the flattened live routes (router.routes itself may hold
    # _IncludedRouter wrappers on newer starlette, not the concrete routes).
    assert len(live) == len(golden), f"route count changed: live has {len(live)} routes, golden has {len(golden)}"

    # Compare path-by-path so a mismatch points at the offending route.
    golden_by_key = {(r["path"], tuple(r["methods"])): r for r in golden}
    live_by_key = {(r["path"], tuple(r["methods"])): r for r in live}
    assert set(live_by_key) == set(golden_by_key), (
        "route set changed: "
        f"added={sorted(set(live_by_key) - set(golden_by_key))} "
        f"removed={sorted(set(golden_by_key) - set(live_by_key))}"
    )
    for key, expected in golden_by_key.items():
        assert live_by_key[key] == expected, f"route {key} changed: {live_by_key[key]} != {expected}"
