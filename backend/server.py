"""Local API for the price database, serves and adds each country's stores and items as JSON on port 8021.

Reads and writes backend/data/prices.db and only listens on 127.0.0.1. Run: python backend/server.py
"""

import asyncio
import difflib
import io
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import date
from itertools import combinations
from typing import Annotated, Literal, NamedTuple
from urllib.parse import unquote

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from db import backup_database, connect, log_activity
from extract_receipt import RECEIPT_MODEL, extract_receipt, upc_check_digit

PORT = 8021
RECEIPT_MEDIA_TYPES = {"image/jpeg", "image/png"}
MAX_RECEIPT_BYTES = 10 * 1024 * 1024
MAX_RECEIPT_PIXELS = 50_000_000  # a small file can still decode to a huge image
MAX_FILENAME_LENGTH = 200  # how much of an uploaded receipt's file name is kept in the log
ITEM_ORDER = "(i.item_code IS NULL OR i.item_code = ''), i.id"  # items with a code first, then in the order added

logger = logging.getLogger("uvicorn.error")
receipt_lock = threading.Lock()  # one receipt at a time, the local model is heavy

app = FastAPI()
# The API has no login and is only meant for this computer. Refusing any other Host header stops a web page that
# rebinds its own domain to 127.0.0.1 from reading or deleting items through the browser.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # the default body echoes the rejected input, which can't be sent back as JSON when it is infinity
    errors = [{"type": e["type"], "loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


class CheaperAt(BaseModel):
    store: str  # the cheapest of the other stores that sell the same item
    percent: int  # how much less it costs there than here, at least 1


class Item(BaseModel):
    id: int
    name: str  # the receipt's printed text for an item added from a receipt
    display_name: str | None  # what it is called on screen, empty for the imported items, which show their name
    price_cents: int | None
    rating: int | None
    item_count: int | None
    weight_g: float | None
    volume_ml: float | None
    purchased_on: str | None
    brand: str | None
    item_code: str | None
    fuel_type: str | None  # what the fuel is on a gas receipt, as printed, empty for everything else
    dose_mg: float | None  # the dose on a single capsule/tablet, empty for anything not sold that way or dosed in IU
    unit_volume_ml: float | None  # the volume of a single can or bottle, empty for anything not sold that way
    # What it costs per item, per gram or per ml, from its size fields or the size written in its name. Only filled in
    # by /api/stores, empty for gas and for an item with no price or no size.
    unit: Literal["each", "g", "ml"] | None = None
    unit_price_cents: float | None = None
    # How it compares with the same item at other stores, see _compare_across_stores. Only filled in by /api/stores,
    # both stay empty for an item no other store sells.
    is_cheapest: bool = False  # another store sells it too, and this store is the cheapest or tied
    cheaper_at: CheaperAt | None = None  # another store sells it for less


class Store(BaseModel):
    id: int
    name: str
    discount_text: str | None
    items: list[Item]


@app.get("/api/stores")
def list_stores(country: Literal["CA", "US"]) -> list[Store]:
    """Every store in a country with its items, the ones with an item code first, then in the order they were added.

    Each item also says whether another store sells the same item for less (`cheaper_at`), or this store is the
    cheapest of the stores that sell it (`is_cheapest`).
    """
    standings = _compare_sized(_sized_offers(country)) | _compare_by_weight(_weight_offers(country))
    with closing(connect()) as conn:
        store_rows = conn.execute(
            "SELECT id, name, discount_text FROM stores WHERE country = ? ORDER BY id", (country,)
        ).fetchall()
        item_rows = conn.execute(
            "SELECT i.id, i.store_id, i.name, i.display_name, i.price_cents, i.rating, i.item_count, i.weight_g, "
            "i.volume_ml, i.purchased_on, i.brand, i.item_code, i.fuel_type, i.dose_mg, i.unit_volume_ml FROM items i "
            f"JOIN stores s ON s.id = i.store_id WHERE s.country = ? ORDER BY {ITEM_ORDER}",
            (country,),
        ).fetchall()

    items_by_store: dict[int, list[Item]] = {}
    for (id_, store_id, name, display_name, price_cents, rating, item_count, weight_g, volume_ml, purchased_on, brand,
         item_code, fuel_type, dose_mg, unit_volume_ml) in item_rows:
        unit, unit_price_cents = (None, None) if fuel_type else _item_unit_price(
            name, price_cents, item_count, weight_g, volume_ml
        )
        items_by_store.setdefault(store_id, []).append(Item(
            id=id_, name=name, display_name=display_name, price_cents=price_cents, rating=rating,
            item_count=item_count, weight_g=weight_g, volume_ml=volume_ml, purchased_on=purchased_on, brand=brand,
            item_code=item_code, fuel_type=fuel_type, dose_mg=dose_mg, unit_volume_ml=unit_volume_ml, unit=unit,
            unit_price_cents=None if unit_price_cents is None else round(unit_price_cents, 4),
            is_cheapest=id_ in standings and standings[id_] is None, cheaper_at=standings.get(id_),
        ))

    return [
        Store(id=id_, name=name, discount_text=discount_text, items=items_by_store.get(id_, []))
        for id_, name, discount_text in store_rows
    ]


class NewItem(BaseModel):
    country: Literal["CA", "US"]
    store: str = Field(min_length=1, max_length=100)  # an existing store's name, or a new one to create
    name: str = Field(min_length=1, max_length=200)  # the receipt's printed text
    # What the person calls it, always given: every display name is saved paired with the receipt name it came from
    display_name: str = Field(min_length=1, max_length=200)
    price_cents: int = Field(gt=0, le=100_000_000)
    item_count: int | None = Field(default=None, gt=0, le=1_000_000)  # how many items are in the pack, e.g. 24 buns
    # Sizes have a minimum because a tiny one makes the unit price overflow to infinity, which comes back as null
    weight_g: float | None = Field(default=None, ge=0.001, allow_inf_nan=False)  # total weight of the pack
    volume_ml: float | None = Field(default=None, ge=0.001, allow_inf_nan=False)  # total volume of the pack
    purchased_on: date | None = None  # from the receipt, add_item turns away an item that has none
    # (only an item with an item_code, or gas, goes in the history)
    brand: str | None = Field(default=None, max_length=100)
    item_code: str | None = Field(default=None, max_length=40)  # the store's product code from the receipt line
    fuel_type: str | None = Field(default=None, max_length=40)  # what the fuel is on a gas receipt, as printed
    # the dose on a single capsule/tablet, empty when not applicable
    dose_mg: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    # the volume of a single can or bottle, empty when not applicable
    unit_volume_ml: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    from_lookup: bool = False  # the review page filled this item in from Open Food Facts, only logged
    # The person picked "unknown" because the size can't be found: saved without one, so its price is still tracked
    # by its code but it's left out of every per-unit comparison until a later save adds the size
    size_unknown: bool = False

    model_config = {"str_strip_whitespace": True}

    @model_validator(mode="after")
    def _needs_a_size(self) -> "NewItem":
        has_size = self.item_count is not None or self.weight_g is not None or self.volume_ml is not None
        # A by-weight item (produce, a bulk bin) has no fixed size at all, the rate is typed into the name
        # instead, same convention ByWeightTable already reads for display (see UNIT_PRICE below).
        if not has_size and not self.size_unknown and not UNIT_PRICE.search(self.name):
            raise ValueError(
                'an item needs a size (item_count, weight_g or volume_ml), or a typed unit price like '
                '"($7.72 per kg)" in the name for a by-weight item with no fixed size'
            )
        return self


class AddedItem(Item):
    store_id: int
    history_only: bool = False  # the receipt is older than the saved item, so it only went into price_history


@app.post("/api/items", status_code=201)
def add_item(new_item: NewItem) -> AddedItem:
    """Add an item with its price to a store, creating the store if it isn't in that country yet.

    The receipt's date is required, and never defaulted to today: a guess would corrupt the price history, and without
    a date there is no telling whether the receipt is older than the saved item and must not overwrite it. With an item
    code (or a fuel type, gas has no code), the price is also recorded in price_history, even when an existing item is
    overwritten. Any other item is saved but not tracked.

    A receipt can be any age. One older than the one the saved item came from is only recorded in price_history, the
    saved price, size and date stay, and `history_only` is true in the response, which still echoes the receipt. An item
    with no item code has no price_history, so for it that receipt is turned away with a 422.
    """
    if new_item.purchased_on is None:
        raise HTTPException(status_code=422, detail="That receipt has no date, add one.")
    if new_item.purchased_on > date.today():
        raise HTTPException(status_code=422, detail="That receipt's date is in the future, check it.")
    purchased_on = new_item.purchased_on.isoformat()
    with closing(connect()) as conn, conn:
        # Take the write lock now, so a second request for the same new store or item waits here and then finds the
        # row this one saved, instead of both seeing nothing and the second insert failing
        conn.execute("BEGIN IMMEDIATE")
        # Logged next to what was saved, so how often Open Food Facts filled an item, and how often it was wrong, can
        # be read from activity.log
        lookup_fields: dict[str, object] = {}
        if new_item.from_lookup:
            looked_up = conn.execute(
                "SELECT name, brand, quantity FROM barcode_lookups WHERE barcode = ?",
                (_barcode_of(new_item.item_code or ""),),
            ).fetchone()
            lookup_fields = {
                "from_lookup": True,
                "lookup": dict(zip(("name", "brand", "quantity"), looked_up)) if looked_up else None,
            }
        # Capitals don't matter in a store name, accented ones included. SQLite's lower() only folds plain letters, so
        # ÉPICERIE would not match Épicerie and a second store would be made, hence the comparison in Python
        saved_stores = conn.execute(
            "SELECT id, name FROM stores WHERE country = ? ORDER BY id", (new_item.country,)
        ).fetchall()
        store_id = next(
            (saved_id for saved_id, saved_name in saved_stores if saved_name.casefold() == new_item.store.casefold()),
            None,
        )
        if store_id is None:
            store_id = conn.execute(
                "INSERT INTO stores (name, country) VALUES (?, ?)", (new_item.store, new_item.country)
            ).lastrowid
        # Capitals don't matter in a brand, so one that matches a saved brand ignoring case takes the saved spelling
        # (the first one saved wins), keeping Arm&Hammer and arm&hammer as one brand
        brand = new_item.brand
        if brand:
            brand = next(
                (saved for (saved,) in conn.execute("SELECT brand FROM items WHERE brand IS NOT NULL ORDER BY id")
                 if saved.casefold() == brand.casefold()),
                brand,
            )
        values = (new_item.name, new_item.display_name, new_item.price_cents, new_item.item_count, new_item.weight_g,
                  new_item.volume_ml, purchased_on, brand, new_item.item_code, new_item.fuel_type, new_item.dose_mg,
                  new_item.unit_volume_ml)
        existing_columns = (
            "id, name, display_name, price_cents, item_count, weight_g, volume_ml, brand, fuel_type, dose_mg, "
            "unit_volume_ml, purchased_on"
        )
        existing = None
        if new_item.item_code:
            # A code the store already has means the same product at a new price, so overwrite that row. A line with
            # a code matches nothing else: a saved row without a code stays as it is
            existing = conn.execute(
                f"SELECT {existing_columns} FROM items WHERE store_id = ? AND item_code = ?",
                (store_id, new_item.item_code),
            ).fetchone()
        elif not new_item.fuel_type:
            # No code to go by (the receipt reader missed it, or this store never prints one): the name is always the
            # receipt's own printed text now (see ReceiptReview's toRow), not a reworded or generalized one, so a
            # near-identical name at this store (tolerating OCR noise, not requiring an exact match) with the same
            # size means a repeat of the same product. A different size is a different pack, so it gets its own row.
            # Only rows without a code are compared, a line without a code never overwrites a coded row, that would
            # wipe its code. (Gas has no code by design, every fill-up is its own row even if the grade repeats.)
            candidates = conn.execute(
                f"SELECT {existing_columns} FROM items WHERE store_id = ? AND (item_code IS NULL OR item_code = '')",
                (store_id,),
            ).fetchall()
            # Strip the typed unit price (e.g. "($2.00 per kg)") before comparing: for a by-weight item it's the
            # only thing that changes between purchases, and a big swing in it shouldn't make the same product
            # look like a different one. A by-weight item has no size, so it matches on its name alone.
            new_name = UNIT_PRICE.sub(" ", new_item.name).lower()
            new_amounts = _amounts_of(new_item.name, new_item.item_count, new_item.weight_g, new_item.volume_ml)
            existing = next(
                (row for row in candidates
                 if difflib.SequenceMatcher(None, new_name, UNIT_PRICE.sub(" ", row[1]).lower()).ratio()
                 >= DUPLICATE_NAME_SIMILARITY
                 and _same_sizes(_amounts_of(row[1], row[4], row[5], row[6]), new_amounts)),
                None,
            )
        # Dates are ISO strings, so comparing them as text orders them by day
        older_receipt = bool(existing and existing[-1] and purchased_on < existing[-1])
        # Only an item with a code is tracked (name and price are always there), plus gas, which has none by design
        tracked = bool(new_item.item_code or new_item.fuel_type)
        if older_receipt and not tracked:
            raise HTTPException(
                status_code=422,
                detail="That receipt is older than the saved one, and an item with no item code isn't tracked, "
                "so it can't be added.",
            )
        if existing:
            _reject_a_size_typo(existing, new_item)
            item_id = existing[0]
            if not older_receipt:
                conn.execute(
                    "UPDATE items SET name = ?, display_name = ?, price_cents = ?, item_count = ?, weight_g = ?, "
                    "volume_ml = ?, purchased_on = ?, brand = ?, item_code = ?, fuel_type = ?, "
                    "dose_mg = ?, "
                    "unit_volume_ml = ? WHERE id = ?",
                    (*values, item_id),
                )
        else:
            item_id = conn.execute(
                "INSERT INTO items (name, display_name, price_cents, item_count, weight_g, volume_ml, purchased_on, "
                "brand, item_code, fuel_type, dose_mg, unit_volume_ml, store_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, store_id),
            ).lastrowid
        # The same item, price and date again is the same receipt sent twice (a double click, a retry), so it is not
        # recorded a second time
        if tracked:
            tracked_cents = _tracked_price_cents(new_item)
            conn.execute(
                "INSERT INTO price_history (item_id, item_code, price_cents, purchased_on) "
                "SELECT ?, ?, ?, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM price_history WHERE item_id = ? AND price_cents = ? AND purchased_on = ?)",
                (item_id, new_item.item_code, tracked_cents, purchased_on,
                 item_id, tracked_cents, purchased_on),
            )

    if older_receipt:
        log_activity("older_receipt", store=new_item.store, country=new_item.country, item_id=item_id,
                      item_code=new_item.item_code, price_cents=new_item.price_cents, purchased_on=purchased_on,
                      saved_purchased_on=existing[-1])
    elif existing:
        old_fields = dict(zip(
            ("name", "display_name", "price_cents", "item_count", "weight_g", "volume_ml", "brand", "fuel_type",
             "dose_mg", "unit_volume_ml"),
            existing[1:-1],
        ))
        new_fields = {
            "name": new_item.name, "display_name": new_item.display_name, "price_cents": new_item.price_cents,
            "item_count": new_item.item_count, "weight_g": new_item.weight_g, "volume_ml": new_item.volume_ml,
            "brand": brand, "fuel_type": new_item.fuel_type, "dose_mg": new_item.dose_mg,
            "unit_volume_ml": new_item.unit_volume_ml,
        }
        changes = {field: {"old": old, "new": new_fields[field]}
                   for field, old in old_fields.items() if old != new_fields[field]}
        log_activity("overwrite", store=new_item.store, country=new_item.country, item_id=item_id,
                      item_code=new_item.item_code, changes=changes, **lookup_fields)
    else:
        log_activity("insert", store=new_item.store, country=new_item.country, item_id=item_id,
                      name=new_item.name, display_name=new_item.display_name, price_cents=new_item.price_cents,
                      item_count=new_item.item_count, weight_g=new_item.weight_g, volume_ml=new_item.volume_ml,
                      brand=brand,
                      item_code=new_item.item_code, fuel_type=new_item.fuel_type, dose_mg=new_item.dose_mg,
                      unit_volume_ml=new_item.unit_volume_ml, **lookup_fields)

    return AddedItem(
        id=item_id, store_id=store_id, name=new_item.name, display_name=new_item.display_name,
        price_cents=new_item.price_cents, rating=None, item_count=new_item.item_count, weight_g=new_item.weight_g,
        volume_ml=new_item.volume_ml, purchased_on=purchased_on, brand=brand, item_code=new_item.item_code,
        fuel_type=new_item.fuel_type, dose_mg=new_item.dose_mg, unit_volume_ml=new_item.unit_volume_ml,
        history_only=older_receipt,
    )


@app.delete("/api/items/{item_id}", status_code=204)
def delete_item(item_id: Annotated[int, Path(le=9223372036854775807)]) -> None:
    """Delete an item and its price history, e.g. one added by mistake."""
    with closing(connect()) as conn, conn:
        item = conn.execute(
            "SELECT i.name, i.price_cents, s.name FROM items i JOIN stores s ON s.id = i.store_id WHERE i.id = ?",
            (item_id,),
        ).fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="No item with that id.")
        conn.execute("DELETE FROM price_history WHERE item_id = ?", (item_id,))
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))

    name, price_cents, store = item
    log_activity("delete", item_id=item_id, name=name, price_cents=price_cents, store=store)


