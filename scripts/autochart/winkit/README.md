# Clone Hero auto-chart: local training kit (Windows, RTX 4080)

Everything stays inside this folder. Nothing is installed system-wide, no admin rights are needed, and
deleting the folder removes it all.

## Before you start
* Windows 10/11, an NVIDIA GPU with a current driver, **at least 120 GB free**.
* Extract the zip into a short path such as `D:\CHC-Training` (not inside OneDrive).

## Steps
1. Double-click **setup.bat** once. It ends with SUCCESS or FAIL (details in `setup.log`).
2. Double-click **run_all.bat** and leave the window open. It runs every job below in order.
   The PC is kept awake. Do not click inside the window (that can pause it; press Esc if it did).

If something stops (power, reboot, a closed window), double-click the same file again: finished work is
kept. A chart network that was cut off starts that network again; the fine-tune resumes from its last
checkpoint.

## The jobs
Each has its own .bat, logs to `logs\<job>.log` and reports in `status.json`.
The times are **rough estimates, not measured** on this PC; `status.json` has a live ETA.

| job | what it does | rough time (RTX 4080) |
|---|---|---|
| `fetch.bat` | all official charts (notes only), audio stems of every eligible song (about 45 GB), and the dev/final/rhythm evaluation songs | 2-8 h, depends on the internet line |
| `finetune_demucs.bat` | fine-tunes Meta's `htdemucs_6s` separator on the true stems; reports dev SDR against `htdemucs` and `htdemucs_6s` | 5 h (`FT_HOURS`) plus 30 min |
| `separate.bat` | separates the training and evaluation songs on the GPU and builds the training cache | 3-8 h |
| `train_generator.bat` | beat, drums, bass, guitar and fret networks, then threshold tuning on dev (the sequence of GENERATOR_NOTES.md, "Full retrain on a GPU machine") | 6-14 h |
| `train_reducer.bat` | the Expert to Hard/Medium/Easy reducer (CPU) | 1-2 h (the shipped one took about 70 min on two cores) |
| `evaluate.bat` | new models against the shipped ones, on dev | 30-60 min |
| `export_demucs.bat` | the fine-tuned separator as ONNX, checked against PyTorch | 5 min |
| `pack.bat` | collects the results into `winkit_out.zip` | 1 min |

## Changing sizes and steps
Open `settings.bat` in Notepad, remove the `rem` in front of a line, change the number, run the job again.
A training step whose setting or data changed runs again; unchanged ones are skipped. To repeat one anyway,
delete its entry in `work\steps.json`. For full control edit the command lines in `winkit\commands.json`
(for example add `--lr` or `--init path\to\beat.pt` to continue from earlier weights).

* Out of GPU memory: lower `FT_BATCH`, `SEP_BATCH` or `BATCH` (the first two also lower themselves).
* Longer fine-tune: raise `FT_HOURS` / `FT_STEPS`, run `finetune_demucs.bat`, then `separate.bat`
  (it notices the new model and redoes everything separated), then the training jobs.
* Low on disk: lower `STEM_BUDGET_GB`.

**Which separator the chart networks are trained for.** They learn from whatever `separate.bat` used. The
current app only has the 4-stem `htdemucs`. If you want new chart networks for the app as it is today, set
`SEP_MODEL=htdemucs` in `settings.bat`.

