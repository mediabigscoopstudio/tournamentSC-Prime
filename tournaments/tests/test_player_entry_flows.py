"""Organizer flows that attach player profiles to entries: type-ahead search,
add entrant / add roster player, rename, and the bulk imports."""
import datetime

from django.test import TestCase
from django.urls import reverse

from accounts import player_identity as pid
from accounts.models import Notification, OrganizerProfile, PlayerProfile, User
from tournaments import constants as C
from tournaments.models import (IndividualRegistration, Sport, Team, TeamMembership, Tournament,
                                TournamentTeamEntry)


def make_user(tag, **extra):
    return User.objects.create_user(username=tag, email=f'{tag}@example.com', password='pw12345678', **extra)


def make_org(tag):
    user = make_user(f'org_{tag}')
    return user, OrganizerProfile.objects.create(user=user, organization_name=f'Org {tag}', is_approved=True)


def make_tournament(org, slug, fmt=C.FORMAT_KNOCKOUT, name='Cup'):
    sport, _ = Sport.objects.get_or_create(
        slug=slug, defaults={'name': slug.title(), 'icon': '🏅', 'format_type': 'BOTH', 'default_format': fmt})
    return Tournament.objects.create(name=name, sport=sport, organizer=org, format=fmt, status='PUBLISHED',
                                     start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 9, 2))


class IndividualEntryTests(TestCase):
    def setUp(self):
        self.user, self.org = make_org('a')
        self.t = make_tournament(self.org, 'badminton')
        self.client.force_login(self.user)
        self.add_url = reverse('individual_add', args=[self.t.slug])

    def add(self, **data):
        return self.client.post(self.add_url, data, follow=True)

    def test_typed_name_creates_a_linked_unclaimed_profile(self):
        self.add(display_name='Kumar Das')
        reg = IndividualRegistration.objects.get(tournament=self.t)
        self.assertIsNotNone(reg.player)
        self.assertFalse(reg.player.is_claimed)
        self.assertEqual(reg.player.created_by, self.org)
        self.assertEqual(reg.name, 'Kumar Das')
        self.assertEqual(reg.display_name, 'Kumar Das')

    def test_same_typed_name_twice_in_one_event_is_two_people(self):
        self.add(display_name='Raj Kumar')
        self.add(display_name='Raj Kumar')
        regs = IndividualRegistration.objects.filter(tournament=self.t)
        self.assertEqual(regs.count(), 2)
        self.assertEqual(regs.values('player').distinct().count(), 2)

    def test_same_typed_name_in_a_later_event_reuses_the_career(self):
        self.add(display_name='Raj Kumar')
        second = make_tournament(self.org, 'badminton', name='Cup 2')
        self.client.post(reverse('individual_add', args=[second.slug]), {'display_name': 'raj kumar'})
        a = IndividualRegistration.objects.get(tournament=self.t).player
        b = IndividualRegistration.objects.get(tournament=second).player
        self.assertEqual(a.pk, b.pk)

    def test_picking_a_claimed_player_links_them_and_notifies(self):
        real = make_user('priya', first_name='Priya', last_name='Rao')
        self.add(display_name='Priya Rao', player_id=real.player_profile.pk)
        reg = IndividualRegistration.objects.get(tournament=self.t)
        self.assertEqual(reg.player_id, real.player_profile.pk)
        self.assertTrue(Notification.objects.filter(recipient=real, verb='added').exists())

    def test_unclaimed_entries_send_no_notification(self):
        before = Notification.objects.count()
        self.add(display_name='Nobody Home')
        self.assertEqual(Notification.objects.count(), before)

    def test_cannot_pick_the_same_player_twice(self):
        real = make_user('priya', first_name='Priya', last_name='Rao')
        self.add(display_name='Priya Rao', player_id=real.player_profile.pk)
        resp = self.add(display_name='Priya Rao', player_id=real.player_profile.pk)
        self.assertEqual(IndividualRegistration.objects.filter(tournament=self.t).count(), 1)
        self.assertContains(resp, 'already entered')

    def test_cannot_pick_another_organizers_unclaimed_profile(self):
        _u2, org2 = make_org('b')
        theirs = pid.create_unclaimed_profile('Secret Player', org2)
        resp = self.add(display_name='Secret Player', player_id=theirs.pk)
        self.assertFalse(IndividualRegistration.objects.filter(tournament=self.t).exists())
        self.assertContains(resp, 'not available')

    def test_garbage_player_id_is_rejected_not_ignored(self):
        resp = self.add(display_name='Someone', player_id='abc')
        self.assertFalse(IndividualRegistration.objects.filter(tournament=self.t).exists())
        self.assertContains(resp, 'not available')

    def test_missing_name_still_errors(self):
        resp = self.add(display_name='')
        self.assertFalse(IndividualRegistration.objects.filter(tournament=self.t).exists())
        self.assertContains(resp, 'display name is required')

    def test_rename_unclaimed_entry_renames_the_person_everywhere(self):
        self.add(display_name='Old Name')
        reg = IndividualRegistration.objects.get(tournament=self.t)
        self.client.post(reverse('registration_rename', args=[self.t.slug, reg.id]), {'new_name': 'New Name'})
        reg.refresh_from_db()
        reg.player.user.refresh_from_db()
        self.assertEqual(reg.player.user.display_name, 'New Name')
        self.assertEqual(reg.display_name, 'New Name')

    def test_rename_of_a_claimed_account_is_refused(self):
        real = make_user('priya', first_name='Priya', last_name='Rao')
        self.add(display_name='Priya Rao', player_id=real.player_profile.pk)
        reg = IndividualRegistration.objects.get(tournament=self.t)
        resp = self.client.post(reverse('registration_rename', args=[self.t.slug, reg.id]),
                                {'new_name': 'Hacked'}, follow=True)
        real.refresh_from_db()
        self.assertEqual(real.display_name, 'Priya Rao')
        self.assertContains(resp, 'linked to an account')


