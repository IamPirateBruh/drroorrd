"""Editable intro markup, backward compatibility and actual libass rendering."""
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
from intro_markup import parse_intro_markup, render_intro_markup


class MarkupTests(unittest.TestCase):
    def test_nested_styles_reset_and_unicode(self):
        lines = parse_intro_markup('<intro size="60" color="#112233">A <span size="80" color="#FF0000">B <i>C</i></span> D e\u0301</intro>')
        runs = lines[0]['runs']
        self.assertEqual([text for text, _ in runs], ['A ', 'B ', 'C', ' D é'])
        self.assertEqual([state['size'] for _, state in runs], [60, 80, 80, 60])
        self.assertEqual([state['color'] for _, state in runs], ['#112233', '#FF0000', '#FF0000', '#112233'])
        self.assertTrue(runs[2][1]['i'])
        self.assertFalse(runs[3][1]['i'])
        event = render_intro_markup('<span color="#123456">abc</span> end', 48, '#FFFFFF', False, '0:00:05.00')[0]
        self.assertIn(r'\c&H00563412&', event)
        self.assertIn(r'\c&H00FFFFFF&', event)

    def test_gaps_specific_to_line_and_blank_lines(self):
        lines = parse_intro_markup('<intro line-spacing="10">First<br spacing="40"/>Second\n\nThird</intro>')
        self.assertEqual([line['gap'] for line in lines[:-1]], [40, 10, 10])
        events = render_intro_markup('<intro line-spacing="10">First<br spacing="40"/>Second\nThird</intro>', 48, '#FFFFFF', True, '0:00:05.00')
        self.assertEqual(len(events), 3)
        self.assertIn(r'\pos(960,467)', events[0])
        self.assertIn(r'\pos(960,555)', events[1])
        self.assertIn(r'\pos(960,613)', events[2])

    def test_invalid_markup_and_ass_injection(self):
        for text in ['<span size="999">x</span>', '<span color="red">x</span>', '<span size="2.2">x</span>',
                     '<span style="x">x</span>', '<span size="20" size="30">x</span>', '<x>x</x>',
                     '<b>x</i>', '<b>x', '<intro line-spacing="-1">x</intro>',
                     '<br spacing="161"/>', '<!-- hi -->', '<b><intro>x</intro></b>', '<intro>x</intro>tail',
                     '\n'.join(['x'] * 9), 'x' * 2001]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_intro_markup(text)
        result = render_intro_markup(r'hello {\pos(1,1)} &lt;b&gt;', 48, '#FFFFFF', True, '0:00:05.00')[0]
        self.assertNotIn(r'{\pos(1,1)}', result)
        self.assertIn('｛＼pos(1,1)｝ <b>', result)

    def test_legacy_settings_and_backup_round_trip(self):
        with patch.dict(main.INTRO_SETTINGS, {'5': {'enabled': True}}, clear=True):
            self.assertEqual(main.get_intro_settings(5)['mode'], 'fields')
            self.assertEqual(main.get_intro_settings(6)['mode'], 'custom')
        cfg = dict(main.INTRO_DEFAULTS, enabled=True, mode='fields')
        self.assertGreater(len(main._intro_ass_events(4, None, 10000, cfg)), 1)
        cfg = dict(cfg, mode='custom', custom_text='<font color="#ABCDEF">Old</font>')
        self.assertIn(r'\c&H00EFCDAB&', main._intro_ass_events(4, None, 10000, cfg)[0])
        cfg['custom_text'] = '<legacy>Old saved text</legacy>'
        self.assertIn('Old saved text', main._intro_ass_events(4, None, 10000, cfg)[0])
        with patch.dict(main.INTRO_SETTINGS, {'4': dict(cfg, custom_text='<span size="64">A</span>')}, clear=True):
            backup = main.export_bot_settings(4)
            self.assertEqual(main.validate_backup(backup)['intro']['custom_text'], '<span size="64">A</span>')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required')
    def test_libass_displays_color_and_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt, ass = root / 'empty.srt', root / 'intro.ass'
            srt.write_text('', encoding='utf-8')
            cfg = dict(main.INTRO_DEFAULTS, enabled=True, mode='custom', duration=3,
                       custom_text='<intro size="100"><span color="#FF0000">RED</span><br spacing="100"/><span color="#00FF00">GREEN</span></intro>')
            main.convert_srt_to_ass(srt, ass, intro_user_id=4, intro_snapshot=cfg)
            proc = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=1920x1080:d=1',
                                   '-vf', f'ass={ass}', '-ss', '0.5', '-frames:v', '1', '-f', 'rawvideo',
                                   '-pix_fmt', 'rgb24', '-'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            data = proc.stdout
            self.assertEqual(len(data), 1920 * 1080 * 3)
            red_y, green_y = [], []
            for y in range(1080):
                row = data[y * 1920 * 3:(y + 1) * 1920 * 3]
                if any(row[x] > 100 and row[x] > 2 * row[x+1] and row[x] > 2 * row[x+2] for x in range(0, len(row), 3)):
                    red_y.append(y)
                if any(row[x+1] > 100 and row[x+1] > 2 * row[x] and row[x+1] > 2 * row[x+2] for x in range(0, len(row), 3)):
                    green_y.append(y)
            self.assertTrue(red_y and green_y)
            self.assertGreater(min(green_y) - max(red_y), 50)


class IntroInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_input_validation_mode_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(main, 'INTRO_FILE', Path(tmp) / 'intro.json'), \
             patch.dict(main.INTRO_SETTINGS, {'22': dict(main.INTRO_DEFAULTS, mode='fields')}, clear=True), \
             patch.dict(main.INTRO_EDIT_PENDING, {}, clear=True):
            buttons = [b.callback_data for row in main.intro_settings_keyboard(22).inline_keyboard for b in row]
            self.assertIn('intro:edit:custom', buttons)
            for key in main.INTRO_FIELDS:
                self.assertNotIn('intro:edit:' + key, buttons)
            main.INTRO_EDIT_PENDING[22] = 'custom'
            message = SimpleNamespace(from_user=SimpleNamespace(id=22), text='<span size="900">bad</span>', reply_text=AsyncMock())
            await main.handle_time_and_process(None, message)
            self.assertEqual(main.INTRO_EDIT_PENDING[22], 'custom')
            self.assertEqual(main.get_intro_settings(22)['mode'], 'fields')
            message.text = '<span size="70">Good</span>'
            await main.handle_time_and_process(None, message)
            self.assertNotIn(22, main.INTRO_EDIT_PENDING)
            self.assertEqual(main.get_intro_settings(22)['mode'], 'custom')
            self.assertEqual(main.get_intro_settings(22)['custom_text'], message.text)
            self.assertEqual(main.get_intro_settings(23)['custom_text'], main.INTRO_DEFAULTS['custom_text'])
