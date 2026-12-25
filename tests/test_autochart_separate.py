"""Auto-chart source separation: the numpy STFT, segmenting, model download. Runs without the real model;
the pieces that need ffmpeg are skipped where there is none."""
import hashlib
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["CHC_NO_TELEMETRY"] = "1"

import numpy as np

from chcompanion import cancel
from chcompanion.align import ffmpeg_path
from chcompanion.autochart import models
from chcompanion.autochart import separate as sep


class StftTest(unittest.TestCase):
    def test_shape_matches_demucs(self):
        z = sep.spec(np.zeros((2, sep.SEGMENT), np.float32))
        self.assertEqual(z.shape, (2, 2048, 336))
        self.assertEqual(z.dtype, np.complex64)

    def test_round_trip(self):
        rng = np.random.default_rng(1)
        for length in (44100, 1024 * 50, sep.SEGMENT):
            x = rng.standard_normal((2, length)).astype(np.float32)
            # the Nyquist bin is thrown away, so use a signal that has nothing there
            x = np.fft.rfft(x)
            x[:, int(x.shape[1] * 0.9):] = 0
            x = np.fft.irfft(x, n=length).astype(np.float32)
            y = sep.ispec(sep.spec(x), length)
            self.assertEqual(y.shape, x.shape)
            # demucs drops the outer frames, so the first and last window are only approximate
            err = (y - x)[:, sep.N_FFT:-sep.N_FFT]
            self.assertLess(np.sqrt(np.mean(err ** 2)), 1e-3 * np.sqrt(np.mean(x ** 2)))

    def test_leading_dimensions(self):
        x = np.random.default_rng(2).standard_normal((3, 2, 20000)).astype(np.float32)
        z = sep.spec(x)
        self.assertEqual(z.shape[:2], (3, 2))
        np.testing.assert_allclose(sep.spec(x[1, 0]), z[1, 0], atol=1e-6)
        np.testing.assert_allclose(sep.ispec(z, 20000)[2, 1], sep.ispec(z[2, 1], 20000), atol=1e-6)

    def test_complex_as_channels(self):
        z = (np.arange(2 * 4 * 3) + 1j * np.arange(2 * 4 * 3)[::-1]).reshape(2, 4, 3).astype(np.complex64)
        m = sep.magnitude(z)
        self.assertEqual(m.shape, (4, 4, 3))
        np.testing.assert_array_equal(m[1], z[0].imag)
        np.testing.assert_array_equal(sep.unmagnitude(m[None])[0], z)


def fake_model(x):
    return np.stack([x * (i + 1) for i in range(4)])


class SegmentTest(unittest.TestCase):
    def test_overlap_add_is_exact_for_any_length(self):
        rng = np.random.default_rng(3)
        for n in (1, 999, 1000, 1001, 2500, 7777):
            x = rng.standard_normal((2, n)).astype(np.float32)
            y = sep.apply_model(x, fake_model, segment=1000)
            self.assertEqual(y.shape, (4, 2, n))
            for i in range(4):
                np.testing.assert_allclose(y[i], x * (i + 1), rtol=1e-5, atol=1e-5)

    def test_every_segment_is_full_length_with_context(self):
        x = np.arange(1, 2 * 2300 + 1, dtype=np.float32).reshape(2, 2300)
        seen = []

        def model(s):
            seen.append(s.copy())
            return fake_model(s)

        sep.apply_model(x, model, segment=1000)
        self.assertEqual([s.shape for s in seen], [(2, 1000)] * 4)      # offsets 0, 750, 1500, 2250
        np.testing.assert_array_equal(seen[1], x[:, 750:1750])
        # the last chunk (50 samples) sits in the middle: real audio before it, zeros after the song
        np.testing.assert_array_equal(seen[3][:, :525], x[:, 1775:])
        self.assertFalse(seen[3][:, 525:].any())

    def test_progress(self):
        got = []
        sep.apply_model(np.ones((2, 2000), np.float32), fake_model, got.append, segment=1000)
        self.assertEqual(got, [0.0, 1 / 3, 2 / 3, 1.0])

    def test_cancel(self):
        event, calls = threading.Event(), []

        def model(s):
            calls.append(1)
            event.set()
            return fake_model(s)

        with self.assertRaises(cancel.Cancelled):
            sep.apply_model(np.ones((2, 5000), np.float32), model, cancel=event, segment=1000)
        self.assertEqual(len(calls), 1)
        with cancel.bind(event), self.assertRaises(cancel.Cancelled):   # the job's own event works too
            sep.apply_model(np.ones((2, 100), np.float32), model, segment=1000)

    def test_separate_array_names_and_normalisation(self):
        x = (np.random.default_rng(4).standard_normal((2, 3000)) * 0.1 + 0.02).astype(np.float32)
        out = sep.separate_array(x, fake_model, segment=1000)
        self.assertEqual(tuple(out), ("drums", "bass", "other", "vocals"))
        np.testing.assert_allclose(out["drums"], x, atol=1e-5)
        silent = sep.separate_array(np.zeros((2, 500), np.float32), fake_model, segment=1000)
        self.assertFalse(np.isnan(silent["bass"]).any())
        with self.assertRaises(sep.SeparationError):
            sep.separate_array(np.zeros((1, 500)), fake_model)

    def test_missing_onnxruntime_is_a_clear_error(self):
        with mock.patch.dict(sys.modules, {"onnxruntime": None}):
            with self.assertRaisesRegex(sep.SeparationError, "onnxruntime"):
                sep.OnnxModel("model.onnx")


