// Recharts 3 dropped `activePayload` from chart-level onClick events: the
// handler now gets { activeIndex, activeTooltipIndex, activeLabel,
// activeDataKey, ... }. These helpers resolve the clicked row either way, so
// a chart click works on both the old and the new event shape.

/** Index of the clicked category, or -1. */
export function clickedIndex(e) {
  const raw = e?.activeTooltipIndex ?? e?.activeIndex;
  const idx = raw == null || raw === "" ? NaN : Number(raw);
  return Number.isInteger(idx) && idx >= 0 ? idx : -1;
}

/** The data row behind a chart-level click (`data` = the chart's data prop). */
export function clickedDatum(e, data) {
  const p = e?.activePayload?.[0]?.payload;
  if (p) return p;
  const i = clickedIndex(e);
  return i >= 0 && Array.isArray(data) ? data[i] : undefined;
}

/** dataKey of the clicked series, when the event carries one. */
export function clickedDataKey(e) {
  return e?.activePayload?.[0]?.dataKey ?? e?.activeDataKey;
}
