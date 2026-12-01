"""End-to-end cache behaviour through the HTTP API.

Covers the carpenter's re-sheet loop:

* a stock-infeasible sheet becomes feasible after restocking while only
  ``total_pieces`` changes (the prepared enumeration is reused);
* reducing stock back re-opens the infeasible sheet, still stored;
* changing an actual stack / tightening invalidates the cached preparation
  so the new sheet reflects the new reality;
* every POST stores a brand-new sheet even when nothing changed.
"""

from __future__ import annotations

import importlib
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    for name in ["app.db", "app.models", "app.solver", "app.main"]:
        sys.modules.pop(name, None)
    main = importlib.import_module("app.main")
    with TestClient(main.app) as c:
        yield c, main


def mk_shim(client, label, thickness, pieces):
    r = client.post(
        "/shim-types",
        json={"label": label, "thickness_dmm": thickness, "total_pieces": pieces},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_foot(client, label, height):
    r = client.post("/feet", json={"label": label, "unshimmed_height_dmm": height})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_restock_turns_infeasible_sheet_feasible_via_cached_prepare(client):
    c, main = client
    solver = main.solver
    s10 = mk_shim(c, "10mm", 10, 2)
    mk_foot(c, "A", 1000)
    mk_foot(c, "B", 1010)
    mk_foot(c, "C", 1020)

    prepare_calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        prepare_calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    solver.prepare = counting_prepare
    try:
        first = c.post("/sheets")
        assert first.status_code == 201
        sheet1 = first.json()
        assert sheet1["feasible"] is False
        assert "总片数不足" in sheet1["reason"]
        assert sheet1["candidate_heights_dmm"] == [1020]
        assert prepare_calls["n"] == 1

        # Carpenter tops the 10mm box up from 2 to 3 pieces.
        r = c.patch(f"/shim-types/{s10}", json={"total_pieces": 3})
        assert r.status_code == 200 and r.json()["total_pieces"] == 3

        sheet2 = c.post("/sheets").json()
        # Only stock changed: the prepared per-foot enumeration is reused.
        assert prepare_calls["n"] == 1
        assert sheet2["feasible"] is True
        assert sheet2["target_height_dmm"] == 1020
        assert sheet2["total_pieces"] == 3
        assert sheet2["usage"] == {"10mm": 3}
        # A fresh sheet row is always stored, feasible or not.
        assert sheet2["id"] != sheet1["id"]
        assert [s["id"] for s in c.get("/sheets").json()] == [
            sheet2["id"],
            sheet1["id"],
        ]
    finally:
        solver.prepare = real_prepare


def test_stock_reduction_reopens_infeasibility_without_reprepare(client):
    c, main = client
    solver = main.solver
    s10 = mk_shim(c, "10mm", 10, 3)
    mk_foot(c, "A", 1000)
    mk_foot(c, "B", 1010)
    mk_foot(c, "C", 1020)

    ok = c.post("/sheets").json()
    assert ok["feasible"] is True

    prepare_calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        prepare_calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    solver.prepare = counting_prepare
    try:
        r = c.patch(f"/shim-types/{s10}", json={"total_pieces": 1})
        assert r.status_code == 200
        bad = c.post("/sheets").json()
        assert prepare_calls["n"] == 0  # pure stock change, cached prepare
        assert bad["feasible"] is False
        assert "总片数不足" in bad["reason"]
        # The no-solution sheet still carries one line per live foot.
        assert len(bad["lines"]) == 3
        assert all(line["required_add_dmm"] is None for line in bad["lines"])
    finally:
        solver.prepare = real_prepare


def test_actual_stack_change_invalidates_cached_prepare(client):
    c, main = client
    solver = main.solver
    s10 = mk_shim(c, "10mm", 10, 8)
    s20 = mk_shim(c, "20mm", 20, 8)
    f1 = mk_foot(c, "A", 1000)
    mk_foot(c, "B", 990)
    mk_foot(c, "C", 1000)
    c.post(f"/feet/{f1}/tightening", json={"tightened": True, "actual_stack": [s10, s20]})

    sheet1 = c.post("/sheets").json()
    assert sheet1["feasible"] is True and sheet1["rework_count"] == 0

    prepare_calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        prepare_calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    solver.prepare = counting_prepare
    try:
        # Same inputs again: cache hit, still a brand-new stored sheet.
        again = c.post("/sheets").json()
        assert prepare_calls["n"] == 0
        assert again["id"] != sheet1["id"]
        assert again["target_height_dmm"] == sheet1["target_height_dmm"]

        # The actual installed stack changes -> fingerprint changes.
        r = c.post(
            f"/feet/{f1}/tightening",
            json={"tightened": True, "actual_stack": [s20, s20]},
        )
        assert r.status_code == 200
        sheet3 = c.post("/sheets").json()
        assert prepare_calls["n"] == 1
        assert sheet3["feasible"] is True
        line_a = next(line for line in sheet3["lines"] if line["foot_label"] == "A")
        # The sheet reflects the new actual stack on the line snapshot.
        assert line_a["actual_stack"] == [s20, s20]
    finally:
        solver.prepare = real_prepare


def test_height_and_thickness_changes_force_reprepare(client):
    c, main = client
    solver = main.solver
    s10 = mk_shim(c, "10mm", 10, 4)
    f1 = mk_foot(c, "A", 1000)
    mk_foot(c, "B", 1010)
    c.post("/sheets")

    prepare_calls = {"n": 0}
    real_prepare = solver.prepare

    def counting_prepare(foot_specs, shim_specs):
        prepare_calls["n"] += 1
        return real_prepare(foot_specs, shim_specs)

    solver.prepare = counting_prepare
    try:
        c.post(f"/feet/{f1}/height-correction", json={"unshimmed_height_dmm": 1005})
        c.post("/sheets")
        assert prepare_calls["n"] == 1  # height change evicts cache

        c.patch(f"/shim-types/{s10}", json={"thickness_dmm": 11})
        c.post("/sheets")
        assert prepare_calls["n"] == 2  # thickness change evicts cache

        c.patch(f"/shim-types/{s10}", json={"total_pieces": 9})
        c.post("/sheets")
        assert prepare_calls["n"] == 2  # stock-only change keeps the entry
    finally:
        solver.prepare = real_prepare


def test_kept_installed_pieces_still_reserve_stock_after_restock(client):
    c, _ = client
    # A is tightened on the only 30-piece (it stays reserved); B sits 10 dmm
    # lower.  With both 10/20 boxes empty every common target is stock-blocked,
    # including the rework routes that would need a fresh 10 or 20.
    s30 = mk_shim(c, "30mm", 30, 1)
    s10 = mk_shim(c, "10mm", 10, 0)
    s20 = mk_shim(c, "20mm", 20, 0)
    f1 = mk_foot(c, "A", 1000)
    mk_foot(c, "B", 990)
    c.post(f"/feet/{f1}/tightening", json={"actual_stack": [s30]})

    bad = c.post("/sheets").json()
    assert bad["feasible"] is False
    assert "总片数不足" in bad["reason"]
    a_line = next(line for line in bad["lines"] if line["foot_label"] == "A")
    assert a_line["tightened"] is True and a_line["actual_stack"] == [s30]

    # A single extra 10 unlocks the target-1000 plan; the sheet becomes
    # feasible purely from a stock-only PATCH (prepared problem reused).
    c.patch(f"/shim-types/{s10}", json={"total_pieces": 1})
    good = c.post("/sheets").json()
    assert good["feasible"] is True
    assert good["target_height_dmm"] == 1000
    # The physical 30 is still installed on A and remains on the foot record;
    # in this plan A is rework so its piece is released, not double-counted.
    assert c.get("/feet").json()[0]["actual_stack"] == [s30]
    assert good["lines"][0]["actual_stack"] == [s30]
    assert good["new_usage"]["10mm"] == 1

    # Dropping the 10 back to zero reopens the stock-infeasible sheet, again
    # without any foot/catalogue change.
    c.patch(f"/shim-types/{s10}", json={"total_pieces": 0})
    again_bad = c.post("/sheets").json()
    assert again_bad["feasible"] is False
    assert "总片数不足" in again_bad["reason"]


def test_kept_zero_rework_pieces_reserve_stock_across_restock(client):
    c, _ = client
    # A is tightened on the only 30 and must be kept (zero rework).  B then
    # needs 30 dmm at the same target but cannot take the kept 30, so it needs
    # a 10 and a 20 from free stock.
    s30 = mk_shim(c, "30mm", 30, 1)
    s10 = mk_shim(c, "10mm", 10, 0)
    s20 = mk_shim(c, "20mm", 20, 0)
    f1 = mk_foot(c, "A", 1000)
    mk_foot(c, "B", 1000)
    c.post(f"/feet/{f1}/tightening", json={"actual_stack": [s30]})

    first = c.post("/sheets").json()
    # With no free 10/20, the zero-rework plan (B needs 10+20) is impossible;
    # the solver falls back to a 1-rework plan that needs no new pieces.
    assert first["feasible"] is True
    assert first["rework_count"] == 1
    assert first["kept_usage"] == {"30mm": 0, "10mm": 0, "20mm": 0}

    c.patch(f"/shim-types/{s10}", json={"total_pieces": 1})
    c.patch(f"/shim-types/{s20}", json={"total_pieces": 1})
    good = c.post("/sheets").json()
    # Restocking unlocks the strictly better zero-rework arrangement: A keeps
    # its installed 30 (which keeps reserving that piece) and B takes 10+20.
    assert good["feasible"] is True
    assert good["rework_count"] == 0
    assert good["target_height_dmm"] == 1030
    assert good["kept_usage"] == {"30mm": 1, "10mm": 0, "20mm": 0}
    assert good["new_usage"] == {"30mm": 0, "10mm": 1, "20mm": 1}
    a_line = next(line for line in good["lines"] if line["foot_label"] == "A")
    b_line = next(line for line in good["lines"] if line["foot_label"] == "B")
    assert a_line["stack"] == [s30] and a_line["rework"] is False
    assert b_line["stack"] == [s10, s20]
    # A's physical stack is never modified by issuing sheets.
    assert c.get("/feet").json()[0]["actual_stack"] == [s30]
