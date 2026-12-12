# Gender fairness analysis (popularity fallback)

Scripts behind the Milestone 4 gender fairness audit and the `women-popularity-boost`
A/B experiment. All SQL is read-only: it creates only temporary tables, which are
dropped when psql exits. All files use paths relative to this folder or the repository.

| File | What it produces |
| --- | --- |
| [`1_gender_audit.sql`](1_gender_audit.sql) | Historical audit: precision@20, recall@20, bad@20 and watched@20 by model and gender, F−M gaps with 95% CIs (serves 2026-11-20 to 2026-12-01, 7-day rating window). |
| [`2_export_boost_counts.sql`](2_export_boost_counts.sql) | Per-movie rating counts by gender (2026-11-17 to 2026-12-08), saved as [`offline_boost/women_lift_counts.csv`](offline_boost/women_lift_counts.csv). Movie IDs and counts only. |
| [`offline_boost/`](offline_boost/) | Offline comparison of boost definitions. `compare.py` scores rate lift, share lift and women's share; `explore.py` looks at rate lift in detail. |
| [`3_experiment_precision.sql`](3_experiment_precision.sql) | Experiment result: precision@20 and fit for Treatment women, Control women, non-enrolled women and men on the popularity route. |
| [`4_experiment_lists.sql`](4_experiment_lists.sql) | Experiment diagnostic: how Treatment lists differed from Control lists (movie exposure and average position). |

The boost file the experiment served is built from the same counts by
[`src/experimentation/women_boost.py`](../../../../src/experimentation/women_boost.py) (`build --counts`).

## Running the SQL on the VM

From a folder holding the scripts:

```bash
db() { sudo docker exec -i the-neural-network-database-1 psql -U recommender -d recommender "$@"; }

db -v mod=1 < 1_gender_audit.sql                          # mod=100 for a 1% sample
db -X -q < 2_export_boost_counts.sql > women_lift_counts.csv
db < 3_experiment_precision.sql                           # options: -v stop='2026-12-11 18:30' -v men_mod=5
db < 4_experiment_lists.sql
```

Scripts 3 and 4 use US Eastern time and default to the experiment's first assignment
through 2026-12-11 17:00 ET. Long scripts should be copied to the VM (e.g. with `scp`)
rather than pasted into a terminal, which can truncate large pastes.

## Running the offline comparison

From the repository root (the scripts themselves work from any directory), with the project's Python environment:

```bash
python planning/Milestone4/analysis/gender_fairness/offline_boost/compare.py
python planning/Milestone4/analysis/gender_fairness/offline_boost/explore.py
```

`common.py` rebuilds the popularity ranking from the seed data in
`planning/Milestone1/modelTesting/data/` using the rule in `src/model/recommender.py`
`fit()`. The served model is retrained daily on seed plus live events, so this offline
ranking approximates, but does not exactly match, the list served during the experiment.
The offline volume estimates are also measured on the same counts used to build the
boost, so they are optimistic; the A/B experiment is the unbiased test.
