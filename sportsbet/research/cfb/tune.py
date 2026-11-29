"""Tune the college model on the tune seasons only (2015-2019, 2021-2022). Never touches 2023 on.

Two preseason priors are compared in one run (``--prior both``, the default): the carryover prior
(last season's ratings times 1 - regress) and the CFBD prior (``cfbmodel.prior``: last season,
returning production, talent, recruiting, portal and coaching, fitted on earlier seasons only).

For each prior, step 1 picks the rating parameters by margin RMSE against results (not by betting
return); MAE is reported beside it. The carryover grid is prior_games x decay x regress (18); the
CFBD grid is prior_games x decay (9) with regress 0.2, which only touches teams without CFBD rows
and 2015, whose prior has no earlier season to fit on. Step 2 runs the 24 betting configurations
(2 markets x 3 edge thresholds x 4 segments) with those parameters and logs every one, then the same
24 at the CFBD opener for 2021-2022 (the seasons with stored openers), with closing-line value from
open to close in the same book.

Lines: the play-by-play close, else ESPN's, else CFBD's (``cfbmodel.lines``, provider order FanDuel,
DraftKings, ESPN Bet, Bovada, William Hill, consensus); ESPN's opener and prices only go with its
close and CFBD's opener only with CFBD's close. CFBD's spread is from the home side like the
play-by-play's; the agreement on games with both is reported. ``backtest.opener_staleness`` is run
on the 2021-2022 CFBD openers.

Each tune season's distribution (widths and the shrinkage betas of ``dist.fit_shrink``) is fitted on
earlier seasons only, 2014 always among them: 2015's on 2014 alone. 2014 has no earlier season, so
its model numbers come from the points fit on 2014 itself (the fit that predicts 2015); the tune
seasons' numbers are out of sample.

Usage:  python research/cfb/tune.py [DATA_DIR] [--prior carryover|cfbd|both]
"""
from __future__ import annotations

import argparse
import itertools
import json
import logging
import time
from pathlib import Path

import numpy as np
import pandas as pd

from cfbmodel import backtest, dist, lines, pbp, predict
from cfbmodel import card

FIRST = 2014  # first season with play-by-play: in every season's training, never tuned on
TUNE = [2015, 2016, 2017, 2018, 2019, 2021, 2022]
OPENER_SEASONS = [2021, 2022]  # CFBD stores openers from 2021
GRIDS = {
    "carryover": {"prior_games": [2.0, 4.0, 8.0], "decay": [0.95, 0.97, 1.0], "regress": [0.2, 0.5]},
    "cfbd": {"prior_games": [2.0, 4.0, 8.0], "decay": [0.95, 0.97, 1.0], "regress": [0.2]},
}
EDGES = [0.02, 0.05, 0.08]
OUT = Path(__file__).resolve().parent
DETAIL = ["spread_open", "total_open", "spread_price_home", "spread_price_away", "total_price_over",
          "total_price_under"]


def games_frame(seasons, data_dir: Path) -> pd.DataFrame:
    """Conference names per game from the play-by-play (FBS games only matter for betting)."""
    rows = []
    for s in seasons:
        p = pbp.load(s, data_dir)
        rows.append(p.groupby("game_id", as_index=False).agg(
            home_conf=("home_team_conference", "first"), away_conf=("away_team_conference", "first")))
    return pd.concat(rows, ignore_index=True)


def predictions(params: dict, seasons, data_dir: Path) -> pd.DataFrame:
    """Each season is fitted on every earlier season from 2014 (the first with play-by-play), 2020 left out."""
    return pd.concat([predict.season(s, data_dir, dict(params, train_seasons=[y for y in range(2014, s) if y != 2020]))
                      for s in seasons], ignore_index=True)


def first_season(params: dict, data_dir: Path) -> pd.DataFrame:
    """2014's FBS games with lines, scores and model numbers from the points fit on 2014 (it predicts 2015)."""
    m = predict.model(FIRST + 1, data_dir, dict(params, train_seasons=[FIRST]))
    return card.paired_predictions(m["history"], m["coef"])


def rmse(e) -> float:
    e = np.asarray(e, dtype=float)
    e = e[np.isfinite(e)]
    return float(np.sqrt(np.mean(e ** 2)))


def mae(e) -> float:
    e = np.asarray(e, dtype=float)
    e = e[np.isfinite(e)]
    return float(np.mean(np.abs(e)))


