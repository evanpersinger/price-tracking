"""Fixing a 12 digit item code that fails its own check digit, with Tesseract first and the model second."""

import json

import pytest

import extract_receipt

MISREAD = "888408260953 NIKE CREW 6PK"  # printed as 888408260963, a 6 read as a 5
FIXED = "888408260963 NIKE CREW 6PK"


def receipt(raw_name: str) -> dict:
    return {"store": "SportChek", "items": [{"raw_name": raw_name, "price": 34.0}]}


def stub(monkeypatch: pytest.MonkeyPatch, ocr_codes: set[str], model_code: str) -> list[str]:
    """Tesseract reads ocr_codes (already check digit valid) and the model answers model_code. Returns the prompts."""
    prompts: list[str] = []

    def ask(_model: str, prompt: str, _image_b64: str) -> str:
        prompts.append(prompt)
        return json.dumps({"code": model_code})

    monkeypatch.setattr(extract_receipt, "_ocr_valid_upcs", lambda _image_b64: ocr_codes)
    monkeypatch.setattr(extract_receipt, "_ask_ollama", ask)
    return prompts


def test_a_tesseract_barcode_one_digit_off_fixes_the_code_without_asking_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts = stub(monkeypatch, {"888408260963", "060410054383"}, "")

    result = extract_receipt._reread_misread_codes(receipt(MISREAD), "image")

    assert result["items"][0]["raw_name"] == FIXED
    assert prompts == []


def test_a_misread_code_printed_after_the_name_is_fixed_too(monkeypatch: pytest.MonkeyPatch) -> None:
    stub(monkeypatch, {"888408260963"}, "")

    result = extract_receipt._reread_misread_codes(receipt("NIKE CREW 6PK 888408260953"), "image")

    assert result["items"][0]["raw_name"] == FIXED


def test_the_model_is_asked_when_tesseract_has_nothing_close(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = stub(monkeypatch, {"060410054383"}, "888408260963")

    result = extract_receipt._reread_misread_codes(receipt(MISREAD), "image")

    assert result["items"][0]["raw_name"] == FIXED
    assert len(prompts) == 1


def test_a_reread_that_still_fails_its_check_digit_keeps_the_first_read(monkeypatch: pytest.MonkeyPatch) -> None:
    stub(monkeypatch, set(), "888408260953")

    result = extract_receipt._reread_misread_codes(receipt(MISREAD), "image")

    assert result["items"][0]["raw_name"] == MISREAD


def test_a_walmart_code_is_never_swapped_for_a_similar_items_code(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = stub(monkeypatch, {"940314200225"}, "940314200225")
    walmart = {"store": "Walmart", "items": [
        {"raw_name": "WHIT COCONUT 940314200227", "price": 6.97},
        {"raw_name": "WHIT ALMD GO 940314200225", "price": 6.97},
    ]}

    assert extract_receipt._reread_misread_codes(walmart, "image") == walmart
    assert prompts == []


@pytest.mark.parametrize("raw_name", [
    "888408260963 NIKE CREW 6PK",  # valid
    "85790000517 DRIZZILICI SHORE MRJ",  # 11 digits, no check digit
    "888408260950 WALMART ITEM",  # Walmart's 0 in place of the check digit
    "EGGS",
])
def test_a_code_with_nothing_wrong_is_not_reread(monkeypatch: pytest.MonkeyPatch, raw_name: str) -> None:
    prompts = stub(monkeypatch, {"888408260963"}, "000000000000")

    result = extract_receipt._reread_misread_codes(receipt(raw_name), "image")

    assert prompts == []
    assert result["items"][0]["raw_name"] == raw_name
