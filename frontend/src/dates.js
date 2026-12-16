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

// "12/01/2026 – 12/16/2026"
export function fmtUSRange(start, end) {
  if (!start && !end) return "";
  if (!end || start === end) return fmtUS(start);
  return `${fmtUS(start)} – ${fmtUS(end)}`;
}
