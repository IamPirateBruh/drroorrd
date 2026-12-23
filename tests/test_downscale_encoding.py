"""Verify lower-resolution FFmpeg commands without starting FFmpeg or Telegram."""
import ast
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from multi_quality import downscale_video_args


class DownscaleVideoArgsTests(unittest.TestCase):
    def plan(self, encoder, lossless=False):
        settings = {
            'libx264': ['-preset', 'veryfast', '-pix_fmt', 'yuv420p'],
            'libx265': ['-preset', 'superfast', '-pix_fmt', 'yuv420p10le',
                        '-profile:v', 'main10', '-tag:v', 'hvc1',
                        '-x265-params', 'log-level=error'],
            'libaom-av1': ['-cpu-used', '6', '-pix_fmt', 'yuv420p10le', '-b:v', '0'],
            'libsvtav1': ['-preset', '6', '-pix_fmt', 'yuv420p'],
            'libvpx-vp9': ['-deadline', 'good', '-cpu-used', '5', '-pix_fmt', 'yuv420p',
                           '-b:v', '1000000'],
        }
        return {'policy': SimpleNamespace(lossless=lossless),
                'vargs': ['-c:v', encoder, *settings[encoder], '-crf', '14',
                          '-maxrate', '2000000', '-bufsize', '4000000',
                          '-color_primaries', 'bt709', '-color_trc', 'bt709',
                          '-colorspace', 'bt709', '-color_range', 'tv']}

    def test_lossy_codecs_have_independent_resolution_crf_without_master_limits(self):
        for encoder in ('libx264', 'libx265', 'libaom-av1', 'libsvtav1', 'libvpx-vp9'):
            for height, expected in ((720, '21'), (480, '23')):
                with self.subTest(encoder=encoder, height=height):
                    plan = self.plan(encoder)
                    before = copy.deepcopy(plan)
                    args = downscale_video_args(plan, height)
                    values = dict(zip(args[::2], args[1::2]))
                    self.assertEqual(values['-c:v'], encoder)
                    self.assertEqual(values['-crf'], expected)
                    self.assertNotIn('-maxrate', values)
                    self.assertNotIn('-bufsize', values)
                    self.assertEqual(values.get('-b:v'), '0' if encoder in ('libaom-av1', 'libvpx-vp9') else None)
                    self.assertEqual(values['-color_primaries'], 'bt709')
                    self.assertEqual(values['-pix_fmt'], dict(zip(plan['vargs'][::2], plan['vargs'][1::2]))['-pix_fmt'])
                    if encoder == 'libx265':
                        self.assertEqual(values['-profile:v'], 'main10')
                        self.assertEqual(values['-tag:v'], 'hvc1')
                    self.assertEqual(plan['vargs'], before['vargs'])
                    self.assertEqual(plan['policy'].lossless, before['policy'].lossless)

    def test_lossless_modes_remain_lossless_and_drop_master_limits(self):
        cases = {
            'libx264': ('-qp', '0'),
            'libx265': ('-x265-params', 'log-level=error:lossless=1'),
            'libaom-av1': ('-aom-params', 'lossless=1'),
            'libvpx-vp9': ('-lossless', '1'),
        }
        for encoder, (key, value) in cases.items():
            for height in (720, 480):
                with self.subTest(encoder=encoder, height=height):
                    args = downscale_video_args(self.plan(encoder, lossless=True), height)
                    values = dict(zip(args[::2], args[1::2]))
                    self.assertEqual(values[key], value)
                    self.assertNotIn('-maxrate', values)
                    self.assertNotIn('-bufsize', values)
                    self.assertNotIn(values.get('-crf'), ('21', '23'))

    def test_unconfigured_height_preserves_existing_crf(self):
        args = downscale_video_args(self.plan('libx264'), 360)
        self.assertEqual(args[args.index('-crf') + 1], '14')


class DownscaleCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_command_builder_uses_quality_settings_and_copies_tracks(self):
        path = Path(__file__).resolve().parents[1] / 'main.py'
        tree = ast.parse(path.read_text(encoding='utf-8'), str(path))
        function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                        and node.name == 'downscale_hardcoded_video')
        module = ast.fix_missing_locations(ast.Module(body=[
            ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), function
        ], type_ignores=[]))
        captured = []
        async def run(cmd, job, status, title, seconds, stall_timeout=None):
            captured.append((cmd, title, stall_timeout))
            Path(cmd[-1]).write_bytes(b'mocked output')
            return True, 'ok'
        ns = {'asyncio': asyncio, 'Path': Path, 've': SimpleNamespace(run_ffmpeg_job=run),
              'downscale_video_args': downscale_video_args, 'STALL_TIMEOUT': 900}
        exec(compile(module, str(path), 'exec'), ns)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'master.mp4'; source.write_bytes(b'mocked source')
            plan = {'policy': SimpleNamespace(lossless=False), 'faststart': True,
                    'vargs': ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18',
                              '-maxrate', '5000000', '-bufsize', '10000000', '-pix_fmt', 'yuv420p']}
            original = list(plan['vargs'])
            for height, crf in ((720, '21'), (480, '23')):
                output = root / f'{height}.mp4'
                ok, reason = await ns['downscale_hardcoded_video'](source, output, height, plan, 10, None, {})
                self.assertTrue(ok, reason)
                cmd, title, timeout = captured[-1]
                self.assertEqual(cmd[cmd.index('-vf') + 1], f'scale=-2:{height}:flags=lanczos')
                self.assertEqual(cmd[cmd.index('-crf') + 1], crf)
                self.assertEqual(cmd[cmd.index('-c:a') + 1], 'copy')
                self.assertEqual(cmd[cmd.index('-c:s') + 1], 'copy')
                self.assertNotIn('-maxrate', cmd)
                self.assertNotIn('-bufsize', cmd)
                self.assertEqual(cmd[cmd.index('-movflags') + 1], '+faststart')
                self.assertEqual(timeout, 900)
                self.assertEqual(title, f'Downscaling to {height}p')
                self.assertEqual(plan['vargs'], original)
