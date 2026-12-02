"""Unclaimed profiles, player search, and per-sport career stats."""
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts import player_identity as pid
from accounts.models import OrganizerProfile, PlayerProfile, User
from tournaments import constants as C
from tournaments.models import (EventCategory, Fixture, FixtureParticipant, IndividualRegistration,
                                ScoreEvent, Sport, Standing, Team, TeamMembership, Tournament)
from tournaments.player_stats import flat_stats, player_sport_stats, stat_chips


def make_organizer(tag):
    user = User.objects.create_user(username=f'org_{tag}', email=f'org_{tag}@example.com',
                                    password='password123')
    return OrganizerProfile.objects.create(user=user, organization_name=f'Org {tag}', is_approved=True)


def make_sport(slug, name=None, fmt=C.FORMAT_KNOCKOUT):
    sport, _ = Sport.objects.get_or_create(
        slug=slug, defaults={'name': name or slug.title(), 'icon': '🏅', 'format_type': 'BOTH',
                             'default_format': fmt})
    return sport


def make_tournament(organizer, sport, fmt=C.FORMAT_KNOCKOUT, name='T', status='COMPLETED'):
    today = timezone.now().date()
    return Tournament.objects.create(
        name=name, slug=f'{name}-{sport.slug}-{Tournament.objects.count()}'.lower().replace(' ', '-'),
        sport=sport, organizer=organizer, start_date=today, end_date=today, format=fmt, status=status)


def h2h(tournament, a, b, score_a, score_b, round_no=1, round_name='Round', winner=None, **fx_kwargs):
    """A completed two-sided fixture. a/b are kwargs dicts for FixtureParticipant."""
    fx = Fixture.objects.create(tournament=tournament, round_no=round_no, sequence=0,
                                round_name=round_name, status='COMPLETED', **fx_kwargs)
    pa = FixtureParticipant.objects.create(fixture=fx, slot=0, score=score_a, **a)
    pb = FixtureParticipant.objects.create(fixture=fx, slot=1, score=score_b, **b)
    if winner is None and score_a != score_b:
        winner = pa if score_a > score_b else pb
    if winner is not None:
        winner.is_winner = True
        winner.save(update_fields=['is_winner'])
    return fx, pa, pb


