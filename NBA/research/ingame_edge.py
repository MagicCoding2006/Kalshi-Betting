"""Does Kalshi's live NBA price drift from what score + clock justify?

Joins real Kalshi 1-minute candles (data/raw/kalshi) with ESPN play-by-play wallclock times
(NBA/.data/raw/live_pbp) and the live score/clock model (NBA/models/live-model.json, held out
on 2025-26). The score used at each minute is the state 60 seconds earlier and any entry fills
at the NEXT minute's ask, so ordinary feed latency is not counted as edge.

Run: NBA/.venv/bin/python -m NBA.research.ingame_edge
"""
import bisect, math, statistics as st
from collections import defaultdict
from datetime import datetime
import numpy as np
import pyarrow.parquet as pq

from . import kalshi_backtest as b
from ..live_model import load_live_model, predict_live

ROOT = b.ROOT
LAG = 60


def plays(season):
    cols = ['game_id', 'wallclock', 'home_score', 'away_score', 'end_game_seconds_remaining', 'period_number']
    t = pq.read_table(f'{ROOT}/NBA/.data/raw/live_pbp/play_by_play_{season}.parquet', columns=cols).to_pydict()
    out = defaultdict(list)
    for gid, wall, hs, as_, rem, period in zip(*(t[c] for c in cols)):
        if not wall or period is None or not 1 <= period <= 4 or hs is None or as_ is None or rem is None:
            continue
        try:
            ts = datetime.fromisoformat(str(wall).replace('Z', '+00:00')).timestamp()
        except ValueError:
            continue
        out[str(gid)].append((ts, int(hs), int(as_), float(rem)))
    for v in out.values():
        v.sort()
    return out


def build():
    artifact = load_live_model()
    trades = b.load()
    import json
    d = json.load(open(f'{ROOT}/NBA/.data/dataset.json'))
    games = {(g['date'], g['home'], g['away']): g for g in d['games']}
    pbp = {**plays(2026), **plays(2027)}
    by_game = defaultdict(list)
    for t in trades:
        by_game[(t['date'], *sorted((t['team'], t['opp'])))].append(t)
    samples = []
    for key, sides in by_game.items():
        g = next((games[k] for k in ((key[0], key[1], key[2]), (key[0], key[2], key[1])) if k in games), None)
        if not g or g['game_id'] not in pbp:
            continue
        home = next((t for t in sides if t['team'] == g['home']), None)
        if not home:
            continue
        ev = pbp[g['game_id']]; stamps = [e[0] for e in ev]
        tip = datetime.fromisoformat(g['tipoff']).timestamp()
        prior = min(.99, max(.01, home['ask'] - .005))     # Kalshi pregame mid for the home team
        path = home['path']
        for i in range(len(path) - 1):
            minute, low, high, bid, ask = path[i]
            ts = tip + minute * 60
            j = bisect.bisect_right(stamps, ts - LAG) - 1
            if j < 0:
                continue
            _, hs, as_, rem = ev[j]
            if rem <= 0:
                break
            fv = predict_live(artifact, hs - as_, rem, prior).get('probability')
            if fv is None:
                continue
            nxt = path[i + 1]
            samples.append({'season': g['season'], 'game': g['game_id'], 'minute': minute, 'remaining': rem,
                            'fv': fv, 'mid': (bid + ask) / 2, 'bid': bid, 'ask': ask, 'next_ask': nxt[4], 'next_bid': nxt[3],
                            'y': int(home['won']), 'path': path[i + 1:], 'home_won': home['won']})
    return samples


def logit(p):
    p = min(.995, max(.005, p)); return math.log(p / (1 - p))


def info_test(samples):
    from sklearn.linear_model import LogisticRegression
    out = {}
    for season in (2026, 2027):
        s = [x for x in samples if x['season'] == season and 60 < x['remaining'] < 2700]
        s = s[::5]   # thin to one sample per ~5 minutes per game
        X = np.array([[logit(x['mid']), logit(x['fv'])] for x in s]); y = np.array([x['y'] for x in s])
        m = LogisticRegression(C=1e6, max_iter=2000).fit(X, y)
        out[season] = {'n': len(s), 'coef_market': float(m.coef_[0][0]), 'coef_live_model': float(m.coef_[0][1]),
                       'brier_market': float(np.mean((X[:, 0] * 0 + np.array([x['mid'] for x in s]) - y) ** 2)),
                       'brier_live_model': float(np.mean((np.array([x['fv'] for x in s]) - y) ** 2))}
    return out


