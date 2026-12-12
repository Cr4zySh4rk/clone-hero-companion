"""Chunked VP8 encodes: planning (lanes, running conversions, minimum durations), the frame-exact ffmpeg arguments,
falling back to one encode, part cleanup and cancellation (mocked), plus a real-ffmpeg frame-count check."""
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from chcompanion import cancel, hwvideo, ingame
from chcompanion.align import ffmpeg_path
from chcompanion.ingame import InGameError

FPS = 30000 / 1001


class Planning(unittest.TestCase):
    def test_lanes_follow_the_cpu_count(self):
        for cpus, want in ((None, 2), (1, 1), (2, 2), (4, 4), (8, 8), (16, 8), (64, 8)):
            with mock.patch("os.cpu_count", return_value=cpus):
                self.assertEqual(hwvideo.lanes(), want, cpus)

    def test_alone_uses_every_lane_and_concurrent_conversions_share(self):
        self.assertEqual(hwvideo.plan_chunks(226, 1, 4), 4)
        self.assertEqual(hwvideo.plan_chunks(226, 1, 8), 8)
        self.assertEqual(hwvideo.plan_chunks(226, 2, 8), 4)
        self.assertEqual(hwvideo.plan_chunks(226, 2, 4), 2)
        self.assertEqual(hwvideo.plan_chunks(226, 3, 4), 1)
        self.assertEqual(hwvideo.plan_chunks(226, 4, 4), 1)
        self.assertEqual(hwvideo.plan_chunks(226, 9, 4), 1)
        self.assertEqual(hwvideo.plan_chunks(226, 1, 2), 2)
        self.assertEqual(hwvideo.plan_chunks(226, 1, 1), 1)

    def test_short_videos_and_minimum_chunk_length(self):
        self.assertEqual(hwvideo.plan_chunks(39.9, 1, 4), 1)
        self.assertEqual(hwvideo.plan_chunks(40, 1, 4), 2)        # 20 s each
        self.assertEqual(hwvideo.plan_chunks(59.9, 1, 4), 2)
        self.assertEqual(hwvideo.plan_chunks(60, 1, 4), 3)
        self.assertEqual(hwvideo.plan_chunks(80, 1, 4), 4)
        self.assertEqual(hwvideo.plan_chunks(0, 1, 4), 1)

    def test_active_conversions_are_counted_thread_safely(self):
        seen = []
        with hwvideo.conversion() as a:
            seen.append(a)
            with hwvideo.conversion() as b:
                seen.append(b)
        with hwvideo.conversion() as c:
            seen.append(c)
        self.assertEqual(seen, [seen[0], seen[0] + 1, seen[0]])
        base = seen[0]
        ready, go, res = threading.Barrier(5), threading.Event(), []

        def one():
            with hwvideo.conversion() as n:
                ready.wait()
                res.append(n)
                go.wait()
        ts = [threading.Thread(target=one) for _ in range(4)]
        [t.start() for t in ts]
        ready.wait()
        go.set()
        [t.join() for t in ts]
        self.assertEqual(max(res), base + 3)
        with hwvideo.conversion() as n:
            self.assertEqual(n, base)

    def test_boundaries_are_frame_exact_and_cover_everything(self):
        plan = hwvideo.plan_frames(6780, FPS, 4)
        self.assertEqual([c.start for c in plan], [0, 1695, 3390, 5085])
        self.assertEqual([c.count for c in plan], [1695, 1695, 1695, None])
        self.assertEqual([c.limit for c in plan], [1695, 1695, 1695, None])
        self.assertEqual(plan[0].seek, 0.0)
        for c in plan[1:]:
            self.assertAlmostEqual(c.seek, (c.start - 0.5) / FPS, places=5)
            self.assertLess(c.seek, c.start / FPS)             # half a frame before the first frame it keeps
            self.assertGreater(c.seek, (c.start - 1) / FPS)    # but after the previous one
        odd = hwvideo.plan_frames(1349, FPS, 3)
        self.assertEqual(sum(c.count or 0 for c in odd[:-1]) + (1349 - odd[-1].start), 1349)

    def test_pad_belongs_to_chunk_zero_only(self):
        plan = hwvideo.plan_frames(1000, 25.0, 3, pad_frames=37)
        self.assertEqual(plan[0].pad_frames, 37)
        self.assertEqual(plan[0].limit, 333 + 37)
        self.assertTrue(all(c.pad_frames is None for c in plan[1:]))
        self.assertEqual(plan[0].limit + plan[1].limit + (1000 - plan[2].start), 1000 + 37)

    def test_fps_parsing_snaps_ntsc_and_rejects_variable_rates(self):
        cfr = "Stream #0:0: Video: h264 (High), yuv420p, 1280x720, 1000 kb/s, 29.97 fps, 29.97 tbr, 30k tbn"
        self.assertEqual(hwvideo.parse_fps(cfr), 30000 / 1001)
        self.assertEqual(hwvideo.parse_fps(cfr.replace("29.97", "25")), 25.0)
        self.assertEqual(hwvideo.parse_fps(cfr.replace("29.97 fps, 29.97 tbr", "59.94 fps, 59.94 tbr")), 60000 / 1001)
        self.assertEqual(hwvideo.parse_fps(cfr.replace("29.97 tbr", "1k tbr")), 0.0)       # VFR: fps != tbr
        self.assertEqual(hwvideo.parse_fps(cfr.replace("29.97 fps, ", "")), 0.0)
        self.assertEqual(hwvideo.parse_fps(""), 0.0)

    def test_pad_frames_filter(self):
        a = hwvideo.vp8_args(2, pad_frames=37)
        self.assertIn("tpad=start=37:color=black", a[a.index("-vf") + 1])
        self.assertNotIn("tpad", hwvideo.vp8_args(2, pad_frames=0)[hwvideo.vp8_args(2, pad_frames=0).index("-vf") + 1])
        pre, post = hwvideo.build(hwvideo.CPU, 1280, 720, 0.0, 2, 5)
        self.assertIn("tpad=start=5", post[post.index("-vf") + 1])
        cuda = hwvideo.HwPath("cuda", "NVIDIA", "", gpu_scale=True)
        pre, post = hwvideo.build(cuda, 1920, 1080, 0.0, 2, 5)
        self.assertIn("tpad=start=5", post[post.index("-vf") + 1])
        self.assertNotIn("scale_cuda", post[post.index("-vf") + 1])


