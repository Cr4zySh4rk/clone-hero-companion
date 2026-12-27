# Chart generator: how it works, data rules and the iteration log

## Pipeline (chcompanion/autochart/)

audio -> (Demucs stems, separate.py) -> beats.py (tempo map, downbeats) -> drums.py / pitched.py
(Expert notes) -> reduce.py (Hard/Medium/Easy) -> chartio.py (.chart). `generate.py` is the entry point;
The optional rhythm guitar is a weave of the lead and bass parts (`rhythm.py`, see "Rhythm guitar";
`guitarsplit.py` is an old heuristic, kept only as a baseline).

| part | model (models/) | numpy around it |
|---|---|---|
| beats | `beat.onnx`: beat/downbeat activation from the mix | tempogram, Viterbi tempo path, DP beat tracker, tempo map |
| drums | `drums.onnx`: 8 pad classes from the drum stem + position in the bar | peak picking, grid snapping, two-hand limit |
| bass, guitar | `bass.onnx` / `guitar.onnx`: onset, chord, sustain, open | grid snapping, sustain rules, harmonic-salience pitch |
| frets | `fret_bass.onnx` / `fret_guitar.onnx`: pitch contour + previous fret -> fret, chord shape | Viterbi |
| lead frets v2 | `fret_guitar_v2.onnx` when present: phrase sequence model (see "Lead guitar fret model v2") | Viterbi |
| lead hand position | `hand_guitar.onnx` when present (with v2): where the hand sits per 2 bars (see "Lead guitar hand position") | Viterbi |
| conventions | `conventions.json`: thresholds (tuned on dev), sustain gap/length, star power spacing (counted) | |

## Data and splits

Only Harmonix and Neversoft charts are used. Community charts are never read for training or evaluation.

* **train**: the official library train split (80/20 by title, seed 7) plus every chart under
  `<data>/official` with stems (579 songs cached so far). Test songs, and any other version of them, are
  excluded by title and artist (`corpus.py`). Conventions are counted from all official training charts.
* **held**: the other 20% of the library.
* **dev** (external, 20 + 20): iteration and threshold tuning.
* **final** (external, 20 + 20): evaluated once, at the end.
* **rhythm** (external, Neversoft with PART RHYTHM): the lead/rhythm work, split by song (see "Rhythm guitar").

## Commands

    python corpus.py                          # training cache (outside the repo)
    python gen_data.py dev                    # dev feature cache
    python train_nets.py beat|drums|bass|guitar
    python train_frets.py
    python train_frets.py --model v2          # lead guitar sequence model, from the same caches
    python fret_diagnostics.py dev           # what kind of fret mistakes are made
    python tune.py --mode sep
    python eval_generate.py dev [--mode sep] [--chain]
    python eval_split.py --mode sep

## Settings (environment)

| variable | meaning | default |
|---|---|---|
| `CHC_AC_DATA` | charts, stems, test sets | `/home/claude/acdata` |
| `CHC_AC_SEP` | separated test stems | `<data>/sep` |
| `CHC_AC_CACHE` | feature cache | `/home/claude/acwork/cache` |
| `CHC_AC_OUT` | trained models, checkpoints, conventions.json (seeded with the shipped ones; evaluation then uses them) | repo `models/` |
| `CHC_AC_DEVICE` | `cpu` or `cuda` (training, separating) | `cpu` |
| `CHC_AC_WIDTH`, `_STEPS`, `_BATCH`, `_LENGTH` | network width, steps, batch, crop in frames | 64, 6000, 12, 600 |
| `CHC_AC_WORKERS`, `_THREADS` | batch-making threads, torch CPU threads | 1, 1 |
| `CHC_AC_FRET_WIDTH`, `_FRET_EPOCHS`, `_FRET_BATCH` | fret networks | 128, 15, 256 |
| `CHC_AC_SEP_PROB` | share of crops taken from the separated variant, where cached | 0.6 |
| `CHC_AC_MIN_FREE_GB` | stop caching below this much free disk | 2.5 |
| `CHC_FFMPEG` | ffmpeg program | found on PATH |

Each command line flag (`--steps`, `--width`, ...) overrides its variable.

## Full retrain on a GPU machine

For a Windows PC with an NVIDIA card (PowerShell; Linux is the same with `export`). Not yet run on Windows
or CUDA; the CPU path of every step is what has been tested.

**0. Copy over** the repository and, from the current machine, `acdata/charts`, `acdata/stems`,
`acdata/external`, `acdata/sep` (test sets, already separated) and `acdata/official`.
Disk: about 45 GB for the stems of all official songs, about 25 GB of cache, 25 GB more for separated
variants (estimated from 602 songs = 9 GB and 579 cached = 5 GB). Keep 100 GB free.

**1. Set up** (Python 3.11 or 3.12; ffmpeg and curl on PATH; run from the repository root):

    py -3.12 -m venv venv ; venv\Scripts\activate
    pip install torch --index-url https://download.pytorch.org/whl/cu124
    pip install -r requirements.txt numpy onnx onnxruntime-gpu
    pip uninstall -y onnxruntime ; pip install --force-reinstall --no-deps onnxruntime-gpu
    $env:CHC_AC_DATA="D:\ac\data" ; $env:CHC_AC_CACHE="D:\ac\cache" ; $env:CHC_AC_OUT="D:\ac\models"
    $env:CHC_AC_DEVICE="cuda" ; $env:CHC_AC_WORKERS="8"
    cd scripts\autochart

**2. Fetch the remaining stems** (resumes; test songs are excluded):

    python -I fetch_official.py --out $env:CHC_AC_DATA\official --test $env:CHC_AC_DATA\external --stem-gb 60

**3. Build the cache** (the second command downloads the app's Demucs model and separates every training
song on the GPU; several hours). To go faster, run several of either with `--shard 0/4` ... `--shard 3/4`.

    python corpus.py
    python corpus.py --sep
    python gen_data.py dev

**4. Train** (bigger than the shipped nets; the four ONNX nets plus reducer must stay under 10 MB, and
width 128 is roughly 1.2 MB per net):

    python train_nets.py beat   --width 128 --steps 40000 --batch 48
    python train_nets.py drums  --width 128 --steps 40000 --batch 48 --separated 0.4
    python train_nets.py bass   --width 112 --steps 30000 --batch 48 --separated 0.6
    python train_nets.py guitar --width 112 --steps 30000 --batch 48 --separated 0.6
    python train_frets.py --width 256 --epochs 30
    python train_frets.py --conventions-only

With more data, watch the printed dev loss: if it is still falling at the end, add steps.

**5. Tune thresholds and evaluate** (dev only while iterating):

    copy $env:CHC_AC_OUT\conventions.json $env:CHC_AC_OUT\conventions.before-tune.json
    python tune.py --mode sep
    python eval_generate.py dev --mode sep --chain
    python eval_generate.py dev --mode true --chain

Compare with the tables below. Keep the tuned thresholds only if they beat the untuned ones on these
(on the last drum retune they did not). Adopt a new model only if it beats the shipped one on dev, then
copy the `.onnx` files and `conventions.json` from `CHC_AC_OUT` into `chcompanion/autochart/models/`.
The **final** set has now been looked at once; a second look is no longer an untouched test, so say so
when reporting it.

## Iteration log

All numbers: external dev set, true stems, beats estimated from the mix unless said otherwise.
Onset F = +-50 ms; beat F = +-70 ms.

