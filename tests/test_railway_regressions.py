"""Regressions for intro prompts and Telegram sticker-backup recovery."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

for key, value in {'API_ID': '1234567', 'API_HASH': 'dummy',
                   'BOT_TOKEN': '12345:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
                   'ADMIN_IDS': '1', 'STICKER_ADMIN_IDS': '1', 'LOG_TO_FILE': '0'}.items():
    os.environ.setdefault(key, value)
import main
from pyrogram.enums import ParseMode
from pyrogram.errors import PeerIdInvalid


class IntroPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_editor_prompt_is_plain_copyable_text_and_sets_pending(self):
        callback = SimpleNamespace(data='intro:edit:custom', from_user=SimpleNamespace(id=22),
                                   message=SimpleNamespace(chat=SimpleNamespace(id=22), reply_text=AsyncMock()),
                                   answer=AsyncMock())
        with patch.dict(main.INTRO_EDIT_PENDING, {}, clear=True), \
             patch.object(main, 'ui_has_other_text_prompt', return_value=False):
            await main.callback_handler(None, callback)
            args, kwargs = callback.message.reply_text.await_args
            self.assertEqual(kwargs['parse_mode'], ParseMode.DISABLED)
            self.assertIn('<intro size="48"', args[0])
            self.assertIn('<span size="72" color="#FFCC00">Title</span>', args[0])
            self.assertNotIn('```', args[0])
            self.assertEqual(main.INTRO_EDIT_PENDING[22], 'custom')
            callback.answer.assert_awaited_once()
            with patch.object(main, '_orig_send_message', new=AsyncMock()) as send:
                await main._styled_send_message(None, 22, args[0], parse_mode=ParseMode.DISABLED)
                self.assertEqual(send.await_args.args[2], args[0])

    async def test_failed_prompt_does_not_leave_pending_entry(self):
        callback = SimpleNamespace(data='intro:edit:custom', from_user=SimpleNamespace(id=22),
                                   message=SimpleNamespace(chat=SimpleNamespace(id=22),
                                                           reply_text=AsyncMock(side_effect=RuntimeError('failed'))),
                                   answer=AsyncMock())
        with patch.dict(main.INTRO_EDIT_PENDING, {}, clear=True), \
             patch.object(main, 'ui_has_other_text_prompt', return_value=False):
            await main.callback_handler(None, callback)
            self.assertNotIn(22, main.INTRO_EDIT_PENDING)
            self.assertTrue(callback.answer.await_args.kwargs['show_alert'])


class StickerBackupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patches = [patch.dict(main.STICKER_STORE, {'events': {}, 'settings': {}, 'owner': 7,
                                                         'backup_chat': 7, 'backup_msg': 12}, clear=True),
                        patch.dict(main.ACCESS_DB, {'users': {}}, clear=True),
                        patch.object(main, '_sticker_store_dirs', return_value=[Path(self.tmp.name)]),
                        patch.object(main, 'STICKER_STORE_BUNDLED', False),
                        patch.object(main, 'ACCESS_RESTORE_PENDING', False),
                        patch.object(main, 'STICKER_RESTORE_DEFERRED', set())]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_backup_pins_for_both_sides_before_deleting_old(self):
        sent = SimpleNamespace(id=33, pin=AsyncMock())
        client = SimpleNamespace(send_document=AsyncMock(return_value=sent), delete_messages=AsyncMock())
        self.assertEqual(await main.backup_sticker_store(client, 7), 'pinned')
        sent.pin.assert_awaited_once_with(disable_notification=True, both_sides=True)
        client.delete_messages.assert_awaited_once_with(7, 12)
        self.assertEqual(main.STICKER_STORE['backup_msg'], 33)
        self.assertEqual(json.loads((Path(self.tmp.name) / 'sticker_store.json').read_text())['backup_msg'], 33)

    async def test_failed_pin_keeps_previous_backup_and_reports_not_pinned(self):
        sent = SimpleNamespace(id=33, pin=AsyncMock(side_effect=RuntimeError('pin failed')))
        client = SimpleNamespace(send_document=AsyncMock(return_value=sent), delete_messages=AsyncMock())
        self.assertEqual(await main.backup_sticker_store(client, 7), 'sent')
        client.delete_messages.assert_not_awaited()
        self.assertEqual(main.STICKER_STORE['backup_msg'], 12)
        client.send_document.side_effect = RuntimeError('send failed')
        self.assertEqual(await main.backup_sticker_store(client, 7), 'failed')
        self.assertEqual(main.STICKER_STORE['backup_msg'], 12)

    async def test_unknown_peer_retries_on_admin_contact_without_overwriting_live_users(self):
        backup = {'events': {'quality': [{'id': 'custom'}]}, 'settings': {},
                  'owner': 7, 'access': {'users': {'7': {'name': 'old admin'},
                                                    '55': {'credits': 100}, '66': {'credits': 4}}}}
        pinned = SimpleNamespace(id=91, document=SimpleNamespace(file_name=main.STICKER_BACKUP_NAME))
        client = SimpleNamespace(get_chat=AsyncMock(side_effect=[PeerIdInvalid(), SimpleNamespace(pinned_message=pinned)]),
                                 download_media=AsyncMock(return_value=io.BytesIO(json.dumps(backup).encode())))
        main.STICKER_STORE.update(events={'quality': [{'id': 'bundled'}]}, settings={})
        main.STICKER_STORE_BUNDLED = True
        main.ACCESS_RESTORE_PENDING = True
        with patch.object(main, '_sticker_backup_targets', return_value=[7]):
            await main.restore_sticker_store(client)
        self.assertIn(7, main.STICKER_RESTORE_DEFERRED)
        self.assertTrue((Path(self.tmp.name) / '.access_restore_pending').exists())
        main.ACCESS_DB['users']['55'] = {'credits': 1}  # a live record must never be rolled back
        user = SimpleNamespace(id=7, first_name='Admin', last_name='', username='admin')
        message = SimpleNamespace(from_user=user, chat=SimpleNamespace(id=7), text='/start', reply_text=AsyncMock())
        with patch.object(main, 'telegram_permission_allowed', return_value=True):
            await main.telegram_permission_gate(client, message)
        self.assertNotIn(7, main.STICKER_RESTORE_DEFERRED)
        self.assertEqual(main.STICKER_STORE['events']['quality'][0]['id'], 'custom')
        self.assertEqual(main.STICKER_STORE['backup_msg'], 91)
        self.assertEqual(main.ACCESS_DB['users']['55']['credits'], 1)
        self.assertEqual(main.ACCESS_DB['users']['66']['credits'], 4)
        self.assertEqual(main.ACCESS_DB['users']['7']['name'], 'Admin')
        self.assertFalse(main.ACCESS_RESTORE_PENDING)
        self.assertFalse((Path(self.tmp.name) / '.access_restore_pending').exists())

    async def test_unrelated_user_cannot_trigger_deferred_restore(self):
        main.STICKER_RESTORE_DEFERRED.add(7)
        user = SimpleNamespace(id=8, first_name='Other', last_name='', username='')
        message = SimpleNamespace(from_user=user, chat=SimpleNamespace(id=8), text='/start')
        with patch.object(main, 'restore_sticker_store', new=AsyncMock()) as restore, \
             patch.object(main, 'telegram_permission_allowed', return_value=True):
            await main.telegram_permission_gate(None, message)
        restore.assert_not_awaited()
        self.assertIn(7, main.STICKER_RESTORE_DEFERRED)

    async def test_bundled_seed_does_not_become_saved_user_data(self):
        root = Path(self.tmp.name)
        (root / 'default_stickers.json').write_text(json.dumps({'events': {'quality': [{'id': 'seed'}]}, 'settings': {}}))
        with patch.object(main, 'BASE_DIR', root):
            main.load_sticker_store()
        self.assertTrue(main.STICKER_STORE_BUNDLED)
        self.assertFalse((root / 'sticker_store.json').exists())

    async def test_legacy_saved_seed_remains_a_fallback(self):
        root = Path(self.tmp.name)
        seed = {'events': {'quality': [{'id': 'seed'}]}, 'settings': {}}
        (root / 'default_stickers.json').write_text(json.dumps(seed))
        (root / 'sticker_store.json').write_text(json.dumps(seed))
        with patch.object(main, 'BASE_DIR', root):
            main.load_sticker_store()
        self.assertTrue(main.STICKER_STORE_BUNDLED)

    async def test_pending_marker_survives_new_user_registration_and_restart(self):
        main._persist_access_restore_pending(True)
        main.ACCESS_DB['users']['9'] = {'credits': 1}
        self.assertTrue(main._initial_access_restore_pending())
        main._persist_access_restore_pending(False)
        self.assertFalse(main._initial_access_restore_pending())

    async def test_failed_access_write_keeps_restore_pending(self):
        backup = {'events': {}, 'access': {'users': {'7': {'credits': 1}}}}
        pinned = SimpleNamespace(id=91, document=SimpleNamespace(file_name=main.STICKER_BACKUP_NAME))
        client = SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(pinned_message=pinned)),
                                 download_media=AsyncMock(return_value=io.BytesIO(json.dumps(backup).encode())))
        main.ACCESS_RESTORE_PENDING = True
        with patch.object(main, '_save_access', return_value=False):
            await main.restore_sticker_store(client, targets=[7])
        self.assertTrue(main.ACCESS_RESTORE_PENDING)
        self.assertIn(7, main.STICKER_RESTORE_DEFERRED)
