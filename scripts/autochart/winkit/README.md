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
* **Official charts only** (Harmonix and Neversoft). Do not add community charts to the data.
* **Test sets are never trained on.** Use **dev** for every decision and for tuning. Run
  `evaluate_final.bat` (the **final** set) **once per model you intend to ship**, and do not change
  anything because of what it says. The final set has already been looked at once, for the baseline models,
  so it is no longer untouched: say so when you report a second look. `rhythm` (`evaluate.bat rhythm`) is for the lead/rhythm split only.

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
