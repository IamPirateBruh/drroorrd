"""Offline coverage of Telegram retention and cancellable verification helpers."""
import asyncio
import json
import os
import sys
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

for key, value in {'API_ID': '1234567', 'API_HASH': 'dummy',
                   'BOT_TOKEN': '12345:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
                   'ADMIN_IDS': '1', 'STICKER_ADMIN_IDS': '1', 'LOG_TO_FILE': '0'}.items():
    os.environ.setdefault(key, value)
import main
import video_engine


class RetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_caps_telegram_expiry_and_deletes_expired(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, 'LIBRARY_DIR', Path(tmp)), \
             patch.dict(main.LIBRARY, {}, clear=True):
            path = Path(tmp) / '987_123.mp4'
            path.write_bytes(b'video')
            added = time.time() - 13 * 3600
            (Path(tmp) / '.987.library.json').write_text(json.dumps({
                'file': path.name, 'name': 'video.mp4', 'added': added,
                'expires': time.time() + 3600, 'telegram_original': True}))
            self.assertEqual(await main.restore_library(), 0)
            self.assertFalse(path.exists())
            self.assertFalse((Path(tmp) / '.987.library.json').exists())

    async def test_telegram_expiry_not_extended_and_orphans_safe(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, 'LIBRARY_DIR', Path(tmp)), \
             patch.dict(main.LIBRARY, {}, clear=True), patch.dict(main.JOBS, {}, clear=True):
            now = time.time()
            current = Path(tmp) / '7_1.mp4'; current.write_bytes(b'a')
            orphan = Path(tmp) / '7_2.mp4'; orphan.write_bytes(b'b')
            busy = Path(tmp) / '8_1.mp4'; busy.write_bytes(b'c')
            web = Path(tmp) / '9_web_abc.mp4'; web.write_bytes(b'd')
            for p in (current, orphan, busy, web):
                os.utime(p, (now - 13 * 3600, now - 13 * 3600))
            main.LIBRARY[7] = {'path': str(current), 'expires': now + 10, 'telegram_original': True}
            main.JOBS[8] = {}
            main.lib_touch(7, 300)
            self.assertEqual(main.LIBRARY[7]['expires'], now + 10)
            main.cleanup_expired_telegram_orphans(now)
            self.assertTrue(current.exists()); self.assertFalse(orphan.exists())
            self.assertTrue(busy.exists()); self.assertTrue(web.exists())


class VerificationProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_noisy_subprocess_timeout_drains_and_reaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'noisy-pid'
            code = ('import os,time,sys;open(sys.argv[1],"w").write(str(os.getpid()));'
                    'sys.stdout.write("x"*200000);sys.stdout.flush();'
                    'sys.stderr.write("y"*200000);sys.stderr.flush();time.sleep(60)')
            rc, _, err = await asyncio.wait_for(
                video_engine._capture([sys.executable, '-c', code, str(pidfile)], 0.3), 3)
            self.assertEqual((rc, err), (-9, 'timeout'))
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pidfile.read_text()), 0)

    async def test_quick_verification_skips_expensive_metrics(self):
        info = {'width': 1920, 'height': 1080, 'duration': 10, 'fps': 24,
                'v_codec': 'h264', 'bit_depth': 8, 'audio': []}
        plan = {'policy': type('Policy', (), {'lossless': True})(), 'audio_idx': []}
        with patch.object(video_engine, 'probe_video', return_value=info), \
             patch.object(video_engine, 'probe_raw', return_value={'streams': []}), \
             patch.object(video_engine, 'decode_check', return_value=(True, '')) as decode, \
             patch.object(video_engine.qe, 'metric_filters_available', side_effect=AssertionError('expensive check')), \
             patch.object(video_engine, 'lossless_frame_check', side_effect=AssertionError('lossless check')):
            _, checks = await video_engine.verify_output(Path('source'), info, Path('out'), plan, 0, 10,
                                                          Path('subs'), 0, {'vf_info': {'vf': 'x'}},
                                                          scaled_reference=True, quick=True)
        decode.assert_awaited_once_with(Path('out'), 10, quick=True)
        self.assertTrue(checks['playable'])
        self.assertNotIn('subtitle_text', checks)
        self.assertNotIn('quality_text', checks)
        self.assertNotIn('lossless_text', checks)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg and FFprobe are required')
    async def test_real_hardcoded_resolutions_pass_quick_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, srt, ass = root / 'source.mp4', root / 'sub.srt', root / 'sub.ass'
            srt.write_text('1\n00:00:00,000 --> 00:00:01,900\nTest subtitles\n')
            subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=c=blue:s=1920x1080:r=2:d=2', '-c:v', 'libx264',
                            '-preset', 'ultrafast', '-threads', '1', '-pix_fmt', 'yuv420p', str(source)], check=True)
            main.convert_srt_to_ass(srt, ass)
            source_info = await video_engine.probe_video(source)
            plan = {'policy': type('Policy', (), {'lossless': False})(), 'audio_idx': []}
            for height in (1080, 720, 480):
                out = root / f'{height}.mp4'
                subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(source), '-vf',
                                f'scale=-2:{height},ass={ass}', '-c:v', 'libx264', '-preset',
                                'ultrafast', '-threads', '1', '-pix_fmt', 'yuv420p', str(out)], check=True)
                out_info, checks = await asyncio.wait_for(video_engine.verify_output(
                    source, source_info, out, plan, 0, 2, srt, 0, {}, scaled_reference=True, quick=True), 20)
                self.assertEqual(out_info['height'], height)
                self.assertTrue(checks['complete'])
                self.assertTrue(checks['playable'])

    async def test_capture_timeout_and_cancellation_reap_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / 'pid'
            code = 'import os,time,sys;open(sys.argv[1],"w").write(str(os.getpid()));time.sleep(60)'
            rc, _, err = await video_engine._capture([sys.executable, '-c', code, str(pidfile)], 0.2)
            self.assertEqual((rc, err), (-9, 'timeout'))
            pid = int(pidfile.read_text())
            with self.assertRaises(ProcessLookupError): os.kill(pid, 0)
            pidfile.unlink()
            task = asyncio.create_task(video_engine._capture([sys.executable, '-c', code, str(pidfile)], 10))
            for _ in range(100):
                if pidfile.exists(): break
                await asyncio.sleep(0.01)
            pid = int(pidfile.read_text())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            with self.assertRaises(ProcessLookupError): os.kill(pid, 0)