| # | change | result |
|---|---|---|
| 1 | Beat network, no time-stretch augmentation | val loss 0.23, overfits after ~200 steps |
| 2 | Time-stretch, transposition, EQ, stem-remix augmentation | val loss 0.189; beat F 0.861, downbeat F 0.657 |
| 3 | Tempo comb tuned (lags 1/2/4 weighted .5/1/.7), DP tightness 100 | beat F 0.874, downbeat F 0.679 |
| 4 | First drum network | onset F 0.837, kick F 0.59, snare F 0.42 (nps 0.92) |
| 5 | **Bug**: tempo map shifted every note by a beat when the first beat sat at 0 s | onset F 0.913, kick 0.95, snare 0.88, pads exact 0.63 |
| 6 | Read Neversoft five-lane drums as Clone Hero's four pro lanes (chartio drops the 5th pad) | fixes Neversoft cymbal/green labels |
| 7 | Bass/guitar onset networks and first fret networks; thresholds tuned on dev | onset F bass .90, guitar .81; fret moving-motion bass .59, guitar .36 |
| 8 | Fret features: spectral shift between consecutive notes, longer pitch window; more regularised fret net | dev teacher-forced fret accuracy bass .63, guitar .54 |
| 9 | Drums: probabilities blended across similar bars | pads exact .635 -> .645 |
| 10 | Motion weight 3 (bass) / 2.5 (guitar); thresholds retuned | moving-motion bass .70-.78, guitar .63; bass lane .46; guitar onset F .82 |
| 11 | Neversoft bass: lowest pitches become open notes | open rate 14.2% vs official 14.3% (was 0) |
| 12 | Separated-stem check (Demucs of the mix, models still trained on true stems only) | onset F drums .89 (true .92), bass .83 (.90), guitar .77 (.82); this is what a user's MP3 gets |
| 13 | Corpus switched to the official Harmonix/Neversoft fetch (3,184 charts, 602 with stems) in a compact 8-bit cache; test songs excluded again by title+artist; dev songs never trained on | retraining in progress |
| 14 | Beat network retrained on the official corpus (~300 songs seen by the end of its run; degradation + stem-remix augmentation), downbeat activation weighted up | beat F .874 -> .886, downbeat F .679 -> .70; val loss .189 -> .142 |
| 15 | Drum network retrained on up to 560 official songs (width 72) | val loss .094 -> .064; same thresholds: onset F true .919 -> .943, separated .891 -> .913 |
| 16 | Drum thresholds retuned on separated dev stems | true: onset .946, pads exact .704 (was .645); separated: onset .922, pads exact .705 (was .629) |
| 17 | chartio now converts five-lane drums itself; dropped the workaround of #6 and rebuilt 21 label files (differences only at orange+green hits) | labels match Clone Hero |
| 18 | Fret networks retrained on 563/574 official songs (427k bass, 492k guitar notes) | dev teacher-forced fret accuracy bass .63 -> .79, guitar .54 -> .67 |
| 19 | Wider fret network (256), 30 epochs | bass .80, guitar .67 |
| 20 | Guitar onset network retrained on the official corpus (577 songs, 8000 steps) + thresholds retuned on separated dev | guitar onset F: true .82 -> .862, separated .766 -> .792; fret motion (separated) .54 -> .61 |
| 21 | Bass onset network retrained on the corpus (5000 steps) + retune | bass onset F: true .90 -> .908, separated .83 -> .848; lane .46 -> .51 true / .47 separated; fret motion .86-.88 |
| 22 | Full chain audio -> Expert -> reducer scored against official Hard/Medium/Easy (eval --chain) | Easy uses 3 frets, Medium 4, as officials do; orange under-used at Expert (8% vs 17%) |
| 23 | Bass/guitar onset nets fine-tuned imitating separated stems (full backing, more lost detail) | under 0.2 points change (guitar sep .792 -> .793, bass .848 -> .849): onset nets have plateaued for this data/size |
| 24 | Per-fret weights so the ends of the neck are used about as much as officials do | guitar orange 5% -> 11% of notes (official 13%), lane accuracy unchanged, within-one-fret .73 -> .70 |
| 25 | Fret decoding experiments on separated dev (marginal decoding, motion weight, temperature, averaging over repeated bars) | all within 0.6 points of the current decoder: fret choice has plateaued (guitar lane acc .19, within one .71) |
| 26 | Chord-shape weights and a milder per-fret weight | 3-note chords 4% -> ~11% (official 16%); orange share 8% (official 13%); within-one .70 -> .71 |
| 27 | Star power and sustains checked against officials (separated dev) | phrases per song within 10%, length 3.8 vs 4.0 beats (GH 7.8 vs 8.0), sustain length ratio 1.00; no change needed |
| 28 | Drum net fine-tuned imitating separated stems; retuning its thresholds afterwards was rejected (pads exact fell) | pads exact true .704 -> .717, separated .705; yellow/blue/green +.001 to +.012 |
| 29 | Beat net retrained longer with separated-stem imitation (8000 steps) | beat F .885 -> .895 true, .886 -> .893 separated; downbeat +.01. Final model set |

## Final results (model set of #29; final evaluated once, nothing tuned afterwards)

40 songs per set (20 Harmonix, 20 Neversoft), Expert, beats estimated from the mix.

| metric | dev true | dev separated | final true | final separated |
|---|---|---|---|---|
| beat beat_F | 0.895 | 0.893 | 0.863 | 0.863 |
| beat downbeat_F | 0.712 | 0.706 | 0.738 | 0.732 |
| drums onset_F | 0.945 | 0.922 | 0.948 | 0.939 |
| drums nps_ratio | 0.980 | 0.954 | 0.977 | 0.945 |
| drums kick_F | 0.968 | 0.964 | 0.940 | 0.936 |
| drums snare_F | 0.914 | 0.898 | 0.919 | 0.908 |
| drums yellow_F | 0.808 | 0.758 | 0.806 | 0.794 |
| drums blue_F | 0.595 | 0.552 | 0.576 | 0.526 |
| drums green_F | 0.730 | 0.693 | 0.680 | 0.662 |
| drums cymbal_acc | 0.990 | 0.989 | 0.993 | 0.989 |
| drums exact_pads | 0.714 | 0.706 | 0.685 | 0.676 |
| bass onset_F | 0.909 | 0.848 | 0.921 | 0.862 |
| bass nps_ratio | 1.100 | 0.984 | 1.076 | 1.002 |
| bass lane_acc | 0.472 | 0.466 | 0.521 | 0.495 |
| bass within1 | 0.811 | 0.794 | 0.867 | 0.846 |
| bass motion | 0.881 | 0.856 | 0.898 | 0.872 |
| bass motion_moving | 0.796 | 0.758 | 0.836 | 0.809 |
| bass sus_rate | 0.135 | 0.145 | 0.147 | 0.174 |
| bass sus_ref | 0.134 | 0.134 | 0.137 | 0.137 |
| bass open_rate | 0.074 | 0.082 | 0.065 | 0.061 |
| bass open_ref | 0.068 | 0.068 | 0.075 | 0.075 |
| guitar onset_F | 0.860 | 0.789 | 0.888 | 0.809 |
| guitar nps_ratio | 1.003 | 1.013 | 0.988 | 0.995 |
| guitar lane_acc | 0.235 | 0.189 | 0.278 | 0.224 |
| guitar within1 | 0.751 | 0.711 | 0.790 | 0.722 |
| guitar motion | 0.704 | 0.608 | 0.729 | 0.618 |
| guitar motion_moving | 0.637 | 0.532 | 0.712 | 0.585 |
| guitar chord_rate | 0.303 | 0.269 | 0.231 | 0.199 |
| guitar chord_ref | 0.307 | 0.307 | 0.296 | 0.296 |
| guitar sus_rate | 0.147 | 0.145 | 0.151 | 0.153 |
| guitar sus_ref | 0.148 | 0.148 | 0.136 | 0.136 |

### harmonix

