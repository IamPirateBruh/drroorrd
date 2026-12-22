"""Offline coverage of Telegram retention and cancellable verification helpers."""
import asyncio
import json
import os
import sys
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
