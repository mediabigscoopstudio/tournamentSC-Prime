"""Per-sport career statistics for a PlayerProfile, derived from match data.

Nothing here is stored: every number is recomputed from completed fixtures,
participants and live-scoring events, so a profile can never drift from the
match records (a corrected score simply changes the next read).

A player "appears" in a fixture two ways:
* individually — a FixtureParticipant whose `player` is this profile
  (singles badminton, chess, racing, marathon...), or
* through a team — a FixtureParticipant whose `team` is one of the teams the
  player is rostered on (basketball, doubles pairs, esports squads).

Roster membership is not dated, so a team result counts for everyone currently
on that roster. Per-player basketball numbers are stricter: they come only from
score events the scorer attributed to this player's roster entry.

Public API
----------
player_sport_stats(profile)  -> {sport_slug: {...}} for the profile page
stat_chips(profile, slug)    -> a few short strings for the organizer's type-ahead
flat_stats(profile)          -> {"basketball.career_points": 12, ...} for achievements
"""
from collections import defaultdict

from django.db.models import Q

from . import constants as C
from .models import FixtureParticipant, ScoreEvent, Standing

# ---------------------------------------------------------------------------
# Display tables — which numbers appear on a sport's card, in order.
# (stat key, label, suffix). A stat that is None/missing is simply not shown.
# ---------------------------------------------------------------------------
CARD_FIELDS = {
    'basketball': [
        ('matches', 'Games', ''), ('wins', 'Wins', ''), ('win_pct', 'Win rate', '%'),
        ('career_points', 'Points', ''), ('ppg', 'Points / game', ''),
        ('best_game_points', 'Best game', ' pts'), ('career_assists', 'Assists', ''),
        ('career_rebounds', 'Rebounds', ''), ('career_steals', 'Steals', ''),
        ('titles', 'Titles', ''),
    ],
    'badminton': [
        ('matches', 'Matches', ''), ('wins', 'Wins', ''), ('win_pct', 'Win rate', '%'),
        ('sets_won', 'Sets won', ''), ('points_won', 'Points won', ''),
        ('best_streak', 'Best streak', ''), ('straight_set_wins', 'Straight-set wins', ''),
        ('comeback_wins', 'Comeback wins', ''), ('titles', 'Titles', ''),
    ],
    'chess': [
        ('matches', 'Games', ''), ('wins', 'Wins', ''), ('draws', 'Draws', ''),
        ('losses', 'Losses', ''), ('score_pct', 'Score', '%'), ('rating', 'Rating', ''),
        ('peak_rating', 'Peak rating', ''), ('best_streak', 'Best streak', ''),
        ('titles', 'Titles', ''),
    ],
    'wrestling': [
        ('matches', 'Bouts', ''), ('wins', 'Wins', ''), ('losses', 'Losses', ''),
        ('win_pct', 'Win rate', '%'), ('best_streak', 'Best streak', ''),
        ('flawless_runs', 'Flawless runs', ''), ('titles', 'Titles', ''),
    ],
    'mobile-esports': [
        ('matches', 'Lobbies', ''), ('wins', 'Wins', ''), ('top3', 'Top-3 finishes', ''),
        ('squad_kills', 'Squad kills', ''), ('best_kills', 'Best lobby', ' kills'),
        ('avg_kills', 'Kills / lobby', ''), ('titles', 'Titles', ''),
    ],
    'racing': [
        ('matches', 'Races', ''), ('finishes', 'Finishes', ''), ('wins', 'Wins', ''),
        ('podiums', 'Podiums', ''), ('dnfs', 'DNFs', ''),
        ('best_time', 'Best time', ''), ('titles', 'Titles', ''),
    ],
    'marathon': [
        ('matches', 'Events', ''), ('finishes', 'Finishes', ''), ('podiums', 'Podiums', ''),
        ('pb_5k', '5K best', ''), ('pb_10k', '10K best', ''),
        ('pb_half', 'Half best', ''), ('pb_full', 'Full best', ''),
        ('best_pace', 'Best pace', ' /km'), ('titles', 'Titles', ''),
    ],
}
CARD_FIELDS['pickleball'] = CARD_FIELDS['badminton']
GENERIC_FIELDS = [('matches', 'Matches', ''), ('wins', 'Wins', ''), ('losses', 'Losses', ''),
                  ('win_pct', 'Win rate', '%'), ('titles', 'Titles', '')]

