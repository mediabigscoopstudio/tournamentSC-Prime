"""Admin Storage & cleanup: permissions, safety rules, deletion, orphans, audit."""
import datetime
import json
import os
import shutil
import tempfile
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import models as dj_models
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, OrganizerProfile
from content.models import Content, ContentMedia
from dash import storage
from dash.models import MediaAsset, MediaIndex, News
from support.models import SupportAttachment, SupportTicket
from tournaments import constants as C
from tournaments.models import Highlight, HighlightImage, Sport, Team, Tournament

User = get_user_model()


def blob(n=100):
    return ContentFile(b'x' * n)


class StorageTestCase(TestCase):
    """A throw-away MEDIA_ROOT per test and a handful of shared fixtures."""

    def setUp(self):
        cache.clear()                    # the orphan summary is cached; never leak it between tests
        self.root = tempfile.mkdtemp(prefix='media-test-')
        self.outside = tempfile.mkdtemp(prefix='outside-test-')
        override = override_settings(MEDIA_ROOT=self.root)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.outside, ignore_errors=True)

        self.master = User.objects.create_superuser(email='master@example.com', password='pw12345678',
                                                    username='master')
        self.staff = User.objects.create_user(email='staff@example.com', password='pw12345678',
                                              username='staff', is_staff=True)
        self.player = User.objects.create_user(email='player@example.com', password='pw12345678',
                                               username='player', first_name='Pat', last_name='Player')
        self.organizer_user = User.objects.create_user(email='org@example.com', password='pw12345678',
                                                       username='org')
        self.organizer = OrganizerProfile.objects.create(user=self.organizer_user,
                                                         organization_name='Org', is_approved=True)
        self.sport, _ = Sport.objects.get_or_create(
            slug='chess', defaults={'name': 'Chess', 'icon': '♟️', 'format_type': 'INDIVIDUAL',
                                    'default_format': C.FORMAT_ROUND_ROBIN})

    # -- builders --------------------------------------------------------
    def path(self, name):
        return os.path.join(self.root, name)

    def post(self, *, live=True, media='a.mp4', size=100, **kw):
        c = Content.objects.create(creator=self.player, title=kw.pop('title', 'A post'),
                                   is_published=live, **kw)
        if media:
            c.media_file.save(media, blob(size))
        return c

    def tournament(self, status='DRAFT', **kw):
        return Tournament.objects.create(name=kw.pop('name', 'Open'), sport=self.sport,
                                         organizer=self.organizer, format=C.FORMAT_ROUND_ROBIN,
                                         status=status, start_date=datetime.date(2026, 9, 1),
                                         end_date=datetime.date(2026, 9, 2), **kw)

    def highlight(self, published=True):
        t = self.tournament(status='PUBLISHED')
        return Highlight.objects.create(tournament=t, title='Big win',
                                        published_at=timezone.now() if published else None)

    def exists(self, name):
        return os.path.exists(self.path(name))


# ======================================================================
# The registry
# ======================================================================
class RegistryTests(StorageTestCase):
    def test_registry_covers_every_upload_field_in_the_project(self):
        found = set()
        for model in apps.get_models():
            for f in model._meta.get_fields():
                if isinstance(f, dj_models.FileField):          # ImageField subclasses FileField
                    found.add((model._meta.label, f.name))
        registered = {(s.model.replace('.', '.'), s.field) for s in storage.SOURCES.values()}
        registered = {(apps.get_model(m)._meta.label, f) for m, f in registered}
        self.assertEqual(found, registered,
                         'A FileField/ImageField is missing from dash.storage.SOURCES (or vice versa). '
                         'An unregistered upload field would be seen as an orphan on disk.')

    def test_human_bytes(self):
        self.assertEqual(storage.human_bytes(0), '0 B')
        self.assertEqual(storage.human_bytes(1536), '1.5 KB')
        self.assertEqual(storage.human_bytes(5 * 1024 * 1024), '5.0 MB')


