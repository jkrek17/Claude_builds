"""The college page's data: ``build`` returns the cfb.json dict (docs/superpowers/plans/cfb-site-json.md).

``weeks`` holds every regular-season week from week 1 through the current one, and ``games`` every
game of those weeks, so past weeks show their finals and the model's record. Once the bowls begin
(``schedule.season_info`` ``postseason``), ESPN's postseason (every bowl and playoff game) is one
more week, numbered one past the last regular-season week, named in ``week_labels`` (optional,
``{"16": "Bowls"}``) and made the current week. A game ESPN names (a bowl, a title game) carries
``note`` (optional).

The backtest verdict comes from ``research/cfb/RESULT.json`` when it exists (written by the scoring
run). Its shape::

    {"passed": true | false,
     "note": "one line for the page (optional)",
     "rulebook": {"spread": {"edge_min": 0.05, "segment": "all"}, "total": {...}},
     "backtest": {...the contract's backtest block...}}

Without the file the page says research only (``status.passed`` null) and no game is flagged as a
bet. No CollegeFootballData key is needed: games, lines and scores come from ESPN and the
play-by-play. The prior is the tuned one (``params["prior"]``, ``predict.prior_function``): the
carryover prior, or the CFBD prior, which reads only the CFBD cache and falls back to the carryover
prior (one log line) when the cache is missing, as in CI without a key.

Each game also carries ``line_seen_at`` (optional in the contract): when the run that saved its
sportsbook line saw it, before kickoff (``schedule.remember_lines``), or null.

``build_current`` picks the season: the current one, or in the offseason (July until the new
season's play-by-play is published) the last season, with a status note saying so.

The rating parameters are the tuned ones from ``research/cfb/tune_summary.json`` when it exists,
else ``TUNED_PARAMS`` (the packaged copy of that file's ``params``).
"""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import pandas as pd

from . import card, pbp, schedule

RESULT_PATH = Path(__file__).resolve().parents[2] / "research" / "cfb" / "RESULT.json"
TUNE_SUMMARY_PATH = Path(__file__).resolve().parents[2] / "research" / "cfb" / "tune_summary.json"
TUNED_PARAMS = {"prior_games": 4.0, "decay": 1.0, "regress": 0.2, "prior": "cfbd"}  # mirrors tune_summary.json
NUMERIC_PARAMS = ("prior_games", "decay", "regress")
RESEARCH_NOTE = "Research only: the model has not passed its backtest."
FAILED_NOTE = "Research only: the college model did not pass its backtest, so no pick here is a proven edge."
PASSED_NOTE = "The college model passed its backtest on held-out seasons. It is still unproven live."
OFFSEASON_NOTE = ("The {season} season has not started. This is the {last} season's final rankings and the "
                  "model's record. ")
OPTIONAL_GAME_KEYS = ["line_seen_at", "note"]
BOWLS_LABEL = "Bowls"
TUNE_SEASONS = "2014-2019, 2021-2022"
SCORED_SEASONS = "2023-2025"


def _market_block() -> dict:
    return {"n": 0, "win_rate": None, "roi": None, "clv_mean": None, "clv_t": None, "by_season": []}


def empty_backtest() -> dict:
    return {"tune_seasons": TUNE_SEASONS, "scored_seasons": SCORED_SEASONS, "passed": None,
            "markets": {"spread": _market_block(), "total": _market_block()}}


def load_result(path: Path | None = None) -> dict | None:
    """RESULT.json as a dict, or None when it does not exist."""
    path = Path(path) if path is not None else RESULT_PATH
    if not path.exists():
        return None
    return json.loads(path.read_text())


def tuned_params(path: Path | None = None) -> dict:
    """The tuned rating parameters: tune_summary.json's ``params``, else ``TUNED_PARAMS``."""
    path = Path(path) if path is not None else TUNE_SUMMARY_PATH
    try:
        params = json.loads(path.read_text())["params"]
    except (OSError, ValueError, KeyError, TypeError):
        return dict(TUNED_PARAMS)
    out = {k: float(params[k]) for k in NUMERIC_PARAMS if k in params}
    if not out:
        return dict(TUNED_PARAMS)
    if params.get("prior") in ("carryover", "cfbd"):
        out["prior"] = params["prior"]
    return out


