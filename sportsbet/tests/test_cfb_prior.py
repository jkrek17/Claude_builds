import json
import logging

import numpy as np
import pandas as pd
import pytest

from cfbmodel import cfbd, predict, prior, ratings
from cfbmodel.efficiency import METRICS
from test_cfb_predict import TEAMS, make_tg_all

SEASONS = [2014, 2015, 2016, 2017, 2018]


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No CFBD network call from these tests: a cache miss behaves as a missing key."""
    def no_net(endpoint, params):
        raise cfbd.MissingKey("CFBD_API_KEY is not set")
    monkeypatch.setattr(cfbd, "_fetch", no_net)
    prior.clear_cache()


def write(data_dir, endpoint, season, data, **params):
    path = cfbd.cache_path(endpoint, {**params, "year": season}, data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def ids_of(tg):
    ids = dict(zip(tg["team"], tg["team_id"].astype(int)))
    ids.update(zip(tg["opp"], tg["opp_id"].astype(int)))
    return ids


def fake_cfbd(data_dir, tg, seasons, teams=TEAMS, rename=lambda t: f"CFBD {t}", coach_change=()):
    """A CFBD cache for ``teams`` under CFBD names that differ from the play-by-play names, so only
    the team id can join them. Inputs track each team's strength so the prior has something to learn."""
    ids = ids_of(tg)
    rng = np.random.default_rng(5)
    for s in seasons:
        games = [{"id": 1, "season": s, "homeId": ids[t], "homeTeam": rename(t), "awayId": ids[teams[0]],
                  "awayTeam": rename(teams[0])} for t in teams]
        write(data_dir, "games", s, games, seasonType="both")
        write(data_dir, "teams/fbs", s, [{"id": ids[t], "school": rename(t)} for t in teams])
        write(data_dir, "talent", s, [{"year": s, "team": rename(t), "talent": 600 + 30 * i + rng.normal(0, 5)}
                                      for i, t in enumerate(teams)])
        write(data_dir, "player/returning", s, [{"season": s, "team": rename(t), "percentPPA": rng.uniform(.3, .9),
                                                 "percentPassingPPA": rng.uniform(0, 1)} for t in teams])
        write(data_dir, "recruiting/teams", s, [{"year": s, "team": rename(t), "points": 150 + 10 * i}
                                                for i, t in enumerate(teams)])
        write(data_dir, "player/portal", s, [{"season": s, "origin": rename(teams[1]), "destination": rename(teams[2]),
                                              "stars": 4, "rating": None}])
        coaches = []
        for i, t in enumerate(teams):
            cid = 100 + i + (1000 if (s, t) in coach_change else 0)
            coaches.append({"id": cid, "firstName": "C", "lastName": str(cid),
                            "seasons": [{"teamId": ids[t], "school": rename(t), "year": s, "games": 12}]})
        write(data_dir, "coaches", s, coaches)


def test_inputs_join_cfbd_by_team_id_not_name(tmp_path):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS)
    x = prior.inputs(2017, tmp_path, tg)
    assert set(TEAMS) <= set(x.index)  # play-by-play names, though CFBD calls them "CFBD T01", ...
    assert x.loc[TEAMS, "has_cfbd"].all()
    assert x.loc["T09", "talent"] > x.loc["T00", "talent"]
    assert x.loc["T02", "portal_net"] > 0 > x.loc["T01", "portal_net"]
    for m in METRICS:
        assert f"last_off_{m}" in x and f"last_def_{m}" in x


def test_miami_and_miami_oh_stay_apart(tmp_path):
    tg = make_tg_all(SEASONS)
    names = {"T03": "Miami", "T04": "Miami (OH)"}
    fake_cfbd(tmp_path, tg, SEASONS, rename=lambda t: names.get(t, t))
    x = prior.inputs(2017, tmp_path, tg)
    assert x.loc["T03", "recruit"] != x.loc["T04", "recruit"]
    assert x.loc["T03", "recruit"] < x.loc["T04", "recruit"]  # 150 + 10 i


def test_fit_uses_only_earlier_seasons(tmp_path, monkeypatch):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS)
    seen = []
    real = ratings.as_of

    def spy(tg_all, cutoff, pr, params):
        seen.append(int(params.get("season") or ratings.season_of(cutoff)))
        return real(tg_all, cutoff, pr, params)
    monkeypatch.setattr(prior.ratings, "as_of", spy)
    fn = prior.make_prior_fn(tg, tmp_path, {"prior_games": 4.0, "decay": 1.0})
    out = fn(2018)
    assert seen and max(seen) <= 2017
    assert out.attrs["weights"]["train_seasons"] == [2015, 2016, 2017]
    w = prior.fit([2015, 2016], tmp_path, tg)
    assert w["train_seasons"] == [2015, 2016]
    with pytest.raises(ValueError):
        prior.build(2016, w, tmp_path, tg)  # weights must come from seasons before the one built


