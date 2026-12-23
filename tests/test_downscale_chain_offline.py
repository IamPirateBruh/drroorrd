"""Dependency-free tests of the actual sequential delivery functions; no FFmpeg runs."""
import ast
import asyncio
import logging
import shutil
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from multi_quality import quality_filename, validate_qualities


def load_pipeline(namespace):
    source = Path(__file__).resolve().parents[1] / 'main.py'
    tree = ast.parse(source.read_text(encoding='utf-8'), str(source))
    names = {'promote_hardcoded_master', 'multi_quality_job'}
    functions = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
    future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *functions], type_ignores=[]))
    exec(compile(module, str(source), 'exec'), namespace)


class ChainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.library, self.outputs = root / 'library', root / 'outputs'
        self.library.mkdir(); self.outputs.mkdir()
        self.src = self.library / 'source.mkv'; self.src.write_bytes(b'original')
        self.srt = root / 'source.srt'; self.srt.write_text('subtitle')
        self.info = {'width': 1920, 'height': 1080, 'duration': 10, 'audio': [], 'subs': []}
        self.entry = {'path': str(self.src), 'name': 'Movie.1080p.mkv', 'info': self.info,
                      'expires': time.time() + 100, 'size': self.src.stat().st_size}
        self.entries = {7: self.entry}
        self.job = {'cancelled': False, 'retry_spec': {'kind': 'hardcode', 'qualities': [1080, 720, 480],
                                                       'source_path': str(self.src)}}
        self.events, self.previous = [], []
        self.upload_failure = None
        self.cancel_upload = None
        self.probe_failure = None
        self.persist_failure = None
        self.client = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace()))
        self.session = {'srt_path': self.srt, 'speed': 'fast'}
        async def hardcode(**kw):
            self.events.append(('hardcode', kw['job']['target_height']))
            kw['output_path'].write_bytes(b'1080')
            return True, 'ok'
        async def downscale(source, output, quality, plan, clip_secs, status, job):
            self.assertEqual(source, Path(self.entries[7]['path']))
            self.assertEqual(source.read_bytes(), str(self.events[-2][1]).encode())
            if self.previous:
                self.assertFalse(self.previous[-1].exists())
            self.previous.append(source)
            self.events.append(('downscale', quality))
            output.write_bytes(str(quality).encode())
            return True, 'ok'
        async def upload(client, chat, output, name, *args, **kwargs):
            quality = self.job['target_height']
            self.assertTrue(Path(self.entries[7]['path']).is_file())
            self.assertEqual(output.read_bytes(), str(quality).encode())
            self.events.append(('upload', quality))
            if quality == self.cancel_upload:
                self.job['cancelled'] = True
                return False
            return quality != self.upload_failure
        async def probe(path):
            quality = self.job['target_height']
            self.assertEqual(self.events[-1], ('upload', quality))
            if quality == self.probe_failure:
                raise RuntimeError('probe failed')
            return dict(self.info, width=quality * 16 // 9, height=quality)
        def persist(user, entry, strict=False):
            if self.persist_failure == self.job['target_height']:
                raise OSError('registration failed')
        def unlink(path):
            if path:
                Path(path).unlink(missing_ok=True)
        def retry(job, spec):
            job['retry_spec'] = dict(spec)
        ve = SimpleNamespace(probe_video=probe, probe_raw=AsyncMock(return_value={}),
                             build_caption=lambda *a: 'caption')
        policy = SimpleNamespace(label='fast')
        plan = {'policy': policy, 'a_total': 0, 'vlabel': 'H.264', 'audio_labels': []}
        import os
        self.ns = dict(asyncio=asyncio, Path=Path, os=os, uuid=uuid, time=time, shutil=shutil,
                       logger=logging.getLogger('offline-chain-test'), LIBRARY=self.entries,
                       LIBRARY_DIR=self.library, OUTPUT_DIR=self.outputs, SUB_FONT_FAMILY='font',
                       DEFAULT_SPEED='fast', CANCEL_KB=None, MULTI_METADATA_TIMEOUT_SECONDS=25,
                       TG_MAX_UPLOAD=10**9, ENCODE_SEM=asyncio.Semaphore(1),
                       lib_get=lambda uid: self.entries.get(uid), validate_qualities=validate_qualities,
                       quality_filename=quality_filename, access_check=lambda *a: (True, ''),
                       access_commit=lambda *a: None, build_multi_quality_plan=lambda *a, **kw: plan,
                       qe=SimpleNamespace(estimate_output_bytes=lambda *a: 1), ve=ve,
                       safe_edit=AsyncMock(), send_event_sticker=AsyncMock(),
                       cleanup_event_sticker=AsyncMock(), finish_job=AsyncMock(),
                       dashboard_history_set_retry=retry, persist_library_entry=persist,
                       convert_srt_to_ass=lambda src, dst, **kw: dst.write_text(src.read_text()),
                       hardcode_video_ffmpeg=hardcode, downscale_hardcoded_video=downscale,
                       caption_for_delivery=lambda caption, name: caption,
                       upload_result=upload, _unlink=unlink)
        load_pipeline(self.ns)

    async def run_job(self):
        await self.ns['multi_quality_job'](self.client, 7, 7, self.session, 0, None,
                                            self.job, [480, 1080, 720])

    async def test_success_uses_immediately_preceding_and_cleans_after_upload(self):
        await self.run_job()
        self.assertEqual(self.events, [('hardcode', 1080), ('upload', 1080), ('downscale', 720),
                                       ('upload', 720), ('downscale', 480), ('upload', 480)])
        self.assertEqual(self.job['outcome'], 'completed')
        self.assertFalse(self.src.exists())
        self.assertTrue(all(not p.exists() for p in self.previous))
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'480')
        self.assertEqual(self.entries[7]['info']['height'], 480)
        self.assertEqual(self.job['retry_spec']['qualities'], [])
        self.assertFalse(list(self.outputs.iterdir()))

    async def test_failed_second_upload_preserves_master(self):
        self.upload_failure = 720
        await self.run_job()
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'1080')
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(self.job['outcome'], 'failed')

    async def test_failed_third_upload_preserves_720(self):
        self.upload_failure = 480
        await self.run_job()
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'720')
        self.assertEqual(self.job['retry_spec']['qualities'], [480])
        self.assertEqual(self.job['outcome'], 'failed')

    async def test_cancelled_upload_preserves_previous(self):
        self.cancel_upload = 720
        await self.run_job()
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'1080')
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(self.job['outcome'], 'cancelled')

    async def test_chain_supports_additional_levels_without_changing_selection(self):
        # A hypothetical fourth choice exercises the loop; production selection is unchanged.
        self.ns['validate_qualities'] = lambda values, height: sorted(set(values), reverse=True)
        await self.ns['multi_quality_job'](self.client, 7, 7, self.session, 0, None,
                                           self.job, [360, 480, 1080, 720])
        self.assertEqual(self.events, [('hardcode', 1080), ('upload', 1080), ('downscale', 720),
                                       ('upload', 720), ('downscale', 480), ('upload', 480),
                                       ('downscale', 360), ('upload', 360)])
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'360')
        self.assertTrue(all(not p.exists() for p in self.previous))
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_retry_resumes_from_last_delivered_version(self):
        self.upload_failure = 480
        await self.run_job()
        source = Path(self.entries[7]['path'])
        self.assertEqual(source.read_bytes(), b'720')
        self.events[:] = [('downscale', 720), ('upload', 720)]
        self.previous.clear()
        self.upload_failure = None
        session = {'burned_source': True, 'multi_original_name': 'Movie.1080p.mkv', 'speed': 'fast'}
        await self.ns['multi_quality_job'](self.client, 7, 7, session, 0, None, self.job, [480])
        self.assertEqual(self.events[-2:], [('downscale', 480), ('upload', 480)])
        self.assertFalse(source.exists())
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'480')
        self.assertEqual(self.job['outcome'], 'completed')

    async def test_failed_registration_after_upload_keeps_previous_and_retries_this_step(self):
        self.persist_failure = 720
        await self.run_job()
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'1080')
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(self.job['retry_spec']['source_path'], self.entries[7]['path'])
        self.assertEqual(self.job['outcome'], 'failed')

    async def test_failed_metadata_after_upload_keeps_previous(self):
        self.probe_failure = 720
        await self.run_job()
        self.assertEqual(Path(self.entries[7]['path']).read_bytes(), b'1080')
        self.assertEqual(self.job['retry_spec']['qualities'], [720, 480])
        self.assertEqual(self.job['outcome'], 'failed')


if __name__ == '__main__':
    unittest.main()
