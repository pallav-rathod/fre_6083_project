# Session Log — FRE-6083-sec-I (AAPL IV vs HV)

## 2026-12-10 — Environment setup & data acquisition

### What was done
- Read `README.md` and `problem_statement.md`.
- Created `.venv` with **Python 3.14.6** (system python3 3.11.5 could not satisfy `numpy==2.5.5`, requires >=3.12).
- Installed all packages from `requirements-data.txt`.
- Ran `scripts/download_historical_options.py` — downloaded 110 MB Kaggle archive, verified pinned SHA-256, extracted:
  - `data/historical_options/aapl_kaggle_v4/aapl_2016_2020.csv` (341 MB)
  - `data/historical_options/aapl_kaggle_v4/aapl_2021_2023.csv` (186 MB)
  - `data/historical_options/aapl_kaggle_v4/source.zip` (retained)
- Ran `scripts/download_aapl.py --start 2015-01-01 --end 2023-05-01` — snapshot saved to
  `data/snapshots/2026-12-10T150111427270Z/`:
  - `aapl_daily_adjusted.csv` / `.parquet` — 2,095 rows, 2015-01-02 → 2023-04-28, 33 dividends, 1 split
  - `aapl_daily_unadjusted.csv` / `.parquet`
  - `aapl_current_options.csv` / `.parquet` — 2,813 contracts, 22 expirations (current chain only)
  - `download_report.json` — no errors; 470 zero-bid quotes in current chain

### Problem statement status
Only bullet 1 (data download) is done. No analysis code exists yet — only the two downloader scripts.

### Data realities for planning
- Aligned analysis window: **2016-01 → 2023-03-31** (options end 2023-03; prices cover it).
- Options CSVs: bracketed headers, blanks, zero bids, crossed quotes, no open interest. Needs cleaning.
- Vendor `C_IV`/`P_IV` is supplied, not calculated — problem requires own Black-Scholes IV inversion from prices.
- BS inversion needs rate + dividend yield assumptions (flat rate; AAPL div ~0.5–0.8%/yr; 1 split in 2020, prices split-adjusted).
- No VIX data locally — can pull `^VIX` via yfinance for market-regime analysis.

### Proposed pipeline (awaiting user approval)
1. `scripts/01_clean_options.py` — normalize headers, tidy call/put rows, mid prices, quality flags → `data/processed/options_clean.parquet`
2. `scripts/02_stock_returns.py` — daily log returns from adjusted prices aligned to option dates → `data/processed/returns.parquet`
3. `scripts/03_historical_vol.py` — rolling RV (20d/60d), EWMA (λ=0.94), forward 21d RV labels → vol series parquet
4. `scripts/04_implied_vol.py` — BS inversion on mid prices (OTM preferred) → `options_iv.parquet`
5. `scripts/05_surface_smile.py` — IV surface (moneyness × DTE), smile slices, term structure, VIX/regime comparison → figures
6. `scripts/06_iv_vs_rv.py` — ATM IV vs HV/EWMA/forward RV time series + spread stats
7. `scripts/07_strategy_backtest.py` — short ATM strangle when IV > forecast RV threshold; Sharpe, max DD, cumulative return
8. `scripts/08_forecast_comparison.py` — IV vs HV as predictors of next-21d RV (RMSE/MAE, Diebold–Mariano)
9. `report.md` — methodology, plots, metrics, limitations

### Open questions for user
- Backtest fill assumption: mid-price vs bid/ask (recommend mid + bid/ask sensitivity check)
- Strategy: short ATM strangle (recommended) vs delta-hedged vol spread
- Output: scripts + PNGs + `report.md`

## 2026-12-10 — Step 1: Clean & normalize options data (DONE)

### Script
- `scripts/01_clean_options.py`

### What it does
- Reads both raw CSVs with pyarrow engine, strips BOM + `[bracket]` headers.
- Explicitly coerces 27 numeric columns (blanks -> NaN).
- Melts wide rows into tidy rows: one row per option leg (`option_type` in {call, put}), 3,127,030 rows total.
- Computes `mid`, `spread`, `spread_pct`, `quote_date`, `expire_date`, `dte`.
- Adds quality flags and a composite `usable` flag (positive uncrossed bid/ask, bid>0, dte>0, finite mid>0).
- Writes `data/processed/options_clean.parquet` (92 MB).

### Results
- 1,563,515 wide rows -> 3,127,030 tidy rows (1,563,515 calls + 1,563,515 puts)
- 1,823 distinct quote dates: 2016-01-04 → 2023-03-31
- **usable rows: 2,803,327 (89.65%)**
- Flag counts: zero_bid=293,071 | missing_bid_ask=2,828 | crossed=2,955 | dte<=0=47,758 | missing_mid=18,236
- Verified: parquet loads, dtypes correct, spot-checked rows look sane.

