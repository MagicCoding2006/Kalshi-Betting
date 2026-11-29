"""Pregame red flags for choosing which games to trade.

These are review prompts, not fitted probabilities. The thresholds come from a
small local review of 38 recorded games (Nov 21-27 2026) plus one structural
fact: the promoted model has no learned availability weight (FACTOR_STUDY.md).
When a player is out it only redistributes his minutes, so it tends to overrate
a shorthanded team while the market prices the absence directly. In that review
a single key absence on the model's side did not predict losses (7 of 11 won);
a star out with 50+ total minutes or a 15+ point gap did (OKC/SGA, BOS/Tatum).
Re-check the tiers as more games are recorded.
"""
import json
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .data import atomic_json, instant

OUT = {'out', 'suspension', 'suspended'}
UNCERTAIN = {'questionable', 'doubtful', 'uncertain', 'daytoday'}
KEY_MINUTES = 24          # starter-level baseline minutes
STAR_MINUTES = 30
KEY_IMPACT_RANK = 3       # top-3 impact among regular rotation players
REGULAR_MINUTES = 15
HEAVY_OUT_MINUTES = 30    # several rotation players out, even if none is a starter
SEVERE_OUT_MINUTES = 50   # star out plus this many total minutes: skip
LATE_DROP = .03           # model's own number fell this much from its recent high
BIG_GAP = .15
COLD_NET = -3.           # model side's last-10 net rating (points per 100 possessions) at or below this: skip
FAVORITE = .50           # model side priced at/above this is a favorite
FAVORITE_GAP_SKIP = .05  # model likes a favorite by this much: skip (Kalshi 1-minute backtest, 2 seasons)
FAVORITE_GAP_CAUTION = .03
DIP = .10                # in-game dip entry for underdogs the model liked pregame
DIP_STOP = .20
DIP_MIN_GAP = .05
DIP_MAX_DEPTH = .15      # deeper dips lost money in the backtest (20c dips: about -9c)
DIP_LAST_Q2_CLOCK = 360  # window: Q1 and the first half of Q2 (backtest: first 48 minutes after scheduled tip)
TRAIL_HOURS = 12
QUOTE_MAX_AGE = 90
TRAIL_FILE = 'forecast-trail.json'
LEVELS = ('skip', 'caution', 'note')


def _player(p, rank):
    r = rank.get(p['id'])
    minutes = float(p.get('baseline_minutes') or 0)
    star = minutes >= STAR_MINUTES or r == 1
    key = star or minutes >= KEY_MINUTES or (r is not None and r <= KEY_IMPACT_RANK)
    role = ('#%d impact on team' % r) if r is not None and r <= KEY_IMPACT_RANK else 'starter minutes' if minutes >= KEY_MINUTES else 'rotation'
    return {'name': p.get('name') or p['id'], 'status': p.get('availability'), 'minutes': round(minutes, 1),
            'impact_rank': r, 'role': role, 'key': key, 'star': star}


def absences(rotation):
    """Out and uncertain players with how important they normally are."""
    players = [p for p in (rotation or {}).get('players', []) if (p.get('baseline_minutes') or 0) > 0]
    regular = sorted((p for p in players if p['baseline_minutes'] >= REGULAR_MINUTES and isinstance(p.get('impact'), (int, float))),
                     key=lambda p: p['impact'], reverse=True)
    rank = {p['id']: i+1 for i, p in enumerate(regular)}
    out = sorted((_player(p, rank) for p in players if p.get('availability') in OUT), key=lambda p: -p['minutes'])
    uncertain = sorted((_player(p, rank) for p in players if p.get('availability') in UNCERTAIN), key=lambda p: -p['minutes'])
    return {'out': out, 'uncertain': uncertain, 'out_minutes': round(sum(p['minutes'] for p in out), 1),
            'key_out': [p for p in out if p['key']], 'key_uncertain': [p for p in uncertain if p['key']]}


def best_asks(game, now):
    """Cheapest fresh buy ask per team across YES and NO routes."""
    asks = {}
    for market in game.get('markets') or []:
        stamp = market.get('quote_received_at')
        if not stamp or market.get('error') or not -5 <= (now-instant(stamp)).total_seconds() <= QUOTE_MAX_AGE:
            continue
        yes = market.get('yes_team')
        if yes not in (game['home'], game['away']):
            continue
        other = game['away'] if yes == game['home'] else game['home']
        quotes = market.get('quotes') or {}
        for side, team in (('yes', yes), ('no', other)):
            ask = quotes.get(side+'_ask')
            if ask is None:
                ask = next((c.get('best_ask') for c in market.get('candidates') or [] if c.get('side') == side), None)
            if isinstance(ask, (int, float)) and 0 < ask < 1 and (team not in asks or ask < asks[team]):
                asks[team] = ask
    return asks


