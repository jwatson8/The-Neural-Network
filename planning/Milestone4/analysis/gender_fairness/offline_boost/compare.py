"""Compare three boost definitions by the women's good-rating volume of the reranked top 20.

Each rerank scores today's top-100 popularity pool by popularity + w * boost and keeps
the top 20. Volume = the summed share of each gender's 7+ ratings that the 20 movies
received, relative to today's top 20 (1.000x = no change). The winner, "women share"
at w=0.2, is what src/experimentation/women_boost.py builds into the boost file.
"""
import math

from common import L, fg, mg, pool, pop, rank, rate, rows

# Share of each gender's 7+ ratings that went to this movie (watching x liking).
fs = {m: (int(r['f_good']) + 1) / fg for m, r in rows.items()}
ms = {m: (int(r['m_good']) + 1) / mg for m, r in rows.items()}
share_lift = {m: math.log(fs[m] / ms[m]) for m in rows}
women_share = {m: math.log(fs[m]) for m in rows}


def report(name, key, weights):
    base = rank[:20]
    f0 = sum(fs[m] for m in base)
    m0 = sum(ms[m] for m in base)
    for w in weights:
        top20 = sorted(pool, key=lambda m: -(pop[m] + w * key(m)))[:20]
        print(f'{name:12s} w={w:<4} kept {len(set(top20) & set(base)):2d}  '
              f'women good-rating volume {sum(fs[m] for m in top20) / f0:6.3f}x  '
              f'men {sum(ms[m] for m in top20) / m0:6.3f}x')


report('rate lift', lambda m: L.get(m, 0), (1, 2))
report('share lift', lambda m: share_lift[m], (0.05, 0.1, 0.2, 0.3, 0.5))
report('women share', lambda m: women_share[m], (0.05, 0.1, 0.2, 0.3))

print('\nwomen share w=0.2 (deployed treatment):')
for m in sorted(pool, key=lambda m: -(pop[m] + 0.2 * women_share[m]))[:20]:
    print(f'  {m:42s} pop_rank {rank.index(m):3d} F7+ {rate(m, "f"):.2f} M7+ {rate(m, "m"):.2f} '
          f'F rated {rows[m]["f_rated"]}')