class Fake:
    """Mocks everything ffmpeg-ish around _encode_chunked."""

    def __init__(self, frames=1349, fps=FPS, secs=45.0, got=None, fail_chunk=None, join_rc=0):
        self.calls, self.frames, self.fps, self.secs = [], frames, fps, secs
        self.got, self.fail_chunk, self.join_rc = got, fail_chunk, join_rc
        self.tmpdirs = []

    def encode(self, ff, src, dst, args, progress=None, total=0.0, pre=(), tick=None, slot=True):
        self.calls.append(SimpleNamespace(pre=list(pre), args=list(args), dst=Path(dst), slot=slot))
        self.tmpdirs.append(Path(dst).parent)
        if self.fail_chunk is not None and Path(dst).name == f"part{self.fail_chunk}.webm":
            raise InGameError("boom")
        if tick:
            tick(10)
        Path(dst).write_bytes(b"x")

    def run(self, cmd, **kw):
        if "concat" in cmd:
            if self.join_rc == 0:
                Path(cmd[-1]).write_bytes(b"joined")
            return SimpleNamespace(returncode=self.join_rc, stderr="", stdout="")
        raise AssertionError(cmd)

    def patches(self, expect_total):
        got = expect_total if self.got is None else self.got
        return [mock.patch.object(ingame, "_encode", self.encode),
                mock.patch.object(ingame, "run_process", self.run),
                mock.patch.object(hwvideo, "probe_fps", lambda ff, p: self.fps),
                mock.patch.object(hwvideo, "count_packets", lambda ff, p: self.frames),
                mock.patch.object(hwvideo, "codec_of", lambda ff, p: "vp8"),
                mock.patch.object(hwvideo, "count_frames", lambda ff, p: got)]