| metric | dev true | dev separated | final true | final separated |
|---|---|---|---|---|
| beat F | 0.855 | 0.850 | 0.901 | 0.901 |
| downbeat F | 0.712 | 0.700 | 0.746 | 0.746 |
| drums onset F | 0.944 | 0.910 | 0.952 | 0.944 |
| drums pads exact | 0.648 | 0.638 | 0.618 | 0.606 |
| bass onset_F | 0.924 | 0.844 | 0.948 | 0.887 |
| bass lane_acc | 0.447 | 0.425 | 0.553 | 0.496 |
| bass motion | 0.899 | 0.848 | 0.895 | 0.859 |
| bass open_rate | 0.000 | 0.000 | 0.000 | 0.000 |
| guitar onset_F | 0.879 | 0.793 | 0.924 | 0.827 |
| guitar lane_acc | 0.245 | 0.199 | 0.280 | 0.230 |
| guitar motion | 0.698 | 0.591 | 0.721 | 0.608 |
| guitar chord_rate | 0.259 | 0.217 | 0.193 | 0.164 |

### neversoft

| metric | dev true | dev separated | final true | final separated |
|---|---|---|---|---|
| beat F | 0.929 | 0.929 | 0.824 | 0.823 |
| downbeat F | 0.711 | 0.711 | 0.730 | 0.719 |
| drums onset F | 0.947 | 0.932 | 0.944 | 0.933 |
| drums pads exact | 0.775 | 0.767 | 0.758 | 0.752 |
| bass onset_F | 0.893 | 0.851 | 0.894 | 0.836 |
| bass lane_acc | 0.498 | 0.510 | 0.488 | 0.494 |
| bass motion | 0.860 | 0.863 | 0.901 | 0.886 |
| bass open_rate | 0.151 | 0.169 | 0.126 | 0.125 |
| guitar onset_F | 0.842 | 0.786 | 0.849 | 0.790 |
| guitar lane_acc | 0.226 | 0.181 | 0.276 | 0.217 |
| guitar motion | 0.710 | 0.625 | 0.739 | 0.631 |
| guitar chord_rate | 0.342 | 0.317 | 0.271 | 0.237 |

### Full chain: audio -> Expert -> reducer, against the official lower difficulties (onset F)

Last two columns: the same reducer fed the official Expert (dev, final), i.e. what a perfect Expert would give.

| part | dev true | dev sep | final true | final sep | dev from official | final from official |
|---|---|---|---|---|---|---|
| drums expert | 0.945 | 0.922 | 0.948 | 0.939 | - | - |
| drums hard | 0.904 | 0.891 | 0.915 | 0.910 | 0.942 | 0.960 |
| drums medium | 0.903 | 0.897 | 0.914 | 0.908 | 0.944 | 0.939 |
| drums easy | 0.887 | 0.879 | 0.880 | 0.881 | 0.919 | 0.910 |
| bass expert | 0.909 | 0.848 | 0.921 | 0.862 | - | - |
| bass hard | 0.859 | 0.818 | 0.863 | 0.828 | 0.920 | 0.924 |
| bass medium | 0.821 | 0.772 | 0.830 | 0.802 | 0.903 | 0.898 |
| bass easy | 0.791 | 0.747 | 0.754 | 0.728 | 0.867 | 0.839 |
| guitar expert | 0.860 | 0.789 | 0.888 | 0.809 | - | - |
| guitar hard | 0.799 | 0.737 | 0.819 | 0.751 | 0.893 | 0.887 |
| guitar medium | 0.752 | 0.697 | 0.774 | 0.693 | 0.883 | 0.863 |
| guitar easy | 0.706 | 0.656 | 0.689 | 0.608 | 0.836 | 0.796 |

## Lead/rhythm split (rhythm set, separated stems; evaluation only)

```
sep stems: 37 songs; official lead and rhythm differ in 27; stem wide enough to split in 37
split lead     onset_F=0.665 nps_ratio=0.571 lane_acc=0.289 motion=0.621 chord_rate=0.014 chord_ref=0.231
split rhythm   onset_F=0.852 nps_ratio=0.954 lane_acc=0.309 motion=0.693 chord_rate=0.449 chord_ref=0.277
single lead    onset_F=0.859 nps_ratio=0.926 lane_acc=0.351 motion=0.695 chord_rate=0.185 chord_ref=0.231
single rhythm  onset_F=0.848 nps_ratio=0.976 lane_acc=0.344 motion=0.692 chord_rate=0.185 chord_ref=0.277
```

The split does **not** beat writing the single transcription for both parts: the split lead loses about a third of the notes
(onset F .67 vs .86) and the split rhythm is over-chorded (.45 vs .28) with no better fret agreement. It stays off by default
(`split_guitar=False`) and should be offered as experimental or removed from the UI. Nothing was tuned on this set.

## Known weaknesses

