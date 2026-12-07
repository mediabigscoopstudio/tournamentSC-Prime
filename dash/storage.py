"""Storage & cleanup — the service layer behind the admin "Storage" screen.

Everything that decides what may be deleted lives here; the views only collect
input, call these functions and render the result.

What counts as a "media file"
-----------------------------
The explicit `SOURCES` registry below — one entry per model field that stores an
upload. It is the source of truth for the whole screen, and a test asserts it
covers every FileField/ImageField in the project, so a new upload field cannot
silently escape the cleanup tool (or, worse, be mistaken for an orphan and
deleted from disk).

Deleting means one of two things, per source:
* ``row``   — the row *is* the file (a carousel item, a gallery photo, a
  support attachment): the row is deleted.
* ``clear`` — the file hangs off a record that must survive (a post, a profile,
  a tournament banner): the field is emptied and the record stays.

Safety rules (all enforced here, never in the view)
---------------------------------------------------
Hard blocks, which no confirmation overrides:
* ONLY_MEDIA_OF_LIVE — removing the last image/video of a post or highlight that
  is live on the public site would leave it empty. Unpublish it first.
* PATH_OUTSIDE_ROOT — the stored path resolves outside the media root (``..``,
  an absolute path, or a symlink out of it).

Warnings, each needing its own explicit tick-box:
* LIVE_CONTENT, ACTIVE_PROFILE, SUPPORT_ATTACHMENT, SUPPORT_TICKET_OPEN.

A physical file is only removed once *no* database row references it any more —
a highlight cover and a gallery photo can share one stored file, and deleting
one must not break the other.

The database is changed inside a transaction; files are removed from disk only
after it commits. A failed disk removal is logged and reported ("row removed,
file removal failed") and then shows up in the next orphan scan — it never
rolls back or crashes the request.
"""
import json
import logging
import os
import posixpath
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.apps import apps
from django.core.cache import cache
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage, default_storage
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from accounts.models import AuditLog

from .models import MediaIndex

logger = logging.getLogger(__name__)

MAX_SELECTION = 20000          # most refs one request may name ("select all matching")
AUDIT_PATH_LIMIT = 500         # paths listed in one audit row; the rest are counted
ORPHAN_CACHE_KEY = 'dash:storage:orphan-summary'
LIVE_TOURNAMENT_STATUSES = ('PUBLISHED', 'ONGOING')


class StorageNotSupported(Exception):
    """The default storage is not a local filesystem, so disk-only scans can't run."""


# ======================================================================
# The registry: every model field that stores an upload
# ======================================================================
@dataclass(frozen=True)
class Source:
    key: str                    # stable id used in forms and audit rows: 'post_main'
    kind: str                   # filter group: post | profile | tournament | ...
    label: str
    model: str                  # 'app_label.ModelName'
    field: str
    removal: str                # 'row' | 'clear' | 'auto' (row unless an external URL remains)
    related: tuple = ()         # select_related paths needed to describe a row

    def get_model(self):
        return apps.get_model(self.model)

    def storage(self):
        return self.get_model()._meta.get_field(self.field).storage

    def queryset(self):
        qs = self.get_model().objects.all()
        if self.related:
            qs = qs.select_related(*self.related)
        return qs.exclude(Q(**{f'{self.field}__isnull': True}) | Q(**{self.field: ''}))

    def removal_mode(self, obj):
        if self.removal == 'auto':
            return 'clear' if getattr(obj, 'external_url', '') else 'row'
        return self.removal


KIND_LABELS = {
    'post': 'Posts', 'profile': 'Profile photos', 'tournament': 'Tournament banners',
    'team': 'Team logos', 'highlight': 'Highlights', 'news': 'News',
    'library': 'Media library', 'support': 'Support attachments',
}