def _receipt_error(status_code: int, detail: str, **fields: object) -> HTTPException:
    """The error a turned-away receipt gets, logged as receipt_failed first so a read that never gave a result
    still shows in activity.log. `error` is the exception text, for a 502 it holds the model's whole reply."""
    log_activity("receipt_failed", status=status_code, reason=detail, model=RECEIPT_MODEL, **fields)
    return HTTPException(status_code=status_code, detail=detail)


async def _read_limited_body(request: Request, media_type: str, filename: str | None) -> bytes:
    """The request body, giving up with a 413 as soon as it passes MAX_RECEIPT_BYTES instead of buffering all of it."""
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_RECEIPT_BYTES:
            raise _receipt_error(
                413, "That image is over 10 MB.", media_type=media_type, filename=filename, image_bytes=size
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _check_image(image: bytes, media_type: str, filename: str | None) -> None:
    """Make sure the bytes are a readable image and not too many pixels, before OCR and the model get them. A 415
    for anything else and a 413 for a decompression bomb. The format Pillow finds isn't compared to the content type,
    a phone's JPEG can come back as MPO."""
    try:
        with Image.open(io.BytesIO(image)) as opened:
            if opened.width * opened.height > MAX_RECEIPT_PIXELS:
                raise _receipt_error(413, "That image has too many pixels.", media_type=media_type,
                                     filename=filename, image_bytes=len(image))
            opened.verify()
    except HTTPException:
        raise
    except Image.DecompressionBombError as e:
        raise _receipt_error(413, "That image has too many pixels.", media_type=media_type, filename=filename,
                             image_bytes=len(image)) from e
    except Exception as e:  # Pillow raises many kinds for a file that isn't a readable image
        raise _receipt_error(415, "That file isn't a readable JPEG or PNG image.", media_type=media_type,
                             filename=filename, image_bytes=len(image), error=str(e)) from e


def _filename_of(request: Request) -> str | None:
    """The uploaded file's name from the X-Filename header (the page percent-encodes it), cut to MAX_FILENAME_LENGTH,
    or None when the header wasn't sent."""
    sent = request.headers.get("x-filename")
    return unquote(sent)[:MAX_FILENAME_LENGTH] if sent else None


@app.post("/api/receipt")
async def read_receipt(request: Request) -> dict:
    """Read a receipt image (the raw JPEG or PNG as the request body) and return the items found on it.

    Nothing is saved. Only one receipt is read at a time, a second one gets 409 instead of queuing.
    """
    media_type = request.headers.get("content-type", "")
    filename = _filename_of(request)
    if media_type not in RECEIPT_MEDIA_TYPES:
        raise _receipt_error(415, "Send a JPEG or PNG image.", media_type=media_type, filename=filename)
    declared_bytes = request.headers.get("content-length", "")
    if declared_bytes.isdigit() and int(declared_bytes) > MAX_RECEIPT_BYTES:
        raise _receipt_error(413, "That image is over 10 MB.", media_type=media_type, filename=filename,
                             image_bytes=int(declared_bytes))
    if not receipt_lock.acquire(blocking=False):
        raise _receipt_error(409, "Another receipt is being read, try again in a moment.", media_type=media_type,
                             filename=filename)
    try:
        image = await _read_limited_body(request, media_type, filename)
        _check_image(image, media_type, filename)
        started = time.perf_counter()
        result = await asyncio.to_thread(extract_receipt, image, media_type)
        log_activity("receipt_read", store=result.get("store"), store_address=result.get("store_address"),
                      purchase_date=result.get("purchase_date"), items=result.get("items"),
                      dropped_items=result.pop("_dropped_items", None), raw_reply=result.pop("_raw_reply", None),
                      model=RECEIPT_MODEL, seconds=round(time.perf_counter() - started, 1),
                      media_type=media_type, filename=filename, image_bytes=len(image))
        return result
    except requests.exceptions.HTTPError as e:  # Ollama is up but refused, e.g. model not pulled or out of memory
        logger.warning("Ollama answered with an error: %s", e)
        raise _receipt_error(502, "The local model returned an error, check it's pulled and has enough memory.",
                             error=str(e), ollama_reply=e.response.text[:500], media_type=media_type,
                             filename=filename, image_bytes=len(image),
                             seconds=round(time.perf_counter() - started, 1)) from e
    except requests.exceptions.RequestException as e:
        logger.warning("Ollama call failed: %s", e)
        raise _receipt_error(503, "Couldn't reach the local model. Is Ollama running?", error=str(e),
                             media_type=media_type, filename=filename, image_bytes=len(image),
                             seconds=round(time.perf_counter() - started, 1)) from e
    except ValueError as e:
        logger.warning("Receipt read failed: %s", e)
        raise _receipt_error(502, "The model's reply couldn't be read, try again.", error=str(e),
                             media_type=media_type, filename=filename, image_bytes=len(image),
                             seconds=round(time.perf_counter() - started, 1)) from e
    finally:
        receipt_lock.release()


OFF_URL = "https://world.openfoodfacts.org/api/v3/product/{}.json?fields=product_name,brands,quantity"
OFF_USER_AGENT = "price-tracking/1.0 (https://github.com/evanpersinger/price-tracking)"  # they require a contact
OFF_TIMEOUT_SECONDS = 10
OFF_MIN_GAP_SECONDS = 4  # their limit is 15 product reads a minute, and going over can get the IP banned
MAX_PRODUCT_TEXT = 200
BARCODE_BODY = re.compile(r"[0-9]{11,12}")
barcode_lock = threading.Lock()  # one Open Food Facts call at a time, spaced OFF_MIN_GAP_SECONDS apart
_last_barcode_call = 0.0


class BarcodeProduct(BaseModel):
    name: str
    brand: str | None
    quantity: str | None  # as their volunteers typed it, e.g. "125 g" or "12 x 355 ml"


def _barcode_of(code: str) -> str | None:
    """The UPC-A barcode a receipt's item code stands for, or None when it isn't one (Costco's own item numbers).

    Real Canadian Superstore prints the first 11 digits without the check digit, and Walmart prints those 11 with a 0
    where the check digit goes, so the check digit is always worked out again. A valid 12 digit code is unchanged.
    shortcut: 8 and 13 digit barcodes (EAN) aren't looked up, no saved code is one yet, add them when one shows up.
    """
    if not BARCODE_BODY.fullmatch(code):
        return None
    return code[:11] + upc_check_digit(code[:11])


def _product_text(value: object) -> str | None:
    """A text field from Open Food Facts, trimmed and capped, or None for anything empty or not text."""
    return (value.strip()[:MAX_PRODUCT_TEXT] or None) if isinstance(value, str) else None


def _fetch_product(barcode: str) -> tuple[str | None, str | None, str | None]:
    """Name, brand and quantity from Open Food Facts, all None when it doesn't know the barcode. Call under
    barcode_lock. Anything that isn't an answer (down, rate limited, unreadable) is a 503, and isn't cached."""
    global _last_barcode_call
    wait = _last_barcode_call + OFF_MIN_GAP_SECONDS - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_barcode_call = time.monotonic()  # before the call, so a failed one still spaces out the next
    try:
        response = requests.get(OFF_URL.format(barcode), headers={"User-Agent": OFF_USER_AGENT},
                                timeout=OFF_TIMEOUT_SECONDS)
        if response.status_code == 404:
            return None, None, None
        response.raise_for_status()
        product = response.json().get("product")
    except (requests.exceptions.RequestException, ValueError, AttributeError) as e:
        logger.warning("Open Food Facts lookup failed: %s", e)
        raise HTTPException(status_code=503, detail="Couldn't get an answer from Open Food Facts.") from e
    if not isinstance(product, dict):
        return None, None, None
    brands = _product_text(product.get("brands"))
    return (
        _product_text(product.get("product_name")),
        (brands.split(",")[0].strip() or None) if brands else None,  # "Coca-Cola, Coke" lists every brand name
        _product_text(product.get("quantity")),
    )


@app.get("/api/barcode/{code}")
def lookup_barcode(code: Annotated[str, Path(max_length=40)]) -> BarcodeProduct:
    """The product name, brand and package size Open Food Facts has for a receipt's item code, to prefill a review
    row. Every answer is cached in barcode_lookups, misses included, so a code is only sent out once. 404 when the
    code isn't a barcode or the product isn't known, 503 when Open Food Facts didn't answer."""
    barcode = _barcode_of(code)
    if barcode is None:
        raise HTTPException(status_code=404, detail="That code isn't a barcode.")
    with barcode_lock:  # held over the cache check too, so two rows with one code make one call
        with closing(connect()) as conn:
            cached = conn.execute(
                "SELECT name, brand, quantity FROM barcode_lookups WHERE barcode = ?", (barcode,)
            ).fetchone()
        if cached is None:
            cached = _fetch_product(barcode)
            with closing(connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO barcode_lookups (barcode, name, brand, quantity, looked_up_on) VALUES (?, ?, ?, ?, ?)",
                    (barcode, *cached, date.today().isoformat()),
                )
            log_activity("barcode_lookup", barcode=barcode, found=cached[0] is not None)

    name, brand, quantity = cached
    if name is None:
        raise HTTPException(status_code=404, detail="Open Food Facts doesn't know that product.")
    return BarcodeProduct(name=name, brand=brand, quantity=quantity)


# Item matching
UNIT_PRICE = re.compile(r"\([^()]*\$[^()]*\)")  # e.g. "($0.57 per pill)", worked out from the price
WEIGHT_RATE = re.compile(r"\(\s*\$(\d+(?:\.\d+)?)\s*per\s*(\d+(?:\.\d+)?)?\s*([a-z]+)\s*\)")  # "($7.72 per kg)"
AMOUNT = re.compile(r"\(\s*(\d+(?:\.\d+)?)\s*([a-z]+)\s*\)")  # a bracket that is just a number and a unit
NUMBER = re.compile(r"\d+(?:\.\d+)?")
SIMILARITY = 0.85  # how alike two names' words must be to count as the same item, 1.0 is identical
# A stricter bar than SIMILARITY above: this one decides whether a new item overwrites an existing row (so a
# false match loses data) rather than just grouping two offers for display, and it's paired with a size
# match (see add_item), so this only needs to tolerate OCR noise, not genuinely different wording.
DUPLICATE_NAME_SIMILARITY = 0.9
SIZE_TOLERANCE = 0.02  # 1lb (453.6g) and 454g are the same amount
MAX_PRICE_RATIO = 2  # two stores' prices for one item further apart than this means it is most likely not the same item
MAX_UNIT_PRICE_SWING = 5  # a new size can make a saved item this many times dearer or cheaper per unit, more is a typo
SWING_KINDS = ("weight", "volume", "count")  # in the order they are compared, finest first
WEIGHT_G = {"g": 1, "kg": 1000, "lb": 453.592, "lbs": 453.592, "oz": 28.3495}
VOLUME_ML = {"ml": 1, "l": 1000, "lt": 1000}
FLUID_OZ_ML = 29.5735
PER_UNIT = {"count": "each", "weight": "g", "volume": "ml"}  # what offers are compared on, in order of preference


class Offer(NamedTuple):
    id: int
    store_id: int
    store_name: str
    name: str
    price_cents: int
    words: str  # the name without its sizes, lowercase
    amounts: dict[str, float]  # count, weight in g and volume in ml, whichever the item has, empty if none
    item_count: int | None  # the sizes as typed into the add form, passed on so the UI can show them
    weight_g: float | None
    volume_ml: float | None
    brand: str | None
    item_code: str | None
    dose_mg: float | None
    display_name: str | None


class Winner(NamedTuple):
    offer: Offer
    other_stores: int
    unit: str
    unit_price_cents: float


def _to_amount(number: float, unit: str, has_volume: bool) -> tuple[str, float] | None:
    """(kind, amount) for a number and unit, weights in grams and volumes in ml, None for any other unit."""
    if unit == "x":
        return "count", number
    if unit == "oz" and has_volume:  # "(709ml) (24oz)", the oz is fluid ounces
        return "volume", number * FLUID_OZ_ML
    if unit in WEIGHT_G:
        return "weight", number * WEIGHT_G[unit]
    if unit in VOLUME_ML:
        return "volume", number * VOLUME_ML[unit]
    return None


def _split_name(name: str) -> tuple[str, dict[str, float]]:
    """A name's words and the amounts written in it, ignoring case and the typed unit price.

    A bracket that isn't a plain number and unit, like "(250mg per)", stays in the words.
    """
    text = UNIT_PRICE.sub(" ", name).lower()
    matches = list(AMOUNT.finditer(text))
    has_volume = any(match.group(2) in VOLUME_ML for match in matches)

    amounts: dict[str, float] = {}
    for match in matches:
        found = _to_amount(float(match.group(1)), match.group(2), has_volume)
        if found:
            if found[1] > 0:  # a zero size like (0g) is dropped, it would divide the price by zero
                amounts.setdefault(*found)  # an amount written twice, like (454g) (1lb), keeps the first
            text = text.replace(match.group(0), " ", 1)
    return " ".join(text.split()), amounts


def _effective_amounts(
    item_count: int | None, weight_g: float | None, volume_ml: float | None, text_amounts: dict[str, float]
) -> dict[str, float]:
    """The size typed into item_count/weight_g/volume_ml, or the size written in the name when those are all empty."""
    typed = {
        kind: amount
        for kind, amount in (("count", item_count), ("weight", weight_g), ("volume", volume_ml))
        if amount
    }
    return typed or text_amounts


def _amounts_of(name: str, item_count: int | None, weight_g: float | None, volume_ml: float | None) -> dict[str, float]:
    """An item's amounts from its size fields, or from the size written in its name when those are all empty."""
    return _effective_amounts(item_count, weight_g, volume_ml, _split_name(name)[1])


def _make_offers(rows: list[tuple]) -> list[Offer]:
    """Offers from (id, store id, store name, name, price_cents, item_count, weight_g, volume_ml, brand, item_code,
    dose_mg, display_name) rows."""
    offers = []
    for (item_id, store_id, store_name, name, price_cents, item_count, weight_g, volume_ml, brand, item_code,
         dose_mg, display_name) in rows:
        words, text_amounts = _split_name(name)
        amounts = _effective_amounts(item_count, weight_g, volume_ml, text_amounts)
        offers.append(Offer(
            item_id, store_id, store_name, name, price_cents, words, amounts, item_count, weight_g,
            volume_ml, brand, item_code, dose_mg, display_name,
        ))
    return offers


def _same_sizes(a: dict[str, float], b: dict[str, float]) -> bool:
    return a.keys() == b.keys() and all(abs(a[kind] - b[kind]) <= SIZE_TOLERANCE * max(a[kind], b[kind]) for kind in a)


def _same_words(a: str, b: str) -> bool:
    """Whether two names' words are alike enough to be the same item.

    The numbers in them (a percent, a dose, a strength) must be identical, a single digit makes "milk 2%" and
    "milk 1%" different products. Only the rest of the words are compared loosely.
    """
    if NUMBER.findall(a) != NUMBER.findall(b):
        return False
    matcher = difflib.SequenceMatcher(None, NUMBER.sub("", a), NUMBER.sub("", b))
    # The two quick checks are upper bounds on ratio(), so a pair that fails either can't pass the full compare
    if matcher.real_quick_ratio() < SIMILARITY or matcher.quick_ratio() < SIMILARITY:
        return False
    return matcher.ratio() >= SIMILARITY


def _group_items(offers: list[Offer]) -> list[list[Offer]]:
    """Group offers into items by their words, keeping only the cheapest offer per store and size."""
    groups: list[list[Offer]] = []
    for offer in offers:
        group = next(
            (g for g in groups if any(_same_words(offer.words, member.words) for member in g)),
            None,
        )
        if group is None:
            groups.append([offer])
            continue

        same = next(
            (i for i, other in enumerate(group)
             if other.store_id == offer.store_id and _same_sizes(other.amounts, offer.amounts)),
            None,
        )
        if same is None:
            group.append(offer)
        elif offer.price_cents < group[same].price_cents:
            group[same] = offer
    return groups


def _unit_price(price_cents: int, amounts: dict[str, float]) -> tuple[str, float]:
    """The unit and the price per that unit, from whichever of count, weight or volume the amounts have."""
    kind = next(kind for kind in PER_UNIT if kind in amounts)
    return PER_UNIT[kind], price_cents / amounts[kind]


def _own_unit(offer: Offer) -> tuple[str, float]:
    """An offer's unit and its price per that unit."""
    return _unit_price(offer.price_cents, offer.amounts)


def _item_unit_price(
    name: str, price_cents: int | None, item_count: int | None, weight_g: float | None, volume_ml: float | None
) -> tuple[str, float] | tuple[None, None]:
    """An item's unit and price per that unit, from its size fields or the size written in its name.

    (None, None) when it has no price or no size at all.
    """
    _, text_amounts = _split_name(name)
    amounts = _effective_amounts(item_count, weight_g, volume_ml, text_amounts)
    if price_cents is None or not amounts:
        return None, None
    return _unit_price(price_cents, amounts)


def _reject_a_size_typo(saved: tuple, new_item: NewItem) -> None:
    """Reject a new size that swings a saved item's price per unit by more than MAX_UNIT_PRICE_SWING either way.

    The price comes off the receipt, so a swing means the typed size or unit is wrong (500 kg for 500 g). Compared in
    the first of weight, volume and count that both have, so a different pack size at a matching price passes.
    """
    _, saved_name, _, saved_price, saved_count, saved_weight, saved_volume = saved[:7]
    saved_amounts = _amounts_of(saved_name, saved_count, saved_weight, saved_volume)
    new_amounts = _amounts_of(new_item.name, new_item.item_count, new_item.weight_g, new_item.volume_ml)
    kind = next((kind for kind in SWING_KINDS if kind in saved_amounts and kind in new_amounts), None)
    if kind is None or not saved_price:
        return

    swing = (new_item.price_cents / new_amounts[kind]) / (saved_price / saved_amounts[kind])
    if swing > MAX_UNIT_PRICE_SWING or swing < 1 / MAX_UNIT_PRICE_SWING:
        # The count is the only number typed when two items are compared per item, size and amount per unit make up
        # the weight or volume
        detail = "Check your count, it looks off." if kind == "count" else (
            "Check your count, size and amount per unit, they look off."
        )
        raise HTTPException(status_code=422, detail=detail)


def _pick_winners(group: list[Offer]) -> list[Winner]:
    """The cheapest offers for one item.

    Offers are compared on price per item when they have a count, otherwise per gram, then per ml. The first of
    those that two or more stores share is used, and an offer that can't be compared that way is kept as the only
    one of its kind.
    """
    for kind, unit in PER_UNIT.items():
        comparable = [offer for offer in group if kind in offer.amounts]
        if len({offer.store_id for offer in comparable}) < 2:
            continue

        cheapest_per_store: dict[int, tuple[float, Offer]] = {}
        for offer in comparable:
            price = offer.price_cents / offer.amounts[kind]
            if offer.store_id not in cheapest_per_store or price < cheapest_per_store[offer.store_id][0]:
                cheapest_per_store[offer.store_id] = (price, offer)

        lowest = min(price for price, _ in cheapest_per_store.values())
        winners = [
            Winner(offer, len(cheapest_per_store) - 1, unit, price)
            for price, offer in cheapest_per_store.values()
            if math.isclose(price, lowest, rel_tol=1e-9)
        ]
        alone = [Winner(offer, 0, *_own_unit(offer)) for offer in group if kind not in offer.amounts]
        return winners + alone

    return [Winner(offer, 0, *_own_unit(offer)) for offer in group]


def _sized_offers(country: str) -> list[Offer]:
    """Every priced grocery item in a country's stores that has a size, in `ITEM_ORDER`.

    Gas (anything with a fuel_type) is left out, it is compared on its own Gas Prices page and not per item.
    """
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT i.id, i.store_id, s.name, i.name, i.price_cents, i.item_count, i.weight_g, i.volume_ml, i.brand, "
            "i.item_code, i.dose_mg, i.display_name FROM items i JOIN stores s ON s.id = i.store_id "
            f"WHERE s.country = ? AND i.price_cents IS NOT NULL AND i.fuel_type IS NULL ORDER BY {ITEM_ORDER}",
            (country,),
        ).fetchall()
    return [offer for offer in _make_offers(rows) if offer.amounts]


