"""Grid: entry filters x exit rules. Choose on 2025-26, confirm on 2026-27."""
import statistics as st
from . import kalshi_backtest as b

trades = b.load()
train = [t for t in trades if t['season'] == 2026]; test = [t for t in trades if t['season'] == 2027]
print(f'trades: 2025-26 {len(train)} sides, 2026-27 {len(test)} sides\n')

FILTERS = {
    'every side (no model)': lambda t: True,
    'model edge >= 0': lambda t: t['edge'] >= 0,
    'model edge >= 3': lambda t: t['edge'] >= .03,
    'model edge >= 5': lambda t: t['edge'] >= .05,
    'model edge >= 8': lambda t: t['edge'] >= .08,
    'model edge >= 10': lambda t: t['edge'] >= .10,
    'edge >= 5, not cold (last10 margin > -3)': lambda t: t['edge'] >= .05 and not (t['form'] is not None and t['form'] <= -3),
    'edge >= 5, favorite (ask >= 50c)': lambda t: t['edge'] >= .05 and t['ask'] >= .5,
    'edge >= 5, underdog (ask < 50c)': lambda t: t['edge'] >= .05 and t['ask'] < .5,
    'edge 5-15 (no huge gaps), not cold': lambda t: .05 <= t['edge'] < .15 and not (t['form'] is not None and t['form'] <= -3),
}

def line(name, s):
    return f"{name:44s} n={s['n']:4d} avg {s['avg']*100:+6.2f}c  win {s['win']*100:4.0f}%  losses>=40c {s['big_loss']*100:4.1f}%  worst5% {s['p5']*100:+5.0f}c"

print('=== 1. Entry filters, holding to the end (2025-26 | 2026-27) ===')
for fname, sel in FILTERS.items():
    a = [t for t in train if sel(t)]; c = [t for t in test if sel(t)]
    if len(a) < 20: continue
    print(line(fname, b.summary(a, {})), '|', f"{b.summary(c, {})['avg']*100:+6.2f}c n={len(c)}" if c else '')

for fname in ('every side (no model)', 'model edge >= 5', 'edge 5-15 (no huge gaps), not cold'):
    sel = FILTERS[fname]; a = [t for t in train if sel(t)]; c = [t for t in test if sel(t)]
    print(f'\n=== 2. Exit rules for entries: {fname} — ranked on 2025-26 (n={len(a)}), confirmed on 2026-27 (n={len(c)}) ===')
    res = sorted(((name, b.summary(a, kw), b.summary(c, kw) if len(c) >= 15 else None) for name, kw in b.RULES.items()), key=lambda r: -r[1]['avg'])
    for name, s, s2 in res[:12] + [r for r in res if r[0] == 'hold to end']:
        print(line(name, s), '|', f"confirm avg {s2['avg']*100:+6.2f}c, losses>=40c {s2['big_loss']*100:4.1f}%" if s2 else '')
    print('  ... worst rules:')
    for name, s, s2 in res[-3:]:
        print(line(name, s))

print('\n=== 3. Stop-loss levels alone (minute closes), every side and edge >= 5 ===')
for fname in ('every side (no model)', 'model edge >= 5'):
    sel = FILTERS[fname]
    for name in ('hold to end', 'stop -15c only', 'stop -20c only', 'stop -30c only', 'stop -40c only'):
        a = [t for t in train if sel(t)]; c = [t for t in test if sel(t)]
        s2 = b.summary(c, b.RULES[name]) if len(c) >= 15 else None
        print(f'  [{fname[:12]}] ' + line(name, b.summary(a, b.RULES[name])), '|', f"confirm {s2['avg']*100:+.2f}c big {s2['big_loss']*100:.1f}%" if s2 else '')

print('\n=== 4. Buy the in-game dip instead of pregame (first 48 game-clock-ish minutes) ===')
for dip in (.10, .15, .20):
    for fname in ('every side (no model)', 'model edge >= 5'):
        sel = FILTERS[fname]
        a = [x for x in (b.dip_entry(t, dip) for t in train if sel(t)) if x]
        c = [x for x in (b.dip_entry(t, dip) for t in test if sel(t)) if x]
        for name in ('hold to end', 'TP +10c / stop -20c', 'TP +10c / stop -20c / exit Q4', 'stop -20c only'):
            s2 = b.summary(c, b.RULES[name]) if len(c) >= 15 else None
            print(f'  dip {int(dip*100)}c [{fname[:12]}] ' + line(name, b.summary(a, b.RULES[name])), '|', f"confirm {s2['avg']*100:+.2f}c n={s2['n']}" if s2 else '')