class UnclaimedProfileTests(TestCase):
    def setUp(self):
        self.org = make_organizer('a')
        self.other_org = make_organizer('b')

    def test_unclaimed_profile_is_inactive_placeholder_with_a_real_name(self):
        p = pid.create_unclaimed_profile('  Amit   Nayak ', self.org, rating=1500)
        self.assertFalse(p.is_claimed)
        self.assertEqual(p.created_by, self.org)
        self.assertEqual(p.rating, 1500)
        self.assertEqual(p.user.display_name, 'Amit Nayak')
        self.assertFalse(p.user.is_active)
        self.assertFalse(p.user.has_usable_password())
        self.assertTrue(pid.is_placeholder(p.user))
        self.assertIsNone(p.user.uid)

    def test_two_unclaimed_profiles_with_one_name_do_not_collide(self):
        a = pid.create_unclaimed_profile('Raj Kumar', self.org)
        b = pid.create_unclaimed_profile('Raj Kumar', self.org)
        self.assertNotEqual(a.pk, b.pk)
        self.assertNotEqual(a.user.email, b.user.email)

    def test_typed_name_reuses_same_organizers_profile_when_unambiguous(self):
        first = pid.resolve_profile_for_entry(self.org, 'Priya Rao')
        again = pid.resolve_profile_for_entry(self.org, 'priya  rao')
        self.assertEqual(first.pk, again.pk)

    def test_typed_name_never_reuses_another_organizers_profile(self):
        first = pid.resolve_profile_for_entry(self.org, 'Priya Rao')
        theirs = pid.resolve_profile_for_entry(self.other_org, 'Priya Rao')
        self.assertNotEqual(first.pk, theirs.pk)

    def test_typed_name_never_auto_links_to_a_claimed_account(self):
        real = User.objects.create_user(username='priya', email='priya@example.com',
                                        password='pw12345678', first_name='Priya', last_name='Rao')
        got = pid.resolve_profile_for_entry(self.org, 'Priya Rao')
        self.assertNotEqual(got.user_id, real.pk)
        self.assertFalse(got.is_claimed)

    def test_phone_must_agree_to_reuse(self):
        sport = make_sport('chess', fmt=C.FORMAT_ROUND_ROBIN)
        t = make_tournament(self.org, sport, C.FORMAT_ROUND_ROBIN)
        p = pid.create_unclaimed_profile('Sam Fernandes', self.org)
        IndividualRegistration.objects.create(tournament=t, player=p, display_name='Sam Fernandes',
                                              phone_number='+91 98765 43210')
        same = pid.find_reusable_unclaimed(self.org, 'Sam Fernandes', '9876543210')
        self.assertEqual(same.pk, p.pk)
        # A different phone is a different person with the same name.
        self.assertIsNone(pid.find_reusable_unclaimed(self.org, 'Sam Fernandes', '9000000001'))
        # No phone typed, but we hold one on file: too ambiguous to reuse.
        self.assertIsNone(pid.find_reusable_unclaimed(self.org, 'Sam Fernandes', ''))

    def test_can_use_profile_privacy(self):
        mine = pid.create_unclaimed_profile('Mine', self.org)
        self.assertTrue(pid.can_use_profile(self.org, mine))
        self.assertFalse(pid.can_use_profile(self.other_org, mine))
        real = User.objects.create_user(username='real', email='real@example.com', password='pw12345678')
        self.assertTrue(pid.can_use_profile(self.other_org, real.player_profile))
        real.is_suspended = True
        real.save()
        self.assertFalse(pid.can_use_profile(self.other_org, real.player_profile))

    def test_rename_unclaimed_only(self):
        p = pid.create_unclaimed_profile('Old Name', self.org)
        pid.rename_unclaimed(p, 'New Name')
        p.user.refresh_from_db()
        self.assertEqual(p.user.display_name, 'New Name')
        real = User.objects.create_user(username='r2', email='r2@example.com', password='pw12345678')
        with self.assertRaises(ValueError):
            pid.rename_unclaimed(real.player_profile, 'Hacked')


class PlayerSearchTests(TestCase):
    def setUp(self):
        self.org = make_organizer('a')
        self.other_org = make_organizer('b')
        self.claimed = User.objects.create_user(
            username='kumar', email='kumar@example.com', password='pw12345678',
            first_name='Kumar', last_name='Singh', phone_number='9999999999')
        self.mine = pid.create_unclaimed_profile('Kumar Das', self.org)
        self.theirs = pid.create_unclaimed_profile('Kumar Roy', self.other_org)

    def names(self, q, **kw):
        return [r['name'] for r in pid.search_players(q, self.org, **kw)]

    def test_finds_public_and_own_unclaimed_but_not_other_organizers(self):
        names = self.names('kumar')
        self.assertIn('Kumar Singh', names)
        self.assertIn('Kumar Das', names)
        self.assertNotIn('Kumar Roy', names)

    def test_own_unclaimed_ranks_before_ties_and_exact_match_first(self):
        self.assertEqual(self.names('kumar das')[0], 'Kumar Das')

    def test_excludes_suspended_and_given_ids(self):
        self.claimed.is_suspended = True
        self.claimed.save()
        self.assertNotIn('Kumar Singh', self.names('kumar'))
        self.assertNotIn('Kumar Das', self.names('kumar', exclude_ids=[self.mine.pk]))

    def test_short_query_returns_nothing(self):
        self.assertEqual(pid.search_players('k', self.org), [])

    def test_results_never_leak_contact_details(self):
        for row in pid.search_players('kumar', self.org):
            blob = str(row)
            self.assertNotIn('9999999999', blob)
            self.assertNotIn('@', blob)

    def test_result_shape(self):
        row = [r for r in pid.search_players('kumar das', self.org)][0]
        self.assertEqual(set(row), {'id', 'name', 'photo', 'city', 'claimed', 'verified', 'rating', 'chips'})
        self.assertFalse(row['claimed'])
        self.assertEqual(row['chips'], ['New player'])


