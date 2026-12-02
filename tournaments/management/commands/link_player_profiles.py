"""Give every existing typed-name entry a player profile, so past tournaments
count toward careers.

Before player profiles, an entry typed in by an organizer was only a name on a
row. This links those rows:

1. If the entry's phone or email matches exactly one real, active account, it is
   linked to that account.
2. Otherwise it gets an *unclaimed* profile, shared between entries that are
   plausibly the same person — same organizer, same name (ignoring case and
   spacing) and the same phone number.

It never merges two entries from the *same* tournament (two "Raj Kumar"s in one
event are two people), and never matches on name alone against a real account.

After linking it fixes up what hangs off the entries: fixture participants and
standings (so results appear on the profile) and awards any achievements now earned.

    python manage.py link_player_profiles            # dry run: report only
    python manage.py link_player_profiles --apply    # write the changes
"""
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from accounts import player_identity as pid
from accounts.models import PlayerProfile, User
from tournaments.models import FixtureParticipant, IndividualRegistration, TeamMembership


class Command(BaseCommand):
    help = 'Link typed-name entries to player profiles (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes.')

    # -- matching against real accounts ------------------------------------
    def _account_indexes(self):
        by_phone, by_email = defaultdict(list), defaultdict(list)
        users = User.objects.filter(is_active=True, is_suspended=False,
                                    player_profile__is_claimed=True).select_related('player_profile')
        for u in users:
            if u.phone_number:
                phone = pid.normalize_phone(u.phone_number)
                if len(phone) >= 7:
                    by_phone[phone].append(u.player_profile)
            if u.email:
                by_email[u.email.strip().casefold()].append(u.player_profile)
        return by_phone, by_email

    @staticmethod
    def _unique(candidates):
        pks = {p.pk for p in candidates}
        return candidates[0] if len(pks) == 1 else None      # ambiguous -> do not guess

    def _account_for(self, phone, email, by_phone, by_email):
        found = None
        norm = pid.normalize_phone(phone)
        if norm and len(norm) >= 7 and norm in by_phone:
            found = self._unique(by_phone[norm])
        if found is None and email and email.strip().casefold() in by_email:
            found = self._unique(by_email[email.strip().casefold()])
        return found

    # -- main ----------------------------------------------------------------
    def handle(self, *args, **options):
        apply_changes = options['apply']
        stats = defaultdict(int)
        touched_tournaments = {}
        new_profiles = []
        linked_profiles = {}

        with transaction.atomic():
            by_phone, by_email = self._account_indexes()
            groups = defaultdict(list)          # (org, name, phone) -> [profile, ...]
            in_tournament = defaultdict(set)    # tournament_id -> profile ids already entered
            on_team = defaultdict(set)          # team_id -> profile ids already on the roster

            for reg in IndividualRegistration.objects.exclude(player__isnull=True):
                in_tournament[reg.tournament_id].add(reg.player_id)
            for m in TeamMembership.objects.exclude(player__isnull=True).prefetch_related('team__entries'):
                on_team[m.team_id].add(m.player_id)
                for e in m.team.entries.all():
                    in_tournament[e.tournament_id].add(m.player_id)

            def profile_for(org, name, phone, email, taken_ids):
                """Account match, else a shareable unclaimed profile not in `taken_ids`."""
                account = self._account_for(phone, email, by_phone, by_email)
                if account is not None and account.pk not in taken_ids:
                    stats['matched_to_account'] += 1
                    return account
                key = (org.pk if org else None, pid.clean_name(name).casefold(), pid.normalize_phone(phone))
                for candidate in groups[key]:
                    if candidate.pk not in taken_ids:
                        stats['shared_unclaimed'] += 1
                        return candidate
                profile = pid.create_unclaimed_profile(name, org)
                groups[key].append(profile)
                new_profiles.append(profile)
                stats['new_unclaimed'] += 1
                return profile

            # -- individual registrations -------------------------------------
            regs = (IndividualRegistration.objects.filter(player__isnull=True, removed_at__isnull=True)
                    .exclude(display_name='').select_related('tournament__organizer').order_by('id'))
            for reg in regs:
                t = reg.tournament
                profile = profile_for(t.organizer, reg.display_name, reg.phone_number, reg.email,
                                      in_tournament[t.pk])
                if reg.rating and not profile.rating and not profile.is_claimed:
                    profile.rating = reg.rating
                    profile.save(update_fields=['rating'])
                reg.player = profile
                reg.save(update_fields=['player'])
                in_tournament[t.pk].add(profile.pk)
                linked_profiles[profile.pk] = profile
                touched_tournaments[t.pk] = t
                stats['registrations_linked'] += 1

            # -- roster entries ----------------------------------------------
            members = (TeamMembership.objects.filter(player__isnull=True)
                       .exclude(display_name='').select_related('team')
                       .prefetch_related('team__entries__tournament__organizer').order_by('id'))
            for m in members:
                entries = list(m.team.entries.all())
                org = entries[0].tournament.organizer if entries else None
                taken = set(on_team[m.team_id])
                for e in entries:
                    taken |= in_tournament[e.tournament_id]
                profile = profile_for(org, m.display_name, m.phone_number, m.email, taken)
                m.player = profile
                m.save(update_fields=['player'])
                on_team[m.team_id].add(profile.pk)
                for e in entries:
                    in_tournament[e.tournament_id].add(profile.pk)
                    touched_tournaments[e.tournament_id] = e.tournament
                linked_profiles[profile.pk] = profile
                stats['roster_entries_linked'] += 1

            # -- fixture participants: label-only rows now point at the profile --
            for t in touched_tournaments.values():
                by_name = defaultdict(list)
                for reg in t.registrations.exclude(player__isnull=True):
                    if reg.display_name:
                        by_name[reg.display_name].append(reg)
                for name, regs_with_name in by_name.items():
                    if len(regs_with_name) != 1:
                        stats['participants_skipped_ambiguous'] += 1   # two entrants, one label: cannot tell
                        continue
                    stats['participants_relinked'] += FixtureParticipant.objects.filter(
                        fixture__tournament=t, team__isnull=True, player__isnull=True, label=name
                    ).update(player=regs_with_name[0].player, label='')

            # -- rebuild standings so results show on the profiles -----------------
            for t in touched_tournaments.values():
                try:
                    t.engine.compute_standings()
                except Exception as exc:           # a stale tournament must not abort the run
                    self.stderr.write(f'  standings not rebuilt for "{t.name}": {exc}')

            # -- achievements ----------------------------------------------------------
            if apply_changes:
                from content.achievements import award_achievements
                for profile in linked_profiles.values():
                    stats['achievements_awarded'] += len(award_achievements(profile))

            if not apply_changes:
                transaction.set_rollback(True)

        mode = 'APPLIED' if apply_changes else 'DRY RUN — nothing was written'
        self.stdout.write(self.style.SUCCESS(f'{mode}'))
        for key in ('registrations_linked', 'roster_entries_linked', 'matched_to_account',
                    'new_unclaimed', 'shared_unclaimed', 'participants_relinked',
                    'participants_skipped_ambiguous', 'achievements_awarded'):
            self.stdout.write(f'  {key.replace("_", " "):34} {stats[key]}')
        if not apply_changes:
            self.stdout.write('Re-run with --apply to write these changes.')
