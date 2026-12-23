"""
Derivatives data for ml_predict.py: funding rates and open interest / positioning.

Sources (public, no API key):
    - Hyperliquid funding + premium, hourly       POST api.hyperliquid.xyz/info {"type": "fundingHistory"}
    - Binance USDT-M funding, every 8h             GET fapi.binance.com/fapi/v1/fundingRate
    - Binance USDT-M metrics, every 5 min          data.binance.vision daily zips:
        open interest, top-trader / all-account long-short ratio, taker buy/sell volume ratio
      (Hyperliquid serves no historical OI through its API, so OI comes from Binance.)

All series are cached as CSV in data/ml_cache/ and merged onto price bars by
build_deriv_features() using only values timestamped strictly before each bar's close.
"""
import io
import os
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ml_cache")
HL_INFO = "https://api.hyperliquid.xyz/info"
BN_FUNDING = "https://fapi.binance.com/fapi/v1/fundingRate"
BN_METRICS = "https://data.binance.vision/data/futures/um/daily/metrics/{s}/{s}-metrics-{d}.zip"


def _request(method, url, retries=6, **kw):
    """HTTP call with exponential backoff on rate limits (429) and transient server errors."""
    for attempt in range(retries):
        r = requests.request(method, url, timeout=30, **kw)
        if r.status_code not in (429, 500, 502, 503, 504):
            return r
        time.sleep(2 ** attempt)
    r.raise_for_status()
    return r


def _cached(name, refresh, fetch):
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, name)
    if os.path.exists(path) and not refresh:
        return pd.read_csv(path, parse_dates=["time"])
    df = fetch()
    df.to_csv(path, index=False)
    print(f"Downloaded {len(df)} rows -> {path}")
    return df


def hl_funding(coin, start_ms, refresh=False):
    def fetch():
        rows, since = [], start_ms
        while True:
            r = _request("POST", HL_INFO, json={"type": "fundingHistory", "coin": coin, "startTime": since})
            r.raise_for_status()
            batch = r.json()
            if not batch:
                break
            rows.extend(batch)
            last = batch[-1]["time"]
            if len(batch) < 500 or last <= since:
                break
            since = last + 1
            time.sleep(0.2)
        df = pd.DataFrame(rows)
        return pd.DataFrame({
            "time": pd.to_datetime(df["time"], unit="ms"),
            "hl_funding": df["fundingRate"].astype(float),
            "hl_premium": df["premium"].astype(float),
        }).drop_duplicates("time")
    return _cached(f"hl_funding_{coin}.csv", refresh, fetch)


def bn_funding(symbol, start_ms, refresh=False):
    def fetch():
        rows, since = [], start_ms
        while True:
            r = _request("GET", BN_FUNDING, params={"symbol": symbol, "startTime": since, "limit": 1000})
            r.raise_for_status()
            batch = r.json()
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < 1000:
                break
            since = batch[-1]["fundingTime"] + 1
            time.sleep(0.2)
        df = pd.DataFrame(rows)
        return pd.DataFrame({
            "time": pd.to_datetime(df["fundingTime"], unit="ms"),
            "bn_funding": df["fundingRate"].astype(float),
        }).drop_duplicates("time")
    return _cached(f"bn_funding_{symbol}.csv", refresh, fetch)


def _metrics_day(symbol, day):
    r = _request("GET", BN_METRICS.format(s=symbol, d=day))
    if r.status_code != 200:
        return None
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        return pd.read_csv(z.open(z.namelist()[0]))


def bn_metrics(symbol, start, end, refresh=False):
    def fetch():
        days = pd.date_range(start.normalize(), end.normalize() - pd.Timedelta(days=1), freq="D").strftime("%Y-%m-%d")
        with ThreadPoolExecutor(8) as pool:
            parts = [p for p in pool.map(lambda d: _metrics_day(symbol, d), days) if p is not None]
        print(f"Binance metrics {symbol}: {len(parts)}/{len(days)} days available")
        df = pd.concat(parts)
        return pd.DataFrame({
            "time": pd.to_datetime(df["create_time"]),
            "oi": df["sum_open_interest"].astype(float),
            "ls_top": df["sum_toptrader_long_short_ratio"].astype(float),
            "ls_all": df["count_long_short_ratio"].astype(float),
            "taker_ratio": df["sum_taker_long_short_vol_ratio"].astype(float),
        }).drop_duplicates("time").sort_values("time")
    return _cached(f"bn_metrics_{symbol}.csv", refresh, fetch)


def _asof(bars_close, series):
    """Last value strictly before each bar close (no look-ahead)."""
    left = pd.DataFrame({"time": bars_close.astype("datetime64[ns]")}).reset_index()
    series = series.dropna().assign(time=lambda d: d["time"].astype("datetime64[ns]")).sort_values("time")
    out = pd.merge_asof(left.sort_values("time"), series, on="time", allow_exact_matches=False)
    return out.set_index("index").sort_index().drop(columns="time")


def build_deriv_features(df, symbol, bar_delta, refresh=False):
    """Return DataFrame of derivatives features aligned to df's rows (df['timestamp'] = bar open time)."""
    base = symbol.split("/")[0]
    bn_sym = base + "USDT"
    start, end = df["timestamp"].iloc[0], df["timestamp"].iloc[-1] + bar_delta
    start_ms = int(start.timestamp() * 1000)
    close_time = df["timestamp"] + bar_delta

    hl = _asof(close_time, hl_funding(base, start_ms, refresh))
    bn = _asof(close_time, bn_funding(bn_sym, start_ms, refresh))
    mt = _asof(close_time, bn_metrics(bn_sym, start, end, refresh))

    f = pd.DataFrame(index=df.index)
    # funding: level, persistence, extremes vs recent history
    f["hl_funding"] = hl["hl_funding"]
    f["hl_funding_24"] = hl["hl_funding"].rolling(24).sum()
    f["hl_funding_z168"] = (hl["hl_funding"] - hl["hl_funding"].rolling(168).mean()) / hl["hl_funding"].rolling(168).std()
    f["hl_premium"] = hl["hl_premium"]
    f["bn_funding"] = bn["bn_funding"]
    f["funding_spread"] = hl["hl_funding"] - bn["bn_funding"] / 8  # per-hour HL vs Binance
    # open interest: flow and level vs recent history; OI rising with price vs against price
    log_oi = np.log(mt["oi"])
    f["oi_chg_1"] = log_oi.diff(1)
    f["oi_chg_24"] = log_oi.diff(24)
    f["oi_z168"] = (log_oi - log_oi.rolling(168).mean()) / log_oi.rolling(168).std()
    ret_24 = np.log(df["close"]).diff(24)
    f["oi_x_price_24"] = np.sign(ret_24) * f["oi_chg_24"]
    # positioning / flow
    f["ls_top"] = np.log(mt["ls_top"])
    f["ls_top_chg_24"] = f["ls_top"].diff(24)
    f["ls_all"] = np.log(mt["ls_all"])
    f["taker_24"] = np.log(mt["taker_ratio"]).rolling(24).mean()
    return f
