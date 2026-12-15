"""The preview/confirm rule every write tool follows.

A write tool must return the exact payload it would write and touch nothing
until the same call repeats with ``confirm=true``. Keeping the preview in one
place makes the shape uniform — and makes it obvious in review when a tool
forgets it.

There is no hidden "auto-confirm": only the literal ``confirm=True`` from the
caller applies a write. Validation runs while the plan is built (before the
preview), so a preview cannot promise a write the confirm will refuse.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

_VERB = re.compile(r"^[a-z][a-z0-9_]*$")


def preview(verb: str, payload: Mapping[str, Any], *, note: str | None = None) -> dict[str, Any]:
    """A dry-run result: the payload, and a promise that nothing was written."""
    if not _VERB.fullmatch(verb):
        raise ValueError(f"a preview needs a plain snake_case verb, not {verb!r}")
    spoken = verb.replace("_", " ")
    base = f"Nothing was written. Call again with confirm=true to {spoken}."
    return {
        "dry_run": True,
        f"would_{verb}": dict(payload),
        "note": f"{note} {base}" if note else base,
    }


def run(
    verb: str,
    payload: Mapping[str, Any],
    *,
    confirm: bool,
    apply: Callable[[], dict[str, Any]],
    note: str | None = None,
) -> dict[str, Any]:
    """Preview unless ``confirm`` is exactly True; then apply and return the result."""
    if confirm is not True:
        return preview(verb, payload, note=note)
    result = apply()
    return {"dry_run": False, "applied": verb, **result}
