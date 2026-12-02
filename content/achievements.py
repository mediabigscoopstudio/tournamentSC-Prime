"""Evaluating and presenting a player's achievements.

`award_achievements` is the one place that decides who has earned what; the
celery task, the backfill command and the profile page all go through it.
"""
from django.db.models import Sum

from .models import Achievement, UserAchievement


def player_stat_vocabulary(profile, data=None):
    """Every number an achievement criterion can refer to, for one player.

    `wins` and `tournaments` keep their original meaning (Standing totals) so
    the five original badges are unaffected; sport-scoped keys come from the
    per-sport stats engine (`data` = its precomputed result, to avoid a rerun).
    """
    from tournaments.models import Standing
    from tournaments.player_stats import flat_stats

    agg = Standing.objects.filter(player=profile).aggregate(total_wins=Sum('won'))
    stats = {
        'wins': agg['total_wins'] or 0,
        'tournaments': Standing.objects.filter(player=profile)
        .values('tournament_id').distinct().count(),
    }
    stats.update(flat_stats(profile, data))
    return stats


def _met(criteria, stats):
    return bool(criteria) and all(stats.get(key, 0) >= need for key, need in criteria.items())


def award_achievements(profile, stats=None):
    """Grant every active achievement the player now qualifies for.

    Returns the list of newly awarded Achievement objects.
    """
    stats = stats if stats is not None else player_stat_vocabulary(profile)
    already = set(UserAchievement.objects.filter(user_id=profile.user_id)
                  .values_list('achievement_id', flat=True))
    awarded = []
    for ach in Achievement.objects.filter(is_active=True).exclude(pk__in=already):
        if _met(ach.criteria or {}, stats):
            _, created = UserAchievement.objects.get_or_create(user_id=profile.user_id, achievement=ach)
            if created:
                awarded.append(ach)
    return awarded


def _sport_of(ach, sports_by_slug):
    """The sport a badge belongs to: its linked sport, else the sport named by its
    criteria keys ('chess.wins' -> chess). The fallback keeps badges grouped
    correctly on a database whose sports were seeded after the badges."""
    if ach.sport_id is not None:
        return ach.sport
    for key in (ach.criteria or {}):
        slug, dot, _stat = key.partition('.')
        if dot and slug in sports_by_slug:
            return sports_by_slug[slug]
    return None


def achievement_progress(profile, stats=None):
    """Every active achievement with the player's progress toward it.

    Returns {'overall': [...], 'by_sport': [(sport, [...]), ...]} where each
    item is {'achievement', 'earned', 'earned_at', 'percent', 'current', 'target'}.
    Earned achievements always show 100% even if the stat later dips.
    """
    from tournaments.models import Sport
    stats = stats if stats is not None else player_stat_vocabulary(profile)
    earned = {ua.achievement_id: ua for ua in
              UserAchievement.objects.filter(user_id=profile.user_id)}
    sports_by_slug = {s.slug: s for s in Sport.objects.all()}
    items = []
    for ach in Achievement.objects.filter(is_active=True).select_related('sport'):
        criteria = ach.criteria or {}
        if not criteria:
            continue
        ua = earned.get(ach.pk)
        sport = _sport_of(ach, sports_by_slug)
        if sport is None and any('.' in key for key in criteria):
            continue            # a sport-scoped badge for a sport not on this platform
        # Progress on the criterion furthest from done; ties show the first.
        ratios = []
        for key, need in criteria.items():
            have = stats.get(key, 0) or 0
            ratios.append((min(have / need, 1.0) if need else 1.0, key, have, need))
        ratio, key, have, need = min(ratios, key=lambda r: r[0])
        items.append({
            'achievement': ach,
            'sport': sport,
            'earned': ua is not None,
            'earned_at': ua.created_at if ua else None,
            'percent': 100 if ua else min(int(ratio * 100), 99),
            'current': int(need if ua else min(have, need)),
            'target': int(need),
        })

    def order(item):
        a = item['achievement']
        return (not item['earned'], -item['percent'], a.sort_order, a.name)

    overall = sorted((i for i in items if i['sport'] is None), key=order)
    by_sport = {}
    for i in items:
        if i['sport'] is not None:
            by_sport.setdefault(i['sport'], []).append(i)
    grouped = [(sport, sorted(rows, key=order)) for sport, rows in
               sorted(by_sport.items(), key=lambda kv: kv[0].name)]
    return {'overall': overall, 'by_sport': grouped}


def achievement_groups(progress, active_sport_ids):
    """Flatten `achievement_progress` into display groups for the profile page.

    Shows platform-wide badges plus only the sports this player has history in
    (or has already earned a badge in) — a wall of locked badges for sports they
    never played is noise.
    """
    def group(name, icon, items):
        earned = sum(1 for i in items if i['earned'])
        return {'name': name, 'icon': icon, 'items': items, 'earned': earned, 'total': len(items)}

    groups = []
    if progress['overall']:
        groups.append(group('Platform', '🌐', progress['overall']))
    for sport, items in progress['by_sport']:
        if sport.pk in active_sport_ids or any(i['earned'] for i in items):
            groups.append(group(sport.name, sport.icon, items))
    return groups
