import { useEffect, useRef, useState } from 'react'
import { addItem, lookupBarcode } from './api.ts'
import { findBrandInName, findClosestBrand, isOldSpice, isSoda } from './brands.ts'
import { COUNTRIES } from './countries.ts'
import { dedupeExact } from './dedupeExact.ts'
import { looksMisread, splitItemCode } from './itemCode.ts'
import { fixItemWords } from './itemWords.ts'
import { guessCountry } from './guessCountry.ts'
import { pricePerLitre } from './fuel.ts'
import { previewUnitPrice } from './format.ts'
import { findKnownItem, isKirklandSignature } from './knownItems.ts'
import { matchSavedStore } from './matchSavedStore.ts'
import { litresIn, priceOfOne, readQuantity } from './quantityInfo.ts'
import { sizeInName } from './sizeInName.ts'
import { typicalSize } from './typicalSize.ts'
import { useLoad } from './useLoad.ts'
import type { BarcodeProduct, Country, Item, NewItem, ReceiptItem, ReceiptResult, Store } from './types.ts'

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/
const NO_BRAND = 'No Brand' // what a blank brand is saved as, see DATA_CONVENTIONS.md

interface Props {
  result: ReceiptResult
  onDone: () => void
}

type RowStatus = 'idle' | 'saving' | 'added' | 'failed'

// What the size number is in. 'none' is for items sold as identical units (soda cans), where the count is the size.
// 'unknown' is picked on purpose when the size can't be found: saved with no size, so only its price is tracked.
const SIZE_UNITS = ['g', 'kg', 'ml', 'L', 'none', 'unknown'] as const
export type SizeUnit = (typeof SIZE_UNITS)[number]

function toUnit(value: string): SizeUnit | '' {
  return SIZE_UNITS.find((unit) => unit === value) ?? ''
}

// What the amount in a single capsule, can or bottle is given in: mg or g for a capsule's dose, ml or L for a can or
// bottle's volume. IU (International Units) has no fixed weight, it's specific to each compound, so unlike the others
// it can't be converted into a total pack size; picking it just disables the amount box, the dose stays in the item
// name instead (e.g. "Vitamin D3 1000 IU").
const DOSE_UNITS = ['mg', 'g', 'ml', 'L', 'IU'] as const
type DoseUnit = (typeof DOSE_UNITS)[number]
const DOSE_GRAMS_PER_UNIT: Partial<Record<DoseUnit, number>> = { mg: 1 / 1000, g: 1 }
const DOSE_ML_PER_UNIT: Partial<Record<DoseUnit, number>> = { ml: 1, L: 1000 }
// Amount per unit and size are always both weight or both volume: picking a unit in one switches the other only when
// it's the other kind, so 500 mg stays mg next to a size in g (doseUnitOf follows the size, the dose dropdown sets the
// size). IU and 'none' are neither and leave the other alone.
const KIND_OF_UNIT: Partial<Record<DoseUnit | SizeUnit, 'g' | 'ml'>> = { mg: 'g', g: 'g', kg: 'g', ml: 'ml', L: 'ml' }

function kindOf(unit: string): 'g' | 'ml' | undefined {
  return KIND_OF_UNIT[unit as DoseUnit | SizeUnit]
}

// One receipt item as it's being edited: every field is the text in its input box
interface Row {
  id: number
  rawName: string // as printed, without the code
  code: string | undefined // the store's product code on that line, if it prints one
  receiptName: string // what the receipt printed, saved as the item's name and never edited
  displayName: string // the Item name box, saved as the display name, starts as a known item's name or the receipt name
  price: string
  count: string
  dose: string // optional: the amount in a single capsule/tablet/can/bottle, a shortcut that fills in size+unit below
  doseUnit: DoseUnit | '' // '' until the person picks one, shown as the size's own unit (see doseUnitOf)
  size: string
  unit: SizeUnit | '' // defaults to 'none' (sold as whole units, no size needed) unless the receipt or a known item
  // gives a real weight/volume; '' only once the person clears the dropdown themselves
  brand: string
  fuelType: string // what the fuel is on a gas receipt, empty for every other row
  hasNoSize: boolean // a known item sold by count alone (like toilet paper), so the size box and unit are left out
  isByWeight: boolean // priced by weight (produce, a bulk bin): no fixed size, shown in its own table below instead
  rate: string // the price per rateUnit, prefilled from the receipt's weight line, editable like any other field
  rateUnit: string // "kg", "lb", "100g", ... exactly as the receipt's quantity line denominates it
  known: boolean // matched an entry in knownItems.ts, which wins over a saved item
  fromLookup: boolean // some box was filled in from Open Food Facts, see fillFromLookup
  include: boolean
  status: RowStatus
  historyOnly: boolean // added, but the receipt is older than the saved item, so only its price history changed
  error: string | null
}