class CareerStatsTests(TestCase):
    def setUp(self):
        self.org = make_organizer('s')

    def profile(self, name):
        return pid.create_unclaimed_profile(name, self.org)

    # -- basketball ---------------------------------------------------------
    def test_basketball_counts_only_events_attributed_to_the_player(self):
        sport = make_sport('basketball')
        t = make_tournament(self.org, sport)
        hero = self.profile('Hero')
        team_a = Team.objects.create(name='A', sport=sport)
        team_b = Team.objects.create(name='B', sport=sport)
        m_hero = TeamMembership.objects.create(team=team_a, player=hero, is_approved=True)
        m_mate = TeamMembership.objects.create(team=team_a, display_name='Mate', is_approved=True)
        fx, pa, pb = h2h(t, {'team': team_a}, {'team': team_b}, 60, 50)

        def ev(kind, membership, **snap):
            base = {'membership_id': membership.id, 'team_participant_id': pa.id}
            base.update(snap)
            ScoreEvent.objects.create(fixture=fx, participant=pa, event_type=kind,
                                      description=kind, score_snapshot=base)
        for pts in (3, 2, 2, 1):
            ev('score', m_hero, points=pts, **({'is_ft': True} if pts == 1 else {}))
        for _ in range(4):
            ev('assist', m_hero)
        for _ in range(6):
            ev('rebound', m_hero)
        ev('score', m_mate, points=3)            # a teammate's basket must not count
        ev('foul', m_hero)

        s = player_sport_stats(hero)['basketball']['stats']
        self.assertEqual((s['matches'], s['wins']), (1, 1))
        self.assertEqual(s['career_points'], 8)
        self.assertEqual(s['best_game_points'], 8)
        self.assertEqual(s['career_assists'], 4)
        self.assertEqual(s['career_rebounds'], 6)
        self.assertEqual(s['free_throws_made'], 1)
        self.assertEqual(s['career_fouls'], 1)
        self.assertEqual(s['ppg'], 8.0)
        self.assertEqual(s['tracked_games'], 1)

    def test_basketball_double_double(self):
        sport = make_sport('basketball')
        t = make_tournament(self.org, sport)
        hero = self.profile('Dub')
        team_a = Team.objects.create(name='A2', sport=sport)
        team_b = Team.objects.create(name='B2', sport=sport)
        m = TeamMembership.objects.create(team=team_a, player=hero, is_approved=True)
        fx, pa, _pb = h2h(t, {'team': team_a}, {'team': team_b}, 70, 40)
        for _ in range(5):
            ScoreEvent.objects.create(fixture=fx, participant=pa, event_type='score', description='x',
                                      score_snapshot={'membership_id': m.id, 'points': 2})
        for _ in range(10):
            ScoreEvent.objects.create(fixture=fx, participant=pa, event_type='rebound', description='x',
                                      score_snapshot={'membership_id': m.id})
        s = player_sport_stats(hero)['basketball']['stats']
        self.assertEqual(s['double_doubles'], 1)      # 10 pts + 10 reb
        self.assertEqual(s['clean_games'], 1)

    # -- racket sports ------------------------------------------------------
    def test_racket_sets_straight_wins_and_comebacks(self):
        sport = make_sport('badminton')
        t = make_tournament(self.org, sport)
        me, rival = self.profile('Me'), self.profile('Rival')
        h2h(t, {'player': me}, {'player': rival}, 2, 0, round_no=1,
            set_scores=[{'a': 21, 'b': 10}, {'a': 21, 'b': 0}])            # straight sets + a bagel
        h2h(t, {'player': me}, {'player': rival}, 2, 1, round_no=2,
            set_scores=[{'a': 15, 'b': 21}, {'a': 21, 'b': 18}, {'a': 21, 'b': 19}])   # comeback, 3 sets
        h2h(t, {'player': rival}, {'player': me}, 2, 0, round_no=3,
            set_scores=[{'a': 21, 'b': 5}, {'a': 21, 'b': 6}])             # a loss (me on side b)
        s = player_sport_stats(me)['badminton']['stats']
        self.assertEqual((s['matches'], s['wins'], s['losses']), (3, 2, 1))
        self.assertEqual(s['win_pct'], 67)
        self.assertEqual(s['straight_set_wins'], 1)
        self.assertEqual(s['comeback_wins'], 1)
        self.assertEqual(s['three_set_wins'], 1)
        self.assertEqual(s['bagels'], 1)
        self.assertEqual(s['sets_won'], 4)
        self.assertEqual(s['sets_lost'], 3)
        self.assertEqual(s['points_won'], 21 + 21 + 15 + 21 + 21 + 5 + 6)
        self.assertEqual(s['best_streak'], 2)

    def test_pickleball_uses_the_racket_stats(self):
        sport = make_sport('pickleball')
        t = make_tournament(self.org, sport)
        a, b = self.profile('PA'), self.profile('PB')
        h2h(t, {'player': a}, {'player': b}, 2, 0, set_scores=[{'a': 11, 'b': 3}, {'a': 11, 'b': 4}])
        self.assertEqual(player_sport_stats(a)['pickleball']['stats']['straight_set_wins'], 1)

    # -- chess --------------------------------------------------------------
    def test_chess_record_score_upset_and_perfect_event(self):
        sport = make_sport('chess', fmt=C.FORMAT_ROUND_ROBIN)
        t = make_tournament(self.org, sport, C.FORMAT_ROUND_ROBIN)
        me, strong, weak = self.profile('Me'), self.profile('Strong'), self.profile('Weak')
        h2h(t, {'player': me, 'stats': {'rating': 1500}}, {'player': strong, 'stats': {'rating': 1800}},
            1, 0, round_no=1)                                            # upset (+300)
        h2h(t, {'player': weak, 'stats': {'rating': 1200}}, {'player': me, 'stats': {'rating': 1500}},
            0, 1, round_no=2)
        h2h(t, {'player': me, 'stats': {'rating': 1510}}, {'player': weak, 'stats': {'rating': 1200}},
            1, 0, round_no=3)
        s = player_sport_stats(me)['chess']['stats']
        self.assertEqual((s['matches'], s['wins'], s['draws'], s['losses']), (3, 3, 0, 0))
        self.assertEqual(s['upsets'], 1)
        self.assertEqual(s['perfect_events'], 1)
        self.assertEqual(s['peak_rating'], 1510)
        self.assertEqual(s['score_pct'], 100)

    def test_chess_draws_are_half_points_and_byes_do_not_count_as_games(self):
        sport = make_sport('chess', fmt=C.FORMAT_ROUND_ROBIN)
        t = make_tournament(self.org, sport, C.FORMAT_ROUND_ROBIN)
        me, other = self.profile('Me2'), self.profile('Other2')
        h2h(t, {'player': me}, {'player': other}, Decimal('0.5'), Decimal('0.5'), round_no=1)
        bye = Fixture.objects.create(tournament=t, round_no=2, sequence=0, round_name='R2',
                                     status='COMPLETED', summary='Bye')
        FixtureParticipant.objects.create(fixture=bye, slot=0, player=me, score=1, is_winner=True)
        s = player_sport_stats(me)['chess']['stats']
        self.assertEqual((s['matches'], s['draws'], s['byes']), (1, 1, 1))
        self.assertEqual(s['points'], 0.5)
        self.assertEqual(s['score_pct'], 50)

    # -- wrestling ----------------------------------------------------------
    def test_wrestling_flawless_run(self):
        sport = make_sport('wrestling')
        t = make_tournament(self.org, sport)
        me, a, b = self.profile('Grappler'), self.profile('Opp A'), self.profile('Opp B')
        h2h(t, {'player': me}, {'player': a}, 6, 2, round_no=1)
        h2h(t, {'player': me}, {'player': b}, 4, 1, round_no=2, round_name='Final')
        s = player_sport_stats(me)['wrestling']['stats']
        self.assertEqual((s['matches'], s['wins']), (2, 2))
        self.assertEqual(s['flawless_runs'], 1)
        self.assertEqual(s['titles'], 1)                # won the final of a COMPLETED event

    # -- timed sports -------------------------------------------------------
    def timed(self, slug, entries, distance=None, fmt=C.FORMAT_TIME_TRIAL):
        sport = make_sport(slug, fmt=fmt)
        t = make_tournament(self.org, sport, fmt)
        cat = EventCategory.objects.create(tournament=t, name='Cat', distance_km=distance) if distance else None
        fx = Fixture.objects.create(tournament=t, round_no=1, sequence=0, round_name='Race',
                                    status='COMPLETED', event_category=cat)
        for slot, (profile, ms, state) in enumerate(entries):
            FixtureParticipant.objects.create(fixture=fx, slot=slot, player=profile,
                                              time_ms=ms, result_state=state)
        return t

    def test_racing_wins_podiums_and_dnfs(self):
        me, b, c, d = (self.profile(n) for n in ('Racer', 'B', 'C', 'D'))
        self.timed('racing', [(me, 90_000, 'OK'), (b, 95_000, 'OK'), (c, 99_000, 'OK'), (d, None, 'DNF')])
        self.timed('racing', [(b, 80_000, 'OK'), (me, 85_000, 'OK')])
        self.timed('racing', [(me, None, 'DNF'), (b, 70_000, 'OK')])
        s = player_sport_stats(me)['racing']['stats']
        self.assertEqual((s['matches'], s['finishes'], s['dnfs']), (3, 2, 1))
        self.assertEqual((s['wins'], s['podiums']), (1, 2))
        self.assertEqual(s['best_time_ms'], 85_000)
        self.assertEqual(s['best_time'], '1:25.0')

    def test_marathon_distance_personal_bests(self):
        me, other = self.profile('Runner'), self.profile('Pacer')
        self.timed('marathon', [(me, 3_300_000, 'OK'), (other, 3_000_000, 'OK')], distance=10,
                   fmt=C.FORMAT_SINGLE_EVENT)
        self.timed('marathon', [(me, 3_100_000, 'OK'), (other, 3_200_000, 'OK')], distance=10,
                   fmt=C.FORMAT_SINGLE_EVENT)
        self.timed('marathon', [(me, 12_000_000, 'OK')], distance=42.195, fmt=C.FORMAT_SINGLE_EVENT)
        s = player_sport_stats(me)['marathon']['stats']
        self.assertEqual(s['pb_10k_ms'], 3_100_000)
        self.assertEqual(s['finished_10k'], 1)
        self.assertEqual(s['finished_full'], 1)
        self.assertEqual(s['finished_5k'], 0)
        self.assertEqual(s['pb_10k'], '51:40.0')
        self.assertEqual(s['events'], 3)
        # 2nd of two and 1st of two are podiums; finishing alone is neither a win nor a podium.
        self.assertEqual((s['wins'], s['podiums']), (1, 2))
        self.assertTrue(s['best_pace'])

    # -- esports ------------------------------------------------------------
    def test_esports_lobbies_kills_and_top3(self):
        sport = make_sport('mobile-esports', fmt=C.FORMAT_ROUND_ROBIN)
        t = make_tournament(self.org, sport, C.FORMAT_ROUND_ROBIN)
        me = self.profile('Fragger')
        squad = Team.objects.create(name='Squad', sport=sport)
        rival = Team.objects.create(name='Rival', sport=sport)
        TeamMembership.objects.create(team=squad, player=me, is_approved=True)
        for place, kills in ((1, 9), (4, 3)):
            fx = Fixture.objects.create(tournament=t, round_no=place, sequence=0, round_name=f'L{place}',
                                        status='COMPLETED')
            FixtureParticipant.objects.create(fixture=fx, slot=0, team=squad, rank=place,
                                              stats={'kills': kills, 'placement': place})
            FixtureParticipant.objects.create(fixture=fx, slot=1, team=rival, rank=9 - place)
        s = player_sport_stats(me)['mobile-esports']['stats']
        self.assertEqual((s['matches'], s['wins'], s['top3']), (2, 1, 1))
        self.assertEqual((s['squad_kills'], s['best_kills'], s['avg_kills']), (12, 9, 6.0))

    # -- titles, chips, flat stats -------------------------------------------
    def test_round_robin_title_comes_from_standings(self):
        sport = make_sport('chess', fmt=C.FORMAT_ROUND_ROBIN)
        t = make_tournament(self.org, sport, C.FORMAT_ROUND_ROBIN)
        champ, runner = self.profile('Champ'), self.profile('Runner Up')
        h2h(t, {'player': champ}, {'player': runner}, 1, 0)
        Standing.objects.create(tournament=t, player=champ, position=1, points=1)
        Standing.objects.create(tournament=t, player=runner, position=2, points=0)
        self.assertEqual(player_sport_stats(champ)['chess']['stats']['titles'], 1)
        r = player_sport_stats(runner)['chess']['stats']
        self.assertEqual((r['titles'], r['finals']), (0, 1))

    def test_unfinished_tournaments_award_no_title(self):
        sport = make_sport('wrestling')
        t = make_tournament(self.org, sport, status='ONGOING')
        a, b = self.profile('WA'), self.profile('WB')
        h2h(t, {'player': a}, {'player': b}, 5, 1, round_name='Final')
        self.assertEqual(player_sport_stats(a)['wrestling']['stats']['titles'], 0)

    def test_draft_and_removed_fixtures_are_ignored(self):
        sport = make_sport('wrestling')
        t = make_tournament(self.org, sport)
        a, b = self.profile('RA'), self.profile('RB')
        fx, _pa, _pb = h2h(t, {'player': a}, {'player': b}, 5, 1)
        fx.is_removed = True
        fx.save()
        self.assertEqual(player_sport_stats(a), {})

    def test_chips_and_flat_stats(self):
        sport = make_sport('chess', fmt=C.FORMAT_ROUND_ROBIN)
        t = make_tournament(self.org, sport, C.FORMAT_ROUND_ROBIN)
        a, b = self.profile('CA'), self.profile('CB')
        a.rating = 1500
        a.save()
        h2h(t, {'player': a, 'stats': {'rating': 1500}}, {'player': b}, 1, 0)
        chips = stat_chips(a, 'chess')
        self.assertIn('♟ 1500 rating', chips)
        self.assertIn('1W-0D-0L', chips)
        flat = flat_stats(a)
        self.assertEqual(flat['chess.wins'], 1)
        self.assertEqual(flat['sports_played'], 1)
        self.assertEqual(stat_chips(self.profile('Nobody')), ['New player'])


