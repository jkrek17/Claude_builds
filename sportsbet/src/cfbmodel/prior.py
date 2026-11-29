"""Preseason prior from last season, returning production, talent, recruiting, the portal and coaching.

For each team and season S the inputs are:

* ``last_<side>_<m>``: last season's end-of-regular-season rebuilt rating (``predict.carryover_prior``
  with no regression: a zero-prior ridge with the run's ``prior_games`` and ``decay``). A team new to
  FBS takes the pooled FCS row.
* ``ret_off``: share of last season's offensive PPA that returns (CFBD ``player/returning``
  ``percentPPA``); ``ret_qb``: the passing share (``percentPassingPPA``), the quarterback proxy. CFBD
  has no defensive returning production, so the defense leans on last season, talent and recruiting.
* ``talent``: 247 team talent, weighted 0.5 / 0.3 / 0.2 over seasons S, S-1, S-2 (weights renormalized
  over the seasons present; CFBD has none for 2014).
* ``recruit``: mean recruiting points of the classes S-1 to S-4 present.
* ``portal_net``: stars brought in through the portal minus stars lost (a player without stars counts
  2); zero before 2021, when CFBD's portal data starts.
* ``new_coach``: 1 when the team's main head coach in S (most games) did not coach it in S-1.

``fit`` regresses each rating (target: that season's end-of-regular-season rebuilt rating) on the
features by ridge, on earlier seasons only; ``build`` applies the weights. ``new_coach`` does not move
a rating: it widens the prior (``sd_mult`` 1.3, which ``ratings`` reads as a weaker prior).

Teams are keyed by the play-by-play names the ratings use. CFBD tables name teams by school, so each
name is mapped to its CFBD team id (from CFBD ``games`` and ``teams/fbs``) and the id to the
play-by-play name (CFBD ids are ESPN ids). A team with no CFBD row (returning, talent or recruiting)
keeps its carryover prior row, and so does every team when the CFBD cache is missing and no key is
set (one log line): the model then runs exactly as with ``predict.carryover_prior``.

Only cached CFBD responses with the ``cli.FETCH_PLAN`` params are read (``cfbd.get`` on a cache file
that exists, for 2013 on): no API call is ever made from here, key or not; ``cfbmodel fetch`` fills
the cache.
Never use CFBD's SP+, SRS or Elo fields (the ``coaches`` table carries some): only the coach's id.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import pandas as pd

from . import cfbd, predict, ratings
from .cli import FETCH_PLAN
from .efficiency import METRICS

log = logging.getLogger(__name__)

CFBD_FIRST = 2013  # first season cached by ``cfbmodel fetch``
SKIP_TARGET = (2020,)  # the shortened season is never a training target
TALENT_W = (0.5, 0.3, 0.2)  # seasons S, S-1, S-2
RECRUIT_LAGS = (1, 2, 3, 4)
PORTAL_NO_STARS = 2.0
NEW_COACH_SD = 1.3
RIDGE = 10.0  # penalty on standardized features, intercept free
FEATURES = ["last", "last_x_ret", "ret_off", "ret_qb", "talent", "recruit", "portal_net"]
INPUTS = ["ret_off", "ret_qb", "talent", "recruit", "portal_net", "new_coach"]
SIDES = ("off", "def")

_PLAN = dict(FETCH_PLAN)
_CACHE: dict = {}


def clear_cache() -> None:
    """Forget the CFBD tables read in this process."""
    _CACHE.clear()


def _rating_cols() -> list[str]:
    return [f"{s}_{m}" for m in METRICS for s in SIDES]


# ---------------------------------------------------------------------------------------------
# CFBD tables
# ---------------------------------------------------------------------------------------------

def load(endpoint: str, season: int, data_dir: Path) -> list | None:
    """The cached CFBD response for ``endpoint`` and ``season`` (FETCH_PLAN params), or None.

    None when the season is before 2013 or the response is not cached: this never calls the API, even
    with a key set, so a run without the cache (CI) costs no CFBD calls and falls back to carryover."""
    if season < CFBD_FIRST:
        return None
    key = (str(data_dir), endpoint, int(season))
    params = {**_PLAN[endpoint], "year": int(season)}
    if key not in _CACHE and not cfbd.cache_path(endpoint, params, Path(data_dir)).exists():
        _CACHE[key] = None  # cache only: never spend CFBD calls here (``cfbmodel fetch`` fills the cache)
    if key not in _CACHE:
        try:
            _CACHE[key] = cfbd.get(endpoint, params, Path(data_dir))
        except (cfbd.CFBDError, OSError, ValueError) as e:
            log.debug("CFBD %s %s unavailable: %s", endpoint, season, e)
            _CACHE[key] = None
    return _CACHE[key]


def name_ids(season: int, data_dir: Path) -> dict:
    """CFBD team name -> CFBD team id, from ``games`` and ``teams/fbs`` of 2013 through ``season``."""
    key = (str(data_dir), "name_ids", int(season))
    if key in _CACHE:
        return _CACHE[key]
    out: dict = {}
    for y in range(CFBD_FIRST, season + 1):
        for g in load("games", y, data_dir) or []:
            for side in ("home", "away"):
                name, tid = g.get(f"{side}Team"), g.get(f"{side}Id")
                if name is not None and tid is not None:
                    out[name] = int(tid)
        for t in load("teams/fbs", y, data_dir) or []:
            if t.get("school") is not None and t.get("id") is not None:
                out[t["school"]] = int(t["id"])
    _CACHE[key] = out
    return out


def _by_id(rows, names: dict, value) -> dict:
    out = {}
    for r in rows or []:
        tid = names.get(r.get("team"))
        v = value(r)
        if tid is not None and v is not None:
            out[tid] = float(v)
    return out


def _coaches(season: int, data_dir: Path) -> dict:
    """team id -> {coach key: games} for ``season``."""
    out: dict = {}
    for c in load("coaches", season, data_dir) or []:
        who = c.get("id") or f"{c.get('firstName')} {c.get('lastName')}"
        for s in c.get("seasons") or []:
            if s.get("teamId") is None or int(s.get("year") or season) != season:
                continue
            out.setdefault(int(s["teamId"]), {})[who] = s.get("games") or 0
    return out


def raw(season: int, data_dir: Path) -> pd.DataFrame:
    """CFBD inputs by CFBD team id: INPUTS columns (NaN when absent). ``attrs["available"]`` is True
    when any of returning production, talent or recruiting exists for the season."""
    key = (str(data_dir), "raw", int(season))
    if key in _CACHE:
        return _CACHE[key].copy()
    names = name_ids(season, data_dir)
    ret = load("player/returning", season, data_dir) or []
    cols: dict[str, dict] = {
        "ret_off": _by_id(ret, names, lambda r: r.get("percentPPA")),
        "ret_qb": _by_id(ret, names, lambda r: r.get("percentPassingPPA")),
    }
    tal_num: dict = {}
    tal_den: dict = {}
    for w, y in zip(TALENT_W, (season, season - 1, season - 2)):
        for tid, v in _by_id(load("talent", y, data_dir), names, lambda r: r.get("talent")).items():
            tal_num[tid] = tal_num.get(tid, 0.0) + w * v
            tal_den[tid] = tal_den.get(tid, 0.0) + w
    cols["talent"] = {t: tal_num[t] / tal_den[t] for t in tal_num}
    rec: dict = {}
    for lag in RECRUIT_LAGS:
        for tid, v in _by_id(load("recruiting/teams", season - lag, data_dir), names,
                             lambda r: r.get("points")).items():
            rec.setdefault(tid, []).append(v)
    cols["recruit"] = {t: float(np.mean(v)) for t, v in rec.items()}
    portal: dict = {}
    for p in load("player/portal", season, data_dir) or []:
        v = float(p["stars"]) if p.get("stars") else PORTAL_NO_STARS
        for name, sign in ((p.get("destination"), 1.0), (p.get("origin"), -1.0)):
            tid = names.get(name)
            if tid is not None:
                portal[tid] = portal.get(tid, 0.0) + sign * v
    cols["portal_net"] = portal
    now, before = _coaches(season, data_dir), _coaches(season - 1, data_dir)
    cols["new_coach"] = {t: float(max(c, key=c.get) not in before[t]) for t, c in now.items() if c and t in before}
    ids = sorted(set().union(*[set(d) for d in cols.values()]))
    out = pd.DataFrame({c: pd.Series(d, dtype=float) for c, d in cols.items()}, index=pd.Index(ids, name="team_id"))
    out = out.reindex(columns=INPUTS)
    out.attrs["available"] = bool(ret) or bool(cols["talent"]) or bool(cols["recruit"])
    _CACHE[key] = out
    return out.copy()


# ---------------------------------------------------------------------------------------------
# Inputs, fit and build
# ---------------------------------------------------------------------------------------------

def _memo(cache: dict | None, key, make):
    if cache is None:
        return make()
    if key not in cache:
        cache[key] = make()
    return cache[key]


def end_ratings(season: int, tg_all: pd.DataFrame, params: dict | None = None) -> pd.DataFrame:
    """``season``'s end-of-regular-season ratings rebuilt from a zero prior (the prior's target)."""
    rows = tg_all[tg_all["season"] == season]
    if rows.empty:
        return predict.zero_prior()
    reg = rows[rows["season_type"] == "regular"] if "season_type" in rows else rows
    reg = reg if len(reg) else rows
    cutoff = pd.to_datetime(reg["start_date"], utc=True).max() + pd.Timedelta(seconds=1)
    cfg = {k: v for k, v in (params or {}).items() if k in ("prior_games", "decay")}
    return ratings.as_of(tg_all, cutoff, predict.zero_prior(), {**cfg, "season": season})[_rating_cols()]


def inputs(season: int, data_dir: Path, tg_all: pd.DataFrame, params: dict | None = None,
           cache: dict | None = None) -> pd.DataFrame:
    """One row per team (play-by-play name, the pooled FCS row included): last_<side>_<m>, INPUTS and
    ``has_cfbd``. ``attrs["available"]``: the season has CFBD data at all."""
    last = _memo(cache, ("last", season), lambda: predict.carryover_prior(season, tg_all, 0.0, params))
    cols = _rating_cols()
    names = predict.team_names(tg_all, season)  # CFBD/ESPN id -> play-by-play name
    teams = pd.Index(last.index.astype(object)).append(pd.Index(list(names.values()), dtype=object)).unique()
    out = last.reindex(teams)[cols]
    if ratings.FCS in last.index:  # a team seen only now (new to FBS) starts from the FCS row
        out = out.fillna(last.loc[ratings.FCS, cols])
    out = out.fillna(0.0).rename(columns={c: f"last_{c}" for c in cols})
    r = raw(season, data_dir)
    team_id = {name: tid for tid, name in names.items()}
    ids = [team_id.get(t) for t in out.index]
    vals = r.reindex([i if i is not None else -1 for i in ids])
    for c in INPUTS:
        out[c] = vals[c].to_numpy(float)
    out.loc[out.index == ratings.FCS, INPUTS] = np.nan
    out["has_cfbd"] = out[["ret_off", "talent", "recruit"]].notna().any(axis=1)
    out.index.name = "team"
    out.attrs["available"] = r.attrs.get("available", False)
    out.attrs["seeded"] = list(last.attrs.get("seeded", []))
    return out


def _z(s: pd.Series, mask: pd.Series, center_only: bool = False) -> np.ndarray:
    ref = s[mask & s.notna()]
    if ref.empty:
        return np.zeros(len(s))
    mu = ref.mean()
    sd = 1.0 if center_only else ref.std(ddof=0)
    z = (s - mu) / (sd if sd and np.isfinite(sd) and sd > 0 else 1.0)
    return z.fillna(0.0).to_numpy(float)


def features(x: pd.DataFrame, side: str, metric: str) -> np.ndarray:
    """FEATURES for one rating: inputs centred (returning shares) or standardized (talent, recruiting,
    portal) across this season's teams with CFBD rows; missing inputs sit at the mean."""
    ok = x["has_cfbd"].astype(bool)
    last = x[f"last_{side}_{metric}"].to_numpy(float)
    ret = _z(x["ret_off"], ok, center_only=True)
    return np.column_stack([
        last,
        last * ret if side == "off" else np.zeros(len(x)),
        ret,
        _z(x["ret_qb"], ok, center_only=True),
        _z(x["talent"], ok),
        _z(x["recruit"], ok),
        _z(x["portal_net"].fillna(0.0), ok),
    ])


