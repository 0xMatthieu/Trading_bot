"""
Simple ML direction predictor with honest walk-forward evaluation.

Predicts sign of the next `horizon`-bar log return from OHLCV-derived features,
then checks whether the signal survives trading fees.

Usage:
    python ml_predict.py                                  # ETH/USDT 1h, Binance
    python ml_predict.py --symbol BTC/USDT --timeframe 15m --horizon 4
    python ml_predict.py --exchange hyperliquid --symbol ETH/USDC:USDC
    python ml_predict.py --refresh                        # re-download data
    python ml_predict.py --deriv --features all           # add funding + open interest (see deriv_data.py)
    python ml_predict.py --placebo 30                     # compare against time-shifted-label placebo runs

Reading the result:
    - Compare model accuracy/AUC against the baselines (majority, momentum).
      AUC ~0.50 = no signal.
    - "net_ret" is the strategy return after fees on out-of-sample folds only.
      If it is not clearly above buy & hold and consistent across folds, there is no edge.
"""
import argparse
import os
import time

import ccxt
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.model_selection import TimeSeriesSplit
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ml_cache")


# --------------------------------------------------------------------------- data
def fetch_ohlcv(exchange_name, symbol, timeframe, days, refresh=False):
    """Download OHLCV with pagination (public endpoint, no API key). Cached as CSV."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    fname = f"{exchange_name}_{symbol.replace('/', '-').replace(':', '-')}_{timeframe}.csv"
    path = os.path.join(CACHE_DIR, fname)
    if os.path.exists(path) and not refresh:
        df = pd.read_csv(path, parse_dates=["timestamp"])
        print(f"Loaded {len(df)} candles from cache {path}")
        return df

    ex = getattr(ccxt, exchange_name)({"enableRateLimit": True})
    tf_ms = ex.parse_timeframe(timeframe) * 1000
    since = ex.milliseconds() - days * 24 * 3600 * 1000
    rows = []
    while since < ex.milliseconds() - tf_ms:
        batch = ex.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=1000)
        if not batch:
            break
        rows.extend(batch)
        new_since = batch[-1][0] + tf_ms
        if new_since <= since:
            break
        since = new_since
        time.sleep(ex.rateLimit / 1000)
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("timestamp").sort_values("timestamp")
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    df = df.iloc[:-1]  # drop the still-forming last candle
    df.to_csv(path, index=False)
    print(f"Downloaded {len(df)} candles -> {path}")
    return df


# ----------------------------------------------------------------------- features
def rsi(close, period=14):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    return 100 - 100 / (1 + gain / loss)


def build_features(df, horizon, extra=None):
    """All features use data up to and including bar t. Target is return t -> t+horizon."""
    f = pd.DataFrame(index=df.index)
    logc = np.log(df["close"])
    r1 = logc.diff()

    for k in (1, 3, 6, 12, 24, 48):
        f[f"ret_{k}"] = logc.diff(k)
    for k in (12, 24, 72):
        f[f"vol_{k}"] = r1.rolling(k).std()
    f["vol_ratio"] = f["vol_12"] / f["vol_72"]
    f["rsi_14"] = rsi(df["close"], 14)
    f["ema_12_48"] = df["close"].ewm(span=12).mean() / df["close"].ewm(span=48).mean() - 1
    f["dist_high_48"] = df["close"] / df["high"].rolling(48).max() - 1
    f["dist_low_48"] = df["close"] / df["low"].rolling(48).min() - 1
    f["range"] = (df["high"] - df["low"]) / df["close"]
    f["body"] = (df["close"] - df["open"]) / df["close"]
    lv = np.log1p(df["volume"])
    f["vol_z_24"] = (lv - lv.rolling(24).mean()) / lv.rolling(24).std()
    hour = df["timestamp"].dt.hour
    dow = df["timestamp"].dt.dayofweek
    f["hour_sin"], f["hour_cos"] = np.sin(2 * np.pi * hour / 24), np.cos(2 * np.pi * hour / 24)
    f["dow_sin"], f["dow_cos"] = np.sin(2 * np.pi * dow / 7), np.cos(2 * np.pi * dow / 7)

    if extra is not None:
        f = f.join(extra)

    fwd = logc.shift(-horizon) - logc
    data = f.assign(fwd_ret=fwd, timestamp=df["timestamp"]).replace([np.inf, -np.inf], np.nan).dropna()
    data["y"] = (data["fwd_ret"] > 0).astype(int)
    return data


# --------------------------------------------------------------------- evaluation
def strategy_return(prob, fwd_ret, fee, threshold):
    """Long if prob > 0.5+thr, short if < 0.5-thr, else flat. Fee charged per unit turnover."""
    pos = np.where(prob > 0.5 + threshold, 1, np.where(prob < 0.5 - threshold, -1, 0))
    turnover = np.abs(np.diff(np.concatenate([[0], pos])))
    pnl = pos * fwd_ret - turnover * fee
    return pnl.sum(), (pos != 0).mean(), turnover.sum()


def evaluate(data, feats, horizon, fee, threshold, n_splits, placebo_seed=None):
    X, y, fwd = data[feats].values, data["y"].values, data["fwd_ret"].values

    models = {
        "logreg": lambda: make_pipeline(StandardScaler(), LogisticRegression(C=0.1, max_iter=1000)),
        "gbm": lambda: HistGradientBoostingClassifier(
            max_depth=3, learning_rate=0.03, max_iter=200, min_samples_leaf=200, l2_regularization=1.0,
            early_stopping=False, random_state=0,
        ),
    }
    # gap = horizon so training targets never overlap the test period (no look-ahead leak)
    tscv = TimeSeriesSplit(n_splits=n_splits, gap=horizon)
    rows = []
    for fold, (tr, te) in enumerate(tscv.split(X)):
        te = te[::horizon]  # non-overlapping trades in the test fold
        period = f"{data['timestamp'].iloc[te[0]]:%Y-%m-%d} -> {data['timestamp'].iloc[te[-1]]:%Y-%m-%d}"
        base = {"fold": fold, "period": period, "n_test": len(te)}

        rows.append({**base, "model": "buy&hold", "acc": y[te].mean(), "auc": np.nan,
                     "net_ret": fwd[te].sum(), "in_mkt": 1.0, "trades": 1})
        maj = float(y[tr].mean() > 0.5)
        rows.append({**base, "model": "majority", "acc": accuracy_score(y[te], np.full(len(te), maj)),
                     "auc": np.nan, "net_ret": np.nan, "in_mkt": np.nan, "trades": np.nan})
        mom_col = f"ret_{horizon}" if f"ret_{horizon}" in feats else "ret_1"
        mom_prob = np.where(data[mom_col].values[te] > 0, 1.0, 0.0)
        ret, in_mkt, trades = strategy_return(mom_prob, fwd[te], fee, threshold=0)
        rows.append({**base, "model": "momentum", "acc": accuracy_score(y[te], mom_prob),
                     "auc": np.nan, "net_ret": ret, "in_mkt": in_mkt, "trades": trades})

        y_tr = y[tr]
        if placebo_seed is not None:
            # circular shift of training labels: keeps label autocorrelation, breaks feature->label link
            rng = np.random.default_rng(placebo_seed * 100 + fold)
            y_tr = np.roll(y_tr, rng.integers(500, len(tr) - 500))
        for name, make in models.items():
            m = make().fit(X[tr], y_tr)
            p = m.predict_proba(X[te])[:, 1]
            ret, in_mkt, trades = strategy_return(p, fwd[te], fee, threshold)
            rows.append({**base, "model": name, "acc": accuracy_score(y[te], p > 0.5),
                         "auc": roc_auc_score(y[te], p), "net_ret": ret, "in_mkt": in_mkt, "trades": trades})
    return pd.DataFrame(rows), feats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exchange", default="binance")
    ap.add_argument("--symbol", default="ETH/USDT")
    ap.add_argument("--timeframe", default="1h")
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--horizon", type=int, default=1, help="bars ahead to predict")
    ap.add_argument("--fee", type=float, default=0.00045, help="cost per side (Hyperliquid taker ~0.045%%)")
    ap.add_argument("--threshold", type=float, default=0.02, help="only trade if |p-0.5| > threshold")
    ap.add_argument("--splits", type=int, default=5)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--deriv", action="store_true",
                    help="add funding / open-interest data (Binance + Hyperliquid, see deriv_data.py)")
    ap.add_argument("--features", choices=["price", "deriv", "all"], default=None,
                    help="feature set to model (default: all with --deriv, else price)")
    ap.add_argument("--placebo", type=int, default=0,
                    help="run N placebo trials (time-shifted labels) to see what luck alone produces")
    args = ap.parse_args()

    df = fetch_ohlcv(args.exchange, args.symbol, args.timeframe, args.days, args.refresh)
    extra = None
    if args.deriv:
        from deriv_data import build_deriv_features
        bar_delta = pd.Timedelta(seconds=ccxt.Exchange.parse_timeframe(args.timeframe))
        extra = build_deriv_features(df, args.symbol, bar_delta, args.refresh)
    data = build_features(df, args.horizon, extra)
    deriv_cols = list(extra.columns) if extra is not None else []
    price_cols = [c for c in data.columns if c not in ("fwd_ret", "y", "timestamp") and c not in deriv_cols]
    feature_set = args.features or ("all" if args.deriv else "price")
    feats = {"price": price_cols, "deriv": deriv_cols, "all": price_cols + deriv_cols}[feature_set]
    if not feats:
        ap.error("--features deriv needs --deriv")
    print(f"{len(data)} samples, up-ratio {data['y'].mean():.3f}, horizon {args.horizon} x {args.timeframe}, "
          f"fee {args.fee:.4%}/side, threshold {args.threshold}, features {feature_set} ({len(feats)})\n")

    if args.placebo:
        real = evaluate(data, feats, args.horizon, args.fee, args.threshold, args.splits)[0]
        real = real[real.model == "gbm"][["auc", "net_ret"]].mean()
        trials = []
        for seed in range(args.placebo):
            r = evaluate(data, feats, args.horizon, args.fee, args.threshold, args.splits, placebo_seed=seed)[0]
            trials.append(r[r.model == "gbm"][["auc", "net_ret"]].mean())
        trials = pd.DataFrame(trials)
        print(f"gbm real:    auc {real.auc:.4f}  net_ret {real.net_ret:.4f}")
        print(f"placebo x{args.placebo}: auc {trials.auc.mean():.4f} +/- {trials.auc.std():.4f}  "
              f"net_ret {trials.net_ret.mean():.4f} +/- {trials.net_ret.std():.4f}")
        print(f"p-value (placebo >= real): auc {(trials.auc >= real.auc).mean():.3f}  "
              f"net_ret {(trials.net_ret >= real.net_ret).mean():.3f}")
        return

    res = evaluate(data, feats, args.horizon, args.fee, args.threshold, args.splits)[0]
    pd.set_option("display.width", 200)
    print("Per fold (out-of-sample):")
    print(res.round(4).to_string(index=False))
    print("\nMean across folds:")
    summary = res.groupby("model")[["acc", "auc", "net_ret", "in_mkt", "trades"]].mean()
    summary["folds_profitable"] = res.groupby("model")["net_ret"].apply(lambda s: f"{(s > 0).sum()}/{s.notna().sum()}")
    print(summary.round(4).to_string())

    # what the last model leans on (logreg coefficients on standardized features)
    lr = make_pipeline(StandardScaler(), LogisticRegression(C=0.1, max_iter=1000)).fit(data[feats], data["y"])
    coefs = pd.Series(lr[-1].coef_[0], index=feats).sort_values(key=np.abs, ascending=False)
    print("\nTop logreg coefficients (full sample, standardized):")
    print(coefs.head(8).round(4).to_string())


if __name__ == "__main__":
    main()
