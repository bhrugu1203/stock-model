"""The live track record: every day's picks, saved permanently and scored against the S&P 500.

Unlike the backtest, nothing here can be tuned after the fact. Each morning's picks are appended
to data/live/picks.csv (committed to GitHub, so every row carries a date nobody can change).
A pick stays open until its holding period ends; then its final result is written into the file
and never changes again.

Prices in both files are what the stock really traded at that day. When a stock splits later, Yahoo restates all
its old prices but the files keep the original, so the split is applied when results are worked out (split_entry).
"""
import os

import pandas as pd

import config

LEDGER = os.path.join(config.CACHE_DIR, "live", "picks.csv")
VERSIONS = os.path.join(config.CACHE_DIR, "live", "versions.csv")
V_COLUMNS = ["date", "version", "ticker", "weight", "price", "sp500", "exit_date", "exit_price", "exit_sp500"]
COLUMNS = ["date", "months", "rank", "ticker", "price", "sp500", "probability",
           "exit_date", "exit_price", "exit_sp500", "model", "weight"]


def load():
    if not os.path.exists(LEDGER):
        return pd.DataFrame(columns=COLUMNS)
    ledger = pd.read_csv(LEDGER, dtype={"ticker": str})
    if "model" not in ledger.columns:            # picks before Nov 3, 2026 came from the random forest
        ledger["model"] = "forest"
    if "weight" not in ledger.columns:           # picks before Nov 4, 2026 were 15 equal-weighted stocks
        ledger["weight"] = float("nan")
    return ledger


def as_traded(price, ticker, day, splits):
    """Yahoo's price for `day`, with any split after that day undone: what the stock really traded at."""
    later = splits[(splits["ticker"] == ticker) & (splits["date"] > day)]
    return round(float(price) * float(later["ratio"].prod()), 2)


def split_entry(ledger, splits):
    """Each row's entry price in the same terms as its latest price: divided by every split since the pick was
    made (up to its exit, for closed picks). A $200 stock that split 10-for-1 counts as bought at $20."""
    factor = pd.Series(1.0, index=ledger.index)
    for s in splits[splits["date"] > ledger["date"].min()].itertuples():
        held = (ledger["ticker"] == s.ticker) & (ledger["date"] < s.date) & (
            ledger["exit_date"].isna() | (ledger["exit_date"].astype(str) >= s.date))
        factor[held] *= s.ratio
    return ledger["price"].astype(float) / factor


def record(date, horizons, monthly, spy, splits):
    """Add today's picks (once per trading day) and close any whose holding period has ended."""
    ledger = load()
    day = date.strftime("%Y-%m-%d")
    spy_now = float(spy.dropna().iloc[-1])
    prices = monthly.ffill().iloc[-1]
    new = [{"date": day, "months": h["months"], "rank": p["rank"], "ticker": p["ticker"],
            "price": as_traded(p["price"], p["ticker"], day, splits),
            "sp500": round(spy_now, 2), "probability": p["probability"], "model": config.MODEL_TYPE,
            "weight": p.get("weight")}
           for h in horizons for p in h["picks"]
           if not ((ledger["date"] == day) & (ledger["months"] == h["months"])).any()]
    if new:
        ledger = pd.concat([ledger, pd.DataFrame(new)], ignore_index=True)

    due = ledger["exit_date"].isna() & (
        pd.to_datetime(ledger["date"]) + ledger["months"].astype(int).apply(lambda m: pd.DateOffset(months=m))
        <= date)
    for i in ledger.index[due]:
        ledger.loc[i, ["exit_date", "exit_price", "exit_sp500"]] = [
            day, as_traded(prices.get(ledger.at[i, "ticker"], float("nan")), ledger.at[i, "ticker"], day, splits),
            round(spy_now, 2)]

    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    ledger[COLUMNS].to_csv(LEDGER, index=False)
    print(f"Live record: {len(new)} new picks saved, {int(due.sum())} closed, {len(ledger)} in total")
    return ledger


