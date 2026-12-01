"""Tests for the two-phase solver and its one-entry process cache.

These cover the carpenter's loop: open a sheet, find the stock is short,
top up a box of shims (only ``total_pieces`` changes) and re-open.  The
prepared enumeration must be reused, while any change to feet, thicknesses
or the catalogue must evict the single cached entry.
"""

from __future__ import annotations

import pytest

import app.solver as solver
from app.solver import (
    FootSpec,
    PreparedProblem,
    ShimTypeSpec,
    _problem_cache,
    prepare,
    select,
    solve,
    solve_cached,
)


def shims(specs):
    return tuple(
        ShimTypeSpec(i, f"S{i}", thickness, stock)
        for i, (thickness, stock) in enumerate(specs, start=1)
    )


def feet(specs):
    result = []
    for i, spec in enumerate(specs, start=1):
        height = spec[0]
        tightened = spec[1] if len(spec) > 1 else False
        stack = tuple(spec[2]) if len(spec) > 2 else ()
        result.append(FootSpec(i, f"F{i}", height, tightened, stack))
    return tuple(result)


def setup_function(_):
    _problem_cache.clear()


def test_prepare_and_select_split_matches_solve():
    f = feet(((1000,), (1010,), (1020,)))
    s = shims(((10, 2),))
    direct = solve(f, s)
    via_split = select(prepare(f, s))
    assert via_split == direct
    # Stock 2 cannot cover target 1020 (needs three 10s).
    assert direct.plan is None
    assert direct.candidate_heights_dmm == (1020,)
    assert "总片数不足" in direct.reason


def test_stock_only_change_reuses_prepared_problem(monkeypatch):
    f = feet(((1000,), (1010,), (1020,)))
    short = shims(((10, 2),))

    calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    monkeypatch.setattr(solver, "prepare", counting_prepare)

    first = solve_cached(f, short)
    assert first.plan is None  # two 10s are not enough
    assert calls["n"] == 1

    # The carpenter tops the box up to three pieces: nothing but stock moves.
    topped = shims(((10, 3),))
    second = solve_cached(f, topped)
    assert calls["n"] == 1  # prepared enumeration reused, no re-enumeration
    assert second.plan is not None
    assert second.plan.target_height_dmm == 1020
    assert second.plan.total_pieces == 3
    assert second.plan.usage == {1: 3}


def test_cache_holds_at_most_one_problem(monkeypatch):
    f1 = feet(((1000,), (1010,)))
    f2 = feet(((1000,), (1020,)))
    s = shims(((10, 4),))

    calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    monkeypatch.setattr(solver, "prepare", counting_prepare)

    solve_cached(f1, s)
    solve_cached(f1, s)
    assert calls["n"] == 1  # repeat hit

    solve_cached(f2, s)  # different feet -> evicts the only entry
    assert calls["n"] == 2
    solve_cached(f2, s)
    assert calls["n"] == 2  # new sole entry now hits
    solve_cached(f1, s)  # old entry was evicted, must re-prepare
    assert calls["n"] == 3


def test_foot_state_change_invalidates_cache(monkeypatch):
    f = feet(((1000, True, (1,)), (1000,)))
    s = shims(((10, 4),))

    calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    monkeypatch.setattr(solver, "prepare", counting_prepare)

    solve_cached(f, s)
    assert calls["n"] == 1

    # Height correction -> new reality -> fresh prepare.
    moved = tuple(
        FootSpec(x.id, x.label, 1005, x.tightened, x.actual_stack)
        if x.id == 1
        else x
        for x in f
    )
    solve_cached(moved, s)
    assert calls["n"] == 2

    # Tightening/actual-stack change -> fresh prepare as well.
    loosened = tuple(
        FootSpec(x.id, x.label, x.unshimmed_height_dmm, False, ())
        if x.id == 1
        else x
        for x in moved
    )
    solve_cached(loosened, s)
    assert calls["n"] == 3


def test_thickness_change_invalidates_but_stock_change_does_not(monkeypatch):
    f = feet(((1000,), (1010,)))
    s = shims(((10, 4),))

    calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    monkeypatch.setattr(solver, "prepare", counting_prepare)

    solve_cached(f, s)
    # Stock-only edit: same thickness, different total_pieces -> cache hit.
    solve_cached(f, shims(((10, 9),)))
    assert calls["n"] == 1
    # Thickness edit -> enumeration changes -> cache miss.
    solve_cached(f, shims(((12, 9),)))
    assert calls["n"] == 2


def test_cached_and_uncached_solve_agree_on_random_stock_swings():
    import random

    rng = random.Random(20261201)
    for _ in range(40):
        type_count = rng.randint(1, 4)
        thicknesses = rng.sample(range(5, 80), type_count)
        base_stock = [rng.randint(0, 4) for _ in thicknesses]
        catalogue = tuple(
            ShimTypeSpec(i, f"S{i}", t, stock)
            for i, (t, stock) in enumerate(zip(thicknesses, base_stock), start=1)
        )
        f = tuple(
            FootSpec(i, f"F{i}", rng.randint(990, 1050))
            for i in range(1, rng.randint(2, 7))
        )

        baseline = solve(f, catalogue)
        cached = solve_cached(f, catalogue)
        assert _outcome_key(cached) == _outcome_key(baseline)

        # Swing the stock up and down without touching anything else.
        for stock in (
            [0] * type_count,
            [12] * type_count,
            [rng.randint(0, 10) for _ in thicknesses],
        ):
            swung = tuple(
                ShimTypeSpec(s.id, s.label, s.thickness_dmm, n)
                for s, n in zip(catalogue, stock)
            )
            expected = solve(f, swung)
            got = solve_cached(f, swung)
            assert _outcome_key(got) == _outcome_key(expected)


def _outcome_key(outcome):
    if outcome.plan is None:
        return (None, outcome.candidate_heights_dmm, outcome.reason)
    plan = outcome.plan
    return (
        plan.target_height_dmm,
        plan.rework_count,
        plan.total_pieces,
        tuple(sorted((fp.foot_id, fp.stack, fp.rework) for fp in plan.feet)),
        tuple(sorted(plan.usage.items())),
        tuple(sorted(plan.kept_usage.items())),
        tuple(sorted(plan.new_usage.items())),
    )


def test_prepared_problem_is_stock_independent():
    f = feet(((1000,), (1010,)))
    problem = prepare(f, shims(((10, 1),)))
    assert isinstance(problem, PreparedProblem)
    # The same prepared problem is re-selected against different stock levels;
    # only the stock vector handed to select changes.
    tight = select(problem, (1,))
    relaxed = select(problem, (5,))
    assert tight.plan is not None and relaxed.plan is not None
    assert relaxed.plan.usage == tight.plan.usage


def test_select_rejects_mismatched_stock_vector():
    problem = prepare(feet(((1000,), (1010,))), shims(((10, 1), (20, 1))))
    with pytest.raises(ValueError):
        select(problem, (1,))  # two shim types but only one stock value


def test_cache_clear_forces_reprepare(monkeypatch):
    f = feet(((1000,), (1010,)))
    s = shims(((10, 4),))

    calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    monkeypatch.setattr(solver, "prepare", counting_prepare)

    solve_cached(f, s)
    solve_cached(f, s)
    assert calls["n"] == 1
    _problem_cache.clear()
    solve_cached(f, s)
    assert calls["n"] == 2
