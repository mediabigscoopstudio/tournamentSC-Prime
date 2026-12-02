"""Repair knockout brackets whose winners were saved as "TBD".

Before the fix in BracketEngine._advance, a winner with no linked account
(an organizer-typed name, common for singles badminton/pickleball) was moved
into the next round with the label "TBD" instead of their name. That stored
value stays in the database, so brackets created before the fix keep showing
TBD even though the code is now correct.

This command copies the winner's name into any next-round slot that is still
blank or "TBD". It never touches a slot that already has a team, a player or a
real label, and never changes scores or winners.

    python manage.py repair_bracket_labels            # dry run (default)
    python manage.py repair_bracket_labels --apply    # write the changes
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from tournaments.models import Fixture, FixtureParticipant


class Command(BaseCommand):
    help = 'Copy knockout winners\' names into next-round slots stored as TBD.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write the changes (default is a dry run).')

    def handle(self, *args, **options):
        apply_changes = options['apply']
        fixed = 0
        sources = (Fixture.objects
                   .filter(advances_to__isnull=False, is_removed=False)
                   .select_related('advances_to')
                   .order_by('tournament_id', 'round_no', 'sequence'))

        with transaction.atomic():
            for src in sources:
                winner = (FixtureParticipant.objects
                          .filter(fixture=src, is_winner=True)
                          .first())
                if winner is None:
                    continue
                # Only account-less winners need a name copied; linked ones
                # already carry team/player and are fine.
                if winner.team_id or winner.player_id or not winner.label:
                    continue
                target = FixtureParticipant.objects.filter(
                    fixture=src.advances_to, slot=src.advances_slot).first()
                if target is None or target.team_id or target.player_id:
                    continue
                if (target.label or '').strip() not in ('', 'TBD'):
                    continue
                self.stdout.write(
                    f'Fixture {src.id} ({src.round_name}) -> {src.advances_to_id}: '
                    f'"{target.label or ""}" -> "{winner.label}"')
                target.label = winner.label
                target.save(update_fields=['label'])
                fixed += 1

            if not apply_changes:
                transaction.set_rollback(True)

        mode = 'Applied' if apply_changes else 'Dry run — nothing written'
        self.stdout.write(self.style.SUCCESS(f'{mode}: {fixed} slot(s) to repair.'))
