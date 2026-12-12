"""Fewer, more browser-like requests to youtube.com: a download re-uses the stream list from the lookup, one
cookie jar for the whole session, and the gate covers the extraction only, not the media bytes (yt-dlp mocked)."""
import time
import unittest
from unittest import mock

from chcompanion import potserver, youtube

FULL = [
    {"format_id": "137", "vcodec": "avc1.640028", "acodec": "none", "width": 1920, "height": 1080,
     "url": "https://v/1", "protocol": "https", "ext": "mp4"},
    {"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "url": "https://a/1", "protocol": "https",
     "ext": "m4a", "abr": 128},
]


class FY:
    """YoutubeDL stand-in. `log` records every call; `script` is a list of per-download outcomes (None = work,
    an exception = raise it after the formats were chosen, i.e. during the media transfer)."""
    log: list = []
    script: list = []
    made: list = []
    seen: dict = {}

    def __init__(self, opts):
        self.opts = opts
        self.cookiejar = None          # yt-dlp's lazy attribute; make_ydl replaces it with the shared jar
        FY.made.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def build_format_selector(self, spec):
        first = spec.split("/")[0]
        if first.startswith("bestaudio"):
            return lambda ctx: (f for f in ctx["formats"] if f["vcodec"] == "none")
        return lambda ctx: (f for f in ctx["formats"] if f["format_id"] == first)

    def _download(self, info):
        sel = self.opts["format"]
        picked = list(sel({"formats": info["formats"]}))
        FY.seen["gate_free"] = youtube.GATE.sem._value == youtube.GATE.concurrent    # the gate is back ...
        FY.seen["media_slot"] = youtube.DOWNLOADS._value < 2                          # ... a media slot is held
        out = FY.script.pop(0) if FY.script else None
        if out is not None:
            raise out
        v = next((f for f in picked if f["vcodec"] != "none"), picked[0])
        return {"requested_downloads": [dict(f, filepath=f"/tmp/x.f{f['format_id']}.{f['ext']}") for f in picked],
                "requested_formats": [v], "format_id": v["format_id"], "width": v.get("width"), "height": v.get("height")}

    def extract_info(self, url, download=True):
        FY.log.append(("extract", download))
        info = {"id": url[-11:], "formats": [dict(f) for f in FULL]}
        return self._download(info) if download else info

    def process_ie_result(self, info, download=True):
        FY.log.append(("process", download))
        return self._download(info)

    def prepare_filename(self, info):
        return "/tmp/video.mp4"