# ======================================================================
# Who can do what
# ======================================================================
class PermissionTests(StorageTestCase):
    GET_URLS = ['dash_storage', 'dash_storage_files', 'dash_storage_orphans']
    POST_URLS = ['dash_storage_rescan', 'dash_storage_preview', 'dash_storage_confirm', 'dash_storage_orphans']

    def test_master_can_open_every_screen(self):
        self.client.force_login(self.master)
        for name in self.GET_URLS:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def test_anonymous_is_sent_to_the_admin_login(self):
        for name in self.GET_URLS:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, name)
            self.assertIn('/dashboard/login', resp['Location'])
        for name in self.POST_URLS:
            self.assertEqual(self.client.post(reverse(name)).status_code, 302, name)

    def test_staff_who_is_not_super_and_players_get_403_everywhere(self):
        for who in (self.staff, self.player, self.organizer_user):
            self.client.force_login(who)
            for name in self.GET_URLS:
                self.assertEqual(self.client.get(reverse(name)).status_code, 403, f'{who} GET {name}')
            for name in self.POST_URLS:
                self.assertEqual(self.client.post(reverse(name), {'refs': 'post_main:1'}).status_code, 403,
                                 f'{who} POST {name}')

    def test_suspended_master_is_refused(self):
        self.master.is_suspended = True
        self.master.save()
        self.client.force_login(self.master)
        # The app's middleware logs suspended accounts out (redirect); either way they never get in.
        self.assertIn(self.client.get(reverse('dash_storage')).status_code, (302, 403))

    def test_posts_require_a_csrf_token(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.master)
        for name in ('dash_storage_preview', 'dash_storage_confirm', 'dash_storage_rescan'):
            self.assertEqual(c.post(reverse(name), {'refs': 'post_main:1'}).status_code, 403, name)

    def test_get_has_no_side_effects(self):
        post = self.post()
        self.client.force_login(self.master)
        for name in ('dash_storage_preview', 'dash_storage_confirm', 'dash_storage_rescan'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 405, name)
        self.client.get(reverse('dash_storage_files'))
        self.client.get(reverse('dash_storage_orphans'))
        post.refresh_from_db()
        self.assertTrue(post.media_file)
        self.assertEqual(AuditLog.objects.filter(action__startswith='media_').count(), 0)
        self.assertFalse(MediaIndex.objects.exists())          # browsing never builds the index

    def test_storage_link_in_nav_only_for_super_admin(self):
        self.client.force_login(self.master)
        self.assertContains(self.client.get(reverse('dash_storage')), '/dashboard/storage/')


# ======================================================================
# Hard blocks
# ======================================================================
class HardBlockTests(StorageTestCase):
    def test_only_media_of_a_live_post_is_blocked(self):
        post = self.post(live=True)
        plan = storage.plan_delete([f'post_main:{post.pk}'])
        self.assertEqual([b['code'] for b in plan['blocks']], ['ONLY_MEDIA_OF_LIVE'])
        self.assertFalse(plan['ok'])

        result = storage.delete_media([f'post_main:{post.pk}'], self.master,
                                      confirmed_warnings={'LIVE_CONTENT'})
        self.assertTrue(result.refused)
        post.refresh_from_db()
        self.assertTrue(post.media_file)
        self.assertTrue(self.exists(post.media_file.name))

    def test_a_block_cannot_be_overridden_by_ticking_everything(self):
        post = self.post(live=True)
        result = storage.delete_media([f'post_main:{post.pk}'], self.master,
                                      confirmed_warnings=set(storage.WARNINGS))
        self.assertTrue(result.refused)
        self.assertTrue(self.exists(post.media_file.name))

    def test_the_same_media_on_an_unpublished_post_is_allowed(self):
        post = self.post(live=False)
        plan = storage.plan_delete([f'post_main:{post.pk}'])
        self.assertTrue(plan['ok'])

    def test_a_live_post_with_other_media_may_lose_one(self):
        post = self.post(live=True, media='')
        a = ContentMedia.objects.create(content=post, media_file=ContentFile(b'1', 'one.jpg'))
        ContentMedia.objects.create(content=post, media_file=ContentFile(b'2', 'two.jpg'))
        plan = storage.plan_delete([f'post_item:{a.pk}'])
        self.assertTrue(plan['ok'])
        self.assertEqual([w['code'] for w in plan['warnings']], ['LIVE_CONTENT'])

    def test_selecting_every_item_of_a_live_post_is_blocked(self):
        post = self.post(live=True, media='')
        items = [ContentMedia.objects.create(content=post, media_file=ContentFile(b'1', f'{i}.jpg'))
                 for i in range(2)]
        plan = storage.plan_delete([f'post_item:{i.pk}' for i in items])
        self.assertEqual({b['code'] for b in plan['blocks']}, {'ONLY_MEDIA_OF_LIVE'})
        self.assertEqual(len(plan['blocks']), 2)

    def test_a_live_post_with_a_youtube_link_is_not_empty_without_its_file(self):
        post = self.post(live=True, youtube_url='https://youtu.be/abc')
        self.assertTrue(storage.plan_delete([f'post_main:{post.pk}'])['ok'])

    def test_last_photo_of_a_published_highlight_is_blocked_unpublished_is_not(self):
        live, draft = self.highlight(published=True), self.highlight(published=False)
        for h in (live, draft):
            h.image.save('cover.jpg', blob())
        self.assertFalse(storage.plan_delete([f'highlight_cover:{live.pk}'])['ok'])
        self.assertTrue(storage.plan_delete([f'highlight_cover:{draft.pk}'])['ok'])

    def test_path_outside_the_media_root_is_blocked(self):
        secret = os.path.join(self.outside, 'secret.txt')
        with open(secret, 'w') as fh:
            fh.write('do not delete')
        for bad in ('../' + os.path.basename(self.outside) + '/secret.txt', secret, 'a/../../x.txt'):
            post = self.post(live=False, media='')
            Content.objects.filter(pk=post.pk).update(media_file=bad)
            plan = storage.plan_delete([f'post_main:{post.pk}'])
            self.assertEqual([b['code'] for b in plan['blocks']], ['PATH_OUTSIDE_ROOT'], bad)
            result = storage.delete_media([f'post_main:{post.pk}'], self.master)
            self.assertTrue(result.refused, bad)
            self.assertTrue(os.path.exists(secret), bad)

    def test_a_symlink_that_escapes_the_root_is_blocked(self):
        secret = os.path.join(self.outside, 'secret.txt')
        with open(secret, 'w') as fh:
            fh.write('do not delete')
        os.symlink(secret, self.path('sneaky.mp4'))
        post = self.post(live=False, media='')
        Content.objects.filter(pk=post.pk).update(media_file='sneaky.mp4')
        plan = storage.plan_delete([f'post_main:{post.pk}'])
        self.assertEqual([b['code'] for b in plan['blocks']], ['PATH_OUTSIDE_ROOT'])
        self.assertTrue(storage.delete_media([f'post_main:{post.pk}'], self.master).refused)
        self.assertTrue(os.path.exists(secret))