class Chunked(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.td, True)
        self.dst = self.td / "video.webm"
        self.info = {"w": 1280, "h": 720, "kbps": 0, "secs": 45.0}

    def run_it(self, fake, pad=0.0, chunks=3, path=hwvideo.CPU, expect=None, progress=None):
        pf = round(pad * FPS) if pad > 0.001 else 0
        expect = fake.frames + pf if expect is None else expect
        ps = fake.patches(expect)
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        return ingame._encode_chunked("ff", self.td / "src.mp4", self.dst, path, self.info, pad, progress, chunks)

    def leftovers(self):
        return sorted(p.name for p in self.td.iterdir())

    def test_chunk_arguments(self):
        f = Fake()
        self.assertTrue(self.run_it(f, chunks=3))
        self.assertEqual(len(f.calls), 3)
        calls = sorted(f.calls, key=lambda c: c.dst.name)
        plan = hwvideo.plan_frames(1349, FPS, 3)
        self.assertNotIn("-ss", calls[0].pre)
        for c, k in zip(calls[1:], plan[1:]):
            self.assertEqual(c.pre[c.pre.index("-ss") + 1], f"{k.seek:.6f}")
            self.assertLess(c.pre.index("-ss"), len(c.pre))     # it is an input option (the pre list)
        limits = [int(c.args[c.args.index("-frames:v") + 1]) if "-frames:v" in c.args else None for c in calls]
        self.assertEqual(limits[2], None)
        self.assertEqual(limits[0] + limits[1] + (1349 - plan[2].start), 1349)
        for c in calls:
            self.assertEqual(c.args[c.args.index("-threads") + 1], "1")
            self.assertEqual(c.args[c.args.index("-c:v") + 1], "libvpx")
            self.assertNotIn("tpad", " ".join(c.args))
            self.assertFalse(c.slot)                       # the whole conversion holds one encode slot
            self.assertEqual(c.dst.parent.parent, self.td)
        self.assertEqual(self.dst.read_bytes(), b"joined")
        self.assertEqual(self.leftovers(), ["video.webm"])

    def test_pad_only_on_the_first_chunk(self):
        f = Fake()
        self.assertTrue(self.run_it(f, pad=1.234, chunks=3))
        calls = sorted(f.calls, key=lambda c: c.dst.name)
        pad = round(1.234 * FPS)
        self.assertIn(f"tpad=start={pad}:color=black", " ".join(calls[0].args))
        self.assertEqual(int(calls[0].args[calls[0].args.index("-frames:v") + 1]),
                         hwvideo.plan_frames(1349, FPS, 3)[0].count + pad)
        for c in calls[1:]:
            self.assertNotIn("tpad", " ".join(c.args))

    def test_gpu_decode_path_keeps_its_input_options_per_chunk(self):
        f = Fake()
        vt = hwvideo.HwPath("videotoolbox", "VideoToolbox", "", rank=3)
        self.assertTrue(self.run_it(f, chunks=2, path=vt))
        for c in f.calls:
            self.assertEqual(c.pre[:2], ["-hwaccel", "videotoolbox"])

    def test_progress_is_combined_across_chunks(self):
        f = Fake()
        seen = []
        self.assertTrue(self.run_it(f, progress=seen.append))
        self.assertTrue(seen)          # 3 chunks x 10 frames of 1349 -> 2 %
        self.assertTrue(all("%" in m or "2" in m for m in seen))

    def fallback(self, fake, **kw):
        self.assertFalse(self.run_it(fake, **kw))
        self.assertFalse(self.dst.exists())
        self.assertEqual(self.leftovers(), [])

    def test_vfr_or_unknown_fps_falls_back_before_encoding(self):
        f = Fake(fps=0.0)
        self.fallback(f)
        self.assertEqual(f.calls, [])

    def test_frame_count_far_from_duration_is_vfr(self):
        f = Fake(frames=900)                      # 45 s at 29.97 fps would be 1349
        self.fallback(f)
        self.assertEqual(f.calls, [])

    def test_mismatched_frame_count_falls_back(self):
        self.fallback(Fake(got=1350))             # the very bug of naive cutting: one frame too many
        self.fallback(Fake(got=1348))
        self.fallback(Fake(got=1349 + 2), pad=1.234)
        self.fallback(Fake(got=0))

    def test_pad_allows_one_frame_of_rounding(self):
        self.assertTrue(self.run_it(Fake(got=1349 + 37 + 1), pad=1.234))

    def test_a_failing_chunk_falls_back_and_removes_parts(self):
        f = Fake(fail_chunk=1)
        self.fallback(f)

    def test_failed_join_falls_back(self):
        self.fallback(Fake(join_rc=1))

    def test_cancel_stops_every_chunk_and_removes_parts(self):
        started = threading.Barrier(4)
        ended = []
        stops = []

        def blocking(ff, src, dst, args, progress=None, total=0.0, pre=(), tick=None, slot=True):
            ev = cancel.current()
            stops.append(ev)
            Path(dst).write_bytes(b"partial")
            started.wait(5)
            ev.wait(10)
            ended.append(Path(dst).name)
            cancel.check()                       # what _encode does after ffmpeg is killed
            raise AssertionError("not cancelled")

        f = Fake()
        ps = f.patches(1349)
        ps[0] = mock.patch.object(ingame, "_encode", blocking)
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        job = threading.Event()
        out = {}

        def worker():
            with cancel.bind(job):
                try:
                    ingame._encode_chunked("ff", self.td / "src.mp4", self.dst, hwvideo.CPU, self.info, 0.0, None, 3)
                except BaseException as e:       # noqa: BLE001
                    out["exc"] = e
        t = threading.Thread(target=worker)
        t.start()
        started.wait(5)
        t0 = time.time()
        job.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - t0, 3)
        self.assertIsInstance(out.get("exc"), cancel.Cancelled)
        self.assertEqual(len(ended), 3)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len({id(s) for s in stops}), 1)     # chunks share one stop event derived from the job's

    def test_encode_vp8_falls_back_to_the_single_encode_and_uses_it_on_short_videos(self):
        calls = []

        def single(ff, src, dst, args, progress=None, total=0.0, pre=(), **kw):
            calls.append(kw)
            Path(dst).write_bytes(b"one")
        info = {"w": 1280, "h": 720, "kbps": 0, "secs": 100.0}
        with mock.patch.object(ingame, "_ffmpeg", lambda: "ff"), mock.patch.object(ingame, "media_info", lambda p: info), \
                mock.patch.object(hwvideo, "plan", lambda: [hwvideo.CPU]), mock.patch.object(ingame, "_encode", single), \
                mock.patch.object(hwvideo, "lanes", lambda: 4), \
                mock.patch.object(ingame, "_encode_chunked", return_value=False) as ch:
            ingame.encode_vp8(self.td / "a.mp4", self.dst)
            self.assertEqual(ch.call_args[0][-1], 4)
            self.assertEqual(self.dst.read_bytes(), b"one")
            info["secs"] = 30.0
            ch.reset_mock()
            ingame.encode_vp8(self.td / "a.mp4", self.dst)
            ch.assert_not_called()
        with mock.patch.object(ingame, "_ffmpeg", lambda: "ff"), mock.patch.object(ingame, "media_info", lambda p: info), \
                mock.patch.object(hwvideo, "lanes", lambda: 4), mock.patch.object(ingame, "_encode", single), \
                mock.patch.object(ingame, "_encode_chunked", return_value=True) as ch:
            info["secs"] = 100.0
            gpu = hwvideo.HwPath("vaapi_enc", "VAAPI", "VAAPI", "/dev/dri/renderD128")
            with mock.patch.object(hwvideo, "plan", lambda: [gpu]), \
                    mock.patch.object(hwvideo, "count_frames", lambda ff, p: 0), \
                    mock.patch.object(hwvideo, "verify_output", lambda *a: True):
                ingame.encode_vp8(self.td / "a.mp4", self.dst)
            ch.assert_not_called()                        # the GPU encoder path is never chunked


