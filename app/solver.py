"""Shim allocation solver for levelling the feet of an exhibition stand.

Everything in this module works in *deci-millimetres* (0.1 mm): all heights
and shim thicknesses are non-negative integers.

Rules encoded here
------------------
* Every foot receives a stack of at most two shims.
* After shimming, every foot must have exactly the same height ("the target").
* The number of pieces used of a shim type may not exceed its stock.
* A tightened foot whose suggested stack equals its recorded stack is *kept*:
  its installed pieces continue to occupy stock and it is not rework.
* A tightened foot whose suggested stack differs from its recorded stack is a
  rework item; its recorded pieces are released and the new stack is drawn
  from stock.
* A loose foot is never rework and its recorded stack (normally empty) is
  ignored.
* Objectives are lexicographic: first minimise the number of reworked feet,
  then minimise the total number of pieces used.

The solver enumerates every possible common target height (at most
1 + T + T*(T+1)/2 values per foot, T <= 4, so the intersection is tiny) and
runs a small dynamic program over per-type stock usage for each target.

Two-phase solving with a one-entry process cache
------------------------------------------------
The work splits cleanly into:

* **prepare** — everything that depends on foot state (heights, tightening,
  actual stacks) and on the shim *catalogue* (ids, labels, thicknesses) but
  **not** on ``total_pieces``: input validation, candidate common heights and
  the per-foot/per-target stack options.
* **select** — the stock-constrained dynamic program, which only reads the
  per-type ``total_pieces``.

When the carpenter tops up a box of shims and re-opens a sheet, nothing but
the stock numbers changed, so the prepared problem is reused and only the
DP runs again.  This also covers a previously stock-infeasible sheet: the
same prepared problem is re-selected against the new stock.

``_problem_cache`` holds at most one prepared problem (plus the fingerprint
it was built for).  Any change to a foot, to a thickness, or to the catalogue
changes the fingerprint, evicts the old entry and forces a fresh prepare, so
every sheet always reflects the current on-site reality.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Iterable

MAX_PIECES_PER_FOOT = 2


@dataclass(frozen=True)
class ShimTypeSpec:
    """A shim type available on site."""

    id: int
    label: str
    thickness_dmm: int
    total_pieces: int


@dataclass(frozen=True)
class FootSpec:
    """A foot and its latest recorded state."""

    id: int
    label: str
    unshimmed_height_dmm: int
    tightened: bool = False
    # Shim *type ids*, once per physically installed piece, sorted ascending.
    actual_stack: tuple[int, ...] = ()


@dataclass(frozen=True)
class FootPlan:
    foot_id: int
    label: str
    required_add_dmm: int
    stack: tuple[int, ...]  # shim type ids, once per piece
    rework: bool


@dataclass(frozen=True)
class Plan:
    target_height_dmm: int
    feet: tuple[FootPlan, ...]
    rework_count: int
    total_pieces: int
    usage: dict[int, int] = field(default_factory=dict)
    kept_usage: dict[int, int] = field(default_factory=dict)
    new_usage: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class SolveOutcome:
    plan: Plan | None
    candidate_heights_dmm: tuple[int, ...]
    reason: str | None


@dataclass(frozen=True)
class PreparedProblem:
    """Stock-independent intermediate result of the prepare phase.

    ``options_by_target`` maps every candidate common height to the list of
    stack options (index tuples into ``shims``) available for each foot at
    that height.  The select phase never re-enumerates stacks; it only runs
    the usage DP against the stock handed to it.

    ``shims`` here describes the catalogue only (ids, labels, thicknesses);
    ``total_pieces`` is deliberately ignored by the cache because the same
    prepared problem must serve every stock level.  The live stock is passed
    separately to :func:`select`.
    """

    feet: tuple[FootSpec, ...]
    shims: tuple[ShimTypeSpec, ...]
    shim_index: dict[int, int]
    candidate_heights: tuple[int, ...]
    # target -> tuple of per-foot option lists; each option is a tuple of
    # shim indices in 0..len(shims)-1, length 0..2, non-decreasing.
    options_by_target: dict[int, tuple[tuple[tuple[int, ...], ...], ...]]


def _possible_adds(shims: tuple[ShimTypeSpec, ...]) -> set[int]:
    adds: set[int] = {0}
    for shim in shims:
        adds.add(shim.thickness_dmm)
    for i in range(len(shims)):
        for j in range(i, len(shims)):
            adds.add(shims[i].thickness_dmm + shims[j].thickness_dmm)
    return adds


def _stack_options(
    required: int, shims: tuple[ShimTypeSpec, ...]
) -> list[tuple[int, ...]]:
    """All index tuples (length <= 2, non-decreasing) summing to ``required``.

    Deterministic order: empty option, single shims, then pairs; within each
    group the shim order is the caller's order.
    """
    options: list[tuple[int, ...]] = []
    if required == 0:
        options.append(())
    for i, shim in enumerate(shims):
        if shim.thickness_dmm == required:
            options.append((i,))
    for i in range(len(shims)):
        for j in range(i, len(shims)):
            if shims[i].thickness_dmm + shims[j].thickness_dmm == required:
                options.append((i, j))
    return options


def _option_ids(option: tuple[int, ...], shims: tuple[ShimTypeSpec, ...]) -> tuple[int, ...]:
    return tuple(sorted(shims[idx].id for idx in option))


def _actual_indices(
    foot: FootSpec, shim_index: dict[int, int]
) -> tuple[int, ...] | None:
    try:
        return tuple(sorted(shim_index[type_id] for type_id in foot.actual_stack))
    except KeyError:
        return None


def _validate(
    feet: tuple[FootSpec, ...], shims: tuple[ShimTypeSpec, ...]
) -> dict[int, int]:
    """Structural validation shared by every entry point.

    Raises ``ValueError`` for structurally invalid input and returns the
    shim-id -> positional-index map on success.
    """
    if not feet:
        raise ValueError("至少需要一个板脚")
    shim_index: dict[int, int] = {}
    for idx, shim in enumerate(shims):
        if shim.thickness_dmm <= 0:
            raise ValueError("垫片厚度必须为正数")
        if shim.total_pieces < 0:
            raise ValueError("垫片总片数不能为负数")
        if shim.id in shim_index:
            raise ValueError("垫片型号 id 重复")
        shim_index[shim.id] = idx
    for foot in feet:
        if foot.unshimmed_height_dmm < 0:
            raise ValueError("未垫高度不能为负数")
        if len(foot.actual_stack) > MAX_PIECES_PER_FOOT:
            raise ValueError("每脚实际叠法最多两片")
        if _actual_indices(foot, shim_index) is None:
            raise ValueError("实际叠法引用了不存在的垫片型号")
    return shim_index


def _fingerprint(
    feet: tuple[FootSpec, ...], shims: tuple[ShimTypeSpec, ...]
) -> tuple:
    """Identity of a prepared problem.

    Deliberately excludes ``total_pieces``: a stock-only change must hit the
    cache.  Every field that influences stack enumeration or the kept/rework
    comparison (heights, tightening, actual stacks, shim ids, labels and
    thicknesses) is included, so any on-site change evicts the entry.
    """
    return (
        tuple(
            (
                f.id,
                f.label,
                f.unshimmed_height_dmm,
                f.tightened,
                tuple(sorted(f.actual_stack)),
            )
            for f in feet
        ),
        tuple(
            (s.id, s.label, s.thickness_dmm)
            for s in shims
        ),
    )


def prepare(
    foot_specs: Iterable[FootSpec], shim_specs: Iterable[ShimTypeSpec]
) -> PreparedProblem:
    """Stock-independent half of the solve.

    Validates the input, normalises stack order, enumerates the common
    candidate heights and precomputes every per-foot stack option for each
    candidate.  Raises ``ValueError`` for structurally invalid input.
    """
    feet = tuple(foot_specs)
    shims = tuple(shim_specs)
    shim_index = _validate(feet, shims)

    # Normalise stack order once so comparisons are order-insensitive.
    normalised_feet = tuple(
        FootSpec(
            id=f.id,
            label=f.label,
            unshimmed_height_dmm=f.unshimmed_height_dmm,
            tightened=f.tightened,
            actual_stack=tuple(sorted(f.actual_stack)),
        )
        for f in feet
    )

    # Every foot must reach the target, so a candidate target is valid only if
    # (target - unshimmed height) is a sum of at most two shims for every foot.
    adds = _possible_adds(shims)
    candidate_sets = [
        {f.unshimmed_height_dmm + a for a in adds} for f in normalised_feet
    ]
    candidate_heights = tuple(sorted(set.intersection(*candidate_sets)))

    options_by_target: dict[int, tuple[tuple[tuple[int, ...], ...], ...]] = {}
    for target in candidate_heights:
        per_foot: list[tuple[tuple[int, ...], ...]] = []
        for foot in normalised_feet:
            opts = tuple(
                _stack_options(target - foot.unshimmed_height_dmm, shims)
            )
            # Candidates were built from these sums, so an empty option list
            # cannot happen; keep the guard defensive anyway.
            if not opts:
                break
            per_foot.append(opts)
        else:
            options_by_target[target] = tuple(per_foot)

    return PreparedProblem(
        feet=normalised_feet,
        shims=shims,
        shim_index=shim_index,
        candidate_heights=candidate_heights,
        options_by_target=options_by_target,
    )


def select(
    problem: PreparedProblem,
    stock: Iterable[int] | None = None,
) -> SolveOutcome:
    """Stock-dependent half: run the usage DP over a prepared problem.

    ``stock`` gives the current ``total_pieces`` per shim in the same order
    as ``problem.shims``.  When omitted, the stock carried by the prepared
    problem's own specs is used (handy for one-shot, non-cached solving).
    """
    feet = problem.feet
    shims = problem.shims
    candidate_heights = problem.candidate_heights

    if stock is None:
        stock_values = tuple(s.total_pieces for s in shims)
    else:
        stock_values = tuple(stock)
    if len(stock_values) != len(shims):
        raise ValueError("库存向量与垫片型号数量不一致")

    if not candidate_heights:
        return SolveOutcome(
            None, (), "无法用每脚至多两片垫片让所有板脚达到同一高度"
        )

    # Stock caps: a type is never used more than its stock, nor more than
    # 2 pieces per foot.  Capping keeps the DP state space tiny.
    caps = tuple(
        min(total, MAX_PIECES_PER_FOOT * len(feet))
        for total in stock_values
    )
    zero_state = tuple(0 for _ in shims)

    best_key: tuple | None = None
    best_plan: Plan | None = None

    for target in candidate_heights:
        options_per_foot = problem.options_by_target.get(target)
        if options_per_foot is None:  # defensive: see prepare()
            continue

        # usage vector -> (rework cost, chosen index-tuples per foot)
        states: dict[tuple[int, ...], tuple[int, list[tuple[int, ...]]]] = {
            zero_state: (0, [])
        }
        for foot, options in zip(feet, options_per_foot):
            next_states: dict[
                tuple[int, ...], tuple[int, list[tuple[int, ...]]]
            ] = {}
            for usage, (cost, path) in states.items():
                for option in options:
                    counts = list(usage)
                    valid = True
                    for idx in option:
                        counts[idx] += 1
                        if counts[idx] > caps[idx]:
                            valid = False
                            break
                    if not valid:
                        continue
                    option_ids = _option_ids(option, shims)
                    rework_cost = (
                        1
                        if foot.tightened and option_ids != tuple(foot.actual_stack)
                        else 0
                    )
                    new_cost = cost + rework_cost
                    key = tuple(counts)
                    previous = next_states.get(key)
                    if previous is None or new_cost < previous[0]:
                        next_states[key] = (new_cost, path + [option])
            states = next_states
            if not states:
                break

        if not states:
            continue

        state_key, (rework_count, path) = min(
            states.items(), key=lambda item: (item[1][0], sum(item[0]), item[0])
        )
        total_pieces = sum(state_key)
        global_key = (rework_count, total_pieces, target, state_key)
        if best_key is not None and global_key >= best_key:
            continue

        usage = {shims[idx].id: state_key[idx] for idx in range(len(shims))}
        kept_usage = {shims[idx].id: 0 for idx in range(len(shims))}
        new_usage = {shims[idx].id: 0 for idx in range(len(shims))}
        foot_plans: list[FootPlan] = []
        for foot, option in zip(feet, path):
            option_ids = _option_ids(option, shims)
            rework = foot.tightened and option_ids != tuple(foot.actual_stack)
            bucket = kept_usage if (foot.tightened and not rework) else new_usage
            for idx in option:
                bucket[shims[idx].id] += 1
            foot_plans.append(
                FootPlan(
                    foot_id=foot.id,
                    label=foot.label,
                    required_add_dmm=target - foot.unshimmed_height_dmm,
                    stack=option_ids,
                    rework=rework,
                )
            )

        best_key = global_key
        best_plan = Plan(
            target_height_dmm=target,
            feet=tuple(foot_plans),
            rework_count=rework_count,
            total_pieces=total_pieces,
            usage=usage,
            kept_usage=kept_usage,
            new_usage=new_usage,
        )

    if best_plan is None:
        return SolveOutcome(
            None,
            candidate_heights,
            "可行目标高度存在，但各型号垫片的总片数不足，无法完成配垫",
        )
    return SolveOutcome(best_plan, candidate_heights, None)


# --------------------------------------------------------------------- cache
#
# At most one prepared problem lives in the process.  A stock-only change
# (PATCH /shim-types/{id} on total_pieces, i.e. the carpenter adding a box)
# keeps the same fingerprint and reuses the prepared enumeration; any other
# change produces a new fingerprint and replaces the single cached entry.


@dataclass
class _CacheEntry:
    fingerprint: tuple
    problem: PreparedProblem


class _ProblemCache:
    """Process-wide, single-entry, thread-safe prepared-problem cache."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entry: _CacheEntry | None = None

    def get_or_prepare(
        self,
        feet: tuple[FootSpec, ...],
        shims: tuple[ShimTypeSpec, ...],
    ) -> PreparedProblem:
        key = _fingerprint(feet, shims)
        with self._lock:
            entry = self._entry
            if entry is not None and entry.fingerprint == key:
                return entry.problem
        # Prepare outside the lock: it is pure CPU work and must not serialise
        # concurrent sheet requests that miss the cache.
        problem = prepare(feet, shims)
        with self._lock:
            # Always overwrite: the cache keeps at most the latest problem.
            self._entry = _CacheEntry(fingerprint=key, problem=problem)
            return problem

    def clear(self) -> None:
        with self._lock:
            self._entry = None


