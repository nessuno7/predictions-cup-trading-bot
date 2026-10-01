"""Interim relationship classes from the market map (TICKET-008)."""
import csv

import pytest

from executor import OrderRequest
from inventory import InventoryManager
from relationship_classes import apply_classes, build_classes, class_name, report


def test_real_map_gives_one_class_per_race():
    classes, unassigned = build_classes()
    assert unassigned == []
    assert len(classes) == 117
    assert sum(len(m) for m in classes.values()) == 237
    zero = {ex for m in classes.values() for ex, s in m.items() if s == 0}
    assert zero == {"880", "965", "969"}
    assert classes["house_control"] == {"840": 1, "841": -1}
    assert classes["senate:MT"]["965"] == 0
    assert "relationship classes: 117" in report(classes, unassigned)


def test_class_names():
    assert class_name("house", "PA", "7") == "house:PA-07"
    assert class_name("senate", "PA", "") == "senate:PA"
    assert class_name("senate_control", "US", "") == "senate_control"


def write_map(tmp_path, rows):
    path = tmp_path / "map.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, ["sm_exchange_id", "race", "state", "district", "party", "title"])
        w.writeheader()
        w.writerows(rows)
    return path


def test_markets_that_cant_be_assigned_are_reported(tmp_path):
    rows = [
        {"sm_exchange_id": "1", "race": "house", "state": "PA", "district": "7", "party": "D", "title": "a"},
        {"sm_exchange_id": "2", "race": "house", "state": "PA", "district": "7", "party": "R", "title": "b"},
        {"sm_exchange_id": "3", "race": "", "state": "PA", "district": "", "party": "D", "title": "no race"},
        {"sm_exchange_id": "4", "race": "senate", "state": "PA", "district": "", "party": "D", "title": "lonely D"},
        {"sm_exchange_id": "5", "race": "house", "state": "PA", "district": "8", "party": "D", "title": "c"},
        {"sm_exchange_id": "6", "race": "house", "state": "PA", "district": "8", "party": "R", "title": "d"},
    ]
    check = tmp_path / "markets.csv"
    check.write_text("district,party,market_id,exch_id\nPA-07,D,1,1\nPA-07,R,2,2\nPA-09,D,5,5\n",
                     encoding="utf-8")
    classes, unassigned = build_classes(write_map(tmp_path, rows), check)
    assert classes == {"house:PA-07": {"1": 1, "2": -1}}
    why = {ex: reason for ex, _, reason in unassigned}
    assert set(why) == {"3", "4", "5", "6"}
    assert "no race" in why["3"] and "EDA/markets.csv" in why["5"]


@pytest.fixture
def inv():
    inv = InventoryManager(None, state_path=None, default_limit=300)
    classes, _ = build_classes()
    apply_classes(inv, classes)
    return inv


def place(ex, side, action, qty, price):
    return OrderRequest.place("t", ex, side, action, qty, price)


def test_dem_and_rep_of_a_race_net_in_the_class(inv):
    d, r = "840", "841"                      # House control D / R
    inv._pos[d] = {"yes": 300.0, "no": 0.0}
    assert inv.class_inventory("house_control") == 300
    assert not inv.max_exposure(place(d, "yes", "buy", 1, 0.5))["allowed"]
    # buying YES of the Rep market offsets the Dem position: room for 600
    assert inv.max_exposure(place(r, "yes", "buy", 1000, 0.5))["max_quantity"] == 600
    inv._pos[r] = {"yes": 300.0, "no": 0.0}
    assert inv.class_inventory("house_control") == 0


def test_class_capital_cap_applies_to_the_pair_together(inv):
    inv.default_limit = None
    inv.set_capital_caps(default=1000, control=1000, called=1000)
    d, r = "1007", "1008"                    # AL-02 D / R
    inv._pos[d] = {"yes": 1000.0, "no": 0.0}
    inv._cost[d] = {"yes": 600.0, "no": 0.0}
    c = inv.max_exposure(place(r, "yes", "buy", 2000, 0.5))
    assert c["binding"] == "capital_class"
    assert c["max_quantity"] == pytest.approx(800)   # 400 left / 0.5


def test_independent_is_capped_alone_but_counts_capital(inv):
    inv.set_capital_caps(default=1000, control=1000, called=1000)
    ind, dem = "965", "963"
    classes, _ = build_classes()
    assert classes["senate:MT"][ind] == 0 and dem in classes["senate:MT"]
    inv._pos[ind] = {"yes": 300.0, "no": 0.0}
    inv._cost[ind] = {"yes": 900.0, "no": 0.0}
    assert inv.class_inventory("senate:MT") == 0          # no netting
    c = inv.max_exposure(place(ind, "yes", "buy", 10, 0.5))
    assert c["binding"] == "contract" and c["max_quantity"] == 0
    c = inv.max_exposure(place(dem, "yes", "buy", 1000, 0.5))
    assert c["binding"] == "capital_class" and c["max_quantity"] == pytest.approx(200)
