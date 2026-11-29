"""Would resting (maker) orders on KXNBAGAME make money? Markout study on public trade prints.

Every print has a resting maker on the other side of the taker. For each print this measures the
maker's profit per contract if the position were marked at the mid 1, 5 and 30 minutes later, or
held to settlement, minus the maker fee. Positive = providing liquidity earned more than it lost to
better-informed takers (adverse selection). It does not model queue position: a new order joins the
back of the queue, so real fills are rarer and skew toward the worst moments (price runs through).

Data: data/raw/kalshi/kxnbagame_trades_2027.jsonl.gz and the 1-minute candles.
Run: NBA/.venv/bin/python -m NBA.research.market_making
"""
import bisect, gzip, json, re, statistics as st
from collections import defaultdict
from datetime import datetime
from .kalshi_backtest import ROOT
from ..data import team, ALIASES

MAKER = .0175
HORIZONS = (60, 300, 1800)


def ts(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def variants(code):
    return {code} | {a for a, c in ALIASES.items() if c == code}


def load():
    d = json.load(open(f'{ROOT}/NBA/.data/dataset.json'))
    by_day = defaultdict(list)
    for g in d['games'] + [g for g in d['schedule'] if g.get('tipoff')]:
        by_day[g['date']].append(g)
    def game_for(event):
        m = re.fullmatch(r'KXNBAGAME-(\d{2}[A-Z]{3}\d{2})([A-Z]+)', event)
        if not m: return None
        day = datetime.strptime(m[1], '%y%b%d').date().isoformat()
        return next((g for g in by_day.get(day, []) if m[2] in {a+h for a in variants(g['away']) for h in variants(g['home'])}), None)
    mids = defaultdict(list)
    try:
        with gzip.open(f'{ROOT}/data/raw/kalshi/kxnbagame_in_game_1m_candlesticks.jsonl.gz', 'rt') as f:
            for line in f:
                c = json.loads(line)
                bid, ask = (c.get(k) or {} for k in ('yes_bid', 'yes_ask'))
                b, a = bid.get('close', bid.get('close_dollars')), ask.get('close', ask.get('close_dollars'))
                if b is None or a is None: continue
                b, a = float(b), float(a)
                if b <= .01 and a >= .99: continue          # empty book after settlement
                mids[c['market_ticker']].append((c['end_period_ts'], (a+b)/2, a-b))
    except EOFError:
        pass
    for v in mids.values(): v.sort()
    prints = defaultdict(list)
    try:
        with gzip.open(f'{ROOT}/data/raw/kalshi/kxnbagame_trades_2027.jsonl.gz', 'rt') as f:
            for line in f:
                try: t = json.loads(line)
                except ValueError: break
                prints[t['market_ticker']].append(t)
    except EOFError:
        pass
    rows = []
    for ticker, ps in prints.items():
        series = mids.get(ticker)
        g = game_for(ps[0]['event_ticker'])
        if not series or not g: continue
        result = ps[0].get('result')
        tip = ts(g['tipoff'])
        stamps = [s[0] for s in series]
        def mid_at(t):
            i = bisect.bisect_right(stamps, t) - 1
            return series[i] if i >= 0 and t - stamps[i] <= 180 else None
        try: yes_team = team(ticker.rsplit('-', 1)[1])
        except ValueError: continue
        won = None
        if g.get('home_stats'):
            home_won = g['home_stats']['pts'] > g['away_stats']['pts']
            won = home_won == (yes_team == g['home'])
        for p in ps:
            price = float(p.get('yes_price_dollars') or p.get('yes_price', 0)/100)
            count = float(p.get('count_fp') or p.get('count') or 0)
            if not .02 <= price <= .98 or count <= 0: continue
            at = ts(p['created_time'])
            maker_buys_yes = p['taker_side'] == 'no'          # taker bought NO = sold YES into a resting YES bid
            now = mid_at(at)
            row = {'phase': 'pregame' if at < tip else 'in_game', 'price': price, 'count': count,
                   'spread': now[2] if now else None, 'minutes_to_tip': (tip-at)/60}
            sign = 1 if maker_buys_yes else -1
            fee = MAKER*price*(1-price)
            for h in HORIZONS:
                later = mid_at(at+h)
                row[h] = None if later is None else sign*(later[1]-price) - fee
            row['settle'] = None if won is None else sign*((1. if won else 0.)-price) - fee
            rows.append(row)
    return rows


def weighted(rows, key):
    rs = [r for r in rows if r[key] is not None]
    w = sum(r['count'] for r in rs)
    return (sum(r[key]*r['count'] for r in rs)/w if w else None), len(rs), w


if __name__ == '__main__':
    rows = load()
    print(f'prints with a matched mid: {len(rows):,}')
    segments = {
        'all': lambda r: True,
        'pregame, more than 60 min before tip': lambda r: r['phase'] == 'pregame' and r['minutes_to_tip'] > 60,
        'pregame, last 60 min': lambda r: r['phase'] == 'pregame' and r['minutes_to_tip'] <= 60,
        'in-game': lambda r: r['phase'] == 'in_game',
        'in-game, price 20-80c': lambda r: r['phase'] == 'in_game' and .2 <= r['price'] <= .8,
        'in-game, small prints (<100 contracts)': lambda r: r['phase'] == 'in_game' and r['count'] < 100,
        'in-game, big prints (>=1000 contracts)': lambda r: r['phase'] == 'in_game' and r['count'] >= 1000,
    }
    print('\nMaker profit per contract after maker fee (count-weighted), marked at the mid later:')
    print(f"{'segment':42s}{'+1 min':>10s}{'+5 min':>10s}{'+30 min':>10s}{'settle':>10s}{'prints':>10s}{'contracts':>14s}")
    for name, sel in segments.items():
        rs = [r for r in rows if sel(r)]
        if not rs: continue
        vals = [weighted(rs, k)[0] for k in (*HORIZONS, 'settle')]
        _, n, w = weighted(rs, 60)
        print(f'{name:42s}' + ''.join(f'{v*100:+9.2f}c' if v is not None else '       n/a' for v in vals) + f'{n:10,d}{w:14,.0f}')
    sp = [r['spread'] for r in rows if r['spread'] is not None]
    if sp: print(f"\nTypical quoted spread when prints happen: median {st.median(sp)*100:.1f}c")