def _names(players, limit=4):
    text = ', '.join('%s (%s, %g min%s)' % (p['name'], p['status'], p['minutes'], ', '+p['role'] if p['role'] != 'rotation' else '') for p in players[:limit])
    return text + (' and %d more' % (len(players)-limit) if len(players) > limit else '')


def red_flags(game, now, trail=None):
    prediction = game.get('prediction') or game.get('preview_prediction')
    home_p = (prediction or {}).get('home_win_probability')
    probs = {game['home']: home_p, game['away']: 1-home_p} if isinstance(home_p, (int, float)) else {}
    asks = best_asks(game, now)
    gaps = {t: probs[t]-asks[t] for t in probs if t in asks}
    model_team = max(gaps, key=gaps.get) if gaps and max(gaps.values()) > 0 else None
    rotations = (game.get('context') or {}).get('rotations') or {}
    teams = {game[side]: absences(rotations.get(side)) for side in ('home', 'away')}
    flags = []

    def add(level, code, team, title, detail):
        flags.append({'level': level, 'code': code, 'team': team, 'title': title, 'detail': detail})

    for team, a in teams.items():
        opponent = game['away'] if team == game['home'] else game['home']
        heavy = a['out_minutes'] >= HEAVY_OUT_MINUTES
        if a['key_out'] or heavy:
            who = _names(a['key_out'] or a['out'])
            minutes = '%g projected minutes out in total' % a['out_minutes']
            if team == model_team:
                star = any(p['star'] for p in a['key_out'])
                severe = star and (a['out_minutes'] >= SEVERE_OUT_MINUTES or gaps[team] >= BIG_GAP)
                add('skip' if severe else 'caution', 'model_side_missing_key_players', team,
                    ('Major absence: model likes %s, but %s is missing a star' if severe else
                     'Model likes %s, but %s is missing ' + ('key players' if a['key_out'] else 'several rotation players')) % (team, team),
                    '%s; %s. The model has no learned injury weight and only hands these minutes to backups, so it overrates '
                    'shorthanded teams. Kalshi at %.0f¢ has likely priced this in.%s'
                    % (who, minutes, asks[team]*100,
                       ' Same pattern as OKC vs MIA (SGA out, 84 minutes) and BOS vs SAC (Tatum out), both lost.' if severe else
                       ' One key absence alone has not predicted losses so far; check whether the gap is explained by it.'))
            elif model_team == opponent:
                add('note', 'opponent_missing_key_players', team, '%s is missing %s' % (team, 'key players' if a['key_out'] else 'rotation players'),
                    '%s; %s. This does not inflate the model\'s view of %s, but Kalshi already knows it too.' % (who, minutes, opponent))
            else:
                add('caution', 'missing_key_players', team, '%s is missing %s' % (team, 'key players' if a['key_out'] else 'rotation players'),
                    '%s; %s. If you consider %s, the model probably overrates them.' % (who, minutes, team))
        if a['key_uncertain'] and model_team in (team, None):
            add('caution', 'key_player_uncertain', team, '%s has key players not yet ruled in' % team,
                '%s. If they sit, the model will overrate %s. Wait for the final status.' % (_names(a['key_uncertain']), team))

    if model_team and trail:
        since = now - timedelta(hours=TRAIL_HOURS)
        model_id = game.get('model_id')   # a retrained model's numbers are not news: compare a model with itself
        recent = [pt[1] if model_team == game['home'] else 1-pt[1] for pt in trail
                  if instant(pt[0]) >= since and (model_id is None or (len(pt) > 2 and pt[2] == model_id))]
        if recent and max(recent)-probs[model_team] >= LATE_DROP:
            drop = max(recent)-probs[model_team]
            injured = bool(teams[model_team]['key_out'] or teams[model_team]['key_uncertain'])
            add('skip' if injured else 'caution', 'model_dropped_late', model_team,
                'The model\'s own number for %s fell %.0f pts in the last %dh' % (model_team, drop*100, TRAIL_HOURS),
                'From %.0f%% to %.0f%%. A late drop usually means injury or lineup news that the model only partly catches. '
                'In the recorded sample, 1 of 5 such trades won.' % (max(recent)*100, probs[model_team]*100))
    profiles = game.get('profiles') or {}
    net = {game[s]: profiles[s]['ortg_10']-profiles[s]['drtg_10'] for s in ('home', 'away')
           if isinstance((profiles.get(s) or {}).get('ortg_10'), (int, float)) and isinstance(profiles[s].get('drtg_10'), (int, float))}
    if model_team in net and net[model_team] <= COLD_NET:
        opponent = game['away'] if model_team == game['home'] else game['home']
        add('skip', 'model_side_cold', model_team,
            '%s is cold: net rating %+.1f over its last 10 games' % (model_team, net[model_team]),
            'Opponent: %s. The model leans on Elo and longer-window ratings that lag a slump, so it keeps backing '
            'struggling teams. Recorded trades where the model\'s side was at %g or worse won 1 of 6, plus CHA vs BKN on Nov 28.'
            % ('%+.1f' % net[opponent] if opponent in net else 'unknown', COLD_NET))
    if model_team and gaps[model_team] >= BIG_GAP:
        add('caution', 'large_model_market_gap', model_team, 'Model and Kalshi disagree by %.0f pts on %s' % (gaps[model_team]*100, model_team),
            'Large gaps did not win more often than small ones. Find the reason (injury, rest, lineup news) before buying; '
            'if you cannot explain it, pass.')
    if model_team and asks[model_team] >= FAVORITE and gaps[model_team] >= FAVORITE_GAP_CAUTION:
        skip = gaps[model_team] >= FAVORITE_GAP_SKIP
        add('skip' if skip else 'caution', 'model_likes_favorite', model_team,
            'Model likes the favorite %s at %.0f¢ (%+.0f pts)' % (model_team, asks[model_team]*100, gaps[model_team]*100),
            'Backtest on real Kalshi prices: when the model favored a 50¢+ team by 5+ pts, holding lost 7.3¢ (2025-26, 176 trades) '
            'and 7.7¢ (2026-27, 51) per contract, and 44% lost 40¢ or more. By 3-5 pts it still lost 4-6¢. '
            'All favorites without the model lost only about 2.7¢, so this signal is worse than none.')
    if model_team and asks[model_team] < .5:
        add('note', 'underdog', model_team, '%s is the underdog at %.0f¢' % (model_team, asks[model_team]*100),
            'Best backtested plan: do not buy pregame. If %s falls 10¢+ below its pregame price in the first half, buy the dip, '
            'set a stop 20¢ under that entry (act on settled prices), and hold to the end. That made +4.1¢ (174 trades, 2025-26) '
            'and +9.2¢ (30, 2026-27) per contract; paper-test it before sizing up.' % model_team)

    reported = bool(rotations) and all(not (rotations.get(side) or {}).get('injury_missing', True) for side in ('home', 'away'))
    if not reported:
        add('note', 'injury_report_missing', None, 'No injury report yet',
            'Injury checks start once both teams\' reports are collected (about 24 hours before tipoff).')
    flags.sort(key=lambda f: LEVELS.index(f['level']))
    verdict = ('skip' if any(f['level'] == 'skip' for f in flags) else 'caution' if any(f['level'] == 'caution' for f in flags)
               else 'clear' if reported and model_team else 'unchecked')
    return {'verdict': verdict, 'model_team': model_team, 'model_gap': gaps.get(model_team) if model_team else None,
            'model_ask': asks.get(model_team) if model_team else None, 'teams': teams, 'flags': flags,
            'basis': 'Review prompts from a small recorded sample and the model\'s missing injury weight; not fitted probabilities.'}