* Guitar fret choice: exact fret .19-.28, within one .71-.80; contour direction .59-.73. Orange is used less than officials do.
* Drums: blue and green tom/cymbal lanes are weak (F .53-.73); Neversoft blue cymbals are never placed.
* Beats: F about .86-.89, downbeat about .71-.74; some songs come out at half or double tempo, or 1.5x.
* Separated stems (a user's MP3) cost about .06 onset F on bass and .07-.08 on guitar.
* Lower difficulties: Easy and Medium hold too many sustains (about .29 vs .11-.18 official on Easy, also from an
  official Expert, so it is the reducer); guitar Easy keeps about 15-20% too many notes.
* The held-out 20% of the library has not been evaluated on its own.
* Onset nets stopped improving at this size and corpus (#23); the next step is the bigger GPU retrain above.

## Star power and scoring

`starpower.py` places phrases, `chopt.py` scores a part and finds its best star power path,
`train_starpower.py` trains (`--work DIR` resumes) and compares (`--eval dev|held|final [--notes generated]`).
`eval_generate.py` prints `sp/<instrument>` rows on exit.

### Scoring rules used

Sources: Clone Hero manual (wiki.clonehero.net, "How to play"), "How CHOpt works"
(genericmadscientist.github.io) and CHOpt's engine values. 50 a gem (pro cymbal 65, .chart accent/ghost
x2); sustains ceil(length / floor(res / 25)) points (about 27 a beat at res 192), not multiplied by chords;
1x-4x every 10 combo (a chord is one, each drum gem is one); star power doubles; phrase 1/4 bar, whammy
1/30 bar a beat, activate from 1/2, a full bar lasts 8 measures. Assumed: full combo and whammy; no
squeezes or early whammy; drums activate anywhere (fills are not in the chart model), so drum figures are
an upper bound; no solo bonus.

### What officials do (3,150 training charts)

Harmonix: about 11 phrases a part, about 4 beats long, one per 42 beats, 61-73% start on a bar's first
beat. Neversoft: 8-9 phrases, 4 (drums) to 8 (guitar, bass) beats, one per 57-60 beats, 55-64% on the bar.
Lower difficulties always have notes inside the phrases; our chart stores star power per instrument, so
all difficulties share the spans. Optimiser on 300 random official charts: median star power gain .28-.30
(Harmonix guitar/bass), .17-.27 (Neversoft, drums lowest), median 3-4 activations.

### Iterations

| # | change | result |
|---|---|---|
| 1 | even note spacing (old method) | dev IoU .064, hit .19 |
| 2 | boosted trees score every candidate span (51 features), even-spacing search; 2,847 charts, 1.38M rows, 160 iterations | validation hit .32, IoU .14 |
| 3 | spacing weight 0.25 chosen on validation titles | |
| 4 | phrase count scale 0.94 chosen on dev | dev count ratio 1.06 -> .98, hit .279 -> .287 |

### Results (true stems; all styles and instruments pooled; official values in brackets)

`IoU`: time overlap with the official phrases; `hit`: phrases overlapping an official one; `start`:
starting within 0.25 s of one; `on bar`: starting on a bar line; `gain`: optimal path's share added.

| set, notes, method | count ratio | beats | on bar | IoU | hit | start | gain | activations ratio |
|---|---|---|---|---|---|---|---|---|
| dev, official, spaced | 1.05 | 4.9 (5.5) | .72 (.79) | .064 | .19 | .07 | .242 (.251) | .96 |
| dev, official, model | 0.98 | 5.8 (5.5) | .85 (.79) | .118 | .29 | .16 | .233 (.251) | .99 |
| final, official, spaced | 1.09 | 4.9 (5.4) | .79 (.73) | .060 | .18 | .06 | .235 (.243) | .98 |
| final, official, model | 1.01 | 5.7 (5.4) | .91 (.73) | .113 | .28 | .13 | .237 (.243) | .97 |
| final, generated, spaced | 1.09 | 5.0 (5.4) | .91 (.73) | .052 | .18 | .06 | .208 (.243) | .99 |
| final, generated, model | 1.15 | 5.6 (5.4) | .86 (.73) | .075 | .23 | .08 | .241 (.243) | 1.12 |

Dev with generated notes was run before iteration 4: spaced IoU .066 / hit .19, model .077 / .24, count
ratio 1.07 / 1.12; guitar IoU was slightly worse than spacing (.065 vs .073).

### Limits

* About 7 in 10 phrases do not overlap an official one: which exact bars charters picked is mostly not
  predictable from the notes. Count, length and scoring potential match well.
* Phrases start on bar lines more often than official ones.
* On generated charts there are 12-19% too many phrases on guitar/bass/drums (final): the count follows
  the estimated beat count, and beat errors (half/double tempo) carry over.
* Generated-note figures use true stems and the generator as it was at the time; separated stems untested.
* No unison phrases, drum activation fills or solo sections are written.

## Density, HOPO/tap and grammar

Files: `density.py` (metrics, official reference, activity gain, sustain limit), `grammar.py` (playability
rules), `hopo.py` (forced HOPO/strum); `models/density_ref.json`, `models/hopo.json`;
`scripts/autochart/density_ref.py`, `train_hopo.py`. Metric definitions are in the `density.py` docstring
(2-bar windows; NPS; VPS = sum |change of window NPS| / seconds; duration-weighted CoV; section
contrast; chord and sustain share). `eval_generate.py` now reports them against the official parts
(`d_*`), HOPO agreement, and runs the grammar on the generated Expert.

All numbers: true stems (separated stems were not available), beats from the mix; thresholds chosen on
dev; final run once.

### Iterations (dev)

| # | change | result | kept |
|---|---|---|---|
| D1 | Baseline density metrics | Expert CoV diff drums +.007, bass -.007, guitar -.020; NPS-curve corr .88 / .96 / .84 | - |
| D2 | Onset curve x (local activity / mean)^beta, beta -0.4..+0.6 | no setting beats 0 without losing F (guitar +0.1: CoV diff -.020 -> -.004 but per-song CoV error .040 -> .044, F -.002) | no: `shape_beta` 0 |
| D3 | Reducer: move the keep threshold towards the official notes-per-Expert ratio | from official Expert F .9007 -> .8942 at full weight, ratio error unchanged | no (removed) |
| D4 | Easy/Medium: keep only as many sustains as the official sustain ratio | see table | yes (Hard excluded: bass Hard got worse) |
| D5 | Taps (Neversoft) | precision at most .50 on held-out songs, recall under .10 | no |
| D6 | HOPO model overrides the natural rule | at 0.5 it lowered agreement on generated guitar (Hard .899 -> .888); margin .65 on Harmonix only | yes |
| D7 | Grammar rules | violations on official charts 0.08 % of notes (mostly Neversoft extended sustains and fast notes) | yes |

### Before / after

| | dev before | dev after | final before | final after | final official |
|---|---|---|---|---|---|
| sustain share bass Easy | .280 | .125 | .329 | .134 | .174 |
| sustain share bass Medium | .237 | .136 | .272 | .148 | .162 |
| sustain share guitar Easy | .296 | .178 | .297 | .173 | .165 |
| sustain share guitar Medium | .234 | .162 | .235 | .159 | .151 |
| grammar violations (generated, all parts) | 89 | 0 | 49 | 0 | - |

(Official shares, dev: .131, .152, .156, .166.) The only violations in generated charts were Easy drum
kicks together with a hand. Onset F, NPS ratio, CoV, VPS and curve correlation are unchanged to three
decimals by these changes.

### Density on final (after)

| part | onset F | NPS ratio | CoV diff | VPS diff | NPS-curve corr |
|---|---|---|---|---|---|
| drums Expert / Hard / Medium / Easy | .948 / .914 / .914 / .880 | .98 / 1.00 / 1.00 / 1.00 | +.008 / +.012 / +.011 / -.022 | +.005 / +.013 / +.018 / +.015 | .89 / .80 / .75 / .64 |
| bass | .921 / .863 / .828 / .748 | 1.08 / 1.15 / 1.14 / 1.16 | -.026 / -.021 / -.031 / -.019 | +.002 / +.007 / +.003 / .000 | .88 / .88 / .82 / .76 |
| guitar | .888 / .819 / .774 / .689 | .99 / 1.05 / 1.17 / 1.20 | +.005 / +.005 / -.005 / +.011 | -.008 / +.007 / +.025 / +.028 | .87 / .83 / .77 / .63 |

### HOPO/strum agreement

| | dev natural rule | dev model | final natural rule | final model |
|---|---|---|---|---|
| official notes, Harmonix | .9711 | .9779 | .9737 | .9736 |
| official notes, Neversoft | .9695 | .9695 (unused) | .9590 | .9590 (unused) |
| generated guitar Expert, on shared notes | .860 | .853 at margin 0.5; natural at .65 | - | .848 |

The dev gain on Harmonix did not appear on final: **the HOPO model gives no measurable benefit** and can
be dropped by deleting `models/hopo.json` (the natural rule is then used).

### Known limits

* Density shaping of Expert is off; the dev sweep was on true stems only. With separated stems the
  earlier baseline had guitar flatter (CoV -.054) and bass spikier (+.055) than official: sweep
  `shape_beta` again on separated dev stems.
* Lower difficulties of bass and guitar still have 5-20 % too many notes, largely inherited from the
  generated Expert.
* No tap notes. Adding missing difficulties to an existing chart (service) gets the grammar and sustain
  limit, but no HOPO forcing.

### Separated stems (a user's MP3): shaping, then the full evaluation

Demucs stems of the test mixes, beats from the mix.

**Shaping sweep (sep dev).** beta -0.3..+0.4, windows of 1, 2 and 4 bars, per instrument.

| instrument | beta (2 bars) | onset F | lane | CoV error per song | NPS-curve corr | kept |
|---|---|---|---|---|---|---|
| guitar | 0 -> +0.25 | .7894 -> .7911 | .1894 -> .1877 | .079 -> .068 | .664 -> .675 | yes |
| bass | 0 -> -0.3 | .8475 -> .8471 | .4660 -> .4666 | .084 -> .079 | .806 -> .804 | yes |
| drums | any | no gain (F falls) | | | | no |

Window length made no useful difference. On true stems the same settings do not help (D2), so
`density.SEPARATED_BETA` applies only to stems the generator separated itself (`eval_generate.py --mode
sep` does the same). Stems the user supplies are not shaped.

**Results** (`eval_generate.py {dev,final} --mode sep --chain`; final run once). Lane is exact pads for drums.

| part | dev F | dev lane | dev NPS | dev CoV diff | dev sus (gen/official) | final F | final lane | final NPS | final CoV diff | final VPS diff | final corr | final sus | final F, true stems |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| drums X | .922 | .706 | 0.95 | +.009 | - | .939 | .676 | 0.95 | +.016 | +.011 | .864 | - | .948 |
| drums H | .891 | .669 | 1.00 | +.006 | - | .910 | .680 | 0.97 | +.018 | +.011 | .807 | - | .914 |
| drums M | .897 | .623 | 0.98 | +.006 | - | .908 | .674 | 0.97 | +.011 | +.014 | .738 | - | .914 |
| drums E | .879 | .716 | 1.01 | -.004 | - | .881 | .699 | 0.97 | -.014 | +.011 | .612 | - | .880 |
| bass X | .847 | .466 | 0.98 | +.042 | .147/.134 | .861 | .498 | 1.00 | -.028 | +.018 | .793 | .175/.137 | .921 |
| bass H | .818 | .454 | 1.04 | +.040 | .167/.157 | .825 | .481 | 1.07 | -.017 | +.021 | .806 | .195/.148 | .863 |
| bass M | .772 | .528 | 1.02 | +.029 | .150/.135 | .799 | .568 | 1.09 | -.032 | +.011 | .754 | .147/.134 | .828 |
| bass E | .746 | .609 | 1.05 | +.050 | .161/.115 | .726 | .623 | 1.13 | -.012 | +.013 | .705 | .152/.146 | .748 |
| guitar X | .792 | .188 | 1.03 | -.023 | .139/.148 | .810 | .228 | 1.00 | -.002 | -.014 | .700 | .149/.136 | .888 |
| guitar H | .737 | .200 | 1.10 | -.035 | .163/.175 | .751 | .217 | 1.08 | -.015 | -.002 | .659 | .166/.130 | .819 |
| guitar M | .695 | .243 | 1.18 | -.009 | .169/.168 | .695 | .265 | 1.19 | -.016 | +.028 | .621 | .161/.155 | .774 |
| guitar E | .655 | .406 | 1.16 | +.006 | .199/.179 | .608 | .430 | 1.22 | -.003 | +.031 | .494 | .190/.170 | .689 |

Grammar violations: 0 in the raw generated Expert (102k notes on final) and 0 in the output (304k).
HOPO agreement equals the natural rule's on every part.

**Star power on generated Expert** (count, activation ratios: ours / official; other pairs ours (official)).

| set | instrument | count ratio | beats | IoU | hit | gain | activations ratio |
|---|---|---|---|---|---|---|---|
| dev sep | guitar / bass / drums | 1.07 / 1.04 / 1.05 | 5.8 (5.9) / 6.3 (6.0) / 4.2 (4.5) | .081 / .088 / .067 | .26 / .26 / .23 | .257 (.287) / .258 (.260) / .203 (.205) | 1.04 / 1.06 / 0.97 |
| dev true | guitar / bass / drums | 1.07 / 1.04 / 1.03 | 6.1 (5.9) / 6.2 (6.0) / 4.3 (4.5) | .077 / .083 / .076 | .25 / .27 / .24 | .272 (.287) / .249 (.260) / .197 (.205) | 1.06 / 1.06 / 0.96 |
| final sep | guitar / bass / drums | 1.12 / 1.19 / 1.17 | 5.6 (5.6) / 6.0 (6.3) / 4.3 (4.3) | .097 / .092 / .072 | .28 / .28 / .23 | .260 (.278) / .258 (.257) / .200 (.194) | 1.14 / 1.17 / 1.10 |
| final true | guitar / bass / drums | 1.12 / 1.19 / 1.15 | 5.9 (5.6) / 6.1 (6.3) / 4.3 (4.3) | .100 / .084 / .081 | .31 / .28 / .24 | .260 (.278) / .254 (.257) / .194 (.194) | 1.07 / 1.19 / 1.01 |

Notes: bass was spikier than official on dev (CoV +.042 after shaping) but flatter on final (-.028), so
the bass setting may not carry over; final was not run unshaped. Separation costs little on drums, about
.04-.06 onset F on bass and .07-.08 on guitar (Easy/Medium guitar included).

## Rhythm guitar

The rhythm part is a weave of the best parts of lead and bass (`rhythm.py`): one part, never both at once,
switching with the song. It replaces "the lead again" (2.13.2 and before). The same code serves songs made
from audio and library songs, which need no audio when they already have Expert lead and bass charts.

### Evidence

`rhythm_analysis.py` over 60 official Neversoft training songs with rhythm, lead and bass (Expert, 10407 bars):

* Playing bars follow the lead (same onsets) 35%, the bass 16%, both (lead and bass coincide) 38%, neither
  11%. Solos follow the bass most (44%); verses and choruses lean to the lead; outros, bridges and
  pre-choruses are mostly "both".
* A class lasts about 3 bars; it changes at 53% of section starts and 27% of other bar steps.
* Rhythm notes per second .93 of the lead, 1.0 of the bass. Chords 33% of notes (31% two, 2.5% three),
  sustains 12.5%, no open notes (open bass -> green 73%, green-red 10%).
* Following the bass: same lane 41%, one lower 20%, two lower 14%, one higher 11%; a single bass note
  becomes a chord 38% of the time.
* "Own" bars: single-note lines 40%, held chords 27%, syncopated chords 11%, held notes 11%, strums 10%.

### Design

1. Bars from the time signatures; per bar the same measurements as the analysis (shared code). Without
   sections (generated charts), phrase starts are where lead or bass change, at latest every 8 bars.
2. Selector: multinomial logistic regression, lead / bass / own. A "both" bar trains as half lead, half
   bass (it says nothing about which to prefer; either is right in validation). Every training row is used a
   second time without its section label.
3. Viterbi over the playing bars: switching costs `-log(p)` with p higher at section / phrase starts and
   after rests; runs of at least 2 bars; a part with nothing to play is ruled out.
4. Rendering:
   * lead: as it is (opens -> green);
   * bass: each bar moved 0 / -1 / -2 / +1 / +2 lanes (likely in the officials, near the hand's last
     position, the same as the bar before if as good); power chords from the official shape map on
     unhurried beat and 8th notes, longest first, up to the official rate;
   * own (only where the lead is sparse or held): held chords, or one of the official strum patterns that
     fits the onsets of lead and bass, on the lead's chords or the bass's root.
5. Not overcharted: a bar above the official p90 NPS (7.15) is thinned to it (a lead solo to p75, 5.5), the
   weakest positions first and never leaving a gap over a beat; p95 (8.35) is the ceiling.
6. Where the source changes, the new part starts within two lanes of the old one (the run is moved on the
   neck; grammar first, then this, which only changes lanes).
7. Grammar with the hybrid sustain rules (no overlap, nothing inside a sustain, chords end together).
   Hard / Medium / Easy come from the guitar reducer, as for the lead.

### Fitting and checking (PC)

    winkit\train_rhythm_weave.bat     # bars.jsonl + analysis.json -> rhythm_out\rhythm_weave.json
    winkit\eval_rhythm.bat            # rhythm-test/dev/final: official input and audio input -> eval_*.json

Copy the fitted `rhythm_weave.json` to `chcompanion/autochart/models/` to ship it. The shipped one is
**hand-set** from the statistics above: it has not been fitted or measured on official charts yet. The
baseline in the evaluation is the old behaviour (a copy of the lead). The official parts often are the
lead, so the weave may score below that baseline on onset F; the class agreement and switch rate say how
alike the weaving is.

## Rhythm guitar: separating it from the audio (earlier attempt)

Goal: a real PART RHYTHM for the lead + rhythm mode. Outcome: **no model is shipped.** With
`split_guitar=True`, `generate()` then wrote the guitar transcription for both parts (before: the
heuristic split). Script: `train_rhythm.py`.

### Data

* 38 folders in `external/rhythm`; 36 used. Jealous Guy (the only Harmonix one) has no PART RHYTHM, King
  Nothing is also a dev song. All 36 are Neversoft, one game, one band (Metallica).
* `guitar.opus` holds **both** guitars, in stereo; `bass.opus` is the bass (note onsets agree with PART
  BASS). There is no separate rhythm-guitar stem. Separated: Demucs "other".
* Split (seed 7): 19 train, 5 val, 12 test. Models and thresholds were chosen with 4-fold
  cross-validation (CV) on train + val.
* Official lead and rhythm are mostly the same: on train + val 90% of onsets coincide, 87% of those have
  the same frets, and 25% of songs are identical. Rhythm has more chords (.29 vs .24) and green
  (.40 vs .34), about the same notes per second and sustains.
* 64 other official charts with a rhythm part (no stems; test, dev and final titles removed). Without
  those whose "rhythm" is the bass: rhythm minus lead chord rate +.11 (Neversoft, 39 songs) and +.23
  (Harmonix, 11); notes per second .86 and .98 of the lead.

### Method

The shipped `guitar.onnx` was rebuilt in torch (same output to 1e-6), a zero-initialised stereo branch
added (per band: how much is off-centre, and which side), and the whole net fine-tuned on PART RHYTHM,
true and separated stems mixed. Frets: the shipped pitch analysis and fret network. Onset, chord and
sustain thresholds were set per candidate on out-of-fold output.

### Iterations (CV on 24 songs, scored against PART RHYTHM; T true stems, S separated)

| # | candidate | onset F T / S | lane T / S | within one T / S | chord rate T / S (official .261) |
|---|---|---|---|---|---|
| 0 | guitar transcription, shipped thresholds | .882 / .855 | .390 / .354 | .812 / .781 | .165 / .174 |
| 1 | the same with rhythm thresholds (.45 / .40 / .60) | .882 / .862 | .385 / .342 | .814 / .790 | .232 / .276 |
| 2 | fine-tuned on rhythm, with stereo input | .880 / .870 | .390 / .355 | .817 / .797 | .242 / .284 |
| 3 | fine-tuned on rhythm, without it | .881 / .871 | .389 / .353 | .815 / .796 | .241 / .286 |
| 4 | control: the same fine-tune on **lead** | .886 / .872 | .389 / .353 | .815 / .794 | .242 / .289 |

Also tried on the 5 val songs: last layers only, a tenth of the step size, 1500 steps (validation loss
rises after about 200-400). None stood out. Not tried: longer context, fine-tuning the fret network,
rhythm-specific fret and chord-shape weights.

The control is the finding: a net that never saw a rhythm chart does as well on rhythm as the rhythm
nets. What fine-tuning gains is adaptation to these songs' separated stems, not knowledge of the rhythm
part. The stereo input adds nothing.

### Test third (12 songs, looked at once, beats from the mix)

Rule fixed beforehand: ship only if the rhythm model beats (a) on separated-stem onset F by .01, is no
more than .005 worse on any of onset F, lane and within one, on either kind of stem, and also beats (c).

| part, stems | candidate | onset F | lane | within one | chord rate (official) | NPS ratio |
|---|---|---|---|---|---|---|
| rhythm true | a: transcription for both | .852 | .352 | .802 | .191 (.304) | 1.04 |
| | b: old heuristic split | .838 | .324 | .821 | .357 | 0.98 |
| | c: (a) with rhythm thresholds | .852 | .343 | .803 | .258 | 1.09 |
| | d: rhythm model | .851 | .342 | .807 | .281 | 0.99 |
| | e: control, fine-tuned on lead | .852 | .339 | .802 | .280 | 1.03 |
| rhythm separated | a | .838 | .326 | .789 | .193 (.304) | 1.02 |
| | b | .854 | .298 | .812 | .461 | 0.97 |
| | c | .843 | .312 | .793 | .295 | 1.09 |
| | d | .850 | .321 | .799 | .336 | 1.00 |
| | e | .849 | .316 | .794 | .347 | 1.03 |
| lead true | a (also used by c, d, e) | .913 | .386 | .834 | .191 (.243) | 0.95 |
| | b | .766 | .310 | .753 | .027 | 0.69 |
| lead separated | a (also used by c, d, e) | .868 | .340 | .800 | .193 (.243) | 0.93 |
| | b | .665 | .281 | .731 | .020 | 0.57 |

Rhythm onset F minus (a), 95% bootstrap interval over songs, separated: b +.000..+.036, c -.001..+.011,
d +.003..+.022 (better on 7 of 12), e +.005..+.019 (better on 11 of 12). On true stems d is
-.010..+.008.

Decision: the model (d) fails the rule. Lane is .010 worse than (a) on true stems, it gains nothing there,
and the lead-trained control does as well. The old split has the best rhythm onset F on separated stems
and more notes within one fret, but writes 31-43% fewer lead notes than officials (lead onset F .77 / .67 against .91 / .87), so it is
out.
The fine-tuned net is under 1 MB; the size limit played no part.

### What would be worth doing next

* Separate guitar onsets may gain from fine-tuning on separated stems (CV lead onset F, control: .866 ->
  .883; true .921 -> .923), but this was measured on one band from one game and needs a test on other
  music before the guitar net is changed.
* Rhythm thresholds alone (c) bring the chord rate close to the official one without a model, at a
  slightly worse lane accuracy. Not shipped: the rule asked for a model that beats (a).
* A real rhythm model needs more songs with stems where the parts differ, from more than one band, and
  Harmonix ones.

## GPU round 1 + cloud pieces

The first GPU round (on an older copy of the code) folded into the current one, which has the pieces
made meanwhile: star power placement, density shaping, HOPO model, grammar, Easy/Medium sustain limit.

* **From the GPU round:** `beat/drums/bass/guitar/fret_bass/fret_guitar.onnx`, `reducer.json`,
  `conventions.json` (no key had been added to it since, so it is taken as it is), and the separator
  `htdemucs6s-ft-v1-fp16.onnx` (fine-tuned six stems, 60 MB, dev SDR over the charted stems 7.21 against
  6.76 for the four-stem model). It is now `models.CURRENT`; its release asset
  (`autochart-models-2`) must be uploaded before shipping. Owners of the four-stem model are asked once;
  declining, or a failed download, keeps the old one working.
* **Shaping on separated stems:** swept again with the new separator. Bass -0.3 now costs onset F
  (.8952 unshaped, .8910 at -0.3): off. Guitar 0.25 stays, but is close to neutral: Expert F .8175 (.8161
  unshaped), NPS-curve corr .708 (.695); Easy F .673 (.678).
* **Sustain limit:** still needed with the new reducer (bass Easy sustain share .278 -> .148, guitar
  Easy .287 -> .202; official .115 and .179).
* **HOPO model:** agreement equals the natural rule's on every part: no benefit, no harm; kept.
* **Star power** (dev, separated, generated notes), learned against even spacing: hit guitar .255 / .200,
  bass .284 / .193, drums .240 / .138; guitar IoU .068 / .075. Kept.
* **Grammar:** 0 violations (dev and final).

### Thresholds tuned again with everything on

`tune.py --mode sep` on dev with the new models and new separated stems, shaping active and the grammar
applied. It tunes onset/drum-class/chord/open/sustain thresholds and the motion weight; fret and shape
biases and star power settings are not its job and were left. Drums, bass and Harmonix guitar came out
identical to the GPU run's values. Only Neversoft guitar moved (onset .52 -> .60, chord .55 -> .65,
motion 1.2 -> .7):

