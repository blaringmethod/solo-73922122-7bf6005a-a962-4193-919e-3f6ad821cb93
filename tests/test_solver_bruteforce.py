"""Randomised brute-force cross-check: the solver must match exhaustive search.

The reference enumerates every target height and every per-foot stack of up to
two pieces, applies stock caps and the kept/rework accounting, and picks the
lexicographic best (rework, pieces).  The solver must agree on the objective
values (ties in *which* optimal plan is chosen are allowed).
"""

from __future__ import annotations

import itertools
import random

from app.solver import FootSpec, ShimTypeSpec, solve


def brute_force(feet, shims):
    ids = [s.id for s in shims]
    values = [s.thickness_dmm for s in shims]
    # Candidate targets: every height reachable by every foot.
    candidates = set()
    for foot in feet:
        candidates.add(foot.unshimmed_height_dmm)
        for a in values:
            candidates.add(foot.unshimmed_height_dmm + a)
        for a, b in itertools.combinations_with_replacement(values, 2):
            candidates.add(foot.unshimmed_height_dmm + a + b)

    thickness = {s.id: s.thickness_dmm for s in shims}
    stock = {s.id: s.total_pieces for s in shims}
    best = None
    for target in candidates:
        per_foot_options = []
        for foot in feet:
            need = target - foot.unshimmed_height_dmm
            opts = [[]] if need == 0 else []
            for k in (1, 2):
                for combo in itertools.combinations_with_replacement(ids, k):
                    if sum(thickness[i] for i in combo) == need:
                        opts.append(list(combo))
            per_foot_options.append(opts)
        if any(not o for o in per_foot_options):
            continue
        for choice in itertools.product(*per_foot_options):
            usage = {i: 0 for i in ids}
            rework = 0
            for foot, stack in zip(feet, choice):
                for i in stack:
                    usage[i] += 1
                if foot.tightened and sorted(stack) != sorted(foot.actual_stack):
                    rework += 1
            if any(usage[i] > stock[i] for i in ids):
                continue
            # Kept pieces are included in usage above, so the stock check is
            # exactly the physical constraint.
            total = sum(len(stack) for stack in choice)
            key = (rework, total)
            if best is None or key < best:
                best = key
    return best


def test_random_instances_match_brute_force():
    rng = random.Random(20261201)
    for _ in range(250):
        type_count = rng.randint(1, 4)
        thicknesses = rng.sample(range(5, 80), type_count)
        stocks = [rng.randint(0, 6) for _ in thicknesses]
        shims = tuple(
            ShimTypeSpec(i, f"S{i}", t, s)
            for i, (t, s) in enumerate(zip(thicknesses, stocks), start=1)
        )
        foot_count = rng.randint(2, 6)
        feet = []
        for i in range(1, foot_count + 1):
            height = rng.randint(990, 1050)
            tightened = rng.random() < 0.4
            actual = []
            if tightened:
                actual = [rng.choice([s.id for s in shims]) for _ in range(rng.randint(0, 2))]
            feet.append(FootSpec(i, f"F{i}", height, tightened, tuple(sorted(actual))))

        expected = brute_force(feet, shims)
        outcome = solve(feet, shims)
        if expected is None:
            assert outcome.plan is None, (feet, shims, outcome.plan)
        else:
            assert outcome.plan is not None, (feet, shims, expected)
            got = (outcome.plan.rework_count, outcome.plan.total_pieces)
            assert got == expected, (feet, shims, got, expected)


def test_solution_always_satisfies_constraints():
    rng = random.Random(7)
    for _ in range(200):
        type_count = rng.randint(1, 4)
        shims = tuple(
            ShimTypeSpec(i, f"S{i}", rng.randint(5, 60), rng.randint(0, 5))
            for i in range(1, type_count + 1)
        )
        feet = tuple(
            FootSpec(i, f"F{i}", rng.randint(990, 1050))
            for i in range(1, rng.randint(2, 7))
        )
        outcome = solve(feet, shims)
        plan = outcome.plan
        if plan is None:
            continue
        thickness = {s.id: s.thickness_dmm for s in shims}
        stock = {s.id: s.total_pieces for s in shims}
        usage = {s.id: 0 for s in shims}
        heights = []
        for foot, line in zip(feet, plan.feet):
            assert len(line.stack) <= 2
            added = sum(thickness[i] for i in line.stack)
            heights.append(foot.unshimmed_height_dmm + added)
            for i in line.stack:
                usage[i] += 1
            assert line.rework is False  # no tightened feet in this test
        assert len(set(heights)) == 1
        assert usage == plan.usage
        for i, count in usage.items():
            assert count <= stock[i]
        assert plan.total_pieces == sum(usage.values())
