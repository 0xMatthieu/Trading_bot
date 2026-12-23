"""
Cross-sectional (coin ranking) long/short test.

Every `hold` days: rank coins by a signal, go long the top K and short the bottom K
(equal weight, dollar neutral), hold, repeat. Market direction cancels out; only
relative performance matters.

PnL includes taker fees on turnover and perp funding (long pays, short receives).

Signals:
    - single factors, no training: momentum, reversal, funding, low-volatility...
    - ML: ridge and gradient boosting on cross-sectionally ranked features,
      trained walk-forward (past data only, gap = hold days)

Significance: placebo = randomly relabel coins (one fixed permutation of columns per trial),
so the placebo keeps the real signal's persistence and turnover (fees) but loses its link to
each coin. p-value = share of placebo Sharpes >= the real one.
Market exposure: alpha/beta from regressing net returns on the equal-weight coin index.

Usage:
    python cross_section.py                    # daily rebalance, top/bottom 5
    python cross_section.py --hold 7           # weekly rebalance
    python cross_section.py --oi               # add Binance open interest (slow first download)

Caveat: the coin list is today's liquid survivors -> survivorship bias.
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from deriv_data import bn_metrics, hl_funding  # noqa: E402
from ml_predict import fetch_ohlcv  # noqa: E402

COINS = ["BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "DOT", "LTC", "BCH", "TRX",
         "NEAR", "ATOM", "UNI", "AAVE", "ARB", "OP", "SUI", "APT", "INJ", "TIA", "FIL", "ETC"]


# --------------------------------------------------------------------------- data
def load_panel(coins, days, use_oi, refresh):
    """Daily panel: index=date (UTC day d, values known at end of day d), columns=(field, coin)."""
    close, volume, funding, oi = {}, {}, {}, {}
    for c in coins:
        px = fetch_ohlcv("binance", f"{c}/USDT", "1h", days, refresh).set_index("timestamp")
        d = px.resample("1D").agg({"close": "last", "volume": "sum"})
        close[c], volume[c] = d["close"], d["volume"] * d["close"]
        start_ms = int(px.index[0].timestamp() * 1000)
        fr = hl_funding(c, start_ms, refresh)
        # funding stamped at hour h pays for the hour ending at h -> belongs to the day containing h-1s
        fr["day"] = (fr["time"] - pd.Timedelta(seconds=1)).dt.floor("D")
        funding[c] = fr.groupby("day")["hl_funding"].sum()
        if use_oi:
            m = bn_metrics(f"{c}USDT", px.index[0], px.index[-1] + pd.Timedelta(hours=1), refresh)
            m["day"] = (m["time"] - pd.Timedelta(seconds=1)).dt.floor("D")
            oi[c] = m.groupby("day")["oi"].last()
    panel = {"close": pd.DataFrame(close), "dollar_vol": pd.DataFrame(volume), "funding": pd.DataFrame(funding)}
    if use_oi:
        panel["oi"] = pd.DataFrame(oi)
    idx = panel["close"].index
    panel = {k: v.reindex(idx) for k, v in panel.items()}
    # drop the last (possibly incomplete) day
    return {k: v.iloc[:-1] for k, v in panel.items()}


def cs_rank(df):
    """Cross-sectional percentile rank per date, centred to [-0.5, 0.5]."""
    return df.rank(axis=1, pct=True) - 0.5


def build_features(p, use_oi):
    logc = np.log(p["close"])
    r1 = logc.diff()
    raw = {
        "mom_1": logc.diff(1),
        "mom_3": logc.diff(3),
        "mom_7": logc.diff(7),
        "mom_14": logc.diff(14),
        "mom_30": logc.diff(30),
        "mom_30_skip7": logc.shift(7) - logc.shift(30),
        "vol_7": r1.rolling(7).std(),
        "vol_30": r1.rolling(30).std(),
        "dist_high_30": p["close"] / p["close"].rolling(30).max() - 1,
        "dvol_z_30": np.log(p["dollar_vol"]) - np.log(p["dollar_vol"]).rolling(30).mean(),
        "funding_1": p["funding"],
        "funding_7": p["funding"].rolling(7).sum(),
        "funding_30": p["funding"].rolling(30).sum(),
        "beta_proxy": r1.rolling(30).corr(r1.mean(axis=1)),
    }
    if use_oi:
        loi = np.log(p["oi"])
        raw["oi_chg_1"] = loi.diff(1)
        raw["oi_chg_7"] = loi.diff(7)
        raw["oi_vs_price_7"] = loi.diff(7) - logc.diff(7)
    return {k: cs_rank(v) for k, v in raw.items()}


# --------------------------------------------------------------------- portfolio
def portfolio(signal, fwd_ret, fwd_fund, k, fee):
    """signal/fwd_*: DataFrames on rebalance dates. Returns per-period net returns and stats."""
    sig = signal.where(fwd_ret.notna())
    rank = sig.rank(axis=1, ascending=False, method="first")
    n = sig.notna().sum(axis=1)
    w = pd.DataFrame(0.0, index=sig.index, columns=sig.columns)
    w[rank <= k] = 0.5 / k
    w[rank.gt(n.values[:, None] - k, axis=0) & sig.notna()] = -0.5 / k  # bottom k (dollar neutral, gross 1)
    w.loc[n < 2 * k] = 0.0
    turnover = w.diff().abs().sum(axis=1)
    turnover.iloc[0] = w.iloc[0].abs().sum()
    gross = (w * fwd_ret.fillna(0)).sum(axis=1)
    carry = -(w * fwd_fund.fillna(0)).sum(axis=1)  # long pays funding, short receives
    net = gross + carry - turnover * fee
    return net, gross, carry, turnover


def stats(net, periods_per_year):
    if net.std() == 0 or len(net) < 2:
        return dict(ann_ret=0.0, sharpe=0.0, max_dd=0.0)
    eq = net.cumsum()
    return dict(ann_ret=net.mean() * periods_per_year,
                sharpe=net.mean() / net.std() * np.sqrt(periods_per_year),
                max_dd=(eq - eq.cummax()).min())


def alpha_beta(net, mkt, periods_per_year):
    b = np.cov(net, mkt)[0, 1] / mkt.var()
    resid = net - b * mkt
    return b, resid.mean() * periods_per_year, resid.mean() / resid.std() * np.sqrt(len(resid))


def ic_series(signal, fwd_ret):
    return signal.corrwith(fwd_ret.rank(axis=1), axis=1, method="spearman").dropna()


def placebo_pvalue(signal, fwd_ret, fwd_fund, k, fee, ppy, real_sharpe, n, seed=0):
    rng = np.random.default_rng(seed)
    hits = 0
    for _ in range(n):
        perm = rng.permutation(signal.shape[1])
        s = pd.DataFrame(signal.values[:, perm], index=signal.index, columns=signal.columns)
        net = portfolio(s, fwd_ret, fwd_fund, k, fee)[0]
        hits += stats(net, ppy)["sharpe"] >= real_sharpe
    return hits / n


# -------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--hold", type=int, default=1, help="rebalance every N days")
    ap.add_argument("--k", type=int, default=5, help="coins long and coins short")
    ap.add_argument("--fee", type=float, default=0.00045, help="cost per unit turnover (taker)")
    ap.add_argument("--splits", type=int, default=5, help="walk-forward folds for ML models")
    ap.add_argument("--placebo", type=int, default=500)
    ap.add_argument("--oi", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    p = load_panel(COINS, args.days, args.oi, args.refresh)
    feats = build_features(p, args.oi)
    H = args.hold
    logc = np.log(p["close"])
    fwd_ret = np.exp(logc.shift(-H) - logc) - 1
    fwd_fund = p["funding"][::-1].rolling(H, min_periods=1).sum()[::-1].shift(-1)  # funding over next H days

    # rebalance dates: after 30-day warm-up, every H days, target known
    dates = fwd_ret.index[31:-H][::H]
    ppy = 365 / H
    F = {k: v.loc[dates] for k, v in feats.items()}
    R, FF = fwd_ret.loc[dates], fwd_fund.loc[dates]
    print(f"{len(COINS)} coins, {len(dates)} rebalances every {H}d, {dates[0]:%Y-%m-%d} -> {dates[-1]:%Y-%m-%d}, "
          f"long/short top/bottom {args.k}, fee {args.fee:.3%}\n")

    # ---- ML: walk-forward on stacked (date, coin) rows
    names = list(F)
    X = pd.concat({n: F[n].stack(future_stack=True) for n in names}, axis=1)
    y = cs_rank(R).stack(future_stack=True)
    ok = X.notna().all(axis=1) & y.notna()
    X, y = X[ok], y[ok]
    d_index = X.index.get_level_values(0)
    fold_edges = np.array_split(np.arange(len(dates)), args.splits + 1)
    test_dates_all, preds = [], {"ridge": [], "gbm": []}
    for f in range(1, args.splits + 1):
        test_d = dates[fold_edges[f]]
        train_end = test_d[0] - pd.Timedelta(days=H)  # gap so training targets end before test starts
        tr = d_index < train_end
        te = d_index.isin(test_d)
        models = {
            "ridge": Ridge(alpha=10.0),
            "gbm": HistGradientBoostingRegressor(max_depth=3, learning_rate=0.03, max_iter=200,
                                                 min_samples_leaf=100, l2_regularization=1.0,
                                                 early_stopping=False, random_state=0),
        }
        for m_name, m in models.items():
            m.fit(X[tr], y[tr])
            preds[m_name].append(pd.Series(m.predict(X[te]), index=X.index[te]))
        test_dates_all.extend(test_d)
    test_dates = pd.DatetimeIndex(test_dates_all)

    signals = {f"factor:{n}": F[n].loc[test_dates] for n in names}
    signals.update({f"factor:-{n}": -F[n].loc[test_dates] for n in names})  # both directions
    for m_name, parts in preds.items():
        signals[f"ml:{m_name}"] = pd.concat(parts).unstack().reindex(index=test_dates, columns=R.columns)

    Rt, FFt = R.loc[test_dates], FF.loc[test_dates]
    mkt = Rt.mean(axis=1)
    fold_of = pd.Series(np.concatenate([[i] * len(fold_edges[i]) for i in range(1, args.splits + 1)]),
                        index=test_dates)
    rows = []
    for s_name, sig in signals.items():
        net, gross, carry, to = portfolio(sig, Rt, FFt, args.k, args.fee)
        st = stats(net, ppy)
        ic = ic_series(sig, Rt)
        fold_ret = net.groupby(fold_of).sum()
        rows.append(dict(signal=s_name, ic=ic.mean(), ic_t=ic.mean() / ic.std() * np.sqrt(len(ic)),
                         gross_ann=gross.mean() * ppy, carry_ann=carry.mean() * ppy,
                         fee_ann=(to * args.fee).mean() * ppy, net_ann=st["ann_ret"], sharpe=st["sharpe"],
                         max_dd=st["max_dd"], **dict(zip(["beta", "alpha_ann", "alpha_t"], alpha_beta(net, mkt, ppy))),
                         folds_pos=f"{(fold_ret > 0).sum()}/{len(fold_ret)}"))
    res = pd.DataFrame(rows).sort_values("sharpe", ascending=False)

    # placebo for ML models and the top 5 factors (by sharpe) - note: picking top factors is itself data-mining
    to_test = ["ml:ridge", "ml:gbm"] + [s for s in res.signal if s.startswith("factor")][:5]
    pv = {}
    for s_name in to_test:
        real = res.loc[res.signal == s_name, "sharpe"].iloc[0]
        pv[s_name] = placebo_pvalue(signals[s_name], Rt, FFt, args.k, args.fee, ppy, real, args.placebo)
    res["p_placebo"] = res.signal.map(pv)

    pd.set_option("display.width", 220)
    print(f"Out-of-sample {test_dates[0]:%Y-%m-%d} -> {test_dates[-1]:%Y-%m-%d} "
          f"({len(signals)} signals tested; {len(names) * 2} factor variants = data-mining risk)\n")
    fmt = res.copy()
    for c in ["gross_ann", "carry_ann", "fee_ann", "net_ann", "max_dd", "alpha_ann"]:
        fmt[c] = fmt[c].map("{:+.1%}".format)
    print(fmt.round(3).to_string(index=False))


if __name__ == "__main__":
    main()
