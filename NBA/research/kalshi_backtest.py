"""Run: python scripts/collect_public_data.py-style candle collection first (data/raw/kalshi), then
`NBA/.venv/bin/python -m NBA.research.kalshi_backtest_report`.

Backtest entry filters x exit rules on real Kalshi 1-minute candles with out-of-sample model predictions.

Read-only. Seasons: 2025-26 (choose rules) and 2026-27 so far (confirm). Fills:
- entry: taker at the last pregame ask (candle close before tipoff), taker fee
- take-profit: resting sell, fills when the bid closes at/above it (TP_TRIGGER='high': when the 1-minute high touches), maker fee
- stop: when a minute closes with the bid at/below it, sell at that close -1c, taker fee
- time exit: sell at the bid close at that elapsed minute, taker fee
- otherwise settle at 1/0 (no fee). Same-minute stop+TP counts as stop (conservative).
"""
import gzip, json, math, re, sys, statistics as st
from collections import defaultdict
from datetime import datetime, timezone
from NBA.data import team

from pathlib import Path
ROOT = str(Path(__file__).resolve().parents[2])
HOLDOUT = f'{ROOT}/NBA/.data/holdout-predictions.json'   # out-of-sample predictions written by `optimize`
taker = lambda p: math.ceil(.07*10*p*(1-p)*100-1e-9)/100/10 if 0 < p < 1 else 0.
maker = lambda p: math.ceil(.0175*10*p*(1-p)*100-1e-9)/100/10 if 0 < p < 1 else 0.
f = lambda x: float(x) if x is not None else None


def load():
    d = json.load(open(f'{ROOT}/NBA/.data/dataset.json'))
    games = {(g['date'], g['home'], g['away']): g for g in d['games']}
    by_day = defaultdict(list)
    for k in games: by_day[k[0]].append(k)
    hold = {r['game_id']: r for r in json.load(open(HOLDOUT))['rows']}
    # last-10 current-season average margin before each game (cold-team check)
    by_team = defaultdict(list)
    for g in sorted(d['games'], key=lambda g: g['tipoff']):
        for side, opp in (('home', 'away'), ('away', 'home')):
            by_team[g[side]].append((g['tipoff'], g['season'], g[side+'_stats']['pts']-g[opp+'_stats']['pts']))
    def form(code, tip, season):
        prior = [m for t, s, m in by_team[code] if t < tip and s == season][-10:]
        return st.mean(prior) if len(prior) >= 5 else None
    candles = defaultdict(list)
    with gzip.open(f'{ROOT}/data/raw/kalshi/kxnbagame_in_game_1m_candlesticks.jsonl.gz', 'rt') as fh:
        try:
            for line in fh:
                try: c = json.loads(line)
                except ValueError: break
                for k in ('yes_bid', 'yes_ask', 'price'):   # newer endpoint names fields close_dollars etc.
                    if isinstance(c.get(k), dict):
                        c[k] = {kk.replace('_dollars', ''): vv for kk, vv in c[k].items()}
                candles[c['market_ticker']].append(c)
        except EOFError:  # file still being written by the collector
            pass
    trades = []
    for ticker, cs in candles.items():
        ev = re.fullmatch(r'KXNBAGAME-(\d{2}[A-Z]{3}\d{2})([A-Z]+)', cs[0]['event_ticker'])
        if not ev: continue
        day = datetime.strptime(ev[1], '%y%b%d').date().isoformat()
        try: yes = team(ticker.rsplit('-', 1)[1])
        except ValueError: continue
        g = next((games[k] for k in by_day.get(day, []) if yes in k[1:] and ev[2] in {a+h for a in variants(k[2]) for h in variants(k[1])}), None)
        if not g or g['game_id'] not in hold: continue
        tip = datetime.fromisoformat(g['tipoff']).timestamp()
        cs.sort(key=lambda c: c['end_period_ts'])
        pre = [c for c in cs if c['end_period_ts'] <= tip and c.get('yes_ask', {}).get('close') and c.get('yes_bid', {}).get('close')]
        live = []
        for c in cs:
            if c['end_period_ts'] <= tip or not (c.get('yes_bid', {}).get('close') and c.get('yes_ask', {}).get('close')): continue
            if f(c['yes_bid']['close']) <= .01 and f(c['yes_ask']['close']) >= .99: break   # empty book after settlement
            live.append(c)
        if not pre or len(live) < 60 or tip - pre[-1]['end_period_ts'] > 900: continue
        home_p = hold[g['game_id']]['probability']; home_won = g['home_stats']['pts'] > g['away_stats']['pts']
        for side in ('yes', 'no'):
            code = yes if side == 'yes' else (g['away'] if yes == g['home'] else g['home'])
            opp = g['away'] if code == g['home'] else g['home']
            if side == 'yes':
                ask = f(pre[-1]['yes_ask']['close'])
                path = [((c['end_period_ts']-tip)/60, f(c['yes_bid']['low']), f(c['yes_bid']['high']), f(c['yes_bid']['close']), f(c['yes_ask']['close'])) for c in live]
            else:
                ask = 1-f(pre[-1]['yes_bid']['close'])
                path = [((c['end_period_ts']-tip)/60, 1-f(c['yes_ask']['high']), 1-f(c['yes_ask']['low']), 1-f(c['yes_ask']['close']), 1-f(c['yes_bid']['close'])) for c in live]
            if not .05 < ask < .95: continue
            prob = home_p if code == g['home'] else 1-home_p
            trades.append({'season': g['season'], 'date': day, 'team': code, 'opp': opp, 'ask': ask, 'prob': prob, 'edge': prob-ask,
                           'won': home_won == (code == g['home']), 'path': path, 'form': form(code, g['tipoff'], g['season']),
                           'opp_form': form(opp, g['tipoff'], g['season'])})
    return trades


