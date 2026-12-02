"""Canonical rad-frame H+V decomposition, state-graph planner, and pipeline emitter.

Decomposes compound CRSs (including those with a BoundCRS horizontal component),
3D geographic/projected CRSs, and geocentric CRSs into a horizontal frame and a
height. Plans horizontal and vertical operations together over the combined
``(horizontal_datum, height_surface)`` state graph -- naturally supporting
hub-datum (third-datum) vertical operations -- and emits one minimal PROJ step
sequence in geographic radians for single-Transformer compilation.

Private to the package.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from pyproj import CRS, Transformer
from pyproj.exceptions import CRSError

from geodetic_engine._referencing.projjson import operation_nodes
from geodetic_engine.geodesy import _datum, _pipeline_opt
from geodetic_engine.geodesy._datum import Datum
from geodetic_engine.geodesy.crs import CoordinateReferenceSystem
from geodetic_engine.geodesy.operation import (
    _VISUALIZATION_SUFFIX,
    OperationRequest,
    base_authority,
)

_GEOGRAPHIC = frozenset({"Geographic 2D CRS", "Geographic 3D CRS"})
_GEOCENTRIC = "Geocentric CRS"
_GEODETIC = _GEOGRAPHIC | {_GEOCENTRIC}
_PROJECTED = "Projected CRS"
_HORIZONTAL = frozenset({"Geographic 2D CRS", _PROJECTED})
_VERTICAL = "Vertical CRS"
_COMPOUND = "Compound CRS"

_TO_RAD = "proj=unitconvert xy_in=deg xy_out=rad"
_TO_DEG = "proj=unitconvert xy_in=rad xy_out=deg"
_DEPTH_SWAP = "proj=axisswap order=1,2,-3"
_PUSH_XY = "proj=push v_1 v_2"
_POP_XY = "proj=pop v_1 v_2"
_PUSH_Z = "proj=push v_3"
_POP_Z = "proj=pop v_3"

_HEIGHT_STEPS = frozenset({"proj=vgridshift", "proj=vertoffset"})
_HORIZONTAL_OFFSETS = ("dlat=", "dlon=")
_SEARCH_LIMIT = 5_000

_LON_LAT_CS = {
    "subtype": "ellipsoidal",
    "axis": [
        {
            "name": "Geodetic longitude",
            "abbreviation": "Lon",
            "direction": "east",
            "unit": "degree",
        },
        {
            "name": "Geodetic latitude",
            "abbreviation": "Lat",
            "direction": "north",
            "unit": "degree",
        },
    ],
}


class AmbiguousOrder(Exception):
    """Operations have multiple equally valid orders with different results."""


@dataclass(frozen=True, slots=True)
class Height:
    """Third coordinate semantics: reference surface, unit in metres, and direction."""

    datum: Datum
    ellipsoidal: bool
    metres: float
    up: bool
    name: str

    def same_surface(self, other: Height) -> bool:
        return self.ellipsoidal == other.ellipsoidal and self.datum.same_as(other.datum)

    def within(self, stated: Height) -> bool:
        return self.ellipsoidal == stated.ellipsoidal and self.datum.within(
            stated.datum
        )

    @property
    def described(self) -> str:
        if self.ellipsoidal:
            return f"the height above the ellipsoid of {self.name!r}"
        return repr(self.name)


@dataclass(frozen=True, slots=True)
class CrsParts:
    """A 3D or compound CRS decomposed into horizontal frame, height, and adapters."""

    raw: CRS
    horizontal: CoordinateReferenceSystem
    datum: Datum
    height: Height
    geographic: CRS
    geocentric: bool = False
    bound_op: OperationRequest | None = None


@dataclass(frozen=True, slots=True)
class HorizontalOp:
    """A horizontal datum operation edge between two datums."""

    key: int
    label: str
    source_datum: Datum
    target_datum: Datum
    source_crs: CRS
    target_crs: CRS
    required: bool = True
    allowed_direction: bool | None = None


@dataclass(frozen=True, slots=True)
class VerticalOp:
    """Vertical operation edge between two heights (or ellipsoid and vertical datum)."""

    key: int
    label: str
    reads: Height
    writes: Height
    position: Datum | None
    steps: tuple[str, ...]
    projected: CRS | None = None

    @property
    def keeps_position(self) -> bool:
        return all(_changes_height_alone(step.split()) for step in self.steps)

    @property
    def between_heights(self) -> bool:
        return not (self.reads.ellipsoidal or self.writes.ellipsoidal)


@dataclass(frozen=True, slots=True)
class PlannedHorizontal:
    op: HorizontalOp
    inverse: bool
    three_dimensional: bool
    from_datum: Datum
    to_datum: Datum
    crossing: Height
    arrives: Height


@dataclass(frozen=True, slots=True)
class PlannedVertical:
    op: VerticalOp
    inverse: bool
    at_datum: Datum

    @property
    def reads(self) -> Height:
        return self.op.writes if self.inverse else self.op.reads

    @property
    def writes(self) -> Height:
        return self.op.reads if self.inverse else self.op.writes


PlannedStep = PlannedHorizontal | PlannedVertical


def split(crs: CoordinateReferenceSystem) -> CrsParts | None:
    """Decompose a compound, 3D geographic/projected, geocentric, or bound-3D CRS."""
    whole = crs.crs
    kind = whole.type_name
    bound_op: OperationRequest | None = None
    geocentric = False

    if whole.is_bound:
        bound_op = _bound_request(whole)
        if bound_op is None or whole.source_crs is None:
            return None
        whole = whole.source_crs
        kind = whole.type_name

    if kind == _COMPOUND:
        components = whole.sub_crs_list
        if len(components) != 2:
            return None
        horizontal, vertical = components
        horizontal = CoordinateReferenceSystem.from_user_input(horizontal).crs
        if horizontal.is_bound:
            bound_op = _bound_request(horizontal)
            if bound_op is None or horizontal.source_crs is None:
                return None
            horizontal = horizontal.source_crs
        if horizontal.type_name not in _HORIZONTAL or vertical.type_name != _VERTICAL:
            return None
        height = _vertical_height(vertical)
        base = horizontal.geodetic_crs
        if base is None:
            return None
        geographic = _longitude_latitude(base)
    elif kind in ("Geographic 3D CRS", _PROJECTED) and len(whole.axis_info) == 3:
        horizontal = whole.to_2d()
        height = _ellipsoidal_height(whole)
        base = horizontal.geodetic_crs
        if base is None:
            return None
        geographic = _longitude_latitude(base)
    elif kind == _GEOCENTRIC and len(whole.axis_info) == 3:
        geocentric = True
        geo_crs = _geographic_from_geocentric(whole)
        if geo_crs is None:
            return None
        geographic = geo_crs
        horizontal = geographic
        found_d = _datum.datums(whole)
        if len(found_d) != 1:
            return None
        height = Height(
            found_d[0], ellipsoidal=True, metres=1.0, up=True, name=_name(whole)
        )
    else:
        return None

    found = _datum.datums(horizontal)
    if height is None or len(found) != 1 or len(horizontal.axis_info) != 2:
        return None
    return CrsParts(
        raw=whole,
        horizontal=CoordinateReferenceSystem(horizontal, horizontal.srs),
        datum=found[0],
        height=height,
        geographic=geographic,
        geocentric=geocentric,
        bound_op=bound_op,
    )


def is_horizontal(source: CRS, target: CRS) -> bool:
    kinds = _GEODETIC | {_PROJECTED}
    return source.type_name in kinds and target.type_name in kinds


def horizontal_operation(
    key: int,
    label: str,
    source: CRS,
    target: CRS,
    *,
    required: bool = True,
    allowed_direction: bool | None = None,
) -> HorizontalOp | None:
    if not is_horizontal(source, target):
        return None
    src_d, tgt_d = _datum.datums(source), _datum.datums(target)
    if len(src_d) != 1 or len(tgt_d) != 1:
        return None
    return HorizontalOp(
        key, label, src_d[0], tgt_d[0], source, target, required, allowed_direction
    )


def vertical_operation(
    key: int,
    label: str,
    source: CRS,
    target: CRS,
    definition: object,
    steps: Sequence[str],
) -> VerticalOp | None:
    """Parse an operation between vertical or ellipsoidal heights for chaining."""
    reads, writes = _end_height(source, target), _end_height(target, source)
    if reads is None or writes is None or (reads.ellipsoidal and writes.ellipsoidal):
        return None
    stated = _interpolation_crss(definition)
    if len(stated) > 1:
        return None
    position: Datum | None = None
    projected: CRS | None = None
    if stated:
        found = _datum.datums(stated[0])
        if len(found) != 1:
            return None
        position = found[0]
        if stated[0].type_name == _PROJECTED:
            if any(axis.unit_conversion_factor != 1.0 for axis in stated[0].axis_info):
                return None
            projected = stated[0]
        elif stated[0].type_name not in _GEOGRAPHIC:
            return None
    elif reads.ellipsoidal:
        position = reads.datum
    elif writes.ellipsoidal:
        position = writes.datum

    core = _pipeline_opt.strip_horizontal_bookkeeping(steps)
    if any(_pipeline_opt.is_horizontal_bookkeeping(s) for s in core):
        return None
    if _COMPOUND in (source.type_name, target.type_name) and not all(
        _changes_height_alone(s.split()) for s in core
    ):
        return None
    return VerticalOp(key, label, reads, writes, position, tuple(core), projected)


def plan_chain(
    source: CrsParts,
    target: CrsParts,
    h_ops: Sequence[HorizontalOp],
    v_ops: Sequence[VerticalOp],
) -> tuple[PlannedStep, ...] | None:
    """Find the unique optimal ordering of horizontal and vertical operations.

    Searches the unified ``(horizontal_datum, height_surface)`` state graph so
    vertical operations can run on ``source.datum``, ``target.datum``, or any
    intermediate hub datum traversed by horizontal operations.
    """
    moves = not source.datum.equals(target.datum)
    least: tuple[int, int, int] | None = None
    best: list[tuple[PlannedStep, ...]] = []

    for candidate in _search_plans(source, target, h_ops, v_ops):
        cost = _plan_cost(candidate, source, target, moves=moves)
        if least is None or cost < least:
            least, best = cost, [candidate]
        elif cost == least:
            best.append(candidate)

    if not best:
        return None

    # Distinct operation sequences (ignoring where a same-datum vertical op sits).
    by_seq: dict[tuple[tuple[int, bool], ...], tuple[PlannedStep, ...]] = {}
    for candidate in best:
        by_seq.setdefault(_op_sequence(candidate), candidate)
    if len(by_seq) > 1:
        first, second = list(by_seq.values())[:2]
        raise AmbiguousOrder(
            f"they connect {source.height.described} to {target.height.described} "
            f"in more than one way, to different results: {_described(first)}; "
            f"or {_described(second)}. Name operations that determine one order"
        )
    if moves:
        # Check if a position-free vertical op can sit on different horizontal sides.
        sides = [
            {
                s.op.key: s.at_datum.name
                for s in cand
                if isinstance(s, PlannedVertical) and s.op.position is None
            }
            for cand in best
        ]
        undecided = [
            op.label
            for op in v_ops
            if op.position is None and len({side[op.key] for side in sides}) > 1
        ]
        if undecided:
            one = len(undecided) == 1
            raise AmbiguousOrder(
                f"{' and '.join(undecided)} {'states' if one else 'state'} no "
                f"datum for {'its position' if one else 'their positions'}, and "
                f"{'belongs' if one else 'belong'} before the horizontal datum "
                "change as much as after it, to different results. Split into "
                "two transformations"
            )
    # Deterministic tie-break when horizontal datum is unchanged (earlier vertical).
    return min(best, key=_after_count)


def emit_steps(
    source: CrsParts,
    target: CrsParts,
    plan: Sequence[PlannedStep],
    *,
    core_of: Callable[[int], Transformer],
    can_change_height: Callable[[Transformer], bool],
) -> list[str]:
    """Emit minimal PROJ pipeline steps in a canonical geographic-radians frame."""
    if (
        not plan
        and not source.geocentric
        and not target.geocentric
        and source.horizontal.crs == target.horizontal.crs
    ):
        return _pipeline_opt.optimize_steps(height_steps(source.height, target.height))

    steps: list[str] = []
    steps.extend(_entry_to_rad(source))

    cur_datum = source.datum
    cur_height = source.height
    cur_geog = source.geographic

    for idx, step in enumerate(plan):
        if isinstance(step, PlannedVertical):
            steps.extend(height_steps(cur_height, step.reads))
            steps.extend(_emit_vertical(step, cur_datum, cur_geog))
            cur_height = step.writes
        else:
            next_needed = _next_needed_height(plan[idx + 1 :], target.height)
            h_steps, cur_height, cur_datum, cur_geog = _emit_horizontal(
                step,
                core_of(step.op.key),
                cur_datum,
                cur_height,
                cur_geog,
                next_needed,
                target.geographic,
                can_change_height=can_change_height,
            )
            steps.extend(h_steps)

    steps.extend(height_steps(cur_height, target.height))
    steps.extend(_exit_from_rad(target))
    return _pipeline_opt.optimize_steps(steps)


def height_steps(current: Height, wanted: Height) -> tuple[str, ...]:
    steps: list[str] = []
    if current.metres != wanted.metres:
        steps.append(
            f"proj=unitconvert z_in={current.metres!r} z_out={wanted.metres!r}"
        )
    if current.up != wanted.up:
        steps.append(_DEPTH_SWAP)
    return tuple(steps)


def metres_up(height: Height) -> Height:
    return Height(height.datum, height.ellipsoidal, 1.0, True, height.name)


def gap(
    source: CrsParts,
    target: CrsParts,
    h_ops: Sequence[HorizontalOp],
    v_ops: Sequence[VerticalOp],
) -> str:
    """Explain why no valid chain connects ``source`` to ``target``."""
    h_moves = not source.datum.equals(target.datum)
    v_moves = not source.height.same_surface(target.height)
    if h_moves and not h_ops:
        return (
            f"the horizontal datum changes from {source.datum.name!r} to "
            f"{target.datum.name!r}, which no operation named makes; name the "
            "horizontal operation as well"
        )
    if v_moves and not v_ops:
        kind = (
            "which takes a geoid model that was not named"
            if source.height.ellipsoidal != target.height.ellipsoidal
            else "a change of vertical datum that no operation named makes"
        )
        return (
            f"the height changes from {source.height.described} to "
            f"{target.height.described}, {kind}; name the vertical operation as well"
        )
    reachable = {source.datum, target.datum} | {
        d for op in h_ops for d in (op.source_datum, op.target_datum)
    }
    elsewhere = [
        (op.label, op.position)
        for op in v_ops
        if op.position is not None
        and not any(op.position.within(d) or op.position.same_as(d) for d in reachable)
    ]
    described = "; ".join(
        f"{op.label} runs between {op.reads.described} and {op.writes.described}"
        + ("" if op.position is None else f", at a position on {op.position.name!r}")
        for op in v_ops
    )
    advice = ""
    if elsewhere:
        labels = ", ".join(label for label, _ in elsewhere)
        advice = (
            f". No datum traversed by the requested operations matches {labels}; "
            "include the horizontal operations to and from that datum, or split "
            "into two transformations"
        )
    return (
        f"no order of the operations named connects {source.height.described} "
        f"(on {source.datum.name!r}) to {target.height.described} "
        f"(on {target.datum.name!r})" + (f": {described}" if described else "") + advice
    )


# ---------------------------------------------------------------------------
# Unified state-graph planner internals
# ---------------------------------------------------------------------------


def _search_plans(
    source: CrsParts,
    target: CrsParts,
    h_ops: Sequence[HorizontalOp],
    v_ops: Sequence[VerticalOp],
) -> Iterator[tuple[PlannedStep, ...]]:
    req_h = sum(1 << i for i, op in enumerate(h_ops) if op.required)
    full_h = (1 << len(h_ops)) - 1
    full_v = (1 << len(v_ops)) - 1
    tried = 0

    def dfs(
        h_datum: Datum,
        h_stated: bool,
        height: Height,
        v_stated: bool,
        h_mask: int,
        v_mask: int,
        acc: tuple[PlannedStep, ...],
    ) -> Iterator[tuple[PlannedStep, ...]]:
        nonlocal tried
        tried += 1
        if tried > _SEARCH_LIMIT:
            raise AmbiguousOrder(
                "they can be put in more orders than are tried. Name fewer "
                "operations or split into multiple transformations"
            )
        if (h_mask & req_h) == req_h and v_mask == full_v:
            h_ok = (
                h_datum.equals(target.datum)
                if h_stated
                else h_datum.within(target.datum)
            )
            v_ok = _height_arrives(height, v_stated, target.height)
            if h_ok and v_ok:
                yield acc
                return
            if h_mask == full_h:
                return

        # Try unused vertical operations at the current horizontal datum.
        for idx, v_op in enumerate(v_ops):
            bit = 1 << idx
            if v_mask & bit:
                continue
            pos = v_op.position
            if pos is not None:
                if h_stated and not pos.within(h_datum):
                    continue
                if not h_stated and not pos.same_as(h_datum):
                    continue
            for inverse in (False, True):
                step = PlannedVertical(v_op, inverse, h_datum)
                reads = step.reads
                matches = (
                    reads.within(height) if v_stated else reads.same_surface(height)
                )
                if not matches:
                    continue
                yield from dfs(
                    h_datum,
                    h_stated,
                    step.writes,
                    False,
                    h_mask,
                    v_mask | bit,
                    (*acc, step),
                )

        # Try unused horizontal operations from the current horizontal datum.
        for idx, h_op in enumerate(h_ops):
            bit = 1 << idx
            if h_mask & bit:
                continue
            directions = (
                (False, True)
                if h_op.allowed_direction is None
                else (h_op.allowed_direction,)
            )
            for inverse in directions:
                entry_d = h_op.target_datum if inverse else h_op.source_datum
                exit_d = h_op.source_datum if inverse else h_op.target_datum
                if h_stated and not entry_d.within(h_datum):
                    continue
                if not h_stated and not entry_d.same_as(h_datum):
                    continue
                crossed = _cross_height(height, h_datum, exit_d, v_stated=v_stated)
                if crossed is None:
                    continue
                arrived, is_3d = crossed
                h_step = PlannedHorizontal(
                    h_op, inverse, is_3d, h_datum, exit_d, height, arrived
                )
                yield from dfs(
                    exit_d,
                    False,
                    arrived,
                    False if is_3d else v_stated,
                    h_mask | bit,
                    v_mask,
                    (*acc, h_step),
                )

    yield from dfs(source.datum, True, source.height, True, 0, 0, ())


def _cross_height(
    height: Height, from_datum: Datum, to_datum: Datum, *, v_stated: bool
) -> tuple[Height, bool] | None:
    if not height.ellipsoidal:
        return height, False
    datum = height.datum
    if datum.equals(to_datum):
        return height, False
    if not datum.equals(from_datum) and datum.within(to_datum):
        return height, False
    if datum.within(from_datum) if v_stated else datum.same_as(from_datum):
        return Height(to_datum, True, 1.0, True, to_datum.name), True
    return None


def _height_arrives(height: Height, stated: bool, wanted: Height) -> bool:
    if not stated:
        return height.within(wanted)
    return height.ellipsoidal == wanted.ellipsoidal and height.datum.equals(
        wanted.datum
    )


def _plan_cost(
    plan: tuple[PlannedStep, ...],
    source: CrsParts,
    target: CrsParts,
    *,
    moves: bool,
) -> tuple[int, int, int]:
    optional = 0
    renamed = 0
    misplaced = 0
    cur_h = source.datum
    cur_z = source.height
    crossed_h = False
    last_h = max(
        (i for i, s in enumerate(plan) if isinstance(s, PlannedHorizontal)),
        default=-1,
    )
    for idx, step in enumerate(plan):
        if isinstance(step, PlannedVertical):
            renamed += int(not step.reads.datum.equals(cur_z.datum))
            if step.op.position is not None:
                renamed += int(not step.op.position.equals(cur_h))
            elif moves and (
                (idx < last_h and step.inverse) or (crossed_h and not step.inverse)
            ):
                misplaced += 1
            cur_z = step.writes
        else:
            optional += int(not step.op.required)
            entry_d = step.op.target_datum if step.inverse else step.op.source_datum
            renamed += int(not entry_d.equals(cur_h))
            if step.three_dimensional:
                renamed += int(not cur_z.datum.equals(cur_h))
            cur_h = step.to_datum
            cur_z = step.arrives
            crossed_h = True
    renamed += int(not cur_h.equals(target.datum))
    renamed += int(not cur_z.datum.equals(target.height.datum))
    return optional, renamed, misplaced


def _op_sequence(plan: tuple[PlannedStep, ...]) -> tuple[tuple[int, bool], ...]:
    return tuple((step.op.key, step.inverse) for step in plan)


def _described(plan: tuple[PlannedStep, ...]) -> str:
    return ", then ".join(
        f"{step.op.label}{' in reverse' if step.inverse else ''}" for step in plan
    )


def _after_count(plan: tuple[PlannedStep, ...]) -> int:
    seen_h = False
    count = 0
    for step in plan:
        if isinstance(step, PlannedHorizontal):
            seen_h = True
        elif seen_h:
            count += 1
    return count


# ---------------------------------------------------------------------------
# Canonical rad-frame pipeline emission internals
# ---------------------------------------------------------------------------


def _entry_to_rad(source: CrsParts) -> list[str]:
    if source.geocentric:
        conv = Transformer.from_crs(
            source.raw, source.geographic.to_3d(), always_xy=True, allow_ballpark=False
        )
        return _to_radians(_pipeline_opt.parse_steps(conv.definition) or [])
    if source.horizontal.crs == source.geographic:
        return [_TO_RAD]
    conv = Transformer.from_crs(
        source.horizontal.crs, source.geographic, always_xy=True, allow_ballpark=False
    )
    parsed = _pipeline_opt.parse_steps(conv.definition)
    if parsed is None:
        raise CRSError(
            f"cannot express conversion from {source.horizontal.name!r} as pipeline"
        )
    return _to_radians(parsed)


def _exit_from_rad(target: CrsParts) -> list[str]:
    if target.geocentric:
        conv = Transformer.from_crs(
            target.geographic.to_3d(), target.raw, always_xy=True, allow_ballpark=False
        )
        return _from_radians(_pipeline_opt.parse_steps(conv.definition) or [])
    if target.horizontal.crs == target.geographic:
        return [_TO_DEG]
    conv = Transformer.from_crs(
        target.geographic, target.horizontal.crs, always_xy=True, allow_ballpark=False
    )
    parsed = _pipeline_opt.parse_steps(conv.definition)
    if parsed is None:
        raise CRSError(
            f"cannot express conversion to {target.horizontal.name!r} as pipeline"
        )
    return _from_radians(parsed)


def _emit_vertical(step: PlannedVertical, cur_datum: Datum, cur_geog: CRS) -> list[str]:
    op = step.op
    forward = list(op.steps)
    backwards = [_pipeline_opt.invert_step(s) for s in reversed(forward)]
    core = backwards if step.inverse else forward

    # Case 1: Projected interpolation CRS (e.g. EPSG:10705) -> push xy, project,
    # run vertical core, project back to radians, pop xy (sound in both directions).
    if op.projected is not None:
        proj_crs = _projected_on(op.projected, cur_geog)
        conv = Transformer.from_crs(
            cur_geog, proj_crs, always_xy=True, allow_ballpark=False
        )
        to_proj = _from_radians(_pipeline_opt.parse_steps(conv.definition) or [])
        from_proj = [_pipeline_opt.invert_step(s) for s in reversed(to_proj)]
        body = (
            core
            if (not step.inverse or op.keeps_position)
            else _coupled_inverse(forward, backwards)
        )
        return [_PUSH_XY, *to_proj, *body, *from_proj, _POP_XY]

    # Case 2: Coupled vertical operation that moves (lon, lat) (e.g. EPSG:10675).
    if not op.keeps_position:
        body = _coupled_inverse(forward, backwards) if step.inverse else forward
        return [_PUSH_XY, *body, _POP_XY]

    # Case 3: Vertical-to-vertical grid on a non-Greenwich meridian.
    if op.between_heights and op.position is not None and cur_datum.meridian != 0.0:
        to_greenwich = f"inv proj=longlat ellps=WGS84 pm={cur_datum.meridian!r}"
        from_greenwich = f"proj=longlat ellps=WGS84 pm={cur_datum.meridian!r}"
        return [_PUSH_XY, to_greenwich, *core, from_greenwich, _POP_XY]

    # Case 4 (99% common case): Already in geographic radians on the right datum,
    # or position-free offset -- emit core directly with zero extra projections.
    return core


def _coupled_inverse(forward: list[str], backwards: list[str]) -> list[str]:
    """Predictor-corrector inverse for a vertical step that perturbs (lon, lat)."""
    return [
        _PUSH_XY,
        _PUSH_Z,
        *backwards,
        _POP_XY,
        *forward,
        _POP_Z,
        *backwards,
    ]


def _emit_horizontal(
    step: PlannedHorizontal,
    core_t: Transformer,
    cur_datum: Datum,
    cur_height: Height,
    cur_geog: CRS,
    next_needed: Height,
    target_geog: CRS,
    *,
    can_change_height: Callable[[Transformer], bool],
) -> tuple[list[str], Height, Datum, CRS]:
    op = step.op
    if step.three_dimensional and not can_change_height(core_t):
        raise ValueError(
            f"{step.crossing.described} must change datum with the position, "
            f"but {op.label} could not be applied in three dimensions"
        )
    raw = _pipeline_opt.parse_steps(core_t.to_proj4() or core_t.definition)
    if raw is None:
        raise CRSError(f"cannot flatten horizontal operation {op.label}")
    if step.inverse:
        raw = [_pipeline_opt.invert_step(s) for s in reversed(raw)]

    entry_crs = op.target_crs if step.inverse else op.source_crs
    exit_crs = op.source_crs if step.inverse else op.target_crs
    next_geog = (
        target_geog
        if step.to_datum.within(_datum.datums(target_geog)[0])
        else _longitude_latitude(exit_crs.geodetic_crs or exit_crs)
    )

    # Adapt rad -> entry_crs -> core -> exit_crs -> rad; peephole cancels deg<->rad!
    lead = _rad_to_crs_steps(cur_geog, entry_crs)
    trail = _crs_to_rad_steps(exit_crs, next_geog)
    h_steps = _pipeline_opt.optimize_steps([*lead, *raw, *trail])

    out: list[str] = []
    if step.three_dimensional:
        out.extend(height_steps(cur_height, metres_up(cur_height)))
        out.extend(h_steps)
        return out, step.arrives, step.to_datum, next_geog

    # 2D horizontal step (height carried): only protect z if any step touches z.
    if all(_pipeline_opt.preserves_z(s) for s in h_steps):
        out.extend(h_steps)
        return out, cur_height, step.to_datum, next_geog

    to_m_up = height_steps(cur_height, metres_up(cur_height))
    if to_m_up and next_needed.metres == 1.0 and next_needed.up:
        # Target/next height is already metres upwards: convert ONCE before push v_3!
        out.extend(to_m_up)
        cur_height = metres_up(cur_height)
        out.extend([_PUSH_Z, *h_steps, _POP_Z])
    else:
        out.extend([_PUSH_Z, *to_m_up, *h_steps, _POP_Z])
    return out, cur_height, step.to_datum, next_geog


def _next_needed_height(remaining: Sequence[PlannedStep], final: Height) -> Height:
    for step in remaining:
        if isinstance(step, PlannedVertical):
            return step.reads
    return final


def _rad_to_crs_steps(geog: CRS, target: CRS) -> list[str]:
    tgt = _datum.on_datum_of(target, geog) or target
    conv = Transformer.from_crs(geog, tgt, always_xy=True, allow_ballpark=False)
    return _from_radians(_pipeline_opt.parse_steps(conv.definition) or [])


def _crs_to_rad_steps(source: CRS, geog: CRS) -> list[str]:
    src = _datum.on_datum_of(source, geog) or source
    conv = Transformer.from_crs(src, geog, always_xy=True, allow_ballpark=False)
    return _to_radians(_pipeline_opt.parse_steps(conv.definition) or [])


def _to_radians(steps: Sequence[str]) -> list[str]:
    kept = [s for s in steps if "proj=noop" not in s.split()]
    if kept and kept[-1] == _TO_DEG:
        return kept[:-1]
    return [*kept, _TO_RAD]


def _from_radians(steps: Sequence[str]) -> list[str]:
    kept = [s for s in steps if "proj=noop" not in s.split()]
    if kept and kept[0] == _TO_RAD:
        return kept[1:]
    return [_TO_DEG, *kept]


# ---------------------------------------------------------------------------
# CRS / height inspection helpers
# ---------------------------------------------------------------------------


def _bound_request(crs: CRS) -> OperationRequest | None:
    operation = crs.coordinate_operation
    if operation is None:
        return None
    name = str(operation.name)
    text = name
    identifier = operation.to_json_dict().get("id")
    if isinstance(identifier, dict):
        authority, code = identifier.get("authority"), identifier.get("code")
        if authority is not None and code is not None:
            text = f"{base_authority(str(authority))}:{code}"
    return OperationRequest(
        text=text, auth_name=None, code=None, name=name, definition=operation
    )


def _longitude_latitude(base: CRS) -> CRS:
    node = base.to_2d().to_json_dict()
    node.pop("id", None)
    node["coordinate_system"] = _LON_LAT_CS
    return CRS.from_json_dict(node)


def _geographic_from_geocentric(crs: CRS) -> CRS | None:
    stated = crs.to_json_dict()
    node: dict[str, Any] = {
        "type": "GeographicCRS",
        "name": f"{_name(crs)} (geographic)",
        "coordinate_system": _LON_LAT_CS,
    }
    for key in ("datum", "datum_ensemble"):
        if key in stated:
            node[key] = stated[key]
    if "datum" not in node and "datum_ensemble" not in node:
        return None
    try:
        return CRS.from_json_dict(node)
    except CRSError:
        return None


def _projected_on(projected: CRS, geographic: CRS) -> CRS:
    node = projected.to_json_dict()
    base = node.get("base_crs")
    stated = geographic.to_json_dict()
    if isinstance(base, dict):
        for key in ("datum", "datum_ensemble"):
            base.pop(key, None)
            if key in stated:
                base[key] = stated[key]
        base.pop("id", None)
    node.pop("id", None)
    return CRS.from_json_dict(node)


def _vertical_height(crs: CRS) -> Height | None:
    found = _datum.datums(crs, vertical_ensembles=True)
    if len(found) != 1 or len(crs.axis_info) != 1:
        return None
    axis = crs.axis_info[0]
    return Height(
        found[0],
        ellipsoidal=False,
        metres=float(axis.unit_conversion_factor),
        up=axis.direction.lower() != "down",
        name=_name(crs),
    )


def _ellipsoidal_height(crs: CRS) -> Height | None:
    found = _datum.datums(crs)
    if len(found) != 1:
        return None
    axes = crs.axis_info
    metres, up = 1.0, True
    if len(axes) == 3:
        metres = float(axes[2].unit_conversion_factor)
        up = axes[2].direction.lower() != "down"
    return Height(found[0], ellipsoidal=True, metres=metres, up=up, name=_name(crs))


def _end_height(crs: CRS, other: CRS) -> Height | None:
    kind = crs.type_name
    if kind == _VERTICAL:
        return _vertical_height(crs)
    if kind in _GEOGRAPHIC:
        return _ellipsoidal_height(crs)
    if kind == _COMPOUND and other.type_name in _GEOGRAPHIC:
        components = crs.sub_crs_list
        if (
            len(components) == 2
            and components[0].type_name == "Geographic 2D CRS"
            and components[1].type_name == _VERTICAL
            and _datum.datums(components[0]) == _datum.datums(other)
        ):
            return _vertical_height(components[1])
    return None


def _interpolation_crss(definition: object) -> list[CRS]:
    found: list[CRS] = []
    for node in operation_nodes(definition):
        stated = node.get("interpolation_crs")
        if not isinstance(stated, dict):
            continue
        try:
            crs = CRS.from_json_dict(stated)
        except CRSError:
            continue
        if not any(_same_interpolation(crs, other) for other in found):
            found.append(crs)
    return found


def _same_interpolation(first: CRS, second: CRS) -> bool:
    if _PROJECTED in (first.type_name, second.type_name):
        return bool(first == second)
    return _datum.datums(first) == _datum.datums(second)


def _changes_height_alone(tokens: list[str]) -> bool:
    if _HEIGHT_STEPS.intersection(tokens):
        return True
    if "proj=geogoffset" in tokens:
        return all(
            float(t.partition("=")[2]) == 0.0
            for t in tokens
            if t.startswith(_HORIZONTAL_OFFSETS)
        )
    if "proj=axisswap" in tokens:
        return "order=1,2,-3" in tokens
    if "proj=unitconvert" in tokens:
        return not any(t.startswith(("xy_in=", "xy_out=")) for t in tokens)
    return False


def _name(crs: CRS) -> str:
    return str(crs.name).removesuffix(_VISUALIZATION_SUFFIX)