def load_trail(directory):
    path = Path(directory)/TRAIL_FILE
    return json.loads(path.read_text()) if path.exists() else {}


def update_trail(directory, rows, now, recordings=None):
    """Append each pregame forecast (thinned) so later scans can see the model's recent moves."""
    path = Path(directory)/TRAIL_FILE
    trail = load_trail(directory) if path.exists() else _bootstrap(recordings or Path(directory)/'recordings.sqlite3', rows, now)
    keep = {}
    for item in rows:
        p = (item.get('prediction') or item.get('preview_prediction') or {}).get('home_win_probability')
        gid = item.get('game_id')
        if not gid or instant(item['tipoff']) < now-timedelta(days=1):
            continue
        points = trail.get(gid, [])
        model_id = item.get('model_id')
        if isinstance(p, (int, float)) and instant(item['tipoff']) > now:
            last = points[-1] if points else None
            if (not last or (last[2] if len(last) > 2 else None) != model_id
                    or (now-instant(last[0])).total_seconds() >= 300 or abs(last[1]-p) >= .005):
                points.append([now.isoformat(), p, model_id])
        if points:
            keep[gid] = [pt for pt in points if instant(pt[0]) >= now-timedelta(hours=36)][-500:]
    atomic_json(path, keep)
    return keep