class SearchEndpointTests(TestCase):
    def setUp(self):
        self.user, self.org = make_org('a')
        self.t = make_tournament(self.org, 'badminton')
        self.client.force_login(self.user)
        self.url = reverse('player_search', args=[self.t.slug])
        self.real = make_user('kumar', first_name='Kumar', last_name='Singh', phone_number='9998887776')

    def test_returns_matches_with_stat_chips(self):
        data = self.client.get(self.url, {'q': 'kumar'}).json()
        self.assertEqual([r['name'] for r in data['results']], ['Kumar Singh'])
        self.assertEqual(data['results'][0]['chips'], ['New player'])

    def test_no_contact_details_in_response(self):
        body = self.client.get(self.url, {'q': 'kumar'}).content.decode()
        self.assertNotIn('9998887776', body)
        self.assertNotIn('kumar@example.com', body)

    def test_players_already_entered_are_not_suggested(self):
        IndividualRegistration.objects.create(tournament=self.t, player=self.real.player_profile,
                                              display_name='Kumar Singh')
        self.assertEqual(self.client.get(self.url, {'q': 'kumar'}).json()['results'], [])

    def test_other_organizers_cannot_search_through_this_tournament(self):
        other_user, _ = make_org('b')
        self.client.force_login(other_user)
        self.assertEqual(self.client.get(self.url, {'q': 'kumar'}).status_code, 403)

    def test_anonymous_is_redirected(self):
        self.client.logout()
        self.assertNotEqual(self.client.get(self.url, {'q': 'kumar'}).status_code, 200)