// A soda is sold by volume, so a weight unit is never right for one. The Amount box's unit starts on mg (for capsules),
// which is how a can of Dr Pepper once saved as 355 mg, so a soda's Amount unit is always ml and its size unit is a
// volume or none.
const SODA_DOSE_UNITS: readonly DoseUnit[] = ['ml']
const SODA_SIZE_UNITS: readonly SizeUnit[] = ['ml', 'L', 'none', 'unknown']

function isSodaRow(row: Row): boolean {
  return isSoda(row.brand, `${row.rawName} ${row.displayName}`)
}

const DOSE_UNIT_MATCHING_SIZE: Partial<Record<SizeUnit, DoseUnit>> = { g: 'g', kg: 'g', ml: 'ml', L: 'L' }

// Until the person picks a unit it's the size's own (g next to g, ml next to ml), mg when the size has none. A picked
// unit is kept unless it's the other kind from the size (see KIND_OF_UNIT), then it follows the size.
function doseUnitOf(row: Row): DoseUnit {
  if (isSodaRow(row)) return 'ml'
  if (row.doseUnit === '') return (row.unit && DOSE_UNIT_MATCHING_SIZE[row.unit]) || 'mg'
  const sizeKind = kindOf(row.unit)
  const doseKind = kindOf(row.doseUnit)
  return sizeKind && doseKind && sizeKind !== doseKind ? sizeKind : row.doseUnit
}

type RowFields = Pick<
  NewItem,
  'name' | 'display_name' | 'price_cents' | 'item_count' | 'weight_g' | 'volume_ml' | 'brand' | 'fuel_type' | 'dose_mg' | 'unit_volume_ml' | 'size_unknown'
>

// The receipt name is always saved next to the display name. It's only empty when the reader found no text at all, then
// the display name stands in for it so the save isn't turned away for lacking a name.
function savedReceiptName(row: Row): string {
  return row.receiptName || row.displayName.trim()
}

function toRow(item: ReceiptItem, id: number, store: string): Row {
  const known = findKnownItem(store, item.raw_name ?? '')
  const printed = splitItemCode(item.raw_name ?? '')
  // The line printed under the item already says some of what has to be typed: a weight is one item of that many
  // grams, a litre line (a fuel receipt) is one item of that many litres, and "3 @ 2.79" means 3 were bought at 2.79
  // each, so the price is 2.79, not the 8.37 for all three. The count is not 3, that is how many were bought.
  const quantity = readQuantity(item.quantity_info)
  const litres = litresIn(item.quantity_info)
  const price = priceOfOne(typeof item.price === 'number' ? item.price : null, quantity)
  const ratePerUnit = quantity?.ratePerUnit
  // A size printed in the name itself ("LCTS FREE SKM 2L RQ") fills in when nothing more reliable gave one: a known item
  // and a quantity line that has a size both win over it, and so does a saved item with the same code (fillFromSaved).
  // When the name has no size, a product's usual size at that price fills in instead (see typicalSize.ts)
  const named = quantity?.size ? undefined : (sizeInName(printed.name) ?? typicalSize(printed.name, price))
  // The receipt name is always what's actually printed, not a model-invented rewording or a known item's own name, so
  // a later repeat purchase can still be matched up by it (see add_item's dedup check)
  const receiptName = litres ? 'Gas' : printed.name || item.item_name || item.raw_name || ''
  return {
    id,
    rawName: printed.name,
    code: printed.code,
    receiptName,
    // The display name is the known item's own name when there is one, otherwise it starts as the receipt name
    displayName: known?.name ?? receiptName,
    price: price === null ? '' : String(price),
    count: known ? String(known.count) : (quantity?.count ?? ''),
    dose: '',
    doseUnit: '',
    size: known?.size !== undefined ? String(known.size) : (named?.size ?? quantity?.size ?? ''),
    unit: known?.unit ?? named?.unit ?? quantity?.unit ?? 'none',
    brand:
      known?.brand ??
      (isKirklandSignature(store, printed.name)
        ? 'Kirkland'
        : isOldSpice(printed.name)
          ? 'Old Spice'
          : findBrandInName(store, printed.name)) ??
      '',
    fuelType: litres ? (item.fuel_type || item.raw_name || '') : '',
    hasNoSize: known?.unit === 'none',
    isByWeight: ratePerUnit !== undefined,
    rate: ratePerUnit ? String(ratePerUnit.amount) : '',
    rateUnit: ratePerUnit?.unit ?? '',
    known: known !== undefined,
    fromLookup: false,
    include: true,
    status: 'idle',
    historyOnly: false,
    error: null,
  }
}