### Notes for later steps
- Vendor `iv`, `delta`, `gamma`, `vega`, `theta` columns retained but NOT trusted — Step 4 computes our own IV.
- `usable=False` rows kept in parquet for auditability; downstream steps should filter on `usable`.

## 2026-12-10 — Step 2: Stock returns aligned to option dates (DONE)

### Script
- `scripts/02_stock_returns.py`

### What it does
- Loads `aapl_daily_adjusted.parquet` from snapshot `2026-12-10T150111427270Z` (Date was the index — handled via reset_index).
- Computes `log_ret = ln(AdjClose_t / AdjClose_{t-1})` and simple `ret` from dividend/split-adjusted close (total returns).
- Writes `data/processed/returns_daily.parquet` (2,095 trading days, 2015-01-02 → 2023-04-28).
- Alignment check: option quote dates (~16:00 ET) map to same-day close-to-close returns.

### Results
- Trading days: 2,095 | mean daily log ret: 0.000923 | daily vol: 1.87%
- Option quote dates: 1,823 total; **10 dates missing from price calendar**:
  2018-12-05, 2022-01-17, 2022-02-21, 2022-04-15, 2022-05-30, 2022-06-20,
  2022-07-04, 2022-09-05, 2022-11-24, 2022-12-26
  (mostly US market holidays — e.g. 2022-07-04 Independence Day observed — where the
  options file still has quote rows, likely stale/vendor artifacts)
- **Aligned window: 2016-01-04 → 2023-03-31 with 1,813 usable option dates.**

### Notes for later steps
- Downstream steps should inner-join option data to `returns_daily` on `date`; the 10 orphan dates drop out naturally.
- Returns start 2015-01, so ~1 year of warmup exists before the first option date (2016-01) — enough for 60d rolling vol but tight for longer windows.

## 2026-12-10 — Step 3: Historical & realized volatility (DONE)

### Script
- `scripts/03_historical_vol.py`

### What it does
- Reads `returns_daily.parquet`, builds daily vol series on the trading-day grid.
- Trailing rolling realized vol: 10/20/60-day std of daily log returns x sqrt(252).
- EWMA vol: RiskMetrics lambda=0.94 (alpha=0.06), annualized.
- Forward realized vol label `fwd_rv_21d`: sqrt(252/21 * sum of r^2 over next 21 trading days) — forecast target for Steps 6/7/8.
- Writes `data/processed/vol_daily.parquet` (2,095 rows).

### Bug found & fixed during verification
- First version of `fwd_rv_21d` summed the wrong window (off-by-20: rolling sum ends at current row), producing a bogus 0.99 correlation with trailing RV.
- Fixed via `.shift(-20)` so the 21-day forward sum lands on the correct row; verified against manual calc (exact match).

### Results
- 2,095 rows, 2015-01-02 -> 2023-04-28
- Mean vols: rv_20d=26.9% | rv_60d=27.9% | ewma=27.6% | fwd_rv_21d=27.0%
- Correlations with fwd_rv_21d: rv_20d=0.481 | ewma=0.473 (realistic, post-fix)

### Notes
- `fwd_rv_21d` is NaN for the last 21 trading days (2023-03 -> 2023-04-28) — expected; those dates can't be labeled.
- Vol warmup: rv_60d needs 60 days, so first valid ~2015-03; all option dates (2016+) are covered.

## 2026-12-10 — Step 4: Black-Scholes implied volatility (DONE)

### Script
- `scripts/04_implied_vol.py` (added `scipy==1.18.1` to venv for norm.cdf/pdf)

### What it does
- Inverts Black-Scholes-Merton on MID prices for all `usable` rows (vendor IV ignored).
- Assumptions (flat, documented in script): r=2.0%, q=0.6% continuous, T=DTE/365, S=UNDERLYING_LAST.
- Vectorized Newton-Raphson with analytic vega, sigma clamped [1e-4, 5.0], 60 iters.
- No-arb pre-checks: mid <= intrinsic -> `below_intrinsic`; mid >= upper bound -> `above_upper_bound`.
- Output: `data/processed/options_iv.parquet` (2,803,327 rows).

### Bug fixed
- `bs_price` used `if is_call:` on an array — replaced with vectorized `np.where` computing both call/put legs.

### Results
- **iv_ok: 2,304,462 (82.2%)**
- Status counts: ok=2,304,462 | no_converge=318,352 | below_intrinsic=180,513
- IV distribution (ok rows): median 33.1% | p05 21.0% | p95 61.5% — plausible for AAPL.