def betting_games(preds: pd.DataFrame, confs: pd.DataFrame, cf: pd.DataFrame | None = None) -> pd.DataFrame:
    """FBS vs FBS regular-season games with closing lines: the play-by-play's, else ESPN's, else CFBD's.

    ESPN's opener and prices only go with its close, CFBD's opener only with CFBD's close. ``pbp_spread``
    keeps the play-by-play spread and ``cfbd_*`` CFBD's line (oriented to the play-by-play home side)."""
    g = preds[(preds.season_type == "regular") & preds.home_fbs & preds.away_fbs].merge(confs, on="game_id")
    g = g.rename(columns={"spread": "spread_close", "over_under": "total_close"})
    g["pbp_spread"] = g["spread_close"]
    for col in DETAIL:
        if col not in g:
            g[col] = np.nan
    g["spread_source"] = np.where(g["spread_close"].notna(), "pbp", None)
    g["total_source"] = np.where(g["total_close"].notna(), "pbp", None)
    for close, espn, cols, src in (("spread_close", "spread_close_espn", DETAIL[0:1] + DETAIL[2:4], "spread_source"),
                                   ("total_close", "total_close_espn", DETAIL[1:2] + DETAIL[4:6], "total_source")):
        if espn not in g:
            continue
        use_espn = g[close].isna() & g[espn].notna()
        same = g[espn].notna() & (g[close] == g[espn])
        g.loc[use_espn, close] = g.loc[use_espn, espn]
        g.loc[use_espn, src] = "espn"
        g.loc[~(use_espn | same), cols] = np.nan
    if cf is not None and len(cf):
        g = pd.concat([g.reset_index(drop=True), lines.attach(g.reset_index(drop=True), cf)], axis=1)
        for close, open_, src in (("spread_close", "spread_open", "spread_source"),
                                  ("total_close", "total_open", "total_source")):
            use = g[close].isna() & g[f"cfbd_{close}"].notna()
            g.loc[use, close] = g.loc[use, f"cfbd_{close}"]
            g.loc[use, open_] = g.loc[use, f"cfbd_{open_}"]
            g.loc[use, src] = "cfbd"
    return g


def opener_bets(part: pd.DataFrame, market: str, edge: float, seg: str, fit: dict) -> pd.DataFrame:
    """Bets at CFBD's opener (at -110: CFBD stores no prices), with closing-line value from that opener
    to the same book's close (positive = the close moved to the bet's side)."""
    o = part.copy()
    for c in DETAIL[2:]:
        o[c] = np.nan
    if market == "spread":
        o["spread_close"], o["spread_open"] = o["cfbd_spread_open"], o["cfbd_spread_close"]
    else:
        o["total_close"], o["total_open"] = o["cfbd_total_open"], o["cfbd_total_close"]
    b = backtest.bets(o[["game_id", "margin", "total"]], o.drop(columns=["margin", "total"]), market, edge, seg, fit)
    b["clv_points"] = -b["clv_points"]  # bets() measures open - close from the close; here the bet is the open
    return b


def _summ(b: pd.DataFrame) -> dict:
    s = backtest.summary(b)
    return {k: s[k] for k in ("n", "win_rate", "roi_110", "clv_mean", "clv_t", "n_clv")}


