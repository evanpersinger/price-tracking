# price-tracking

![Scrolling through each store's items](docs/store_items.gif)

![Adding a receipt: the app reads it and lists the items to review](docs/add_receipt.gif)

Tracks grocery prices per store in Canada and the USA so the same item can be compared across stores. Add items from a receipt photo, read by a local open-source vision model.

## Setup

Needs [uv](https://docs.astral.sh/uv/), Node 22.12 or newer and pnpm (`corepack enable` picks the version in `frontend/package.json`).

```bash
uv sync
cd frontend && pnpm install
```

Receipt reading is open-source only, no paid API keys. It needs [Ollama](https://ollama.com) running with a vision model pulled (`ollama pull <model>`, the app defaults to `qwen3-vl:4b-instruct`). Tesseract (`brew install tesseract` on macOS, `sudo apt install tesseract-ocr` on Debian/Ubuntu) is used to spot gas receipts and crop the background off the photo. Without it every receipt is read as a grocery one, uncropped.

## Try it with demo data

A fresh clone has an empty database, and adding items needs a receipt photo and a local vision model. To see the app with something in it, fill the database with made-up prices first:

```bash
uv run python backend/seed_demo.py
```

It adds three Canadian and three US stores (real store names), about 70 items, price history and a few gas fill-ups. Every item, price and date is invented. It refuses to run if the database already has stores, so it can't touch real data. To keep the demo apart from a database of your own, set `PRICES_DB` to a new file first, for the script and for the API.

## Run it

```bash
uv run python backend/server.py   # API on http://127.0.0.1:8021, restart it after code changes
cd frontend && pnpm dev           # UI on http://localhost:3009, needs the API running
```

Optional environment variables: `PRICES_DB` (path to a different database, handy for testing on a copy), `OLLAMA_HOST`, and `RECEIPT_MODEL` (the model the API reads receipts with, default `qwen3-vl:4b-instruct`).

## Test

The same checks CI runs:

```bash
uv run ruff check
uv run pytest
cd frontend && pnpm lint && pnpm test && pnpm build
```

The tests don't need Ollama or Tesseract.

## How to use it

- `/ca` and `/us`: Store Prices, one store at a time, with a search box.
- `/gas/ca` and `/gas/us`: Gas Prices, each station's fill-ups with the price per litre.
- `/cheapest/ca` and `/cheapest/us`: the cheapest items per store, and a search for what every store sells an item for.
- `/tracking/ca` and `/tracking/us`: Price Tracking, a graph of an item's price at one store over time.
- `/abbreviations`: shorthand used in item names, like `SS` for sesame seed.
- The Add Item button: drop a receipt photo, review and edit what the model read, then save the items.
- Keyboard: `/` puts the cursor in the page's search box, and the left and right arrow keys switch to the previous or next store on Store Prices, Cheapest and Gas. The arrow keys are ignored while you're typing in a box.

## How it works

- **Adding items:** the model reads the receipt and saves nothing until you review it. The Item name box is the item's display name, and the receipt's printed text is saved next to it. One receipt is read at a time.
- **Barcode lookup:** on the review page, an item code the app hasn't seen before is looked up on [Open Food Facts](https://world.openfoodfacts.org) by its barcode, and any still empty name, brand or size box is filled in from it, marked "Filled in from Open Food Facts". This is the one part of the app that sends data off your computer: just the barcode, nothing else from the receipt. Every answer is cached in the database, so a barcode is only sent once. Their data is crowdsourced and can be wrong, so check it before saving. Costco's own item numbers aren't barcodes and are never sent.
- **Cheapest:** each store's items are compared per item, per gram or per ml, and produce or bulk items with no size are compared per kg. The search lists what every store sells an item for, cheapest first.
- **Cheaper elsewhere:** Store Prices says when another store sells the same item for less. It only compares items with the same real brand and size, the rules are in [DATA_CONVENTIONS.md](DATA_CONVENTIONS.md).
- **Price history:** every item saved with a date is also recorded in the price history, which Price Tracking graphs. An item with no item code is matched to its earlier purchases by name. Produce and bulk-bin items, which are priced by weight, record their price per kg instead of the total paid.
- **Size check:** saving an item over one that's already stored is rejected if its price per unit is more than 5 times higher or lower, since that means a typed size is wrong. A first entry has nothing to compare with, so the review page shows the price per 100g, 100ml or item next to Size while you type, which makes a wrong size easy to see before you save.
- **Date check:** a receipt with no date or a date in the future is rejected, since the price history is built on the date. Fix the date on the review page. A receipt can be any age. When the model reads a date in the future, the printed numbers are tried in the other orders, and the one reading that is a real date within the last 30 days is used. A receipt dated before the price already saved for that item only adds to the price history, it never overwrites the saved price, and its row on the review page reads "History only".
- **Data rules:** how item names, brands and unit prices are stored is in [DATA_CONVENTIONS.md](DATA_CONVENTIONS.md).
- **Localhost only:** the API has no login and only answers requests addressed to `127.0.0.1` or `localhost`. Don't expose it on a network.
- **Activity log:** `backend/data/activity.log` records every write, including the receipt text the model read, the store address and the name of the file you uploaded. It moves to `activity.log.1` past 5 MB, so keep it private.
- **Database:** `backend/data/prices.db` is in SQLite's WAL mode, so `prices.db-wal` and `prices.db-shm` sit next to it while the API runs. To copy it by hand, stop the API first or use `sqlite3 prices.db ".backup copy.db"`, since a plain `cp` can miss recent writes.
- **Backups:** the first time the API starts each day (`uv run python backend/server.py`), it copies the database and the activity log into `backend/data/backups/` as `prices-YYYY-MM-DD.db` and `activity-YYYY-MM-DD.log`, readable only by you. Nothing deletes old backups. If the copy fails, a warning is logged and the API still starts.

## License

MIT, see [LICENSE](LICENSE). Store logos belong to their respective owners and are not covered by this license. Product data from the barcode lookup comes from [Open Food Facts](https://world.openfoodfacts.org), available under the [Open Database License](https://opendatacommons.org/licenses/odbl/1-0/).
