"""POST /api/items and GET /api/stores."""

import json
from collections.abc import Callable
from contextlib import closing
from datetime import date

import pytest
from fastapi.testclient import TestClient

import db


def history() -> list[tuple]:
    """Every price_history row as (item id, price in cents, date), oldest first."""
    with closing(db.connect()) as conn:
        return conn.execute("SELECT item_id, price_cents, purchased_on FROM price_history ORDER BY id").fetchall()


def activity_log() -> list[dict]:
    """Every line written to activity.log so far, oldest first."""
    log_path = db.DB_PATH.parent / "activity.log"
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text().splitlines()]


def stores_in(client: TestClient, country: str = "CA") -> list[dict]:
    return client.get("/api/stores", params={"country": country}).json()


def test_adding_an_item_creates_its_store(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(store="Costco", name="Large Eggs", price_cents=1299, brand="Kirkland", item_code="123456")

    [store] = stores_in(client)
    assert store["name"] == "Costco"
    [item] = store["items"]
    assert (item["name"], item["price_cents"], item["brand"], item["item_code"]) == (
        "Large Eggs", 1299, "Kirkland", "123456",
    )


@pytest.mark.parametrize(
    ("saved", "typed"), [("Costco", "costco"), ("Épicerie Mélanie", "ÉPICERIE MÉLANIE")]
)
def test_store_name_is_matched_ignoring_case(
    client: TestClient, add_item: Callable[..., dict], saved: str, typed: str
) -> None:
    """SQLite's lower() leaves accented capitals alone, so the second name once made a second store."""
    add_item(store=saved)
    add_item(store=typed, name="Butter")

    [store] = stores_in(client)
    assert len(store["items"]) == 2


def test_stores_are_listed_per_country(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(country="CA", store="Costco")
    add_item(country="US", store="Costco", name="Butter")

    assert [item["name"] for item in stores_in(client, "CA")[0]["items"]] == ["Large Eggs"]
    assert [item["name"] for item in stores_in(client, "US")[0]["items"]] == ["Butter"]


def test_items_with_an_item_code_are_listed_before_the_ones_without(
    client: TestClient, add_item: Callable[..., dict],
) -> None:
    add_item(name="Butter")
    add_item(name="Large Eggs", item_code="123456")
    add_item(name="Bananas", item_code="654321")

    [store] = stores_in(client)
    assert [item["name"] for item in store["items"]] == ["Large Eggs", "Bananas", "Butter"]


def test_item_without_a_size_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/items",
        json={"country": "CA", "store": "Costco", "name": "Large Eggs", "display_name": "Eggs", "price_cents": 500},
    )

    assert response.status_code == 422


@pytest.mark.parametrize("field, size", [("weight_g", 1e-320), ("volume_ml", 5e-324)])
def test_a_size_too_small_to_give_a_finite_unit_price_is_rejected(
    client: TestClient, field: str, size: float
) -> None:
    response = client.post("/api/items", json={
        "country": "CA", "store": "Costco", "name": "Tiny", "display_name": "Tiny", "price_cents": 100, field: size,
    })

    assert response.status_code == 422
    assert stores_in(client) == []


def test_item_without_a_display_name_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/items",
        json={"country": "CA", "store": "Costco", "name": "Large Eggs", "price_cents": 500, "item_count": 12},
    )

    assert response.status_code == 422