SOURCES = {s.key: s for s in [
    Source('post_main', 'post', 'Post media', 'content.Content', 'media_file', 'clear', ('creator',)),
    Source('post_item', 'post', 'Post carousel item', 'content.ContentMedia', 'media_file', 'row',
           ('content__creator',)),
    Source('organizer_photo', 'profile', 'Organizer photo', 'accounts.OrganizerProfile',
           'profile_photo', 'clear', ('user',)),
    Source('organizer_cover', 'profile', 'Organizer cover', 'accounts.OrganizerProfile',
           'cover_photo', 'clear', ('user',)),
    Source('player_photo', 'profile', 'Player photo', 'accounts.PlayerProfile',
           'profile_photo', 'clear', ('user',)),
    Source('player_cover', 'profile', 'Player cover', 'accounts.PlayerProfile',
           'cover_photo', 'clear', ('user',)),
    Source('tournament_banner', 'tournament', 'Tournament banner', 'tournaments.Tournament',
           'banner_image', 'clear', ('organizer__user',)),
    Source('team_logo', 'team', 'Team logo', 'tournaments.Team', 'logo', 'clear', ('owner__user',)),
    Source('highlight_cover', 'highlight', 'Highlight cover', 'tournaments.Highlight', 'image',
           'clear', ('tournament__organizer__user',)),
    Source('highlight_gallery', 'highlight', 'Highlight photo', 'tournaments.HighlightImage', 'image',
           'row', ('highlight__tournament__organizer__user',)),
    Source('news_cover', 'news', 'News cover', 'dash.News', 'cover_image', 'clear', ('created_by',)),
    Source('library_asset', 'library', 'Library asset', 'dash.MediaAsset', 'file', 'auto',
           ('uploaded_by',)),
    Source('support_attachment', 'support', 'Support attachment', 'support.SupportAttachment', 'file',
           'row', ('ticket__user',)),
]}

WARNINGS = {
    'LIVE_CONTENT': 'Removes media from content that is currently live on the public site.',
    'ACTIVE_PROFILE': "Removes the picture of an active player's or organizer's profile.",
    'SUPPORT_ATTACHMENT': 'Support attachments are private files uploaded by users.',
    'SUPPORT_TICKET_OPEN': 'Some attachments belong to support tickets that are still open.',
}

BLOCKS = {
    'ONLY_MEDIA_OF_LIVE': 'This is the last image or video of something live on the public site. '
                          'Unpublish or remove it first.',
    'PATH_OUTSIDE_ROOT': 'The stored path points outside the media folder, so it will not be touched.',
}