| dev guitar Expert | onset F sep | lane sep | onset F true | lane true |
|---|---|---|---|---|
| GPU-tuned (shipped) | .818 | .227 | .873 | .258 |
| tuned again | .815 | .232 | .865 | .262 |

Onset F decides: the GPU run's `conventions.json` is shipped.

### Dev: old shipped / GPU run without the cloud pieces (PC) / combined

Separated stems are from the new separator in all three columns. X, H, M, E = difficulty; lane is exact
pads for drums. The old and PC columns are the GPU machine's own evaluation.

| part | F sep old/PC/comb | lane sep old/PC/comb | NPS sep PC/comb | sus sep PC/comb (official) | F true old/PC/comb | lane true old/PC/comb |
|---|---|---|---|---|---|---|
| drums X | .920 / .940 / .940 | .700 / .756 / .756 | .970 / .970 | - | .945 / .953 / .952 | .714 / .781 / .778 |
| drums H | .890 / .899 / .899 | .665 / .712 / .712 | 1.013 / 1.013 | - | .904 / .910 / .906 | .674 / .732 / .729 |
| drums M | .895 / .906 / .906 | .616 / .684 / .684 | 1.006 / 1.006 | - | .903 / .911 / .910 | .653 / .708 / .704 |
| drums E | .877 / .893 / .893 | .703 / .746 / .749 | 1.027 / 1.027 | - | .887 / .900 / .898 | .715 / .752 / .755 |
| bass X | .845 / .895 / .895 | .469 / .494 / .494 | 1.031 / 1.031 | .135 / .135 (.134) | .909 / .929 / .928 | .472 / .496 / .496 |
| bass H | .817 / .850 / .850 | .450 / .488 / .488 | 1.113 / 1.113 | .153 / .153 (.157) | .859 / .877 / .876 | .460 / .486 / .486 |
| bass M | .771 / .811 / .811 | .533 / .553 / .553 | 1.067 / 1.067 | .223 / .139 (.135) | .821 / .832 / .830 | .539 / .570 / .579 |
| bass E | .750 / .773 / .773 | .608 / .610 / .610 | 1.081 / 1.081 | .278 / .148 (.115) | .791 / .797 / .797 | .608 / .631 / .632 |
| guitar X | .777 / .816 / .818 | .184 / .227 / .227 | 1.044 / 1.059 | .147 / .143 (.148) | .860 / .873 / .873 | .235 / .258 / .258 |
| guitar H | .732 / .757 / .757 | .196 / .232 / .230 | 1.110 / 1.113 | .168 / .164 (.175) | .799 / .809 / .808 | .245 / .253 / .253 |
| guitar M | .691 / .721 / .720 | .240 / .298 / .297 | 1.191 / 1.186 | .221 / .172 (.168) | .752 / .764 / .765 | .301 / .329 / .329 |
| guitar E | .652 / .678 / .673 | .402 / .449 / .442 | 1.147 / 1.135 | .287 / .202 (.179) | .706 / .716 / .715 | .439 / .468 / .465 |