def _ridge(X: np.ndarray, y: np.ndarray, lam: float) -> list[float]:
    """[intercept, *slopes] of a ridge on standardized columns, the intercept unpenalized."""
    mu, sd = X.mean(axis=0), X.std(axis=0)
    live = sd > 1e-12
    Xs = np.where(live, (X - mu) / np.where(live, sd, 1.0), 0.0)
    yc = y - y.mean()
    k = X.shape[1]
    b = np.linalg.solve(Xs.T @ Xs + lam * np.eye(k), Xs.T @ yc)
    beta = np.where(live, b / np.where(live, sd, 1.0), 0.0)
    return [float(y.mean() - mu @ beta), *(float(v) for v in beta)]


def fit(train_seasons, data_dir: Path, tg_all: pd.DataFrame, params: dict | None = None,
        cache: dict | None = None) -> dict:
    """Ridge weights per rating, fitted on ``train_seasons`` (each season's features against its own
    end-of-regular-season rebuilt rating). Teams in an FBS game that season with a CFBD row are used."""
    train = sorted(int(s) for s in train_seasons)
    xs, ys = [], []
    for t in train:
        x = inputs(t, data_dir, tg_all, params, cache)
        y = _memo(cache, ("end", t), lambda t=t: end_ratings(t, tg_all, params))
        rows = tg_all[tg_all["season"] == t]
        fbs = set(rows.loc[rows["team_fbs"].astype(bool), "team"])
        keep = x.index[x["has_cfbd"].astype(bool) & x.index.isin(y.index) & x.index.isin(list(fbs))]
        if len(keep):
            xs.append(x.loc[keep])
            ys.append(y.loc[keep])
    if not xs:
        raise ValueError(f"no CFBD prior training rows in {train}")
    coef, n = {}, 0
    for x, y in zip(xs, ys):
        n += len(x)
    for side in SIDES:
        for m in METRICS:
            X = np.vstack([features(x, side, m) for x in xs])
            Y = np.concatenate([y[f"{side}_{m}"].to_numpy(float) for y in ys])
            coef[f"{side}_{m}"] = _ridge(X, Y, RIDGE)
    return {"train_seasons": train, "features": list(FEATURES), "lambda": RIDGE, "n": n, "coef": coef}


