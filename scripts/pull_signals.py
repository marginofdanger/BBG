"""Pull per-ticker screening signals from Bloomberg for the whole tracker and save one CSV.

The estimate snapshot covers estimate levels and prices. This adds what a screen needs and the
snapshot lacks:

  * eight quarters of reported EPS against consensus (beats, median surprise, the last surprise),
  * the number of sell-side analysts,
  * return on invested capital, free cash flow yield, net debt / EBITDA, insider ownership.

Output: output/signals/signals_<YYYY-MM-DD>.csv, one row per tracker ticker (indices left out).
Read-only against Bloomberg. Run it after pull_estimates.py:

    python scripts/pull_signals.py
"""
from __future__ import annotations

import os
import sys
from datetime import date

import pandas as pd
from xbbg import blp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pull_estimates import _build_ticker_list  # noqa: E402  (the tracker's own list)

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "output", "signals")
REF_FIELDS = {
    "TOT_ANALYST_REC": "analysts",
    "RETURN_ON_INV_CAPITAL": "roic",
    "FREE_CASH_FLOW_YIELD": "fcf_yield",
    "NET_DEBT_TO_EBITDA": "nd_ebitda",
    "PCT_INSIDER_SHARES_OUT": "insider_pct",
    "CRNCY": "currency",
    "EXPECTED_REPORT_DT": "next_report",
}
BEAT_PCT = 0.5       # a quarter counts as a beat or a miss beyond this many percent
MIN_EST = 0.05       # floor on |estimate| so a near-zero estimate does not blow up the percentage
QUARTERS = 8


def _call(fn, *args, **kw):
    """xbbg builds differ: the newer one wants backend='pandas' for a plain DataFrame."""
    try:
        return fn(*args, backend="pandas", **kw)
    except TypeError:
        return fn(*args, **kw)


def _snake(c) -> str:
    return str(c).strip().lower().replace("/", "_").replace(" ", "_")


def _long_ref(df: pd.DataFrame) -> pd.DataFrame:
    """bdp result as wide (index = Bloomberg ticker, columns = upper-case field names)."""
    if df is None or len(df) == 0:
        return pd.DataFrame()
    if {"ticker", "field", "value"} <= set(df.columns):
        return df.pivot(index="ticker", columns="field", values="value")
    out = df.copy()
    out.columns = [str(c).upper() for c in out.columns]
    return out


def pull_reference(bbg: list[str]) -> pd.DataFrame:
    parts = []
    for i in range(0, len(bbg), 250):
        try:
            parts.append(_long_ref(_call(blp.bdp, bbg[i:i + 250], list(REF_FIELDS))))
        except Exception as e:  # noqa: BLE001 - one bad chunk must not lose the rest
            print(f"  WARNING: reference chunk {i} failed: {e}")
    ref = pd.concat(parts) if parts else pd.DataFrame()
    ref = ref.rename(columns=REF_FIELDS).reindex(columns=list(REF_FIELDS.values()))
    for c in ("analysts", "roic", "fcf_yield", "nd_ebitda", "insider_pct"):
        ref[c] = pd.to_numeric(ref[c], errors="coerce")
    return ref


def surprises(hist: pd.DataFrame, today: date) -> pd.DataFrame:
    """Per Bloomberg ticker: beats and misses in the last eight reported quarters, the median
    surprise, the last surprise and its date, and the surprises newest first."""
    if hist is None or len(hist) == 0:
        return pd.DataFrame()
    h = hist.reset_index() if "ticker" not in hist.columns else hist.copy()
    h.columns = [_snake(c) for c in h.columns]
    need = {"ticker", "announcement_date", "comparable_eps", "estimate_eps"}
    if not need <= set(h.columns):
        raise ValueError(f"unexpected earnings-history columns: {sorted(h.columns)}")
    h["announcement_date"] = pd.to_datetime(h["announcement_date"], errors="coerce")
    for c in ("comparable_eps", "estimate_eps"):
        h[c] = pd.to_numeric(h[c], errors="coerce")
    h = h[h["announcement_date"].notna() & (h["announcement_date"] <= pd.Timestamp(today))
          & h["comparable_eps"].notna() & h["estimate_eps"].notna()]
    h = h.sort_values(["ticker", "announcement_date"], ascending=[True, False])
    h["surp"] = (h["comparable_eps"] - h["estimate_eps"]) / h["estimate_eps"].abs().clip(lower=MIN_EST) * 100

    def one(x: pd.DataFrame) -> pd.Series:
        s = x["surp"].head(QUARTERS)
        return pd.Series({
            "quarters": len(s), "beats8": int((s > BEAT_PCT).sum()), "misses8": int((s < -BEAT_PCT).sum()),
            "med_surp8": round(float(s.median()), 2), "last_surp": round(float(s.iloc[0]), 2),
            "prior_med_surp": round(float(s.iloc[1:].median()), 2) if len(s) > 1 else float("nan"),
            "last_report": x["announcement_date"].iloc[0].date().isoformat(),
            "surp8": ";".join(f"{v:.1f}" for v in s)})

    return h.groupby("ticker").apply(one)


def pull_surprises(bbg: list[str], today: date) -> pd.DataFrame:
    parts = []
    for i in range(0, len(bbg), 100):
        try:
            parts.append(_call(blp.bds, bbg[i:i + 100], "EARN_ANN_DT_TIME_HIST_WITH_EPS"))
        except Exception as e:  # noqa: BLE001
            print(f"  WARNING: earnings-history chunk {i} failed: {e}")
    return surprises(pd.concat(parts) if parts else pd.DataFrame(), today)


def main() -> int:
    today = date.today()
    entries = [e for e in _build_ticker_list() if e["group"] != "Indices"]
    short = {e["bbg"]: e["short"] for e in entries}
    bbg = list(short)
    print(f"Signals for {len(bbg)} tickers")
    ref = pull_reference(bbg)
    print(f"  reference rows: {len(ref)}; with an analyst count: {int(ref['analysts'].notna().sum()) if len(ref) else 0}")
    surp = pull_surprises(bbg, today)
    print(f"  earnings history: {len(surp)} tickers")
    out = ref.join(surp, how="outer")
    out.index.name = None
    out.insert(0, "ticker", [short.get(b, b) for b in out.index])
    out.insert(1, "bbg", list(out.index))
    out.insert(2, "as_of", today.isoformat())
    out = out.reset_index(drop=True)
    # An empty pull must never replace a good file: the idea run reads the newest one.
    if len(out) < 0.8 * len(bbg) or out["beats8"].notna().sum() < 0.5 * len(bbg):
        print(f"ERROR: only {len(out)} rows and {int(out['beats8'].notna().sum())} with beat history; nothing written")
        return 1
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, f"signals_{today.isoformat()}.csv")
    out.sort_values("ticker").to_csv(path, index=False)
    print(f"Wrote {path}: {len(out)} rows, {int(out['beats8'].notna().sum())} with beat history")
    return 0


if __name__ == "__main__":
    sys.exit(main())
