"""Per-game lines from the cached CollegeFootballData ``lines`` table.

One row per game: the close and, where the book stored one, the opener, from the first book in
``PROVIDER_ORDER`` that has the market (FanDuel when CFBD ever has it, else DraftKings, ESPN Bet,
Bovada, William Hill, consensus); a game with none of them takes the median of the other books
(``line_provider`` "median", no opener). Spread and total are picked separately, each with its own
book's opener, so open and close always come from the same book. CFBD stores openers from 2021
(Bovada; DraftKings and ESPN Bet from 2023) and no spread or total prices (moneylines only), so the
price columns are NaN and the backtest assumes -110.

Spreads are from the home side, negative = home favored (CFBD's convention, the same as the
play-by-play's ``spread``). CFBD's game ids are ESPN's, so ``attach`` joins on game id and flips the
sign when CFBD's home team is the other source's away team (neutral sites).

Only cached responses are read (``cfbd.get`` with the ``cli.FETCH_PLAN`` params, on a cache file that
exists): no API call is made from here; a season not cached is left out, with a log line.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from . import cfbd

log = logging.getLogger(__name__)

PROVIDER_ORDER = ("FanDuel", "DraftKings", "ESPN Bet", "Bovada", "William Hill", "consensus")
COLUMNS = ["game_id", "season", "week", "season_type", "start_date", "home_id", "away_id", "home_team",
           "away_team", "home_points", "away_points", "spread_close", "total_close", "spread_open", "total_open",
           "line_provider", "total_provider", "home_moneyline", "away_moneyline", "spread_price_home",
           "spread_price_away", "total_price_over", "total_price_under"]
ATTACH = ["spread_close", "total_close", "spread_open", "total_open", "line_provider"]


def _rank(provider) -> int | None:
    name = str(provider or "").lower()
    for i, p in enumerate(PROVIDER_ORDER):
        if name.startswith(p.lower()):
            return i
    return None


def _num(x) -> float:
    try:
        return float(x) if x is not None else np.nan
    except (TypeError, ValueError):
        return np.nan


def _market(rows: list[dict], close_key: str, open_key: str) -> tuple[float, float, str | None, dict | None]:
    have = [r for r in rows if np.isfinite(_num(r.get(close_key)))]
    ranked = sorted((r for r in have if _rank(r.get("provider")) is not None), key=lambda r: _rank(r["provider"]))
    if ranked:
        r = ranked[0]
        return _num(r[close_key]), _num(r.get(open_key)), r.get("provider"), r
    if have:
        return float(np.median([_num(r[close_key]) for r in have])), np.nan, "median", None
    return np.nan, np.nan, None, None


def pick_line(rows: list[dict]) -> dict:
    """The game's spread and total (close and opener) from CFBD line rows, by ``PROVIDER_ORDER``."""
    rows = list(rows or [])
    spread, spread_open, provider, row = _market(rows, "spread", "spreadOpen")
    total, total_open, total_provider, _ = _market(rows, "overUnder", "overUnderOpen")
    return {"spread_close": spread, "spread_open": spread_open, "line_provider": provider,
            "total_close": total, "total_open": total_open, "total_provider": total_provider,
            "home_moneyline": _num((row or {}).get("homeMoneyline")),
            "away_moneyline": _num((row or {}).get("awayMoneyline"))}


def load(seasons, data_dir: Path) -> pd.DataFrame:
    """``COLUMNS`` for every game in the cached CFBD ``lines`` of ``seasons`` (games without a line kept,
    NaN). A season with no cache (and no key) is left out."""
    out = []
    for s in sorted(set(int(s) for s in seasons)):
        if not cfbd.cache_path("lines", {"year": s}, Path(data_dir)).exists():
            log.info("CFBD lines for %s not cached (run cfbmodel fetch); left out", s)
            continue
        try:
            data = cfbd.get("lines", {"year": s}, Path(data_dir))
        except (cfbd.CFBDError, OSError, ValueError) as e:
            log.info("CFBD lines for %s unavailable (%s); left out", s, e)
            continue
        for g in data or []:
            out.append({"game_id": int(g["id"]), "season": int(g.get("season") or s), "week": g.get("week"),
                        "season_type": g.get("seasonType"), "start_date": g.get("startDate"),
                        "home_id": g.get("homeTeamId"), "away_id": g.get("awayTeamId"),
                        "home_team": g.get("homeTeam"), "away_team": g.get("awayTeam"),
                        "home_points": _num(g.get("homeScore")), "away_points": _num(g.get("awayScore")),
                        **pick_line(g.get("lines") or [])})
    df = pd.DataFrame(out).reindex(columns=COLUMNS)
    for c in ("spread_price_home", "spread_price_away", "total_price_over", "total_price_under"):
        df[c] = df[c].astype(float)
    if len(df):
        df["start_date"] = pd.to_datetime(df["start_date"], utc=True)
    return df


def attach(frame: pd.DataFrame, cf: pd.DataFrame) -> pd.DataFrame:
    """``cfbd_<col>`` for ``ATTACH`` columns, one row per row of ``frame`` (game_id, home_id),
    oriented to ``frame``'s home side."""
    res = pd.DataFrame(index=frame.index)
    e = cf.drop_duplicates("game_id").set_index("game_id") if len(cf) else None
    gid = frame["game_id"].astype("int64")

    def col(name):
        if e is None:
            return np.full(len(frame), np.nan)
        return pd.to_numeric(gid.map(e[name]), errors="coerce").astype("float64").to_numpy()
    own = pd.to_numeric(frame["home_id"], errors="coerce").astype("float64").to_numpy()
    flip = (own != col("home_id")) & (own == col("away_id"))
    sign = np.where(flip, -1.0, 1.0)
    res["cfbd_spread_close"] = col("spread_close") * sign
    res["cfbd_spread_open"] = col("spread_open") * sign
    res["cfbd_total_close"] = col("total_close")
    res["cfbd_total_open"] = col("total_open")
    prov = gid.map(e["line_provider"]) if e is not None else pd.Series(None, index=frame.index, dtype=object)
    res["cfbd_line_provider"] = pd.Series([p if isinstance(p, str) else None for p in prov],
                                          index=frame.index, dtype=object)
    return res


def agreement(a, b) -> dict:
    """How two spread series agree on rows where both exist: n, same_sign share, within_1_5 share
    (|a - b| <= 1.5), exact share, mean absolute difference and correlation."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    ok = np.isfinite(a) & np.isfinite(b)
    a, b = a[ok], b[ok]
    n = int(ok.sum())
    if n == 0:
        return {"n": 0}
    return {"n": n, "same_sign": float(np.mean(np.sign(a) == np.sign(b))),
            "within_1_5": float(np.mean(np.abs(a - b) <= 1.5)), "exact": float(np.mean(a == b)),
            "mean_abs_diff": float(np.mean(np.abs(a - b))),
            "corr": float(np.corrcoef(a, b)[0, 1]) if n > 2 else float("nan")}
