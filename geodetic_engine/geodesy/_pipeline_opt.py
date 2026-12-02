"""PROJ pipeline step parsing, inversion, and algebraic peephole optimization.

Private to the package.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pyproj import Transformer

_INVERSE = "inv"
_OMIT_SWAP = {"omit_fwd": "omit_inv", "omit_inv": "omit_fwd"}
_OMIT_FLAGS = frozenset(_OMIT_SWAP)
_NOOP = "proj=noop"
_AXIS_SWAP = "proj=axisswap"
_UNIT_CONVERT = "proj=unitconvert"
_PUSH = "proj=push"
_POP = "proj=pop"

_HORIZONTAL_SWAPS = frozenset({"order=2,1", "order=2,1,3"})
_SELF_INVERSE_SWAPS = frozenset({"order=2,1", "order=2,1,3", "order=1,2,-3"})
_HORIZONTAL_UNIT_KEYS = ("xy_in=", "xy_out=")
_VERTICAL_UNIT_KEYS = ("z_in=", "z_out=")
_TEMPORAL_UNIT_KEYS = ("t_in=", "t_out=")
_VERTICAL_MODIFIER_KEYS = ("z_0=", "vunits=", "vto_meter=", "axis=", "geoidgrids=")
_UNIT_AXES = ("xy", "z", "t")
_UNIT_PARAMS = frozenset(
    f"{axis}_{side}" for axis in _UNIT_AXES for side in ("in", "out")
)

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

_CANCELLABLE_BIJECTIONS = frozenset({_AXIS_SWAP, _UNIT_CONVERT})


def exported(transformer: Transformer) -> str:
    """The pipeline of a transformer as PROJ exports it, to read its steps from.

    ``Transformer.definition`` is PROJ's description of what it built, with
    the quotes of a value gone: a grid named ``my grid.tif`` reads there as a
    grid ``my`` and a parameter ``grid.tif``. The export keeps them.
    """
    return transformer.to_proj4() or transformer.definition


def split_tokens(text: str) -> list[str]:
    """Split a PROJ pipeline or step string using PROJ's quoting rules.

    Tokens are separated by whitespace outside double quotes. Backslashes are
    literal (preserving Windows paths), and ``""`` inside double quotes
    represents a literal ``"``. Raises ``ValueError`` on an unclosed quote.
    """
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    has_token = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_quotes:
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_quotes = False
            else:
                buf.append(ch)
        elif ch.isspace():
            if has_token:
                tokens.append("".join(buf).removeprefix("+"))
                buf.clear()
                has_token = False
        elif ch == '"':
            in_quotes = True
            has_token = True
        else:
            buf.append(ch)
            has_token = True
        i += 1
    if in_quotes:
        raise ValueError("unclosed double quote in PROJ pipeline")
    if has_token:
        tokens.append("".join(buf).removeprefix("+"))
    return tokens


def parse_steps(definition: str | None) -> list[str] | None:
    """Split a PROJ pipeline definition into step strings without ``step`` keywords.

    Returns ``None`` if the definition is missing or empty, or has pipeline-level
    parameters before the first ``step`` (which cannot be merged safely).
    """
    parsed = split_pipeline(definition)
    if parsed is None or parsed[0]:
        return None
    return parsed[1]


def split_pipeline(definition: str | None) -> tuple[list[str], list[str]] | None:
    """Split a PROJ definition into its pipeline-level parameters and its steps.

    The parameters are those before the first ``step``, which PROJ applies to
    every step. A definition that is no pipeline is one step, with none.
    Returns ``None`` if the definition is missing, empty or cannot be read.
    """
    if not definition:
        return None
    try:
        tokens = split_tokens(definition)
    except ValueError:
        return None
    if not tokens:
        return None
    if tokens[0] != "proj=pipeline":
        return [], [_format_step(tokens)]

    parameters: list[str] = []
    steps: list[list[str]] = []
    for token in tokens[1:]:
        if token == "step":
            steps.append([])
        elif steps:
            steps[-1].append(token)
        else:
            parameters.append(_format_token(token))
    return parameters, [_format_step(step) for step in steps if step]


def steps_as_built(definition: str | None) -> list[str] | None:
    """The steps of a PROJ definition, each with the parameters PROJ builds it with.

    PROJ gives every step the parameters stated before the first ``step`` too,
    after its own: a value the step states itself is the one read, and ``inv``
    stated on both cancels out. Returns ``None`` if the definition is missing,
    empty or cannot be read.
    """
    parsed = split_pipeline(definition)
    if parsed is None:
        return None
    shared = [token for parameter in parsed[0] for token in _tokens(parameter)]
    if not shared:
        return parsed[1]
    return [_with_shared(step, shared) for step in parsed[1]]


def _with_shared(step: str, shared: list[str]) -> str:
    own = _tokens(step)
    stated = {token.partition("=")[0] for token in own}
    inherited = [token for token in shared if token.partition("=")[0] not in stated]
    inverted = (own.count(_INVERSE) + shared.count(_INVERSE)) % 2 == 1
    tokens = [token for token in (*own, *inherited) if token != _INVERSE]
    return _format_step([_INVERSE, *tokens] if inverted else tokens)


def format_pipeline(steps: Sequence[str]) -> str:
    """Format PROJ step strings into one runnable ``proj=pipeline`` string."""
    kept = [step for step in steps if _NOOP not in _tokens(step)]
    if not kept:
        return _NOOP
    return " ".join(["proj=pipeline", *(f"step {step}" for step in kept)])


def invert_step(step: str) -> str:
    """Return the exact PROJ inverse of a single pipeline step."""
    tokens = [_OMIT_SWAP.get(t, t) for t in _tokens(step)]
    if _PUSH in tokens:
        return _format_step([_POP if t == _PUSH else t for t in tokens])
    if _POP in tokens:
        return _format_step([_PUSH if t == _POP else t for t in tokens])
    if _AXIS_SWAP in tokens and _SELF_INVERSE_SWAPS.intersection(tokens):
        return _format_step([t for t in tokens if t != _INVERSE])
    if _UNIT_CONVERT in tokens:
        if _INVERSE in tokens:
            return _format_step([t for t in tokens if t != _INVERSE])
        return _format_step([_swap_unit_token(t) for t in tokens])
    if _INVERSE in tokens:
        return _format_step([t for t in tokens if t != _INVERSE])
    return _format_step([_INVERSE, *tokens])


def _swap_unit_token(token: str) -> str:
    key, sep, value = token.partition("=")
    if not sep:
        return token
    if key.endswith("_in"):
        return f"{key[:-3]}_out={value}"
    if key.endswith("_out"):
        return f"{key[:-4]}_in={value}"
    return token


def preserves_z(step: str) -> bool:
    """Whether ``step`` is guaranteed to leave ``v_3`` untouched."""
    tokens = _tokens(step)
    if not tokens:
        return True
    if any(t.startswith(_VERTICAL_MODIFIER_KEYS) for t in tokens):
        return False
    if _AXIS_SWAP in tokens:
        return bool(_HORIZONTAL_SWAPS.intersection(tokens))
    if _UNIT_CONVERT in tokens:
        return not any(t.startswith(_VERTICAL_UNIT_KEYS) for t in tokens)
    if _PUSH in tokens or _POP in tokens:
        return "v_3" not in tokens
    return bool(_Z_INVARIANT_METHODS.intersection(tokens))


def is_horizontal_bookkeeping(step: str) -> bool:
    """Whether ``step`` only adjusts horizontal axis order or angular units."""
    tokens = _tokens(step)
    if _OMIT_FLAGS.intersection(tokens):
        return False
    if _AXIS_SWAP in tokens:
        return bool(_HORIZONTAL_SWAPS.intersection(tokens))
    if _UNIT_CONVERT in tokens:
        return _is_horizontal_unitconvert(tokens)
    return False


def _is_horizontal_unitconvert(tokens: Sequence[str]) -> bool:
    other = [t for t in tokens if t not in (_UNIT_CONVERT, _INVERSE)]
    return bool(other) and all(t.startswith(_HORIZONTAL_UNIT_KEYS) for t in other)


def strip_horizontal_bookkeeping(steps: Sequence[str]) -> list[str]:
    """Strip at most one outer horizontal axis-swap and unit-conversion per end."""
    result = [step for step in steps if _NOOP not in _tokens(step)]
    for end in (0, -1):
        stripped_swap = False
        stripped_unit = False
        while result:
            tokens = _tokens(result[end])
            if _OMIT_FLAGS.intersection(tokens):
                break
            if _AXIS_SWAP in tokens and not stripped_swap:
                stripped = _strip_horizontal_from_step(result[end])
                if stripped == result[end]:
                    break
                stripped_swap = True
            elif _UNIT_CONVERT in tokens and not stripped_unit:
                stripped = _strip_horizontal_from_step(result[end])
                if stripped == result[end]:
                    break
                stripped_unit = True
            else:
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
    if not params or not params.keys() <= _UNIT_PARAMS:
        return False
    return all(
        params.get(f"{axis}_in") == params.get(f"{axis}_out")
        for axis in _UNIT_AXES
        if f"{axis}_in" in params or f"{axis}_out" in params
    )


def optimize_steps(steps: Sequence[str]) -> list[str]:
    """Simplify a flat PROJ step list via sound algebraic peephole rewrites.

    1. Drop ``proj=noop`` and identity ``unitconvert`` steps.
    2. Cancel adjacent inverse pairs (``rad->deg`` + ``deg->rad``, double
       ``axisswap``, ``proj=X`` + ``inv proj=X``, forward ``push R`` + ``pop R``).
    3. Merge consecutive same-axis ``unitconvert`` steps.
    4. Remove ``proj=push v_3`` ... ``proj=pop v_3`` wrappers when nothing inside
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
    if _OMIT_FLAGS.intersection(t1) or _OMIT_FLAGS.intersection(t2):
        return False
    # Only forward push followed by forward pop cancels (pop-then-push modifies v_i!).
    if _PUSH in t1 and _POP in t2 and _INVERSE not in t1 and _INVERSE not in t2:
        return sorted(t for t in t1 if t != _PUSH) == sorted(t for t in t2 if t != _POP)
    if not _CANCELLABLE_BIJECTIONS.intersection(t1):
        return False
    # Temporal unitconvert (e.g. decimalyear -> yyyymmdd) can round sub-day epochs.
    if _UNIT_CONVERT in t1 and any(t.startswith(_TEMPORAL_UNIT_KEYS) for t in t1):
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
        elif _touches_z_stack(step) or (depth == 0 and not preserves_z(step)):
            return False
    return depth == 0


