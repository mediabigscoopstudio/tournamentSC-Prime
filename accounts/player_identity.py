"""Player identity: unclaimed profiles, matching, and type-ahead search.

Why this exists
---------------
Most organizer-run events register people by typed name, with no account.
Their results used to be orphaned on a `display_name` string, so one person
entered in ten tournaments had no career. An *unclaimed profile* gives that
person a real PlayerProfile (and therefore stats, achievements and a public
page) the moment an organizer adds them. The player can claim it later.

How an unclaimed profile is stored
----------------------------------
`PlayerProfile.user` is mandatory and every page reads `profile.user.display_name`,
so an unclaimed profile sits on an *inactive placeholder User*:

* email  ``unclaimed-<token>@players.invalid`` — a reserved TLD that can never
  receive mail (callers must still skip emailing these — see `is_placeholder`)
* ``is_active=False`` and an unusable password — it can never sign in
* ``first_name`` holds the player's name, so `display_name` just works

Matching rules (deliberately conservative)
------------------------------------------
Two different people share a name often enough that name-only matching would
merge careers. So:

* we NEVER auto-link a typed name to a *claimed* account — the organizer has to
  pick that person from the suggestion list;
* a typed name is reused only against an unclaimed profile the *same organizer*
  created earlier, and only when the phone number agrees (or neither side has
  one and the name is an exact, unique match).
"""
import re
import uuid

from django.db import transaction
from django.db.models import Q

from .models import PlayerProfile, User

PLACEHOLDER_DOMAIN = 'players.invalid'
MAX_NAME_LEN = 120


def clean_name(name):
    """Collapse whitespace; the name a person is known by on the platform."""
    return re.sub(r'\s+', ' ', (name or '')).strip()[:MAX_NAME_LEN]


def normalize_phone(raw):
    """Digits only, comparing on the last 10 so '+91 98765 43210' == '9876543210'."""
    digits = re.sub(r'\D', '', raw or '')
    return digits[-10:] if len(digits) >= 10 else digits


def is_placeholder(user):
    """True for the inactive stand-in user behind an unclaimed profile.

    Anything that sends email or push to a player must skip these.
    """
    return bool(user and (user.email or '').endswith('@' + PLACEHOLDER_DOMAIN))


@transaction.atomic
def create_unclaimed_profile(name, organizer, *, rating=None, city=''):
    """Create a claimable profile for a player who has no account yet."""
    name = clean_name(name)
    if not name:
        raise ValueError('A player name is required.')
    token = uuid.uuid4().hex
    # uid=None: the 6-digit public ID is only handed out when the profile is claimed.
    user = User.objects.create_user(
        email=f'unclaimed-{token}@{PLACEHOLDER_DOMAIN}', password=None, uid=None,
        username=f'unclaimed-{token[:20]}', first_name=name, is_active=False,
    )
    profile = PlayerProfile.objects.get_or_create(user=user)[0]
    profile.is_claimed = False
    profile.created_by = organizer
    if rating:
        profile.rating = rating
    if city:
        profile.home_city = city
    profile.save()
    return profile


def _known_phones(profile):
    """Normalized phone numbers organizers have recorded against this player."""
    phones = set()
    for p in profile.registrations.values_list('phone_number', flat=True):
        if p:
            phones.add(normalize_phone(p))
    for p in profile.team_memberships.values_list('phone_number', flat=True):
        if p:
            phones.add(normalize_phone(p))
    phones.discard('')
    return phones


def find_reusable_unclaimed(organizer, name, phone='', exclude_ids=()):
    """An unclaimed profile this organizer already made for the same person.

    `exclude_ids` are profiles that must not be reused (people already entered
    in the tournament being edited): two entries with the same typed name in
    one event are two people, never one.

    Returns None rather than guessing — creating one extra profile is cheap and
    can be merged later, whereas wrongly merging two people corrupts both.
    """
    name = clean_name(name)
    if not name or organizer is None:
        return None
    candidates = list(PlayerProfile.objects.select_related('user').filter(
        is_claimed=False, created_by=organizer, user__first_name__iexact=name
    ).exclude(pk__in=list(exclude_ids)))
    if not candidates:
        return None
    wanted = normalize_phone(phone)
    if wanted:
        for c in candidates:
            if wanted in _known_phones(c):
                return c
        return None
    # No phone typed: only reuse when it is unambiguous and the profile has no
    # phone on record that we could contradict.
    if len(candidates) == 1 and not _known_phones(candidates[0]):
        return candidates[0]
    return None