class AchievementEngineTests(TestCase):
    def setUp(self):
        from content.achievement_catalog import sync_catalog
        from content.models import Achievement
        self.Achievement = Achievement
        self.org = make_organizer('ach')
        self.chess = make_sport('chess', fmt=C.FORMAT_ROUND_ROBIN)
        sync_catalog(Achievement, Sport)

    def test_sync_is_idempotent_and_links_sports(self):
        from content.achievement_catalog import iter_catalog, sync_catalog
        created, updated = sync_catalog(self.Achievement, Sport)
        self.assertEqual((created, updated), (0, 0))
        self.assertEqual(self.Achievement.objects.filter(name__in=[r[2] for r in iter_catalog()]).count(),
                         len(list(iter_catalog())))
        first = self.Achievement.objects.get(name='First Checkmate')
        self.assertEqual(first.sport, self.chess)
        self.assertEqual(first.tier, 'bronze')

    def test_sync_links_a_sport_seeded_after_the_achievements(self):
        from content.achievement_catalog import sync_catalog
        ach = self.Achievement.objects.get(name='Race Winner')
        self.assertIsNone(ach.sport)                     # 'racing' did not exist at first sync
        racing = make_sport('racing', fmt=C.FORMAT_TIME_TRIAL)
        sync_catalog(self.Achievement, Sport)
        ach.refresh_from_db()
        self.assertEqual(ach.sport, racing)

    def test_every_catalog_criterion_names_a_real_stat(self):
        from content.achievement_catalog import iter_catalog
        from tournaments.player_stats import _compute_sport
        profile = pid.create_unclaimed_profile('Probe', self.org)
        cross = {'sports_played', 'total_titles'}
        for slug, _o, name, _i, _d, criteria, _t in iter_catalog():
            for key in criteria:
                if key in cross:
                    continue
                prefix, _, stat = key.partition('.')
                self.assertEqual(prefix, slug, f'{name}: key {key} is not scoped to {slug}')
                self.assertIn(stat, _compute_sport(profile, slug, []), f'{name}: unknown stat {key}')

    def test_award_is_exact_and_not_repeated(self):
        from content.achievements import award_achievements
        from content.models import UserAchievement
        a, b = pid.create_unclaimed_profile('Winner', self.org), pid.create_unclaimed_profile('Loser', self.org)
        t = make_tournament(self.org, self.chess, C.FORMAT_ROUND_ROBIN)
        h2h(t, {'player': a}, {'player': b}, 1, 0)
        got = {x.name for x in award_achievements(a)}
        self.assertIn('First Checkmate', got)
        self.assertNotIn('Club Player', got)             # 1 win is not 10
        self.assertEqual(award_achievements(a), [])      # idempotent
        self.assertEqual(UserAchievement.objects.filter(user=a.user, achievement__name='First Checkmate').count(), 1)
        self.assertNotIn('First Checkmate', {x.name for x in award_achievements(b)})

    def test_progress_shows_partial_and_complete(self):
        from content.achievements import achievement_progress, award_achievements
        a, b = pid.create_unclaimed_profile('Prog', self.org), pid.create_unclaimed_profile('Other', self.org)
        t = make_tournament(self.org, self.chess, C.FORMAT_ROUND_ROBIN)
        h2h(t, {'player': a}, {'player': b}, 1, 0, round_no=1)
        award_achievements(a)
        data = achievement_progress(a)
        rows = {i['achievement'].name: i for sport, items in data['by_sport'] for i in items
                if sport == self.chess}
        self.assertTrue(rows['First Checkmate']['earned'])
        self.assertEqual(rows['First Checkmate']['percent'], 100)
        club = rows['Club Player']
        self.assertFalse(club['earned'])
        self.assertEqual((club['current'], club['target'], club['percent']), (1, 10, 10))
        # Earned badges sort ahead of unearned ones.
        names = [i['achievement'].name for sport, items in data['by_sport'] if sport == self.chess
                 for i in items]
        self.assertLess(names.index('First Checkmate'), names.index('Club Player'))

    def test_original_platform_badges_still_use_standings(self):
        from content.achievements import player_stat_vocabulary
        a = pid.create_unclaimed_profile('Old', self.org)
        t = make_tournament(self.org, self.chess, C.FORMAT_ROUND_ROBIN)
        Standing.objects.create(tournament=t, player=a, won=4, position=1)
        v = player_stat_vocabulary(a)
        self.assertEqual((v['wins'], v['tournaments']), (4, 1))


