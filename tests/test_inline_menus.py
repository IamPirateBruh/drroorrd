"""Telegram inline navigation, per-user edits, and actual preview rendering."""
import asyncio
import io
import json
import os
import shutil
import subprocess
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


def cb(data, uid=22):
    message = SimpleNamespace(chat=SimpleNamespace(id=uid), id=8, edit_text=AsyncMock(),
                              edit_reply_markup=AsyncMock(), reply_text=AsyncMock())
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), message=message, answer=AsyncMock())


def texts(keyboard):
    return [button.callback_data for row in keyboard.inline_keyboard for button in row if button.callback_data]


class InlineMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.client = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock(), send_document=AsyncMock(),
                                      set_chat_menu_button=AsyncMock())
        self.patches = [
            patch.object(main, 'OUTPUT_DIR', root), patch.object(main, 'WM_FILE', root / 'watermarks.json'),
            patch.object(main, 'WM_APPEARANCE_FILE', root / 'appearance.json'),
            patch.object(main, 'BOT_PERMISSIONS_FILE', root / 'permissions.json'),
            patch.object(main.ve, 'STYLE_FILE', root / 'styles.json'),
            patch.object(main, 'INTRO_FILE', root / 'intros.json'),
            patch.object(main, 'ENCODE_SEM', asyncio.Semaphore(1)),
            patch.dict(main.BOT_PERMISSIONS, {'required': False, 'grants': {}}, clear=True),
            patch.dict(main.WM_SETTINGS, {}, clear=True), patch.dict(main.WM_APPEARANCE, {}, clear=True),
            patch.dict(main.ve.STYLES, {}, clear=True), patch.dict(main.INTRO_SETTINGS, {}, clear=True),
            patch.dict(main.USER_DATA, {}, clear=True), patch.dict(main.LIBRARY, {}, clear=True),
            patch.dict(main.JOBS, {}, clear=True), patch.dict(main.UI_INPUT_PENDING, {}, clear=True),
            patch.dict(main.INTRO_EDIT_PENDING, {}, clear=True),
            patch.object(main, 'SETTINGS_IMPORT_PENDING', set()), patch.object(main, 'UI_PREVIEWS', set()),
            patch.dict(main.UI_PREVIEW_TASKS, {}, clear=True),
            patch.object(main, 'permission_admin_ids', return_value={1}), patch.object(main, 'admin_ids', return_value={1}),
        ]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)

    async def tap(self, data, uid=22):
        callback = cb(data, uid)
        await main.callback_handler(self.client, callback)
        callback.answer.assert_awaited_once()
        return callback

    async def test_home_navigation_and_no_video_workspace(self):
        self.assertTrue({'ui:library', 'ui:settings', 'ui:preview', 'ui:tools', 'ui:account'} <= set(texts(main.home_keyboard(22))))
        message = SimpleNamespace(from_user=SimpleNamespace(id=22), chat=SimpleNamespace(id=22))
        with patch.object(main, 'staged_send', new=AsyncMock()) as staged, \
             patch.object(main, 'register_webapp_chat'):
            await main.start_handler(self.client, message)
            self.assertIn('ui:settings', texts(staged.await_args.args[4]))
        settings = await self.tap('ui:settings')
        settings_kb = settings.message.edit_text.await_args.kwargs['reply_markup']
        self.assertTrue({'style:open', 'font:manager', 'ui:watermark', 'intro:open', 'ui:backup', 'ui:preview'} <= set(texts(settings_kb)))
        workspace = await self.tap('ui:library')
        self.assertIn('ui:upload:video', texts(workspace.message.edit_text.await_args.kwargs['reply_markup']))
        self.assertIn('ui:home', texts(workspace.message.edit_text.await_args.kwargs['reply_markup']))

    async def test_watermark_buttons_custom_input_and_isolation(self):
        main.WM_SETTINGS['23'] = 'Other'
        await self.tap('ui:wm:pos:top-right')
        await self.tap('ui:wm:color:FF4444')
        await self.tap('ui:wm:size:2')
        cfg = main.get_bot_watermark(22)
        self.assertEqual((cfg['position'], cfg['color'], cfg['size']), ('top-right', '#FF4444', 30))
        await self.tap('ui:wm:edit:text')
        msg = SimpleNamespace(from_user=SimpleNamespace(id=22), text='My Brand', reply_text=AsyncMock())
        self.assertTrue(await main.handle_ui_input(self.client, msg))
        self.assertEqual(main.get_wm_text(22), 'My Brand')
        self.assertEqual(main.get_wm_text(23), 'Other')
        self.assertNotIn(22, main.UI_INPUT_PENDING)
        await self.tap('ui:wm:edit:color')
        msg.text = 'not-a-color'
        await main.handle_ui_input(self.client, msg)
        self.assertIn(22, main.UI_INPUT_PENDING)
        self.assertEqual(main.get_bot_watermark(22)['color'], '#FF4444')
        await self.tap('ui:cancel_input')
        self.assertNotIn(22, main.UI_INPUT_PENDING)

    async def test_navigation_from_media_sends_a_new_text_panel(self):
        callback = cb('ui:settings')
        callback.message.text = None  # Telegram photos/documents do not support edit_text
        await main.callback_handler(self.client, callback)
        callback.message.edit_text.assert_not_awaited()
        self.client.send_message.assert_awaited_once()
        self.assertIn('ui:watermark', texts(self.client.send_message.await_args.kwargs['reply_markup']))
        callback.answer.assert_awaited_once()

    async def test_video_demo_from_media_opens_a_fresh_text_panel(self):
        callback = cb('ui:demo')
        callback.message.text = None
        panel = SimpleNamespace(chat=SimpleNamespace(id=22), id=123, text='Opening')
        self.client.send_message = AsyncMock(return_value=panel)
        with patch.object(main, 'dl_open', new=AsyncMock()) as demo:
            await main.callback_handler(self.client, callback)
        demo.assert_awaited_once_with(self.client, panel, 22)
        callback.answer.assert_awaited_once()

    async def test_inline_menus_do_not_expose_private_data_to_groups(self):
        callback = cb('ui:export')
        callback.message.chat.id = -100123
        await main.callback_handler(self.client, callback)
        self.client.send_document.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs['show_alert'])

    async def test_custom_subtitle_settings_and_alignment_via_buttons(self):
        self.assertIn('style:align:7', texts(main.style_panel_keyboard()))
        self.assertIn('ui:style:edit:shadow_c', texts(main.style_panel_keyboard()))
        await self.tap('style:align:7')
        self.assertEqual(main.ve.get_user_style(22)['alignment'], 7)
        await self.tap('ui:style:edit:shadow_c')
        msg = SimpleNamespace(from_user=SimpleNamespace(id=22), text='#12A4FF', reply_text=AsyncMock())
        await main.handle_ui_input(self.client, msg)
        self.assertEqual(main.ve.get_user_style(22)['shadow_c'], '#12A4FF')
        self.assertNotIn('23', main.ve.STYLES)
        await self.tap('ui:style:edit:spacing')
        msg.text = 'nan'
        await main.handle_ui_input(self.client, msg)
        self.assertIn(22, main.UI_INPUT_PENDING)
        msg.text = '1.25'
        await main.handle_ui_input(self.client, msg)
        self.assertEqual(main.ve.get_user_style(22)['spacing'], 1.25)

    async def test_button_import_export_and_pending_navigation(self):
        await self.tap('ui:export')
        exported = self.client.send_document.await_args.args[1]
        self.assertEqual(json.loads(exported.getvalue())['version'], 1)
        await self.tap('ui:import')
        self.assertIn(22, main.SETTINGS_IMPORT_PENDING)
        await self.tap('ui:settings')
        self.assertNotIn(22, main.SETTINGS_IMPORT_PENDING)
        await self.tap('ui:import')
        backup = main.export_bot_settings(22)
        backup['watermark']['text'] = 'Imported'
        raw = json.dumps(backup).encode()
        document = SimpleNamespace(file_name='settings.json', file_size=len(raw))
        msg = SimpleNamespace(from_user=SimpleNamespace(id=22), document=document, reply_text=AsyncMock())
        self.client.download_media = AsyncMock(return_value=io.BytesIO(raw))
        await main.receive_settings_import(self.client, msg)
        self.assertEqual(main.get_wm_text(22), 'Imported')
        self.assertNotIn(22, main.SETTINGS_IMPORT_PENDING)
        self.assertIn('ui:settings', texts(msg.reply_text.await_args.kwargs['reply_markup']))

    async def test_permission_toggle_admin_check_and_denied_cancel(self):
        other = await self.tap('ui:permission:toggle', uid=22)
        self.assertFalse(main.BOT_PERMISSIONS['required'])
        self.assertTrue(other.answer.await_args.kwargs['show_alert'])
        await self.tap('ui:permission:toggle', uid=1)
        self.assertTrue(main.BOT_PERMISSIONS['required'])
        denied = await self.tap('ui:settings', uid=22)
        self.assertTrue(denied.answer.await_args.kwargs['show_alert'])
        cancelled = await self.tap('ui:cancel', uid=22)
        self.assertIn('acc:req', texts(cancelled.message.edit_text.await_args.kwargs['reply_markup']))

    async def test_navigation_clears_old_text_entry_and_clip_starts_tracks(self):
        await self.tap('ui:wm:edit:text')
        await self.tap('ui:settings')
        self.assertNotIn(22, main.UI_INPUT_PENDING)
        lib = {'path': str(Path(self.tmp.name) / 'v.mp4'), 'info': {'duration': 700}}
        main.LIBRARY[22] = lib
        main.USER_DATA[22] = {'srt_path': '/subtitle.srt'}
        with patch.object(main, 'lib_get', return_value=lib), patch.object(main, 'ask_tracks', new=AsyncMock()) as tracks:
            await self.tap('ui:clip:300')
            self.assertEqual(tracks.await_args.args[3], {'type': 'hardcode', 'start': 0, 'end': 300})

    async def test_preview_button_can_be_cancelled_and_recovers(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        async def work(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        status = SimpleNamespace(edit_text=AsyncMock())
        self.client.send_message = AsyncMock(return_value=status)
        with patch.object(main, 'generate_bot_preview', side_effect=work):
            await self.tap('ui:preview')
            await asyncio.wait_for(started.wait(), 2)
            self.assertIn(22, main.UI_PREVIEW_TASKS)
            await self.tap('ui:cancel_preview')
            await asyncio.wait_for(stopped.wait(), 2)
            self.assertNotIn(22, main.UI_PREVIEW_TASKS)

    async def test_intro_duration_buttons_and_input_conflicts(self):
        self.assertEqual(main.get_intro_settings(22)['duration'], 5)
        await self.tap('intro:duration:1')
        self.assertEqual(main.get_intro_settings(22)['duration'], 6)
        main.USER_DATA[22] = {'quality_name_pending': {'token': 'active'}}
        response = await self.tap('ui:wm:edit:text')
        self.assertTrue(response.answer.await_args.kwargs['show_alert'])
        self.assertNotIn(22, main.UI_INPUT_PENDING)

    async def test_preview_failure_releases_resources(self):
        with patch.object(main, 'lib_get', return_value=None), \
             patch.object(main.ve, '_capture', new=AsyncMock(return_value=(-1, '', 'ffmpeg missing'))):
            await main.generate_bot_preview(self.client, 22, 22)
        self.assertEqual(main.UI_PREVIEWS, set())
        self.assertFalse(main.ENCODE_SEM.locked())
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])
        self.client.send_message.assert_awaited_once()

    async def test_telegram_original_cannot_extend_past_twelve_hours(self):
        uid = 22
        lib = {'path': 'v', 'expires': 100, 'telegram_original': True}
        callback = cb('m_ext', uid)
        with patch.object(main, 'lib_get', return_value=lib):
            await main.library_callback(self.client, callback, 'm_ext', uid)
        self.assertEqual(lib['expires'], 100)
        callback.answer.assert_awaited_once()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required for preview rendering')
    async def test_preview_without_uploaded_media_uses_sample(self):
        photos = []
        async def capture(chat_id, path, **kwargs):
            photos.append(Path(path).read_bytes())
        self.client.send_photo = AsyncMock(side_effect=capture)
        with patch.object(main, 'lib_get', return_value=None):
            await main.generate_bot_preview(self.client, 22, 22)
        self.assertEqual(len(photos), 1)
        self.assertTrue(photos[0].startswith(b'\xff\xd8'))
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required for preview rendering')
    async def test_out_of_range_subtitles_fall_back_to_sample(self):
        root = Path(self.tmp.name)
        video, subtitle = root / 'source.mp4', root / 'source.srt'
        subprocess.run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                        'color=c=blue:s=320x180:r=5:d=2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video)], check=True)
        subtitle.write_text('1\n00:01:00,000 --> 00:01:02,000\nNot in this video\n')
        main.USER_DATA[22] = {'srt_path': str(subtitle)}
        captured = []
        original = main.convert_srt_to_ass
        def inspect(src, dest, **kwargs):
            captured.append(Path(src).read_text())
            return original(src, dest, **kwargs)
        with patch.object(main, 'lib_get', return_value={'path': str(video), 'info': {'duration': 2}}), \
             patch.object(main, 'convert_srt_to_ass', side_effect=inspect):
            await main.generate_bot_preview(self.client, 22, 22)
        self.assertNotIn('Not in this video', captured[0])
        self.assertIn(main.ve.FONT_SAMPLE_LINES[0], captured[0])
        self.client.send_photo.assert_awaited_once()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required for preview rendering')
    async def test_real_preview_renders_user_video_subtitle_watermark_and_intro(self):
        root = Path(self.tmp.name)
        video, subtitle = root / 'source.mp4', root / 'source.srt'
        subprocess.run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                        'color=c=blue:s=320x180:r=5:d=3', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video)], check=True)
        subtitle.write_text('1\n00:00:00,200 --> 00:00:02,700\nHello subtitle\n')
        lib = {'path': str(video), 'info': {'duration': 3}}
        main.USER_DATA[22] = {'srt_path': str(subtitle), 'delay_ms': 0}
        main.WM_SETTINGS['22'] = 'My Brand'
        main.WM_APPEARANCE['22'] = {'color': '#FF0000', 'position': 'top-right', 'size': 50}
        main.INTRO_SETTINGS['22'] = {'enabled': True, 'mode': 'custom', 'duration': 2,
                                     'custom_text': '<span size="72" color="#FF0000">My intro</span>', 'fields': dict(main.INTRO_DEFAULTS['fields'])}
        photos = []
        async def capture(chat_id, path, **kwargs):
            self.assertFalse(main.ENCODE_SEM.locked(), 'Telegram uploads must not hold an encoding slot')
            photos.append((Path(path).read_bytes(), kwargs['caption'], kwargs['reply_markup']))
        self.client.send_photo = AsyncMock(side_effect=capture)
        with patch.object(main, 'lib_get', return_value=lib), \
             patch.object(main, 'convert_srt_to_ass', wraps=main.convert_srt_to_ass) as converter:
            await main.generate_bot_preview(self.client, 22, 22)
        self.assertEqual(len(photos), 2)
        self.assertTrue(all(p[0].startswith(b'\xff\xd8') for p in photos))
        self.assertIn('ui:settings', texts(photos[0][2]))
        self.assertEqual(converter.call_args_list[0].kwargs['watermark_style']['position'], 'top-right')
        self.assertEqual(converter.call_args_list[0].kwargs['watermark_style']['size'], 50)
        self.assertEqual(converter.call_args_list[1].kwargs['intro_snapshot']['custom_text'], '<span size="72" color="#FF0000">My intro</span>')
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['source.mp4', 'source.srt'])