FF = ffmpeg_path()


@unittest.skipUnless(FF, "ffmpeg is not available")
class RealFfmpeg(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        cls.src = cls.dir / "src.mp4"
        r = subprocess.run([FF, "-v", "error", "-y", "-f", "lavfi", "-i",
                            "testsrc2=size=320x180:rate=30000/1001:duration=45", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                            "-preset", "ultrafast", str(cls.src)], capture_output=True, text=True)
        if r.returncode:
            raise unittest.SkipTest("cannot make a test clip: " + r.stderr[-200:])
        cls.frames = hwvideo.count_frames(FF, cls.src)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def chunked(self, pad, chunks=3):
        dst = self.dir / f"c{chunks}_{pad}.webm"
        info = ingame.media_info(self.src)
        with mock.patch.object(ingame, "_ffmpeg", lambda: FF):
            ok = ingame._encode_chunked(FF, self.src, dst, hwvideo.CPU, info, pad, None, chunks)
        return ok, dst

    def test_three_chunks_have_exactly_the_source_frames(self):
        self.assertGreater(self.frames, 1300)
        t = time.time()
        ok, dst = self.chunked(0.0)
        took = time.time() - t
        self.assertTrue(ok)
        self.assertEqual(hwvideo.codec_of(FF, dst), "vp8")
        self.assertEqual(hwvideo.count_frames(FF, dst), self.frames)       # decodes without errors
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith(".chc-parts")], [])
        single = self.dir / "single.webm"
        t = time.time()
        with mock.patch.object(ingame, "_ffmpeg", lambda: FF):
            ingame._encode(FF, self.src, single, hwvideo.build(hwvideo.CPU, 320, 180)[1])
        print(f"\nreal ffmpeg, {self.frames} frames: chunked x3 {took:.1f} s, single {time.time() - t:.1f} s")
        self.assertEqual(hwvideo.count_frames(FF, single), self.frames)

    def test_three_chunks_with_a_pad_match_the_single_encode(self):
        pad = 1.234
        ok, dst = self.chunked(pad)
        self.assertTrue(ok)
        single = self.dir / "single_pad.webm"
        with mock.patch.object(ingame, "_ffmpeg", lambda: FF):
            ingame._encode(FF, self.src, single, hwvideo.build(hwvideo.CPU, 320, 180, pad)[1])
        self.assertEqual(hwvideo.count_frames(FF, dst), hwvideo.count_frames(FF, single))
        self.assertEqual(hwvideo.count_frames(FF, dst), self.frames + round(pad * FPS))


if __name__ == "__main__":
    unittest.main()