_problem_cache = _ProblemCache()


def solve_cached(
    foot_specs: Iterable[FootSpec], shim_specs: Iterable[ShimTypeSpec]
) -> SolveOutcome:
    """Solve using the one-entry process cache.

    Behaviour is identical to :func:`solve`; only the prepare work is skipped
    when nothing but shim stock changed since the previous call.
    """
    feet = tuple(foot_specs)
    shims = tuple(shim_specs)
    # Validation runs first (raises ValueError) and double-checks the stock
    # fields, which are intentionally absent from the cache fingerprint.
    _validate(feet, shims)
    problem = _problem_cache.get_or_prepare(feet, shims)
    # The cached preparation is stock-independent; feed it the live stock.
    return select(problem, tuple(s.total_pieces for s in shims))


def solve(
    foot_specs: Iterable[FootSpec], shim_specs: Iterable[ShimTypeSpec]
) -> SolveOutcome:
    """Compute the best shim sheet without touching the process cache.

    Returns ``SolveOutcome(plan=None, ...)`` when no valid arrangement exists;
    the reason is meant for humans and the actual records are never touched.
    Raises ``ValueError`` for structurally invalid input.
    """
    shims = tuple(shim_specs)
    problem = prepare(foot_specs, shims)
    return select(problem, tuple(s.total_pieces for s in shims))