// Fills a row from the item the store already has under the same code. The price stays the receipt's.
function fillFromSaved(row: Row, storeItems: Item[]): Row {
  if (row.known || row.code === undefined) return row
  const saved = storeItems.find((item) => item.item_code === row.code)
  if (saved === undefined) return row

  const unit: SizeUnit = saved.weight_g !== null ? 'g' : saved.volume_ml !== null ? 'ml' : 'none'
  const size = saved.weight_g ?? saved.volume_ml
  return {
    ...row,
    displayName: saved.display_name ?? saved.name,
    brand: saved.brand ?? '',
    count: saved.item_count === null ? '' : String(saved.item_count),
    size: size === null ? '' : String(size),
    unit,
  }
}

// The last fallback, for a code nothing else knew: fills only what's still untouched from Open Food Facts (the name while
// it's still the receipt name, brand and size while empty). Run when the answer comes in, so anything typed meanwhile
// stays. The size only fills from a plain "125 g", a pack like "12 x 355 ml" is left for the person (see sizeInName).
function fillFromLookup(row: Row, product: BarcodeProduct, savedBrands: readonly string[]): Row {
  if (row.status !== 'idle') return row
  const displayName = row.displayName === row.receiptName ? product.name : row.displayName
  const brand = row.brand === '' && product.brand ? (findClosestBrand(product.brand, savedBrands) ?? product.brand) : row.brand
  const named =
    row.size === '' && !row.isByWeight && product.quantity ? sizeInName(product.quantity.replace(/\s+/g, '')) : undefined
  const filled = { ...row, displayName, brand, size: named?.size ?? row.size, unit: named?.unit ?? row.unit }
  const changed = filled.displayName !== row.displayName || filled.brand !== row.brand || filled.size !== row.size
  return changed ? { ...filled, fromLookup: true } : row
}

function parsePositive(text: string): number | null {
  const value = Number(text)
  return text.trim() !== '' && Number.isFinite(value) && value > 0 ? value : null
}

// Count x the amount in one capsule, can or bottle is the pack's total weight or volume, which is what fills size+unit
// in for the person (see checkRow for what gets sent). IU has no gram or ml equivalent (see DOSE_GRAMS_PER_UNIT and
// DOSE_ML_PER_UNIT), so it never fills anything in, the dose still goes in the name instead.
function doseTotal(count: string, dose: string, doseUnit: DoseUnit): Pick<Row, 'unit' | 'size'> | Record<string, never> {
  const gramsPerUnit = DOSE_GRAMS_PER_UNIT[doseUnit]
  const mlPerUnit = DOSE_ML_PER_UNIT[doseUnit]
  const countNumber = parsePositive(count)
  const doseNumber = parsePositive(dose)
  if (countNumber === null || doseNumber === null) return {}
  if (gramsPerUnit !== undefined) return { unit: 'g', size: String(countNumber * doseNumber * gramsPerUnit) }
  // Rounded so 12 x 0.355 L reads 4260, not 4260.000000000001
  if (mlPerUnit !== undefined) return { unit: 'ml', size: String(Math.round(countNumber * doseNumber * mlPerUnit * 1000) / 1000) }
  return {}
}

// How many grams a rate's own denominator is, to turn "$7.72 per kg" bought as 1150g into a total price. "100g" is
// a shelf-tag convention (quantityInfo.ts's rateUnit keeps it as printed), not a unit on its own.
const RATE_UNIT_GRAMS: Record<string, number> = { kg: 1000, g: 1, '100g': 100, lb: 453.592, lbs: 453.592, oz: 28.3495 }

// A by-weight row (produce, a bulk bin) has no count or size to check, just a name and the rate it's sold at. The
// price paid is never typed separately, it's the rate times the weight the receipt's quantity line already gave
// (row.size, in grams), so there's nothing left for a person to confirm that the rate doesn't already say. The rate
// gets typed into the saved name instead of a size field, the only way the backend accepts an item with no
// item_count/weight_g/volume_ml (see server.py's _needs_a_size).
function checkWeighedRow(row: Row): { problems: string[]; fields: RowFields | null } {
  const rate = parsePositive(row.rate)
  const grams = parsePositive(row.size)
  const unitGrams = RATE_UNIT_GRAMS[row.rateUnit]
  const price = rate !== null && grams !== null && unitGrams !== undefined ? rate * (grams / unitGrams) : null

  const problems: string[] = []
  if (!row.displayName.trim()) problems.push('name')
  if (rate === null) problems.push(`price per ${row.rateUnit || 'unit'}`)
  if (price === null || Math.round(price * 100) < 1) problems.push('price')
  if (problems.length > 0 || price === null) return { problems, fields: null }

  return {
    problems,
    fields: {
      name: `${savedReceiptName(row)} ($${rate} per ${row.rateUnit})`,
      display_name: row.displayName.trim(),
      price_cents: Math.round(price * 100),
      brand: row.brand.trim() || NO_BRAND,
    },
  }
}

