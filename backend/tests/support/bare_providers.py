"""Minimal concrete providers for testing the adapter base classes' default behavior.

Every abstract method raises NotImplementedError; everything else is the base class's own default.
"""

from __future__ import annotations


def bare(base: type):
    """A concrete subclass of ``base`` whose abstract methods raise NotImplementedError."""

    def unimplemented(*_args, **_kwargs):
        raise NotImplementedError

    methods = {name: unimplemented for name in getattr(base, "__abstractmethods__", ())}
    return type(f"Bare{base.__name__}", (base,), methods)()