class WeightOffer(NamedTuple):
    id: int
    store_id: int
    store_name: str
    name: str
    display_name: str | None
    brand: str | None
    item_code: str | None
    words: str  # the name without its typed rate, lowercase
    cents_per_kg: float


def _cents_per_kg(name: str) -> float | None:
    """What a kg costs, in cents, from a typed rate like "($7.72 per kg)" or "($0.90 per 100g)", else None."""
    match = WEIGHT_RATE.search(name.lower())
    if not match:
        return None
    dollars, quantity, unit = match.groups()
    if unit not in WEIGHT_G:
        return None
    grams = float(quantity or 1) * WEIGHT_G[unit]
    if grams == 0:
        return None
    return float(dollars) * 100 / grams * 1000


def _tracked_price_cents(item: NewItem) -> int:
    """What price_history records for a purchase: the price paid, except for a by-weight item (no size, a typed rate
    like "($7.72 per kg)"), which records its rate per kg, since what was paid depends on how much was bought."""
    rate = _cents_per_kg(item.name)
    if rate and not _amounts_of(item.name, item.item_count, item.weight_g, item.volume_ml):
        return round(rate)
    return item.price_cents


def _weight_offers(country: str) -> list[WeightOffer]:
    """Every grocery item in a country's stores that has no size but a typed rate per weight, in `ITEM_ORDER`.

    That's produce and bulk bins ("Oranges ($5.50 per kg)"). The rate is what gets compared, so the price can be empty.
    """
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT i.id, i.store_id, s.name, i.name, i.display_name, i.brand, i.item_code, i.item_count, i.weight_g, "
            "i.volume_ml FROM items i JOIN stores s ON s.id = i.store_id "
            f"WHERE s.country = ? AND i.fuel_type IS NULL ORDER BY {ITEM_ORDER}",
            (country,),
        ).fetchall()

    offers = []
    for item_id, store_id, store_name, name, display_name, brand, item_code, item_count, weight_g, volume_ml in rows:
        words, text_amounts = _split_name(name)
        cents_per_kg = _cents_per_kg(name)
        if cents_per_kg is None or _effective_amounts(item_count, weight_g, volume_ml, text_amounts):
            continue
        offers.append(WeightOffer(
            item_id, store_id, store_name, name, display_name, brand, item_code, words, cents_per_kg,
        ))
    return offers