def human_bytes(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{int(n)} B' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


# ======================================================================
# Paths and files (the only code that touches disk)
# ======================================================================
def norm_name(name):
    """Canonical form of a stored name, for comparing references."""
    if not name:
        return ''
    n = posixpath.normpath(str(name).replace('\\', '/'))
    return '' if n == '.' else n.lstrip('/')


def resolve_path(storage, name):
    """Absolute path (or storage key) for a stored name; None if it is unsafe.

    Unsafe = empty, absolute, containing '..', or — on a local disk — resolving
    (through symlinks) outside the storage root.
    """
    n = str(name or '')
    if not n or n.startswith('/') or '\\' in n or '..' in n.split('/'):
        return None
    if isinstance(storage, FileSystemStorage):
        try:
            full = storage.path(n)
        except SuspiciousFileOperation:
            return None
        root = os.path.realpath(storage.location)
        real = os.path.realpath(full)
        if real != root and not real.startswith(root + os.sep):
            return None
        return full
    return n


def file_size(storage, name):
    """Size in bytes, or None when the file is missing or the path is unsafe."""
    try:
        target = resolve_path(storage, name)
        if target is None:
            return None
        if isinstance(storage, FileSystemStorage):
            return os.path.getsize(target) if os.path.isfile(target) else None
        return storage.size(name) if storage.exists(name) else None
    except Exception:           # a missing/odd file must never break a listing
        return None


def _remove_file(storage, name):
    """Delete one stored file. A file that is already gone is not an error."""
    target = resolve_path(storage, name)
    if target is None:
        raise SuspiciousFileOperation(f'Refusing to delete outside the media root: {name!r}')
    if isinstance(storage, FileSystemStorage):
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
    else:
        storage.delete(name)


def referenced_counter():
    """{normalised stored name: how many database rows point at it}, across every source."""
    counts = Counter()
    for src in SOURCES.values():
        names = (src.get_model().objects
                 .exclude(Q(**{f'{src.field}__isnull': True}) | Q(**{src.field: ''}))
                 .values_list(src.field, flat=True))
        for name in names.iterator():
            n = norm_name(name)
            if n:
                counts[n] += 1
    return counts


# ======================================================================
# Describing a row: owner, parent status, live or not
# ======================================================================
@dataclass
class Ctx:
    title: str = ''
    owner: str = ''
    owner_id: int = None
    owner_suspended: bool = False
    status: str = ''
    live: bool = False
    url: str = ''


class Env:
    """Lookups shared by a batch of rows, fetched once instead of once per row."""

    def __init__(self):
        self._live_teams = None

    @property
    def live_team_ids(self):
        if self._live_teams is None:
            from tournaments.models import TournamentTeamEntry
            self._live_teams = set(TournamentTeamEntry.objects.filter(
                status='APPROVED', tournament__is_removed=False,
                tournament__status__in=LIVE_TOURNAMENT_STATUSES).values_list('team_id', flat=True))
        return self._live_teams


def _url(obj):
    try:
        return obj.get_absolute_url()
    except Exception:
        return ''


def _who(user):
    if user is None:
        return {'owner': '', 'owner_id': None, 'owner_suspended': False}
    return {'owner': user.display_name, 'owner_id': user.pk, 'owner_suspended': bool(user.is_suspended)}


def _post_ctx(post):
    status = 'Published' if post.is_visible else ('Removed' if post.is_removed else 'Unpublished')
    return Ctx(title=post.title or f'Post #{post.pk}', status=status, live=post.is_visible,
               url=_url(post), **_who(post.creator))


def _profile_ctx(profile, label):
    active = bool(profile.is_claimed and profile.user.is_active and not profile.user.is_suspended)
    status = 'Unclaimed profile' if not profile.is_claimed else ('Active account' if active else 'Inactive account')
    return Ctx(title=label, status=status, live=active, url=_url(profile), **_who(profile.user))


def _highlight_ctx(h):
    status = 'Published' if h.is_published else ('Removed' if h.is_removed else 'Unpublished')
    return Ctx(title=h.title, status=status, live=h.is_published, url=_url(h.tournament),
               **_who(getattr(h.tournament.organizer, 'user', None)))


def describe(src, obj, env):
    """Display context for one row of `src`. No file access."""
    k = src.key
    if k == 'post_main':
        return _post_ctx(obj)
    if k == 'post_item':
        return _post_ctx(obj.content)
    if k in ('organizer_photo', 'organizer_cover'):
        return _profile_ctx(obj, obj.organization_name or obj.user.display_name)
    if k in ('player_photo', 'player_cover'):
        return _profile_ctx(obj, obj.user.display_name)
    if k == 'tournament_banner':
        live = (not obj.is_removed) and obj.status in LIVE_TOURNAMENT_STATUSES
        status = obj.get_status_display() + (' · removed' if obj.is_removed else '')
        return Ctx(title=obj.name, status=status, live=live, url=_url(obj),
                   **_who(getattr(obj.organizer, 'user', None)))
    if k == 'team_logo':
        live = obj.pk in env.live_team_ids
        return Ctx(title=obj.name, status='In a live tournament' if live else 'Not in a live tournament',
                   live=live, url=_url(obj), **_who(getattr(obj.owner, 'user', None)))
    if k == 'highlight_cover':
        return _highlight_ctx(obj)
    if k == 'highlight_gallery':
        return _highlight_ctx(obj.highlight)
    if k == 'news_cover':
        status = 'Live' if obj.is_live else ('Archived' if obj.is_archived else obj.get_status_display())
        return Ctx(title=obj.title, status=status, live=obj.is_live, url=_url(obj), **_who(obj.created_by))
    if k == 'library_asset':
        return Ctx(title=obj.title, status='Archived' if obj.is_archived else 'Active',
                   live=not obj.is_archived, **_who(obj.uploaded_by))
    if k == 'support_attachment':
        ticket = obj.ticket
        is_open = ticket.status == 'OPEN'
        return Ctx(title=getattr(ticket, 'subject', '') or f'Ticket #{ticket.pk}',
                   status='Open ticket' if is_open else 'Closed ticket', live=is_open,
                   **_who(ticket.user))
    return Ctx(title=str(obj))


@dataclass
class MediaRow:
    source: str
    pk: int
    kind: str
    name: str
    uploaded_at: object
    ctx: Ctx


def iter_media_files(env=None):
    """Every stored file the database points at, as normalised rows. No disk access."""
    env = env or Env()
    for src in SOURCES.values():
        for obj in src.queryset().iterator(chunk_size=500):
            name = getattr(obj, src.field).name
            if not norm_name(name):
                continue
            yield MediaRow(src.key, obj.pk, src.kind, name, obj.created_at, describe(src, obj, env))


# ======================================================================
# The index (display cache) and its filters
# ======================================================================
def rebuild_index():
    """Re-read every row and stat every file; replace the MediaIndex snapshot."""
    now = timezone.now()
    rows = []
    for row in iter_media_files():
        size = file_size(SOURCES[row.source].storage(), row.name)
        c = row.ctx
        rows.append(MediaIndex(
            source=row.source, object_id=row.pk, kind=row.kind, path=row.name[:500],
            file_name=posixpath.basename(row.name)[:255], size=size, missing=size is None,
            uploaded_at=row.uploaded_at, title=(c.title or '')[:255], owner_label=(c.owner or '')[:160],
            owner_id=c.owner_id, owner_suspended=c.owner_suspended, parent_status=(c.status or '')[:40],
            parent_live=c.live, scanned_at=now))
    with transaction.atomic():
        MediaIndex.objects.all().delete()
        MediaIndex.objects.bulk_create(rows, batch_size=500)
    return {'files': len(rows), 'bytes': sum(r.size or 0 for r in rows),
            'missing': sum(1 for r in rows if r.missing)}


@dataclass
class Filters:
    kind: str = ''
    owner: str = ''
    status: str = ''
    scope: str = ''            # '' | 'live' | 'notlive'
    min_mb: float = 0
    older_days: int = 0
    orphans: bool = False      # rows whose file is missing
    q: str = ''
    sort: str = 'size'         # size | date | owner

    @classmethod
    def from_params(cls, params):
        def num(key, cast, default):
            try:
                return max(cast(params.get(key) or default), default)
            except (TypeError, ValueError):
                return default
        sort = params.get('sort') or 'size'
        return cls(
            kind=params.get('kind', '') if params.get('kind', '') in KIND_LABELS else '',
            owner=(params.get('owner') or '').strip(), status=(params.get('status') or '').strip(),
            scope=params.get('scope', '') if params.get('scope') in ('live', 'notlive') else '',
            min_mb=num('min_mb', float, 0), older_days=num('older_days', int, 0),
            orphans=params.get('orphans') in ('1', 'on', 'true'), q=(params.get('q') or '').strip(),
            sort=sort if sort in ('size', 'date', 'owner') else 'size')

    def queryset(self):
        qs = MediaIndex.objects.all()
        if self.kind:
            qs = qs.filter(kind=self.kind)
        if self.owner:
            qs = qs.filter(owner_label__icontains=self.owner)
        if self.status:
            qs = qs.filter(parent_status=self.status)
        if self.scope:
            qs = qs.filter(parent_live=(self.scope == 'live'))
        if self.min_mb:
            qs = qs.filter(size__gte=int(self.min_mb * 1024 * 1024))
        if self.older_days:
            qs = qs.filter(uploaded_at__lt=timezone.now() - timedelta(days=self.older_days))
        if self.orphans:
            qs = qs.filter(missing=True)
        if self.q:
            qs = qs.filter(Q(file_name__icontains=self.q) | Q(title__icontains=self.q)
                           | Q(owner_label__icontains=self.q))
        order = {'size': [F('size').desc(nulls_last=True), 'id'],
                 'date': [F('uploaded_at').desc(nulls_last=True), 'id'],
                 'owner': ['owner_label', F('size').desc(nulls_last=True), 'id']}[self.sort]
        return qs.order_by(*order)

    def as_params(self):
        """Non-default values, for links and for carrying a filter through a form."""
        out = {}
        for key in ('kind', 'owner', 'status', 'scope', 'q'):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.min_mb:
            out['min_mb'] = self.min_mb
        if self.older_days:
            out['older_days'] = self.older_days
        if self.orphans:
            out['orphans'] = '1'
        if self.sort != 'size':
            out['sort'] = self.sort
        return out


def resolve_filter_refs(filters, limit=None):
    """Refs of every indexed row matching `filters` ("select all matching"). Server-side."""
    limit = MAX_SELECTION if limit is None else limit
    pairs = filters.queryset().values_list('source', 'object_id')[:limit + 1]
    refs = [f'{s}:{pk}' for s, pk in pairs]
    if len(refs) > limit:
        raise ValueError(f'That filter matches more than {limit:,} files. Narrow it first.')
    return refs


def overview():
    """Totals for the overview cards, straight from the index (one grouped query)."""
    groups = {g['kind']: g for g in MediaIndex.objects.values('kind').annotate(
        n=Count('id'), bytes=Sum('size'), missing=Count('id', filter=Q(missing=True)))}
    kinds = []
    for kind, label in KIND_LABELS.items():
        g = groups.get(kind)
        kinds.append({'kind': kind, 'label': label, 'n': g['n'] if g else 0,
                      'bytes': (g['bytes'] or 0) if g else 0, 'missing': g['missing'] if g else 0})
    last = MediaIndex.objects.order_by('-scanned_at').values_list('scanned_at', flat=True).first()
    return {'kinds': sorted(kinds, key=lambda k: -k['bytes']),
            'total_files': sum(k['n'] for k in kinds), 'total_bytes': sum(k['bytes'] for k in kinds),
            'missing': sum(k['missing'] for k in kinds), 'last_scan': last,
            'orphans': cache.get(ORPHAN_CACHE_KEY)}


def statuses():
    return list(MediaIndex.objects.exclude(parent_status='').values_list('parent_status', flat=True)
                .distinct().order_by('parent_status'))


def decorate_page(rows):
    """Live tags for one page of index rows (<= a screenful): current parent state,
    current file size, shared-file flag. Touches only these rows and their files."""
    refs = defaultdict(list)
    for r in rows:
        refs[r.source].append(r.object_id)
    env = Env()
    objs = {}
    for key, ids in refs.items():
        src = SOURCES[key]
        for obj in src.get_model().objects.filter(pk__in=ids).select_related(*src.related):
            objs[(key, obj.pk)] = obj
    counter = referenced_counter()
    out = []
    for r in rows:
        src = SOURCES[r.source]
        obj = objs.get((r.source, r.object_id))
        item = {'row': r, 'src': src, 'gone': obj is None, 'tags': [], 'ctx': None, 'size': r.size}
        if obj is not None:
            name = getattr(obj, src.field).name
            ctx = describe(src, obj, env)
            item['ctx'] = ctx
            item['size'] = file_size(src.storage(), name)
            item['name'] = name
            if item['size'] is None:
                item['tags'].append(('ORPHAN_DB', 'File missing'))
            if ctx.live:
                item['tags'].append(('LIVE', 'Live'))
            else:
                item['tags'].append(('NOT_LIVE', 'Not live'))
            if ctx.owner_suspended:
                item['tags'].append(('OWNER_SUSPENDED', 'Owner suspended'))
            if counter[norm_name(name)] > 1:
                item['tags'].append(('SHARED', 'Shared file'))
            if src.kind == 'support':
                item['tags'].append(('SENSITIVE', 'Private'))
        out.append(item)
    return out


# ======================================================================
# Planning a deletion (pure: no side effects)
# ======================================================================
def parse_selection(raw):
    """-> (list of (source key, pk), list of unparseable tokens). Order kept, duplicates dropped."""
    seen, pairs, invalid = set(), [], []
    for token in raw or []:
        key, _, pk = str(token).partition(':')
        if key in SOURCES and pk.isdigit():
            pair = (key, int(pk))
            if pair not in seen:
                seen.add(pair)
                pairs.append(pair)
        elif str(token).strip():
            invalid.append(str(token))
    return pairs, invalid


@dataclass
class PlanItem:
    ref: str
    src: Source
    obj: object
    name: str
    mode: str
    size: int
    ctx: Ctx
    freed: int = 0
    shared: bool = False
    missing: bool = False
    blocks: list = field(default_factory=list)
    warnings: set = field(default_factory=set)
    storage: object = None


def _parent_units(item):
    """(parent kind, parent obj, this item's unit id) for sources that belong to a post/highlight."""
    k = item.src.key
    if k == 'post_main':
        return 'post', item.obj, 'main'
    if k == 'post_item':
        return 'post', item.obj.content, f'item:{item.obj.pk}'
    if k == 'highlight_cover':
        return 'highlight', item.obj, 'cover'
    if k == 'highlight_gallery':
        return 'highlight', item.obj.highlight, f'gal:{item.obj.pk}'
    return None


def _all_units(kind, parent):
    """{unit id: stored name} of every file that makes up a post or highlight."""
    units = {}
    if kind == 'post':
        if parent.media_file:
            units['main'] = parent.media_file.name
        for m in parent.media_items.all():
            units[f'item:{m.pk}'] = m.media_file.name
    else:
        if parent.image:
            units['cover'] = parent.image.name
        for g in parent.gallery_images.all():
            units[f'gal:{g.pk}'] = g.image.name
    return units


def _is_live_parent(kind, parent):
    return parent.is_visible if kind == 'post' else parent.is_published


def plan_delete(selection):
    """Dry run of a deletion: what would go, what it frees, and what stands in the way.

    Reads the database and stats the selected files; changes nothing. Returned dict:
      items       PlanItem list (rows that still exist and still have a file)
      count/bytes how many files are selected / how much disk space would really be freed
      blocks      [{code, ref, title, text}] — cannot be overridden
      warnings    [{code, text, count}] — each needs its own tick-box to proceed
      notes       plain-language facts (shared files, files already missing)
      already_gone / invalid   selection entries that no longer exist / could not be read
      ok          True when there are no blocks
    """
    pairs, invalid = parse_selection(selection)
    env = Env()
    by_source = defaultdict(list)
    for key, pk in pairs:
        by_source[key].append(pk)

    loaded = {}
    for key, ids in by_source.items():
        src = SOURCES[key]
        for obj in src.get_model().objects.filter(pk__in=ids).select_related(*src.related):
            if norm_name(getattr(obj, src.field).name):
                loaded[(key, obj.pk)] = obj

    items, already_gone = [], 0
    for key, pk in pairs:
        obj = loaded.get((key, pk))
        if obj is None:
            already_gone += 1          # row deleted, or its file already cleared: nothing to do
            continue
        src = SOURCES[key]
        storage = src.storage()
        name = getattr(obj, src.field).name
        item = PlanItem(ref=f'{key}:{pk}', src=src, obj=obj, name=name, mode=src.removal_mode(obj),
                        size=None, ctx=describe(src, obj, env), storage=storage)
        if resolve_path(storage, name) is None:
            item.blocks.append('PATH_OUTSIDE_ROOT')
        else:
            item.size = file_size(storage, name)
        item.missing = item.size is None and 'PATH_OUTSIDE_ROOT' not in item.blocks
        items.append(item)

    # -- what the removal would actually free (a file shared with a record that stays is kept)
    remaining = referenced_counter()
    for it in items:
        remaining[norm_name(it.name)] -= 1
    freed_names = set()
    for it in items:
        n = norm_name(it.name)
        if remaining[n] > 0:
            it.shared = True
        elif it.size and n not in freed_names:
            freed_names.add(n)
            it.freed = it.size

    # -- hard block: the last image/video of something live on the public site
    parents = defaultdict(list)
    for it in items:
        link = _parent_units(it)
        if link:
            kind, parent, unit = link
            parents[(kind, parent.pk)].append((it, parent, unit))
    for (kind, _pk), members in parents.items():
        parent = members[0][1]
        if not _is_live_parent(kind, parent) or parent.youtube_url:
            continue
        selected_units = {unit for _it, _p, unit in members}
        left = {norm_name(n) for unit, n in _all_units(kind, parent).items() if unit not in selected_units}
        left.discard('')
        if not left:
            for it, _p, _u in members:
                it.blocks.append('ONLY_MEDIA_OF_LIVE')

    # -- warnings (each needs its own tick-box)
    for it in items:
        if it.src.kind == 'support':
            it.warnings.add('SUPPORT_ATTACHMENT')
            if it.ctx.live:
                it.warnings.add('SUPPORT_TICKET_OPEN')
        elif it.src.kind == 'profile':
            if it.ctx.live:
                it.warnings.add('ACTIVE_PROFILE')
        elif it.ctx.live and it.src.kind != 'library':      # the library is admin-only, not public
            it.warnings.add('LIVE_CONTENT')

    blocks = [{'code': c, 'ref': it.ref, 'title': it.ctx.title, 'text': BLOCKS[c]}
              for it in items for c in it.blocks]
    warn_counts = Counter(c for it in items if not it.blocks for c in it.warnings)
    warnings = [{'code': c, 'text': WARNINGS[c], 'count': n} for c, n in warn_counts.items()]
    notes = []
    shared = sum(1 for it in items if it.shared)
    if shared:
        notes.append(f'{shared} file(s) are still used by another record, so they stay on disk '
                     f'(the link is removed but no space is freed).')
    missing = sum(1 for it in items if it.missing)
    if missing:
        notes.append(f'{missing} file(s) are already missing from storage; only their database entry is removed.')
    if already_gone:
        notes.append(f'{already_gone} selected file(s) were already removed.')

    return {'items': items, 'count': len(items), 'bytes': sum(it.freed for it in items),
            'blocks': blocks, 'warnings': warnings, 'notes': notes,
            'already_gone': already_gone, 'invalid': invalid, 'ok': not blocks}


# ======================================================================
# Deleting
# ======================================================================
@dataclass
class DeleteResult:
    refused: bool = False
    reason: str = ''
    plan: dict = None
    rows_removed: int = 0
    fields_cleared: int = 0
    files_removed: int = 0
    bytes_freed: int = 0
    kept_shared: int = 0
    already_gone: int = 0
    failures: list = field(default_factory=list)      # files whose row went but whose disk removal failed

    def summary(self):
        if self.refused:
            return self.reason
        text = f'Deleted {self.rows_removed + self.fields_cleared} file(s), freed {human_bytes(self.bytes_freed)}.'
        if self.kept_shared:
            text += f' {self.kept_shared} shared file(s) stayed on disk.'
        return text


def _audit(user, action, summary, detail):
    paths = detail.pop('paths', [])
    detail['paths'] = paths[:AUDIT_PATH_LIMIT]
    if len(paths) > AUDIT_PATH_LIMIT:
        detail['paths_not_listed'] = len(paths) - AUDIT_PATH_LIMIT
    return AuditLog.record(user, action, summary, json.dumps(detail, default=str))


def _promote_highlight_cover(highlight_pk, removed_name):
    """When a highlight's cover is cleared, the first remaining gallery photo becomes the cover."""
    from tournaments.models import Highlight, HighlightImage
    candidates = (HighlightImage.objects.filter(highlight_id=highlight_pk)
                  .order_by('order', 'id').values_list('image', flat=True))
    for name in candidates:
        if norm_name(name) and norm_name(name) != norm_name(removed_name):
            Highlight.objects.filter(pk=highlight_pk).update(image=name)
            return True
    return False


def _forget_in_index(pairs):
    """Drop deleted (or already-gone) rows from the display index so the table is right at once."""
    by_source = defaultdict(list)
    for key, pk in pairs:
        by_source[key].append(pk)
    for key, ids in by_source.items():
        MediaIndex.objects.filter(source=key, object_id__in=ids).delete()


def record_refusal(acting_user, selection, reason):
    """Audit a refused request that never reached `delete_media` (e.g. DELETE not typed)."""
    pairs, _bad = parse_selection(selection)
    _audit(acting_user, 'media_delete_refused', f'{len(pairs)} file(s)',
           {'refused': True, 'reason': reason, 'count': len(pairs),
            'refs': [f'{k}:{pk}' for k, pk in pairs][:AUDIT_PATH_LIMIT]})


def delete_media(selection, acting_user, confirmed_warnings=()):
    """Delete the selected media. Re-plans inside the transaction; never trusts a preview.

    Refused (nothing changed, still audited) if the plan has a hard block, or a
    warning the caller has not confirmed. Otherwise, in one transaction: delete
    the row or clear the field (promoting a highlight's next photo to cover),
    then — only after the commit — remove each file that no row references any
    more. A disk failure is logged and listed in `result.failures`; it neither
    rolls back nor raises.
    """
    confirmed = set(confirmed_warnings or ())
    result = DeleteResult()
    doomed = []

    with transaction.atomic():
        plan = plan_delete(selection)
        result.plan = plan
        result.already_gone = plan['already_gone']
        required = {w['code'] for w in plan['warnings']}
        if plan['blocks']:
            result.refused, result.reason = True, 'Refused: ' + '; '.join(
                sorted({b['text'] for b in plan['blocks']}))
        elif required - confirmed:
            result.refused = True
            result.reason = 'Refused: missing confirmation for ' + ', '.join(sorted(required - confirmed)) + '.'
        else:
            items = plan['items']
            for it in (i for i in items if i.mode == 'row'):           # rows first, so a cover
                it.obj.delete()                                         # promotion sees the real gallery
                result.rows_removed += 1
            for it in (i for i in items if i.mode == 'clear'):
                it.src.get_model().objects.filter(pk=it.obj.pk).update(**{it.src.field: None})
                result.fields_cleared += 1
                if it.src.key == 'highlight_cover':
                    _promote_highlight_cover(it.obj.pk, it.name)
            _forget_in_index(parse_selection(selection)[0])
            after = referenced_counter()
            seen = set()
            for it in items:
                n = norm_name(it.name)
                if n in seen:
                    continue
                seen.add(n)
                if after[n] == 0:
                    doomed.append((it.storage, it.name, it.size or 0))
                else:
                    result.kept_shared += 1

            def _remove_files():
                for storage, name, size in doomed:
                    try:
                        _remove_file(storage, name)
                    except Exception:
                        logger.exception('Storage cleanup: row removed but file removal failed: %s', name)
                        result.failures.append(name)
                    else:
                        result.files_removed += 1
                        result.bytes_freed += size
            transaction.on_commit(_remove_files)

    paths = [it.name for it in (plan['items'] if not result.refused else [])]
    _audit(acting_user,
           'media_delete_refused' if result.refused else 'media_delete',
           f'{plan["count"]} file(s)',
           {'refused': result.refused, 'reason': result.reason, 'count': plan['count'],
            'bytes_freed_expected': plan['bytes'], 'rows_removed': result.rows_removed,
            'fields_cleared': result.fields_cleared, 'warnings_confirmed': sorted(confirmed),
            'blocks': [f"{b['code']}:{b['ref']}" for b in plan['blocks']],
            'refs': [it.ref for it in plan['items']][:AUDIT_PATH_LIMIT], 'paths': paths})
    return result


# ======================================================================
# Disk-only orphans (files nothing in the database points at)
# ======================================================================
@dataclass
class OrphanFile:
    path: str          # relative to the storage root, '/'-separated
    size: int
    mtime: float

    @property
    def modified(self):
        return datetime.fromtimestamp(self.mtime, tz=dt_timezone.utc)


def _local_root():
    if not isinstance(default_storage, FileSystemStorage):
        raise StorageNotSupported('Media is stored outside the local disk (S3), so a disk scan is not available.')
    return os.path.realpath(default_storage.location)


def scan_orphan_files():
    """Files under the media root that no database row references. Read-only.

    Never follows symlinks, never leaves the root, ignores dotfiles and dot-folders.
    """
    root = _local_root()
    referenced = set(referenced_counter())
    found = []
    if not os.path.isdir(root):
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith('.') and not os.path.islink(os.path.join(dirpath, d))]
        for fn in filenames:
            if fn.startswith('.'):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            if rel in referenced:
                continue
            st = os.stat(full)
            found.append(OrphanFile(rel, st.st_size, st.st_mtime))
    found.sort(key=lambda o: (-o.size, o.path))
    cache.set(ORPHAN_CACHE_KEY, {'count': len(found), 'bytes': sum(o.size for o in found),
                                 'at': timezone.now()}, 3600)
    return found


