export type Country = 'CA' | 'US'

// Another store that sells the same item for less, and how much less it costs there, in percent
export interface CheaperAt {
  store: string
  percent: number
}

export interface Item {
  id: number
  name: string // the receipt's printed text for an item added from a receipt
  display_name: string | null // what it is called on screen, empty for imported items, which show their name
  price_cents: number | null
  rating: number | null
  item_count: number | null
  weight_g: number | null
  volume_ml: number | null
  purchased_on: string | null
  brand: string | null
  item_code: string | null // the product code the store prints on the receipt, empty for imported items
  fuel_type: string | null // what the fuel is on a gas receipt, as printed (Unleaded, 87, Diesel), empty for the rest
  dose_mg: number | null // the dose on a single capsule/tablet, empty for anything not sold that way or dosed in IU
  unit_volume_ml: number | null // the volume of a single can or bottle, empty for anything not sold that way
  unit: 'each' | 'g' | 'ml' | null // what unit_price_cents is per, empty with no price or no size, and for gas
  unit_price_cents: number | null // worked out by the API from the price and the size, in the size fields or the name
  is_cheapest: boolean // another store sells the same item, and this store is the cheapest or tied
  cheaper_at: CheaperAt | null // another store sells the same item for less, empty when none does or none was matched
}

export interface Store {
  id: number
  name: string
  discount_text: string | null
  items: Item[]
}

export interface CheapestItem {
  id: number
  name: string
  display_name: string | null
  price_cents: number
  other_stores: number // how many other stores sell it, 0 means it was only found here
  unit: 'each' | 'g' | 'ml' // what unit_price_cents is per
  unit_price_cents: number
  item_count: number | null
  weight_g: number | null
  volume_ml: number | null
  brand: string | null
  item_code: string | null
  dose_mg: number | null
}

// An item with no size, priced by weight (produce, a bulk bin), compared across stores on what a kg costs
export interface CheapestByWeightItem {
  id: number
  name: string
  display_name: string | null
  brand: string | null
  item_code: string | null
  other_stores: number // how many other stores sell it, 0 means it was only found here
  price_per_kg_cents: number
}

export interface CheapestStore {
  id: number
  name: string
  items: CheapestItem[]
  by_weight: CheapestByWeightItem[]
}

// One recorded purchase from the price history, newest first from GET /api/history
export interface HistoryEntry {
  id: number
  item_id: number
  store_id: number
  store_name: string
  item_name: string
  display_name: string | null // the item's display name now, empty for an imported item
  item_code: string | null // the code saved with this purchase, empty for gas
  brand: string | null
  fuel_type: string | null
  item_count: number | null
  weight_g: number | null
  volume_ml: number | null
  price_cents: number // what it cost on that day
  purchased_on: string
}

// One store's offer in a search result, price_cents is what that store sells it for
export interface SearchOffer {
  id: number
  store_id: number
  store_name: string
  name: string
  display_name: string | null
  price_cents: number
  unit_price_cents: number // per the unit of the list it is in
  item_count: number | null
  weight_g: number | null
  volume_ml: number | null
  brand: string | null
  item_code: string | null
  dose_mg: number | null
}

// Offers that can be ranked against each other, cheapest first
export interface SearchList {
  unit: 'each' | 'g' | 'ml'
  offers: SearchOffer[]
}

// The body of POST /api/items. A size (item_count, weight_g or volume_ml) is required, at least one of the three,
// unless size_unknown is set.
export interface NewItem {
  country: Country
  store: string
  name: string // the receipt's printed text
  display_name: string // what the person calls it, always given
  price_cents: number
  item_count?: number
  weight_g?: number
  volume_ml?: number
  purchased_on: string // YYYY-MM-DD from the receipt, the server turns away an item without one
  brand?: string
  item_code?: string
  fuel_type?: string
  dose_mg?: number
  unit_volume_ml?: number // the volume of a single can or bottle
  from_lookup?: boolean // filled in from Open Food Facts, only logged by the server
  size_unknown?: boolean // picked "unknown" because the size can't be found, saved without one
}

// What POST /api/items sends back, only the part the review page uses
export interface AddedItem {
  history_only: boolean // the receipt is older than the saved item, so it only went into the price history
}

// What GET /api/barcode/{code} returns, from Open Food Facts, crowdsourced so it can be wrong
export interface BarcodeProduct {
  name: string
  brand: string | null
  quantity: string | null // as their volunteers typed it, e.g. "125 g" or "12 x 355 ml"
}

// What POST /api/receipt returns. The fields come straight from the model's reply, so any of them can be missing.
export interface ReceiptItem {
  raw_name: string // exactly as printed on the receipt
  item_name: string // the model's cleaned-up name
  price: number
  category: string | null
  quantity_info?: string | null // a line like "3 @ 2.79" printed under the item, as printed
  fuel_type?: string | null // only on a gas receipt: the grade or fuel as printed
}

export interface ReceiptResult {
  purchase_date: string | null
  store: string | null
  store_address?: string | null // the address printed under the store name, used to guess the country
  items: ReceiptItem[]
}