// What a row still needs before it can be added, and the fields to send once it needs nothing
function checkRow(row: Row): { problems: string[]; fields: RowFields | null } {
  if (row.isByWeight) return checkWeighedRow(row)

  const price = parsePositive(row.price)
  const count = parsePositive(row.count)
  const size = parsePositive(row.size)
  const dose = parsePositive(row.dose)
  const doseGramsPerUnit = DOSE_GRAMS_PER_UNIT[doseUnitOf(row)]
  const doseMlPerUnit = DOSE_ML_PER_UNIT[doseUnitOf(row)]
  // A count only makes sense for identical units (12 cans, 1 bath tissue pack), where it's the whole size. A
  // weight or volume item (chicken strips, cheese) is already sized by weight_g/volume_ml, so it's optional there.
  const countRequired = row.unit === 'none'
  const sizeUnknown = row.unit === 'unknown'

  const problems: string[] = []
  if (!row.displayName.trim()) problems.push('name')
  if (price === null || Math.round(price * 100) < 1) problems.push('price')
  if (countRequired && count === null) problems.push('count')
  else if (count !== null && !Number.isInteger(count)) problems.push('whole-number count')
  if (row.unit === '') problems.push('unit')
  else if (isSodaRow(row) && !SODA_SIZE_UNITS.includes(row.unit)) problems.push('ml or L')
  else if (row.unit !== 'none' && !sizeUnknown && size === null) problems.push('size')
  if (problems.length > 0 || price === null) return { problems, fields: null }

  return {
    problems,
    fields: {
      name: savedReceiptName(row),
      display_name: row.displayName.trim(),
      price_cents: Math.round(price * 100),
      item_count: sizeUnknown ? undefined : (count ?? undefined),
      weight_g: row.unit === 'g' ? (size ?? undefined) : row.unit === 'kg' && size !== null ? Math.round(size * 1000) : undefined,
      volume_ml: row.unit === 'ml' ? (size ?? undefined) : row.unit === 'L' && size !== null ? Math.round(size * 1000) : undefined,
      brand: row.brand.trim() || NO_BRAND,
      fuel_type: row.fuelType.trim() || undefined,
      // DOSE_GRAMS_PER_UNIT is grams per unit, x1000 turns that into mg per unit; IU isn't in it (no weight
      // equivalent), so it's never sent.
      dose_mg: dose === null || doseGramsPerUnit === undefined ? undefined : dose * doseGramsPerUnit * 1000,
      // The volume of one can or bottle, in ml (an L amount x1000), the same way dose_mg is the dose of one capsule
      unit_volume_ml: dose === null || doseMlPerUnit === undefined ? undefined : Math.round(dose * doseMlPerUnit * 1000) / 1000,
      size_unknown: sizeUnknown || undefined,
    },
  }
}

function rowStatus(row: Row, problems: string[]): { text: string; className: string } {
  // A receipt older than the saved item leaves the saved price alone, the amber is so a wrong date gets noticed
  if (row.status === 'added' && row.historyOnly) return { text: 'History only', className: 'row-status row-status-warn' }
  if (row.status === 'added') return { text: 'Added', className: 'row-status row-status-good' }
  if (row.status === 'saving') return { text: 'Saving...', className: 'row-status' }
  if (row.status === 'failed') return { text: 'Failed', className: 'row-status row-status-bad' }
  if (!row.include) return { text: 'Skipped', className: 'row-status' }
  if (problems.length > 0) return { text: `Needs ${problems.join(', ')}`, className: 'row-status row-status-warn' }
  return { text: 'Ready', className: 'row-status row-status-good' }
}