class Base(unittest.TestCase):
    def setUp(self):
        FY.log, FY.script, FY.made, FY.seen = [], [], [], {}
        self.gate = youtube.RateGate(1, 0.0)
        youtube.reset_cookiejar()
        for p in (mock.patch("yt_dlp.YoutubeDL", FY), mock.patch.object(youtube, "GATE", self.gate),
                  mock.patch.object(youtube, "_ydl_opts", lambda clients=None, **kw: dict(kw)),
                  mock.patch.object(potserver, "extractor_args", lambda: {"youtubepot-bgutilhttp": {}}),
                  mock.patch.object(youtube, "pick_format", wraps=youtube.pick_format)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(youtube.reset_cookiejar)

    def extractions(self):
        return [c for c in FY.log if c[0] == "extract"]


class ReuseTests(Base):
    def test_download_reuses_the_lookup_without_a_second_extraction(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        path, fmt = yt.download("abcdefghijk", "/tmp/video")
        self.assertEqual(FY.log, [("extract", False), ("process", True)])
        self.assertEqual(len(self.gate.requests), 1)            # only the lookup went through the gate
        self.assertEqual(fmt["format_id"], "137")
        self.assertTrue(FY.seen["media_slot"])

    def test_fetch_reuses_it_too(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        v, fmt, a = yt.fetch("abcdefghijk", "/tmp/video", with_audio=True)
        self.assertEqual(FY.log, [("extract", False), ("process", True)])
        self.assertEqual(len(self.gate.requests), 1)
        self.assertEqual(fmt["format_id"], "137")

    def test_the_cached_copy_is_not_consumed_by_the_download(self):
        yt = youtube.YouTube()
        info = yt.info("abcdefghijk")
        yt.download("abcdefghijk", "/tmp/video")
        self.assertEqual([f["format_id"] for f in info["formats"]], ["137", "140"])

    def test_stale_info_is_extracted_afresh(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        t, key = yt._info_meta["abcdefghijk"]
        yt._info_meta["abcdefghijk"] = (t - youtube.INFO_REUSE_S - 1, key)
        yt.download("abcdefghijk", "/tmp/video")
        self.assertEqual(FY.log, [("extract", False), ("extract", True)])
        self.assertEqual(len(self.gate.requests), 2)

    def test_other_client_or_po_state_is_extracted_afresh(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        with mock.patch.object(potserver, "extractor_args", lambda: None):      # PO tokens went away
            yt.fetch("abcdefghijk", "/tmp/video")
        self.assertEqual(FY.log, [("extract", False), ("extract", True)])

    def test_an_incomplete_stream_list_is_never_reused(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        yt._infos["abcdefghijk"][1]["formats"] = [dict(FULL[0], vcodec="avc1", acodec="mp4a")]   # muxed only
        self.assertIsNone(yt._fresh_info("abcdefghijk"))

    def test_403_on_the_cached_urls_falls_back_to_one_fresh_extraction(self):
        for call in ("download", "fetch"):
            FY.log, FY.script = [], [Exception("ERROR: unable to download video data: HTTP Error 403: Forbidden")]
            yt = youtube.YouTube()
            yt.info("abcdefghijk")
            getattr(yt, call)("abcdefghijk", "/tmp/video")
            self.assertEqual(FY.log, [("extract", False), ("process", True), ("extract", True)], call)
            self.assertNotIn("abcdefghijk", yt._infos)              # the refused answer is not kept
            self.assertEqual(self.gate.sem._value, 1)

    def test_a_second_403_is_not_retried_again(self):
        err = Exception("HTTP Error 403: Forbidden")
        FY.script = [err, err]
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        with self.assertRaises(Exception) as cm:
            yt.download("abcdefghijk", "/tmp/video")
        self.assertIn("403", str(cm.exception))
        self.assertEqual(FY.log, [("extract", False), ("process", True), ("extract", True)])

    def test_other_errors_on_the_cached_path_do_not_trigger_a_retry(self):
        FY.script = [Exception("disk full")]
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        with self.assertRaises(Exception):
            yt.fetch("abcdefghijk", "/tmp/video")
        self.assertEqual(FY.log, [("extract", False), ("process", True)])

    def test_403_without_a_cache_is_not_retried(self):
        FY.script = [Exception("HTTP Error 403: Forbidden")]
        with self.assertRaises(Exception):
            youtube.YouTube().fetch("abcdefghijk", "/tmp/video")
        self.assertEqual(FY.log, [("extract", True)])


class CookieJarTests(Base):
    def test_every_youtubedl_gets_the_one_shared_jar(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        yt.download("abcdefghijk", "/tmp/video")
        youtube.make_ydl({}).close()
        self.assertGreaterEqual(len(FY.made), 3)
        jar = youtube.shared_cookiejar()
        self.assertTrue(all(y.cookiejar is jar for y in FY.made))

    def test_the_jar_is_in_memory_and_a_limit_starts_a_new_visitor(self):
        jar = youtube.shared_cookiejar()
        self.assertIsNone(jar.filename)
        self.assertIs(youtube.shared_cookiejar(), jar)
        self.gate.throttled(Exception("HTTP Error 429: Too Many Requests"), "v")
        self.assertIsNot(youtube.shared_cookiejar(), jar)

    def test_a_configured_sign_in_keeps_yt_dlps_own_cookies(self):
        youtube.make_ydl({"cookiefile": "/nonexistent/cookies.txt"}).close()
        self.assertIsNone(FY.made[-1].cookiejar)

    def test_jar_creation_is_thread_safe(self):
        import threading
        got = []
        ts = [threading.Thread(target=lambda: got.append(youtube.shared_cookiejar())) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len({id(j) for j in got}), 1)


class GateScopeTests(Base):
    def test_gate_is_released_before_the_media_transfer(self):
        for call in ("download", "fetch"):
            FY.seen = {}
            youtube.YouTube().__getattribute__(call)("abcdefghijk", "/tmp/video")      # fresh: gated extraction
            self.assertTrue(FY.seen["gate_free"], call)
            self.assertTrue(FY.seen["media_slot"], call)
            self.assertEqual((self.gate.sem._value, youtube.DOWNLOADS._value), (1, 2), call)

    def test_audio_download_releases_the_gate_too(self):
        youtube.YouTube().download_audio("abcdefghijk", "/tmp/audio")
        self.assertTrue(FY.seen["gate_free"])
        self.assertEqual((self.gate.sem._value, youtube.DOWNLOADS._value), (1, 2))

    def test_a_limit_during_the_media_transfer_still_counts_as_a_strike(self):
        for call in ("download", "fetch", "download_audio"):
            self.gate.strikes, self.gate.paused_until = 0, 0.0
            FY.script = [Exception("HTTP Error 429: Too Many Requests")]
            args = ("abcdefghijk", "/tmp/video")
            with self.assertRaises(youtube.BotDetected, msg=call):
                getattr(youtube.YouTube(), call)(*args)
            self.assertEqual(self.gate.strikes, 1, call)
            self.assertGreater(self.gate.paused_until, time.time(), call)
            self.assertEqual((self.gate.sem._value, youtube.DOWNLOADS._value), (1, 2), call)

    def test_a_limit_on_the_cached_path_counts_too(self):
        yt = youtube.YouTube()
        yt.info("abcdefghijk")
        FY.script = [Exception("Sign in to confirm you're not a bot")]
        with self.assertRaises(youtube.BotDetected):
            yt.fetch("abcdefghijk", "/tmp/video")
        self.assertEqual(self.gate.strikes, 1)
        self.assertEqual(youtube.DOWNLOADS._value, 2)

    def test_media_options(self):
        o = youtube._media_opts(format="x")
        self.assertEqual(o["http_chunk_size"], 10 << 20)
        self.assertEqual(o["concurrent_fragment_downloads"], 4)


if __name__ == "__main__":
    unittest.main()


class KeepInfoRealYtDlpTests(unittest.TestCase):
    """The pre_process hook with the real yt-dlp: a fetch's stream list is kept even when no format was taken
    (no HD: the SD fallback fetches the same video again and must not need a second extraction)."""

    def test_stream_list_is_kept_before_format_selection(self):
        try:
            import yt_dlp
        except ImportError:
            self.skipTest("yt-dlp not installed")
        yt = youtube.YouTube()
        info = {"id": "abcdefghijk", "title": "t", "extractor": "youtube", "extractor_key": "Youtube",
                "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk", "formats": [dict(f) for f in FULL]}
        with mock.patch.object(potserver, "extractor_args", lambda: {"youtubepot-bgutilhttp": {}}), \
                yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "format": lambda ctx: iter(())}) as ydl:
            ydl.add_post_processor(youtube._KeepInfo(yt, "abcdefghijk"), when="pre_process")
            with self.assertRaises(Exception):          # the selector took nothing: "Requested format is not available"
                ydl.process_ie_result(info, download=True)
            self.assertIsNotNone(yt._fresh_info("abcdefghijk", youtube.CLIENT_FALLBACKS[0]))
