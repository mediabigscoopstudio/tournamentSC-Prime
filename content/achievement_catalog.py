"""The sport-by-sport achievement catalog.

Pure data plus one idempotent sync function, so the same list seeds a fresh
database (from a migration, with historical models) and can be re-run later
(`manage.py sync_achievements`) to pick up edits or to link sports that were
seeded after the migration ran.

Criteria keys are the flat stat names produced by
`tournaments.player_stats.flat_stats` — 'basketball.career_points',
'chess.peak_rating', ... — and every criterion means "stat >= threshold".
That is why a few ideas from the plan are not here: "sub-60-minute 10K" or
"zero DNFs" are *upper* bounds, and "Giant Killer" in badminton needs ratings
we do not capture. They need a richer criteria format, not more catalog rows.

Tiers: bronze = a first taste, silver = established, gold = standout.
"""

# (name, icon, description, criteria, tier)
_B, _S, _G = 'bronze', 'silver', 'gold'

CATALOG = {
    'basketball': [
        ('First Bucket', '🏀', 'Scored your first points in a recorded game', {'basketball.career_points': 1}, _B),
        ('Double Digits', '🔟', 'Scored 10+ points in a single game', {'basketball.best_game_points': 10}, _B),
        ('Century Club', '💯', 'Scored 100 career points', {'basketball.career_points': 100}, _S),
        ('Sharpshooter', '🎯', 'Scored 30+ points in a single game', {'basketball.best_game_points': 30}, _G),
        ('Scoring Machine', '🔥', 'Scored 500 career points', {'basketball.career_points': 500}, _G),
        ('Dime Dropper', '🅰️', 'Dished 5+ assists in a single game', {'basketball.best_game_assists': 5}, _S),
        ('Pickpocket', '🕵️', 'Made 5+ steals in a single game', {'basketball.best_game_steals': 5}, _S),
        ('Board Man', '🧱', 'Grabbed 10+ rebounds in a single game', {'basketball.best_game_rebounds': 10}, _S),
        ('Double-Double', '✌️', 'Reached 10+ in two stats in one game', {'basketball.double_doubles': 1}, _G),
        ('Fair Play', '🤝', 'Played 5 tracked games without a foul', {'basketball.clean_games': 5}, _S),
        ('Undefeated Run', '🛡️', 'Won every game of a tournament', {'basketball.flawless_runs': 1}, _G),
        ('Hoops Champion', '🏆', 'Won a basketball tournament', {'basketball.titles': 1}, _G),
    ],
    'badminton': [
        ('First Rally', '🏸', 'Won your first badminton match', {'badminton.wins': 1}, _B),
        ('Court Regular', '🎽', 'Won 10 badminton matches', {'badminton.wins': 10}, _S),
        ('Smash Veteran', '💥', 'Won 50 badminton matches', {'badminton.wins': 50}, _G),
        ('Straight-Sets Specialist', '⚡', 'Won 5 matches without dropping a set', {'badminton.straight_set_wins': 5}, _S),
        ('Comeback Kid', '🔄', 'Won a match after losing the first set', {'badminton.comeback_wins': 1}, _S),
        ('Going the Distance', '⏱️', 'Won a match that went to a deciding set', {'badminton.three_set_wins': 1}, _B),
        ('Bagel Baker', '🥯', 'Won a set 21-0', {'badminton.bagels': 1}, _G),
        ('Winning Streak', '📈', 'Won 5 badminton matches in a row', {'badminton.best_streak': 5}, _S),
        ('Shuttle Finalist', '🥈', 'Reached a badminton final', {'badminton.finals': 1}, _S),
        ('Birdie Champion', '🏆', 'Won a badminton tournament', {'badminton.titles': 1}, _G),
    ],
    'pickleball': [
        ('First Dink', '🥒', 'Won your first pickleball match', {'pickleball.wins': 1}, _B),
        ('Kitchen Regular', '🍳', 'Won 10 pickleball matches', {'pickleball.wins': 10}, _S),
        ('Pickle Master', '👑', 'Won 50 pickleball matches', {'pickleball.wins': 50}, _G),
        ('Clean Sweep', '🧹', 'Won 5 matches without dropping a game', {'pickleball.straight_set_wins': 5}, _S),
        ('Down but Not Out', '🔄', 'Won a match after losing the first game', {'pickleball.comeback_wins': 1}, _S),
        ('Three-Game Thriller', '⏱️', 'Won a match that went to a deciding game', {'pickleball.three_set_wins': 1}, _B),
        ('Shutout Game', '🚫', 'Won a game without conceding a point', {'pickleball.bagels': 1}, _G),
        ('Hot Streak', '📈', 'Won 5 pickleball matches in a row', {'pickleball.best_streak': 5}, _S),
        ('Pickle Finalist', '🥈', 'Reached a pickleball final', {'pickleball.finals': 1}, _S),
        ('Pickleball Champion', '🏆', 'Won a pickleball tournament', {'pickleball.titles': 1}, _G),
    ],
    'chess': [
        ('First Checkmate', '♟️', 'Won your first chess game', {'chess.wins': 1}, _B),
        ('Club Player', '♞', 'Won 10 chess games', {'chess.wins': 10}, _S),
        ('Master of the Board', '♛', 'Won 50 chess games', {'chess.wins': 50}, _G),
        ('Checkmate Streak', '📈', 'Won 5 chess games in a row', {'chess.best_streak': 5}, _S),
        ('Perfect Score', '💎', 'Won every game of a tournament (3+ games)', {'chess.perfect_events': 1}, _G),
        ('Giant Slayer', '🗡️', 'Beat a player rated 200+ points higher', {'chess.upsets': 1}, _S),
        ('Draw Master', '🤝', 'Drew 10 chess games', {'chess.draws': 10}, _S),
        ('Swiss Survivor', '🧗', 'Played 5 chess games', {'chess.matches': 5}, _B),
        ('Rated 1200', '📊', 'Reached a 1200 rating', {'chess.peak_rating': 1200}, _B),
        ('Rated 1500', '📊', 'Reached a 1500 rating', {'chess.peak_rating': 1500}, _S),
        ('Rated 1800', '📊', 'Reached an 1800 rating', {'chess.peak_rating': 1800}, _G),
        ('Rated 2000', '🌟', 'Reached a 2000 rating', {'chess.peak_rating': 2000}, _G),
        ('Silver Knight', '🥈', 'Finished runner-up in a chess tournament', {'chess.finals': 1}, _S),
        ('Chess Champion', '🏆', 'Won a chess tournament', {'chess.titles': 1}, _G),
    ],
    'wrestling': [
        ('First Bout', '🤼', 'Competed in your first bout', {'wrestling.matches': 1}, _B),
        ('Mat Veteran', '🎖️', 'Won 10 bouts', {'wrestling.wins': 10}, _S),
        ('Unstoppable', '📈', 'Won 5 bouts in a row', {'wrestling.best_streak': 5}, _S),
        ('Flawless Run', '🛡️', 'Won every bout of a tournament', {'wrestling.flawless_runs': 1}, _G),
        ('Mat Finalist', '🥈', 'Reached a wrestling final', {'wrestling.finals': 1}, _S),
        ('Wrestling Champion', '🏆', 'Won a wrestling tournament', {'wrestling.titles': 1}, _G),
    ],
    'mobile-esports': [
        ('Booyah!', '🍗', 'Won a lobby', {'mobile-esports.wins': 1}, _B),
        ('Lobby Veteran', '🎮', 'Played 10 lobbies', {'mobile-esports.matches': 10}, _S),
        ('Ten-Kill Game', '🎯', 'Squad took 10+ kills in a single lobby', {'mobile-esports.best_kills': 10}, _S),
        ('Frag Hunter', '💀', 'Squad took 100 career kills', {'mobile-esports.squad_kills': 100}, _G),
        ('Podium Regular', '🥉', 'Finished top 3 in 5 lobbies', {'mobile-esports.top3': 5}, _S),
        ('Esports Champion', '🏆', 'Won an esports tournament', {'mobile-esports.titles': 1}, _G),
    ],
    'racing': [
        ('Race Winner', '🏁', 'Won a race', {'racing.wins': 1}, _B),
        ('First Podium', '🥇', 'Finished on the podium', {'racing.podiums': 1}, _B),
        ('Chequered Flag', '🏴', 'Finished 5 races', {'racing.finishes': 5}, _S),
        ('Hat-Trick', '🎩', 'Won 3 races', {'racing.wins': 3}, _G),
        ('Racing Champion', '🏆', 'Won a racing tournament', {'racing.titles': 1}, _G),
    ],
    'marathon': [
        ('First Finish', '🏃', 'Finished your first timed event', {'marathon.finishes': 1}, _B),
        ('5K Finisher', '5️⃣', 'Finished a 5K', {'marathon.finished_5k': 1}, _B),
        ('10K Finisher', '🔟', 'Finished a 10K', {'marathon.finished_10k': 1}, _S),
        ('Half Marathoner', '🥈', 'Finished a half marathon', {'marathon.finished_half': 1}, _S),
        ('Full Marathoner', '🏅', 'Finished a full marathon', {'marathon.finished_full': 1}, _G),
        ('Marathon Podium', '🥇', 'Finished on a podium', {'marathon.podiums': 1}, _S),
        ('Iron Streak', '🔗', 'Took part in 5 events', {'marathon.events': 5}, _S),
    ],
    # Platform-wide (no sport).
    None: [
        ('Multi-Sport Athlete', '🌐', 'Competed in 3 different sports', {'sports_played': 3}, _S),
        ('Trophy Cabinet', '🏛️', 'Won 3 tournament titles', {'total_titles': 3}, _G),
    ],
}


