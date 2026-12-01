"""Unit tests for the pure shim solver (all sizes in 0.1 mm)."""

from __future__ import annotations

import itertools

import pytest

from app.solver import FootSpec, ShimTypeSpec, solve


def shims(*specs):
    return tuple(
        ShimTypeSpec(i, f"S{i}", thickness, stock)
        for i, (thickness, stock) in enumerate(specs, start=1)
    )


def feet(*specs):
    """specs: (height, tightened, actual_stack, label) or (height,)."""
    result = []
    for i, spec in enumerate(specs, start=1):
        height = spec[0]
        tightened = spec[1] if len(spec) > 1 else False
        stack = tuple(spec[2]) if len(spec) > 2 else ()
        result.append(FootSpec(i, f"F{i}", height, tightened, stack))
    return result


def test_simple_two_feet():
    outcome = solve(feet((1000,), (1020,)), shims((20, 4), (40, 2)))
    plan = outcome.plan
    assert plan is not None
    # Lowest common target: 1020 (one 20 under the 1000 foot, nothing under
    # the 1020 foot) beats 1040 on piece count.
    assert plan.target_height_dmm == 1020
    assert plan.rework_count == 0
    assert plan.total_pieces == 1
    assert {f.foot_id: f.stack for f in plan.feet} == {1: (1,), 2: ()}


def test_all_feet_must_reach_same_height():
    outcome = solve(feet((1000,), (1010,)), shims((30, 10),))
    # 1000 -> {1000,1030,1060}; 1010 -> {1010,1040,1070}; no common target.
    assert outcome.plan is None
    assert "同一高度" in outcome.reason


def test_stock_limits_force_target_choice():
    # 10-dmm type has 3 pieces, 20-dmm has 1.  Target 110 needs two 10s,
    # target 120 would need two 20s and is therefore impossible.
    outcome = solve(feet((1000,), (1010,)), shims((10, 3), (20, 1)))
    plan = outcome.plan
    assert plan is not None
    assert plan.target_height_dmm == 1010
    assert plan.total_pieces == 1
    assert plan.usage[1] == 1


def test_no_solution_because_of_stock():
    # Feet 1000/1010/1020 can only meet at 1020; that needs 3 pieces of the
    # 10-dmm shim but only 2 exist.
    outcome = solve(feet((1000,), (1010,), (1020,)), shims((10, 2)))
    assert outcome.plan is None
    assert outcome.candidate_heights_dmm == (1020,)
    assert "总片数不足" in outcome.reason


def test_rework_takes_priority_over_piece_count():
    # A is tightened with a 30-dmm shim; B is loose.  Keeping A (no rework)
    # needs a 30 for B too, but only one 30 exists, so B must stack 10+20
    # (3 pieces total).  Reworking A would let both use 10+20 (4 pieces) with
    # one rework, which is worse because rework is the primary objective.
    outcome = solve(
        feet((1000, True, (3,)), (1000,)),
        shims((10, 2), (20, 2), (30, 1)),
    )
    plan = outcome.plan
    assert plan is not None
    assert plan.rework_count == 0
    assert plan.total_pieces == 3
    assert not plan.feet[0].rework
    assert plan.feet[0].stack == (3,)
    assert plan.feet[1].stack == (1, 2)


def test_rework_minimised_then_pieces_minimised():
    # Tightened foot can be kept at target 130 with one 30; the other foot
    # then needs 30 too (10+20, since the only 30 is in use): 3 pieces, 0 rework.
    outcome = solve(
        feet((1000, True, (3,)), (1000,)),
        shims((10, 5), (20, 5), (30, 1)),
    )
    plan = outcome.plan
    assert plan is not None
    assert (plan.rework_count, plan.total_pieces) == (0, 3)
    # Among zero-rework plans, the one with fewer total pieces wins.
    assert plan.usage == {1: 1, 2: 1, 3: 1}