def scoreboard(ledger, monthly, spy, horizons, splits):
    """Summary per holding period and one row per pick date, for the website."""
    if ledger.empty:
        return {"started": None, "horizons": []}
    prices = monthly.ffill().iloc[-1]
    spy_now = float(spy.dropna().iloc[-1])
    df = ledger.copy()
    df["price"] = split_entry(df, splits)
    closed = df["exit_date"].notna()
    df["now"] = df["ticker"].map(prices).where(~closed, df["exit_price"])
    df["sp_now"] = df["exit_sp500"].where(closed, spy_now)
    df["ret"] = df["now"] / df["price"] - 1
    df["sp_ret"] = df["sp_now"] / df["sp500"] - 1
    df["beat"] = df["ret"] > df["sp_ret"]
    # each day's picks are one portfolio: weighted by company value (old equal-weight rows have no weight)
    df["w"] = df["weight"].fillna(1.0)
    df["w"] = df["w"] / df.groupby(["date", "months"])["w"].transform("sum")
    df["wret"] = (df["ret"] * df["w"]).fillna(0)
    df["wseen"] = df["w"].where(df["ret"].notna(), 0)      # a stock with no price yet doesn't count
    out = {"started": df["date"].min(), "horizons": []}
    for h in horizons:
        g = df[df["months"] == h["months"]]
        if g.empty:
            continue
        done, open_ = g[g["exit_date"].notna()], g[g["exit_date"].isna()]
        cohorts = g.groupby("date").agg(wret=("wret", "sum"), wseen=("wseen", "sum"), sp_ret=("sp_ret", "mean"),
                                        beat=("beat", "sum"), n=("ticker", "size"),
                                        closed=("exit_date", lambda s: s.notna().all()),
                                        tickers=("ticker", lambda s: " ".join(s.head(5))))
        cohorts["ret"] = cohorts["wret"] / cohorts["wseen"].where(cohorts["wseen"] > 0)
        out["horizons"].append({
            "months": h["months"], "label": h["label"],
            "picks": len(g), "closed": len(done), "open": len(open_),
            "closed_wins": int(done["beat"].sum()), "closed_losses": int((~done["beat"]).sum()),
            "open_beating": int(open_["beat"].sum()),
            "avg_ret": round(float(cohorts["ret"].mean()), 4), "avg_sp_ret": round(float(cohorts["sp_ret"].mean()), 4),
            "cohorts": [{"date": d, "ret": round(float(r.ret), 4), "sp_ret": round(float(r.sp_ret), 4),
                         "beat": int(r.beat), "n": int(r.n), "closed": bool(r.closed), "tickers": r.tickers}
                        for d, r in cohorts.sort_index(ascending=False).head(60).iterrows()],
            "first_picks": [{"ticker": r.ticker, "price": round(float(r.price), 2), "now": round(float(r.now), 2),
                             "ret": round(float(r.ret), 4), "sp_ret": round(float(r.sp_ret), 4)}
                            for r in g[g["date"] == g["date"].min()].sort_values("rank").itertuples()],
            "latest_date": g["date"].max(),
        })
    return out


def record_versions(date, portfolios, monthly, spy, splits):
    """Save today's portfolio for each alternative version (config.SHADOW_VERSIONS), once per trading day,
    and close each day's portfolio after config.SHADOW_MONTHS. Same rules as the official record."""
    ledger = pd.read_csv(VERSIONS, dtype={"ticker": str}) if os.path.exists(VERSIONS) else pd.DataFrame(columns=V_COLUMNS)
    day = date.strftime("%Y-%m-%d")
    spy_now = float(spy.dropna().iloc[-1])
    prices = monthly.ffill().iloc[-1]
    new = [{"date": day, "version": v, "ticker": t, "weight": round(float(w), 5),
            "price": as_traded(prices[t], t, day, splits), "sp500": round(spy_now, 2)}
           for v, ws in portfolios.items() if not ((ledger["date"] == day) & (ledger["version"] == v)).any()
           for t, w in ws.items() if w > 0]
    if new:
        ledger = pd.concat([ledger, pd.DataFrame(new)], ignore_index=True)
    due = ledger["exit_date"].isna() & (pd.to_datetime(ledger["date"]) + pd.DateOffset(months=config.SHADOW_MONTHS) <= date)
    for i in ledger.index[due]:
        ledger.loc[i, ["exit_date", "exit_price", "exit_sp500"]] = [
            day, as_traded(prices.get(ledger.at[i, "ticker"], float("nan")), ledger.at[i, "ticker"], day, splits),
            round(spy_now, 2)]
    os.makedirs(os.path.dirname(VERSIONS), exist_ok=True)
    ledger[V_COLUMNS].to_csv(VERSIONS, index=False)
    print(f"Alternative versions: {len({r['version'] for r in new})} saved today, {len(ledger)} rows in total")
    return ledger


def versions_board(ledger, monthly, spy, splits):
    """One row per version: how its daily portfolios have done since each was picked, against the S&P 500."""
    if ledger.empty:
        return None
    prices = monthly.ffill().iloc[-1]
    spy_now = float(spy.dropna().iloc[-1])
    df = ledger.copy()
    df["price"] = split_entry(df, splits)
    closed = df["exit_date"].notna()
    df["now"] = df["ticker"].map(prices).where(~closed, df["exit_price"])
    df["sp_now"] = df["exit_sp500"].where(closed, spy_now)
    df["ret"] = df["now"] / df["price"] - 1
    df["wret"] = (df["ret"] * df["weight"]).fillna(0)
    df["wseen"] = df["weight"].where(df["ret"].notna(), 0)
    rows = []
    for v, desc in config.SHADOW_VERSIONS.items():
        g = df[df["version"] == v]
        if g.empty:
            continue
        days = g.groupby("date").agg(wret=("wret", "sum"), wseen=("wseen", "sum"),
                                     sp=("sp_now", "first"), sp0=("sp500", "first"), n=("ticker", "size"))
        days["ret"] = days["wret"] / days["wseen"].where(days["wseen"] > 0)
        days["sp_ret"] = days["sp"] / days["sp0"] - 1
        last = g[g["date"] == g["date"].max()].sort_values("weight", ascending=False)
        rows.append({"version": v, "description": desc, "days": len(days),
                     "avg_ret": round(float(days["ret"].mean()), 4), "avg_sp_ret": round(float(days["sp_ret"].mean()), 4),
                     "days_ahead": int((days["ret"] > days["sp_ret"]).sum()),
                     "holdings": int(len(last)), "top": last["ticker"].iloc[0], "top_weight": round(float(last["weight"].iloc[0]), 4)})
    return {"started": df["date"].min(), "months": config.SHADOW_MONTHS, "versions": rows}