def variants(code):
    from NBA.data import ALIASES
    return {code} | {a for a, c in ALIASES.items() if c == code}


TP_TRIGGER = 'close'   # 'close' (conservative) or 'high' (resting order touched by a 1-minute spike)

def run(t, tp=None, stop=None, time_exit=None, tp_fair=False, breakeven_after=None, half_at=None):
    a = t['ask']; cost = a + taker(a)
    target = (t['prob']-.02) if tp_fair else (a+tp if tp else None)
    if target is not None and target <= a + .01: target = a + .01
    s = a - stop if stop else None
    sold_half = False; realized = 0.; size = 1.
    for minute, low, high, close, *_ in t['path']:
        if time_exit and minute >= time_exit:
            return realized + size*(close - taker(close)) - cost*1.
        touch = high if TP_TRIGGER == 'high' else close
        if s is not None and close <= s:   # a person acts on where the price settles, not a 1-minute spike
            px = max(0., close-.01)
            return realized + size*(px - taker(px)) - cost
        if half_at and not sold_half and touch >= a+half_at:
            realized += .5*(a+half_at - maker(a+half_at)); size = .5; sold_half = True
        if target is not None and touch >= target:
            return realized + size*(target - maker(target)) - cost
        if breakeven_after and touch >= a+breakeven_after:
            s = max(s or 0, a + .01)
    return realized + size*(1. if t['won'] else 0.) - cost


RULES = {'hold to end': {}}
for tp in (.05, .08, .10, .15, .20):
    for stop in (None, .15, .20, .30):
        for tx in (None, 100):
            RULES[f"TP +{int(tp*100)}c" + (f" / stop -{int(stop*100)}c" if stop else '') + (' / exit Q4' if tx else '')] = dict(tp=tp, stop=stop, time_exit=tx)
for stop in (None, .15, .20, .30):
    for tx in (None, 100):
        RULES['TP at model fair-2c' + (f" / stop -{int(stop*100)}c" if stop else '') + (' / exit Q4' if tx else '')] = dict(tp_fair=True, stop=stop, time_exit=tx)
for stop in (None, .20, .30):
    RULES[f'half at +10c, rest holds' + (f" / stop -{int(stop*100)}c" if stop else '')] = dict(half_at=.10, stop=stop)
    RULES[f'TP +20c, stop to breakeven after +10c' + (f" / stop -{int(stop*100)}c" if stop else '')] = dict(tp=.20, breakeven_after=.10, stop=stop)
for stop in (.15, .20, .30, .40):
    RULES[f'stop -{int(stop*100)}c only'] = dict(stop=stop)


def summary(trades, kw):
    p = [run(t, **kw) for t in trades]
    p.sort()
    return {'n': len(p), 'avg': st.mean(p), 'big_loss': sum(x <= -.40 for x in p)/len(p), 'p5': p[int(.05*len(p))], 'win': sum(x > 0 for x in p)/len(p)}


def dip_entry(t, dip, by_minute=48):
    """Re-base a trade: buy at the ask the first minute (within by_minute) it closes >= dip below the pregame ask."""
    for i, (minute, low, high, close, ask) in enumerate(t['path']):
        if minute > by_minute: return None
        if ask <= t['ask'] - dip and ask > .03:
            return {**t, 'ask': ask, 'edge': t['prob'] - ask, 'path': t['path'][i+1:]}   # keep game minutes so the Q4 exit stays at the same game time
    return None