## Is a new model better than the current one?
Run `evaluate.bat`. It writes `winkit_out\compare_dev.txt`: one row per metric with `shipped`, `new` and
`new-shipped` (higher is better for F scores, accuracy and motion), for true stems and for separated stems,
plus the reducer on its own. "shipped" is the baseline (git tag `autochart-baseline-1`, copied to
`models_baseline\`) with the app's current separator; "new" is `models_new\` with the separator chosen after
the fine-tune; "untuned" is the new nets with the thresholds from before tuning. If untuned beats new, copy
`models_new\conventions.before-tune.json` over `conventions.json`. Adopt a new model only if it beats shipped
on dev. The baseline's own numbers are in `app\scripts\autochart\GENERATOR_NOTES.md`. The separator itself is compared in
`work\finetune\sdr.json` (dB, higher is better).

The shipped models are in `app\chcompanion\autochart\models` and are never overwritten. New ones are in
`models_new\`.

## Rules
* **Official charts are the reference** (Harmonix and Neversoft). Community charts may be used only as the
  "Community charts" section says; never copy them into `data\official` or `data\charts`.
* **Test sets are never trained on.** Use **dev** for every decision and for tuning. Run
  `evaluate_final.bat` (the **final** set) **once per model you intend to ship**, and do not change
  anything because of what it says. The final set has already been looked at once, for the baseline models,
  so it is no longer untouched: say so when you report a second look. `rhythm` (`evaluate.bat rhythm`) is for the lead/rhythm split only.

## Community charts

Well-liked community charts (Chorus Encore, RhythmVerse; fetched by `fetch_community.bat` into
`data\community`) add timing examples. **What they teach:** the beat network and the drum / bass / guitar
onset networks; the separator (only songs with real drums, bass, guitar and vocals stems); the rhythm
weave's render statistics; and, only inside the `ab_frets.bat` comparison, the bass and lead fret networks
(root frets, never chord shapes). **Never:** chords, sustains, the reducer, HOPOs, star power, density or
conventions.

**The referee rule.** Every verdict is scored on official test songs only, and no version of a dev, final or
rhythm-test song is ever trained on. Use dev to decide; the final set is only looked at afterwards.

These jobs run from the repository checkout in `D:\chc-winkit\app2` (update it first), with data, caches and
results in the kit folder. They can be double-clicked from `app2\scripts\autochart\winkit`.

| order | job | what it does |
|---|---|---|
| 1 | `separate.bat` (done once) | the official training cache and the dev stems must exist |
| 2 | `fetch_community.bat` | downloads the charts and writes `data\community\manifest.json`. With the default bar nothing is selected: see the comments in the .bat about `filters.json` |
| 3 | `ab_community.bat` | audio-sync check, community features, then beat/drums/bass/guitar twice (`models_ab_official`, `models_ab_community`), threshold tuning of both on dev, and the verdict in `ab_out\compare.txt` |
| 4 | `ab_frets.bat` | bass and lead fret networks twice, both on the timing nets that won step 3; accuracy and style guard per instrument |
| 5 | `ab_final.bat` | only if step 3 said "community better": both timing arms once on the final set |
| any time | `rhythm_community.bat` | rhythm statistics with community parts and a candidate `rhythm_out\rhythm_weave_community.json` |
| optional | `ab_separator.bat` | the separator fine-tune twice (`work\finetune_ab_*`), dev SDR in `ab_out\compare_separator.txt` |

`models_new\` and the shipped models are not used as output by any of these. Adopting a result means copying
files by hand.

**Sync check** (`sync_check.py`, part of steps 3, 4 and the separator job). A community chart is used only if
its notes sit on the audio: best lag within 40 ms of zero, a clear peak, no much stronger peak an 8th or a
beat away, no drifting third. Zero is measured on 100 official songs. Read
`data\community\sync_report.json` after the first run: `rejected_share` is the share of *official* charts the
limits would reject. If it is high, rerun `sync_check.py` with other `--min-r` / `--min-contrast`
(the job's own run uses the defaults, so change them in `sync_check.py` or `commands.json`).

**Timing verdict.** "community better" only if the mean Expert onset F of the three instruments rises by at
least 0.005 and none falls by more than 0.005. Beat and tempo accuracy, lanes, NPS and Hard/Medium/Easy are
reported beside it (with a warning if beat F falls or NPS jumps).

**Style guard** (fret networks and rhythm weave). `reject`: a grammar violation, or NPS, chord share, fret
change rate or big-jump share more than 20 % up against the official-only value. `no accuracy gain` (frets):
exact-lane agreement not up by 0.01. `accepted with drift`: anything else more than 10 % off; kept, and
listed. `pass`: everything within 10 %.

Settings (`settings.bat`): `CHC_AC_COMMUNITY_WEIGHT` (0.5, a community song against an official one),
`CHC_AC_COMMUNITY_FRET_WEIGHT` (0.3), `CHC_AC_COMMUNITY_MAX_VIOL` (0.02), `AB_FT_STEPS`, `AB_FT_HOURS`.
`CHC_AC_COMMUNITY=1` (default 0) also adds community songs to the ordinary `train_generator.bat` /
`finetune_demucs.bat`; leave it at 0 unless the A/B said so.

## Extra official charts

Harmonix and Neversoft charts that are on Chorus Encore / RhythmVerse but not in the official set. Double-click
(or run) `app2\scripts\autochart\winkit\official_extra_all.bat`. It is resumable and ends with
`data\official_extra\ALL_DONE.txt` or `FAILED.txt` (progress in `data\official_extra\steps.log`).

Before: the cached listing (`fetch_community.bat` / `fetch_community.py enumerate`), `separate.bat`, and
`ab_community.bat` (its `models_ab_official` is the base arm). Free disk: up to 80 GB of downloads plus about
60 GB of feature cache.

| step | what it does |
|---|---|
| select | official-looking uploads from the cached listing, mapped to a game and a style. Left out: Beenox, Vicarious, Underground Development, FreeStyleGames games, DJ Hero, Rock Band Network, customs, a second name in the charter credit, an unidentified game, test songs, songs we already have. One entry per song. Counts per game, and the commonest unidentified credits, in `selected.json` |
| download | the best upload of each song; if it fails a check, the next. RhythmVerse only with its owners' permission (see the .bat) |
| check | parses; all four difficulties; rule breaks no higher than the 99th percentile of the real official set; chart and audio within 10 s; studio-only credit; Expert note count against the song's other uploads. Writes `manifest.json` and `check_report.json` |
| ab_official_extra | trains **only the extra arm** (`models_ab_extra`): timing nets with the settings `ab_community.bat` used, fret nets, reducer, HOPO, star power, density, conventions, tuning. Compares with `models_ab_official` (not retrained) on dev: `ab_out\compare_extra.txt` / `.json` |

`CHC_AC_OFFICIAL_EXTRA=1` (default: unset) adds the extra charts to the official loaders; the job sets it for
its own training steps only. Their cache is `work\cache\corpus_extra`, so other jobs are unaffected.

Verdict: `reject` (grammar violation, or NPS / chord share / fret change rate / big-jump share over 20 % up);
`no accuracy gain` (none of mean Expert onset F +0.005, mean lanes +0.01, mean reducer F +0.01, or something
fell by more than 0.005); `accepted with drift` (listed); `pass`. Nothing is adopted automatically.

Limit of this comparison: only the base arm's timing nets and conventions come from `ab_community.bat`; its
fret, reducer, HOPO, star power and density files are the ones already in that folder (copies of the shipped
ones). A difference there can come from retraining on this PC as much as from the extra charts.

## Lead guitar fret model v2

`frets_v2_all.bat` (needs ab_community.bat and its cached corpus; no other job running): copies
`models_ab_official` to `models_ab_frets_v2_base` and `models_ab_frets_v2`, prints the fret diagnostics of the
base, trains `fret_guitar_v2.onnx` (with the extra official charts too if they are cached;
`CHC_AC_FRETS_V2_EXTRA=0` in settings.bat leaves them out) and writes `ab_out\compare_frets_v2.txt`.

## Lead guitar hand position
`hand_all.bat` (needs frets_v2_all.bat first; no other job running): copies `models_ab_frets_v2` to
`models_ab_hand`, trains `hand_guitar.onnx` on the same cached examples, tunes `hand_guitar.json` on dev and
writes `ab_out\compare_hand.txt`. Log `logs\ab_hand.log`; `ab_out\hand\ALL_DONE.txt` or `FAILED.txt`.

## Handing results back
Run `pack.bat`, then send `winkit_out.zip`: new models, checkpoints, the comparison, logs and metrics.
The exported separator is `winkit_out\htdemucs6s-ft-v1-fp16.onnx` with its size and SHA-256 in the
matching `.json` (it is inside the zip too). The app cannot use a 6-stem model until its code is changed.

## Folders
    app\            the app's code and scripts\autochart (all training and evaluation scripts, notes)
    winkit\         the job runner; commands.json holds every command
    data\           charts, stems, evaluation songs (dev/final/rhythm), separated evaluation songs
    work\           feature cache, fine-tune checkpoints, evaluation results
    models_new\     what you train        models_shipped\  the separator the app ships today
    logs\  status.json  pipeline.log
    tools\  .venv\  cache\   Python, packages, ffmpeg, downloaded Meta models

Any script can also be run by hand from a command prompt in this folder, for example
`.venv\Scripts\python winkit\pipeline.py --jobs evaluate final`.