export function ReceiptReview({ result, onDone }: Props) {
  const [pickedCountry, setPickedCountry] = useState<Country | null>(null)
  const [typedStore, setTypedStore] = useState<string | null>(null) // null until the person edits the store box
  const receiptStore = result.store ?? ''
  // A litre line means a fuel receipt, where a brand makes no sense, so the Brand column becomes Fuel type and the item
  // saves as No Brand
  const isFuelReceipt = (result.items ?? []).some((item) => litresIn(item.quantity_info) !== undefined)
  // Left blank when the receipt's date couldn't be read, nothing is guessed, and nothing can be added until a date is
  // typed (the server turns away an item without one)
  const [date, setDate] = useState(result.purchase_date && ISO_DATE.test(result.purchase_date) ? result.purchase_date : '')
  const [rows, setRows] = useState<Row[]>(() =>
    dedupeExact(result.items ?? []).map((item, index) => toRow(item, index, result.store ?? '')),
  )
  const [isSaving, setIsSaving] = useState(false)

  const caStores = useLoad<Store[]>('/api/stores?country=CA')
  const usStores = useLoad<Store[]>('/api/stores?country=US')
  // The person's pick wins, otherwise the country the store name points to, when only one country has that store
  const guessedCountry =
    caStores.status === 'ready' && usStores.status === 'ready'
      ? guessCountry(typedStore ?? receiptStore, result.store_address, caStores.data, usStores.data)
      : null
  const country = pickedCountry ?? guessedCountry
  const storeState = country === 'CA' ? caStores : country === 'US' ? usStores : null
  const storeList = storeState?.status === 'ready' ? storeState.data : null
  // Every brand already saved in that country, so a brand typed close to one of them is corrected to its spelling
  const savedBrands = [
    ...new Set(
      (storeList ?? []).flatMap((saved) => saved.items.map((item) => item.brand ?? '')).filter((brand) => brand !== '' && brand !== NO_BRAND),
    ),
  ]

  // The saved store the receipt's name points to ("Costco 530" for "Costco") fills the store box, until the person types
  const matchedStore = storeList !== null && typedStore === null ? matchSavedStore(receiptStore, storeList) : null
  const store = typedStore ?? matchedStore?.name ?? receiptStore

  const trimmedStore = store.trim()
  const countryLabel = COUNTRIES.find((candidate) => candidate.code === country)?.label ?? ''
  // Same match the server makes: a store in that country with the same name, ignoring case
  const existingStore = storeList?.find((candidate) => candidate.name.toLowerCase() === trimmedStore.toLowerCase())

  // Once the store is known to exist, rows whose code it already has are filled in from its saved items (once per store)
  const [filledFor, setFilledFor] = useState<number | null>(null)
  const existingStoreId = existingStore?.id ?? null
  if (existingStoreId !== filledFor) {
    setFilledFor(existingStoreId)
    if (existingStore) setRows((current) => current.map((row) => fillFromSaved(row, existingStore.items)))
  }

  // Once the store list is in (so saved items are known), each code that's neither a known item nor saved at the store
  // is looked up on Open Food Facts, one after another, once per receipt. The server caches and spaces out the calls.
  const lookupsStarted = useRef(false)
  useEffect(() => {
    if (storeList === null || lookupsStarted.current) return
    lookupsStarted.current = true
    const savedCodes = new Set(existingStore?.items.map((item) => item.item_code))
    const codes = new Set(rows.filter((row) => !row.known && !savedCodes.has(row.code ?? null)).map((row) => row.code))
    void (async () => {
      for (const code of codes) {
        if (code === undefined) continue
        const product = await lookupBarcode(code)
        if (product === null) continue
        setRows((current) => current.map((row) => (row.code === code ? fillFromLookup(row, product, savedBrands) : row)))
      }
    })()
  }, [storeList, existingStore, rows, savedBrands])

  // Priced-by-weight rows (produce, a bulk bin) get their own simpler table below the regular one, same order as
  // the data pages' StoreTable/ByWeightTable split, so they don't show Count/Size/Dose columns that don't apply.
  const regularRows = rows.filter((row) => !row.isByWeight)
  const weighedRows = rows.filter((row) => row.isByWeight)
  const failedRows = [...regularRows, ...weighedRows].filter((row) => row.status === 'failed' && row.error)

  const readyRows = rows.filter((row) => row.include && row.status !== 'added' && checkRow(row).fields !== null)
  const countLabel = `${readyRows.length} ${readyRows.length === 1 ? 'item' : 'items'}`
  const targetLabel = existingStore ? existingStore.name : `new store "${trimmedStore}"`
  const saveLabel = isSaving
    ? 'Saving...'
    : storeList !== null && trimmedStore !== ''
      ? `Add ${countLabel} to ${targetLabel}`
      : `Add ${countLabel}`
  const canSave =
    country !== null && trimmedStore !== '' && date !== '' && storeList !== null && readyRows.length > 0 && !isSaving

  function patchRow(id: number, patch: Partial<Row>) {
    setRows((current) => current.map((row) => (row.id === id ? { ...row, ...patch } : row)))
  }

  // Corrects misspelled words in the Item name box, never the receipt name (see itemWords.ts)
  function fixDisplayName(row: Row) {
    const fixed = fixItemWords(row.displayName)
    if (fixed !== row.displayName) patchRow(row.id, { displayName: fixed })
  }

  function removeRow(id: number) {
    setRows((current) => current.filter((row) => row.id !== id))
  }

  async function save() {
    if (country === null) return
    setIsSaving(true)
    for (const row of readyRows) {
      const fields = checkRow(row).fields
      if (fields === null) continue
      patchRow(row.id, { status: 'saving', error: null })
      // The Brand box corrects itself when it loses focus, this catches one that was never left
      const typedBrand = fields.brand ?? NO_BRAND
      const brand = typedBrand === NO_BRAND ? typedBrand : (findClosestBrand(typedBrand, savedBrands) ?? typedBrand)
      try {
        const added = await addItem({
          country,
          store: trimmedStore,
          purchased_on: date,
          ...fields,
          display_name: fixItemWords(fields.display_name),
          brand,
          item_code: row.code,
          from_lookup: row.fromLookup,
        })
        patchRow(row.id, { status: 'added', historyOnly: added.history_only })
      } catch (caught) {
        patchRow(row.id, { status: 'failed', error: caught instanceof Error ? caught.message : 'Something went wrong' })
      }
    }
    setIsSaving(false)
  }

  function renderStoreBanner() {
    if (country === null) return <p className="store-banner">Pick a country to see which store this goes to.</p>
    if (trimmedStore === '') return <p className="store-banner store-banner-warn">Enter the store name.</p>
    if (storeState?.status === 'loading') return <p className="store-banner">Checking {countryLabel} stores...</p>
    if (storeList === null) {
      return (
        <p className="store-banner store-banner-warn">
          Couldn&apos;t load the {countryLabel} stores, so there&apos;s no way to tell whether this store exists.
        </p>
      )
    }
    if (existingStore) return null // nothing to warn about, the Add button names the store
    return (
      <p className="store-banner store-banner-warn">
        <strong>&quot;{trimmedStore}&quot;</strong> isn&apos;t an existing {countryLabel} store, a new one will be created.
      </p>
    )
  }

  const hasAdded = rows.some((row) => row.status === 'added')

  return (
    <section className="review">
      <h2 className="page-heading">Review receipt</h2>

      <div className="review-controls">
        <div className="review-field">
          <span className="review-label">Country</span>
          <nav className="nav" aria-label="Country">
            {COUNTRIES.map((candidate) => (
              <button
                key={candidate.code}
                type="button"
                className="nav-link country-pick"
                aria-current={candidate.code === country ? 'true' : undefined}
                disabled={isSaving}
                onClick={() => setPickedCountry(candidate.code)}
              >
                {candidate.label}
              </button>
            ))}
          </nav>
        </div>
        <label className="review-field">
          <span className="review-label">Store</span>
          <input
            className="review-input review-input-store"
            list="receipt-stores"
            value={store}
            disabled={isSaving}
            onChange={(event) => setTypedStore(event.target.value)}
          />
          <datalist id="receipt-stores">
            {storeList?.map((candidate) => <option key={candidate.id} value={candidate.name} />)}
          </datalist>
        </label>
        <label className="review-field">
          <span className="review-label">Date</span>
          <input
            className="review-input"
            type="date"
            value={date}
            disabled={isSaving}
            onChange={(event) => setDate(event.target.value)}
          />
        </label>
      </div>

      {renderStoreBanner()}
      {date === '' && (
        <p className="store-banner store-banner-warn">Enter the receipt&apos;s date, it can&apos;t be added without one.</p>
      )}

      {rows.length === 0 ? (
        <p className="status">No items were found on this receipt.</p>
      ) : (
        <>
        {regularRows.length > 0 && (
        <div className="review-table-wrap">
          <table className="items review-items">
            <thead>
              <tr>
                <th className="review-fit">Add</th>
                {!isFuelReceipt && <th className="review-fit">Item code</th>}
                <th>Item name</th>
                <th className="review-fit">Price</th>
                {!isFuelReceipt && <th className="review-fit">Count</th>}
                {!isFuelReceipt && (
                  <th className="has-tip review-fit" tabIndex={0} aria-describedby="dose-tip">
                    Amount per unit
                    <span id="dose-tip" role="tooltip" className="tip">
                      Optional. The amount in a single capsule, tablet, can or bottle: mg or g for a dose, ml or L for
                      a drink. With Count, it fills in Size (whole pack) for you. IU has no weight equivalent, so it
                      doesn't fill anything in, put the dose in the item name instead (e.g. "Vitamin D3 1000 IU").
                    </span>
                  </th>
                )}
                {isFuelReceipt ? (
                  <>
                    <th className="review-fit">Litres</th>
                    <th className="review-fit">Price per litre</th>
                  </>
                ) : (
                  <th className="has-tip review-fit" tabIndex={0} aria-describedby="size-tip">
                    Size (whole pack)
                    <span id="size-tip" role="tooltip" className="tip">
                      The total size of everything in the pack, not each item. For example, 6 boxes of 454g is 2724g.
                    </span>
                  </th>
                )}
                {isFuelReceipt ? (
                  <th>Fuel type</th>
                ) : (
                  <th className="has-tip" tabIndex={0} aria-describedby="brand-tip">
                    Brand
                    <span id="brand-tip" role="tooltip" className="tip tip-right">
                      Enter the brand name as accurately as possible. Upper and lowercase don't matter.
                    </span>
                  </th>
                )}
                <th className="review-fit">Status</th>
              </tr>
            </thead>
            <tbody>
              {regularRows.map((row, index) => {
                const { problems, fields } = checkRow(row)
                const status = rowStatus(row, problems)
                const locked = isSaving || row.status === 'added'
                const rowNumber = index + 1
                const fuelPrice = parsePositive(row.price)
                const litres = parsePositive(row.size)
                const unitPrice = fields === null ? null : previewUnitPrice(fields, country ?? 'CA')
                const litrePrice =
                  fuelPrice !== null && litres !== null
                    ? pricePerLitre(Math.round(fuelPrice * 100), litres * 1000, country ?? 'CA')
                    : null
                return (
                  <tr key={row.id}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`Add item ${rowNumber}`}
                        checked={row.include}
                        disabled={locked}
                        onChange={(event) => patchRow(row.id, { include: event.target.checked })}
                      />
                    </td>
                    {!isFuelReceipt && (
                      <td>
                        <input
                          className="review-input review-input-short"
                          aria-label={`Item code of item ${rowNumber}`}
                          value={row.code ?? ''}
                          disabled={locked}
                          onChange={(event) => patchRow(row.id, { code: event.target.value || undefined })}
                        />
                        {looksMisread(row.code) && <div className="raw-name">This code looks misread, check it</div>}
                      </td>
                    )}
                    <td>
                      <input
                        className="review-input review-input-name"
                        aria-label={`Name of item ${rowNumber}`}
                        value={row.displayName}
                        disabled={locked}
                        onChange={(event) => patchRow(row.id, { displayName: event.target.value })}
                        onBlur={() => fixDisplayName(row)}
                      />
                      {!isFuelReceipt && (
                        <div className="raw-name">Receipt name: {row.rawName || 'nothing'}</div>
                      )}
                      {row.fromLookup && <div className="raw-name">Filled in from Open Food Facts, check it</div>}
                    </td>
                    <td>
                      <input
                        className="review-input review-input-number"
                        type="number"
                        min="0"
                        step="0.01"
                        aria-label={`Price of item ${rowNumber} in dollars`}
                        value={row.price}
                        disabled={locked}
                        onChange={(event) => patchRow(row.id, { price: event.target.value })}
                      />
                    </td>
                    {!isFuelReceipt && (
                      <td>
                        <input
                          className="review-input review-input-number"
                          type="number"
                          min="1"
                          step="1"
                          aria-label={`Count of item ${rowNumber}`}
                          value={row.count}
                          disabled={locked || row.unit === 'unknown'}
                          onChange={(event) => {
                            const count = event.target.value
                            patchRow(row.id, { count, ...doseTotal(count, row.dose, doseUnitOf(row)) })
                          }}
                        />
                      </td>
                    )}
                    {!isFuelReceipt && (
                      <td>
                        <div className="review-size">
                          <input
                            className="review-input review-input-number"
                            type="number"
                            min="0"
                            step="any"
                            aria-label={`Amount per unit of item ${rowNumber}`}
                            value={row.dose}
                            disabled={locked || row.hasNoSize || doseUnitOf(row) === 'IU'}
                            onChange={(event) => {
                              const dose = event.target.value
                              patchRow(row.id, { dose, ...doseTotal(row.count, dose, doseUnitOf(row)) })
                            }}
                          />
                          <select
                            className="review-input"
                            aria-label={`Amount unit of item ${rowNumber}`}
                            value={doseUnitOf(row)}
                            disabled={locked || row.hasNoSize}
                            onChange={(event) => {
                              const doseUnit = event.target.value as DoseUnit
                              patchRow(row.id, {
                                doseUnit,
                                unit: kindOf(doseUnit) !== kindOf(row.unit) ? (kindOf(doseUnit) ?? row.unit) : row.unit,
                                ...doseTotal(row.count, row.dose, doseUnit),
                              })
                            }}
                          >
                            {(isSodaRow(row) ? SODA_DOSE_UNITS : DOSE_UNITS).map((unit) => (
                              <option key={unit} value={unit}>
                                {unit}
                              </option>
                            ))}
                          </select>
                        </div>
                      </td>
                    )}
                    <td>
                      {isFuelReceipt && (
                        <input
                          className="review-input review-input-number"
                          type="number"
                          min="0"
                          step="any"
                          aria-label={`Litres of item ${rowNumber}`}
                          value={row.size}
                          disabled={locked}
                          onChange={(event) => patchRow(row.id, { size: event.target.value })}
                        />
                      )}
                      {!isFuelReceipt && !row.hasNoSize && (
                        <div className="review-size">
                          <input
                            className="review-input review-input-number"
                            type="number"
                            min="0"
                            step="any"
                            aria-label={`Size of item ${rowNumber}`}
                            value={row.size}
                            disabled={locked || row.unit === 'none' || row.unit === 'unknown' || row.unit === ''}
                            onChange={(event) => patchRow(row.id, { size: event.target.value })}
                          />
                          <select
                            className="review-input"
                            aria-label={`Size unit of item ${rowNumber}`}
                            value={row.unit}
                            disabled={locked}
                            onChange={(event) => {
                              const unit = toUnit(event.target.value)
                              // unknown clears the count too, any count would give the item a size
                              patchRow(row.id, unit === 'unknown' ? { unit, size: '', count: '' } : unit === 'none' ? { unit, size: '' } : { unit })
                            }}
                          >
                            <option value="">Unit</option>
                            {(isSodaRow(row) ? SODA_SIZE_UNITS : SIZE_UNITS).map((unit) => (
                              <option key={unit} value={unit}>
                                {unit}
                              </option>
                            ))}
                          </select>
                        </div>
                      )}
                      {!isFuelReceipt && unitPrice !== null && (
                        <div className="review-unit-price">{unitPrice}</div>
                      )}
                    </td>
                    {isFuelReceipt && <td>{litrePrice}</td>}
                    <td>
                      {isFuelReceipt ? (
                        <input
                          className="review-input review-input-brand"
                          aria-label={`Fuel type of item ${rowNumber}`}
                          value={row.fuelType}
                          disabled={locked}
                          onChange={(event) => patchRow(row.id, { fuelType: event.target.value })}
                        />
                      ) : (
                        <input
                          className="review-input review-input-brand"
                          aria-label={`Brand of item ${rowNumber}`}
                          value={row.brand}
                          disabled={locked}
                          onChange={(event) => patchRow(row.id, { brand: event.target.value })}
                          onBlur={() => {
                            const closest = findClosestBrand(row.brand, savedBrands)
                            if (closest && closest !== row.brand) patchRow(row.id, { brand: closest })
                          }}
                        />
                      )}
                    </td>
                    <td className={status.className}>{status.text}</td>
                    <td className="row-remove-cell">
                      <button
                        type="button"
                        className="row-remove"
                        aria-label={`Remove item ${rowNumber}`}
                        disabled={locked}
                        onClick={() => removeRow(row.id)}
                      >
                        ×
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        )}
        {weighedRows.length > 0 && (
          <>
            <h3 className="review-subheading">Priced by weight</h3>
            <div className="review-table-wrap">
              <table className="items review-items">
                <thead>
                  <tr>
                    <th className="review-fit">Add</th>
                    <th className="review-fit">Item code</th>
                    <th>Item name</th>
                    <th className="review-fit">Price per unit</th>
                    <th className="review-fit">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {weighedRows.map((row, index) => {
                    const { problems } = checkRow(row)
                    const status = rowStatus(row, problems)
                    const locked = isSaving || row.status === 'added'
                    const rowNumber = regularRows.length + index + 1
                    return (
                      <tr key={row.id}>
                        <td>
                          <input
                            type="checkbox"
                            aria-label={`Add item ${rowNumber}`}
                            checked={row.include}
                            disabled={locked}
                            onChange={(event) => patchRow(row.id, { include: event.target.checked })}
                          />
                        </td>
                        <td>
                          <input
                            className="review-input review-input-short"
                            aria-label={`Item code of item ${rowNumber}`}
                            value={row.code ?? ''}
                            disabled={locked}
                            onChange={(event) => patchRow(row.id, { code: event.target.value || undefined })}
                          />
                          {looksMisread(row.code) && <div className="raw-name">This code looks misread, check it</div>}
                        </td>
                        <td>
                          <input
                            className="review-input review-input-name"
                            aria-label={`Name of item ${rowNumber}`}
                            value={row.displayName}
                            disabled={locked}
                            onChange={(event) => patchRow(row.id, { displayName: event.target.value })}
                            onBlur={() => fixDisplayName(row)}
                          />
                          <div className="raw-name">Receipt name: {row.rawName || 'nothing'}</div>
                          {row.fromLookup && <div className="raw-name">Filled in from Open Food Facts, check it</div>}
                        </td>
                        <td>
                          <div className="review-size">
                            <input
                              className="review-input review-input-number"
                              type="number"
                              min="0"
                              step="any"
                              aria-label={`Price per ${row.rateUnit || 'unit'} of item ${rowNumber}`}
                              value={row.rate}
                              disabled={locked}
                              onChange={(event) => patchRow(row.id, { rate: event.target.value })}
                            />
                            <span className="review-label">per {row.rateUnit || 'unit'}</span>
                          </div>
                        </td>
                        <td className={status.className}>{status.text}</td>
                        <td className="row-remove-cell">
                          <button
                            type="button"
                            className="row-remove"
                            aria-label={`Remove item ${rowNumber}`}
                            disabled={locked}
                            onClick={() => removeRow(row.id)}
                          >
                            ×
                          </button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </>
        )}
        {failedRows.length > 0 && (
          <div className="row-errors">
            {failedRows.map((row) => {
              const name = row.displayName.trim() || row.receiptName
              return (
                <p key={row.id} className="row-error">
                  {row.code ? `Item code ${row.code} (${name})` : name}: {row.error}
                </p>
              )
            })}
          </div>
        )}
        </>
      )}

      <div className="review-actions">
        <button type="button" className="save-button" disabled={!canSave} onClick={() => void save()}>
          {saveLabel}
        </button>
        <button type="button" className="retry" disabled={isSaving} onClick={onDone}>
          {hasAdded ? 'Done' : 'Cancel'}
        </button>
      </div>
    </section>
  )
}