@unittest.skipUnless(ffmpeg_path(), "needs ffmpeg")
class AudioFileTest(unittest.TestCase):
    def test_write_and_decode(self):
        t = np.arange(sep.SR) / sep.SR
        x = np.stack([np.sin(2 * np.pi * 440 * t), np.sin(2 * np.pi * 220 * t)]).astype(np.float32) * 0.4
        with tempfile.TemporaryDirectory() as tmp:
            for fmt in ("ogg", "opus"):
                files = sep.write_stems({"bass": x}, Path(tmp) / fmt, fmt, names={"bass": "rhythm"})
                self.assertEqual(files["bass"].name, f"rhythm.{fmt}")
                self.assertEqual(os.listdir(Path(tmp) / fmt), [f"rhythm.{fmt}"])     # no .part left
                y = sep.decode_audio(files["bass"])
                self.assertEqual(y.shape[0], 2)
                self.assertLess(abs(y.shape[1] - sep.SR), 2000)
                self.assertAlmostEqual(float(y.std()), float(x.std()), delta=0.02)
            stem = Path(tmp) / "ogg" / "rhythm.ogg"
            summed = sep.decode_audio([stem, stem])
            self.assertAlmostEqual(float(summed.std()), 2 * float(x.std()), delta=0.05)
            with self.assertRaises(sep.SeparationError):
                sep.decode_audio(Path(tmp) / "nothing.ogg")


DATA = bytes(range(256)) * 4000


class Server(BaseHTTPRequestHandler):
    ranges: list = []
    honour_range = True
    body = DATA

    def do_GET(self):
        r = self.headers.get("Range")
        type(self).ranges.append(r)
        start = int(r[6:-1]) if r and self.honour_range else 0
        self.send_response(206 if start else 200)
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(self.body) - 1}/{len(self.body)}")
        self.send_header("Content-Length", str(len(self.body) - start))
        self.end_headers()
        self.wfile.write(self.body[start:])

    def log_message(self, *a):
        pass


class DownloadTest(unittest.TestCase):
    def setUp(self):
        Server.ranges, Server.honour_range, Server.body = [], True, DATA
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        url = f"http://127.0.0.1:{self.server.server_port}/model.onnx"
        for p in (mock.patch.object(models, "config_dir", lambda: Path(self.tmp.name)),
                  mock.patch.object(models, "MODEL_SIZE", len(DATA)),
                  mock.patch.object(models, "MODEL_SHA256", hashlib.sha256(DATA).hexdigest()),
                  mock.patch.dict(os.environ, {"CHC_AUTOCHART_MODEL_URL": url,
                                               "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})):
            p.start()
            self.addCleanup(p.stop)
        self.part = models.path().with_name(models.MODEL_NAME + ".part")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_download_then_present(self):
        self.assertFalse(models.is_present())
        got = []
        self.assertEqual(models.download(got.append), models.path())
        self.assertEqual(models.path().read_bytes(), DATA)
        self.assertEqual(got[-1], 1.0)
        self.assertEqual(got, sorted(got))
        self.assertTrue(models.is_present(verify=True))
        self.assertFalse(self.part.exists())
        models.download()
        self.assertEqual(len(Server.ranges), 1)                 # not fetched twice

    def _partial(self, data):
        self.part.parent.mkdir(parents=True)
        self.part.write_bytes(data)

    def test_resume(self):
        self._partial(DATA[:1234])
        models.download()
        self.assertEqual(Server.ranges, ["bytes=1234-"])
        self.assertEqual(models.path().read_bytes(), DATA)

    def test_resume_refused_by_server_starts_over(self):
        Server.honour_range = False
        self._partial(b"x" * 1234)
        models.download()
        self.assertEqual(models.path().read_bytes(), DATA)

    def test_complete_part_needs_no_request(self):
        self._partial(DATA)
        models.download()
        self.assertEqual(Server.ranges, [])
        self.assertTrue(models.is_present(verify=True))

    def test_wrong_checksum_is_discarded(self):
        Server.body = b"\0" * len(DATA)
        with self.assertRaisesRegex(models.ModelError, "checksum"):
            models.download()
        self.assertFalse(models.path().exists())
        self.assertFalse(self.part.exists())

    def test_short_download_is_kept_for_resuming(self):
        Server.body = DATA[:5000]
        with self.assertRaises(models.ModelError):
            models.download()
        self.assertEqual(self.part.read_bytes(), DATA[:5000])
        self.assertFalse(models.is_present())

    def test_cancel_keeps_the_partial_file(self):
        event = threading.Event()
        with mock.patch.object(models, "_CHUNK", 1000), self.assertRaises(cancel.Cancelled):
            models.download(lambda f: event.set(), event)
        self.assertFalse(models.path().exists())
        self.assertTrue(self.part.exists())

    def test_file_url(self):
        src = Path(self.tmp.name) / "src.onnx"
        src.write_bytes(DATA)
        with mock.patch.dict(os.environ, {"CHC_AUTOCHART_MODEL_URL": src.as_uri()}):
            models.download()
        self.assertTrue(models.is_present(verify=True))


if __name__ == "__main__":
    unittest.main()
