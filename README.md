<div align="center">

<img src="docs/icon.png" width="112" alt="Clone Hero Companion icon">

# Clone Hero Companion

**Website & downloads: [cloneherocompanion.com](https://cloneherocompanion.com)**

**Clone Hero Companion adds HD music videos and sing-along lyrics to every song in [Clone Hero](https://clonehero.net),<br>plus the library manager and chart downloader you always wanted, in one app.**

[![Latest release](https://img.shields.io/github/v/release/Cr4zySh4rk/clone-hero-companion?style=flat-square&color=ffb52e&label=download)](https://github.com/Cr4zySh4rk/clone-hero-companion/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/Cr4zySh4rk/clone-hero-companion/total?style=flat-square&color=3cc85a)](https://github.com/Cr4zySh4rk/clone-hero-companion/releases)
![Platforms](https://img.shields.io/badge/macOS%20·%20Windows%20·%20Linux-supported-3a8ee8?style=flat-square)
[![License: GPL-3.0](https://img.shields.io/github/license/Cr4zySh4rk/clone-hero-companion?style=flat-square&color=e8413a)](LICENSE)

[**Download**](#download) · [Features](#features) · [Quick start](#quick-start) · [FAQ](#faq) · [Report a bug](https://github.com/Cr4zySh4rk/clone-hero-companion/issues/new/choose)

<img src="docs/tour.gif" width="900" alt="A tour of the app: library, favourites, chart search, batch jobs, duplicate finder and the Now Playing screen">

</div>

## Why

Clone Hero can play a background video behind the highway and show lyrics, but most charts ship with neither. Finding the right music video, getting it in decent quality, lining it up with the chart's audio and adding lyrics is a lot of manual work per song. Clone Hero Companion does it for your whole library in one go, and keeps doing it for every new song while you play.

## Features

### 🎬 HD music videos behind the highway
Select any number of songs and press **Run**. For each song the app finds the official music video on YouTube, downloads it and **lines it up with the chart by matching the video's soundtrack against the chart audio**. Only **640p or better** is ever accepted (720p preferred, 1080p optional): no blurry 360p uploads and no static "album art" videos.

### 🎤 Lyrics in the game
Charts with a vocals part already show lyrics. For the rest, time-synced lyrics from [LRCLIB](https://lrclib.net) are written into the chart and aligned to the chart's own audio, so Clone Hero shows them in-game.

### 🗂️ A real library manager

<img src="docs/screenshots/library.jpg" alt="Library view with the song panel open" width="100%">

- Fast virtualized list for thousands of songs: album art, instruments, video quality, lyrics status
- Search, filters (*No video*, *Video below 640p*, *No lyrics*, *Favourites*, *Recently added*, *Disabled*) and sorting on every column
- Multi-select with click, ⌘/Ctrl-click, Shift-click and ⌘/Ctrl-A
- **One-click metadata:** album, year, genre, length and high-resolution album art from Chorus Encore and iTunes
- Disable songs (moved out of the game's way), Move to Trash, rename folders by template, export chart packs (.zip)
- **Per-song sync editor** with live video and audio preview, plus a video picker that only offers HD candidates
- Built-in player to listen to any chart's audio
- **Languages:** English, Русский, 简体中文, 한국어, 日本語, Português (Brasil), Español, Français and Deutsch. Follows your system language by default; change it any time in Settings, no restart needed. Missing translations fall back to English (translator guide: `chcompanion/web/i18n/GLOSSARY.md`)

<p align="center"><img src="docs/screenshots/sync-panel.jpg" width="360" alt="Sync editor in the song panel, previewing the music video"><br>
<sub>The sync editor: preview the music video against the song and nudge the video or lyrics until they line up, then save it to the game.</sub></p>

### 🎸 Auto-chart

Generate drums, lead guitar, bass and rhythm guitar charts in Easy–Expert (rhythm guitar weaves the lead's riffs and the bass groove together) from an MP3 (or other audio file), a song search, or a Spotify / Apple Music / YouTube link, and fill in missing instruments and difficulties for songs already in your library. Charting runs locally on your computer (the instrument separation model is downloaded once, on first use). Computer-made charts are a starting point and will not match hand-made ones.

### ⭐ Favourites, also in the game

<img src="docs/screenshots/favourites.jpg" alt="Favourites view" width="100%">

Star songs with one click (or press **F**). The app keeps a **Favourites setlist** in sync, so the same list is one click away inside Clone Hero.

### 📥 Get charts

<img src="docs/screenshots/get-charts.jpg" alt="Chart search on Chorus Encore" width="100%">

- Search **Chorus Encore** and **RhythmVerse** with instrument, difficulty and sort filters, and ▶ preview a chart's audio before downloading
- One-click download and install of .sng, .zip and .7z (and .rar when an unrar tool or 7-Zip is installed), including Google Drive, Mediafire and Dropbox links
- New charts can get their video, lyrics and metadata right after downloading
- **Spotify import:** paste a public playlist link and the app finds a chart for every song and marks the ones you already have

### ☁️ Profile, cloud sync and CH Leaderboards (v2.1)

- **Optional account.** Sign in from the **Profile** page with Google, or with a 6-digit code sent to your email. Everything keeps working signed out and offline; cloud failures are retried quietly in the background. The session is stored only in your app config folder (`cloud_session.json`).
- **Favourites follow you.** Favourites sync both ways (a few seconds after each change, at start-up and on sign-in). The Favourites view lists "In your cloud, not on this machine" with **Install all**, which finds each chart on Chorus Encore and downloads it (optionally adding video, lyrics and metadata).
- **v2.1.1:** favourites are now per chart (a Harmonix and a Neversoft chart of one song star independently), unstarring sticks, and removals sync both ways.
- **Play stats.** After every song Clone Hero writes `scorestats.json`; the app records each play on your computer (`plays.jsonl`) and, when signed in, merges plays from all your machines. Profile shows plays, hours, accuracy, full combos, streaks, a 26-week activity map, most played / best / needs practice lists, recent plays and personal bests, filterable by instrument and difficulty. Importing older history from `scoredata.bin` is not supported.
- **v2.6.0: friends and sharing.** Friends can open your Profile stats (**Friends > View profile**; switch it off with *Let friends see my profile stats*, run `supabase/migrations/0004_friend_stats.sql` first), and the Profile's **Share** button makes a 1080x1350 stats card with your recent highlights (full combos, new bests, 5 stars, streaks, play milestones) that you can save, copy, or send to WhatsApp, Reddit, Facebook, Instagram and Snapchat.
- **CH Leaderboards (read-only).** Song panels and the Now playing screen show the global top scores, plus your rank once you link your CH Leaderboards account in Profile (you sign in to CH to prove it is yours). The **Leaderboards** page shows site totals, top players, trending songs and the latest scores. Scores cannot be submitted from this app: the game submits replays itself in leaderboards mode.

### ⚡ Fast, parallel batch processing

<img src="docs/screenshots/jobs.jpg" alt="Jobs view processing a batch of songs" width="100%">

A pool of worker threads processes songs in parallel; you choose how many. YouTube requests are paced across all workers, and the app backs off and retries on its own when YouTube pushes back.

### 🧹 Duplicates and setlists

<img src="docs/screenshots/duplicates.jpg" alt="Duplicate chart finder" width="100%">

Find the same song charted more than once and keep the one you want. Create and edit Clone Hero **setlists** straight from your library.

### 🖥️ Works while you play
The app follows the game through its log file. It starts preparing a song **as soon as you highlight it in Clone Hero's song list**, and every song you play is ready next time. For a second monitor, a TV or a stream, the karaoke-style **Now Playing** screen shows the video and lyrics in sync with the game, in its own window or fullscreen.

<img src="docs/screenshots/now-playing.jpg" alt="Now Playing screen" width="100%">

## Download

Grab the file for your system from the **[latest release](https://github.com/Cr4zySh4rk/clone-hero-companion/releases/latest)**:

| System | File |
| --- | --- |
| **macOS** 11 or newer, Apple Silicon and Intel | `CloneHeroCompanion-macOS-universal.dmg` |
| **Windows** 10 / 11 | `CloneHeroCompanion-windows-x64.msi` |
| **Linux** x64 | `CloneHeroCompanion-linux-x86_64.AppImage` |

Everything is included (ffmpeg, Deno and yt-dlp, which keeps itself up to date). Nothing else to install.

<details>
<summary><b>macOS:</b> first launch</summary>

Open the .dmg and drag **Clone Hero Companion** to Applications. The app isn't notarized by Apple, so the first time, right-click it and choose **Open**, then **Open** again. If macOS says the app "is damaged", run this once in Terminal:

```
xattr -cr "/Applications/Clone Hero Companion.app"
```

Recommended: *Game & folders → Grant Full Disk Access…* opens the right page of System Settings. Switch **Clone Hero Companion** on so macOS doesn't ask about every protected folder (Documents, Desktop, external drives) separately.
</details>

<details>
<summary><b>Windows:</b> SmartScreen, shortcuts</summary>

Run the .msi installer, then launch **Clone Hero Companion** from the desktop or Start menu. The installer has a **Shortcuts** page with two options, both on by default: *Create a desktop shortcut* and *Add to the Start menu*. For a silent install use `msiexec /i CloneHeroCompanion-windows-x64.msi /qn DESKTOPSHORTCUT=0 STARTMENUSHORTCUT=1`; upgrades and repairs remember your choice. It installs the app, FFmpeg and Deno under `C:\Program Files\Clone Hero Companion`, supports upgrades and uninstall, and preserves your songs and settings. Close any old portable copy before launching the installed app.

This release is unsigned until a trusted signing identity is configured; [signing setup](docs/windows-signing.md) is documented for maintainers. If Windows shows "Windows protected your PC", or Defender or Controlled folder access gets in the way, follow [Windows setup](#windows-setup) below.
</details>

<details>
<summary><b>Linux</b></summary>

```
chmod +x CloneHeroCompanion-linux-x86_64.AppImage
./CloneHeroCompanion-linux-x86_64.AppImage
```

The AppImage is one self-contained file (about 290 MB: it carries its own Qt and browser engine, so no GTK or WebKit packages are needed) and opens the app in its own window, on X11 and Wayland. For an application-menu entry, use **Settings → Application menu → Add to application menu**. Needs a 64-bit distro with glibc 2.35 or newer (Ubuntu 22.04, Fedora 36, Debian 12 or newer).

- If it says it needs **FUSE**, install `libfuse2` (Debian/Ubuntu: `sudo apt install libfuse2t64`; older: `libfuse2`), or run it with `--appimage-extract-and-run` as the first argument.
- If it reports missing X11 libraries (for example `libxcb-cursor.so.0`), install the packages it names; it then opens in Chrome/Chromium/Edge app mode or your browser instead, and says why once.
- Set `CHC_SOFTWARE_RENDER=1` if the window stays blank on a machine with a broken GPU driver.
- The older `CloneHeroCompanion-linux-x64.tar.gz` (published for one more release) contains the same AppImage as a single file: `tar xzf` it and run `./CloneHeroCompanion`.

Videos are always saved as VP8 `.webm`, the one format Clone Hero plays on Windows, macOS and Linux.
</details>

## Windows setup

Windows may stop the installer or the app in four ways. Work through the steps that apply to you.

1. **SmartScreen.** When the installer shows "Windows protected your PC", click **More info → Run anyway**. This release is unsigned, so Windows reports an unknown publisher. Code signing removes that warning over time: an EV certificate immediately, a standard (OV) or Azure Trusted Signing certificate once it builds reputation.
2. **Controlled folder access.** You only need this if Controlled folder access is on, or if the app reports a blocked folder (for example "Cannot write to folder ... Controlled folder access blocked Clone Hero Companion"). It stops unknown apps writing to protected folders such as Documents, Desktop and Pictures, which is where the Clone Hero Songs folder usually lives. Open **Windows Security → Virus & threat protection → Manage ransomware protection → Allow an app through Controlled folder access → Add an allowed app → Browse all apps** and pick `C:\Program Files\Clone Hero Companion\CloneHeroCompanion.exe`. Restart the app. If Clone Hero itself cannot save, allow it the same way. Alternatively, move your Songs folder outside the protected folders, for example `C:\CloneHero\Songs`, and point the app at it under **Game & folders**.
3. **If Defender quarantines the app.** Unsigned apps built with PyInstaller are occasionally flagged by mistake. Open **Windows Security → Virus & threat protection → Protection history**, choose the item and click **Actions → Restore** (and **Allow on device** if offered). Then report the false positive at <https://www.microsoft.com/en-us/wdsi/filesubmission>.
4. **WebView2.** The app window uses Microsoft Edge WebView2, which comes with Windows 10 and 11. If the window is blank, install the [WebView2 runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/).

Signing will remove the SmartScreen warning, but Controlled folder access always needs the app to be allowed, signed or not.

## Quick start

1. In Clone Hero, turn on **Settings → Custom Content → Song Videos** (and keep **Lyrics** on).
2. Open Clone Hero Companion. The **Game & folders** screen shows what it found: the game, its data folder (the one with `settings.ini` and `Logs`) and your song folders. Confirm them, or **Browse…** to any other location or drive.
3. Select songs (or ⌘/Ctrl-A for everything shown), press **Run**, choose what to get (video, lyrics, metadata) and **Start**.
4. Keep the app open while you play: new songs get prepared as you browse.

After downloading new charts, run **Settings → Scan Songs** in Clone Hero so the game sees them. Setlist changes show after restarting the game.

## FAQ

<details>
<summary><b>Moving your library between Mac/Windows and Linux</b></summary>

Videos are always saved as VP8 WebM, which Clone Hero plays on Windows, macOS and Linux, so you can copy or drag a song library from one system to another and the videos still play. Older MP4 videos (from earlier versions of the app, or from another tool) don't play in Clone Hero on Linux: after a scan the app shows *"N songs have videos that won't play on every system"* with a **Convert** button that re-encodes them in place (folders get `video.webm`, `.sng` packages are repacked with a backup first). You can stop and continue later. Preparing takes longer than saving an MP4 because each video is re-encoded; where your computer has a supported GPU the app uses it to decode and scale, and *Settings → About* shows which path is used.
</details>

<details>
<summary><b>Will it mess up my songs or my scores?</b></summary>

Every file the app changes is backed up first (`*.chc-backup` next to it), and **Undo changes** puts the originals back. Videos, video alignment and metadata don't affect scores. Adding lyrics changes the chart file, so Clone Hero starts a fresh high-score list for that chart (your old scores come back if you undo). To leave charts untouched, turn off *Settings → In the game → Lyrics*.

| | Song folder | `.sng` package |
| --- | --- | --- |
| Video | `video.webm` (VP8, plays on every OS) | `video.webm` inside the package |
| Video alignment | `video_start_time` in `song.ini` | package metadata |
| Lyrics (charts without them) | vocals track in `notes.mid` / events in `notes.chart` | same, inside the package |
| Metadata | `album`, `year`, `genre`, `song_length`, `album.jpg` | package metadata, `album.jpg` |
</details>

<details>
<summary><b>Why does it skip some videos?</b></summary>

Quality is measured the way YouTube labels it, `max(height, width × 9/16)`, so a widescreen 1280×526 video counts as 720p, while 854×480, 640×480 and smaller are rejected. Still-image uploads (album-art "videos") are skipped too. When no candidate is 640p or better, the song is marked *none found* instead of getting a bad video. You can always paste a YouTube link of your own in the song panel.
</details>

<details>
<summary><b>The video or lyrics are a bit early or late.</b></summary>

Videos are lined up by comparing the video's soundtrack with the chart's audio stems in three windows of the song, and an offset is only used when they agree. Some live or extended versions can't be matched. Select the song, press **Preview**, drag the *Video* or *Lyrics* slider until it lines up and press **Save sync to game**.
</details>

<details>
<summary><b>Where is my Clone Hero folder?</b></summary>

The app finds it automatically in most cases. Usually it's `~/Clone Hero` on macOS, `Documents\Clone Hero` on Windows (possibly inside OneDrive), and `~/.clonehero` on Linux. Portable installs keep it next to the game. You can point the app anywhere on the **Game & folders** screen.
</details>

<details>
<summary><b>Does it send my data anywhere?</b></summary>

Signing in is optional. Anonymous usage statistics are always on (see [PRIVACY.md](PRIVACY.md) and [TERMS.md](TERMS.md)). The app only talks to the services it gets content from: YouTube (videos), LRCLIB (lyrics), Chorus Encore, RhythmVerse and iTunes (charts and metadata), and Spotify for playlists you paste. Everything runs on your computer.
</details>

<details>
<summary><b>Windows downloads fail with WinError 2 / cannot write to folder</b></summary>

If the app can read your library but cannot install charts or create the Favourites setlist,
check **Windows Security → Virus & threat protection → Protection history**. Controlled folder
access can block writes to Documents and report “The system cannot find the file specified”.

If Companion is listed as blocked, open **Manage ransomware protection → Allow an app through
Controlled folder access → Add an allowed app**, then select the Companion executable you run.
Restart Companion and retry the failed jobs. The allowance applies to that executable's location;
if you move or rename it, update the allowance. Keep Controlled folder access enabled.
See [Microsoft's instructions](https://support.microsoft.com/en-us/windows/security/threat-malware-protection/virus-and-threat-protection-in-the-windows-security-app).

The app checks that the Songs folder is writable before downloading. For other failures, the Jobs
tab includes the failed step, and `%APPDATA%\CloneHeroCompanion\companion.log` contains the traceback.
Copy the log before restarting the app, which replaces it.
</details>

<details>
<summary><b>Command line</b></summary>

The same program has a command line (the app window opens when it's started without arguments):

```
CloneHeroCompanion prepare [FILTER...] [--no-video] [--no-lyrics] [--force] [--dry-run]
CloneHeroCompanion restore [FILTER...]
CloneHeroCompanion doctor [--report FILE]
CloneHeroCompanion run [--no-browser] [--host 0.0.0.0] [--port 47823]   # background service only
```

On macOS the binary is `"/Applications/Clone Hero Companion.app/Contents/MacOS/Clone Hero Companion"`. With `--host 0.0.0.0`, the Now Playing screen can be opened from a TV, phone or OBS at `http://<your-computer>:47823/now`.
</details>

<details>
<summary><b>How does it know what I'm playing?</b></summary>

Clone Hero writes `<data folder>/Logs/Session-*.log`. *Loading Song: Artist - Name* marks a song start, seeks while playing are pauses (with the exact song time), and seeks in the menus match a song's `preview_start_time`, which is how the app knows what's highlighted in the song list.
</details>

## Building from source

```
python -m pip install -r requirements.txt pywebview send2trash py7zr pillow
# Linux: also  -r packaging/linux/requirements.txt  (Qt window) or install PyGObject + WebKit2GTK
python -m chcompanion                    # app window
python -m unittest discover -s tests     # tests
```

Releases are built by GitHub Actions on macOS (universal2), Windows and Linux; pushing a tag like `v2.1.0` publishes one. Issues and pull requests are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits

Clone Hero Companion brings together ideas and features from three great community projects, in one standalone app:

- [**Bridge**](https://github.com/christopherwk210/bridge) by christopherwk210: library management and Chorus browsing
- [**Clone Hero Chart Manager**](https://github.com/xlzipx/clone-hero-chart-manager) by xlzipx: Encore and RhythmVerse search and download, Spotify import, setlists, duplicates
- [**BackstageHero**](https://github.com/jmb988/BackstageHero) by jmb988: background videos lined up by audio, self-updating yt-dlp, rate-limit handling

Built on [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org), [LRCLIB](https://lrclib.net), [Chorus Encore](https://www.enchor.us), [RhythmVerse](https://rhythmverse.co) and [pywebview](https://pywebview.flowrl.com).

Clone Hero Companion is a fan-made tool and isn't affiliated with Clone Hero or its developers. Videos and lyrics are downloaded for your personal use; please respect the rights of the artists.

## Bundled components

The apps ship these third-party programs next to the Companion code (not used when you run from source):

| Component | Version | Licence | Used for |
|---|---|---|---|
| [FFmpeg](https://ffmpeg.org) | static build from imageio-ffmpeg | LGPL/GPL, see ffmpeg.org/legal.html | video and audio conversion, lyric alignment |
| [Deno](https://deno.com) | 2.9.5 (pinned, SHA-256 verified in `scripts/deno.lock.json`) | MIT, Copyright 2018-2026 the Deno authors; full text in `licenses/DENO-LICENSE.txt` inside the app and `packaging/licenses/DENO-LICENSE.txt` | the JavaScript runtime yt-dlp needs to solve YouTube's challenges |

| [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) | 2.0.2 (yt-dlp plugin from PyPI, plus its server bundled as `chcompanion/vendor/bgutil/bgutil-server.js`, rebuilt with `scripts/build_bgutil.sh`) | GPL-3.0, full text in `chcompanion/vendor/bgutil/LICENSE`; the server file bundles its npm dependencies (see `NOTICE` there) | anonymous YouTube Proof-of-Origin (PO) tokens |

**PO tokens.** YouTube wants a PO token with many video requests. On the first YouTube request Companion starts the bgutil server with the bundled Deno, on a random free port of `127.0.0.1` only (never reachable from the network), and yt-dlp asks it for tokens. Tokens are generated on your computer, the server only talks to YouTube and Google the way a browser does, and no account or browser cookies are involved. Deno gets only `--allow-net` and `--allow-env`. The server stops when Companion quits. If it cannot start, downloads simply continue without tokens; `doctor` prints a `PO tokens` line with the status. Set `CHC_NO_POT=1` to turn it off.

Companion uses the bundled Deno first and your own Deno, Node or Bun only if it is missing. Deno's cache lives in the Companion settings folder (`DENO_DIR`), never in the install folder.

## License

[GPL-3.0](LICENSE)
