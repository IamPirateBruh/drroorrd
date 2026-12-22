"""Bot permissions, safe settings backups, and per-user watermark rendering."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

for k, v in {'API_ID': '1234567', 'API_HASH': 'dummy',
             'BOT_TOKEN': '12345:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
             'ADMIN_IDS': '1', 'STICKER_ADMIN_IDS': '1', 'LOG_TO_FILE': '0'}.items():
    os.environ.setdefault(k, v)
import main
from bot_settings import validate_backup


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.patches = [patch.object(main.ve, 'STYLE_FILE', root / 'styles.json'),
                        patch.object(main, 'INTRO_FILE', root / 'intro.json'),
                        patch.object(main, 'WM_FILE', root / 'wm.json'),
                        patch.object(main, 'WM_APPEARANCE_FILE', root / 'appearance.json'),
                        patch.dict(main.ve.STYLES, {}, clear=True),
                        patch.dict(main.INTRO_SETTINGS, {}, clear=True),
                        patch.dict(main.WM_SETTINGS, {}, clear=True),
                        patch.dict(main.WM_APPEARANCE, {}, clear=True),
                        patch.dict(main.ACCESS_DB, {'users': {'55': {'approved': False}},
                                                    'bot_approval_required': True}, clear=True)]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)

    def test_round_trip_isolated_and_only_one_user_updated(self):
        main.WM_SETTINGS['56'] = 'Another user'
        backup = main.export_bot_settings(55)
        backup['watermark'].update(text='My brand', color='#FF0088', position='top-right', size=52)
        backup['subtitle_style']['size'] = 64
        backup['intro']['mode'] = 'custom'
        backup['intro']['custom_text'] = 'Hello'
        security = copy.deepcopy(main.ACCESS_DB)
        main.apply_bot_settings(55, backup)
        self.assertEqual(main.export_bot_settings(55), backup)
        self.assertEqual(main.get_wm_text(56), 'Another user')
        self.assertEqual(main.ACCESS_DB, security)
        self.assertEqual(json.loads(main.WM_APPEARANCE_FILE.read_text())['55']['position'], 'top-right')
        self.assertNotIn('56', json.loads(main.WM_APPEARANCE_FILE.read_text()))

    def test_rejects_security_injection_and_malformed_settings_before_writing(self):
        backup = main.export_bot_settings(55)
        for mutate in (
            lambda b: b.update(approved=True),
            lambda b: b['watermark'].update(permissions={'admin': True}),
            lambda b: b['subtitle_style'].update(size=10**400),
            lambda b: b['subtitle_style'].update(font='bad,Style: Injected'),
            lambda b: b['watermark'].update(position=[]),
            lambda b: b['intro'].update(duration=float('nan')),
            lambda b: b['watermark'].update(text='{\\an7}bad'),
        ):
            bad = copy.deepcopy(backup); mutate(bad)
            with self.subTest(bad=bad), self.assertRaises((ValueError, TypeError)):
                main.apply_bot_settings(55, bad)
            self.assertEqual(list(Path(self.tmp.name).iterdir()), [])
            self.assertFalse(main.ACCESS_DB['users']['55']['approved'])

    def test_write_failure_rolls_back_prior_files_and_memory(self):
        backup = main.export_bot_settings(55)
        backup['watermark']['text'] = 'New'
        path = main.ve.STYLE_FILE
        path.write_text('original')
        real_write = main.atomic_json_write
        def fail_second(target, data):
            if target == main.INTRO_FILE:
                raise OSError('disk full')
            return real_write(target, data)
        with patch.object(main, 'atomic_json_write', side_effect=fail_second):
            with self.assertRaises(OSError): main.apply_bot_settings(55, backup)
        self.assertEqual(path.read_text(), 'original')
        self.assertNotIn('55', main.ve.STYLES)

    def test_ass_uses_bot_appearance_without_changing_default_render(self):
        root = Path(self.tmp.name)
        srt = root / 'sample.srt'; srt.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello\n')
        cfg = main.get_bot_watermark(55)
        cfg.update(text='Brand', color='#FF0000', position='top-right', size=51)
        bot = root / 'bot.ass'; default = root / 'default.ass'
        main.convert_srt_to_ass(srt, bot, watermark_text=cfg['text'], watermark_style=cfg)
        main.convert_srt_to_ass(srt, default, watermark_text=cfg['text'])
        line = next(x for x in bot.read_text().splitlines() if x.startswith('Style: WatermarkStyle,'))
        self.assertIn(',51,&H200000FF,', line)
        self.assertIn(',0.8,9,', line)
        self.assertNotEqual(bot.read_text(), default.read_text())


class PersistentVolumeTests(unittest.TestCase):
    def test_fresh_process_restores_settings_and_permission_from_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, BOT_SETTINGS_DIR=tmp, ADMIN_IDS='1,2', STICKER_ADMIN_IDS='',
                       API_ID='1234567', API_HASH='dummy',
                       BOT_TOKEN='12345:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', LOG_TO_FILE='0')
            write = """import main
