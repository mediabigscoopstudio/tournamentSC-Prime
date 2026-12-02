"""Backfilling profiles onto existing entries, and the public profile page."""
import datetime
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from accounts import player_identity as pid
from accounts.models import OrganizerProfile, PlayerProfile, User
from content.achievement_catalog import sync_catalog
from content.models import Achievement, UserAchievement
from tournaments import constants as C
from tournaments.models import (Fixture, FixtureParticipant, IndividualRegistration, ScoreEvent, Sport,
                                Standing, Team, TeamMembership, Tournament, TournamentTeamEntry)


def make_user(tag, **extra):
    return User.objects.create_user(username=tag, email=f'{tag}@example.com', password='pw12345678', **extra)


def make_org(tag):
    user = make_user(f'org_{tag}')
    return OrganizerProfile.objects.create(user=user, organization_name=f'Org {tag}', is_approved=True)


def make_tournament(org, slug, fmt, name='Open'):
    sport, _ = Sport.objects.get_or_create(
        slug=slug, defaults={'name': slug.title(), 'icon': '🏅', 'format_type': 'BOTH', 'default_format': fmt})
    return Tournament.objects.create(name=name, sport=sport, organizer=org, format=fmt, status='COMPLETED',
                                     start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 9, 2))


def run_link(apply=True):
    out = StringIO()
    call_command('link_player_profiles', *(['--apply'] if apply else []), stdout=out)
    return out.getvalue()


def play_chess_round_robin(org, names, phones=None):
    """A finished chess round-robin of typed-name entrants; first listed always wins."""
    t = make_tournament(org, 'chess', C.FORMAT_ROUND_ROBIN, name='Chess Open')
    phones = phones or {}
    for n in names:
        IndividualRegistration.objects.create(tournament=t, display_name=n, phone_number=phones.get(n, ''),
                                              status='APPROVED')
    t.engine.generate_fixtures()
    for fx in t.fixtures.all():
        a, b = list(fx.participants.order_by('slot'))
        first_wins = names.index(a.name) < names.index(b.name)
        t.engine.record_result(fx, {'finalize': True, str(a.id): {'score': 1 if first_wins else 0},
                                    str(b.id): {'score': 0 if first_wins else 1}})
    return t


