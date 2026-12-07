"""Views for the admin Storage & cleanup screen.

Deliberately thin: input handling and rendering only. Every rule about what may
be deleted lives in `dash.storage`. Master-only (super administrator) like the
other destructive controls: an anonymous visitor is sent to the admin login, any
signed-in non-superuser gets a 403. Every state change is a CSRF-protected POST;
no GET has side effects.
"""
import re
from functools import wraps

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Sum
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.decorators import superadmin_required

from . import storage
from .views import _base_ctx

PAGE_SIZE = 50
ORPHAN_ROWS_SHOWN = 200
TAG_CLASS = {'ORPHAN_DB': 'badge-cancelled', 'LIVE': 'badge-live', 'NOT_LIVE': 'badge-draft',
             'OWNER_SUSPENDED': 'badge-warning', 'SHARED': 'badge-info', 'SENSITIVE': 'badge-warning'}
IMAGE_EXT = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'bmp', 'svg'}
VIDEO_EXT = {'mp4', 'mov', 'webm', 'm4v', 'avi', 'mkv', 'ogv'}


def master_required(view):
    """Super administrator, signed in, not suspended."""
    @wraps(view)
    def inner(request, *args, **kwargs):
        if request.user.is_suspended or not request.user.is_staff:
            raise PermissionDenied('Super administrator access required.')
        return view(request, *args, **kwargs)
    return superadmin_required(inner)


def _ctx(request, **extra):
    ctx = _base_ctx(request, 'storage')
    ctx.update(extra)
    return ctx


def _safe_next(request, fallback='dash_storage'):
    nxt = request.POST.get('next') or ''
    return nxt if nxt.startswith('/dashboard/storage/') and not nxt.startswith('//') else None or fallback


def _file_kind(name):
    ext = (name or '').rsplit('.', 1)[-1].lower()
    return 'image' if ext in IMAGE_EXT else 'video' if ext in VIDEO_EXT else 'file'


# ----------------------------------------------------------------------
# Overview
# ----------------------------------------------------------------------
@master_required
@require_GET
def storage_overview(request):
    data = storage.overview()
    return render(request, 'dash/storage_overview.html', _ctx(
        request, data=data, human_total=storage.human_bytes(data['total_bytes']),
        kinds=[dict(k, human=storage.human_bytes(k['bytes'])) for k in data['kinds']],
        orphans=data['orphans'],
        orphan_human=storage.human_bytes(data['orphans']['bytes']) if data['orphans'] else ''))


@master_required
@require_POST
def storage_rescan(request):
    result = storage.rebuild_index()
    messages.success(request, f"Scanned {result['files']} file(s) — {storage.human_bytes(result['bytes'])} in use"
                              f"{', ' + str(result['missing']) + ' missing from storage' if result['missing'] else ''}.")
    return redirect(_safe_next(request))


# ----------------------------------------------------------------------
# The media table
# ----------------------------------------------------------------------
@master_required
@require_GET
def storage_files(request):
    filters = storage.Filters.from_params(request.GET)
    qs = filters.queryset()
    page = Paginator(qs, PAGE_SIZE).get_page(request.GET.get('page'))
    total = page.paginator.count
    matching_bytes = qs.aggregate(b=Sum('size'))['b'] or 0

    rows = storage.decorate_page(list(page.object_list))      # live state for these <= 50 rows only
    for r in rows:
        name = r.get('name') or r['row'].path
        r['file_kind'] = _file_kind(name)
        r['sensitive'] = r['src'].kind == 'support'
        if r.get('name'):
            try:
                r['url'] = r['src'].storage().url(name)
            except Exception:
                r['url'] = ''
        r['size_human'] = storage.human_bytes(r['size']) if r['size'] is not None else '—'
        r['tags'] = [(code, label, TAG_CLASS.get(code, 'badge-draft')) for code, label in r['tags']]

    params = filters.as_params()
    qs_no_page = '&'.join(f'{k}={v}' for k, v in params.items())
    return render(request, 'dash/storage_files.html', _ctx(
        request, rows=rows, page=page, filters=filters, total=total,
        matching_human=storage.human_bytes(matching_bytes), kinds=storage.KIND_LABELS.items(),
        statuses=storage.statuses(), qs_no_page=qs_no_page, filter_params=params.items(),
        max_selection=storage.MAX_SELECTION, indexed=storage.MediaIndex.objects.exists()))