def _cheapest_by_weight(offers: list[WeightOffer]) -> list[tuple[WeightOffer, int]]:
    """The cheapest store's offer for each item, with how many other stores sell it. A tie keeps every tied store."""
    groups: list[list[WeightOffer]] = []  # one offer per store, its cheapest
    for offer in offers:
        group = next(
            (g for g in groups if any(_same_words(offer.words, member.words) for member in g)),
            None,
        )
        if group is None:
            groups.append([offer])
            continue

        same = next((i for i, other in enumerate(group) if other.store_id == offer.store_id), None)
        if same is None:
            group.append(offer)
        elif offer.cents_per_kg < group[same].cents_per_kg:
            group[same] = offer

    winners = []
    for group in groups:
        lowest = min(offer.cents_per_kg for offer in group)
        winners += [
            (offer, len(group) - 1) for offer in group if math.isclose(offer.cents_per_kg, lowest, rel_tol=1e-9)
        ]
    return winners


def _real_brand(offer: Offer) -> str | None:
    """The offer's brand as lowercase letters and digits, so "Arm & Hammer" and "Arm&Hammer" match. None when it has
    no brand or is "No Brand"."""
    brand = re.sub(r"[^a-z0-9]+", "", (offer.brand or "").lower())
    return None if brand in ("", "nobrand") else brand


