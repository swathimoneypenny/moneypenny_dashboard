// North American date display (Penny, 2026-12-15): every date shown on screen
// is MM/DD/YYYY. The API keeps ISO YYYY-MM-DD (sorting, comparisons and URL
// params rely on it), so format only at the point of display.

const pad = (n) => String(n).padStart(2, "0");

// "2026-12-05" / "2026-12-05T10:00…" / "12/5/26" / "12/5/2026" → "12/05/2026".
// Anything else (already-friendly labels, free text, null) passes through.
export function fmtUS(value) {
  if (value == null || value === "") return value ?? "";
  if (value instanceof Date) {
    return Number.isNaN(value.getTime())
      ? ""
      : `${pad(value.getMonth() + 1)}/${pad(value.getDate())}/${value.getFullYear()}`;
  }
  const s = String(value).trim();
  // Only real month/day values are reformatted; sheet placeholders like
  // "0/0/00" pass through untouched.
  const valid = (mo, d) => +mo >= 1 && +mo <= 12 && +d >= 1 && +d <= 31;
  let m = /^(\d{4})-(\d{1,2})-(\d{1,2})(?=$|[T\s])/.exec(s);
  if (m && valid(m[2], m[3])) return `${pad(m[2])}/${pad(m[3])}/${m[1]}`;
  m = /^(\d{1,2})\/(\d{1,2})\/(\d{2}|\d{4})$/.exec(s);
  if (m && valid(m[1], m[2])) return `${pad(m[1])}/${pad(m[2])}/${m[3].length === 2 ? `20${m[3]}` : m[3]}`;
  return s;
}

// "12/01/2026 - 12/16/2026"
export function fmtUSRange(start, end) {
  if (!start && !end) return "";
  if (!end || start === end) return fmtUS(start);
  return `${fmtUS(start)} - ${fmtUS(end)}`;
}

// Month label for charts: Date or "YYYY-MM" → "12/2026".
export function fmtUSMonth(value) {
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? "" : `${pad(value.getMonth() + 1)}/${value.getFullYear()}`;
  }
  const m = /^(\d{4})-(\d{1,2})/.exec(String(value ?? ""));
  return m ? `${pad(m[2])}/${m[1]}` : String(value ?? "");
}

// Page-header date: "Wednesday, 12/16/2026" (weekday optional).
export function todayUS({ weekday = false } = {}) {
  const now = new Date();
  const wd = now.toLocaleDateString("en-US", { weekday: "long" });
  return weekday ? `${wd}, ${fmtUS(now)}` : fmtUS(now);
}

// Free text with month-name dates → numeric MM/DD/YYYY. Handles what the
// sheets and older labels contain:
//   "May 18 - May 23"        → "05/18/2026 - 05/23/2026"
//   "Dec 1 – Dec 16, 2026"   → "12/01/2026 - 12/16/2026"
//   "May 18-23"              → "05/18/2026 - 05/23/2026"
//   "December 01, 2026"      → "12/01/2026"      "December 2026" → "12/2026"
// A missing year is inferred: the current year, unless that puts the date
// more than 60 days in the future (then last year) — TL week labels such as
// "Dec 29 - Jan 2" carry no year.
const MONTHS = { jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6, jul: 7, aug: 8, sep: 9, sept: 9, oct: 10, nov: 11, dec: 12 };
const MON = "(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\\.?";
const monNum = (s) => MONTHS[s.toLowerCase().replace(".", "").slice(0, s.toLowerCase().startsWith("sept") ? 4 : 3)];

function inferYear(mo, d, ref) {
  const y = ref.getFullYear();
  const candidate = new Date(y, mo - 1, d);
  return (candidate - ref) / 86400000 > 60 ? y - 1 : y;
}

export function fmtUSText(text, ref = new Date()) {
  if (text == null) return "";
  let s = String(text);
  const out = (mo, d, y) => `${pad(mo)}/${pad(d)}/${y}`;
  // Ranges first: "Mon D[, YYYY] - [Mon ]D[, YYYY]"
  s = s.replace(
    new RegExp(`\\b${MON} (\\d{1,2})(?:,? (\\d{4}))?\\s*[-–—]\\s*(?:${MON} )?(\\d{1,2})(?:,? (\\d{4}))?\\b`, "gi"),
    (all, m1, d1, y1, m2, d2, y2) => {
      const mo1 = monNum(m1), mo2 = m2 ? monNum(m2) : mo1;
      if (!mo1 || !mo2) return all;
      let yr2 = y2 ? +y2 : y1 ? +y1 : inferYear(mo2, +d2, ref);
      let yr1 = y1 ? +y1 : (mo1 > mo2 ? yr2 - 1 : yr2);   // "Dec 29 - Jan 2, 2027"
      if (!y2 && y1) yr2 = mo2 < mo1 ? yr1 + 1 : yr1;
      return `${out(mo1, +d1, yr1)} - ${out(mo2, +d2, yr2)}`;
    },
  );
  // Single dates: "Mon D[, YYYY]" / "Month DD, YYYY"
  s = s.replace(new RegExp(`\\b${MON} (\\d{1,2})(?:,? (\\d{4}))?\\b(?!/)`, "gi"), (all, m, d, y) => {
    const mo = monNum(m);
    return mo ? out(mo, +d, y ? +y : inferYear(mo, +d, ref)) : all;
  });
  // Month + year: "December 2026" → "12/2026"
  s = s.replace(new RegExp(`\\b${MON} (\\d{4})\\b`, "gi"), (all, m, y) => {
    const mo = monNum(m);
    return mo ? `${pad(mo)}/${y}` : all;
  });
  return s;
}