def test_kept_tightened_feet_occupy_stock():
    # Two tightened feet already hold the only 30.  A loose foot can be added
    # at the same target with 10+20 without touching the kept stock.
    outcome = solve(
        feet((1000, True, (3,)), (1000, True, (3,)), (1000,)),
        shims((10, 1), (20, 1), (30, 2)),
    )
    plan = outcome.plan
    assert plan is not None
    assert plan.rework_count == 0
    assert plan.total_pieces == 4
    assert plan.kept_usage[3] == 2
    assert plan.new_usage[1] == 1 and plan.new_usage[2] == 1


def test_tightened_foot_with_wrong_stack_is_rework():
    # A is tightened on a 20-dmm shim (id 2).  The feet are 50 apart, so no
    # common target keeps A's 20: the only zero-piece route is target 1050,
    # where A gets 10+40 and its 20 is released and replaced -> rework.
    outcome = solve(
        feet((1000, True, (2,)), (1050,)),
        shims((10, 4), (20, 1), (40, 4)),
    )
    plan = outcome.plan
    assert plan is not None
    assert plan.target_height_dmm == 1050
    assert plan.rework_count == 1
    assert plan.feet[0].rework
    assert plan.feet[0].stack == (1, 3)
    # The released 20 is not counted against stock; only the new pieces are.
    assert plan.usage == {1: 1, 2: 0, 3: 1}
    assert plan.new_usage == {1: 1, 2: 0, 3: 1}
    assert plan.kept_usage == {1: 0, 2: 0, 3: 0}


def test_loose_foot_actual_stack_ignored():
    outcome = solve(feet((1000, False, (1,))), shims((30, 1)))
    plan = outcome.plan
    assert plan is not None
    assert plan.rework_count == 0
    assert plan.total_pieces == 0


def test_two_piece_stack_maximum():
    # 60 cannot be made from 10/25 with at most two pieces (25+25=50, 10+10=20)
    # -> no solution.
    outcome = solve(feet((1000,), (1060,)), shims((10, 10), (25, 10)))
    assert outcome.plan is None
    assert "两片" in outcome.reason


def test_candidate_targets_are_exhaustive_and_selection_optimal():
    # Brute-force cross-check on small random-ish instances: ensure the solver
    # never returns something a full enumeration would beat.
    shim_specs = shims((10, 2), (20, 2), (35, 2))
    foot_specs = feet((1000,), (1025,), (1045,))
    outcome = solve(foot_specs, shim_specs)
    assert outcome.plan is not None

    best = None
    for target in range(1000, 1101):
        options = []
        for foot in foot_specs:
            need = target - foot.unshimmed_height_dmm
            opts = []
            pieces = [0, 1]
            for k in range(0, 3):
                for combo in itertools.combinations_with_replacement(
                    shim_specs, k
                ):
                    if sum(s.thickness_dmm for s in combo) == need:
                        opts.append(combo)
            options.append(opts)
            pieces = pieces
        if any(not o for o in options):
            continue
        for combo in itertools.product(*options):
            usage = {}
            for stack in combo:
                for s in stack:
                    usage[s.id] = usage.get(s.id, 0) + 1
            if any(usage.get(s.id, 0) > s.total_pieces for s in shim_specs):
                continue
            total = sum(len(stack) for stack in combo)
            reworks = sum(
                1
                for foot, stack in zip(foot_specs, combo)
                if foot.tightened and tuple(sorted(s.id for s in stack)) != foot.actual_stack
            )
            key = (reworks, total)
            if best is None or key < best:
                best = key
    assert (outcome.plan.rework_count, outcome.plan.total_pieces) == best


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        solve((), shims((10, 1)))
    with pytest.raises(ValueError):
        solve(feet((1000,),), shims((0, 1)))
    with pytest.raises(ValueError):
        solve(feet((1000,),), shims((10, -1)))
    with pytest.raises(ValueError):
        solve(feet((-1,),), shims((10, 1)))
    with pytest.raises(ValueError):
        solve(feet((1000, True, (1, 1, 1)),), shims((10, 9)))
    with pytest.raises(ValueError):
        solve(feet((1000, True, (9,)),), shims((10, 9)))


def test_determinism():
    args = (feet((1000,), (1020,), (1050,)), shims((10, 4), (20, 4), (50, 2)))
    first = solve(*args).plan
    for _ in range(5):
        again = solve(*args).plan
        assert again == first
