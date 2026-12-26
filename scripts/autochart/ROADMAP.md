# Auto-chart: where it stands and what to improve next

Shipped in 2.13.0. Details live in GENERATOR_NOTES.md (generator and styles), REDUCER_NOTES.md (Hard/Medium/Easy),
SEPARATION_NOTES.md (stem separation) and winkit/README.md (training on the Windows PC).

## How it is built

Separation (fine-tuned 6-stem HTDemucs, ONNX, `autochart-models-2` pre-release) → beat network + Viterbi tempo map →
drum / bass / guitar onset networks → fret networks + Viterbi → conventions (per style) → learned reducer →
star power (chopt) → HOPOs → density shaping → Easy/Medium sustain limits → grammar cleaner.
The app only ships the "hybrid" style: Harmonix notes, chords, placement, reducer, star power and HOPOs; Neversoft
sustains (held right up to just before the next note); bass with a little more fret movement (hybridbass.STEP_BONUS
4.0) and a few easy opens (at most 6/5/1/0 % Expert/Hard/Medium/Easy). Rhythm guitar is a copy of lead.

Only official Harmonix and Neversoft charts are the reference; community charts are never used for training or
scoring. Test sets (dev, final) are songs outside the training corpus.

## Results at release (separated stems, Expert)

| | dev | final |
|---|---|---|
| Drums onset F | .944 | .952 |
| Bass onset F / exact lane | .893 / .338 | .900 / .348 |
| Guitar onset F / exact lane | .817 / .231 | .849 / .274 |
| Guitar F Hard / Medium / Easy | .751 / .707 / .605 | .773 / .698 / .607 |
| Guitar sustained notes (official ~.14–.15) | .165 | .159 |
| Bass fret change rate (official .49–.50) | .505 | .538 |
| Grammar violations after cleaning | 0 | 0 |

Separator (dev songs, SDR dB): guitar 4.78 (Meta 6-stem 4.04), mean 7.21 (6.76).

## Ideas, roughly by expected gain

1. **Guitar lanes (.23–.27 exact).** The weakest number. Bigger fret network, pitch features from the 6-stem
   guitar stem, and a chord-shape prior learned per song section.
2. **Rhythm guitar as its own part.** train_rhythm.py exists; the first model failed the acceptance bar, so rhythm
   is a copy of lead. Retry with the 6-stem separator and more official rhythm charts.
3. **Longer separator fine-tune.** 30k steps took 2.7 h at batch 2 on the RTX 4080; the curve had not flattened.
4. **Star power:** 7–15 % too many phrases on the final set (SP gain matches within ~.02).
5. **Easy guitar F (.61):** the reducer is the limit there; try per-section density targets.
6. **Bass:** exact lanes fell .42 → .34 for the livelier movement; a movement prior that follows the pitch contour
   more closely could win some back without losing the feel.

## Running it on the PC (only local compute)

- Kit: `D:\chc-winkit` (setup.bat builds the venv; fetch.bat gets the official charts and test songs).
- Training jobs: finetune_demucs, separate, train_generator, train_reducer, evaluate, evaluate_final, export_demucs,
  pack (see winkit/README.md). Change the corpus and `work\steps.json` retrains everything that depends on it.
- Scoring the three styles: check this repo out at `D:\chc-winkit\app2`, then `winkit\eval_styles.ps1`.
  Official-chart statistics: `eval_styles.py officials`, `bass_motion.py`, `sustain_gaps.py`.
- If onnxruntime crashes with numpy 2.x, run `fix_onnxruntime.bat`.
- Rebuilding the test songs in another place: `fetch_test_songs.py` (CHC_AC_DATA points at the data folder).
- Charts and audio are never committed (size and copyright); the manifests in winkit/data say which songs to fetch.