def build(season: int, weights: dict, data_dir: Path, tg_all: pd.DataFrame, params: dict | None = None,
          cache: dict | None = None) -> pd.DataFrame:
    """The prior for ``season``: index team, off_<m>, def_<m>, sd_mult (1.3 with a new coach).

    Teams with CFBD rows get the fitted values; every other team (and the pooled FCS row) keeps its
    ``predict.carryover_prior`` row with the run's ``regress``."""
    if any(int(s) >= season for s in weights["train_seasons"]):
        raise ValueError("prior weights must be fitted on seasons before the one built")
    params = params or {}
    regress = float(params.get("regress", predict.DEFAULT_REGRESS))
    carry = _memo(cache, ("carry", season, regress),
                  lambda: predict.carryover_prior(season, tg_all, regress, params))
    x = inputs(season, data_dir, tg_all, params, cache)
    cols = _rating_cols()
    out = carry.reindex(carry.index.append(x.index.difference(carry.index)))[cols].copy()
    use = x.index[x["has_cfbd"].astype(bool)]
    for side in SIDES:
        for m in METRICS:
            c = f"{side}_{m}"
            b = np.asarray(weights["coef"][c])
            out.loc[use, c] = b[0] + features(x, side, m)[x.index.get_indexer(use)] @ b[1:]
    out = out.fillna(0.0)
    out["sd_mult"] = 1.0
    nc = x["new_coach"].reindex(out.index).fillna(0.0).to_numpy(float) > 0
    out.loc[nc, "sd_mult"] = NEW_COACH_SD
    out.index.name = "team"
    out.attrs.update(seeded=list(carry.attrs.get("seeded", [])), weights=weights, source="cfbd")
    return out