def _touches_z_stack(step: str) -> bool:
    tokens = _tokens(step)
    return (_PUSH in tokens or _POP in tokens) and "v_3" in tokens


def _strip_horizontal_from_step(step: str) -> str:
    tokens = _tokens(step)
    if _AXIS_SWAP in tokens:
        return "" if _HORIZONTAL_SWAPS.intersection(tokens) else step
    if _UNIT_CONVERT in tokens:
        kept = [t for t in tokens if not t.startswith(_HORIZONTAL_UNIT_KEYS)]
        if kept == tokens:
            return step
        has_other = any(t not in (_UNIT_CONVERT, _INVERSE) for t in kept)
        return _format_step(kept) if has_other else ""
    return step


def _is_push_z(step: str) -> bool:
    return sorted(_tokens(step)) == [_PUSH, "v_3"]


def _is_pop_z(step: str) -> bool:
    return sorted(_tokens(step)) == [_POP, "v_3"]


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
    return split_tokens(step)


def _format_step(tokens: Sequence[str]) -> str:
    return " ".join(_format_token(t) for t in tokens)


def _format_token(token: str) -> str:
    if not any(ch.isspace() or ch == '"' for ch in token):
        return token
    key, sep, value = token.partition("=")
    if sep:
        return f'{key}="{value.replace(chr(34), chr(34) * 2)}"'
    return f'"{token.replace(chr(34), chr(34) * 2)}"'
