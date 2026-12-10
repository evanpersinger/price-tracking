// Stores print a product code on each receipt line: Costco and Real Canadian Superstore put it in front of the name
// ("6262016 KS BATH"), Dollarama puts a barcode after it ("CHOCOLATE 190104059728"). Costco's own codes vary in
// length (Kirkland Baking Soda is only 4 digits), so a run of 4 or more digits is taken as the code. The price is
// never part of this text (it's a separate field), so the only real risk is a short number that's actually part of
// the name (like "7UP" or "2% Milk"), which stays under 4 digits.
//
// A size in the name ("COCA COLA 1500ML", "KS WATER 6/2000ML", "FLOUR 2000 ML") is 4 or more digits too, but it is not
// a code: taken as one it would be cut out of the name, and every 1500 mL item at the store would share the code
// "1500" and overwrite each other. A run of digits glued to a letter, or followed by ml, kg, lb or oz, is skipped (a
// spaced "G" or "L" still counts, it could start a brand like L'Oreal).
const CODE = /(?<!\d)\d{4,}(?![\dA-Za-z])(?!\s*(?:ml|kg|lbs?|oz)\b)/i

// Healthy Planet labels its code on a line above the name ("Item No.: FRU026"), and its codes mix in letters
// ("A0087814"), so the digit run above would miss the first and cut the letter off the second. Checked first, since
// the label says outright that what follows is the code.
const LABELLED_CODE = /Item No\b\.?:?\s*(\S+)/i

interface PrintedItem {
  code: string | undefined
  name: string // the line without the code, and without the asterisks the model sometimes wraps names in
}

export function splitItemCode(printedName: string): PrintedItem {
  const text = printedName.replace(/\*/g, '')
  const match = LABELLED_CODE.exec(text) ?? CODE.exec(text)
  const withoutCode = match ? `${text.slice(0, match.index)} ${text.slice(match.index + match[0].length)}` : text
  return { code: match?.[1] ?? match?.[0], name: withoutCode.replace(/\s+/g, ' ').trim() }
}

// A 12 digit barcode's last digit is a checksum of the other 11, so a code that fails it was misread (a 6 read as a
// 5 and so on). 11 digit codes (Superstore drops the check digit) and Costco's own numbers have nothing to check.
// shortcut: a code ending in 0 is never flagged, since Walmart prints a 0 where the check digit goes; a misread whose
// real check digit is 0 slips through, add the store to the check if that turns up.
export function looksMisread(code: string | undefined): boolean {
  if (!code || !/^\d{12}$/.test(code) || code.endsWith('0')) return false
  const total = [...code.slice(0, 11)].reduce((sum, digit, i) => sum + Number(digit) * (i % 2 === 0 ? 3 : 1), 0)
  return (10 - (total % 10)) % 10 !== Number(code[11])
}
