"""The beta build is a separate app: its own names, data folder, secrets and port; no updates, no statistics.
Identity is fixed at import, so it is checked in a fresh interpreter. No network, no real keychain."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import chcompanion
from chcompanion import telemetry, updater

ROOT = Path(__file__).resolve().parent.parent
PROBE = r"""
import json, sys
from unittest import mock
from chcompanion import cli, desktop_entry, gui, i18n, paths, secrets, updater, DISPLAY_VERSION, __version__
paths.import_stable_settings()
u = updater.Updater()
u.start()
with mock.patch.object(updater, "fetch_latest", side_effect=AssertionError("checked")):
    u.check(); once = updater.check_once()
print(json.dumps({
    "config": paths.config_dir().name, "cache": paths.CACHE_DIR_NAME, "service": secrets.SERVICE,
    "port": cli.build_parser().parse_args(["run"]).port, "title": gui.TITLE, "app_id": gui.APP_ID,
    "name": desktop_entry.NAME, "entry": desktop_entry.desktop_text("x"), "version": DISPLAY_VERSION,
    "base": __version__, "ui_title": i18n.catalog("en")["app.title"], "status": u.public()["status"],
    "install": u.start_install(), "once": once["state"]}))
"""


def probe(home: Path, beta: bool) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("CHC_BETA", "CHC_SKIP_UPDATE_CHECK")}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "cfg"), XDG_CONFIG_HOME=str(home / "cfg"))
    if beta:
        env["CHC_BETA"] = "1"
    else:
        env["CHC_SKIP_UPDATE_CHECK"] = "1"       # the stable probe must not go to the network either
    r = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def base_dir(home: Path) -> Path:
    return home / "Library" / "Application Support" if sys.platform == "darwin" else home / "cfg"


class BetaIdentityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.stable = base_dir(self.home) / "CloneHeroCompanion" / "config.json"
        self.beta = base_dir(self.home) / "CloneHeroCompanionBeta" / "config.json"
        self.stable.parent.mkdir(parents=True)
        self.stable.write_text(json.dumps({"start_lead": 1.5, "songs": {"a": {}}, "settings": {
            "song_dirs": ["/songs"], "game_path": "/game", "ch_username": "someone", "terms_version": 3}}))

    def test_stable_is_unchanged(self):
        before = self.stable.read_bytes()
        d = probe(self.home, False)
        self.assertEqual((d["config"], d["cache"], d["service"], d["port"], d["app_id"]),
                         ("CloneHeroCompanion", "CloneHeroCompanion-cache", "CloneHeroCompanion", 47823,
                          "CloneHeroCompanion"))
        self.assertEqual((d["title"], d["name"], d["ui_title"]), ("Clone Hero Companion",) * 3)
        self.assertEqual(d["version"], d["base"])
        self.assertEqual(self.stable.read_bytes(), before)
        self.assertFalse(self.beta.parent.exists())

    def test_beta_is_separate_and_never_updates(self):
        before = self.stable.read_bytes()
        d = probe(self.home, True)
        self.assertEqual((d["config"], d["cache"], d["service"], d["port"], d["app_id"]),
                         ("CloneHeroCompanionBeta", "CloneHeroCompanionBeta-cache", "CloneHeroCompanionBeta", 47833,
                          "CloneHeroCompanionBeta"))
        self.assertEqual((d["title"], d["name"], d["ui_title"]), ("Clone Hero Companion Beta",) * 3)
        self.assertIn("Name=Clone Hero Companion Beta\n", d["entry"])
        self.assertEqual(d["version"], d["base"] + "-beta")
        self.assertEqual((d["status"], d["install"], d["once"]), ("disabled", False, "skipped"))
        self.assertEqual(self.stable.read_bytes(), before)          # read-only import
        self.assertEqual(json.loads(self.beta.read_text()),
                         {"settings": {"song_dirs": ["/songs"], "game_path": "/game"}, "start_lead": 1.5})

    def test_beta_import_only_happens_once(self):
        self.beta.parent.mkdir(parents=True)
        self.beta.write_text('{"settings": {"game_path": "/mine"}}')
        probe(self.home, True)
        self.assertEqual(json.loads(self.beta.read_text())["settings"], {"game_path": "/mine"})


class BetaSwitchTest(unittest.TestCase):
    def test_telemetry_off_and_updates_off_in_beta_only(self):
        env = {k: v for k, v in os.environ.items() if k not in ("CHC_NO_TELEMETRY", "CHC_SKIP_UPDATE_CHECK")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "frozen", True, create=True):
            for beta in (False, True):
                with mock.patch.object(chcompanion, "BETA", beta):
                    self.assertEqual(telemetry.env_disabled(), beta)
                    self.assertEqual(updater.disabled(), beta)


if __name__ == "__main__":
    unittest.main()