class RosterTests(TestCase):
    def setUp(self):
        self.user, self.org = make_org('a')
        self.t = make_tournament(self.org, 'basketball')
        self.team = Team.objects.create(name='Hawks', sport=self.t.sport)
        TournamentTeamEntry.objects.create(tournament=self.t, team=self.team, status='APPROVED')
        self.client.force_login(self.user)
        self.url = reverse('team_member_add', args=[self.t.slug, self.team.id])

    def test_typed_roster_player_gets_an_unclaimed_profile_and_jersey(self):
        self.client.post(self.url, {'display_name': 'Amit Nayak', 'jersey_number': '7'})
        m = TeamMembership.objects.get(team=self.team)
        self.assertEqual((m.jersey_number, m.name), ('7', 'Amit Nayak'))
        self.assertFalse(m.player.is_claimed)

    def test_picked_claimed_player_joins_the_roster(self):
        real = make_user('rohan', first_name='Rohan', last_name='Das')
        self.client.post(self.url, {'display_name': 'Rohan Das', 'player_id': real.player_profile.pk,
                                    'jersey_number': '9'})
        m = TeamMembership.objects.get(team=self.team)
        self.assertEqual(m.player_id, real.player_profile.pk)
        self.assertTrue(Notification.objects.filter(recipient=real).exists())

    def test_player_already_on_roster_cannot_be_added_again(self):
        real = make_user('rohan', first_name='Rohan', last_name='Das')
        for _ in range(2):
            self.client.post(self.url, {'display_name': 'Rohan Das', 'player_id': real.player_profile.pk})
        self.assertEqual(TeamMembership.objects.filter(team=self.team).count(), 1)

    def test_rename_unclaimed_roster_player(self):
        self.client.post(self.url, {'display_name': 'Typo Name'})
        m = TeamMembership.objects.get(team=self.team)
        self.client.post(reverse('team_member_rename', args=[self.t.slug, self.team.id, m.id]),
                         {'new_name': 'Fixed Name'})
        m.refresh_from_db()
        self.assertEqual(m.name, 'Fixed Name')
        self.assertEqual(m.player.user.display_name, 'Fixed Name')

    def test_roster_import_links_profiles_and_keeps_same_named_players_apart(self):
        csv_body = 'Player Name,Jersey Number\nAmit Nayak,7\nRohan Das,8\n'
        from django.core.files.uploadedfile import SimpleUploadedFile
        upload = SimpleUploadedFile('roster.csv', csv_body.encode(), content_type='text/csv')
        self.client.post(reverse('team_members_bulk_import', args=[self.t.slug, self.team.id]),
                         {'roster_file': upload})
        members = TeamMembership.objects.filter(team=self.team)
        self.assertEqual(members.count(), 2)
        self.assertTrue(all(m.player_id and not m.player.is_claimed for m in members))
        # Re-importing the same file adds nobody (names already on the roster).
        upload2 = SimpleUploadedFile('roster.csv', csv_body.encode(), content_type='text/csv')
        self.client.post(reverse('team_members_bulk_import', args=[self.t.slug, self.team.id]),
                         {'roster_file': upload2})
        self.assertEqual(TeamMembership.objects.filter(team=self.team).count(), 2)

    def test_participants_import_two_different_people_with_one_name(self):
        text = ('Team Name,Participant Name,Jersey Number,Phone Number\n'
                'Hawks,Raj Kumar,4,\nEagles,Raj Kumar,5,\n')
        self.client.post(reverse('participants_bulk_import', args=[self.t.slug]), {'participants_text': text})
        members = TeamMembership.objects.filter(team__entries__tournament=self.t, display_name='Raj Kumar')
        self.assertEqual(members.count(), 2)
        self.assertEqual(members.values('player').distinct().count(), 2)


class IndividualImportTests(TestCase):
    def setUp(self):
        self.user, self.org = make_org('a')
        self.t = make_tournament(self.org, 'badminton')
        self.client.force_login(self.user)
        self.url = reverse('individual_bulk_import', args=[self.t.slug])

    def test_import_links_profiles_and_rerun_does_not_duplicate(self):
        text = 'Participant Name,Phone Number\nAsha Rao,9876500001\nBen Joseph,\n'
        self.client.post(self.url, {'participants_text': text})
        regs = IndividualRegistration.objects.filter(tournament=self.t)
        self.assertEqual(regs.count(), 2)
        self.assertTrue(all(r.player_id and not r.player.is_claimed for r in regs))
        self.client.post(self.url, {'participants_text': text})
        self.assertEqual(IndividualRegistration.objects.filter(tournament=self.t).count(), 2)

    def test_two_rows_same_name_are_kept_as_two_entrants_only_when_distinct(self):
        # The importer de-duplicates by name within a tournament — a repeated name is skipped.
        text = 'Participant Name\nSam\nSam\n'
        self.client.post(self.url, {'participants_text': text})
        self.assertEqual(IndividualRegistration.objects.filter(tournament=self.t).count(), 1)


class ParticipantsPageTests(TestCase):
    def test_page_renders_with_typeahead_wiring_and_profile_links(self):
        user, org = make_org('a')
        t = make_tournament(org, 'badminton')
        self.client.force_login(user)
        self.client.post(reverse('individual_add', args=[t.slug]), {'display_name': 'Linked Person'})
        resp = self.client.get(reverse('participants_manage', args=[t.slug]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'js/player-typeahead.js')
        self.assertContains(resp, reverse('player_search', args=[t.slug]))
        reg = IndividualRegistration.objects.get(tournament=t)
        self.assertContains(resp, reg.player.get_absolute_url())
        # An unclaimed entry can still be renamed (no lock icon).
        self.assertContains(resp, 'name-edit-btn')

    def test_team_roster_input_is_a_typeahead_target(self):
        user, org = make_org('a')
        t = make_tournament(org, 'basketball')
        team = Team.objects.create(name='Hawks', sport=t.sport)
        TournamentTeamEntry.objects.create(tournament=t, team=team, status='APPROVED')
        self.client.force_login(user)
        resp = self.client.get(reverse('participants_manage', args=[t.slug]))
        self.assertContains(resp, 'data-player-typeahead')