# Stats shown as a time rather than a number.
_TIME_KEYS = {'best_time', 'pb_5k', 'pb_10k', 'pb_half', 'pb_full'}

# Marathon distance buckets (km): key -> (low, high).
_DISTANCE_BUCKETS = {
    'pb_5k': (4.5, 5.5), 'pb_10k': (9.5, 10.5),
    'pb_half': (20.5, 21.6), 'pb_full': (41.5, 43.0),
}


def format_ms(ms):
    """3723000 -> '1:02:03'; 125400 -> '2:05.4'."""
    if ms is None:
        return None
    total_seconds = ms / 1000.0
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours >= 1:
        return f'{int(hours)}:{int(minutes):02d}:{int(seconds):02d}'
    return f'{int(minutes)}:{seconds:04.1f}'


def _pct(part, whole):
    return round(part * 100 / whole) if whole else None


def _num(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Gathering a player's appearances
# ---------------------------------------------------------------------------
def _membership_ids_and_teams(profile):
    memberships = list(profile.team_memberships.filter(is_approved=True))
    return {m.id for m in memberships}, {m.team_id for m in memberships}


def _appearances(profile, sport_slug=None):
    """Every completed fixture slot this player filled, grouped by sport slug.

    Each entry is (my_participant, [other_participants]).
    """
    _, team_ids = _membership_ids_and_teams(profile)
    q = Q(player=profile)
    if team_ids:
        q |= Q(team_id__in=team_ids)
    qs = (FixtureParticipant.objects.filter(
        q, fixture__is_removed=False, fixture__status='COMPLETED',
        fixture__tournament__is_removed=False)
        .exclude(fixture__tournament__status__in=('DRAFT', 'CANCELLED'))
        .select_related('fixture__tournament__sport', 'fixture__event_category')
        .prefetch_related('fixture__participants__team', 'fixture__participants__player')
        .order_by('fixture__updated_at', 'fixture_id'))
    if sport_slug:
        qs = qs.filter(fixture__tournament__sport__slug=sport_slug)

    grouped = defaultdict(list)
    seen = set()
    for mine in qs:
        if mine.fixture_id in seen:      # same fixture can't count twice (e.g. two roster teams)
            continue
        seen.add(mine.fixture_id)
        others = [p for p in mine.fixture.participants.all() if p.id != mine.id]
        grouped[mine.fixture.tournament.sport.slug].append((mine, others))
    return grouped


def _outcome(mine, others):
    """'win' | 'loss' | 'draw' | 'bye' | None for a head-to-head appearance."""
    if not others:
        return 'bye'
    if len(others) != 1:
        return None
    opp = others[0]
    m, o = _num(mine.score), _num(opp.score)
    if m is not None and o is not None and m != o:
        return 'win' if m > o else 'loss'
    if mine.is_winner is True:
        return 'win'
    if opp.is_winner is True:
        return 'loss'
    if m is not None and o is not None and m == o:
        return 'draw'
    return None


def _streaks(outcomes):
    best = run = 0
    for o in outcomes:
        run = run + 1 if o == 'win' else 0
        best = max(best, run)
    return best


# ---------------------------------------------------------------------------
# Titles / finals — who won each tournament this player was in
# ---------------------------------------------------------------------------
def _is_third_place(fx):
    name = (fx.round_name or '').lower()
    return '3rd' in name or 'third' in name


def _podium_keys(tournament):
    """((kind, id) of champion, (kind, id) of runner-up) — either may be None.

    Only for finished tournaments; keys look like ('player', 4) / ('team', 9).
    """
    if tournament.status != 'COMPLETED':
        return None, None

    def key_of(p):
        if p.team_id:
            return ('team', p.team_id)
        if p.player_id:
            return ('player', p.player_id)
        return None

    fixtures = list(tournament.fixtures.filter(is_removed=False).prefetch_related('participants'))
    if not fixtures:
        return None, None

    if tournament.format in (C.FORMAT_ROUND_ROBIN, C.FORMAT_SWISS) and not tournament.is_pool_stage:
        rows = list(Standing.objects.filter(tournament=tournament, group_name='')
                    .order_by('position')[:2])

        def srow(s):
            return ('team', s.team_id) if s.team_id else (('player', s.player_id) if s.player_id else None)
        first = srow(rows[0]) if rows else None
        second = srow(rows[1]) if len(rows) > 1 else None
        return first, second

    if tournament.format in (C.FORMAT_TIME_TRIAL, C.FORMAT_SINGLE_EVENT):
        last = max(fixtures, key=lambda f: (f.session_no, f.sequence))
        ordered = [p for p in last.ordered_participants() if p.result_state == 'OK' and p.time_ms]
        ordered.sort(key=lambda p: p.time_ms)
        first = key_of(ordered[0]) if ordered else None
        second = key_of(ordered[1]) if len(ordered) > 1 else None
        return first, second

    # Knockout (plain or pool-derived): the last round's non-3rd-place match.
    bracket = [f for f in fixtures if f.stage == C.STAGE_KNOCKOUT] or fixtures
    last_round = max(f.round_no for f in bracket)
    finals = [f for f in bracket if f.round_no == last_round and not _is_third_place(f)]
    final = finals[0] if finals else None
    if not final or final.status != 'COMPLETED':
        return None, None
    parts = list(final.participants.all())
    winner = next((p for p in parts if p.is_winner), None)
    if winner is None and len(parts) == 2:
        a, b = _num(parts[0].score), _num(parts[1].score)
        if a is not None and b is not None and a != b:
            winner = parts[0] if a > b else parts[1]
    if winner is None:
        return None, None
    runner = next((p for p in parts if p.id != winner.id), None)
    return key_of(winner), (key_of(runner) if runner else None)


def _title_counts(profile, appearances):
    """(titles, finals) = tournaments this player's side won / lost the final of."""
    _, team_ids = _membership_ids_and_teams(profile)
    mine = {('player', profile.pk)} | {('team', t) for t in team_ids}
    tournaments = {}
    for part, _others in appearances:
        tournaments[part.fixture.tournament_id] = part.fixture.tournament
    titles = finals = 0
    for t in tournaments.values():
        champ, runner = _podium_keys(t)
        if champ in mine:
            titles += 1
        elif runner in mine:
            finals += 1
    return titles, finals


# ---------------------------------------------------------------------------
# Sport computations — each takes [(mine, others)] and returns a stats dict
# ---------------------------------------------------------------------------
def _head_to_head(rows):
    """Wins/losses/draws/streak over head-to-head appearances (byes excluded)."""
    outcomes = [_outcome(m, o) for m, o in rows]
    real = [o for o in outcomes if o in ('win', 'loss', 'draw')]
    wins = real.count('win')
    losses = real.count('loss')
    draws = real.count('draw')
    return {
        'matches': len(real), 'wins': wins, 'losses': losses, 'draws': draws,
        'win_pct': _pct(wins, len(real)), 'best_streak': _streaks(real),
        'byes': outcomes.count('bye'),
    }, outcomes


def _flawless_runs(rows, min_matches=2):
    """Tournaments where the player won every one of >= min_matches head-to-head games."""
    by_t = defaultdict(list)
    for m, o in rows:
        out = _outcome(m, o)
        if out in ('win', 'loss', 'draw'):
            by_t[m.fixture.tournament_id].append(out)
    return sum(1 for outs in by_t.values() if len(outs) >= min_matches and all(x == 'win' for x in outs))


def _basketball(profile, rows):
    stats, _ = _head_to_head(rows)
    membership_ids, _team_ids = _membership_ids_and_teams(profile)
    fixture_ids = [m.fixture_id for m, _o in rows]
    per_game = defaultdict(lambda: {'pts': 0, 'ast': 0, 'reb': 0, 'stl': 0, 'fouls': 0, 'ft': 0})
    if membership_ids and fixture_ids:
        events = (ScoreEvent.objects.filter(fixture_id__in=fixture_ids)
                  .only('fixture_id', 'event_type', 'score_snapshot'))
        for ev in events:
            snap = ev.score_snapshot or {}
            if snap.get('membership_id') not in membership_ids:
                continue
            g = per_game[ev.fixture_id]
            if ev.event_type == 'score':
                pts = _num(snap.get('points')) or 0
                g['pts'] += int(pts)
                if snap.get('is_ft'):
                    g['ft'] += 1
            elif ev.event_type == 'assist':
                g['ast'] += 1
            elif ev.event_type == 'rebound':
                g['reb'] += 1
            elif ev.event_type == 'steal':
                g['stl'] += 1
            elif ev.event_type == 'foul':
                g['fouls'] += 1

    tracked = len(per_game)
    games = list(per_game.values())
    stats.update({
        'tracked_games': tracked,
        'career_points': sum(g['pts'] for g in games),
        'career_assists': sum(g['ast'] for g in games),
        'career_rebounds': sum(g['reb'] for g in games),
        'career_steals': sum(g['stl'] for g in games),
        'career_fouls': sum(g['fouls'] for g in games),
        'free_throws_made': sum(g['ft'] for g in games),
        'best_game_points': max((g['pts'] for g in games), default=0),
        'best_game_assists': max((g['ast'] for g in games), default=0),
        'best_game_rebounds': max((g['reb'] for g in games), default=0),
        'best_game_steals': max((g['stl'] for g in games), default=0),
        'double_doubles': sum(
            1 for g in games
            if sum(1 for v in (g['pts'], g['ast'], g['reb'], g['stl']) if v >= 10) >= 2),
        'clean_games': sum(1 for g in games if g['fouls'] == 0),
        'flawless_runs': _flawless_runs(rows),
    })
    stats['ppg'] = round(stats['career_points'] / tracked, 1) if tracked else None
    return stats


def _racket(profile, rows):
    stats, outcomes = _head_to_head(rows)
    sets_won = sets_lost = points_won = points_lost = 0
    straight = comeback = distance = bagels = 0
    for mine, others in rows:
        fx = mine.fixture
        sets = [s for s in (fx.set_scores or []) if isinstance(s, dict)]
        if len(others) != 1 or not sets:
            continue
        side, other = ('a', 'b') if mine.slot == 0 else ('b', 'a')
        my_sets = opp_sets = 0
        first_set_lost = False
        for i, s in enumerate(sets):
            mine_pts, opp_pts = s.get(side, 0) or 0, s.get(other, 0) or 0
            if mine_pts == 0 and opp_pts == 0:
                continue                      # an opened-but-unplayed set
            points_won += mine_pts
            points_lost += opp_pts
            if mine_pts > opp_pts:
                my_sets += 1
                if opp_pts == 0:
                    bagels += 1
            elif opp_pts > mine_pts:
                opp_sets += 1
                if i == 0:
                    first_set_lost = True
        sets_won += my_sets
        sets_lost += opp_sets
        if _outcome(mine, others) == 'win':
            if opp_sets == 0 and my_sets >= 2:
                straight += 1
            if first_set_lost:
                comeback += 1
            if my_sets + opp_sets >= 3:
                distance += 1
    stats.update({
        'sets_won': sets_won, 'sets_lost': sets_lost,
        'points_won': points_won, 'points_lost': points_lost,
        'straight_set_wins': straight, 'comeback_wins': comeback,
        'three_set_wins': distance, 'bagels': bagels,
    })
    return stats


def _chess(profile, rows):
    stats, outcomes = _head_to_head(rows)
    points = 0.0
    upsets = 0
    peak = profile.rating or 0
    latest_rating = profile.rating
    by_t = defaultdict(list)
    for (mine, others), out in zip(rows, outcomes):
        r = _num((mine.stats or {}).get('rating'))
        if r:
            peak = max(peak, int(r))
            latest_rating = int(r)
        if out in ('win', 'loss', 'draw'):
            points += 1 if out == 'win' else 0.5 if out == 'draw' else 0
            by_t[mine.fixture.tournament_id].append(out)
        if out == 'win' and others:
            opp_r = _num((others[0].stats or {}).get('rating'))
            if r and opp_r and opp_r >= r + 200:
                upsets += 1
    stats.update({
        'points': points,
        'score_pct': _pct(points, stats['matches']),
        'upsets': upsets,
        'rating': latest_rating, 'peak_rating': peak or None,
        'perfect_events': sum(1 for o in by_t.values() if len(o) >= 3 and all(x == 'win' for x in o)),
        'flawless_runs': _flawless_runs(rows),
    })
    return stats


def _wrestling(profile, rows):
    stats, _ = _head_to_head(rows)
    stats['flawless_runs'] = _flawless_runs(rows)
    return stats


def _esports(profile, rows):
    lobbies = wins = top3 = kills = best = 0
    for mine, others in rows:
        lobbies += 1
        placement = mine.rank or _num((mine.stats or {}).get('placement'))
        if placement:
            wins += 1 if int(placement) == 1 else 0
            top3 += 1 if int(placement) <= 3 else 0
        k = int(_num((mine.stats or {}).get('kills')) or 0)
        kills += k
        best = max(best, k)
    return {
        'matches': lobbies, 'wins': wins, 'top3': top3, 'losses': None,
        'squad_kills': kills, 'best_kills': best,
        'avg_kills': round(kills / lobbies, 1) if lobbies else None,
    }


def _timed(profile, rows, slug):
    """Racing and marathon: results ranked by finish time within each event."""
    finishes = dnfs = wins = podiums = 0
    best_ms = None
    best_pace = None
    pbs = {}
    events = set()
    for mine, others in rows:
        events.add(mine.fixture.tournament_id)
        field = [mine] + others
        ok = sorted((p for p in field if p.result_state == 'OK' and p.time_ms), key=lambda p: p.time_ms)
        if mine.result_state != 'OK' or not mine.time_ms:
            dnfs += 1
            continue
        finishes += 1
        rank = mine.rank or (ok.index(mine) + 1 if mine in ok else None)
        if rank and len(ok) >= 2:
            wins += 1 if rank == 1 else 0
            podiums += 1 if rank <= 3 else 0
        if best_ms is None or mine.time_ms < best_ms:
            best_ms = mine.time_ms
        distance = getattr(mine.fixture.event_category, 'distance_km', None)
        if distance:
            km = float(distance)
            pace = mine.time_ms / 1000.0 / km if km > 0 else None
            if pace and (best_pace is None or pace < best_pace):
                best_pace = pace
            for key, (lo, hi) in _DISTANCE_BUCKETS.items():
                if lo <= km <= hi and (key not in pbs or mine.time_ms < pbs[key]):
                    pbs[key] = mine.time_ms
    stats = {
        'matches': len(rows), 'finishes': finishes, 'dnfs': dnfs, 'wins': wins,
        'podiums': podiums, 'losses': None, 'events': len(events),
        'best_time_ms': best_ms,
        'best_pace_s': round(best_pace) if best_pace else None,
    }
    stats.update({k: v for k, v in (('pb_5k_ms', pbs.get('pb_5k')), ('pb_10k_ms', pbs.get('pb_10k')),
                                     ('pb_half_ms', pbs.get('pb_half')), ('pb_full_ms', pbs.get('pb_full')))
                  if v})
    # Distance finisher flags (1/0) so achievements can be plain thresholds.
    for key in ('pb_5k', 'pb_10k', 'pb_half', 'pb_full'):
        stats[f'finished_{key[3:]}'] = 1 if stats.get(f'{key}_ms') else 0
    stats['best_time'] = format_ms(best_ms)
    for key in ('pb_5k', 'pb_10k', 'pb_half', 'pb_full'):
        if stats.get(f'{key}_ms'):
            stats[key] = format_ms(stats[f'{key}_ms'])
    if best_pace:
        m, s = divmod(int(round(best_pace)), 60)
        stats['best_pace'] = f'{m}:{s:02d}'
    return stats


def _generic(profile, rows):
    stats, _ = _head_to_head(rows)
    return stats


_SPORT_FUNCS = {
    'basketball': _basketball,
    'badminton': _racket,
    'pickleball': _racket,
    'chess': _chess,
    'wrestling': _wrestling,
    'mobile-esports': _esports,
}
_TIMED_SPORTS = {'racing', 'marathon'}


def _compute_sport(profile, slug, rows):
    if slug in _TIMED_SPORTS:
        stats = _timed(profile, rows, slug)
    else:
        stats = _SPORT_FUNCS.get(slug, _generic)(profile, rows)
    titles, finals = _title_counts(profile, rows)
    stats['titles'] = titles
    stats['finals'] = finals
    stats['tournaments'] = len({m.fixture.tournament_id for m, _o in rows})
    return stats


def _display(slug, stats):
    fields = CARD_FIELDS.get(slug, GENERIC_FIELDS)
    out = []
    for key, label, suffix in fields:
        value = stats.get(key)
        if value is None or value == '':
            continue
        out.append({'label': label, 'value': f'{value}{suffix}', 'key': key})
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def player_sport_stats(profile, sport_slug=None):
    """{slug: {'sport_name', 'icon', 'stats', 'display'}} — only sports with history.

    Ordered with the sport the player has played most first.
    """
    from .models import Sport
    grouped = _appearances(profile, sport_slug)
    sports = {s.slug: s for s in Sport.objects.filter(slug__in=list(grouped))}
    result = {}
    for slug, rows in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
        stats = _compute_sport(profile, slug, rows)
        sport = sports.get(slug)
        result[slug] = {
            'slug': slug,
            'sport_name': sport.name if sport else slug.title(),
            'icon': sport.icon if sport else '🏅',
            'stats': stats,
            'display': _display(slug, stats),
        }
    return result


def stat_chips(profile, sport_slug=None):
    """Up to three short facts for the organizer's player suggestion row."""
    try:
        data = player_sport_stats(profile, sport_slug)
        if not data and sport_slug:
            data = player_sport_stats(profile)     # nothing in this sport: show anything
    except Exception:       # a suggestion list must never break on a stats edge case
        return []
    if not data:
        return ['New player']
    slug, entry = next(iter(data.items()))
    s = entry['stats']
    icon = entry['icon']
    chips = []
    if slug == 'chess':
        if s.get('rating'):
            chips.append(f'♟ {s["rating"]} rating')
        chips.append(f'{s["wins"]}W-{s["draws"]}D-{s["losses"]}L')
    elif slug == 'basketball':
        chips.append(f'{icon} {s["matches"]} games')
        if s.get('ppg') is not None:
            chips.append(f'{s["ppg"]} pts/g')
        if s.get('win_pct') is not None:
            chips.append(f'{s["win_pct"]}% wins')
    elif slug in _TIMED_SPORTS:
        chips.append(f'{icon} {s["matches"]} {"races" if slug == "racing" else "events"}')
        if s.get('best_time'):
            chips.append(f'best {s["best_time"]}')
        if s.get('podiums'):
            chips.append(f'{s["podiums"]} podiums')
    elif slug == 'mobile-esports':
        chips.append(f'{icon} {s["matches"]} lobbies')
        chips.append(f'{s["squad_kills"]} kills')
    else:
        chips.append(f'{icon} {s["matches"]} matches')
        if s.get('win_pct') is not None:
            chips.append(f'{s["win_pct"]}% wins')
    if s.get('titles'):
        chips.append(f'🏆 {s["titles"]}')
    return chips[:3]


def flat_stats(profile, data=None):
    """Every numeric stat as 'sport.key' plus a few cross-sport totals.

    This is the vocabulary achievement criteria are written in. Pass `data`
    (the result of `player_sport_stats`) to avoid computing it twice.
    """
    out = {}
    data = data if data is not None else player_sport_stats(profile)
    total_titles = 0
    for slug, entry in data.items():
        for key, value in entry['stats'].items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[f'{slug}.{key}'] = value
        total_titles += entry['stats'].get('titles') or 0
    out['sports_played'] = len(data)
    out['total_titles'] = total_titles
    return out