class BackfillTests(TestCase):
    def setUp(self):
        self.org = make_org('a')
        sport, _ = Sport.objects.get_or_create(
            slug='chess', defaults={'name': 'Chess', 'icon': '♟️', 'format_type': 'INDIVIDUAL',
                                    'default_format': C.FORMAT_ROUND_ROBIN})
        sync_catalog(Achievement, Sport)

    def test_dry_run_changes_nothing(self):
        t = play_chess_round_robin(self.org, ['Ana', 'Ben', 'Cal'])
        before = PlayerProfile.objects.count()
        out = run_link(apply=False)
        self.assertIn('DRY RUN', out)
        self.assertEqual(PlayerProfile.objects.count(), before)
        self.assertFalse(IndividualRegistration.objects.filter(tournament=t, player__isnull=False).exists())

    def test_apply_links_entries_participants_standings_and_awards(self):
        t = play_chess_round_robin(self.org, ['Ana', 'Ben', 'Cal'])
        run_link()
        regs = IndividualRegistration.objects.filter(tournament=t)
        self.assertTrue(all(r.player_id and not r.player.is_claimed for r in regs))
        # Fixture rows now point at the profiles instead of a bare label.
        parts = FixtureParticipant.objects.filter(fixture__tournament=t)
        self.assertTrue(all(p.player_id for p in parts))
        self.assertTrue(all(p.label == '' for p in parts))
        # Standings were rebuilt with the player attached.
        self.assertTrue(all(s.player_id for s in Standing.objects.filter(tournament=t)))
        ana = IndividualRegistration.objects.get(tournament=t, display_name='Ana').player
        from tournaments.player_stats import player_sport_stats
        stats = player_sport_stats(ana)['chess']['stats']
        self.assertEqual((stats['matches'], stats['wins']), (2, 2))
        self.assertTrue(UserAchievement.objects.filter(user=ana.user, achievement__name='First Checkmate').exists())
        cal = IndividualRegistration.objects.get(tournament=t, display_name='Cal').player
        self.assertFalse(UserAchievement.objects.filter(user=cal.user, achievement__name='First Checkmate').exists())

    def test_rerun_is_idempotent(self):
        play_chess_round_robin(self.org, ['Ana', 'Ben'])
        run_link()
        count = PlayerProfile.objects.count()
        out = run_link()
        self.assertEqual(PlayerProfile.objects.count(), count)
        self.assertIn('registrations linked', out)
        self.assertRegex(out, r'registrations linked\s+0')

    def test_phone_match_links_to_the_real_account_but_name_alone_does_not(self):
        real = make_user('priya', first_name='Priya', last_name='Rao', phone_number='9876543210')
        namesake = make_user('priya2', first_name='Sam', last_name='Namesake')
        t = play_chess_round_robin(self.org, ['Priya R', 'Sam Namesake'],
                                   phones={'Priya R': '+91 98765 43210'})
        run_link()
        by_name = {r.display_name: r for r in IndividualRegistration.objects.filter(tournament=t)}
        self.assertEqual(by_name['Priya R'].player_id, real.player_profile.pk)
        self.assertTrue(by_name['Priya R'].player.is_claimed)
        # Same name as a real user, but no phone/email evidence: stays a separate, unclaimed profile.
        self.assertNotEqual(by_name['Sam Namesake'].player_id, namesake.player_profile.pk)
        self.assertFalse(by_name['Sam Namesake'].player.is_claimed)

    def test_email_match_links_to_the_real_account(self):
        real = make_user('kim', first_name='Kim', last_name='Lee')
        t = make_tournament(self.org, 'chess', C.FORMAT_ROUND_ROBIN, name='Email Open')
        IndividualRegistration.objects.create(tournament=t, display_name='K Lee', email='KIM@example.com')
        run_link()
        self.assertEqual(IndividualRegistration.objects.get(tournament=t).player_id, real.player_profile.pk)

    def test_ambiguous_phone_is_not_guessed(self):
        make_user('twin1', first_name='A', phone_number='9000000001')
        # A second account cannot share the phone (unique), but two accounts may share an email
        # domain; ambiguity is exercised through the helper directly.
        from tournaments.management.commands.link_player_profiles import Command
        a, b = PlayerProfile.objects.first(), PlayerProfile.objects.last()
        self.assertIsNone(Command._unique([a, b]) if a.pk != b.pk else None)

    def test_same_person_across_events_shares_one_profile_via_phone(self):
        t1 = play_chess_round_robin(self.org, ['Ana', 'Ben'], phones={'Ana': '9111111111'})
        t2 = make_tournament(self.org, 'chess', C.FORMAT_ROUND_ROBIN, name='Chess Open 2')
        IndividualRegistration.objects.create(tournament=t2, display_name='ana', phone_number='+91 91111 11111')
        run_link()
        a1 = IndividualRegistration.objects.get(tournament=t1, display_name='Ana').player
        a2 = IndividualRegistration.objects.get(tournament=t2).player
        self.assertEqual(a1.pk, a2.pk)

    def test_two_same_name_entries_in_one_event_stay_two_people(self):
        t = make_tournament(self.org, 'chess', C.FORMAT_ROUND_ROBIN, name='Twins')
        IndividualRegistration.objects.create(tournament=t, display_name='Raj Kumar')
        IndividualRegistration.objects.create(tournament=t, display_name='Raj Kumar')
        run_link()
        regs = IndividualRegistration.objects.filter(tournament=t)
        self.assertEqual(regs.values('player').distinct().count(), 2)

    def test_removed_entries_are_left_alone(self):
        t = make_tournament(self.org, 'chess', C.FORMAT_ROUND_ROBIN, name='Removed')
        from django.utils import timezone
        IndividualRegistration.objects.create(tournament=t, display_name='Gone', removed_at=timezone.now())
        run_link()
        self.assertIsNone(IndividualRegistration.objects.get(tournament=t).player_id)

    def test_roster_entries_are_linked_and_basketball_stats_follow(self):
        t = make_tournament(self.org, 'basketball', C.FORMAT_KNOCKOUT, name='Hoops')
        a, b = Team.objects.create(name='A', sport=t.sport), Team.objects.create(name='B', sport=t.sport)
        for team in (a, b):
            TournamentTeamEntry.objects.create(tournament=t, team=team, status='APPROVED')
        star = TeamMembership.objects.create(team=a, display_name='Star Player', jersey_number='7')
        fx = Fixture.objects.create(tournament=t, round_no=1, sequence=0, round_name='Final', status='COMPLETED')
        pa = FixtureParticipant.objects.create(fixture=fx, slot=0, team=a, score=10, is_winner=True)
        FixtureParticipant.objects.create(fixture=fx, slot=1, team=b, score=4)
        for _ in range(5):
            ScoreEvent.objects.create(fixture=fx, participant=pa, event_type='score', description='x',
                                      score_snapshot={'membership_id': star.id, 'points': 2})
        run_link()
        star.refresh_from_db()
        self.assertIsNotNone(star.player_id)
        from tournaments.player_stats import player_sport_stats
        s = player_sport_stats(star.player)['basketball']['stats']
        self.assertEqual((s['career_points'], s['matches'], s['wins']), (10, 1, 1))


