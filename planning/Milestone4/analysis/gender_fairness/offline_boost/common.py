"""Shared inputs for the offline boost comparison.

Rebuilds the popularity ranking from the seed events with the same rule as
src/model/recommender.py fit(), and loads the per-movie rating counts by gender
exported by ../2_export_boost_counts.sql. Paths are relative to this file.
"""
import csv
import gzip
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Repository root: the nearest parent folder holding the seed data, so this file can move.
ROOT = next(p for p in HERE.parents if (p / 'planning' / 'Milestone1' / 'modelTesting' / 'data').is_dir())
SEED = ROOT / 'planning' / 'Milestone1' / 'modelTesting' / 'data'
COUNTS = HERE / 'women_lift_counts.csv'

movies = [r['movie_id'] for r in csv.DictReader(gzip.open(SEED / 'movies.csv.gz', 'rt'))]
events = sorted(csv.DictReader(gzip.open(SEED / 'events.csv.gz', 'rt')), key=lambda e: e['timestamp'])
# Same rule as fit(): a rating overwrites; a watch counts 0.25 unless rated.
values, rated = {}, set()
for e in events:
    if e['event_type'] == 'account_created':
        continue
    pair = (e['user_id'], e['movie_id'])
    if e['event_type'] == 'rating':
        values[pair] = (float(e['rating']) - 5.5) / 4.5
        rated.add(pair)
    elif pair not in rated:
        values[pair] = 0.25
count = {}
for (_, m), v in values.items():
    if v > 0:
        count[m] = count.get(m, 0) + 1
pop = {m: math.log1p(count.get(m, 0)) for m in movies}
top = max(max(pop.values()), 1.0)
pop = {m: v / top for m, v in pop.items()}
rank = sorted(movies, key=lambda m: -pop[m])
pool = rank[:100]

rows = {r['movie_id']: r for r in csv.DictReader(open(COUNTS, newline=''))}
fr = sum(int(r['f_rated']) for r in rows.values())
fg = sum(int(r['f_good']) for r in rows.values())
mr = sum(int(r['m_rated']) for r in rows.values())
mg = sum(int(r['m_good']) for r in rows.values())
bf, bm = fg / fr, mg / mr
A = 50  # pseudo-ratings pulling small samples toward each gender's base rate


def lift(r):
    """Rate lift: how much more often women rate the movie 7+ than men, vs. base rates."""
    f = (int(r['f_good']) + A * bf) / (int(r['f_rated']) + A)
    m = (int(r['m_good']) + A * bm) / (int(r['m_rated']) + A)
    return (f - bf) - (m - bm)


L = {m: lift(r) for m, r in rows.items() if int(r['f_rated']) >= 30 and int(r['m_rated']) >= 30}


def rate(m, g):
    r = rows[m]
    return int(r[f'{g}_good']) / int(r[f'{g}_rated'])