def _created_name(offer: Offer | WeightOffer) -> str | None:
    """The name a person gave the item, lowercase and without its sizes. None for an item with only the receipt's text.

    That is the display name, or the name of an imported item, which was typed by hand and has no item code. An item
    from a receipt with no display name has nothing but the printed text, like "CHKN STRIPS", no name to match on.
    """
    if offer.display_name:
        return _split_name(offer.display_name)[0]
    return None if offer.item_code else offer.words


def _compare_across_stores[T: (Offer, WeightOffer)](
    offers: list[T],
    group_key: Callable[[T], str | None],
    same_size: Callable[[T, T], bool],
    cost: Callable[[T], float],
) -> dict[int, CheaperAt | None]:
    """How each item that another store also sells compares with those stores: None when it is the cheapest (or tied),
    else where it is cheaper. An item no other store sells is left out.

    Much stricter than the matching the Cheapest page does, since a wrong "cheaper at" is worse than none. Two offers
    are the same item only when they are at different stores, have the same group_key (the brand), `same_size`, alike
    created names, and costs no more than MAX_PRICE_RATIO apart. A group_key of None leaves the offer out. The cost is
    what they are compared on, which only works because the sizes are the same (or a rate stands in for the size).
    """
    groups: dict[str, list[tuple[T, str]]] = {}
    for offer in offers:
        key, name = group_key(offer), _created_name(offer)
        if key and name:
            groups.setdefault(key, []).append((offer, name))

    same_item_elsewhere: dict[int, list[T]] = {}
    repeats: set[int] = set()  # a store can have the same item twice, only its cheaper row counts for that store
    for candidates in groups.values():
        for (a, a_name), (b, b_name) in combinations(candidates, 2):
            if not (same_size(a, b) and _same_words(a_name, b_name)):
                continue
            if a.store_id == b.store_id:
                repeats.add(max(a, b, key=lambda offer: (cost(offer), offer.id)).id)
            elif max(cost(a), cost(b)) <= MAX_PRICE_RATIO * min(cost(a), cost(b)):
                same_item_elsewhere.setdefault(a.id, []).append(b)
                same_item_elsewhere.setdefault(b.id, []).append(a)

    standings: dict[int, CheaperAt | None] = {}
    for offer in offers:
        others = [other for other in same_item_elsewhere.get(offer.id, []) if other.id not in repeats]
        if offer.id in repeats or not others:
            continue
        cheapest = min(others, key=lambda other: (cost(other), other.store_name))
        if cost(offer) <= cost(cheapest) or math.isclose(cost(offer), cost(cheapest), rel_tol=1e-9):
            standings[offer.id] = None
        else:
            percent = max(1, round(100 * (cost(offer) - cost(cheapest)) / cost(offer)))
            standings[offer.id] = CheaperAt(store=cheapest.store_name, percent=percent)
    return standings