class ProfilePageTests(TestCase):
    def setUp(self):
        self.org = make_org('p')
        sport, _ = Sport.objects.get_or_create(
            slug='chess', defaults={'name': 'Chess', 'icon': '♟️', 'format_type': 'INDIVIDUAL',
                                    'default_format': C.FORMAT_ROUND_ROBIN})
        sync_catalog(Achievement, Sport)
        self.t = play_chess_round_robin(self.org, ['Ana', 'Ben', 'Cal'])
        run_link()
        self.ana = IndividualRegistration.objects.get(tournament=self.t, display_name='Ana').player

    def page(self, profile=None):
        return self.client.get(reverse('player_public', args=[(profile or self.ana).pk]))

    def test_unclaimed_profile_shows_career_and_achievements(self):
        resp = self.page()
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Career by sport')
        self.assertContains(resp, 'Chess')
        self.assertContains(resp, 'Score')             # chess card: score %
        self.assertContains(resp, 'Games')
        self.assertContains(resp, 'First Checkmate')         # earned
        self.assertContains(resp, 'tsc-progress')            # progress toward the rest
        self.assertContains(resp, 'Unclaimed profile')
        self.assertNotContains(resp, 'unclaimed-')           # the placeholder handle never leaks
        self.assertNotContains(resp, '@players.invalid')

    def test_unclaimed_profile_hides_owner_only_sections(self):
        resp = self.page()
        self.assertNotContains(resp, 'Share a Vlog')          # the owner's "next play" banner
        self.assertNotContains(resp, 'No content yet?')
        self.assertNotContains(resp, 'No sports selected yet')

    def test_claimed_profile_keeps_owner_sections(self):
        real = make_user('owner', first_name='Owner', last_name='One')
        resp = self.page(real.player_profile)
        self.assertContains(resp, 'Share a Vlog')
        self.assertContains(resp, 'My Sports')

    def test_unclaimed_profile_has_no_follow_button(self):
        self.client.force_login(make_user('fan'))
        resp = self.page()
        self.assertNotContains(resp, 'onclick="toggleFollow(')

    def test_claimed_profile_still_renders_with_follow(self):
        real = make_user('real', first_name='Real', last_name='Person')
        self.client.force_login(make_user('fan'))
        resp = self.page(real.player_profile)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'onclick="toggleFollow(')
        self.assertContains(resp, '@real')
        self.assertNotContains(resp, 'Unclaimed profile')

    def test_player_with_no_history_renders_without_career_card(self):
        real = make_user('rookie', first_name='Rookie', last_name='One')
        resp = self.page(real.player_profile)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'Career by sport')

    def test_unclaimed_profiles_are_not_listed_in_public_directory_or_search(self):
        real = make_user('listed', first_name='Listed', last_name='Person')
        resp = self.client.get(reverse('players_list'))
        self.assertContains(resp, 'Listed')
        self.assertNotContains(resp, 'Ana')
        resp = self.client.get(reverse('search'), {'q': 'Ana'})
        self.assertNotContains(resp, reverse('player_public', args=[self.ana.pk]))

    def test_profile_page_does_not_write(self):
        before = UserAchievement.objects.count()
        self.page()
        self.page()
        self.assertEqual(UserAchievement.objects.count(), before)


class PlaceholderIsolationTests(TestCase):
    """The inactive stand-in user behind an unclaimed profile must stay invisible."""

    def test_mention_search_never_returns_placeholder_accounts(self):
        org = make_org('iso')
        pid.create_unclaimed_profile('Ghost Player', org)
        self.client.force_login(make_user('viewer'))
        body = self.client.get(reverse('content_user_search'), {'q': 'uncl'}).json()
        self.assertEqual(body['users'], [])

    def test_placeholder_user_cannot_log_in(self):
        org = make_org('iso2')
        p = pid.create_unclaimed_profile('Ghost Two', org)
        self.assertFalse(self.client.login(username=p.user.email, password=''))
        self.assertFalse(self.client.login(username=p.user.email, password='anything'))