def run(kind: str, data_dir: Path, confs: pd.DataFrame, cf: pd.DataFrame) -> dict:
    """Step 1 and step 2 for one prior. Returns the summary dict plus the param log and result frames."""
    log, best = [], None
    for values in itertools.product(*GRIDS[kind].values()):
        params = dict(zip(GRIDS[kind], values), prior=kind)
        pr = betting_games(predictions(params, TUNE, data_dir), confs, cf)
        em = pr.home_points - pr.away_points - pr.margin
        et = pr.home_points + pr.away_points - pr.total
        row = dict(params, margin_rmse=rmse(em), margin_mae=mae(em), total_rmse=rmse(et), total_mae=mae(et),
                   n=len(pr))
        log.append(row)
        print(kind, params, {k: round(row[k], 3) for k in ("margin_rmse", "margin_mae", "total_rmse", "total_mae")},
              flush=True)
        if best is None or row["margin_rmse"] < best[0]["margin_rmse"]:
            best = (row, params, pr)
    chosen, params, g = best
    actual_m = g.home_points - g.away_points
    actual_t = g.home_points + g.away_points
    s, t = g[g.spread_close.notna()], g[g.total_close.notna()]
    sm, st = s.home_points - s.away_points, t.home_points + t.away_points
    early = s[s.week <= backtest.EARLY_WEEK]
    em_ = early.home_points - early.away_points
    on_line = {"n_spread": len(s), "spread_sources": s.spread_source.value_counts().to_dict(),
               "model_margin_rmse": rmse(sm - s.margin), "line_margin_rmse": rmse(sm + s.spread_close),
               "model_margin_mae": mae(sm - s.margin), "line_margin_mae": mae(sm + s.spread_close),
               "n_total": len(t), "total_sources": t.total_source.value_counts().to_dict(),
               "model_total_rmse": rmse(st - t.total), "line_total_rmse": rmse(st - t.total_close),
               "model_total_mae": mae(st - t.total), "line_total_mae": mae(st - t.total_close),
               "n_early": len(early), "early_model_margin_mae": mae(em_ - early.margin),
               "early_line_margin_mae": mae(em_ + early.spread_close),
               "early_model_margin_rmse": rmse(em_ - early.margin),
               "early_line_margin_rmse": rmse(em_ + early.spread_close)}
    by_season = {}
    for season, x in s.groupby("season"):
        xm = x.home_points - x.away_points
        by_season[int(season)] = {"n": len(x), "model_mae": mae(xm - x.margin), "line_mae": mae(xm + x.spread_close)}
    on_line["by_season"] = by_season
    print(kind, "chosen", params, flush=True)
    print(kind, "on games with a line", {k: (round(v, 3) if isinstance(v, float) else v) for k, v in on_line.items()
                                         if k != "by_season"}, flush=True)

    cols = ["season", "spread_close", "total_close", "home_points", "away_points", "margin", "total"]
    known = pd.concat([first_season(params, data_dir)[cols], g[cols]], ignore_index=True)
    rows, open_rows, betas, probs = [], [], {}, []
    for season in TUNE:  # distributions fitted on earlier seasons only, 2014 always among them
        hist = known[known.season < season].dropna(subset=["spread_close", "total_close", "home_points"])
        fit = dist.fit(hist)
        betas[season] = {"beta_margin": fit["beta_margin"], "beta_total": fit["beta_total"],
                         "train_seasons": sorted(int(x) for x in hist.season.unique())}
        print(kind, season, "betas", round(fit["beta_margin"], 3), round(fit["beta_total"], 3), flush=True)
        part = g[g.season == season]
        pm = part[["game_id", "margin", "total"]]
        rest = part.drop(columns=["margin", "total"])
        for market in ("spread", "total"):  # every game's chance on the picked side
            probs.append(backtest.bets(pm, rest, market, -1.0, "all", fit).assign(market=market))
        for market, edge, seg in itertools.product(["spread", "total"], EDGES, backtest.SEGMENTS):
            rows.append(dict(season=season, market=market, edge_min=edge, segment=seg,
                             bets=backtest.bets(pm, rest, market, edge, seg, fit)))
            if season in OPENER_SEASONS and "cfbd_spread_open" in part:
                open_rows.append(dict(season=season, market=market, edge_min=edge, segment=seg,
                                      bets=opener_bets(part, market, edge, seg, fit)))

    def table(rs, extra=False):
        out = []
        key = lambda r: (r["market"], r["edge_min"], r["segment"])  # noqa: E731
        for (market, edge, seg), grp in itertools.groupby(sorted(rs, key=key), key=key):
            b = pd.concat([r["bets"] for r in grp], ignore_index=True)
            sm_ = backtest.summary(b)
            row = dict(prior=kind, market=market, edge_min=edge, segment=seg, n=sm_["n"], win_rate=sm_["win_rate"],
                       roi_110=sm_["roi_110"],
                       seasons_positive=sum(1 for x in sm_["by_season"] if (x["roi_110"] or -1) > 0),
                       seasons=len(sm_["by_season"]))
            if extra:
                row.update(clv_mean=sm_["clv_mean"], clv_t=sm_["clv_t"], n_clv=sm_["n_clv"])
            out.append(row)
        return pd.DataFrame(out)
    res = table(rows)
    res_open = table(open_rows, extra=True)
    print(res.to_string(index=False), flush=True)
    print(kind, "at the CFBD opener, 2021-2022", flush=True)
    print(res_open.to_string(index=False), flush=True)
    allp = pd.concat(probs, ignore_index=True)
    chances = {m: {"n": int(len(x)), "share_above_65": float((x.prob > 0.65).mean()),
                   "max": float(x.prob.max()), "hit_rate": float(x.result.mean())}
               for m, x in allp.groupby("market")}
    summary = {"params": params, "selected_by": "margin_rmse",
               "model_margin_rmse": chosen["margin_rmse"], "model_margin_mae": chosen["margin_mae"],
               "line_margin_rmse": rmse(actual_m + g.spread_close), "line_margin_mae": mae(actual_m + g.spread_close),
               "model_total_rmse": chosen["total_rmse"], "model_total_mae": chosen["total_mae"],
               "line_total_mae": mae(actual_t - g.total_close),
               "on_line": on_line, "betas": betas, "picked_side_chances": chances,
               "results_24": res.to_dict(orient="records"), "opener_24_2021_2022": res_open.to_dict(orient="records")}
    return {"summary": summary, "log": pd.DataFrame(log), "results": res, "opener": res_open, "games": g}