class AchievementGroupingTests(TestCase):
    def test_badges_group_by_criteria_even_when_the_sport_fk_is_unlinked(self):
        from content.achievement_catalog import sync_catalog
        from content.achievements import achievement_progress
        from content.models import Achievement
        org = make_organizer('grp')
        sync_catalog(Achievement, Sport)                  # no sports exist yet: every FK is null
        self.assertIsNone(Achievement.objects.get(name='Race Winner').sport)
        racing = make_sport('racing', fmt=C.FORMAT_TIME_TRIAL)
        data = achievement_progress(pid.create_unclaimed_profile('Grouper', org))
        grouped = {sport.slug: [i['achievement'].name for i in items] for sport, items in data['by_sport']}
        self.assertIn('Race Winner', grouped['racing'])
        self.assertNotIn('Race Winner', [i['achievement'].name for i in data['overall']])
        overall = {i['achievement'].name for i in data['overall']}
        self.assertTrue({'Multi-Sport Athlete', 'Trophy Cabinet', 'First Win'} <= overall)
        self.assertFalse(overall & {'Race Winner', 'First Checkmate', 'First Bucket'})

    def test_seed_sports_links_the_catalog(self):
        from django.core.management import call_command
        from content.models import Achievement
        call_command('seed_sports', stdout=__import__('io').StringIO())
        self.assertEqual(Achievement.objects.get(name='Race Winner').sport.slug, 'racing')
        self.assertEqual(Achievement.objects.get(name='First Checkmate').sport.slug, 'chess')
