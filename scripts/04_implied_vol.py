"""Step 4: Implied volatility via Black-Scholes inversion.

Inverts the Black-Scholes-Merton model on option MID prices for every
`usable` row in options_clean.parquet. Vendor IV columns are ignored.

Model assumptions (documented, flat):
- risk-free rate r = 2.0% (rough period average; sensitivity is small for
  short-dated equity options)
- continuous dividend yield q = 0.6% (AAPL typical payout yield)
- T = DTE / 365, S = UNDERLYING_LAST (same-day underlying quote), K = STRIKE

Solver: vectorized Newton-Raphson on sigma with analytic vega, clamped to
[1e-4, 5.0], up to 60 iterations. Rows whose mid price is below intrinsic
value or above the no-arb upper bound cannot be inverted and are flagged.

Output: data/processed/options_iv.parquet
"""
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[1]
CLEAN = ROOT / "data" / "processed" / "options_clean.parquet"
OUT_DIR = ROOT / "data" / "processed"
OUT = OUT_DIR / "options_iv.parquet"

R = 0.02          # flat risk-free rate
Q = 0.006         # flat continuous dividend yield
DAYS_PER_YEAR = 365.0
SIG_MIN, SIG_MAX = 1e-4, 5.0
MAX_ITER = 60
TOL = 1e-6        # price tolerance in dollars... relative handled below


def bs_price(sigma, S, K, T, r, q, is_call):
    """Vectorized Black-Scholes price. sigma array, others broadcastable."""
    sigma = np.maximum(sigma, 1e-8)
    sqrtT = np.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma**2) * T) / (sigma * sqrtT)
    d2 = d1 - sigma * sqrtT
    call = S * np.exp(-q * T) * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2)
    put = K * np.exp(-r * T) * norm.cdf(-d2) - S * np.exp(-q * T) * norm.cdf(-d1)
    return np.where(is_call, call, put)


def bs_vega(sigma, S, K, T, r, q):
    sigma = np.maximum(sigma, 1e-8)
    sqrtT = np.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma**2) * T) / (sigma * sqrtT)
    return S * np.exp(-q * T) * sqrtT * norm.pdf(d1)


def implied_vol(mid, S, K, T, r, q, is_call):
    """Vectorized Newton solve. Returns (iv, status_array)."""
    n = len(mid)
    iv = np.full(n, np.nan)
    status = np.full(n, "ok", dtype=object)

    valid = np.isfinite(mid) & np.isfinite(S) & np.isfinite(K) & (T > 0) & (S > 0) & (K > 0) & (mid > 0)
    status[~valid] = "bad_input"
    idx = np.where(valid)[0]
    if len(idx) == 0:
        return iv, status

    m = mid[idx]; s = S[idx]; k = K[idx]; t = T[idx]
    ic = is_call[idx]

    # No-arb bounds
    df_r = np.exp(-r * t); df_q = np.exp(-q * t)
    intrinsic = np.where(ic, np.maximum(s * df_q - k * df_r, 0.0),
                         np.maximum(k * df_r - s * df_q, 0.0))
    upper = np.where(ic, s * df_q, k * df_r)

    below = m <= intrinsic + 1e-9
    above = m >= upper - 1e-9
    status[idx[below]] = "below_intrinsic"
    status[idx[above & ~below]] = "above_upper_bound"
    ok = ~(below | above)

    sub = np.where(ok)[0]
    if len(sub) == 0:
        return iv, status

    sig = np.full(len(sub), 0.30)  # initial guess
    mv = m[sub]; sv = s[sub]; kv = k[sub]; tv = t[sub]; icv = ic[sub]

    for _ in range(MAX_ITER):
        price = bs_price(sig, sv, kv, tv, r, q, icv)
        diff = price - mv
        vega = bs_vega(sig, sv, kv, tv, r, q)
        step = np.where(vega > 1e-8, diff / np.maximum(vega, 1e-8), 0.0)
        sig_new = np.clip(sig - step, SIG_MIN, SIG_MAX)
        if np.max(np.abs(sig_new - sig)) < 1e-7:
            sig = sig_new
            break
        sig = sig_new

    final_price = bs_price(sig, sv, kv, tv, r, q, icv)
    converged = np.abs(final_price - mv) <= np.maximum(1e-4, 1e-4 * mv)
    sig = np.where(converged, sig, np.nan)

    iv[sub] = sig
    status[idx[sub[~converged]]] = "no_converge"
    return iv, status


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    cols = ["quote_date", "expire_date", "dte", "STRIKE", "UNDERLYING_LAST",
            "option_type", "bid", "ask", "mid", "usable"]
    df = pd.read_parquet(CLEAN, columns=cols)
    df = df[df["usable"]].drop(columns="usable").copy()

    print(f"Usable rows to price: {len(df):,}")

    T = (df["dte"] / DAYS_PER_YEAR).to_numpy()
    S = df["UNDERLYING_LAST"].to_numpy(dtype=float)
    K = df["STRIKE"].to_numpy(dtype=float)
    mid = df["mid"].to_numpy(dtype=float)
    is_call = (df["option_type"] == "call").to_numpy()

    iv, status = implied_vol(mid, S, K, T, R, Q, is_call)

    df["iv_calc"] = iv
    df["iv_status"] = status
    df["rate"] = R
    df["div_yield"] = Q

    df.to_parquet(OUT, index=False)
    print(f"Wrote {OUT}: {len(df):,} rows")

    vc = pd.Series(status).value_counts()
    summary = {
        "rows": int(len(df)),
        "iv_ok": int((status == "ok").sum()),
        "iv_ok_pct": round(100 * (status == "ok").mean(), 2),
        "status_counts": {k: int(v) for k, v in vc.items()},
        "iv_median": round(float(np.nanmedian(iv)), 4),
        "iv_p05": round(float(np.nanpercentile(iv, 5)), 4),
        "iv_p95": round(float(np.nanpercentile(iv, 95)), 4),
    }
    print(summary)


if __name__ == "__main__":
    main()