def _compare_sized(offers: list[Offer]) -> dict[int, CheaperAt | None]:
    """Items with a size: the same real brand and the same size, compared on the shelf price."""
    return _compare_across_stores(
        offers, _real_brand, lambda a, b: _same_sizes(a.amounts, b.amounts), lambda offer: offer.price_cents
    )


def _compare_by_weight(offers: list[WeightOffer]) -> dict[int, CheaperAt | None]:
    """Produce and bulk bins: no brand, since they all print "No Brand", and no size, so the rate per kg stands in for
    the size and is what they are compared on. That leaves the name and MAX_PRICE_RATIO to say it is the same item."""
    return _compare_across_stores(
        offers, lambda offer: "by weight", lambda a, b: True, lambda offer: offer.cents_per_kg
    )


class CheapestItem(BaseModel):
    id: int
    name: str
    display_name: str | None
    price_cents: int
    other_stores: int  # how many other stores sell this item, 0 means it was only found here
    unit: Literal["each", "g", "ml"]  # what unit_price_cents is per
    unit_price_cents: float
    item_count: int | None
    weight_g: float | None
    volume_ml: float | None
    brand: str | None
    item_code: str | None
    dose_mg: float | None


class CheapestByWeightItem(BaseModel):
    id: int
    name: str
    display_name: str | None
    brand: str | None
    item_code: str | None
    other_stores: int  # how many other stores sell this item, 0 means it was only found here
    price_per_kg_cents: float  # what a kg costs, whatever the rate was typed in (per 100g, per lb)