Beat F separated .895 / .899 / .899, downbeat F .711 / .694 / .694: downbeats on dev got slightly worse.

### Final (run once with the shipped configuration)

| part | sep F | sep lane | sep NPS | sep CoV diff | sep VPS diff | sep corr | sep sus (official) | true F | true lane | true NPS | true CoV diff | true corr | true sus |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| drums X | .950 | .731 | .970 | .012 | -.003 | .878 | - | .962 | .764 | .995 | .005 | .909 | - |
| drums H | .918 | .722 | .983 | .009 | .001 | .812 | - | .926 | .743 | 1.008 | .003 | .826 | - |
| drums M | .915 | .714 | 1.007 | .005 | .006 | .739 | - | .921 | .734 | 1.024 | .006 | .749 | - |
| drums E | .889 | .721 | .999 | -.018 | .001 | .638 | - | .891 | .734 | 1.015 | -.026 | .636 | - |
| bass X | .897 | .500 | 1.027 | -.018 | .017 | .829 | .146 (.137) | .932 | .533 | 1.020 | -.011 | .865 | .151 |
| bass H | .851 | .491 | 1.098 | -.010 | .018 | .825 | .165 (.148) | .876 | .530 | 1.095 | -.004 | .852 | .170 |
| bass M | .830 | .582 | 1.099 | -.033 | .008 | .773 | .121 (.134) | .851 | .612 | 1.096 | -.021 | .803 | .122 |
| bass E | .766 | .657 | 1.126 | -.015 | .010 | .705 | .123 (.146) | .784 | .673 | 1.118 | -.006 | .753 | .125 |
| guitar X | .849 | .267 | 1.053 | .003 | .009 | .743 | .139 (.136) | .896 | .308 | .998 | .007 | .876 | .145 |
| guitar H | .785 | .262 | 1.090 | -.002 | .008 | .722 | .156 (.130) | .822 | .294 | 1.039 | .008 | .822 | .170 |
| guitar M | .735 | .307 | 1.192 | -.004 | .033 | .656 | .149 (.155) | .783 | .343 | 1.157 | -.003 | .784 | .151 |
| guitar E | .657 | .451 | 1.203 | .016 | .032 | .546 | .173 (.170) | .705 | .472 | 1.185 | .016 | .632 | .175 |