assert main.permission_admin_ids() == {1, 2}
b = main.export_bot_settings(7654321)
b['watermark'].update(text='Saved', color='#AA1122', position='top-left', size=45)
b['subtitle_style']['size'] = 60
b['intro']['mode'] = 'custom'
b['intro']['custom_text'] = 'Persisted'
main.apply_bot_settings(7654321, b)
main.save_bot_permissions({'required': True, 'grants': {'7654321': True}})
"""
            read = """import main
b = main.export_bot_settings(7654321)
assert b['watermark']['text'] == 'Saved'
assert b['watermark']['position'] == 'top-left'
assert b['watermark']['size'] == 45
assert b['subtitle_style']['size'] == 60
assert b['intro']['custom_text'] == 'Persisted'
assert main.BOT_PERMISSIONS['required']
assert main.telegram_permission_allowed(7654321)
"""
            for program in (write, read):
                result = subprocess.run([sys.executable, '-c', program], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class PermissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addAsyncCleanup(self.cleanup)
        self.db = {'users': {}}
        self.patches = [patch.dict(main.ACCESS_DB, self.db, clear=True),
                        patch.object(main, '_sticker_store_dirs', return_value=[Path(self.tmp.name)]),
                        patch.object(main, 'BOT_PERMISSIONS_FILE', Path(self.tmp.name) / 'permissions.json'),
                        patch.dict(main.BOT_PERMISSIONS, {'required': False, 'grants': {}}, clear=True),
                        patch.object(main, 'admin_ids', return_value={1}),
                        patch.object(main, 'permission_admin_ids', return_value={1}),
                        patch.object(main, '_delayed_access_backup', new=AsyncMock())]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)

    async def cleanup(self): self.tmp.cleanup()

    async def test_toggle_approve_revoke_and_restart(self):
        def msg(uid, text):
            return SimpleNamespace(from_user=SimpleNamespace(id=uid), text=text, reply_text=AsyncMock())
        await main.permissions_handler(None, msg(44, '/permissions on'))
        self.assertFalse(main.BOT_PERMISSIONS['required'])
        await main.permissions_handler(None, msg(1, '/permissions on'))
        self.assertFalse(main.telegram_permission_allowed(44))
        self.assertTrue(main.telegram_permission_allowed(1))
        callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=1)),
                                   answer=AsyncMock())
        client = SimpleNamespace(send_message=AsyncMock())
        await main.access_callback(client, callback, 'acc:grant:44', 1)
        self.assertTrue(main.telegram_permission_allowed(44))
        await main.access_callback(client, callback, 'acc:revoke:44', 1)
        self.assertFalse(main.telegram_permission_allowed(44))
        main.ACCESS_DB.clear(); main.ACCESS_DB['users'] = {}
        main.load_access_db()
        main.BOT_PERMISSIONS.clear()
        main.BOT_PERMISSIONS.update(json.loads(main.BOT_PERMISSIONS_FILE.read_text()))
        self.assertTrue(main.BOT_PERMISSIONS['required'])
        self.assertFalse(main.telegram_permission_allowed(44))
        await main.permissions_handler(None, msg(1, '/permissions off'))
        self.assertTrue(main.telegram_permission_allowed(44))

    async def test_other_admin_cannot_grant_bot_access(self):
        with patch.object(main, 'admin_ids', return_value={1, 2}):
            callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=2)),
                                       answer=AsyncMock())
            await main.access_callback(SimpleNamespace(send_message=AsyncMock()), callback, 'acc:grant:44', 2)
            self.assertFalse(main.BOT_PERMISSIONS['grants'].get('44', False))
            callback.answer.assert_awaited_once()

    async def test_settings_import_cannot_trigger_sticker_backup_restore(self):
        msg = SimpleNamespace(from_user=SimpleNamespace(id=1),
                              document=SimpleNamespace(file_name='sticker-settings.json'))
        client = SimpleNamespace(download_media=AsyncMock())
        with patch.object(main, '_bot_admin_ok', return_value=True), \
             patch.object(main, 'SETTINGS_IMPORT_PENDING', {1}):
            await main.sticker_backup_import_handler(client, msg)
        client.download_media.assert_not_awaited()

    async def test_message_gate_and_callback_gate(self):
        main.BOT_PERMISSIONS['required'] = True
        class Stop(Exception): pass
        msg = SimpleNamespace(from_user=SimpleNamespace(id=44, first_name='A', last_name='', username=''),
                              text=None, reply_text=AsyncMock(),
                              stop_propagation=lambda: (_ for _ in ()).throw(Stop()))
        with self.assertRaises(Stop):
            await main.telegram_permission_gate(None, msg)
        msg.reply_text.assert_awaited_once()
        callback = SimpleNamespace(data='style:open', from_user=SimpleNamespace(id=44), answer=AsyncMock())
        await main.callback_handler(None, callback)
        callback.answer.assert_awaited_once()