def train_seasons_for(season: int, tg_all: pd.DataFrame) -> list[int]:
    """Seasons before ``season`` that can train its prior: their previous season is in ``tg_all``."""
    have = set(int(s) for s in tg_all["season"].unique())
    return [t for t in sorted(have) if t < season and t - 1 in have and t not in SKIP_TARGET
            and t > predict.FIRST_SEASON]


def make_prior_fn(tg_all: pd.DataFrame, data_dir: Path, params: dict | None = None):
    """season -> preseason prior, for ``predict.season`` / ``card`` / ``site`` (``params["prior"] =
    "cfbd"``). Weights for season S use only seasons before S. Falls back to
    ``predict.carryover_prior`` (logged once per season) when S has no CFBD data or nothing earlier
    to fit on."""
    params = dict(params or {})
    regress = float(params.get("regress", predict.DEFAULT_REGRESS))
    cache: dict = {}
    weights: dict = {}
    logged: set = set()

    def carryover(season: int, why: str) -> pd.DataFrame:
        if season not in logged:
            log.info("prior %d: %s; using the carryover prior", season, why)
            logged.add(season)
        return predict.carryover_prior(season, tg_all, regress, params)

    def prior_fn(season: int) -> pd.DataFrame:
        if not raw(season, data_dir).attrs.get("available"):
            return carryover(season, "no CFBD data cached (run cfbmodel fetch)")
        train = [t for t in train_seasons_for(season, tg_all) if raw(t, data_dir).attrs.get("available")]
        if not train:
            return carryover(season, "no earlier season to fit the CFBD prior on")
        key = tuple(train)
        if key not in weights:
            try:
                weights[key] = fit(train, data_dir, tg_all, params, cache)
            except ValueError as e:
                weights[key] = None
                log.info("prior %d: %s", season, e)
        if weights[key] is None:
            return carryover(season, "CFBD prior fit failed")
        return build(season, weights[key], data_dir, tg_all, params, cache)

    return prior_fn