# ----------------------------------------------------------------------
# Delete: preview -> confirm
# ----------------------------------------------------------------------
def _confirm_page(request, refs, error=''):
    plan = storage.plan_delete(refs)
    return render(request, 'dash/storage_confirm.html', _ctx(
        request, plan=plan, refs_blob=','.join(refs), preview=plan['items'][:20],
        more=max(plan['count'] - 20, 0), bytes_human=storage.human_bytes(plan['bytes']),
        warnings=plan['warnings'], error=error), status=400 if error else 200)


@master_required
@require_POST
def storage_delete_preview(request):
    """Dry run only — shows exactly what would happen. Deletes nothing."""
    if request.POST.get('select_matching') == '1':
        try:
            refs = storage.resolve_filter_refs(storage.Filters.from_params(request.POST))
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect('dash_storage_files')
    else:
        refs = request.POST.getlist('refs')
    if not refs:
        messages.error(request, 'Select at least one file first.')
        return redirect('dash_storage_files')
    return _confirm_page(request, refs)


@master_required
@require_POST
def storage_delete_confirm(request):
    refs = [r.strip() for r in re.split(r'[,\s]+', request.POST.get('refs_blob') or '') if r.strip()]
    if not refs:
        messages.error(request, 'Nothing was selected.')
        return redirect('dash_storage_files')

    if (request.POST.get('confirm_text') or '').strip() != 'DELETE':
        storage.record_refusal(request.user, refs, 'Typed confirmation (DELETE) missing or wrong.')
        return _confirm_page(request, refs, error='Type DELETE exactly to confirm.')

    result = storage.delete_media(refs, request.user, confirmed_warnings=request.POST.getlist('ack'))
    if result.refused:
        return _confirm_page(request, refs, error=result.reason)

    messages.success(request, result.summary())
    if result.failures:
        messages.warning(
            request, f'{len(result.failures)} file(s): row removed, file removal failed — they will appear '
                     f'in the next orphan scan so you can retry.')
    return redirect('dash_storage_files')


# ----------------------------------------------------------------------
# Disk-only orphans
# ----------------------------------------------------------------------
@master_required
@require_http_methods(['GET', 'POST'])
def storage_orphans(request):
    try:
        orphans = storage.scan_orphan_files()
    except storage.StorageNotSupported as exc:
        return render(request, 'dash/storage_orphans.html', _ctx(request, unsupported=str(exc)))

    if request.method == 'POST':
        if (request.POST.get('confirm_text') or '').strip() != 'DELETE':
            messages.error(request, 'Type DELETE exactly to confirm.')
            return redirect('dash_storage_orphans')
        paths = [o.path for o in orphans] if request.POST.get('all') == '1' else request.POST.getlist('paths')
        if not paths:
            messages.error(request, 'Select at least one file first.')
            return redirect('dash_storage_orphans')
        result = storage.delete_orphan_files(paths, request.user)
        messages.success(request, f"Deleted {len(result['removed'])} orphan file(s), freed "
                                  f"{storage.human_bytes(result['bytes'])}.")
        if result['skipped']:
            messages.warning(request, f"{len(result['skipped'])} file(s) were skipped "
                                      f"(e.g. {result['skipped'][0][0]}: {result['skipped'][0][1]}).")
        return redirect('dash_storage_orphans')

    shown = [{'o': o, 'human': storage.human_bytes(o.size), 'kind': _file_kind(o.path)}
             for o in orphans[:ORPHAN_ROWS_SHOWN]]
    return render(request, 'dash/storage_orphans.html', _ctx(
        request, orphans=shown, total=len(orphans), hidden=max(len(orphans) - ORPHAN_ROWS_SHOWN, 0),
        total_human=storage.human_bytes(sum(o.size for o in orphans))))