class CheapestStore(BaseModel):
    id: int
    name: str
    items: list[CheapestItem]
    by_weight: list[CheapestByWeightItem]  # the items with no size, priced by weight, that it sells cheapest


@app.get("/api/cheapest")
def list_cheapest(country: Literal["CA", "US"]) -> list[CheapestStore]:
    """Each store with the items it sells cheapest, matching the same item across stores.

    Names match when their words are alike enough, so case, small typos and the typed unit price don't matter.
    Offers are then compared on unit price (per item if there's a count, else per gram, else per ml), so a 24-pack
    and an 8-pack can be compared, and 1lb counts the same as 454g. The size comes from item_count, weight_g and
    volume_ml, or from the name when those are empty. An item sold at one store only counts as cheapest there,
    ties list it under every tied store, and items with no price or no size are left out.

    An item with no size but a typed rate per weight (produce, a bulk bin: "($7.72 per kg)") is compared on price
    per kg instead, whatever weight the rate was typed per, and goes in by_weight.
    """
    cheapest: dict[int, CheapestStore] = {}

    def store_for(store_id: int, store_name: str) -> CheapestStore:
        return cheapest.setdefault(store_id, CheapestStore(id=store_id, name=store_name, items=[], by_weight=[]))

    for group in _group_items(_sized_offers(country)):
        for winner in _pick_winners(group):
            offer = winner.offer
            store_for(offer.store_id, offer.store_name).items.append(CheapestItem(
                id=offer.id, name=offer.name, display_name=offer.display_name, price_cents=offer.price_cents,
                other_stores=winner.other_stores, unit=winner.unit, unit_price_cents=round(winner.unit_price_cents, 4),
                item_count=offer.item_count, weight_g=offer.weight_g, volume_ml=offer.volume_ml, brand=offer.brand,
                item_code=offer.item_code, dose_mg=offer.dose_mg,
            ))

    for offer, other_stores in _cheapest_by_weight(_weight_offers(country)):
        store_for(offer.store_id, offer.store_name).by_weight.append(CheapestByWeightItem(
            id=offer.id, name=offer.name, display_name=offer.display_name, brand=offer.brand,
            item_code=offer.item_code, other_stores=other_stores, price_per_kg_cents=round(offer.cents_per_kg, 4),
        ))

    for store in cheapest.values():
        store.items.sort(key=lambda item: item.id)  # back into the order they were added
        store.by_weight.sort(key=lambda item: item.id)
    return [cheapest[store_id] for store_id in sorted(cheapest)]