Before, on the same set (old models, four-stem separator, same cloud pieces; the tables above):
onset F separated drums .939/.910/.908/.881, bass .861/.825/.799/.726, guitar .810/.751/.695/.608;
true drums .948/.914/.914/.880, bass .921/.863/.828/.748, guitar .888/.819/.774/.689. Expert lanes
separated .676/.498/.228, now .731/.500/.267. Beat F .863 -> .880, downbeat F .732 -> .737. HOPO
agreement: bass .899, guitar .843 (separated), equal to the natural rule.

| star power, final separated | count ratio | beats (official) | IoU | hit | gain (official) | activations ratio |
|---|---|---|---|---|---|---|
| guitar | 1.07 | 5.6 (5.6) | .095 | .28 | .259 (.278) | 1.03 |
| bass | 1.15 | 6.0 (6.3) | .098 | .30 | .247 (.257) | 1.14 |
| drums | 1.12 | 4.3 (4.3) | .063 | .21 | .196 (.194) | 1.06 |

Final has been looked at before (several times in the sections above), so it is no longer an untouched test.

End to end on a 3.6 minute dev song (sum of its stems, the real six-stem model, 2 CPU cores): 193 s,
of which separation 185 s; peak memory 2.5 GB; the written chart reads back identically.

## Hybrid style

The shipped app (from 2.13.0) uses only this style: `service.STYLE = "hybrid"`, with no style choice in the UI or
the API (a `style` in a request is ignored). `harmonix` and `neversoft` stay as internal code paths, because hybrid
is built from them and the eval scripts run them.

Hybrid is Harmonix charting with Neversoft sustains. `conventions.style_for(aspect,
style)` is the only place that says which official style "hybrid" follows: `notes` -> Harmonix (onset, chord and
drum thresholds, frets and chord shapes, reducer, HOPOs, star power, open notes off), `sustain` -> Neversoft
(`sustain_threshold`, `sustain_min`, `sustain_gap`, the Easy/Medium sustain limit). `generate.build_levels` builds
the Harmonix part and then replaces only the lengths, so ticks, frets and flags of guitar and drums are identical
to the Harmonix style (tested). Snapping to the grid does not depend on the style.

**Bass** also takes two things from Neversoft (`hybridbass.py`), never changing which ticks have a note:

* a bonus (`STEP_BONUS`) for moving one or two frets the way the pitch moves; the reducer picks Hard/Medium/Easy
  notes on the Harmonix frets and works out their frets from the livelier ones (`reduce_all(frets_from=)`);
* a few open notes (`HYBRID_BASS_OPEN`): whole runs of one repeated low note, at least half a beat from their
  neighbours, at most 6 / 5 / 1 / 0 % of Expert / Hard / Medium / Easy.

Lead guitar borrows no fret movement.

### Grammar rules for sustains and crowding

* No sustain overlaps or touches the next note, and nothing starts inside one. What is left free depends
  on whose sustains the style has (`grammar.release_gap`):
  * Harmonix: at least 1/8 beat (the official 5th percentile).
  * Neversoft and hybrid: `max(1, resolution // 64)` ticks (3 at 192). A sustain ending within 1/4 beat of
    the next note is held up to that gap; one ending earlier is left alone. `sustain_min` (.496 beat) is
    judged before the gap comes off, so notes an 8th apart keep their sustain (.48 beat).
  * A sustain under 1/8 beat becomes a plain note.
