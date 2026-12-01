"""API integration tests.  Each test gets its own throw-away SQLite file."""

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
        yield c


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


def test_health_and_docs(client):
    assert client.get("/health").json() == {"status": "ok"}
    docs = client.get("/docs")
    assert docs.status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/sheets" in schema["paths"]
    assert "配垫单" in str(schema)


def test_shim_type_limit_and_duplicate(client):
    for i in range(4):
        mk_shim(client, f"S{i}", 10 + i, 4)
    r = client.post(
        "/shim-types", json={"label": "S9", "thickness_dmm": 20, "total_pieces": 1}
    )
    assert r.status_code == 409
    r = client.post(
        "/shim-types", json={"label": "S0", "thickness_dmm": 20, "total_pieces": 1}
    )
    assert r.status_code == 409
    r = client.post(
        "/shim-types", json={"label": "X", "thickness_dmm": 0, "total_pieces": 1}
    )
    assert r.status_code == 422
    r = client.post(
        "/shim-types", json={"label": "X", "thickness_dmm": 10, "total_pieces": -1}
    )
    assert r.status_code == 422


def test_duplicate_thickness_rejected(client):
    mk_shim(client, "10mm", 10, 4)
    r = client.post(
        "/shim-types", json={"label": "also10", "thickness_dmm": 10, "total_pieces": 2}
    )
    assert r.status_code == 409
    assert "厚度" in r.json()["detail"]


def test_foot_limit(client):
    for i in range(6):
        mk_foot(client, f"F{i}", 1000)
    r = client.post("/feet", json={"label": "F7", "unshimmed_height_dmm": 1000})
    assert r.status_code == 409
    r = client.post("/feet", json={"label": "F0", "unshimmed_height_dmm": 1000})
    assert r.status_code == 409


def test_full_rework_flow_after_height_correction(client):
    """The scenario to reproduce manually from /docs.

    * three feet; A is tightened on 10+20 (i.e. 30 dmm)
    * first sheet: keep A, lift B and C to A's height (0 rework)
    * A's unshimmed height was recorded 10 dmm too low; correct it
    * second sheet: no common target keeps A's stack, so A is rework while
      the actual installed stack stays on record.
    """
    s10 = mk_shim(client, "10mm", 10, 8)
    s20 = mk_shim(client, "20mm", 20, 8)

    f1 = mk_foot(client, "A", 1000)
    mk_foot(client, "B", 990)
    mk_foot(client, "C", 1000)

    # A is tightened with one 10-dmm and one 20-dmm shim.
    r = client.post(
        f"/feet/{f1}/tightening", json={"tightened": True, "actual_stack": [s10, s20]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["actual_stack"] == [s10, s20]

    sheet1 = client.post("/sheets").json()
    assert sheet1["feasible"] is True
    # Keeping A's 30 forces target 1030; B gets 20+20 and C gets 10+20.
    assert sheet1["target_height_dmm"] == 1030
    assert sheet1["rework_count"] == 0
    assert sheet1["total_pieces"] == 6  # A keeps 2, B adds 2, C adds 2
    line_a = next(line for line in sheet1["lines"] if line["foot_label"] == "A")
    assert line_a["stack"] == [s10, s20]
    assert line_a["rework"] is False
    assert sheet1["kept_usage"] == {"10mm": 1, "20mm": 1}
    assert sheet1["new_usage"] == {"10mm": 1, "20mm": 3}

    # The foreman notices A was actually 10 dmm higher than recorded.
    r = client.post(
        f"/feet/{f1}/height-correction", json={"unshimmed_height_dmm": 1010}
    )
    assert r.status_code == 200
    assert r.json()["unshimmed_height_dmm"] == 1010
    # Correcting the height does not touch the tightening record.
    assert r.json()["tightened"] is True
    assert r.json()["actual_stack"] == [s10, s20]

    sheet2 = client.post("/sheets").json()
    assert sheet2["feasible"] is True
    assert sheet2["target_height_dmm"] == 1010
    assert sheet2["rework_count"] == 1
    line_a2 = next(line for line in sheet2["lines"] if line["foot_label"] == "A")
    assert line_a2["rework"] is True
    assert line_a2["actual_stack"] == [s10, s20]
    assert line_a2["stack"] == []  # its 30 dmm stack must come out
    assert sheet2["rework_feet"] == ["A"]
    assert line_a2["stack_detail"] == []
    # Feet B (adds a 20) and C (adds nothing) reach 1010.
    line_b2 = next(line for line in sheet2["lines"] if line["foot_label"] == "B")
    assert line_b2["stack"] == [s20]
    assert line_b2["rework"] is False
    # Released pieces do not count; A's physical stack is still on record.
    # Target 1010: A (now at 1010) gets nothing, B gets one 20, C one 10.
    assert sheet2["kept_usage"] == {"10mm": 0, "20mm": 0}
    assert sheet2["new_usage"] == {"10mm": 1, "20mm": 1}
    assert sheet2["total_pieces"] == 2
    assert sheet2["foot_states"][0]["actual_stack"] == [s10, s20]
    # The sheet is stored and retrievable.
    assert client.get(f"/sheets/{sheet2['id']}").json()["rework_count"] == 1


def test_kept_stock_is_reserved_for_tightened_feet(client):
    s10 = mk_shim(client, "10mm", 10, 1)
    s20 = mk_shim(client, "20mm", 20, 1)
    s30 = mk_shim(client, "30mm", 30, 1)
    f1 = mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    client.post(f"/feet/{f1}/tightening", json={"actual_stack": [s30]})
    sheet = client.post("/sheets").json()
    assert sheet["feasible"] is True
    assert sheet["rework_count"] == 0
    assert sheet["total_pieces"] == 3
    a = next(l for l in sheet["lines"] if l["foot_label"] == "A")
    b = next(l for l in sheet["lines"] if l["foot_label"] == "B")
    assert a["stack"] == [s30]
    assert b["stack"] == [s10, s20]
    assert sheet["kept_usage"]["30mm"] == 1
    assert sheet["new_usage"]["10mm"] == 1
    assert sheet["new_usage"]["20mm"] == 1


def test_no_solution_sheet_is_still_stored_with_records(client):
    s10 = mk_shim(client, "10mm", 10, 1)
    f1 = mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1010)
    mk_foot(client, "C", 1020)
    client.post(f"/feet/{f1}/tightening", json={"actual_stack": [s10]})
    r = client.post("/sheets")
    assert r.status_code == 201
    sheet = r.json()
    assert sheet["feasible"] is False
    assert "总片数不足" in sheet["reason"]
    assert len(sheet["lines"]) == 3
    a = next(l for l in sheet["lines"] if l["foot_label"] == "A")
    assert a["tightened"] is True and a["actual_stack"] == [s10]
    assert sheet["candidate_heights_dmm"] == [1020]
    assert all(l["required_add_dmm"] is None for l in sheet["lines"])
    # Stored and retrievable.
    again = client.get(f"/sheets/{sheet['id']}").json()
    assert again["feasible"] is False
    # Feet themselves were not modified by issuing a sheet.
    feet = client.get("/feet").json()
    assert feet[0]["actual_stack"] == [s10]
    assert feet[0]["tightened"] is True


def test_no_shims_needed_when_heights_already_equal(client):
    mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1000)
    sheet = client.post("/sheets").json()
    assert sheet["feasible"] is True
    assert sheet["target_height_dmm"] == 1000
    assert sheet["total_pieces"] == 0
    assert sheet["rework_feet"] == []


