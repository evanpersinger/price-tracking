"""GET /api/barcode/{code}: Open Food Facts lookups, with the network call mocked out."""

from collections.abc import Callable
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient

import server

MAYO = {"product": {"product_name": "Real Mayonnaise", "brands": "Hellmann's, Unilever", "quantity": "890 ml"}}


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "OFF_MIN_GAP_SECONDS", 0)


@pytest.fixture
def open_food_facts(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Mock]:
    """Replace requests.get with a mock answering with this status and JSON, and return the mock."""

    def _answer(status: int = 200, body: dict | None = None) -> Mock:
        response = Mock(status_code=status)
        response.json.return_value = body or {}
        response.raise_for_status.side_effect = requests.HTTPError() if status >= 400 else None
        get = Mock(return_value=response)
        monkeypatch.setattr(server.requests, "get", get)
        return get

    return _answer


def test_a_known_product_returns_its_name_first_brand_and_quantity(client: TestClient, open_food_facts) -> None:
    open_food_facts(body=MAYO)

    response = client.get("/api/barcode/068400508656")

    assert response.status_code == 200
    assert response.json() == {"name": "Real Mayonnaise", "brand": "Hellmann's", "quantity": "890 ml"}


def test_the_check_digit_is_worked_out_again() -> None:
    assert server._barcode_of("06041005438") == "060410054383"  # Superstore leaves it off
    assert server._barcode_of("068400508650") == "068400508656"  # Walmart prints a 0 in its place
    assert server._barcode_of("062851527914") == "062851527914"  # a valid one is unchanged


@pytest.mark.parametrize("code", ["6262016", "1234", "0684005086501", "A0087814", "٠٦٨٤٠٠٥٠٨٦٥٠"])
def test_a_code_that_isnt_a_barcode_is_never_sent(client: TestClient, open_food_facts, code: str) -> None:
    get = open_food_facts(body=MAYO)

    response = client.get(f"/api/barcode/{code}")

    assert response.status_code == 404
    get.assert_not_called()


def test_a_second_lookup_comes_from_the_cache(client: TestClient, open_food_facts) -> None:
    get = open_food_facts(body=MAYO)

    first = client.get("/api/barcode/068400508650")
    second = client.get("/api/barcode/068400508656")  # the same barcode once the check digit is fixed

    assert first.json() == second.json()
    get.assert_called_once()


def test_an_unknown_product_is_a_404_and_is_cached_too(client: TestClient, open_food_facts) -> None:
    get = open_food_facts(status=404)

    first = client.get("/api/barcode/059800000758")
    second = client.get("/api/barcode/059800000758")

    assert first.status_code == second.status_code == 404
    get.assert_called_once()


def test_a_product_with_no_name_counts_as_unknown(client: TestClient, open_food_facts) -> None:
    open_food_facts(body={"product": {"product_name": "  ", "brands": ""}})

    response = client.get("/api/barcode/066200011657")

    assert response.status_code == 404


@pytest.mark.parametrize("failure", [requests.ConnectionError(), requests.Timeout()])
def test_open_food_facts_unreachable_is_a_503_and_isnt_cached(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, open_food_facts, failure: Exception
) -> None:
    monkeypatch.setattr(server.requests, "get", Mock(side_effect=failure))

    down = client.get("/api/barcode/068400508656")
    open_food_facts(body=MAYO)
    back_up = client.get("/api/barcode/068400508656")

    assert down.status_code == 503
    assert back_up.status_code == 200


def test_a_rate_limited_answer_is_a_503(client: TestClient, open_food_facts) -> None:
    open_food_facts(status=429)

    response = client.get("/api/barcode/068400508656")

    assert response.status_code == 503


def test_calls_are_spaced_out(monkeypatch: pytest.MonkeyPatch, open_food_facts) -> None:
    open_food_facts(status=404)
    monkeypatch.setattr(server, "OFF_MIN_GAP_SECONDS", 4)
    monkeypatch.setattr(server, "_last_barcode_call", 0.0)
    clock = iter([100.0, 100.0, 101.0, 101.0])  # each call reads the clock twice, the second call comes 1s later
    monkeypatch.setattr(server.time, "monotonic", lambda: next(clock))
    sleep = Mock()
    monkeypatch.setattr(server.time, "sleep", sleep)

    server._fetch_product("059800000758")
    server._fetch_product("058496428198")

    sleep.assert_called_once_with(3.0)