* At most `CROWD_LIMIT` notes within 2 beats (official Harmonix 99th percentile per instrument and difficulty).

The overlap rule and the crowding cap apply to Harmonix and Neversoft output too.

### Sustain endings in the official charts

Share of sustains by the gap from their end to the next note, in beats:

| official part | overlap | touch | < 1/32 | 1/32 - 1/8 | 1/8 - 1/4 | >= 1/4 | fill (length / spacing) |
|---|---|---|---|---|---|---|---|
| Neversoft guitar Expert | .067 | .046 | .661 | ~.003 | .042 | .182 | .985 |
| Neversoft bass Expert | | | .695 | | | .219 | .85 |
| Harmonix guitar Expert | | | .015 | | .118 | .838 | .77 |

Neversoft sustains run right up to the next note and end a hair before it. The first version of the hybrid
style left 1/8 beat everywhere, which lost that; the user asked for the Neversoft ending, with only
overlaps and touching ruled out.

### Measurements

Official training charts, bass, frets only (opens left out): change of fret between neighbours, Harmonix /
Neversoft: Expert .489 / .449, Hard .498 / .451, Medium .546 / .483, Easy .606 / .485. So Neversoft does not move
more on frets; what it has is opens (Expert 12.7 %, Hard 10.5 %, Medium 2.8 %, Easy 0).

`STEP_BONUS` sweep (separated dev, hybrid bass; dev official Neversoft change rate E/H/M/Easy .52/.50/.52/.52):

| bonus | change E / H / M / Easy | exact lane E | onset F E |
|---|---|---|---|
| 0 | .414 / .417 / .483 / .545 | .411 | .893 |
| 1.0 | .447 / .438 / .498 / .557 | .391 | .893 |
| 2.5 | .485 / .465 / .516 / .569 | .356 | .893 |
| 4.0 (chosen) | .505 / .483 / .530 / .582 | .338 | .893 |

`STEP_BONUS` 4.0 brings the Expert change rate from .485 to .505, closer to official Neversoft on dev (.516),
at the cost of exact lane agreement (.356 -> .338), which is accepted. The open-note caps are unchanged.

**Still provisional:** the open shares and the crowding cap have not had the full three-style comparison
(`eval_styles.py`: officials, dev separated and true, then final once).

## Lead guitar fret model v2 (shipped)

Problem: lead Expert exact-lane agreement with official charts is about .22-.27. v1 judges every note on its own
(summaries of the neighbourhood plus the previous fret).

**Design** (`chcompanion/autochart/fretv2.py`, shared by training and the app; `train_frets_v2.py`):

* Input per note (259): the 162 v1 features; the semitone spectrum of the separated guitar stem just after the
  onset (E2..E6, 49 bins) and its chroma (12); 36 scalars: pitch from v1's salience and from the cached spectrum,
  changes from the neighbouring notes, rank within the phrase / bar / last 16 notes, inter-onset intervals, beat
  and bar position, chord flags, spectrum similarity to the neighbours, and how much the bar repeats one of the
  16 bars before it (with the pitch change from the matching note). The spectra are rounded and halved to 50 fps
  as `corpus.py` caches them, so training and inference see the same numbers.
* Network: linear 96, two bidirectional GRU layers (96 each way), 128 mixing layer; ~344k parameters,
  ~1.4 MB ONNX, CPU. Phrases: cut at a rest of 2+ beats (after 32 notes) or at 128 notes.
* Output: v1's contract (notes, 7 previous frets, 6 frets + 4 chord shapes), from a "where on the neck" head
  plus a "change of fret" head (-4..4) indexed by the previous fret. Viterbi, fret weights and the motion prior
  are unchanged; guitar still borrows no Neversoft movement. Bass is untouched.
* Loss: fret cross-entropy given the true previous fret, + .3 position head alone, + .3 contour (down / same /
  up), + .4 chord shape. Official charts only; Harmonix and Neversoft told apart by the style input (the app
  asks for Harmonix). Early stopping on dev exact lane (official notes given, separated stems).
* Used when the models folder has the file; `CHC_AUTOCHART_FRETS_V2=0` forces v1.

**A/B** (`winkit/frets_v2_all.bat`): diagnostics of v1, train v2 into `models_ab_frets_v2`, compare on dev.
Adopt if Expert lead exact lane +.01 or contour +.02 with no accuracy measure (lane, chord shape, contour, hand
position, onset F) down more than .005; reject only for grammar violations or NPS / chord share / fret change /
big jumps up over 20 %.

**Limits**: the chord head gives only chord / not chord, so chord size is the network's own; training uses
official onsets and chords while the app's are predicted; the epoch is chosen on the dev songs the A/B also
uses (slightly optimistic; check a winner on final once); bars are taken as four beats.

`fret_diagnostics.py`: exact lane, chord shape, distance of wrong frets, contour, intervals, hand position per 2
bars, per section and difficulty, with misses split into chord / position / direction; "chart" mode gives the
official notes so only the fret model is measured.

## Lead guitar hand position (not yet trained on real data)

Dev diagnostics of v2 (official notes given): exact .304, root .368, hand error (mean |2-bar mean fret - official|)
.593; root agreement would gain .25 if every 2-bar position were right (`shift_gain`).

**Design** (`chcompanion/autochart/hand.py`, shared by training and the app; `train_hand.py`):

* One row of 41 inputs per 2-bar window that has notes: the window's pitches as ranks within the song and against
  the song's 5th-95th percentile (mean, median, extremes); spread and movement; spectral centroid rank; density
  and chord share; the ranks of the neighbouring 2 and 4 windows; where the window's level ranks among all windows;
  mean / spread / extremes of v2's own frets in the window; the song's range and level.
* Network: linear 64, two bidirectional GRU layers (48 each way) over the song's windows, two output heads
  (Harmonix, Neversoft; the hybrid app uses Harmonix), each a distribution over 0..4 in quarter frets.
  ~90k parameters, ~0.4 MB ONNX, CPU.
* Data: official charts, the fret caches and spectra v2 was trained from (true and separated stems). v2's frets
  are blurred with noise in training because v2 is better on songs it has seen. Target: mean official root fret
  of the window (open left out). Loss: cross-entropy to a narrow bell around it + absolute error of the expected
  value, weighted by the window's notes. Early stopping: dev hand error.
* Decoding: v2 decodes, the window means of its frets are taken, then each note's fret probabilities are weighted
  by a bell around `predicted position + keep * (note's fret - window mean)`, width `sqrt(width^2 + predicted
  spread^2)`, strength `strength`, blended from window to window by `smooth`, and the Viterbi decode runs again.
  With `keep` 1 the hand moves and the phrase keeps its shape. Notes, chord flags and sustains are never changed
  (a chord's root can move, as any note's).
* `hand_guitar.json` holds strength / width / keep / smooth, grid-searched on dev by the A/B with chord share,
  change rate, big jumps and distinct frets within 10 % of v2 alone; strength 0 if nothing allowed helps.
* Used only with fret v2; `CHC_AUTOCHART_HAND=0` turns it off.

**A/B** (`winkit/hand_all.bat`): train into `models_ab_hand`, tune, compare with `models_ab_frets_v2` on dev.
Adopt if full-generator Expert exact lane +.01, or root +.02, or hand error -.05, with no accuracy measure (lane,
root, contour, chord shape, hand error, onset F) worse by more than .005; reject only for grammar violations or
NPS / chord share / fret change / big jumps up over 20 %.

**Limits**: the epoch and the pull's setting are both chosen on the dev songs the A/B reports, so the gain is
optimistic (check a winner on final once); training and tuning use official onsets and chords; windows are fixed
2-bar blocks counted from tick 0 (four beats a bar).
