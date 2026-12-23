"""Regression tests for multi-quality selection and sequential delivery."""
import asyncio
import copy
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import json
import errno
import threading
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
        self.library = root / 'library'; self.library.mkdir()
        self.output_dir = root / 'outputs'; self.output_dir.mkdir()
        self.src = self.library / '7_100.mkv'; self.src.write_bytes(b'raw video')
        self.srt = root / 'source.srt'; self.srt.write_text('original subtitle')
        self.info = {'width': 1920, 'height': 1080, 'duration': 10, 'audio': [], 'subs': [], 'fps': 24}
        self.lib = {'path': str(self.src), 'name': 'Movie.1080p.mkv', 'size': self.src.stat().st_size,
                    'info': self.info, 'expires': time.time() + 3600, 'added': time.time(), 'raw': {}}
        self.job = {'cancelled': False, 'outcome': 'failed', 'retry_spec': {
            'kind': 'hardcode', 'qualities': [1080, 720, 480], 'source_path': str(self.src)}}
        self.client = SimpleNamespace(send_message=AsyncMock(return_value=Message()))
        self.events, self.commits, self.sources = [], [], []
        self.patches = [
            patch.object(main, 'OUTPUT_DIR', self.output_dir), patch.object(main, 'LIBRARY_DIR', self.library),
            patch.dict(main.LIBRARY, {7: self.lib}, clear=True), patch.dict(main.JOBS, {}, clear=True),
            patch.object(main, 'access_check', return_value=(True, '')),
            patch.object(main, 'access_commit', side_effect=lambda *a: self.commits.append(a)),
            patch.object(main, 'ENCODE_SEM', asyncio.Semaphore(1)),
            patch.object(main, 'build_plan', return_value={'policy': object(), 'a_total': 0,
                         'audio_labels': [], 'vlabel': 'H.264', 'vargs': ['-c:v', 'libx264'], 'faststart': False}),
            patch.object(main.qe, 'estimate_output_bytes', return_value=1024),
            patch.object(main, 'send_event_sticker', new=AsyncMock()),
            patch.object(main, 'cleanup_event_sticker', new=AsyncMock()),
            patch.object(main, 'finish_job', new=AsyncMock()), patch.object(main, 'safe_edit', new=AsyncMock()),
            patch.object(main.ve, 'probe_video', new=AsyncMock(side_effect=lambda path: dict(
                self.info, height=self.job.get('target_height', 1080)))),
            patch.object(main.ve, 'probe_raw', new=AsyncMock(return_value={'streams': []})),
            patch.object(main.ve, 'build_caption', return_value='caption'),
            patch.object(main, 'dashboard_history_set_retry', side_effect=lambda job, spec: job.update(retry_spec=dict(spec))),
            patch.object(main, 'convert_srt_to_ass', side_effect=lambda src, dst, **kw: dst.write_text(src.read_text())),
        ]
        for p in self.patches:
            p.start(); self.addCleanup(p.stop)

    def session(self):
        return {'srt_path': self.srt, 'speed': 'fast', 'delay_ms': 0,
                'keep_audio': set(), 'keep_subs': set(), 'style_snapshot': {'size': 48},
                'watermark_snapshot': 'brand'}

    async def run_batch(self, upload_behavior='success', qualities=(480, 1080, 720), session=None, allow_raw=False):
        async def hardcode(**kwargs):
            self.assertEqual(kwargs['video_path'], self.src)
            self.assertTrue(self.src.exists())
            self.assertEqual(Path(kwargs['job']['multi_ass']).read_text(), 'original subtitle')
            self.events.append(('hardcode', kwargs['job']['target_height']))
            kwargs['output_path'].write_bytes(b'hardcoded master')
            return True, 'ok'

        async def downscale(source, output, quality, plan, clip_secs, status, job):
            if not allow_raw:
                self.assertFalse(self.src.exists(), 'raw input should be deleted after master registration')
            self.assertEqual(source, Path(main.LIBRARY[7]['path']))
            expected = b'hardcoded master' if not self.sources else b'downscaled 720'
            self.assertEqual(source.read_bytes(), expected)
            if self.sources:
                self.assertFalse(self.sources[-1].exists(), 'preceding source survived the next successful upload')
            self.sources.append(source)
            self.assertFalse(output.exists(), 'previous temporary quality was not cleaned')
            self.events.append(('downscale', quality))
            output.write_bytes(f'downscaled {quality}'.encode())
            return True, 'ok'

        async def upload(client, chat_id, path, send_name, *args, **kwargs):
            self.assertTrue(path.exists())
            self.events.append(('upload', send_name))
            if len([x for x in self.events if x[0] == 'upload']) == 1:
                self.assertTrue(self.src.exists(), 'raw source was removed before upload completed')
            if upload_behavior == 'cancel':
                self.job['cancelled'] = True
                return False
            if upload_behavior == 'second_failure':
                return len([x for x in self.events if x[0] == 'upload']) != 2
            return upload_behavior != 'failure'

        with patch.object(main, 'hardcode_video_ffmpeg', side_effect=hardcode) as encode, \
             patch.object(main, 'downscale_hardcoded_video', side_effect=downscale) as scale, \
             patch.object(main, 'upload_result', side_effect=upload), \
             patch.object(main.ve, 'verify_output', side_effect=AssertionError('unexpected verification')):
            await main.multi_quality_job(self.client, 7, 7, session or self.session(), 0, None,
                                         self.job, list(qualities))
        return encode, scale

    async def test_hardcode_once_then_upload_downscale_and_retain(self):
        before = time.time()
        encode, scale = await self.run_batch()
        self.assertEqual(encode.await_count, 1)
        self.assertEqual(scale.await_count, 2)
        self.assertEqual(self.events, [('hardcode', 1080), ('upload', 'Movie.1080p.mkv'),
                                       ('downscale', 720), ('upload', 'Movie.720p.mkv'),
                                       ('downscale', 480), ('upload', 'Movie.480p.mkv')])
        entry = main.LIBRARY[7]
        self.assertFalse(self.src.exists())
        self.assertTrue(Path(entry['path']).is_file())
        self.assertTrue(entry['hardcoded_master'])
        self.assertEqual(entry['info']['height'], 480)
        self.assertEqual(Path(entry['path']).read_bytes(), b'downscaled 480')
        self.assertTrue(all(not path.exists() for path in self.sources))
        self.assertLessEqual(entry['expires'], time.time() + 12 * 3600)
        self.assertGreaterEqual(entry['expires'], before + 12 * 3600)
        self.assertEqual(self.job['retry_spec']['qualities'], [])
        self.assertEqual(len(self.commits), 3)
        self.assertEqual(self.job['outcome'], 'completed')
        self.assertFalse(list(self.output_dir.glob('multi_*')))
        self.assertTrue(json.loads(main.library_meta_path(7).read_text())['hardcoded_master'])
        old_expiry = entry['expires']; main.lib_touch(7, 600)
        self.assertEqual(entry['expires'], old_expiry)

    async def test_upload_failure_and_cancellation_keep_raw(self):
        for mode in ('failure', 'cancel'):
            with self.subTest(mode=mode):
                self.job['cancelled'] = False
                self.events.clear(); self.commits.clear()
                await self.run_batch(mode)
                self.assertTrue(self.src.exists())
                self.assertIs(main.LIBRARY[7], self.lib)
                self.assertEqual(self.events, [('hardcode', 1080), ('upload', 'Movie.1080p.mkv')])
                self.assertEqual(self.commits, [])
                self.assertEqual(self.job['outcome'], 'cancelled' if mode == 'cancel' else 'failed')

    async def test_partial_failure_keeps_master_and_retry_for_remaining(self):
        await self.run_batch('second_failure')
        self.assertFalse(self.src.exists())
        self.assertTrue(Path(main.LIBRARY[7]['path']).exists())
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertTrue(self.job['retry_spec']['burned_source'])
        self.assertEqual(self.job['retry_spec']['source_path'], main.LIBRARY[7]['path'])
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(self.job['outcome'], 'failed')

    async def test_first_selected_720p_becomes_master(self):
        encode, scale = await self.run_batch(qualities=(720, 480))
        self.assertEqual(encode.await_count, 1)
        self.assertEqual(scale.await_count, 1)
        self.assertEqual(self.events, [('hardcode', 720), ('upload', 'Movie.720p.mkv'),
                                       ('downscale', 480), ('upload', 'Movie.480p.mkv')])
        self.assertEqual(main.LIBRARY[7]['info']['height'], 480)
        self.assertFalse(self.src.exists())

    async def test_metadata_failure_leaves_original_and_records_delivery(self):
        with patch.object(main.ve, 'probe_video', side_effect=RuntimeError('ffprobe failed')):
            await self.run_batch()
        self.assertTrue(self.src.exists())
        self.assertIs(main.LIBRARY[7], self.lib)
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(self.job['outcome'], 'failed')
        self.assertIn('original was retained', self.job['error'])

    async def test_metadata_runs_only_after_each_upload(self):
        async def probe(path):
            quality = self.job['target_height']
            self.assertIn(('upload', f'Movie.{quality}p.mkv'), self.events)
            self.assertTrue(Path(main.LIBRARY[7]['path']).exists())
            return dict(self.info, height=quality)
        with patch.object(main.ve, 'probe_video', side_effect=probe):
            await self.run_batch()
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_cancellation_during_metadata_keeps_raw(self):
        async def probe(path):
            self.job['cancelled'] = True
            return dict(self.info)
        with patch.object(main.ve, 'probe_video', side_effect=probe):
            await self.run_batch()
        self.assertTrue(self.src.exists())
        self.assertEqual(self.job['outcome'], 'cancelled')
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(len(self.commits), 1)

    async def test_library_write_failure_never_deletes_original(self):
        with patch.object(main, 'persist_library_entry', side_effect=OSError('disk error')):
            await self.run_batch()
        self.assertTrue(self.src.exists())
        self.assertEqual(main.LIBRARY[7]['path'], str(self.src))
        self.assertEqual(len(self.commits), 1)
        self.assertEqual(self.job['outcome'], 'failed')

    async def test_raw_delete_failure_does_not_lose_master(self):
        original_unlink = Path.unlink
        def guarded(path, *args, **kwargs):
            if path == self.src:
                raise PermissionError('cannot delete')
            return original_unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', guarded):
            await self.run_batch(allow_raw=True)
        self.assertTrue(self.src.exists())
        self.assertTrue(Path(main.LIBRARY[7]['path']).exists())
        self.assertEqual(self.job['outcome'], 'completed')
        self.assertTrue(any('original could not be deleted' in str(c.args) for c in self.client.send_message.await_args_list))

    async def test_custom_name_and_single_quality(self):
        sess = dict(self.session(), multi_output_name='Custom.1080p.mkv')
        await self.run_batch(qualities=(1080,), session=sess)
        self.assertEqual(self.events, [('hardcode', 1080), ('upload', 'Custom.1080p.mkv')])
        self.assertEqual(main.LIBRARY[7]['name'], 'Custom.1080p.mkv')
        self.assertFalse(self.src.exists())

    async def test_retained_master_restores_and_remains_time_limited(self):
        await self.run_batch()
        saved = dict(main.LIBRARY[7]); main.LIBRARY.clear()
        self.assertEqual(await main.restore_library(), 1)
        self.assertTrue(main.LIBRARY[7]['hardcoded_master'])
        self.assertEqual(main.LIBRARY[7]['path'], saved['path'])
        self.assertEqual(main.LIBRARY[7]['expires'], saved['expires'])

    async def test_cross_volume_promotion_keeps_raw_until_copy_committed(self):
        output = self.output_dir / 'master.mkv'; output.write_bytes(b'master')
        original_replace = os.replace
        def replace(src, dst):
            if Path(src) == output:
                raise OSError(errno.EXDEV, 'different filesystem')
            return original_replace(src, dst)
        with patch.object(main.os, 'replace', side_effect=replace):
            master, removed = await main.promote_hardcoded_master(7, self.src, output,
                                                                   'Movie.1080p.mkv', self.info, {})
        self.assertTrue(removed)
        self.assertFalse(self.src.exists())
        self.assertEqual(master.read_bytes(), b'master')
        self.assertFalse(output.exists())

    async def test_cross_volume_copy_is_nonblocking_and_cancellation_keeps_raw(self):
        output = self.output_dir / 'master.mkv'; output.write_bytes(b'master')
        original_replace = os.replace
        original_copy = shutil.copy2
        started, release = threading.Event(), threading.Event()
        def replace(src, dst):
            if Path(src) == output:
                raise OSError(errno.EXDEV, 'different filesystem')
            return original_replace(src, dst)
        def copy(src, dst):
            started.set()
            if not release.wait(2):
                raise TimeoutError('test copy not released')
            return original_copy(src, dst)
        with patch.object(main.os, 'replace', side_effect=replace), \
             patch.object(main.shutil, 'copy2', side_effect=copy):
            task = asyncio.create_task(main.promote_hardcoded_master(7, self.src, output,
                                          'Movie.1080p.mkv', self.info, {}, self.job))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                self.assertFalse(task.done())
                self.assertTrue(self.src.exists())
                self.job['cancelled'] = True
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                await task
        self.assertTrue(self.src.exists())
        self.assertTrue(output.exists())
        self.assertEqual(list(self.library.glob('7_web_*')), [])
        self.assertIs(main.LIBRARY[7], self.lib)

    async def test_cross_volume_copy_does_not_delete_replaced_input(self):
        output = self.output_dir / 'master.mkv'; output.write_bytes(b'master')
        replacement = self.library / '7_200.mkv'; replacement.write_bytes(b'new source')
        original_replace, original_copy = os.replace, shutil.copy2
        started, release = threading.Event(), threading.Event()
        def replace(src, dst):
            if Path(src) == output:
                raise OSError(errno.EXDEV, 'different filesystem')
            return original_replace(src, dst)
        def copy(src, dst):
            started.set(); release.wait(2)
            return original_copy(src, dst)
        with patch.object(main.os, 'replace', side_effect=replace), \
             patch.object(main.shutil, 'copy2', side_effect=copy):
            task = asyncio.create_task(main.promote_hardcoded_master(7, self.src, output,
                                          'Movie.1080p.mkv', self.info, {}, self.job))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                main.LIBRARY[7] = dict(self.lib, path=str(replacement))
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, 'no longer the active'):
                await task
        self.assertTrue(self.src.exists())
        self.assertTrue(replacement.exists())
        self.assertTrue(output.exists())
        self.assertEqual(main.LIBRARY[7]['path'], str(replacement))
        self.assertEqual(list(self.library.glob('7_web_*')), [])

    async def test_downscale_watchdog_kills_stalled_process(self):
        job = {'cancelled': False}
        with patch.object(main.ve.UI, 'simple', new=AsyncMock()):
            ok, reason = await asyncio.wait_for(main.ve.run_ffmpeg_job(
                [sys.executable, '-c', 'import time;time.sleep(60)'], job, Message(),
                'Downscaling to 720p', 10, stall_timeout=0.1), 2)
        self.assertFalse(ok)
        self.assertEqual(reason, 'stalled')
        self.assertIsNone(job['proc'])

    async def test_promote_rejects_unmanaged_or_replaced_original(self):
        out = self.output_dir / 'x.mkv'; out.write_bytes(b'delivered')
        with self.assertRaises(RuntimeError):
            await main.promote_hardcoded_master(7, self.output_dir / 'external.mkv', out, 'x.mkv', self.info, {})
        self.assertTrue(self.src.exists())
        self.assertTrue(out.exists())

    async def test_retry_from_master_does_not_reapply_subtitles(self):
        await self.run_batch('second_failure')
        master = Path(main.LIBRARY[7]['path'])
        self.events.clear(); self.job['cancelled'] = False
        sess = {'burned_source': True, 'multi_original_name': 'Movie.1080p.mkv', 'speed': 'fast'}
        async def downscale(src, output, quality, plan, clip_secs, status, job):
            self.assertEqual(src, Path(main.LIBRARY[7]['path']))
            if quality == 720:
                self.assertEqual(src, master)
            else:
                self.assertFalse(master.exists())
                self.assertEqual(src.read_bytes(), b'lower')
            self.events.append(('downscale', quality)); output.write_bytes(b'lower')
            return True, 'ok'
        async def upload(client, chat, path, name, *args, **kwargs):
            self.events.append(('upload', name)); return True
        with patch.object(main, 'hardcode_video_ffmpeg', new=AsyncMock()) as hardcode, \
             patch.object(main, 'convert_srt_to_ass') as convert, \
             patch.object(main, 'downscale_hardcoded_video', side_effect=downscale), \
             patch.object(main, 'upload_result', side_effect=upload):
            await main.multi_quality_job(self.client, 7, 7, sess, 999, None, self.job, [720, 480])
        hardcode.assert_not_awaited(); convert.assert_not_called()
        self.assertEqual(self.events, [('downscale', 720), ('upload', 'Movie.720p.mkv'),
                                       ('downscale', 480), ('upload', 'Movie.480p.mkv')])
        self.assertFalse(master.exists())
        self.assertTrue(Path(main.LIBRARY[7]['path']).exists())
        self.assertEqual(main.LIBRARY[7]['info']['height'], 480)
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_downscale_command_copies_tracks_and_never_uses_ass(self):
        output = self.output_dir / 'lower.mkv'
        async def run(cmd, job, status, title, secs, stall_timeout=None):
            self.assertEqual(stall_timeout, main.STALL_TIMEOUT)
            self.assertEqual(cmd[cmd.index('-vf') + 1], 'scale=-2:720:flags=lanczos')
            self.assertNotIn('ass=', ' '.join(cmd))
            self.assertEqual(cmd[cmd.index('-c:a') + 1], 'copy')
            self.assertEqual(cmd[cmd.index('-c:s') + 1], 'copy')
            self.assertIn('0:a?', cmd); self.assertIn('0:s?', cmd)
            output.write_bytes(b'video')
            return True, 'ok'
        with patch.object(main.ve, 'run_ffmpeg_job', side_effect=run):
            ok, reason = await main.downscale_hardcoded_video(self.src, output, 720,
                          {'vargs': ['-c:v', 'libx264'], 'faststart': False}, 10, Message(), self.job)
        self.assertTrue(ok, reason)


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
    async def test_retry_from_master_without_subtitle_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / 'master.mkv'; master.write_bytes(b'master')
            uid = 776655
            lib = {'path': str(master), 'name': 'Movie.1080p.mkv', 'hardcoded_master': True,
                   'info': {'height': 1080, 'duration': 10, 'audio': [], 'subs': []}}
            spec = {'kind': 'hardcode', 'source_path': str(master), 'subtitle_path': '/gone',
                    'burned_source': True, 'qualities': [720, 480], 'start': 50, 'end': 60,
                    'multi_original_name': 'Movie.1080p.mkv'}
            class FakeDB:
                def __enter__(self): return self
                def __exit__(self, *args): pass
                def execute(self, *args): return self
                def fetchone(self): return {'retry_spec': json.dumps(spec)}
            async def start(client, chat, user, state):
                main.JOBS[user] = {'dashboard_id': 'test'}
            with patch.object(main, 'dashboard_request_user', return_value=uid), \
                 patch.object(main, 'dashboard_payload', new=AsyncMock(return_value={'job_id': 'a'})), \
                 patch.object(main, 'dashboard_db_connect', return_value=FakeDB()), \
                 patch.object(main, 'lib_get', return_value=lib), \
                 patch.dict(main.USER_DATA, {}, clear=True), patch.dict(main.JOBS, {}, clear=True), \
                 patch.object(main, 'start_after_tracks', side_effect=start):
                response = await main.dashboard_retry_job(None)
                self.assertEqual(response.status, 202)
                retry = main.USER_DATA[uid]['tk']['spec']
                self.assertTrue(retry['burned_source'])
                self.assertEqual((retry['start'], retry['end']), (0, None))
                self.assertEqual(retry['qualities'], [720, 480])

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


    @unittest.skipUnless(shutil.which('ffprobe'), 'FFprobe is required')
    async def test_real_batch_hardcodes_once_downscales_master_and_preserves_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); library = root / 'library'; library.mkdir()
            outdir = root / 'outputs'; outdir.mkdir()
            raw = library / '7_100.mkv'; hard_srt = root / 'hard.srt'
            soft1 = root / 'soft1.srt'; soft2 = root / 'soft2.srt'
            hard_srt.write_text('1\n00:00:01,200 --> 00:00:02,800\nVISIBLE TEXT\n')
            soft1.write_text('1\n00:00:00,000 --> 00:00:04,000\nSoft one\n')
            soft2.write_text('1\n00:00:00,000 --> 00:00:04,000\nSoft two\n')
            ffmpeg = shutil.which('ffmpeg')
            subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=c=blue:s=1920x1080:r=2:d=4', '-f', 'lavfi', '-i',
                            'sine=frequency=440:duration=4', '-f', 'lavfi', '-i',
                            'sine=frequency=880:duration=4', '-i', str(soft1), '-i', str(soft2),
                            '-map', '0:v', '-map', '1:a', '-map', '2:a', '-map', '3:s', '-map', '4:s',
                            '-c:v', 'libx264', '-threads', '1', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                            '-c:a', 'aac', '-c:s', 'srt', '-metadata:s:a:1', 'language=sin', str(raw)], check=True)
            info = await main.ve.probe_video(raw)
            lib = {'path': str(raw), 'name': 'Movie.1080p.mkv', 'size': raw.stat().st_size,
                   'info': info, 'expires': time.time() + 3600, 'added': time.time(), 'raw': {}}
            plan = {'policy': SimpleNamespace(label='Fast'), 'v_br': 1000000, 'audio_idx': [1], 'sub_idx': [1],
                    'vargs': ['-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '1', '-pix_fmt', 'yuv420p'],
                    'aargs': ['-c:a', 'copy'], 'sub_codec': 'copy', 'faststart': False,
                    'audio_labels': ['audio'], 'audio_copied': 1, 'a_total': 64000, 'vlabel': 'H.264', 'speed': 'fast'}
            job = {'cancelled': False, 'outcome': 'failed', 'retry_spec': {'kind': 'hardcode', 'source_path': str(raw)}}
            client = SimpleNamespace(send_message=AsyncMock(return_value=Message()))
            uploads = []
            async def upload(client, chat, path, name, *args, **kwargs):
                parsed = await main.ve.probe_video(path)
                frame = subprocess.run([ffmpeg, '-v', 'error', '-ss', '0.5', '-i', str(path), '-vf', 'scale=320:180',
                                        '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout
                bright = sum(1 for i in range(0, len(frame), 3) if frame[i] > 170 and frame[i+1] > 170 and frame[i+2] > 170)
                uploads.append((name, parsed, bright, raw.exists()))
                return True
            sess = {'srt_path': hard_srt, 'speed': 'fast', 'delay_ms': 0, 'keep_audio': {1}, 'keep_subs': {1},
                    'style_snapshot': {'size': 70}, 'watermark_snapshot': None}
            with patch.object(main, 'OUTPUT_DIR', outdir), patch.object(main, 'LIBRARY_DIR', library), \
                 patch.dict(main.LIBRARY, {7: lib}, clear=True), patch.dict(main.JOBS, {}, clear=True), \
                 patch.object(main, 'access_check', return_value=(True, '')), patch.object(main, 'access_commit'), \
                 patch.object(main, 'build_multi_quality_plan', return_value=plan), \
                 patch.object(main.qe, 'estimate_output_bytes', return_value=1024), \
                 patch.object(main, 'ENCODE_SEM', asyncio.Semaphore(1)), \
                 patch.object(main, 'send_event_sticker', new=AsyncMock()), \
                 patch.object(main, 'cleanup_event_sticker', new=AsyncMock()), \
                 patch.object(main, 'finish_job', new=AsyncMock()), patch.object(main, 'safe_edit', new=AsyncMock()), \
                 patch.object(main, 'dashboard_history_set_retry', side_effect=lambda job, spec: job.update(retry_spec=dict(spec))), \
                 patch.object(main, 'upload_result', side_effect=upload), \
                 patch.object(main.ve, 'verify_output', side_effect=AssertionError('verification should not run')), \
                 patch.object(main, 'hardcode_video_ffmpeg', wraps=main.hardcode_video_ffmpeg) as hardcode, \
                 patch.object(main, 'downscale_hardcoded_video', wraps=main.downscale_hardcoded_video) as downscale:
                await asyncio.wait_for(main.multi_quality_job(client, 7, 7, sess, 1, 3, job, [1080, 720, 480]), 90)
                self.assertEqual(job['outcome'], 'completed', job.get('error'))
                self.assertEqual(hardcode.await_count, 1)
                self.assertEqual(downscale.await_count, 2)
                self.assertEqual([x[1]['height'] for x in uploads], [1080, 720, 480])
                self.assertEqual([x[3] for x in uploads], [True, False, False])
                self.assertTrue(all(len(x[1]['audio']) == 1 and len(x[1]['subs']) == 1 for x in uploads))
                self.assertTrue(all(x[2] > 3 for x in uploads), f'Subtitles not visible in frames: {uploads}')
                self.assertTrue(all(abs(x[1]['duration'] - 2) < 0.5 for x in uploads))
                self.assertFalse(raw.exists())
                self.assertTrue(Path(main.LIBRARY[7]['path']).exists())
                self.assertTrue(main.LIBRARY[7]['hardcoded_master'])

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
                lower = root / ('lower' + ext)
                ok, reason = await main.downscale_hardcoded_video(output, lower, 360, plan, 1, Message(), job)
                self.assertTrue(ok, f'{ext} downscale: {reason}')
                lower_probe = subprocess.run([ffmpeg, '-hide_banner', '-i', str(lower)], capture_output=True, text=True)
                self.assertIn(muxer, lower_probe.stderr)
                self.assertRegex(lower_probe.stderr, r'\b640x360\b')
                output.unlink()
                lower.unlink()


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