def _bootstrap(db_path, rows, now):
    """One-time seed from forecasts the recorder already archived (one per 10 minutes)."""
    trail = {}
    ids = [r['game_id'] for r in rows if r.get('game_id') and instant(r['tipoff']) > now]
    if not ids or not Path(db_path).exists():
        return trail
    try:
        db = sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro', uri=True, timeout=5)
        try:
            since = (now-timedelta(hours=TRAIL_HOURS)).isoformat()
            for gid in ids:
                bucket = None
                for at, model_id, body in db.execute("""SELECT f.recorded_at,f.model_id,p.body FROM forecasts f JOIN payloads p ON p.hash=f.payload_hash
                        WHERE f.game_id=? AND f.kind='issued_pregame' AND f.recorded_at>=? ORDER BY f.recorded_at""", (gid, since)):
                    b = instant(at).timestamp()//600
                    if b == bucket:
                        continue
                    bucket = b
                    p = (json.loads(zlib.decompress(body)).get('prediction') or {}).get('home_win_probability')
                    if isinstance(p, (int, float)):
                        trail.setdefault(gid, []).append([at, p, model_id])
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return trail


_PREGAME_ASKS = {}


def pregame_asks(directory, game):
    """Cheapest last recorded pregame buy ask per team (YES or opposite NO route). Cached after tipoff."""
    gid = game.get('game_id')
    if gid in _PREGAME_ASKS:
        return _PREGAME_ASKS[gid]
    path = Path(directory)/'recordings.sqlite3'
    if not gid or not path.exists():
        return {}
    tip = game['tipoff']
    asks = {}
    try:
        db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=5)
        try:
            for yes_team, yes_ask, no_ask in db.execute("""SELECT m.yes_team,b.yes_ask,b.no_ask FROM books b JOIN markets m ON m.ticker=b.ticker
                    WHERE b.id IN (SELECT max(id) FROM books WHERE game_id=? AND observed_at<? AND yes_ask IS NOT NULL AND no_ask IS NOT NULL GROUP BY ticker)""",
                    (gid, tip)):
                if yes_team not in (game['home'], game['away']):
                    continue
                other = game['away'] if yes_team == game['home'] else game['home']
                for team_, ask in ((yes_team, yes_ask), (other, no_ask)):
                    if isinstance(ask, (int, float)) and 0 < ask < 1 and (team_ not in asks or ask < asks[team_]):
                        asks[team_] = ask
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    if asks and instant(tip) <= datetime.now(timezone.utc):
        _PREGAME_ASKS[gid] = asks
    return asks


def dip_entry(game, now, pregame):
    """Live buy-the-dip check for an underdog the model liked pregame (backtested on Kalshi 1-minute prices)."""
    prediction = game.get('pregame_prediction') or {}
    home_p = prediction.get('home_win_probability')
    live = game.get('live_score') or {}
    if not isinstance(home_p, (int, float)) or not pregame or game.get('game_phase') != 'started':
        return None
    candidates = []
    for code in (game['home'], game['away']):
        p = home_p if code == game['home'] else 1-home_p
        ask = pregame.get(code)
        if ask is not None and ask < FAVORITE and p-ask >= DIP_MIN_GAP:
            candidates.append((p-ask, code, p, ask))
    if not candidates:
        return None
    gap, code, p, pre_ask = max(candidates)
    trigger = round(pre_ask-DIP, 2)
    current = best_asks(game, now).get(code)
    period = live.get('period')
    base = {'team': code, 'pregame_ask': pre_ask, 'pregame_probability': p, 'pregame_gap': gap,
            'trigger_ask': trigger, 'current_ask': current, 'period': period,
            'evidence': 'Backtest (real Kalshi 1-minute prices, out-of-sample model): +4.1¢/contract over 174 trades in 2025-26 and '
                        '+9.2¢ over 30 in 2026-27, holding to the end with the stop. Small edge, not proven; paper-test first.'}
    clock = live.get('clock_seconds')
    in_window = period == 1 or (period == 2 and isinstance(clock, (int, float)) and clock >= DIP_LAST_Q2_CLOCK)
    if not in_window:
        return {**base, 'status': 'expired', 'title': 'Dip-entry window closed for %s' % code,
                'detail': 'The dip entry is only tested in Q1 and the first half of Q2.'}
    if current is not None and current < round(pre_ask-DIP_MAX_DEPTH, 2):
        return {**base, 'status': 'missed', 'title': 'Too far: %s fell to %.0f¢ (pregame %.0f¢)' % (code, current*100, pre_ask*100),
                'detail': 'The tested entry is the first 10-15¢ dip. Deeper drops lost money in the backtest (about -9¢ per contract '
                          'at 20¢ dips), so this is not a dip entry. Skip unless it comes back up into the %.0f-%.0f¢ range.'
                          % (round(pre_ask-DIP_MAX_DEPTH, 2)*100, trigger*100)}
    if current is not None and current <= trigger:
        return {**base, 'status': 'buy', 'stop': round(current-DIP_STOP, 2),
                'title': 'Dip entry: %s at %.0f¢ (pregame %.0f¢)' % (code, current*100, pre_ask*100),
                'detail': 'Buy at the ask, set a stop at %.0f¢ (act when the price settles there, not on a 1-second spike), '
                          'and hold to the end. No small take-profit: early exits cost more than they saved in the backtest.'
                          % (max(.01, current-DIP_STOP)*100)}
    return {**base, 'status': 'watching',
            'title': 'Watching %s for a dip to %.0f¢ or lower' % (code, trigger*100),
            'detail': 'Pregame the model liked underdog %s (%.0f%% vs %.0f¢). Current ask %s. The signal turns on if the ask '
                      'falls to %.0f-%.0f¢ during Q1 or the first half of Q2.' % (code, p*100, pre_ask*100, '%.0f¢' % (current*100) if current else 'unavailable',
                      round(pre_ask-DIP_MAX_DEPTH, 2)*100, trigger*100)}