def status(result: dict | None) -> dict:
    passed = None if result is None else result.get("passed")
    passed = passed if passed in (True, False) else None
    default = PASSED_NOTE if passed is True else FAILED_NOTE if passed is False else RESEARCH_NOTE
    note = (result or {}).get("note") or default
    return {"passed": passed, "note": note}


def backtest_block(result: dict | None) -> dict:
    out = empty_backtest()
    if result is None:
        return out
    b = result.get("backtest") or {}
    out.update({k: v for k, v in b.items() if k != "markets"})
    for m in ("spread", "total"):
        out["markets"][m].update((b.get("markets") or {}).get(m) or {})
    out["passed"] = status(result)["passed"]
    return out


def rulebook(result: dict | None) -> dict | None:
    """The frozen betting configuration with the verdict, or None (no bets) without a result."""
    if result is None:
        return None
    return {**(result.get("rulebook") or {}), "passed": status(result)["passed"]}


def clean(obj):
    """NaN and infinities to None, numpy scalars to Python, recursively."""
    if isinstance(obj, dict):
        return {k: clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if hasattr(obj, "item") and not isinstance(obj, (str, bytes)):
        obj = obj.item()
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def build(season: int, week: int | None, data_dir: Path, params: dict | None = None, prior_fn=None,
          result_path: Path | None = None, ctx: dict | None = None) -> dict:
    """The cfb.json dict for ``season`` with ``week`` as the current week (default ESPN's).

    ``params`` default to ``tuned_params()``."""
    info = schedule.season_info(season, data_dir)
    explicit = week
    week = int(week if week is not None else info["week"])
    weeks = [w for w in info["weeks"] if w <= week] or [week]
    if week not in weeks:
        weeks.append(week)
    result = load_result(result_path)
    rules = rulebook(result)
    if params is None:
        params = tuned_params()
    ctx = ctx or card.context(season, data_dir, params, prior_fn)
    games = []
    for w in sorted(weeks):
        games.extend(card.week_card(season, w, data_dir, rulebook=rules, ctx=ctx))
    labels = {}
    if info.get("postseason") and explicit is None:
        bowls = max([*info["weeks"], *weeks]) + 1
        post = card.week_card(season, 1, data_dir, rulebook=rules, ctx=ctx, season_type=schedule.POSTSEASON,
                              page_week=bowls)
        have = {g["game_id"] for g in games}
        post = [g for g in post if g["game_id"] not in have]
        if post:
            games.extend(post)
            weeks.append(bowls)
            week = bowls
            labels[str(bowls)] = BOWLS_LABEL
    seen = schedule.lines_seen(season, data_dir)
    for g in games:
        own = g.get("line_provider") not in (None, card.PBP_LINE)
        g["line_seen_at"] = seen.get(g["game_id"]) if own else None
    played = {w for w in weeks if any(g["week"] == w for g in games)}
    weeks = sorted(w for w in weeks if w in played or w == week)
    data = {
        "generated_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "season": int(season), "week": week, "weeks": weeks,
        **({"week_labels": labels} if labels else {}),
        "status": status(result),
        "games": games,
        "rankings": card.rankings(season, data_dir, ctx=ctx),
        "backtest": backtest_block(result),
    }
    return clean(data)


def build_current(data_dir: Path, week: int | None = None, result_path: Path | None = None,
                  today: dt.date | None = None, **kw) -> dict:
    """``build`` for the current season, or in the offseason for the last season with play-by-play.

    From July the current season is the coming one, whose play-by-play does not exist until it
    starts (a 404, ``pbp.available``); the page then shows the season before, with a note."""
    season = pbp.current_season(today)
    if pbp.available(season, data_dir):
        return build(season, week, data_dir, result_path=result_path, **kw)
    last = season - 1
    data = build(last, None, data_dir, result_path=result_path, **kw)
    data["status"]["note"] = OFFSEASON_NOTE.format(season=season, last=last) + data["status"]["note"]
    return data


def has_data(data: dict) -> bool:
    """False when there is nothing to show: no games and no rankings."""
    return bool(data.get("games") or data.get("rankings"))


def write(data: dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(data, allow_nan=False, separators=(",", ":")))
    part.replace(path)