### Analysis of failures (verified, not a bug)
- `no_converge` rows are dominated by deep-ITM contracts (median mid $74 vs $10 for ok): vega ~ 0 makes IV practically unidentifiable from price.
- `below_intrinsic` = wide bid/ask on cheap/deep options where mid falls under discounted intrinsic.
- **Implication for Steps 5-8: use OTM (or near-ATM) options only** — standard practice; ITM IV carries no information anyway.

## 2026-12-10 — Step 5: Volatility surface, smile/skew, market regimes (DONE)

### Script & new dependency
- `scripts/05_surface_smile.py` (added `matplotlib==3.11.2`)
- Downloaded `^VIX` via yfinance -> `data/processed/vix_daily.parquet` (2,105 days, 2015-01 -> 2023-05)

### Definitions used
- `mny = ln(K/S)`; OTM = call K>S / put K<S; ATM = |mny|<=0.02; wings = 0.08<=|mny|<=0.25
- DTE buckets: 0-30/30-60/60-90/90-180/180-365/365+
- skew = OTM put-wing IV minus ATM IV

### Figures written (results/figures/)
- `surface_mean_iv.png` — avg IV heatmap mny x DTE (144/144 cells populated)
- `smile_examples.png` — smiles for 2018-02-05, 2020-03-18, 2021-09-20, 2022-06-16
- `term_structure.png` — ATM IV vs DTE for same dates
- `skew_timeseries.png` — daily ATM IV + VIX + put/call-wing skew
- `regime_smiles.png` — smile in high-VIX (>=23.2) vs low-VIX (<=13.4) regimes
- `data/processed/iv_skew_daily.parquet` — daily ATM/wing/skew series (1,823 dates)

### Bugs found & fixed
1. `quote_date` is `datetime.date` but example dates were strings -> empty panels; fixed via `pd.Timestamp(d).date()`.
2. Operator precedence: `df["otm"] & df["mny"].abs() <= 0.02` parsed wrong -> added parens.
3. `Interval.interval` attr doesn't exist in pandas 3.x -> `iv.mid` directly.
4. VIX parquet has MultiIndex columns `(field, ticker)` and Date index -> fixed `load_vix`.

### Verification (numeric, images can't be visually inspected here)
- Example dates all have data; 2020-03-18 median IV = 58.3% (COVID spike, correct).
- Mean put-wing skew = +8.2 vol pts, always positive-ish -> classic equity skew confirmed.
- ATM IV mean 27.9%, range 13.6%-86.5%; VIX range 9.1-82.7.

## 2026-12-10 — Step 6: IV vs HV/RV comparison (DONE)

### Script
- `scripts/06_iv_vs_rv.py`

### What it does
- Inner-joins `iv_skew_daily.parquet` (ATM IV ~30d) with `vol_daily.parquet` on date.
- Computes spreads: IV - fwd_rv_21d, IV - rv_20d, IV - ewma.
- Figures: `iv_vs_vol_timeseries.png` (IV/HV/fwd-RV + spread panel),
  `iv_vs_rv_scatter.png` (IV vs fwd RV, IV vs rv20).
- Stats saved to `results/iv_vs_rv_stats.csv`.

### Results (1,811 aligned days, 2016-01-04 -> 2023-03-29)
- Mean vols: IV 27.9% | rv20 27.1% | ewma 27.8% | fwd RV 27.2%
- **Volatility risk premium: mean spread +0.7 vol pts, median +2.4 vol pts**
- **IV > forward RV on 62.7% of days** — consistent with variance risk premium.
- Spread std 10 vol pts — large tails from crash periods (RV spikes above IV).
- Correlations with forward 21d RV:
  - IV: **0.636** | rv20: 0.496 | ewma: 0.490
  - Early evidence IV forecasts future RV better than HV (formalized in Step 8).
- corr(IV, rv20)=0.743, corr(IV, ewma)=0.773 — IV tracks current vol closely.

### Notes
- Panel ends 2023-03-29 (needs 21d forward window + option-date coverage).

## 2026-12-10 — Step 7: Volatility trading strategy backtest (DONE)

### Script
- `scripts/07_strategy_backtest.py`

### Strategy spec (implemented)
- Signal: sell strangle when ATM IV (~30d) - rv_20d > margin (grid: 0/2/3/5 vol pts)
- Legs: short OTM call + put, expiry nearest 30 DTE (band 25-45), nearest strikes to spot
- Fills: entry at BID, exit buyback at ASK (conservative); mid-fill sensitivity run separately
- Hold: 21 trading days OR until expiry, whichever first; one position at a time
- P&L booked at min(exit quote date, expiry); ret = pnl / entry spot

