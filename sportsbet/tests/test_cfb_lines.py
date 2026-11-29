import json
import math

import numpy as np
import pandas as pd
import pytest

from cfbmodel import cfbd, lines


def L(provider, spread, total=None, spread_open=None, total_open=None):
    return {"provider": provider, "spread": spread, "overUnder": total, "spreadOpen": spread_open,
            "overUnderOpen": total_open, "homeMoneyline": None, "awayMoneyline": None}


def test_pick_line_provider_priority():
    rows = [L("consensus", -3.0, 50), L("Bovada", -3.5, 51, -2.5, 52), L("DraftKings", -4.0, 52, -3.0, 53),
            L("teamrankings", -9.0, 40)]
    p = lines.pick_line(rows)
    assert (p["spread_close"], p["spread_open"], p["line_provider"]) == (-4.0, -3.0, "DraftKings")
    assert (p["total_close"], p["total_open"]) == (52, 53)
    assert lines.pick_line(rows + [L("FanDuel", -4.5, 49)])["line_provider"] == "FanDuel"
    p = lines.pick_line([L("William Hill (New Jersey)", -1.0, 44), L("Bovada", -2.0, 45, -1.0, 46)])
    assert p["line_provider"] == "Bovada" and p["spread_open"] == -1.0
    p = lines.pick_line([L("William Hill (New Jersey)", -1.0, 44), L("consensus", -2.0, 45)])
    assert p["line_provider"] == "William Hill (New Jersey)" and math.isnan(p["spread_open"])


def test_pick_line_skips_empty_markets_and_falls_back_to_median():
    p = lines.pick_line([L("DraftKings", None, 55), L("Bovada", -6.0, None, -7.0)])
    assert p["spread_close"] == -6.0 and p["line_provider"] == "Bovada" and p["spread_open"] == -7.0
    assert p["total_close"] == 55 and p["total_provider"] == "DraftKings"
    p = lines.pick_line([L("teamrankings", -3.0, 50), L("numberfire", -5.0, 54), L("Caesars", -4.5, 53)])
    assert p["spread_close"] == -4.5 and p["line_provider"] == "median" and p["total_close"] == 53
    p = lines.pick_line([])
    assert math.isnan(p["spread_close"]) and p["line_provider"] is None


def write_lines(data_dir, season, data):
    path = cfbd.cache_path("lines", {"year": season}, data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def game(gid, home_id, away_id, ls, week=1):
    return {"id": gid, "season": 2021, "seasonType": "regular", "week": week, "startDate": "2021-09-04T16:00:00.000Z",
            "homeTeamId": home_id, "homeTeam": f"H{home_id}", "awayTeamId": away_id, "awayTeam": f"A{away_id}",
            "homeScore": 30, "awayScore": 20, "lines": ls}


def test_load_reads_the_cache_and_keeps_games_without_lines(tmp_path):
    write_lines(tmp_path, 2021, [game(1, 10, 20, [L("Bovada", -7.0, 50, -6.5, 49)]), game(2, 30, 40, [])])
    out = lines.load([2021], tmp_path)
    assert len(out) == 2
    a = out.set_index("game_id")
    assert a.loc[1, "spread_close"] == -7.0 and a.loc[1, "spread_open"] == -6.5 and a.loc[1, "home_points"] == 30
    assert np.isnan(a.loc[2, "spread_close"])
    assert np.isnan(a.loc[1, "spread_price_home"])  # CFBD has no spread prices


def test_load_without_cache_or_key_is_empty(tmp_path):
    out = lines.load([2021], tmp_path)
    assert out.empty and "spread_close" in out


def test_attach_orients_to_the_frame_home_side():
    cf = pd.DataFrame({"game_id": [1, 2], "home_id": [10, 30], "away_id": [20, 40], "spread_close": [-7.0, 3.0],
                       "total_close": [50.0, 44.0], "spread_open": [-6.5, np.nan], "total_open": [49.0, np.nan],
                       "line_provider": ["Bovada", "consensus"]})
    frame = pd.DataFrame({"game_id": [1, 2, 3], "home_id": [10, 40, 50]})  # game 2: sides swapped (neutral)
    out = lines.attach(frame, cf)
    assert out["cfbd_spread_close"].tolist()[:2] == [-7.0, -3.0]
    assert out["cfbd_spread_open"].iloc[0] == -6.5 and out["cfbd_total_close"].iloc[1] == 44.0
    assert np.isnan(out["cfbd_spread_close"].iloc[2]) and out["cfbd_line_provider"].iloc[2] is None


def test_sign_agreement():
    a = pd.Series([-7.0, 3.0, -1.0, np.nan])
    b = pd.Series([-6.5, 3.5, 1.0, -2.0])
    s = lines.agreement(a, b)
    assert s["n"] == 3 and s["same_sign"] == pytest.approx(2 / 3) and s["within_1_5"] == pytest.approx(2 / 3)
