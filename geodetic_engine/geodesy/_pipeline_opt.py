"""PROJ pipeline step parsing, inversion, and algebraic peephole optimization.

Private to the package.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence

_INVERSE = "inv"
_NOOP = "proj=noop"
_AXIS_SWAP = "proj=axisswap"
_UNIT_CONVERT = "proj=unitconvert"
_PUSH = "proj=push"
_POP = "proj=pop"

_HORIZONTAL_SWAPS = frozenset({"order=2,1", "order=2,1,3"})
_SELF_INVERSE_SWAPS = frozenset({"order=2,1", "order=2,1,3", "order=1,2,-3"})
_HORIZONTAL_UNIT_KEYS = ("xy_in=", "xy_out=")
_VERTICAL_UNIT_KEYS = ("z_in=", "z_out=")

# PROJ methods guaranteed to operate purely in 2D horizontal coordinates (never
# reading or modifying z/v_3) and to be lossless bijections for inverse cancellation.
_PURE_2D_PROJECTIONS = frozenset(
    {
        "proj=utm",
        "proj=tmerc",
        "proj=etmerc",
        "proj=lcc",
        "proj=merc",
        "proj=stere",
        "proj=sterea",
        "proj=omerc",
        "proj=laea",
        "proj=eqc",
        "proj=cass",
        "proj=krovak",
        "proj=somerc",
        "proj=poly",
        "proj=aea",
        "proj=nzmg",
        "proj=ob_tran",
        "proj=longlat",
    }
)

_Z_INVARIANT_METHODS = _PURE_2D_PROJECTIONS | frozenset(
    {"proj=hgridshift", "proj=horner", _NOOP}
)

_CANCELLABLE_BIJECTIONS = _PURE_2D_PROJECTIONS | frozenset({_AXIS_SWAP, _UNIT_CONVERT})


def parse_steps(definition: str) -> list[str] | None:
    """Split a PROJ pipeline definition into step strings without ``step`` keywords.

    Returns ``None`` if the definition is empty or has pipeline-level parameters
    before the first ``step`` (which cannot be merged safely into another pipeline).
    """
    try:
        tokens = [token.removeprefix("+") for token in shlex.split(definition)]
    except ValueError:
        return None
    if not tokens:
        return None
    if tokens[0] != "proj=pipeline":
        return [_format_step(tokens)]

    steps: list[list[str]] = []
    for token in tokens[1:]:
        if token == "step":
            steps.append([])
        elif not steps:
            return None
        else:
            steps[-1].append(token)
    return [_format_step(step) for step in steps if step]


def format_pipeline(steps: Sequence[str]) -> str:
    """Format PROJ step strings into one runnable ``proj=pipeline`` string."""
    kept = [step for step in steps if _NOOP not in _tokens(step)]
    if not kept:
        return _NOOP
    return " ".join(["proj=pipeline", *(f"step {step}" for step in kept)])


def invert_step(step: str) -> str:
    """Return the exact PROJ inverse of a single pipeline step."""
    tokens = _tokens(step)
    if _PUSH in tokens:
        return _format_step([_POP if t == _PUSH else t for t in tokens])
    if _POP in tokens:
        return _format_step([_PUSH if t == _POP else t for t in tokens])
    if _AXIS_SWAP in tokens and _SELF_INVERSE_SWAPS.intersection(tokens):
        return _format_step([t for t in tokens if t != _INVERSE])
    if _UNIT_CONVERT in tokens:
        swapped = [
            t.replace("_in=", "\0").replace("_out=", "_in=").replace("\0", "_out=")
            for t in tokens
            if t != _INVERSE
        ]
        return _format_step(swapped)
    if _INVERSE in tokens:
        return _format_step([t for t in tokens if t != _INVERSE])
    return _format_step([_INVERSE, *tokens])


def preserves_z(step: str) -> bool:
    """Whether ``step`` is guaranteed to leave ``v_3`` untouched."""
    tokens = _tokens(step)
    if not tokens:
        return True
    if _AXIS_SWAP in tokens:
        return bool(_HORIZONTAL_SWAPS.intersection(tokens))
    if _UNIT_CONVERT in tokens:
        return not any(t.startswith(_VERTICAL_UNIT_KEYS) for t in tokens)
    if _PUSH in tokens or _POP in tokens:
        return "v_3" not in tokens
    return bool(_Z_INVARIANT_METHODS.intersection(tokens))


def is_horizontal_only(step: str) -> bool:
    """Whether ``step`` only touches ``(v_1, v_2)``, leaving ``v_3`` and stack alone."""
    tokens = _tokens(step)
    if _PUSH in tokens or _POP in tokens:
        return False
    if _AXIS_SWAP in tokens:
        return bool(_HORIZONTAL_SWAPS.intersection(tokens))
    if _UNIT_CONVERT in tokens:
        return not any(t.startswith(_VERTICAL_UNIT_KEYS) for t in tokens)
    return bool(_PURE_2D_PROJECTIONS.intersection(tokens))


def is_horizontal_bookkeeping(step: str) -> bool:
    """Whether ``step`` only adjusts horizontal axis order or angular units."""
    tokens = _tokens(step)
    if _AXIS_SWAP in tokens:
        return bool(_HORIZONTAL_SWAPS.intersection(tokens))
    if _UNIT_CONVERT in tokens:
        return any(t.startswith(_HORIZONTAL_UNIT_KEYS) for t in tokens) and not any(
            t.startswith(_VERTICAL_UNIT_KEYS) for t in tokens
        )
    return False


def strip_horizontal_bookkeeping(steps: Sequence[str]) -> list[str]:
    """Strip outer horizontal axis-swap and angular unit-conversion steps."""
    result = [step for step in steps if _NOOP not in _tokens(step)]
    for end in (0, -1):
        while result:
            stripped = _strip_horizontal_from_step(result[end])
            if stripped == result[end]:
                break
            if stripped:
                result[end] = stripped
                break
            del result[end]
    return result


def _is_identity_unitconvert(step: str) -> bool:
    tokens = _tokens(step)
    if _UNIT_CONVERT not in tokens or _INVERSE in tokens:
        return False
    params = _kv_params(tokens)
    if not params:
        return False
    for prefix in ("xy", "z"):
        k_in, k_out = f"{prefix}_in", f"{prefix}_out"
        if k_in in params and k_out in params and params[k_in] != params[k_out]:
            return False
    return True


def optimize_steps(steps: Sequence[str]) -> list[str]:
    """Simplify a flat PROJ step list via sound algebraic peephole rewrites.

    1. Drop ``proj=noop`` and identity ``unitconvert`` steps.
    2. Cancel adjacent inverse pairs (``rad->deg`` + ``deg->rad``, double
       ``axisswap``, ``proj=X`` + ``inv proj=X``, ``push R`` + ``pop R``).
    3. Merge consecutive same-axis ``unitconvert`` steps.
    4. Remove dead horizontal-only steps immediately before ``proj=pop v_1 v_2``.
    5. Remove ``proj=push v_3`` ... ``proj=pop v_3`` wrappers when nothing inside
       can modify ``v_3``.
    """
    current = [
        step
        for step in steps
        if _NOOP not in _tokens(step) and not _is_identity_unitconvert(step)
    ]
    changed = True
    while changed:
        changed = False
        reduced = _reduce_adjacent(current)
        if reduced != current:
            current, changed = reduced, True
            continue
        trimmed = _drop_dead_before_pop_xy(current)
        if trimmed != current:
            current, changed = trimmed, True
            continue
        unwrapped = _drop_redundant_z_hold(current)
        if unwrapped != current:
            current, changed = unwrapped, True
    return current


def _reduce_adjacent(steps: list[str]) -> list[str]:
    out: list[str] = []
    for step in steps:
        if out and _cancels(out[-1], step):
            out.pop()
            continue
        if out and (merged := _merge_unitconvert(out[-1], step)) is not None:
            out.pop()
            if merged:
                out.append(merged)
            continue
        out.append(step)
    return out


def _cancels(first: str, second: str) -> bool:
    t1, t2 = _tokens(first), _tokens(second)
    # Only push followed by pop cancels (pop followed by push modifies v_i!).
    if _PUSH in t1 and _POP in t2:
        return sorted(t for t in t1 if t != _PUSH) == sorted(t for t in t2 if t != _POP)
    if not _CANCELLABLE_BIJECTIONS.intersection(t1):
        return False
    return sorted(_tokens(invert_step(first))) == sorted(t2)


def _merge_unitconvert(first: str, second: str) -> str | None:
    """Merge two consecutive single-axis ``unitconvert`` steps if chained."""
    t1, t2 = _tokens(first), _tokens(second)
    if _UNIT_CONVERT not in t1 or _UNIT_CONVERT not in t2:
        return None
    if _INVERSE in t1 or _INVERSE in t2:
        return None
    p1 = _kv_params(t1)
    p2 = _kv_params(t2)
    if p1 is None or p2 is None:
        return None
    for prefix in ("xy", "z"):
        k_in, k_out = f"{prefix}_in", f"{prefix}_out"
        if (
            set(p1) == {k_in, k_out}
            and set(p2) == {k_in, k_out}
            and p1[k_out] == p2[k_in]
        ):
            if p1[k_in] == p2[k_out]:
                return ""
            return f"{_UNIT_CONVERT} {k_in}={p1[k_in]} {k_out}={p2[k_out]}"
    return None


def _drop_dead_before_pop_xy(steps: list[str]) -> list[str]:
    out: list[str] = []
    for step in steps:
        if _is_pop_xy(step):
            while out and is_horizontal_only(out[-1]):
                out.pop()
        out.append(step)
    return out


def _drop_redundant_z_hold(steps: list[str]) -> list[str]:
    """Remove matched ``push v_3`` ... ``pop v_3`` pairs that guard no z-write."""
    stack: list[int] = []
    remove: set[int] = set()
    for index, step in enumerate(steps):
        if _is_push_z(step):
            stack.append(index)
        elif _is_pop_z(step) and stack:
            start = stack.pop()
            if _z_protected_region_is_redundant(steps, start, index):
                remove.add(start)
                remove.add(index)
    if not remove:
        return steps
    return [step for i, step in enumerate(steps) if i not in remove]


def _z_protected_region_is_redundant(steps: list[str], start: int, end: int) -> bool:
    """Whether every step strictly inside ``(start, end)`` preserves ``v_3``."""
    depth = 0
    for step in steps[start + 1 : end]:
        if _is_push_z(step):
            depth += 1
        elif _is_pop_z(step):
            if depth == 0:
                return False
            depth -= 1
        elif depth == 0 and not preserves_z(step):
            return False
    return depth == 0


def _strip_horizontal_from_step(step: str) -> str:
    tokens = _tokens(step)
    if _AXIS_SWAP in tokens:
        return "" if _HORIZONTAL_SWAPS.intersection(tokens) else step
    if _UNIT_CONVERT in tokens:
        kept = [t for t in tokens if not t.startswith(_HORIZONTAL_UNIT_KEYS)]
        if kept == tokens:
            return step
        has_z = any(t.startswith(_VERTICAL_UNIT_KEYS) for t in kept)
        return _format_step(kept) if has_z else ""
    return step


def _is_push_z(step: str) -> bool:
    return sorted(_tokens(step)) == [_PUSH, "v_3"]


def _is_pop_z(step: str) -> bool:
    return sorted(_tokens(step)) == [_POP, "v_3"]


def _is_pop_xy(step: str) -> bool:
    return sorted(_tokens(step)) == [_POP, "v_1", "v_2"]


def _kv_params(tokens: list[str]) -> dict[str, str] | None:
    params: dict[str, str] = {}
    for token in tokens:
        if token == _UNIT_CONVERT:
            continue
        key, sep, value = token.partition("=")
        if not sep:
            return None
        params[key] = value
    return params


def _tokens(step: str) -> list[str]:
    return [token.removeprefix("+") for token in shlex.split(step)]


def _format_step(tokens: Sequence[str]) -> str:
    return " ".join(
        shlex.quote(t) if any(c.isspace() for c in t) else t for t in tokens
    )
