"""Explore the rate-lift boost: lift distribution and its effect on the top-20 list."""
from common import L, pool, pop, rank, rate, rows

print('catalog', len(pop), 'movies; top 20 today:', rank[:20])
vals = sorted(L.values())
q = lambda p: vals[int(p * (len(vals) - 1))]
print('scored movies', len(L), 'lift quantiles 1/10/50/90/99%:', [round(q(p), 3) for p in (.01, .1, .5, .9, .99)])
print('pool top-100: in live data', sum(m in rows for m in pool), 'scored', sum(m in L for m in pool))
print('top 15 by lift overall:')
for m in sorted(L, key=lambda m: -L[m])[:15]:
    r = rows[m]
    print(f"  {m:45s} lift {L[m]:+.3f} F {r['f_good']}/{r['f_rated']} M {r['m_good']}/{r['m_rated']} pop_rank {rank.index(m) if m in pop else None}")

print('\npool popularity range: top %.3f, #20 %.3f, #100 %.3f' % (pop[rank[0]], pop[rank[19]], pop[rank[99]]))
base = rank[:20]
print('weight | kept of current 20 | women 7+ rate | men 7+ rate | mean lift')
for w in (0, 0.5, 1, 2, 4, 8):
    top20 = sorted(pool, key=lambda m: -(pop[m] + w * L.get(m, 0)))[:20]
    print(f'{w:5} | {len(set(top20) & set(base)):2d} | {sum(rate(m, "f") for m in top20) / 20:.4f} | '
          f'{sum(rate(m, "m") for m in top20) / 20:.4f} | {sum(L.get(m, 0) for m in top20) / 20:+.4f}')