def delete_orphan_files(paths, acting_user):
    """Delete disk-only orphans. Each path is re-validated: inside the root, a real
    file (not a symlink), not a dotfile, and still referenced by nothing."""
    root = _local_root()
    referenced = set(referenced_counter())
    removed, skipped, freed = [], [], 0
    for raw in dict.fromkeys(paths or []):
        rel = norm_name(raw)
        parts = rel.split('/') if rel else []
        if not rel or '..' in str(raw).split('/') or any(p.startswith('.') for p in parts):
            skipped.append((raw, 'invalid path'))
            continue
        full = os.path.join(root, *parts)
        real_parent = os.path.realpath(os.path.dirname(full))
        if not (real_parent == root or real_parent.startswith(root + os.sep)):
            skipped.append((raw, 'outside the media folder'))
            continue
        if rel in referenced:
            skipped.append((raw, 'now referenced by a record'))
            continue
        if os.path.islink(full) or not os.path.isfile(full):
            skipped.append((raw, 'not a regular file'))
            continue
        size = os.path.getsize(full)
        try:
            os.remove(full)
        except OSError:
            logger.exception('Orphan removal failed: %s', rel)
            skipped.append((raw, 'could not be deleted'))
            continue
        removed.append(rel)
        freed += size
    cache.delete(ORPHAN_CACHE_KEY)
    _audit(acting_user, 'media_orphan_delete', f'{len(removed)} orphan file(s)',
           {'count': len(removed), 'bytes': freed, 'skipped': [f'{p}: {why}' for p, why in skipped][:100],
            'paths': removed})
    return {'removed': removed, 'skipped': skipped, 'bytes': freed}