class HistoryEntry(BaseModel):
    id: int
    item_id: int
    store_id: int
    store_name: str
    item_name: str  # the item's name now, an item that was overwritten keeps its history under the newest name
    display_name: str | None  # the item's display name now, empty for an imported item
    item_code: str | None  # the code saved with this purchase, empty for gas
    brand: str | None
    fuel_type: str | None
    item_count: int | None
    weight_g: float | None
    volume_ml: float | None
    price_cents: int  # what it cost on that day
    purchased_on: str


@app.get("/api/history")
def list_history(country: Literal["CA", "US"]) -> list[HistoryEntry]:
    """Every recorded purchase in a country's stores, newest first, from the price_history table."""
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT h.id, h.item_id, s.id, s.name, i.name, i.display_name, h.item_code, i.brand, i.fuel_type, "
            "i.item_count, i.weight_g, i.volume_ml, h.price_cents, h.purchased_on FROM price_history h "
            "JOIN items i ON i.id = h.item_id JOIN stores s ON s.id = i.store_id WHERE s.country = ? "
            "ORDER BY h.purchased_on DESC, h.id DESC",
            (country,),
        ).fetchall()
    return [
        HistoryEntry(
            id=id_, item_id=item_id, store_id=store_id, store_name=store_name, item_name=item_name,
            display_name=display_name, item_code=item_code, brand=brand, fuel_type=fuel_type, item_count=item_count,
            weight_g=weight_g, volume_ml=volume_ml, price_cents=price_cents, purchased_on=purchased_on,
        )
        for (id_, item_id, store_id, store_name, item_name, display_name, item_code, brand, fuel_type, item_count,
             weight_g, volume_ml, price_cents, purchased_on) in rows
    ]


class SearchOffer(BaseModel):
    id: int
    store_id: int
    store_name: str
    name: str
    display_name: str | None
    price_cents: int  # what this store sells it for
    unit_price_cents: float  # per the unit of the list it is in
    item_count: int | None
    weight_g: float | None
    volume_ml: float | None
    brand: str | None
    item_code: str | None
    dose_mg: float | None


class SearchList(BaseModel):
    unit: Literal["each", "g", "ml"]  # what unit_price_cents is per for every offer in this list
    offers: list[SearchOffer]  # cheapest first


def _search_offer(offer: Offer, unit_price_cents: float) -> SearchOffer:
    return SearchOffer(
        id=offer.id, store_id=offer.store_id, store_name=offer.store_name, name=offer.name,
        display_name=offer.display_name, price_cents=offer.price_cents, unit_price_cents=round(unit_price_cents, 4),
        item_count=offer.item_count,
        weight_g=offer.weight_g, volume_ml=offer.volume_ml, brand=offer.brand, item_code=offer.item_code,
        dose_mg=offer.dose_mg,
    )


@app.get("/api/search")
def search_items(country: Literal["CA", "US"], q: str = Query(min_length=1)) -> list[SearchList]:
    """What every store sells an item for, cheapest first, for every item whose name has a word starting with each
    word in q. The receipt name and the display name both count.

    Offers are ranked on their own unit price, per item if they have a count, else per gram, else per ml. Each unit
    gets its own list because they can't be ranked against each other. A store that has the same item and size more
    than once only counts at its cheapest. Case doesn't matter, and items with no price or no size are left out.
    More optional arguments, like a brand or a store, can be added next to q later.
    """
    terms = q.lower().split()
    if not terms:
        return []
    # a term has to start a word, so "chick" finds chicken but "ham" doesn't find graham
    patterns = [re.compile(r"(?<![a-z0-9])" + re.escape(term)) for term in terms]

    cheapest_repeat: dict[tuple, Offer] = {}
    for offer in _sized_offers(country):
        display_words = (offer.display_name or "").lower()
        if not all(pattern.search(offer.words) or pattern.search(display_words) for pattern in patterns):
            continue
        key = (offer.store_id, offer.words, tuple(sorted(offer.amounts.items())))
        if key not in cheapest_repeat or offer.price_cents < cheapest_repeat[key].price_cents:
            cheapest_repeat[key] = offer

    by_unit: dict[str, list[SearchOffer]] = {unit: [] for unit in PER_UNIT.values()}
    for offer in cheapest_repeat.values():
        unit, unit_price_cents = _own_unit(offer)
        by_unit[unit].append(_search_offer(offer, unit_price_cents))
    return [
        SearchList(unit=unit, offers=sorted(offers, key=lambda found: found.unit_price_cents))
        for unit, offers in by_unit.items()
        if offers
    ]


if __name__ == "__main__":
    backup_database()  # before the first connect(), so the first start of a day also keeps the pre-upgrade file
    uvicorn.run(app, host="127.0.0.1", port=PORT)