def resolve_profile_for_entry(organizer, name, *, phone='', rating=None, exclude_ids=()):
    """Profile to attach to a typed (not picked) name: reuse or create unclaimed."""
    profile = find_reusable_unclaimed(organizer, name, phone, exclude_ids)
    if profile is None:
        profile = create_unclaimed_profile(name, organizer, rating=rating)
    elif rating and not profile.rating:
        profile.rating = rating
        profile.save(update_fields=['rating'])
    return profile


def can_use_profile(organizer, profile):
    """May this organizer attach `profile` to an entry?

    Any public (claimed, active, unsuspended) player; or an unclaimed profile
    that this organizer created. Another organizer's unclaimed profiles stay private.
    """
    if profile.user.is_suspended:
        return False
    if profile.is_claimed:
        return profile.user.is_active
    return profile.created_by_id is not None and organizer is not None \
        and profile.created_by_id == organizer.pk


def rename_unclaimed(profile, new_name):
    """Rename an unclaimed profile (claimed players rename themselves).

    Entries that copied the old name into `display_name` are updated too, so a
    rename never leaves one person under two names.
    """
    if profile.is_claimed:
        raise ValueError('Claimed players rename themselves from their profile.')
    new_name = clean_name(new_name)
    if not new_name:
        raise ValueError('A player name is required.')
    profile.user.first_name = new_name
    profile.user.last_name = ''
    profile.user.save(update_fields=['first_name', 'last_name'])
    profile.registrations.update(display_name=new_name)
    profile.team_memberships.update(display_name=new_name)
    return profile


def search_players(q, organizer, *, sport_slug=None, exclude_ids=(), limit=8):
    """Type-ahead results for the organizer's "add player" box.

    Searches public players plus this organizer's own unclaimed profiles. Each
    result is a plain dict ready for JSON — never includes phone/email.
    """
    q = clean_name(q)
    if len(q) < 2:
        return []

    name_q = Q()
    for token in q.split(' '):
        name_q &= (Q(user__first_name__icontains=token) | Q(user__last_name__icontains=token)
                   | Q(user__username__icontains=token))

    visible = Q(is_claimed=True, user__is_active=True)
    if organizer is not None:
        visible |= Q(is_claimed=False, created_by=organizer)
    qs = (PlayerProfile.objects.select_related('user')
          .filter(visible, name_q, user__is_suspended=False)
          .exclude(pk__in=list(exclude_ids)))

    lowered = q.casefold()

    def rank(p):
        name = p.user.display_name.casefold()
        return (0 if name == lowered else 1 if name.startswith(lowered) else 2,
                0 if not p.is_claimed else 1, name)

    profiles = sorted(qs[:limit * 4], key=rank)[:limit]

    from tournaments.player_stats import stat_chips  # lazy: avoids an import cycle
    out = []
    for p in profiles:
        out.append({
            'id': p.pk,
            'name': p.user.display_name,
            'photo': p.profile_photo.url if p.profile_photo else '',
            'city': p.current_city or p.home_city,
            'claimed': p.is_claimed,
            'verified': bool(p.user.is_verified),
            'rating': p.rating,
            'chips': stat_chips(p, sport_slug),
        })
    return out


def entered_player_ids(tournament):
    """Profile ids already entered in a tournament (individually or on a rostered team)."""
    from tournaments.models import TeamMembership
    ids = set(tournament.registrations.exclude(player__isnull=True).values_list('player_id', flat=True))
    ids |= set(TeamMembership.objects.filter(team__entries__tournament=tournament, player__isnull=False)
               .values_list('player_id', flat=True))
    return ids
