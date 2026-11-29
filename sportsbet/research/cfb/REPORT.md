# College football model: result

**No edge found.** Tuned walk-forward on 2015-2019 and 2021-2022 (FBS vs FBS, regular season), the
play-by-play efficiency model is less accurate than the closing line, and its difference from the
line does not predict results. The 2023-2025 seasons were never scored: with no configuration that
wins on the tune seasons, there is nothing to freeze.

| Tune seasons, per game | Model, carryover prior | Model, CFBD prior | Closing line |
|---|---|---|---|
| Margin MAE (points) | 13.62 | 13.52 | 12.42 |
| Margin RMSE | 17.24 | 17.12 | 15.80 |
| Weeks 0-4 margin MAE | 14.55 | 14.40 | 12.31 |
| Total MAE | 13.85 | 13.82 | 12.95 |

- **Spreads.** Regressing (result minus line) on (model minus line), season by season on earlier
  seasons only, gives a weight of 0 to 0.04: the model adds nothing beyond the line. So every cover
  chance is about 50% and no spread configuration makes a bet.
- **Totals.** All 12 configurations lose at -110. Best: Group of 5, 2% edge, 337 bets, 51.0%, ROI
  -2.5%. Before scores were fixed, a Group of 5 totals lead (53%) appeared; it was a data error
  (2025 play-by-play scores were broken; final scores now come from ESPN).
- **Openers.** Free openers exist from 2021 (Bovada only in 2021-2022). They fail the staleness check
  (t = 4.7: they move with last week's results), so opener-based results are not trusted.
- **Priors.** Returning production, talent, recruiting, portal and coaching changes improve the
  preseason ratings (correlation with end-of-season offense 0.69 vs 0.59) and margin error by 0.1
  point, far short of the 1.1-point gap to the line.

Reproduce: `python research/cfb/tune.py` (about 20 minutes; needs `cfbmodel fetch` with a free
CollegeFootballData key for the CFBD prior). Outputs: `tune_summary.json`, `tune_results.csv`,
`tune_params.csv`, `tune_opener_2021_2022.csv`.

What could still be worth testing (not built): game-day wind forecasts for totals, and whether
FanDuel or Fanatics lag sharper books on Sunday nights (needs timestamped prices, about 2,000 Odds
API credits).