def strategy(samples, gap, side_rule='both', stop=None, max_remaining=2880, min_remaining=360):
    """First minute per game-side where live fair value exceeds the ask by >= gap; buy at the NEXT minute's ask."""
    taken = set(); pnl = []
    for x in samples:
        if not (min_remaining <= x['remaining'] <= max_remaining):
            continue
        for side in ('home', 'away'):
            if side_rule != 'both' and side != side_rule:
                continue
            key = (x['game'], side)
            if key in taken:
                continue
            fv = x['fv'] if side == 'home' else 1 - x['fv']
            ask_now = x['ask'] if side == 'home' else 1 - x['bid']
            if fv - ask_now < gap:
                continue
            entry = x['next_ask'] if side == 'home' else 1 - x['next_bid']
            if not .03 < entry < .97:
                continue
            taken.add(key)
            won = x['home_won'] if side == 'home' else not x['home_won']
            t = {'ask': entry, 'won': won, 'prob': fv,
                 'path': x['path'] if side == 'home' else [(m, 1 - hi, 1 - lo, 1 - a, 1 - bd) for m, lo, hi, bd, a in x['path']]}
            pnl.append(b.run(t, stop=stop) if stop else b.run(t))
    return pnl


if __name__ == '__main__':
    S = build()
    print('in-game minute samples:', len(S), {s: sum(x['season'] == s for x in S) for s in (2026, 2027)})
    print('\n1) Does live fair value predict winners beyond Kalshi\'s live price? (logistic weights; 0 = adds nothing)')
    for season, r in info_test(S).items():
        print(f"   {season-1}-{str(season)[2:]}: n={r['n']}  weight on Kalshi {r['coef_market']:.2f}  weight on live model {r['coef_live_model']:+.2f}"
              f"  | Brier Kalshi {r['brier_market']:.4f}  live model {r['brier_live_model']:.4f}")
    print('\n2) Buy when live fair value beats the ask by X (next-minute ask, fees, one entry per game-side):')
    for gap in (.05, .08, .10, .15):
        for stop in (None, .20):
            row = []
            for season in (2026, 2027):
                p = strategy([x for x in S if x['season'] == season], gap, stop=stop)
                row.append(f"n={len(p):4d} avg {st.mean(p)*100:+6.2f}c" if p else 'n=0')
            print(f"   gap >= {int(gap*100):2d}c {'stop -20c' if stop else 'hold    '}: 2025-26 {row[0]} | 2026-27 {row[1]}")


def overreaction(samples, window=5, excess=.08, stop=None, min_remaining=360):
    """Buy the side whose price fell >= `excess` more than score/clock fair value did over `window` minutes."""
    by_game = defaultdict(list)
    for x in samples:
        by_game[x['game']].append(x)
    pnl = []
    for xs in by_game.values():
        taken = set()
        for i in range(window, len(xs)):
            x, old = xs[i], xs[i-window]
            if x['remaining'] < min_remaining or x['minute'] - old['minute'] > window + 2:
                continue
            for side in ('home', 'away'):
                sign = 1 if side == 'home' else -1
                d_mkt = sign * (x['mid'] - old['mid']); d_fv = sign * (x['fv'] - old['fv'])
                if side in taken or d_mkt - d_fv > -excess:
                    continue
                entry = x['next_ask'] if side == 'home' else 1 - x['next_bid']
                if not .05 < entry < .95:
                    continue
                taken.add(side)
                won = x['home_won'] if side == 'home' else not x['home_won']
                t = {'ask': entry, 'won': won, 'prob': .5,
                     'path': x['path'] if side == 'home' else [(m, 1 - hi, 1 - lo, 1 - a, 1 - bd) for m, lo, hi, bd, a in x['path']]}
                pnl.append(b.run(t, stop=stop) if stop else b.run(t))
    return pnl