def iter_catalog():
    """Yield (sport_slug, sort_order, name, icon, description, criteria, tier)."""
    for slug, rows in CATALOG.items():
        for order, (name, icon, description, criteria, tier) in enumerate(rows, start=1):
            yield slug, order, name, icon, description, criteria, tier


def sync_catalog(Achievement, Sport):
    """Create or update every catalog achievement. Safe to run repeatedly.

    Takes the model classes as arguments so a migration can pass its historical
    models. Returns (created, updated). Admin-edited rows are not clobbered
    beyond the fields the catalog owns (description, icon, criteria, sport,
    tier, order); `is_active` is left alone so admins can retire a badge.
    """
    sports = {s.slug: s for s in Sport.objects.all()}
    created = updated = 0
    for slug, order, name, icon, description, criteria, tier in iter_catalog():
        sport = sports.get(slug) if slug else None
        obj, was_created = Achievement.objects.get_or_create(
            name=name,
            defaults={'icon': icon, 'description': description, 'criteria': criteria,
                      'sport': sport, 'tier': tier, 'sort_order': order})
        if was_created:
            created += 1
            continue
        changed = False
        for field, value in (('icon', icon), ('description', description), ('criteria', criteria),
                             ('tier', tier), ('sort_order', order)):
            if getattr(obj, field) != value:
                setattr(obj, field, value)
                changed = True
        if sport is not None and obj.sport_id != sport.pk:
            obj.sport = sport
            changed = True
        if changed:
            obj.save()
            updated += 1
    return created, updated