### Bugs found & fixed (all verified)
1. **AAPL 4:1 split (2020-08-31)**: dataset lists strikes/underlying in then-current
   terms. A pre-split strike (e.g. 505) doesn't match post-split listings (126.25)
   -> phantom intrinsic debit of $392. Fixed via `era_strike` (K/4 across split),
   credit/S conversion to post-split units, expiry-era strike for expired legs.
2. **Expiry tie**: multiple expiries share a strike in the DTE band; `idxmin`
   picked arbitrary expiry. Fixed: choose expiry with dte closest to 30 first.
3. **Expired-contract valuation**: when xd > expiry, intrinsic was computed with
   the EXIT-date spot instead of expiry spot. Fixed: value at expiry-date spot,
   T=0, strike in expiry-era terms.
4. **P&L booking date**: now booked at min(exit, expiry) instead of exit date.

### Results (bid/ask fills, 1,813 signal days)
| margin | trades | win% | avg ret/trade | total ret | Sharpe | maxDD | time-in-mkt |
|--------|--------|------|---------------|-----------|--------|-------|-------------|
| 0.00   | 68     | 38.2 | -1.28%        | -61.2%    | -0.82  | -63.2%| 78.8%       |
| 0.02   | 64     | 42.2 | -1.05%        | -52.3%    | -0.67  | -56.7%| 74.1%       |
| 0.03   | 61     | 44.3 | -0.79%        | -42.2%    | -0.50  | -48.4%| 70.7%       |
| 0.05   | 56     | 48.2 | -0.50%        | -28.1%    | -0.33  | -36.8%| 64.9%       |

- Mid-fill sensitivity (margin 0.03): total -37.9%, Sharpe -0.43 -> losses are
  NOT a transaction-cost artifact; the naive signal genuinely loses.
- Worst trades cluster around COVID crash (2020-06/07/08 entries) — short-vol
  left tail. Win rate <50%, negative skew: typical of unhedged short strangles.
- Outputs: `results/backtest_summary.csv`, `results/figures/equity_curve.png` (margin=0.03).

### Interpretation for report
- The IV>RV signal alone is insufficient for a profitable short-vol strategy on
  AAPL: variance risk premium is small (~0.7 vol pts mean) vs crash risk.
- Limitations to discuss: no delta hedging, American early exercise ignored,
  intrinsic fallback for expired/unquoted legs, single-name concentration.

## 2026-12-10 — Step 8: Forecast-accuracy challenge (DONE)

### Script
- `scripts/08_forecast_comparison.py`

### What it does
- Predictors of `fwd_rv_21d`: IV (ATM ~30d), RV 10/20/60d, EWMA(0.94).
- Metrics: RMSE, MAE, correlation, bias (n=1,811 days).
- Diebold-Mariano test on squared-error differentials, Newey-West lag=20
  (overlapping 21d horizon). Negative stat = IV has lower loss.
- Outputs: `results/forecast_comparison.csv`, `results/dm_tests.csv`,
  `results/figures/forecast_comparison.png`.

### Results
| predictor      | RMSE   | MAE    | corr   | bias   |
|----------------|--------|--------|--------|--------|
| **IV (ATM)**   | **0.101** | **0.067** | **0.636** | +0.007 |
| RV 10d         | 0.140  | 0.101  | 0.512  | -0.008 |
| RV 20d         | 0.133  | 0.093  | 0.496  | -0.001 |
| RV 60d         | 0.140  | 0.095  | 0.343  | +0.009 |
| EWMA (0.94)    | 0.127  | 0.089  | 0.490  | +0.006 |

DM tests (IV vs HV, negative = IV better):
- vs RV10d: stat=-3.77, p=0.0002 | vs RV20d: -2.55, p=0.011
- vs RV60d: -3.10, p=0.002 | vs EWMA: -2.69, p=0.007

### Conclusion for report
- **Implied volatility is a significantly better forecast of next-21d realized
  vol than any historical measure tested** — lower RMSE/MAE, higher correlation,
  DM-significant at 1-5% level vs all four HV benchmarks.
- IV slightly overpredicts on average (+0.7 vol pts bias = variance risk premium).

## 2026-12-10 — Step 9: Final report (DONE)

- Wrote `report.md` — full writeup covering all problem-statement bullets:
  data, methodology, surface/smile/skew, IV-vs-RV, backtest results,
  forecast challenge, limitations, reproduction steps.
- All figures in `results/figures/` (9 PNGs), metrics CSVs in `results/`.

## PROJECT COMPLETE — all 9 planned steps done
- scripts/01-08 implemented & verified; report.md written; logs/session_log.md current.
