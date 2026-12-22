"""Regression tests for multi-quality selection and sequential delivery."""
import asyncio
import copy
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from multi_quality import available_qualities, validate_qualities, quality_filename


class QualityHelpersTests(unittest.TestCase):
    def test_available_levels_never_upscale(self):
        self.assertEqual(available_qualities(1080), (1080, 720, 480))
        self.assertEqual(available_qualities(720), (720, 480))
        self.assertEqual(available_qualities(480), (480,))
        self.assertEqual(available_qualities(479), ())
        self.assertEqual(available_qualities(0), ())
        self.assertEqual(available_qualities(2160), (1080, 720, 480))

    def test_validation_and_order(self):
        self.assertEqual(validate_qualities([480, 1080, 720, 720], 1080), [1080, 720, 480])
        for value, height in (([], 1080), ([1080], 720), ([720, 480], 480),
                              (["720"], 1080), ([True], 1080), (None, 1080)):
            with self.subTest(value=value, height=height), self.assertRaises(ValueError):
                validate_qualities(value, height)

    def test_names_preserve_original_except_quality(self):
        self.assertEqual(quality_filename('Movie.1080p.WEB-DL.mkv', 720), 'Movie.720p.WEB-DL.mkv')
        self.assertEqual(quality_filename('Movie [720P]_Sub.MP4', 480), 'Movie [480p]_Sub.MP4')
        self.assertEqual(quality_filename('Movie.2160p.mkv', 1080), 'Movie.1080p.mkv')
        self.assertEqual(quality_filename('Movie Name.mp4', 720), 'Movie Name.720p.mp4')
        self.assertEqual(quality_filename('Movie.1080p.webm', 480, '.mkv'), 'Movie.480p.mkv')


# main.py currently requires these variables at import, even for offline tests.
for key, value in {'API_ID': '1234567', 'API_HASH': 'dummy',
                   'BOT_TOKEN': '12345:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
                   'ADMIN_IDS': '1', 'STICKER_ADMIN_IDS': '1', 'LOG_TO_FILE': '0'}.items():
    os.environ[key] = value
import main


class Message:
    def __init__(self):
        self.chat = SimpleNamespace(id=7)
        self._last_update_time = 0

    async def edit_text(self, *args, **kwargs):
        pass


class SequentialDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.src = root / 'source.mkv'
        self.src.write_bytes(b'source')
        self.srt = root / 'source.srt'
        self.srt.write_text('original subtitle')
        self.lib = {'path': str(self.src), 'name': 'Movie.1080p.mkv', 'size': 6,
                    'info': {'width': 1920, 'height': 1080, 'duration': 10,
                             'audio': [], 'subs': [], 'fps': 24}}
        self.job = {'cancelled': False, 'outcome': 'failed', 'retry_spec': {'kind': 'hardcode', 'qualities': [1080, 720, 480]}}
        self.client = SimpleNamespace(send_message=AsyncMock(return_value=Message()))
        self.events = []
        self.commits = []
        self.patches = [
            patch.object(main, 'OUTPUT_DIR', root),
            patch.object(main, 'lib_get', return_value=self.lib),
            patch.object(main, 'access_check', return_value=(True, '')),
            patch.object(main, 'access_commit', side_effect=lambda *a: self.commits.append(a)),
            patch.object(main, 'ENCODE_SEM', asyncio.Semaphore(1)),
            patch.object(main, 'build_plan', return_value={'policy': object(), 'a_total': 0, 'audio_labels': [], 'vlabel': 'H.264'}),
            patch.object(main.qe, 'estimate_output_bytes', return_value=1024),
            patch.object(main.qe, 'QUALITY_VERIFY', False),
            patch.object(main, 'send_event_sticker', new=AsyncMock()),
            patch.object(main, 'cleanup_event_sticker', new=AsyncMock()),
            patch.object(main, 'finish_job', new=AsyncMock()),
            patch.object(main, 'safe_edit', new=AsyncMock()),
            patch.object(main, 'get_video_metadata', new=AsyncMock(return_value=(1280, 720, 10))),
            patch.object(main, 'generate_thumbnail', new=AsyncMock(return_value=False)),
            patch.object(main.ve, 'build_caption', return_value='caption'),
            patch.object(main, 'dashboard_history_set_retry', side_effect=lambda job, spec: job.update(retry_spec=spec)),
            patch.object(main, 'convert_srt_to_ass', side_effect=lambda src, dst, **kw: dst.write_text(src.read_text())),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def session(self):
        return {'srt_path': self.srt, 'speed': 'fast', 'delay_ms': 0,
                'keep_audio': set(), 'keep_subs': set(), 'style_snapshot': {'size': 48},
                'watermark_snapshot': 'brand'}

    async def run_batch(self, upload_behavior='success'):
        previous = []
        async def render(**kwargs):
            output = kwargs['output_path']
            # The preceding output must be gone before the next encoding begins.
            self.assertTrue(all(not path.exists() for path in previous))
            self.assertEqual(Path(kwargs['job']['multi_ass']).read_text(), 'original subtitle')
            self.events.append(('render', kwargs['job']['target_height']))
            output.write_bytes(b'rendered')
            previous.append(output)
            return True, 'ok'

        async def upload(client, chat_id, path, send_name, *args, **kwargs):
            self.assertTrue(path.exists())
            self.events.append(('upload', send_name))
            # A later Telegram subtitle upload must not change the frozen batch.
            self.srt.write_text('changed subtitle')
            if upload_behavior == 'cancel':
                self.job['cancelled'] = True
                return False
            return upload_behavior != 'failure'

        with patch.object(main, 'hardcode_video_ffmpeg', side_effect=render), \
             patch.object(main, 'upload_result', side_effect=upload):
            await main.multi_quality_job(self.client, 7, 7, self.session(), 0, None,
                                         self.job, [480, 1080, 720])
        return previous

    async def test_render_upload_delete_each_in_descending_order(self):
        outputs = await self.run_batch()
        self.assertEqual(self.events, [('render', 1080), ('upload', 'Movie.1080p.mkv'),
                                       ('render', 720), ('upload', 'Movie.720p.mkv'),
                                       ('render', 480), ('upload', 'Movie.480p.mkv')])
        self.assertTrue(all(not path.exists() for path in outputs))
        self.assertEqual(len(self.commits), 3)
        self.assertEqual(self.job['outcome'], 'completed')
        self.assertEqual(self.job['retry_spec']['qualities'], [])
        self.assertFalse(list(Path(self.tmp.name).glob('multi_*')))

    async def test_upload_failure_does_not_start_next_render(self):
        outputs = await self.run_batch('failure')
        self.assertEqual(self.events, [('render', 1080), ('upload', 'Movie.1080p.mkv')])
        self.assertFalse(outputs[0].exists())
        self.assertEqual(self.commits, [])
        self.assertEqual(self.job['outcome'], 'failed')
        self.assertEqual(self.job['retry_spec']['qualities'], [1080, 720, 480])

    async def test_cancellation_does_not_start_next_render(self):
        outputs = await self.run_batch('cancel')
        self.assertEqual(self.events, [('render', 1080), ('upload', 'Movie.1080p.mkv')])
        self.assertFalse(outputs[0].exists())
        self.assertEqual(self.commits, [])
        self.assertEqual(self.job['outcome'], 'cancelled')


    async def test_custom_name_used_for_every_quality(self):
        original_session = self.session
        self.session = lambda: dict(original_session(), multi_output_name='Custom.1080p.mkv')
        await self.run_batch()
        uploads = [event[1] for event in self.events if event[0] == 'upload']
        self.assertEqual(uploads, ['Custom.1080p.mkv', 'Custom.720p.mkv', 'Custom.480p.mkv'])

    async def test_watermark_appearance_is_frozen_for_the_batch(self):
        cfg = {'text': 'Brand', 'color': '#FF0000', 'position': 'top-right', 'size': 55}
        original_session = self.session
        self.session = lambda: dict(original_session(), watermark_snapshot='Brand', watermark_style_snapshot=cfg.copy())
        seen = []
        async def render(**kwargs):
            self.assertEqual(len(seen), 1)
            cfg['size'] = 12
            kwargs['output_path'].write_bytes(b'video')
            return True, 'ok'
        def prepare(src, dst, **kwargs):
            seen.append(copy.deepcopy(kwargs['watermark_style']))
            dst.write_text(src.read_text())
        with patch.object(main, 'convert_srt_to_ass', side_effect=prepare), \
             patch.object(main, 'hardcode_video_ffmpeg', side_effect=render), \
             patch.object(main, 'upload_result', new=AsyncMock(return_value=True)):
            await main.multi_quality_job(self.client, 7, 7, self.session(), 0, None, self.job, [1080, 720, 480])
        self.assertEqual(seen[0]['size'], 55)
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_verification_timeout_does_not_block_other_qualities(self):
        cancelled = []
        async def stuck(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)
        with patch.object(main.qe, 'QUALITY_VERIFY', True), \
             patch.object(main, 'MULTI_VERIFY_TIMEOUT_SECONDS', 0.01), \
             patch.object(main.ve, 'verify_output', side_effect=stuck):
            await self.run_batch()
        self.assertEqual(len(cancelled), 3)
        self.assertEqual(len(self.commits), 3)
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_quick_check_and_notice_failure_do_not_prevent_upload(self):
        seen = []
        async def verify(*args, **kwargs):
            seen.append(kwargs)
            return ({}, {})
        async def send(chat, text, **kwargs):
            if 'quick check:' in text:
                raise RuntimeError('report unavailable')
            return Message()
        self.client.send_message = AsyncMock(side_effect=send)
        with patch.object(main.qe, 'QUALITY_VERIFY', True), \
             patch.object(main.ve, 'verify_output', side_effect=verify), \
             patch.object(main.qe, 'comparison_report', return_value='report'):
            await self.run_batch()
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(x['quick'] and x['scaled_reference'] for x in seen))
        self.assertEqual(len(self.commits), 3)
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_upload_preparation_timeouts_continue_and_show_stage(self):
        async def stuck(*args, **kwargs):
            await asyncio.Event().wait()
        with patch.object(main, 'MULTI_METADATA_TIMEOUT_SECONDS', 0.01), \
             patch.object(main, 'MULTI_THUMB_TIMEOUT_SECONDS', 0.01), \
             patch.object(main, 'get_video_metadata', side_effect=stuck), \
             patch.object(main, 'generate_thumbnail', side_effect=stuck), \
             patch.object(main, 'safe_edit', new=AsyncMock()) as status:
            await self.run_batch()
        self.assertEqual(len(self.commits), 3)
        self.assertEqual(self.job['outcome'], 'completed')
        messages = [call.args[1] for call in status.await_args_list]
        self.assertTrue(any('Preparing 1080p for upload' in value for value in messages))
        self.assertTrue(any('Uploading 1080p' in value for value in messages))

    async def test_stubborn_verifier_cannot_stall_delivery(self):
        release = asyncio.Event()
        started = []
        async def stuck(*args, **kwargs):
            started.append(True)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
        try:
            with patch.object(main.qe, 'QUALITY_VERIFY', True), \
                 patch.object(main, 'MULTI_VERIFY_TIMEOUT_SECONDS', 0.01), \
                 patch.object(main, 'MULTI_VERIFY_CANCEL_GRACE_SECONDS', 0.01), \
                 patch.object(main.ve, 'verify_output', side_effect=stuck):
                await asyncio.wait_for(self.run_batch(), 2)
            self.assertEqual(len(started), 3)
            self.assertEqual(len(self.commits), 3)
            self.assertEqual(self.job['outcome'], 'completed')
        finally:
            release.set()
            await asyncio.sleep(0)

    async def test_cancellation_during_verify_does_not_upload(self):
        async def cancel(*args, **kwargs):
            self.job['cancelled'] = True
            await asyncio.Event().wait()
        with patch.object(main.qe, 'QUALITY_VERIFY', True), \
             patch.object(main, 'MULTI_VERIFY_TIMEOUT_SECONDS', 0.05), \
             patch.object(main.ve, 'verify_output', side_effect=cancel):
            await self.run_batch()
        self.assertEqual(self.events, [('render', 1080)])
        self.assertEqual(self.commits, [])
        self.assertEqual(self.job['outcome'], 'cancelled')

    async def test_partial_failure_retries_only_undelivered_versions(self):
        calls = []
        async def render(**kwargs):
            kwargs['output_path'].write_bytes(b'video')
            return True, 'ok'
        async def upload(*args, **kwargs):
            calls.append(args[3])
            return len(calls) == 1
        with patch.object(main, 'hardcode_video_ffmpeg', side_effect=render), \
             patch.object(main, 'upload_result', side_effect=upload):
            await main.multi_quality_job(self.client, 7, 7, self.session(), 0, None,
                                         self.job, [1080, 720, 480])
        self.assertEqual(calls, ['Movie.1080p.mkv', 'Movie.720p.mkv'])
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(self.job['outcome'], 'failed')
        self.assertFalse(list(Path(self.tmp.name).glob('multi_*')))


class SelectionFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_multiple_quality_buttons_and_start(self):
        uid = 998877
        info = {'height': 1080}
        lib = {'path': '/source.mkv', 'name': 'Film.1080p.mkv', 'info': info}
        session = {'srt_path': '/subtitle.srt', 'tk': {'audio': set(), 'subs': set(),
                   'spec': {'type': 'hardcode', 'start': 0, 'end': None}},
                   'quality_selection': {'token': 'test', 'selected': set(), 'source': '/source.mkv',
                                         'srt': '/subtitle.srt'}}
        callback = SimpleNamespace(message=Message(), answer=AsyncMock())
        with patch.dict(main.USER_DATA, {uid: session}), patch.object(main, 'lib_get', return_value=lib), \
             patch.object(main, 'safe_edit', new=AsyncMock()), patch.object(main, 'start_after_tracks', new=AsyncMock()) as start:
            await main.quality_callback(None, callback, 'quality:test:480', uid)
            await main.quality_callback(None, callback, 'quality:test:1080', uid)
            await main.quality_callback(None, callback, 'quality:test:go', uid)
            self.assertEqual(session['tk']['spec']['qualities'], [1080, 480])
            start.assert_not_awaited()
            self.assertNotIn('quality_selection', session)
            self.assertIn('quality_name_pending', session)
            self.assertTrue(await main.start_named_qualities(None, 7, uid, 'Custom.1080p'))
            self.assertEqual(session['tk']['spec']['multi_output_name'], 'Custom.1080p.mkv')
            start.assert_awaited_once()
            self.assertFalse(await main.start_named_qualities(None, 7, uid, 'Too late'))

    async def test_original_option_preserves_existing_single_output_flow(self):
        uid = 998879
        lib = {'path': '/source.mkv', 'name': 'Film.mkv', 'info': {'height': 720}}
        session = {'srt_path': '/subtitle.srt', 'tk': {'spec': {'type': 'hardcode'}},
                   'quality_selection': {'token': 'test', 'selected': {720}, 'source': '/source.mkv',
                                         'srt': '/subtitle.srt'}}
        callback = SimpleNamespace(message=Message(), answer=AsyncMock())
        with patch.dict(main.USER_DATA, {uid: session}), patch.object(main, 'lib_get', return_value=lib), \
             patch.object(main, 'safe_edit', new=AsyncMock()), patch.object(main, 'start_after_tracks', new=AsyncMock()) as start:
            await main.quality_callback(None, callback, 'quality:test:original', uid)
            self.assertNotIn('qualities', session['tk']['spec'])
            start.assert_awaited_once()

    async def test_stale_or_upscaled_selection_is_rejected(self):
        uid = 998878
        lib = {'path': '/source.mkv', 'name': 'Film.720p.mkv', 'info': {'height': 720}}
        session = {'srt_path': '/subtitle.srt', 'tk': {'spec': {'type': 'hardcode'}},
                   'quality_selection': {'token': 'test', 'selected': set(), 'source': '/source.mkv',
                                         'srt': '/subtitle.srt'}}
        callback = SimpleNamespace(message=Message(), answer=AsyncMock())
        with patch.dict(main.USER_DATA, {uid: session}), patch.object(main, 'lib_get', return_value=lib):
            await main.quality_callback(None, callback, 'quality:test:1080', uid)
            self.assertFalse(session['quality_selection']['selected'])
            callback.answer.assert_awaited_with('Invalid quality.', show_alert=True)
            callback.answer.reset_mock()
            await main.quality_callback(None, callback, 'quality:stale:720', uid)
            callback.answer.assert_awaited_with('This selection expired. Start again from /menu.', show_alert=True)


class DashboardQualityTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_rejects_upscaling_and_accepts_ordered_selection(self):
        from aiohttp import web
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / 'subtitle.srt'
            srt.write_text('subtitle')
            uid = 776655
            lib = {'path': '/source.mp4', 'name': 'source.mp4',
                   'info': {'height': 720, 'duration': 10, 'audio': [], 'subs': []}}
            session = {'srt_path': srt}
            payload = {'kind': 'hardcode', 'mode': 'fast', 'qualities': [1080]}
            async def start(client, chat, user, state):
                main.JOBS[user] = {'dashboard_id': 'test'}
            with patch.object(main, 'dashboard_request_user', return_value=uid), \
                 patch.object(main, 'dashboard_payload', new=AsyncMock(return_value=payload)), \
                 patch.object(main, 'lib_get', return_value=lib), \
                 patch.dict(main.USER_DATA, {uid: session}), patch.dict(main.JOBS, {}, clear=True), \
                 patch.dict(main.SYNC_WAIT, {}, clear=True), \
                 patch.object(main, 'start_after_tracks', side_effect=start):
                with self.assertRaises(web.HTTPBadRequest):
                    await main.dashboard_start_job(None)
                payload['qualities'] = [480, 720]
                response = await main.dashboard_start_job(None)
                self.assertEqual(response.status, 202)
                self.assertEqual(session['tk']['spec']['qualities'], [720, 480])


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required for the rendering integration test')
class RealFfmpegTests(unittest.IsolatedAsyncioTestCase):
    async def test_scale_and_subtitle_filter_in_one_encode(self):
        ffmpeg = shutil.which('ffmpeg')
        filters = subprocess.run([ffmpeg, '-hide_banner', '-filters'], capture_output=True, text=True, check=True).stdout
        if not re.search(r'\bass\s+V->V', filters):
            self.skipTest('FFmpeg was built without libass')
        encoders = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True, text=True, check=True).stdout
        if 'libx264' not in encoders:
            self.skipTest('FFmpeg was built without libx264')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, srt, ass = root / 'source.mp4', root / 'source.srt', root / 'frozen.ass'
            subprocess.run([ffmpeg, '-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                            '-i', 'color=c=blue:s=1920x1080:r=1:d=1', '-c:v', 'libx264',
                            '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', str(source)], check=True)
            srt.write_text('1\n00:00:00,000 --> 00:00:00,900\nHello subtitle\n')
            main.convert_srt_to_ass(srt, ass, style={'font': 'Noto Sans'})
            info = {'width': 1920, 'height': 1080, 'fps': 1}
            plan = {'v_br': 1000000, 'audio_idx': [], 'sub_idx': [], 'vargs': ['-c:v', 'libx264',
                    '-preset', 'ultrafast', '-pix_fmt', 'yuv420p'], 'aargs': ['-an'],
                    'faststart': True, 'audio_labels': [], 'audio_copied': 0,
                    'vlabel': 'H.264', 'speed': 'fast', 'policy': SimpleNamespace(label='Fast')}
            for quality, width in ((1080, 1920), (720, 1280), (480, 854)):
                output = root / f'{quality}.mp4'
                job = {'cancelled': False, 'multi_ass': str(ass), 'target_height': quality}
                ok, reason = await main.hardcode_video_ffmpeg(
                    source, srt, output, info, plan, 0, 1, False, None, Message(), job)
                self.assertTrue(ok, reason)
                self.assertTrue(ass.exists(), 'shared ASS must survive each encode')
                probe = subprocess.run([ffmpeg, '-hide_banner', '-i', str(output)], capture_output=True, text=True)
                self.assertRegex(probe.stderr, rf'\b{width}x{quality}\b')
                self.assertIn(f'scale=-2:{quality}', job['vf_info']['vf'])
                self.assertIn('ass=', job['vf_info']['vf'])
                if quality == 720:
                    self.assertIsNotNone(await main.ve._psnr(source, 0, output, 0, 'bottom', (1280, 720)))
                output.unlink()


    async def test_original_avi_ts_and_webm_containers(self):
        ffmpeg = shutil.which('ffmpeg')
        encoders = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
        if 'libx264' not in encoders or 'libvpx-vp9' not in encoders:
            self.skipTest('H.264 and VP9 encoders are required')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, srt, ass = root / 'source.mp4', root / 'source.srt', root / 'frozen.ass'
            subprocess.run([ffmpeg, '-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                            '-i', 'color=c=blue:s=854x480:r=1:d=1', '-c:v', 'libx264',
                            '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', str(source)], check=True)
            srt.write_text('1\n00:00:00,000 --> 00:00:00,900\nHello\n')
            main.convert_srt_to_ass(srt, ass, style={'font': 'Noto Sans'})
            info = {'width': 854, 'height': 480, 'fps': 1, 'duration': 1,
                    'audio': [], 'subs': [], 'pix_fmt': 'yuv420p', 'bit_depth': 8, 'chroma': '420'}
            for ext, muxer in (('.avi', 'avi'), ('.ts', 'mpegts'), ('.webm', 'matroska,webm')):
                policy = main.qe.EncodePolicy(mode='balanced', label='Balanced', cap_bps=1000000,
                                              source_bps=1000000, lossless=False, notes=[], warnings=[])
                original_plan = {'policy': policy, 'v_br': 1000000, 'audio_idx': [], 'sub_idx': [],
                                 'audio_labels': [], 'audio_copied': 0, 'speed': 'balanced'}
                with patch.object(main, 'build_plan', return_value=original_plan):
                    plan = main.build_multi_quality_plan(info, ext, 'balanced', set(), set(), 1)
                output = root / ('result' + ext)
                job = {'cancelled': False, 'multi_ass': str(ass), 'target_height': 480}
                ok, reason = await main.hardcode_video_ffmpeg(
                    source, srt, output, info, plan, 0, 1, False, None, Message(), job)
                self.assertTrue(ok, f'{ext}: {reason}')
                probe = subprocess.run([ffmpeg, '-hide_banner', '-i', str(output)], capture_output=True, text=True)
                self.assertIn(muxer, probe.stderr)
                self.assertRegex(probe.stderr, r'\b854x480\b')
                output.unlink()


    async def test_webm_converts_incompatible_audio(self):
        ffmpeg = shutil.which('ffmpeg')
        encoders = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
        if 'libvpx-vp9' not in encoders or 'libopus' not in encoders:
            self.skipTest('VP9 and Opus encoders are required')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, srt, ass, output = (root / 'source.mp4', root / 'source.srt',
                                        root / 'frozen.ass', root / 'result.webm')
            subprocess.run([ffmpeg, '-y', '-hide_banner', '-loglevel', 'error',
                            '-f', 'lavfi', '-i', 'color=c=blue:s=854x480:r=2:d=1',
                            '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=1',
                            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                            '-c:a', 'aac', '-shortest', str(source)], check=True)
            srt.write_text('1\n00:00:00,000 --> 00:00:00,900\nHello\n')
            main.convert_srt_to_ass(srt, ass, style={'font': 'Noto Sans'})
            track = {'codec': 'aac', 'lang': 'eng', 'title': '', 'channels': 1,
                     'bitrate': 64000, 'rate': 44100}
            info = {'width': 854, 'height': 480, 'fps': 2, 'duration': 1,
                    'audio': [track], 'subs': [], 'pix_fmt': 'yuv420p', 'bit_depth': 8, 'chroma': '420'}
            policy = main.qe.EncodePolicy(mode='balanced', label='Balanced', cap_bps=1000000,
                                          source_bps=1000000, lossless=False, notes=[], warnings=[])
            original_plan = {'policy': policy, 'v_br': 1000000, 'audio_idx': [0], 'sub_idx': [],
                             'audio_labels': [], 'audio_copied': 0, 'speed': 'balanced'}
            with patch.object(main, 'build_plan', return_value=original_plan):
                plan = main.build_multi_quality_plan(info, '.webm', 'balanced', {0}, set(), 1)
            self.assertIn('libopus', plan['aargs'])
            job = {'cancelled': False, 'multi_ass': str(ass), 'target_height': 480}
            ok, reason = await main.hardcode_video_ffmpeg(source, srt, output, info, plan, 0, 1,
                                                          False, None, Message(), job)
            self.assertTrue(ok, reason)
            probe = subprocess.run([ffmpeg, '-hide_banner', '-i', str(output)], capture_output=True, text=True)
            self.assertIn('Audio: opus', probe.stderr)
            self.assertIn('Video: vp9', probe.stderr)


if __name__ == '__main__':
    unittest.main()