ORDER = ('buy', 'watch', 'check', 'wait', 'pass', 'skip')
SIZE_FRACTION = .02   # quarter Kelly from the dip-entry backtest (full Kelly about 7%); 20-25% per bet went broke in most simulations


def game_plan(game, now):
    """One plain-language action per game, built from the red flags and the live dip check."""
    phase = game.get('game_phase')
    if phase in ('final', 'postponed', 'canceled'):
        return None
    c = lambda v: '%.0f¢' % (v*100)
    plan = lambda action, headline, detail='': {'action': action, 'headline': headline, 'detail': detail,
                                                **({'size_fraction': SIZE_FRACTION} if action in ('buy', 'watch') else {})}
    if phase == 'started':
        d = game.get('dip_entry')
        if d and d['status'] == 'buy':
            return plan('buy', 'Buy %s now at %s or less' % (d['team'], c(d['current_ask'])),
                        'Stop at %s: sell if the price settles there. Then hold to the end; no small take-profit.' % c(max(.01, d['stop'])))
        if d and d['status'] == 'watching':
            return plan('watch', 'Buy %s only if it drops to %s-%s' % (d['team'], c(d['pregame_ask']-DIP_MAX_DEPTH), c(d['trigger_ask'])),
                        'Only during Q1 or the first half of Q2. Now %s.' % (c(d['current_ask']) if d.get('current_ask') else 'no quote'))
        if d and d['status'] == 'missed':
            return plan('pass', 'No trade: %s fell too far' % d['team'], 'Deeper drops lost money in testing.')
        return plan('pass', 'No trade setup', 'Game in progress. Manage any position you already hold with its stop.')
    if game.get('tipoff') and instant(game['tipoff']) <= now:
        return plan('pass', 'Tipping off: pregame window closed', 'Live signals appear once the score feed shows the game in progress.')
    r = game.get('red_flags') or {}
    first = lambda level: next((f for f in r.get('flags', []) if f['level'] == level), None)
    if r.get('verdict') == 'skip':
        return plan('skip', 'Skip: ' + first('skip')['title'])
    if r.get('verdict') == 'unchecked' or not r:
        return plan('wait', 'Wait: injury report or prices not in yet', 'Check back closer to tipoff.')
    team, gap, ask = r.get('model_team'), r.get('model_gap'), r.get('model_ask')
    caution = first('caution')
    if team and ask is not None and ask < FAVORITE and gap >= DIP_MIN_GAP:
        return plan('watch', "Don't buy before tip. After tip, watch %s for a dip to about %s-%s" % (team, c(ask-DIP_MAX_DEPTH), c(ask-DIP)),
                    'The exact range is set from the price at tipoff; the card turns into a buy signal when it hits.'
                    + (' Check first: %s.' % caution['title'] if caution else ''))
    if caution:
        return plan('check', 'Check first: ' + caution['title'], caution['detail'])
    return plan('pass', 'No trade: no edge worth taking',
                'Model %s %+.0f pts vs Kalshi.' % (team, gap*100) if team and gap is not None else '')