def test_new_coach_widens_not_shifts(tmp_path, monkeypatch):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS)
    w = prior.fit([2015, 2016], tmp_path, tg)
    real = prior.inputs

    def twins(season, data_dir, tg_all, params=None, cache=None):
        x = real(season, data_dir, tg_all, params, cache)
        x.loc["T05", x.columns != "new_coach"] = x.loc["T04", x.columns != "new_coach"]
        x.loc["T04", "new_coach"], x.loc["T05", "new_coach"] = 1, 0
        return x
    monkeypatch.setattr(prior, "inputs", twins)
    p = prior.build(2017, w, tmp_path, tg)
    cols = [f"{s}_{m}" for m in METRICS for s in ("off", "def")]
    np.testing.assert_allclose(p.loc["T04", cols].to_numpy(float), p.loc["T05", cols].to_numpy(float))
    assert p.loc["T04", "sd_mult"] == pytest.approx(1.3) and p.loc["T05", "sd_mult"] == pytest.approx(1.0)


def test_new_coach_flag_from_coaches(tmp_path):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS, coach_change={(2017, "T06")})
    x = prior.inputs(2017, tmp_path, tg)
    assert x.loc["T06", "new_coach"] == 1 and x.loc["T05", "new_coach"] == 0


def test_new_fbs_team_gets_fcs_baseline(tmp_path):
    tg = make_tg_all(SEASONS, fcs=("F1", "F2"))
    moved = tg["season"] >= 2017
    tg.loc[moved & (tg["team"] == "F2"), "team_fbs"] = True
    tg.loc[moved & (tg["opp"] == "F2"), "opp_fbs"] = True
    fake_cfbd(tmp_path, tg, SEASONS, teams=TEAMS + ["F2"])
    x = prior.inputs(2017, tmp_path, tg)
    cut = tg.loc[tg["season"] == 2016, "start_date"].max() + pd.Timedelta(seconds=1)
    end = ratings.as_of(tg, cut, predict.zero_prior(), {"season": 2016})
    for m in METRICS:
        assert x.loc["F2", f"last_off_{m}"] == pytest.approx(end.loc[ratings.FCS, f"off_{m}"])
    p = prior.make_prior_fn(tg, tmp_path)(2017)
    assert "F2" in p.index and np.isfinite(p.loc["F2", "off_success"])


def test_prior_has_rating_keys_and_learns(tmp_path):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS)
    p = prior.make_prior_fn(tg, tmp_path)(2018)
    for m in METRICS:
        assert f"off_{m}" in p and f"def_{m}" in p
    assert set(TEAMS) <= set(p.index) and ratings.FCS in p.index
    assert np.isfinite(p.loc[TEAMS, [f"off_{m}" for m in METRICS]].to_numpy(float)).all()
    cut = tg.loc[tg["season"] == 2018, "start_date"].max() + pd.Timedelta(seconds=1)
    end = ratings.as_of(tg, cut, predict.zero_prior(), {"season": 2018})
    r = np.corrcoef(p.loc[TEAMS, "off_success"], end.loc[TEAMS, "off_success"])[0, 1]
    assert r > 0.5


def test_team_without_cfbd_inputs_falls_back_to_carryover(tmp_path):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS, teams=TEAMS[:-1])  # T09 has no CFBD rows
    params = {"regress": 0.3}
    p = prior.make_prior_fn(tg, tmp_path, params)(2018)
    carry = predict.carryover_prior(2018, tg, 0.3, params)
    cols = [f"off_{m}" for m in METRICS]
    np.testing.assert_allclose(p.loc["T09", cols].to_numpy(float), carry.loc["T09", cols].to_numpy(float))


def test_missing_cache_falls_back_to_carryover_with_a_log_line(tmp_path, caplog, monkeypatch):
    tg = make_tg_all(SEASONS)
    monkeypatch.setenv("CFBD_API_KEY", "set-but-unused")  # even with a key, no API call is made
    calls = []
    monkeypatch.setattr(cfbd, "_fetch", lambda endpoint, params: calls.append(endpoint))
    params = {"regress": 0.2, "prior_games": 4.0}
    with caplog.at_level(logging.INFO, logger="cfbmodel.prior"):
        p = prior.make_prior_fn(tg, tmp_path, params)(2017)
    carry = predict.carryover_prior(2017, tg, 0.2, params)
    pd.testing.assert_frame_equal(p[carry.columns], carry, check_names=False)
    assert any("carryover" in r.getMessage() for r in caplog.records)
    assert calls == []


def test_first_season_without_training_uses_carryover(tmp_path):
    tg = make_tg_all(SEASONS)
    fake_cfbd(tmp_path, tg, SEASONS)
    p = prior.make_prior_fn(tg, tmp_path, {"regress": 0.2})(2015)  # nothing earlier to fit on
    carry = predict.carryover_prior(2015, tg, 0.2, {"regress": 0.2})
    pd.testing.assert_frame_equal(p[carry.columns], carry, check_names=False)


def test_model_uses_the_cfbd_prior_when_asked(tmp_path, monkeypatch):
    tg = make_tg_all(SEASONS, seed=2)
    monkeypatch.setattr(predict, "team_games_all", lambda seasons, data_dir: tg[tg["season"].isin(seasons)])
    made = []
    real = prior.make_prior_fn

    def spy(tg_all, data_dir, params=None):
        made.append(dict(params or {}))
        return real(tg_all, data_dir, params)
    monkeypatch.setattr(prior, "make_prior_fn", spy)
    out = predict.season(2017, tmp_path, {"train_seasons": [2016], "prior": "cfbd"})
    assert made and len(out)
    made.clear()
    predict.season(2017, tmp_path, {"train_seasons": [2016]})
    assert not made  # the default stays the carryover prior
    with pytest.raises(ValueError):
        predict.prior_function(tg, tmp_path, {"prior": "sp+"})