# ======================================================================
# Warnings that need an explicit tick
# ======================================================================
class WarningTests(StorageTestCase):
    def attachment(self, status='OPEN'):
        ticket = SupportTicket.objects.create(user=self.player, role='PLAYER', name='Pat', email='p@x.com',
                                              subject='Other', message='help', status=status)
        a = SupportAttachment(ticket=ticket)
        a.file.save('proof.pdf', blob())
        return a

    def test_support_attachments_need_their_own_confirmation(self):
        a = self.attachment(status='CLOSED')
        ref = [f'support_attachment:{a.pk}']
        self.assertEqual({w['code'] for w in storage.plan_delete(ref)['warnings']}, {'SUPPORT_ATTACHMENT'})
        self.assertTrue(storage.delete_media(ref, self.master).refused)
        self.assertTrue(SupportAttachment.objects.filter(pk=a.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            ok = storage.delete_media(ref, self.master, {'SUPPORT_ATTACHMENT'})
        self.assertFalse(ok.refused)
        self.assertFalse(SupportAttachment.objects.filter(pk=a.pk).exists())

    def test_an_open_ticket_needs_a_second_confirmation(self):
        a = self.attachment(status='OPEN')
        ref = [f'support_attachment:{a.pk}']
        self.assertEqual({w['code'] for w in storage.plan_delete(ref)['warnings']},
                         {'SUPPORT_ATTACHMENT', 'SUPPORT_TICKET_OPEN'})
        self.assertTrue(storage.delete_media(ref, self.master, {'SUPPORT_ATTACHMENT'}).refused)
        self.assertTrue(SupportAttachment.objects.filter(pk=a.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(storage.delete_media(ref, self.master,
                                                  {'SUPPORT_ATTACHMENT', 'SUPPORT_TICKET_OPEN'}).refused)

    def test_live_tournament_banner_needs_confirmation_and_keeps_the_tournament(self):
        t = self.tournament(status='ONGOING')
        t.banner_image.save('banner.jpg', blob())
        ref = [f'tournament_banner:{t.pk}']
        self.assertEqual([w['code'] for w in storage.plan_delete(ref)['warnings']], ['LIVE_CONTENT'])
        self.assertTrue(storage.delete_media(ref, self.master).refused)
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media(ref, self.master, {'LIVE_CONTENT'})
        t.refresh_from_db()
        self.assertFalse(t.banner_image)                      # field cleared...
        self.assertEqual(Tournament.objects.filter(pk=t.pk).count(), 1)     # ...tournament untouched

    def test_draft_tournament_banner_needs_no_confirmation(self):
        t = self.tournament(status='DRAFT')
        t.banner_image.save('banner.jpg', blob())
        self.assertEqual(storage.plan_delete([f'tournament_banner:{t.pk}'])['warnings'], [])

    def test_an_active_players_photo_needs_confirmation(self):
        profile = self.player.player_profile
        profile.profile_photo.save('me.jpg', blob())
        self.assertEqual([w['code'] for w in storage.plan_delete([f'player_photo:{profile.pk}'])['warnings']],
                         ['ACTIVE_PROFILE'])

    def test_an_unclaimed_profiles_photo_does_not(self):
        profile = self.player.player_profile
        profile.is_claimed = False
        profile.save()
        profile.profile_photo.save('me.jpg', blob())
        self.assertEqual(storage.plan_delete([f'player_photo:{profile.pk}'])['warnings'], [])


# ======================================================================
# Deleting
# ======================================================================
class DeleteTests(StorageTestCase):
    def test_deleting_a_post_file_clears_the_field_and_keeps_the_post(self):
        post = self.post(live=False, size=500)
        name = post.media_file.name
        with self.captureOnCommitCallbacks(execute=True):
            result = storage.delete_media([f'post_main:{post.pk}'], self.master)
        self.assertFalse(result.refused)
        post.refresh_from_db()
        self.assertFalse(post.media_file)
        self.assertFalse(self.exists(name))
        self.assertEqual((result.fields_cleared, result.rows_removed, result.files_removed, result.bytes_freed),
                         (1, 0, 1, 500))
        self.assertIn('freed 500 B', result.summary())

    def test_deleting_a_carousel_item_removes_its_row(self):
        post = self.post(live=False, media='')
        item = ContentMedia.objects.create(content=post, media_file=ContentFile(b'1', 'one.jpg'))
        name = item.media_file.name
        with self.captureOnCommitCallbacks(execute=True):
            result = storage.delete_media([f'post_item:{item.pk}'], self.master)
        self.assertEqual(result.rows_removed, 1)
        self.assertFalse(ContentMedia.objects.filter(pk=item.pk).exists())
        self.assertFalse(self.exists(name))

    def test_deleting_the_cover_promotes_the_next_gallery_photo(self):
        h = self.highlight(published=True)
        h.image.save('cover.jpg', blob())
        g2 = HighlightImage(highlight=h, order=2)
        g2.image.save('second.jpg', blob())
        g1 = HighlightImage(highlight=h, order=1)
        g1.image.save('first.jpg', blob())
        cover = h.image.name
        with self.captureOnCommitCallbacks(execute=True):
            result = storage.delete_media([f'highlight_cover:{h.pk}'], self.master, {'LIVE_CONTENT'})
        self.assertFalse(result.refused)
        h.refresh_from_db()
        self.assertEqual(h.image.name, g1.image.name)        # lowest `order` wins
        self.assertFalse(self.exists(cover))
        self.assertTrue(self.exists(g1.image.name) and self.exists(g2.image.name))

    def test_a_file_shared_with_a_record_that_stays_is_not_removed(self):
        h = self.highlight(published=False)
        h.image.save('cover.jpg', blob())
        g = HighlightImage.objects.create(highlight=h, image=h.image.name)       # same stored file
        plan = storage.plan_delete([f'highlight_gallery:{g.pk}'])
        self.assertEqual(plan['bytes'], 0)
        self.assertTrue(plan['items'][0].shared)
        with self.captureOnCommitCallbacks(execute=True):
            result = storage.delete_media([f'highlight_gallery:{g.pk}'], self.master)
        self.assertEqual((result.files_removed, result.kept_shared), (0, 1))
        self.assertTrue(self.exists(h.image.name))                               # cover still works
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media([f'highlight_cover:{h.pk}'], self.master)
        self.assertFalse(self.exists('highlights/cover.jpg'))                    # last reference gone

    def test_media_asset_with_an_external_link_keeps_its_row(self):
        asset = MediaAsset(title='Promo', kind='image', external_url='https://example.com/x')
        asset.file.save('promo.jpg', blob())
        plain = MediaAsset(title='Plain', kind='image')
        plain.file.save('plain.jpg', blob())
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media([f'library_asset:{asset.pk}', f'library_asset:{plain.pk}'], self.master)
        self.assertTrue(MediaAsset.objects.filter(pk=asset.pk).exists())
        self.assertFalse(MediaAsset.objects.filter(pk=plain.pk).exists())

    def test_files_are_removed_only_after_the_transaction_commits(self):
        post = self.post(live=False)
        name = post.media_file.name
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            storage.delete_media([f'post_main:{post.pk}'], self.master)
            self.assertTrue(self.exists(name), 'file must still be on disk before the commit')
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        self.assertFalse(self.exists(name))

    def test_a_disk_error_neither_raises_nor_rolls_back_and_is_reported(self):
        post = self.post(live=False)
        name = post.media_file.name
        with mock.patch('dash.storage._remove_file', side_effect=OSError('disk on fire')):
            with self.captureOnCommitCallbacks(execute=True):
                result = storage.delete_media([f'post_main:{post.pk}'], self.master)    # must not raise
        post.refresh_from_db()
        self.assertFalse(post.media_file)                       # the database change stands
        self.assertEqual(result.failures, [name])
        self.assertTrue(self.exists(name))                      # row removed, file removal failed
        self.assertEqual([o.path for o in storage.scan_orphan_files()], [name])      # ...so the orphan scan finds it

    def test_re_deleting_is_safe(self):
        post = self.post(live=False)
        ref = [f'post_main:{post.pk}']
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media(ref, self.master)
        with self.captureOnCommitCallbacks(execute=True):
            again = storage.delete_media(ref, self.master)
        self.assertFalse(again.refused)
        self.assertEqual((again.already_gone, again.files_removed, again.failures), (1, 0, []))

    def test_a_file_already_missing_on_disk_is_not_an_error(self):
        post = self.post(live=False)
        os.remove(self.path(post.media_file.name))
        with self.captureOnCommitCallbacks(execute=True):
            result = storage.delete_media([f'post_main:{post.pk}'], self.master)
        self.assertFalse(result.refused)
        self.assertEqual(result.failures, [])
        post.refresh_from_db()
        self.assertFalse(post.media_file)

    def test_unknown_and_garbage_selections_are_ignored_safely(self):
        plan = storage.plan_delete(['nonsense', 'post_main:abc', 'bogus:1', ''])
        self.assertEqual(plan['count'], 0)
        self.assertEqual(len(plan['invalid']), 3)

    def test_deleting_forgets_the_row_in_the_display_index(self):
        post = self.post(live=False)
        storage.rebuild_index()
        self.assertTrue(MediaIndex.objects.filter(source='post_main', object_id=post.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media([f'post_main:{post.pk}'], self.master)
        self.assertFalse(MediaIndex.objects.filter(source='post_main', object_id=post.pk).exists())

    def test_the_plan_is_recomputed_not_trusted(self):
        """Publishing a post between preview and confirm turns an allowed delete into a refused one."""
        post = self.post(live=False)
        ref = [f'post_main:{post.pk}']
        self.assertTrue(storage.plan_delete(ref)['ok'])            # what the preview showed
        Content.objects.filter(pk=post.pk).update(is_published=True)
        self.assertTrue(storage.delete_media(ref, self.master, {'LIVE_CONTENT'}).refused)
        self.assertTrue(self.exists(post.media_file.name))


# ======================================================================
# Orphans
# ======================================================================
class OrphanTests(StorageTestCase):
    def write(self, rel, data=b'junk'):
        full = self.path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'wb') as fh:
            fh.write(data)
        return full

    def test_scan_finds_a_stray_file_and_never_a_referenced_one(self):
        post = self.post(live=True)
        self.write('stray/leftover.bin', b'z' * 300)
        found = {o.path: o for o in storage.scan_orphan_files()}
        self.assertEqual(set(found), {'stray/leftover.bin'})
        self.assertEqual(found['stray/leftover.bin'].size, 300)
        self.assertNotIn(post.media_file.name, found)

    def test_scan_ignores_dotfiles_symlinks_and_everything_outside_the_root(self):
        self.write('.hidden')
        self.write('.cache/blob')
        self.write('ok/real.bin')
        outside_file = os.path.join(self.outside, 'elsewhere.bin')
        with open(outside_file, 'wb') as fh:
            fh.write(b'x')
        os.symlink(outside_file, self.path('ok/link-to-file.bin'))
        os.symlink(self.outside, self.path('ok/link-to-dir'))
        self.assertEqual([o.path for o in storage.scan_orphan_files()], ['ok/real.bin'])

    def test_scan_changes_nothing(self):
        full = self.write('stray/x.bin')
        storage.scan_orphan_files()
        self.assertTrue(os.path.exists(full))

    def test_delete_orphans_removes_only_unreferenced_files_inside_the_root(self):
        post = self.post(live=True)
        self.write('stray/a.bin', b'1' * 10)
        self.write('stray/b.bin', b'2' * 20)
        secret = os.path.join(self.outside, 'secret.txt')
        with open(secret, 'w') as fh:
            fh.write('keep')
        os.symlink(self.outside, self.path('portal'))
        result = storage.delete_orphan_files(
            ['stray/a.bin', post.media_file.name, '../' + os.path.basename(self.outside) + '/secret.txt',
             'portal/secret.txt', '.hidden', 'stray/missing.bin'], self.master)
        self.assertEqual(result['removed'], ['stray/a.bin'])
        self.assertEqual(result['bytes'], 10)
        self.assertEqual(len(result['skipped']), 5)
        self.assertFalse(self.exists('stray/a.bin'))
        self.assertTrue(self.exists('stray/b.bin'))                    # not asked for
        self.assertTrue(self.exists(post.media_file.name))             # referenced: refused
        self.assertTrue(os.path.exists(secret))                        # outside the root: refused

    def test_a_file_that_gains_a_reference_before_deletion_is_kept(self):
        self.write('late/claimed.bin')
        Content.objects.create(creator=self.player, media_file='late/claimed.bin')   # referenced meanwhile
        result = storage.delete_orphan_files(['late/claimed.bin'], self.master)
        self.assertEqual(result['removed'], [])
        self.assertTrue(self.exists('late/claimed.bin'))

    def test_orphan_deletion_writes_one_audit_row(self):
        self.write('stray/a.bin')
        self.write('stray/b.bin')
        storage.delete_orphan_files(['stray/a.bin', 'stray/b.bin'], self.master)
        rows = AuditLog.objects.filter(action='media_orphan_delete')
        self.assertEqual(rows.count(), 1)
        detail = json.loads(rows[0].detail)
        self.assertEqual((detail['count'], sorted(detail['paths'])), (2, ['stray/a.bin', 'stray/b.bin']))

    def test_orphan_page_requires_typed_delete(self):
        self.write('stray/a.bin')
        self.client.force_login(self.master)
        self.client.post(reverse('dash_storage_orphans'), {'all': '1', 'confirm_text': 'delete'})
        self.assertTrue(self.exists('stray/a.bin'))
        self.client.post(reverse('dash_storage_orphans'), {'all': '1', 'confirm_text': 'DELETE'})
        self.assertFalse(self.exists('stray/a.bin'))

    def test_orphan_page_shows_a_modified_date_and_overview_says_when_it_was_scanned(self):
        self.write('stray/a.bin', b'1' * 2048)
        self.client.force_login(self.master)
        page = self.client.get(reverse('dash_storage_orphans'))
        self.assertContains(page, timezone.now().strftime('%d %b %Y'))
        self.post(live=False)
        storage.rebuild_index()
        overview = self.client.get(reverse('dash_storage'))
        self.assertContains(overview, 'Orphan files on disk')
        self.assertContains(overview, 'scanned ')
        self.assertEqual(overview.context['orphans']['count'], 1)

    def test_s3_style_storage_reports_not_supported(self):
        with mock.patch('dash.storage.default_storage', object()):
            with self.assertRaises(storage.StorageNotSupported):
                storage.scan_orphan_files()
        self.client.force_login(self.master)
        with mock.patch('dash.storage.default_storage', object()):
            resp = self.client.get(reverse('dash_storage_orphans'))
        self.assertContains(resp, 'not available')


# ======================================================================
# Audit
# ======================================================================
class AuditTests(StorageTestCase):
    def test_success_writes_exactly_one_audit_row_with_the_details(self):
        a, b = self.post(live=False, title='one'), self.post(live=False, title='two', media='b.mp4')
        refs = [f'post_main:{a.pk}', f'post_main:{b.pk}']
        with self.captureOnCommitCallbacks(execute=True):
            storage.delete_media(refs, self.master)
        rows = AuditLog.objects.filter(action='media_delete')
        self.assertEqual(rows.count(), 1)
        row = rows[0]
        self.assertEqual(row.actor, self.master)
        detail = json.loads(row.detail)
        self.assertEqual(detail['count'], 2)
        self.assertEqual(sorted(detail['refs']), sorted(refs))
        self.assertEqual(len(detail['paths']), 2)

    def test_refusal_is_audited_too(self):
        post = self.post(live=True)
        storage.delete_media([f'post_main:{post.pk}'], self.master)
        rows = AuditLog.objects.filter(action='media_delete_refused')
        self.assertEqual(rows.count(), 1)
        detail = json.loads(rows[0].detail)
        self.assertTrue(detail['refused'])
        self.assertIn(f'ONLY_MEDIA_OF_LIVE:post_main:{post.pk}', detail['blocks'])
        self.assertEqual(AuditLog.objects.filter(action='media_delete').count(), 0)

    def test_a_large_batch_still_makes_a_single_bounded_row(self):
        posts = [self.post(live=False, title=str(i), media=f'm{i}.mp4', size=1) for i in range(30)]
        with mock.patch('dash.storage.AUDIT_PATH_LIMIT', 10):
            with self.captureOnCommitCallbacks(execute=True):
                storage.delete_media([f'post_main:{p.pk}' for p in posts], self.master)
        rows = AuditLog.objects.filter(action='media_delete')
        self.assertEqual(rows.count(), 1)
        detail = json.loads(rows[0].detail)
        self.assertEqual((len(detail['paths']), detail['paths_not_listed'], detail['count']), (10, 20, 30))


# ======================================================================
# The screens
# ======================================================================
class ScreenFlowTests(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.master)

    def test_preview_deletes_nothing_and_shows_the_plan(self):
        post = self.post(live=False, size=2048)
        resp = self.client.post(reverse('dash_storage_preview'), {'refs': [f'post_main:{post.pk}']})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Confirm deletion')
        self.assertContains(resp, 'a.mp4')
        post.refresh_from_db()
        self.assertTrue(post.media_file)
        self.assertTrue(self.exists(post.media_file.name))
        self.assertEqual(AuditLog.objects.filter(action__startswith='media_').count(), 0)

    def test_preview_with_nothing_selected_goes_back_to_the_table(self):
        resp = self.client.post(reverse('dash_storage_preview'), {})
        self.assertRedirects(resp, reverse('dash_storage_files'), fetch_redirect_response=False)

    def test_preview_of_a_blocked_item_disables_the_button(self):
        post = self.post(live=True)
        resp = self.client.post(reverse('dash_storage_preview'), {'refs': [f'post_main:{post.pk}']})
        self.assertContains(resp, 'Blocked')
        self.assertContains(resp, 'data-blocked="1"')

    def test_confirm_without_typing_delete_does_nothing_but_is_audited(self):
        post = self.post(live=False)
        resp = self.client.post(reverse('dash_storage_confirm'),
                                {'refs_blob': f'post_main:{post.pk}', 'confirm_text': 'delete'})
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(self.exists(post.media_file.name))
        self.assertEqual(AuditLog.objects.filter(action='media_delete_refused').count(), 1)

    def test_confirm_deletes_and_reports(self):
        post = self.post(live=False, size=1024)
        name = post.media_file.name
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(reverse('dash_storage_confirm'),
                                    {'refs_blob': f'post_main:{post.pk}', 'confirm_text': 'DELETE'}, follow=True)
        self.assertContains(resp, 'Deleted 1 file(s)')
        self.assertFalse(self.exists(name))

    def test_confirm_still_refuses_a_block_even_with_the_right_word(self):
        post = self.post(live=True)
        resp = self.client.post(reverse('dash_storage_confirm'),
                                {'refs_blob': f'post_main:{post.pk}', 'confirm_text': 'DELETE',
                                 'ack': list(storage.WARNINGS)})
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(self.exists(post.media_file.name))

    def test_confirm_refuses_a_warning_that_was_not_ticked(self):
        t = self.tournament(status='ONGOING')
        t.banner_image.save('banner.jpg', blob())
        resp = self.client.post(reverse('dash_storage_confirm'),
                                {'refs_blob': f'tournament_banner:{t.pk}', 'confirm_text': 'DELETE'})
        self.assertEqual(resp.status_code, 400)
        t.refresh_from_db()
        self.assertTrue(t.banner_image)

    def test_select_all_matching_is_resolved_on_the_server(self):
        keep = [self.post(live=False, title=f'p{i}', media=f'k{i}.mp4', size=5) for i in range(3)]
        big = self.post(live=False, title='big', media='big.mp4', size=5000)
        storage.rebuild_index()
        resp = self.client.post(reverse('dash_storage_preview'), {'select_matching': '1', 'min_mb': '0.001'})
        self.assertContains(resp, 'big.mp4')
        plan_refs = resp.context['refs_blob'].split(',')
        self.assertEqual(plan_refs, [f'post_main:{big.pk}'])
        self.assertNotIn(f'post_main:{keep[0].pk}', plan_refs)

    def test_select_all_matching_refuses_an_unreasonably_large_match(self):
        self.post(live=False)
        storage.rebuild_index()
        with mock.patch('dash.storage.MAX_SELECTION', 0):
            resp = self.client.post(reverse('dash_storage_preview'), {'select_matching': '1'}, follow=True)
        self.assertContains(resp, 'Narrow it first')

    def test_rescan_builds_the_index(self):
        self.post(live=False)
        self.assertFalse(MediaIndex.objects.exists())
        self.client.post(reverse('dash_storage_rescan'))
        self.assertEqual(MediaIndex.objects.count(), 1)


# ======================================================================
# The table: filters, sorting, and not stat-ing the world
# ======================================================================
class TableTests(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.master)

    def refs(self, resp):
        return [r['row'].object_id for r in resp.context['rows']]

    def test_default_sort_is_largest_first(self):
        small = self.post(live=False, media='s.mp4', size=10)
        large = self.post(live=False, media='l.mp4', size=900)
        mid = self.post(live=False, media='m.mp4', size=300)
        storage.rebuild_index()
        self.assertEqual(self.refs(self.client.get(reverse('dash_storage_files'))),
                         [large.pk, mid.pk, small.pk])

    def test_filters(self):
        live = self.post(live=True, title='Live one', media='live.mp4', size=50)
        old = self.post(live=False, title='Old draft', media='old.mp4', size=2_000_000)
        Content.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(days=90))
        t = self.tournament(status='DRAFT', name='Cup')
        t.banner_image.save('banner.jpg', blob(20))
        gone = self.post(live=False, title='Gone file', media='gone.mp4')
        os.remove(self.path(gone.media_file.name))
        storage.rebuild_index()
        url = reverse('dash_storage_files')

        def ids(**params):
            return set(self.refs(self.client.get(url, params)))

        self.assertEqual(ids(scope='live'), {live.pk})
        self.assertEqual(ids(kind='tournament'), {t.pk})
        self.assertEqual(ids(min_mb='1'), {old.pk})
        self.assertEqual(ids(older_days='30'), {old.pk})
        self.assertEqual(ids(orphans='1'), {gone.pk})
        self.assertEqual(ids(q='old draft'), {old.pk})
        self.assertEqual(ids(q='banner.jpg'), {t.pk})
        self.assertEqual(ids(status='Published'), {live.pk})
        self.assertEqual(ids(owner='pat player', kind='post'), {live.pk, old.pk, gone.pk})

    def test_live_context_tags_reflect_the_current_state(self):
        post = self.post(live=True)
        storage.rebuild_index()
        Content.objects.filter(pk=post.pk).update(is_published=False)       # index now stale
        resp = self.client.get(reverse('dash_storage_files'))
        codes = {c for c, _l, _cls in resp.context['rows'][0]['tags']}
        self.assertIn('NOT_LIVE', codes)                                    # shown from live data, not the snapshot

    def test_missing_file_is_tagged(self):
        post = self.post(live=False)
        os.remove(self.path(post.media_file.name))
        storage.rebuild_index()
        codes = {c for c, _l, _cls in self.client.get(reverse('dash_storage_files')).context['rows'][0]['tags']}
        self.assertIn('ORPHAN_DB', codes)

    def test_support_attachments_are_never_thumbnailed(self):
        ticket = SupportTicket.objects.create(user=self.player, role='PLAYER', name='P', email='p@x.com',
                                              subject='Other', message='m')
        a = SupportAttachment(ticket=ticket)
        a.file.save('id-card.jpg', blob())
        storage.rebuild_index()
        resp = self.client.get(reverse('dash_storage_files'))
        self.assertNotContains(resp, '<img class="sthumb"')
        self.assertContains(resp, '🔒')

    def test_a_page_stats_only_its_own_files_and_does_not_query_per_row(self):
        for i in range(120):
            self.post(live=False, media=f'f{i}.mp4', size=1, title=f't{i}')
        storage.rebuild_index()
        url = reverse('dash_storage_files')

        with mock.patch('dash.storage.file_size', wraps=storage.file_size) as stat:
            with CaptureQueriesContext(connection) as many:
                resp = self.client.get(url)
        self.assertEqual(len(resp.context['rows']), 50)
        self.assertLessEqual(stat.call_count, 50)                           # 50 visible, not 120

        with mock.patch('dash.storage.file_size', wraps=storage.file_size) as stat_few:
            with CaptureQueriesContext(connection) as few:
                self.client.get(url, {'min_mb': '0', 'q': 'f1', 'page': 1})
        self.assertLessEqual(stat_few.call_count, 50)
        # No N+1: a 50-row page costs about the same number of queries as a 5-row page.
        small = self.client.get(url, {'q': 'f10'}).context['rows']
        with CaptureQueriesContext(connection) as tiny:
            self.client.get(url, {'q': 'f10'})
        self.assertLessEqual(len(many) - len(tiny), 4, (len(many), len(tiny), len(small)))

    def test_pagination(self):
        for i in range(55):
            self.post(live=False, media=f'f{i}.mp4', size=1, title=f't{i}')
        storage.rebuild_index()
        page2 = self.client.get(reverse('dash_storage_files'), {'page': 2})
        self.assertEqual(len(page2.context['rows']), 5)

    def test_overview_totals_come_from_the_index(self):
        self.post(live=False, media='a.mp4', size=1000)
        t = self.tournament()
        t.banner_image.save('b.jpg', blob(500))
        storage.rebuild_index()
        data = self.client.get(reverse('dash_storage')).context['data']
        self.assertEqual((data['total_files'], data['total_bytes']), (2, 1500))
        by_kind = {k['kind']: k for k in data['kinds']}
        self.assertEqual((by_kind['post']['n'], by_kind['post']['bytes']), (1, 1000))
        self.assertEqual(by_kind['tournament']['bytes'], 500)

    def test_scan_media_command(self):
        from django.core.management import call_command
        from io import StringIO
        self.post(live=False)
        out = StringIO()
        call_command('scan_media', stdout=out)
        self.assertIn('Indexed 1 file', out.getvalue())


class RealCommitTests(TransactionTestCase):
    """Without a wrapping test transaction, `on_commit` fires exactly as it does in production:
    the moment the deletion's own transaction commits — so the result is complete on return."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='media-commit-')
        override = override_settings(MEDIA_ROOT=self.root)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.master = User.objects.create_superuser(email='m@example.com', password='pw12345678', username='m')

    def test_the_file_goes_when_the_transaction_commits_and_the_result_is_complete(self):
        post = Content.objects.create(creator=self.master, is_published=False)
        post.media_file.save('a.mp4', ContentFile(b'x' * 2048))
        name = post.media_file.name
        result = storage.delete_media([f'post_main:{post.pk}'], self.master)
        self.assertFalse(os.path.exists(os.path.join(self.root, name)))
        self.assertEqual((result.files_removed, result.bytes_freed), (1, 2048))
        self.assertEqual(result.summary(), 'Deleted 1 file(s), freed 2.0 KB.')

    def test_a_disk_failure_after_commit_is_reported_not_raised(self):
        post = Content.objects.create(creator=self.master, is_published=False)
        post.media_file.save('a.mp4', ContentFile(b'x'))
        with mock.patch('dash.storage._remove_file', side_effect=OSError('nope')):
            result = storage.delete_media([f'post_main:{post.pk}'], self.master)
        self.assertEqual(result.failures, [post.media_file.name])
        post.refresh_from_db()
        self.assertFalse(post.media_file)