def lines_report(g: pd.DataFrame, cf: pd.DataFrame) -> dict:
    """CFBD vs play-by-play spread agreement and opener staleness on CFBD's 2021-2022 openers."""
    both = g[g.pbp_spread.notna() & g.cfbd_spread_close.notna()]
    agree = lines.agreement(both.cfbd_spread_close, both.pbp_spread)
    agree_flipped = lines.agreement(-both.cfbd_spread_close, both.pbp_spread)
    by_season = {int(s): lines.agreement(x.cfbd_spread_close, x.pbp_spread) for s, x in both.groupby("season")}
    o = cf[cf.season.isin(OPENER_SEASONS) & (cf.season_type == "regular")].copy()
    o = o[o.spread_open.notna() & o.spread_close.notna() & o.home_points.notna()]
    o = o.rename(columns={"home_team": "home", "away_team": "away"})
    stale = {"all": backtest.opener_staleness(o), "n_games": int(len(o)),
             "providers": o.line_provider.value_counts().to_dict()}
    for s, x in o.groupby("season"):
        stale[int(s)] = backtest.opener_staleness(x)
    fbs = o[o.game_id.isin(g.game_id)]
    stale["fbs_vs_fbs"] = backtest.opener_staleness(fbs)
    stale["n_fbs_vs_fbs"] = int(len(fbs))
    move = (o.spread_open - o.spread_close).abs()
    stale["share_moved"] = float((move > 0).mean())
    stale["mean_abs_move"] = float(move.mean())
    return {"agreement_cfbd_vs_pbp": agree, "agreement_if_cfbd_sign_flipped": agree_flipped,
            "agreement_by_season": by_season, "staleness_t": stale}


def main(data_dir: Path, kinds: list[str]) -> None:
    t0 = time.time()
    logging.basicConfig(level=logging.WARNING)
    confs = games_frame(TUNE, data_dir)
    cf = lines.load(TUNE, data_dir)
    out, logs, results, opens = {}, [], [], []
    for kind in kinds:
        r = run(kind, data_dir, confs, cf)
        out[kind] = r["summary"]
        logs.append(r["log"])
        results.append(r["results"])
        opens.append(r["opener"])
        last_games = r["games"]
    rep = lines_report(last_games, cf)
    print("lines", json.dumps(rep, indent=1, default=float), flush=True)
    pd.concat(logs, ignore_index=True).to_csv(OUT / "tune_params.csv", index=False)
    pd.concat(results, ignore_index=True).to_csv(OUT / "tune_results.csv", index=False)
    pd.concat(opens, ignore_index=True).to_csv(OUT / "tune_opener_2021_2022.csv", index=False)
    best = min(out, key=lambda k: out[k]["model_margin_rmse"])
    summary = {"params": out[best]["params"], "selected_by": "margin_rmse over both priors",
               "best_prior": best, "priors": out, "lines": rep, "minutes": round((time.time() - t0) / 60, 1)}
    json.dump(summary, open(OUT / "tune_summary.json", "w"), indent=2, default=float)
    print("best prior", best, out[best]["params"], "minutes", summary["minutes"], flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("data_dir", nargs="?", type=Path, default=Path.home() / ".cache" / "cfbmodel")
    ap.add_argument("--prior", choices=["carryover", "cfbd", "both"], default="both")
    a = ap.parse_args()
    main(a.data_dir, ["carryover", "cfbd"] if a.prior == "both" else [a.prior])