def test_the_display_name_is_saved_next_to_the_receipt_name_and_comes_back_from_every_endpoint(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(name="KS FR EGGS", display_name="Free Run Eggs", item_code="123456", purchased_on="2026-09-28")

    [store] = stores_in(client)
    [cheapest_store] = client.get("/api/cheapest", params={"country": "CA"}).json()
    [search_list] = client.get("/api/search", params={"country": "CA", "q": "eggs"}).json()
    [entry] = client.get("/api/history", params={"country": "CA"}).json()
    assert (store["items"][0]["name"], store["items"][0]["display_name"]) == ("KS FR EGGS", "Free Run Eggs")
    assert cheapest_store["items"][0]["display_name"] == "Free Run Eggs"
    assert search_list["offers"][0]["display_name"] == "Free Run Eggs"
    assert entry["display_name"] == "Free Run Eggs"


def test_a_by_weight_item_with_no_size_but_a_typed_unit_price_is_accepted(add_item: Callable[..., dict]) -> None:
    """Produce and bulk-bin items have no fixed size, the per-kg rate is typed into the name instead."""
    item = add_item(name="Granny Smith Apple ($7.72 per kg)", price_cents=888, item_count=None)

    assert (item["item_count"], item["weight_g"], item["volume_ml"]) == (None, None, None)


def test_an_item_whose_size_is_marked_unknown_is_saved_and_tracked_but_left_out_of_cheapest(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    item = add_item(item_count=None, item_code="123456", purchased_on="2026-09-28", size_unknown=True)

    assert (item["item_count"], item["weight_g"], item["volume_ml"]) == (None, None, None)
    assert history() == [(item["id"], item["price_cents"], "2026-09-28")]
    assert client.get("/api/cheapest", params={"country": "CA"}).json() == []


@pytest.mark.parametrize("price_cents", [0, -1])
def test_price_under_a_cent_is_rejected(client: TestClient, price_cents: int) -> None:
    response = client.post(
        "/api/items",
        json={
            "country": "CA", "store": "Costco", "name": "Large Eggs", "display_name": "Eggs",
            "price_cents": price_cents, "item_count": 12,
        },
    )

    assert response.status_code == 422


def test_same_item_code_overwrites_the_saved_item(client: TestClient, add_item: Callable[..., dict]) -> None:
    first = add_item(item_code="123456", price_cents=1000)
    second = add_item(item_code="123456", price_cents=1200, name="Large Eggs 12")

    assert second["id"] == first["id"]
    [item] = stores_in(client)[0]["items"]
    assert (item["name"], item["price_cents"]) == ("Large Eggs 12", 1200)


def test_same_item_code_at_another_store_is_a_new_item(add_item: Callable[..., dict]) -> None:
    costco = add_item(store="Costco", item_code="123456")
    fresco = add_item(store="Fresco", item_code="123456")

    assert costco["id"] != fresco["id"]


def test_adding_an_item_logs_an_insert(add_item: Callable[..., dict]) -> None:
    add_item(store="Costco", name="Large Eggs", price_cents=1299, brand="Kirkland")

    [entry] = activity_log()
    assert entry["action"] == "insert"
    assert (entry["store"], entry["name"], entry["price_cents"], entry["brand"]) == (
        "Costco", "Large Eggs", 1299, "Kirkland",
    )


def test_an_item_filled_from_open_food_facts_logs_what_it_suggested(add_item: Callable[..., dict]) -> None:
    with closing(db.connect()) as conn, conn:
        conn.execute(
            "INSERT INTO barcode_lookups (barcode, name, brand, quantity, looked_up_on) VALUES (?, ?, ?, ?, ?)",
            ("060410054383", "Chipits dark chocolate chips", "Hershey's", "225 g", "2026-12-09"),
        )

    add_item(item_code="06041005438", from_lookup=True)

    [entry] = activity_log()
    assert entry["from_lookup"] is True
    assert entry["lookup"] == {"name": "Chipits dark chocolate chips", "brand": "Hershey's", "quantity": "225 g"}


def test_overwriting_an_item_logs_only_the_changed_fields(add_item: Callable[..., dict]) -> None:
    add_item(item_code="123456", price_cents=1000)
    add_item(item_code="123456", price_cents=1200, name="Large Eggs 12")

    [_, overwrite] = activity_log()
    assert overwrite["action"] == "overwrite"
    assert overwrite["changes"] == {
        "name": {"old": "Large Eggs", "new": "Large Eggs 12"},
        "price_cents": {"old": 1000, "new": 1200},
    }


def test_a_brand_in_different_capitals_takes_the_saved_spelling(add_item: Callable[..., dict]) -> None:
    add_item(store="Costco", brand="Arm&Hammer")
    other_store = add_item(store="Fresco", name="Baking Soda", brand="arm&hammer")

    assert other_store["brand"] == "Arm&Hammer"


def test_no_brand_matches_in_any_capitals(add_item: Callable[..., dict]) -> None:
    add_item(brand="No Brand")

    assert add_item(name="Salt", brand="NO BRAND")["brand"] == "No Brand"


def test_a_new_brand_keeps_the_spelling_it_was_typed_with(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(brand="Arm&Hammer")
    add_item(name="Salt", brand="Windsor")

    brands = [item["brand"] for item in stores_in(client)[0]["items"]]
    assert brands == ["Arm&Hammer", "Windsor"]


def test_a_fuel_type_is_saved_and_listed(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(name="Gas", fuel_type="Unleaded", item_count=1, volume_ml=26204)
    add_item(name="Salt")

    fuel, grocery = stores_in(client)[0]["items"]
    assert (fuel["fuel_type"], grocery["fuel_type"]) == ("Unleaded", None)


def test_an_items_unit_price_is_worked_out_from_its_size_fields_or_the_size_in_its_name(
    client: TestClient, add_item: Callable[..., dict], add_imported: Callable[..., None]
) -> None:
    add_item(name="Eggs", price_cents=600, item_count=12)
    add_imported("Costco", "Quest Bar (1x)", 370)
    add_imported("Costco", "Butter (454g)", 450)
    add_imported("Costco", "Mystery Item", 500)

    eggs, quest, butter, mystery = [item for store in stores_in(client) for item in store["items"]]
    assert (eggs["unit"], eggs["unit_price_cents"]) == ("each", 50)
    assert (quest["unit"], quest["unit_price_cents"]) == ("each", 370)
    assert (butter["unit"], butter["unit_price_cents"]) == ("g", pytest.approx(0.9912, abs=1e-4))
    assert (mystery["unit"], mystery["unit_price_cents"]) == (None, None)


def test_gas_has_no_unit_price_in_the_stores_list(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(name="Gas", fuel_type="Unleaded", item_count=1, volume_ml=26204, price_cents=4583)

    [fuel] = stores_in(client)[0]["items"]
    assert (fuel["unit"], fuel["unit_price_cents"]) == (None, None)


def test_a_dose_is_saved_and_listed(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(name="Vitamin C", dose_mg=500)
    add_item(name="Salt")

    dosed, undosed = stores_in(client)[0]["items"]
    assert (dosed["dose_mg"], undosed["dose_mg"]) == (500, None)


def test_a_volume_per_can_is_saved_and_listed(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(name="Sprite", item_count=12, unit_volume_ml=355)
    add_item(name="Salt")

    canned, other = stores_in(client)[0]["items"]
    assert (canned["unit_volume_ml"], other["unit_volume_ml"]) == (355, None)


def test_a_purchase_with_a_date_is_saved_and_recorded_in_the_history(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    item = add_item(item_code="123456", price_cents=1299, purchased_on="2026-09-28")

    [saved] = stores_in(client)[0]["items"]
    assert saved["purchased_on"] == "2026-09-28"
    assert history() == [(item["id"], 1299, "2026-09-28")]


def test_an_item_with_no_code_is_tracked_by_its_name(client: TestClient, add_item: Callable[..., dict]) -> None:
    first = add_item(price_cents=1299, purchased_on="2026-09-28")
    add_item(price_cents=1399, purchased_on="2026-10-28")

    assert len(stores_in(client)[0]["items"]) == 1
    assert history() == [(first["id"], 1299, "2026-09-28"), (first["id"], 1399, "2026-10-28")]


def test_an_item_with_no_code_saved_with_its_size_unknown_keeps_its_history_once_the_size_is_added(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    first = add_item(item_count=None, size_unknown=True, price_cents=1500, purchased_on="2026-09-28")
    add_item(item_count=None, weight_g=1200, price_cents=1500, purchased_on="2026-10-28")

    [saved] = stores_in(client)[0]["items"]
    assert (saved["id"], saved["weight_g"]) == (first["id"], 1200)
    assert [item_id for item_id, _, _ in history()] == [first["id"], first["id"]]


def test_gas_is_tracked_even_with_no_code(client: TestClient, add_item: Callable[..., dict]) -> None:
    item = add_item(name="Gas", price_cents=4583, volume_ml=26204, fuel_type="Unleaded", purchased_on="2026-09-28")

    assert history() == [(item["id"], 4583, "2026-09-28")]


def test_a_repeat_purchase_overwrites_the_item_but_keeps_the_old_price_in_the_history(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(item_code="123456", price_cents=1000, purchased_on="2026-09-01")
    add_item(item_code="123456", price_cents=1200, purchased_on="2026-09-20")

    [saved] = stores_in(client)[0]["items"]
    assert saved["price_cents"] == 1200
    assert [(price, day) for _, price, day in history()] == [(1000, "2026-09-01"), (1200, "2026-09-20")]


def test_an_older_receipt_goes_in_the_history_but_keeps_the_current_price(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(item_code="111", price_cents=500, purchased_on="2026-10-01")
    older = add_item(item_code="111", price_cents=400, purchased_on="2026-09-01")

    [saved] = stores_in(client)[0]["items"]
    assert (saved["price_cents"], saved["purchased_on"]) == (500, "2026-10-01")
    assert [(price, day) for _, price, day in history()] == [(500, "2026-10-01"), (400, "2026-09-01")]
    assert activity_log()[-1]["action"] == "older_receipt"
    assert older["history_only"] is True


def test_an_older_receipt_for_an_item_with_no_item_code_only_goes_in_the_history(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(price_cents=500, purchased_on="2026-10-01")
    older = add_item(price_cents=400, purchased_on="2026-09-01")

    [saved] = stores_in(client)[0]["items"]
    assert (saved["price_cents"], saved["purchased_on"]) == (500, "2026-10-01")
    assert [(price, day) for _, price, day in history()] == [(500, "2026-10-01"), (400, "2026-09-01")]
    assert older["history_only"] is True


def test_an_item_with_no_saved_date_is_overwritten_by_a_dated_receipt(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(item_code="111", price_cents=500)
    with closing(db.connect()) as conn, conn:  # an imported row is saved with no date
        conn.execute("UPDATE items SET purchased_on = NULL")
    add_item(item_code="111", price_cents=400, purchased_on="2026-09-01")

    [saved] = stores_in(client)[0]["items"]
    assert (saved["price_cents"], saved["purchased_on"]) == (400, "2026-09-01")


def test_a_receipt_with_no_date_is_rejected_and_never_overwrites_a_saved_item(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(item_code="111", price_cents=500, purchased_on="2026-10-01")

    response = client.post("/api/items", json={
        "country": "CA", "store": "Costco", "name": "Large Eggs", "display_name": "Eggs", "price_cents": 600,
        "item_count": 12, "item_code": "111",
    })

    assert response.status_code == 422
    assert response.json()["detail"] == "That receipt has no date, add one."
    [saved] = stores_in(client)[0]["items"]
    assert (saved["price_cents"], saved["purchased_on"]) == (500, "2026-10-01")


def test_a_receipt_dated_in_the_future_is_rejected(client: TestClient) -> None:
    response = client.post("/api/items", json={
        "country": "CA", "store": "Costco", "name": "Large Eggs", "display_name": "Eggs", "price_cents": 1000,
        "item_count": 12, "item_code": "111", "purchased_on": "2999-01-01",
    })

    assert response.status_code == 422
    assert response.json()["detail"] == "That receipt's date is in the future, check it."
    assert stores_in(client) == []


def test_a_receipt_of_any_age_is_accepted_as_a_new_item(client: TestClient, add_item: Callable[..., dict]) -> None:
    added = add_item(item_code="111", price_cents=500, purchased_on="2015-03-01")

    assert (added["purchased_on"], added["history_only"]) == ("2015-03-01", False)
    assert [(price, day) for _, price, day in history()] == [(500, "2015-03-01")]


def test_posting_the_same_purchase_twice_records_it_in_the_history_once(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(item_code="111", price_cents=500, purchased_on="2026-10-01")
    add_item(item_code="111", price_cents=500, purchased_on="2026-10-01")
    add_item(item_code="111", price_cents=500, purchased_on="2026-10-02")
    add_item(item_code="111", price_cents=450, purchased_on="2026-10-02")

    assert [(price, day) for _, price, day in history()] == [
        (500, "2026-10-01"), (500, "2026-10-02"), (450, "2026-10-02"),
    ]


def test_same_name_without_a_code_overwrites_the_saved_item(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    first = add_item(price_cents=1000)
    second = add_item(price_cents=1200)

    assert second["id"] == first["id"]
    assert len(stores_in(client)[0]["items"]) == 1


def test_near_identical_name_without_a_code_still_overwrites_the_saved_item(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    """Tolerates the kind of noise an OCR misread introduces, one dropped letter."""
    first = add_item(name="Chicken Strips")
    second = add_item(name="Chickn Strips")

    assert second["id"] == first["id"]
    assert len(stores_in(client)[0]["items"]) == 1


def test_different_name_without_a_code_is_a_new_item(client: TestClient, add_item: Callable[..., dict]) -> None:
    add_item(name="Large Eggs")
    add_item(name="Medium Eggs")

    assert len(stores_in(client)[0]["items"]) == 2


def test_a_by_weight_item_still_overwrites_despite_a_big_rate_swing(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    """The typed per-kg rate is the only thing that changes between purchases of the same produce, a big swing in
    it shouldn't make the duplicate check think it's a different item."""
    first = add_item(name="Mango ($2.00 per kg)", price_cents=200, item_count=None)
    second = add_item(name="Mango ($12.49 per kg)", price_cents=1249, item_count=None)

    assert second["id"] == first["id"]
    assert len(stores_in(client)[0]["items"]) == 1


def test_a_different_brand_with_the_same_name_and_size_without_a_code_still_overwrites(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    """The name is always the receipt's own printed text (see ReceiptReview's toRow), so with the same size it's the
    only thing that needs to match; brand doesn't factor in."""
    first = add_item(name="Chamomile Tea", brand="Kirkland", item_count=50)
    second = add_item(name="Chamomile Tea", brand="Great Value", item_count=50)

    assert second["id"] == first["id"]
    assert len(stores_in(client)[0]["items"]) == 1


def test_a_different_pack_size_with_the_same_name_without_a_code_is_a_new_item(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    first = add_item(name="Coca Cola 12x355ml", price_cents=900, item_count=12)
    second = add_item(name="Coca Cola 24x355ml", price_cents=1600, item_count=24)

    assert second["id"] != first["id"]
    assert len(stores_in(client)[0]["items"]) == 2


def test_a_repeat_fuel_item_without_a_code_is_never_overwritten(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(name="Gas", fuel_type="Unleaded", item_count=1, volume_ml=26204)
    add_item(name="Gas", fuel_type="Unleaded", item_count=1, volume_ml=30000)

    assert len(stores_in(client)[0]["items"]) == 2


@pytest.mark.parametrize("weight_g", [500_000, 0.5])
def test_a_size_that_swings_the_price_per_unit_either_way_is_rejected(
    client: TestClient, add_item: Callable[..., dict], weight_g: float
) -> None:
    add_item(item_code="123456", price_cents=1000, weight_g=500, item_count=None)

    response = client.post("/api/items", json={
        "country": "CA", "store": "Costco", "name": "Large Eggs", "display_name": "Eggs", "price_cents": 1000,
        "weight_g": weight_g, "item_code": "123456", "purchased_on": date.today().isoformat(),
    })

    assert response.status_code == 422
    assert response.json()["detail"] == "Check your count, size and amount per unit, they look off."
    [item] = stores_in(client)[0]["items"]
    assert item["weight_g"] == 500


def test_a_different_pack_size_at_a_matching_price_is_accepted(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(item_code="123456", price_cents=1000, weight_g=500, item_count=None)
    add_item(item_code="123456", price_cents=4000, weight_g=2000, item_count=None)

    [item] = stores_in(client)[0]["items"]
    assert (item["weight_g"], item["price_cents"]) == (2000, 4000)


def test_a_zero_size_in_the_name_does_not_break_the_item_lists(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(name="Milk (0g) ($1.00 per kg)", display_name="Milk", price_cents=100, item_count=None)

    for path in ("/api/stores", "/api/cheapest", "/api/search"):
        response = client.get(path, params={"country": "CA", "q": "milk"})
        assert response.status_code == 200, path


def test_a_zero_size_in_the_name_without_a_typed_rate_is_still_rejected(client: TestClient) -> None:
    response = client.post("/api/items", json={
        "country": "CA", "store": "Costco", "name": "Milk (0g)", "display_name": "Milk", "price_cents": 100,
    })

    assert response.status_code == 422


def test_a_line_with_a_code_does_not_update_a_saved_item_without_one(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    first = add_item(store="Metro", name="WONDER BREAD 675G", item_count=None, weight_g=675, price_cents=300)
    second = add_item(store="Metro", name="WONDER BREAD 675G", item_count=None, weight_g=675, price_cents=350,
                      item_code="999")

    [store] = client.get("/api/stores", params={"country": "CA"}).json()
    assert second["id"] != first["id"]
    assert [(item["item_code"], item["price_cents"]) for item in store["items"]] == [("999", 350), (None, 300)]


def test_a_different_code_with_the_same_name_is_a_different_item(
    client: TestClient, add_item: Callable[..., dict]
) -> None:
    add_item(name="WONDER BREAD 675G", item_count=None, weight_g=675, item_code="111")
    second = add_item(name="WONDER BREAD 675G", item_count=None, weight_g=675, item_code="222")

    [store] = client.get("/api/stores", params={"country": "CA"}).json()
    assert len(store["items"]) == 2 and second["item_code"] == "222"


def test_requests_adding_the_same_new_store_at_once_all_succeed(client: TestClient) -> None:
    from concurrent.futures import ThreadPoolExecutor

    def post(n: int) -> int:
        body = {"country": "CA", "store": "Brand New", "name": f"Item {n}", "display_name": f"Item {n}",
                "price_cents": 100, "item_count": 1, "item_code": str(1000 + n),
                "purchased_on": date.today().isoformat()}
        return client.post("/api/items", json=body).status_code

    with ThreadPoolExecutor(8) as pool:
        statuses = list(pool.map(post, range(8)))

    assert statuses == [201] * 8
    [store] = client.get("/api/stores", params={"country": "CA"}).json()
    assert len(store["items"]) == 8


def test_a_request_with_another_host_header_is_refused(client: TestClient) -> None:
    response = client.get("/api/stores", params={"country": "CA"}, headers={"host": "evil.example:8021"})

    assert response.status_code == 400
