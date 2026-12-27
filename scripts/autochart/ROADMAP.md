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

Only official Harmonix and Neversoft charts are the reference and the only thing models are scored against. Test
sets (dev, final) are songs outside the training corpus. The shipped models were trained on official charts only.

Community charts (not yet trained on; see winkit/README.md, "Community charts") may add timing examples (beat and
onset networks, separator), rhythm-weave render statistics and, in an A/B with a style guard, fret examples. Chords,
sustains, the reducer, HOPOs, star power, density and conventions stay official-only.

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

## Next: the community A/B (on the PC)

fetch_community.bat, ab_community.bat, ab_frets.bat, then ab_final.bat if the timing verdict is positive;
rhythm_community.bat for the weave. Nothing is adopted automatically. Open: whether the sync check's thresholds
hold on real audio (its report shows how many official charts they reject), and how much of a 0.005 onset F gain is
run-to-run noise (batch order depends on thread timing).

## Next: extra official charts (on the PC)

winkit/official_extra_all.bat: official Harmonix/Neversoft uploads missing from our set (select, download,
fidelity check), then the ab_official_extra job (only the extra arm trains; base = models_ab_official). Open: how
many songs survive game identification and the checks (RhythmVerse downloads stay off without permission); the
fret/reducer/HOPO/star power/density part of the comparison is against the shipped files, not a same-run retrain;
one seed, so differences near 0.005 can be noise.

## Lead guitar fret model v2 (shipped)

Trained and compared on the PC (winkit/frets_v2_all.bat): exact lane +.009, contour +.012, hand error -.025 on
dev. It missed the adoption bar and the owner took it anyway (GENERATOR_NOTES.md, "Lead guitar fret model v2").

## Next: lead guitar hand position (on the PC)

Fret v2 is shipped; its largest remaining error is where the hand sits. winkit/hand_all.bat trains a 2-bar
hand position model on top of v2, tunes how hard it pulls and compares on dev (GENERATOR_NOTES.md, "Lead
guitar hand position"). Nothing is adopted automatically: to adopt, copy `hand_guitar.onnx` and `hand_guitar.json`
from `models_ab_hand` into the app's models.

## Ideas, roughly by expected gain

1. **Guitar lanes (.23–.27 exact).** The weakest number. v2 above; after it, predicted onsets in training and
   chord size from the audio.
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
