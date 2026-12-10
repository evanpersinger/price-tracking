"""Asking the model again for a 12 digit item code that fails its own check digit."""

import json

import pytest

import extract_receipt

MISREAD = "888408260953 NIKE CREW 6PK"  # printed as 888408260963, a 6 read as a 5


def receipt(raw_name: str) -> dict:
    return {"store": "SportChek", "items": [{"raw_name": raw_name, "price": 34.0}]}


def stub_reread(monkeypatch: pytest.MonkeyPatch, code: str) -> list[str]:
    prompts: list[str] = []

    def ask(_model: str, prompt: str, _image_b64: str) -> str:
        prompts.append(prompt)
        return json.dumps({"code": code})

    monkeypatch.setattr(extract_receipt, "_ask_ollama", ask)
    return prompts


def test_a_misread_code_is_replaced_by_a_reread_that_passes_its_check_digit(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_reread(monkeypatch, "888408260963")

    result = extract_receipt._reread_misread_codes(receipt(MISREAD), "image")

    assert result["items"][0]["raw_name"] == "888408260963 NIKE CREW 6PK"


def test_a_reread_that_still_fails_its_check_digit_keeps_the_first_read(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_reread(monkeypatch, "888408260953")

    result = extract_receipt._reread_misread_codes(receipt(MISREAD), "image")

    assert result["items"][0]["raw_name"] == MISREAD


@pytest.mark.parametrize("raw_name", [
    "888408260963 NIKE CREW 6PK",  # valid
    "85790000517 DRIZZILICI SHORE MRJ",  # 11 digits, no check digit
    "888408260950 WALMART ITEM",  # Walmart's 0 in place of the check digit
    "EGGS",
])
def test_a_code_with_nothing_wrong_is_not_reread(monkeypatch: pytest.MonkeyPatch, raw_name: str) -> None:
    prompts = stub_reread(monkeypatch, "000000000000")

    result = extract_receipt._reread_misread_codes(receipt(raw_name), "image")

    assert prompts == []
    assert result["items"][0]["raw_name"] == raw_name