def test_sheet_requires_two_to_six_feet(client):
    mk_shim(client, "10mm", 10, 4)
    mk_foot(client, "A", 1000)
    sheet = client.post("/sheets").json()
    assert sheet["feasible"] is False
    assert "2～6" in sheet["reason"]


def test_history_and_validation(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    f1 = mk_foot(client, "A", 1000)
    client.post(f"/feet/{f1}/height-correction", json={"unshimmed_height_dmm": 1005})
    client.post(f"/feet/{f1}/tightening", json={"actual_stack": [s10]})
    detail = client.get(f"/feet/{f1}").json()
    heights = [r["height_dmm"] for r in detail["height_records"]]
    assert heights[:2] == [1005, 1000]
    records = client.get(f"/feet/{f1}/records").json()
    assert records["height_records"][0]["height_dmm"] == 1005
    assert records["tightening_records"][0]["actual_stack"] == [s10]

    # Three pieces on one foot is rejected.
    r = client.post(
        f"/feet/{f1}/tightening", json={"actual_stack": [s10, s10, s10]}
    )
    assert r.status_code == 422
    # Unknown shim id is rejected.
    r = client.post(f"/feet/{f1}/tightening", json={"actual_stack": [9999]})
    assert r.status_code == 422
    # A loose foot cannot carry an actual stack.
    r = client.post(f"/feet/{f1}/tightening", json={"tightened": False, "actual_stack": [s10]})
    assert r.status_code == 422


def test_not_found(client):
    assert client.get("/feet/999").status_code == 404
    assert client.get("/sheets/999").status_code == 404
    assert client.post("/feet/999/tightening", json={}).status_code == 404
    assert client.post("/feet/999/height-correction", json={"unshimmed_height_dmm": 1}).status_code == 404
    assert client.patch("/shim-types/999", json={"total_pieces": 1}).status_code == 404
    assert client.delete("/feet/999").status_code == 404
    assert client.delete("/shim-types/999").status_code == 404


def test_delete_endpoints(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    f1 = mk_foot(client, "A", 1000)
    assert client.delete(f"/feet/{f1}").json() == {"deleted": True}
    assert client.get("/feet").json() == []
    assert client.delete(f"/shim-types/{s10}").json() == {"deleted": True}
    assert client.get("/shim-types").json() == []


def test_sheet_snapshot_survives_catalogue_edits(client):
    s10 = mk_shim(client, "10mm", 10, 4)
    mk_foot(client, "A", 1000)
    mk_foot(client, "B", 1010)
    sheet = client.post("/sheets").json()
    client.patch(f"/shim-types/{s10}", json={"thickness_dmm": 99, "label": "renamed"})
    again = client.get(f"/sheets/{sheet['id']}").json()
    assert again["shim_types"][0]["label"] == "10mm"
    assert again["shim_types"][0]["thickness_dmm"] == 10
    assert again["lines"] == sheet["lines"]
