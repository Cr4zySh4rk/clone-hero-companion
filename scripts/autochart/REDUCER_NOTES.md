# Difficulty reducer: data findings and results

Reference charts: **official only** (song.ini charter contains Neversoft or Harmonix after removing
`<color>` tags). Community charts are excluded. The shipped model learns from 2,955 songs (2,120
Harmonix, 835 Neversoft: library training songs plus the official set), with 207 more kept aside
to set thresholds. The findings below were measured on the 148 library songs (122 H, 26 N).

## What the official charts do (library, all 148)

H = Harmonix, N = Neversoft. Density is notes relative to Expert.

| | density E / M / H | chord share E / M / H / X | frets used E / M | min gap (beats) E / M / H |
|---|---|---|---|---|
| guitar H | .30 / .47 / .72 | 2 / 37 / 40 / 36 % | G R Y / G R Y B | .5 / .33-.5 / .25 |
| guitar N | .45 / .59 / .80 | 2 / 14 / 26 / 26 % | G R Y / G R Y B | .5 / .25-.5 / .25 |
| bass H | .32 / .52 / .79 | 0 / 0 / 0.5 / 0.7 % | G R Y / G R Y B | .5-1 / .5 / .25 |
| bass N | .49 / .65 / .84 | 0 / 1 / 2 / 2 % | G R Y / + open 6 % | .5 / .25-.4 / .25 |
| drums H | .54 / .62 / .82 | 21 / 53 / 52 / 50 % (2+ gems) | all pads | .5 / .5 / .25 |
| drums N | .54 / .65 / .86 | 0 / 42 / 49 / 52 % | all pads | .25-.5 / .25-.5 / .25 |

* Lower difficulties are thinned Expert: 98.7-100 % of their notes sit on an Expert tick, and
  98-100 % on a tick of the next difficulty up.
* On the beat (share of notes): guitar H Expert .41, Hard .52, Medium .71, Easy .74; 16ths fall
  from 18 % (Expert) to 9 / 5 / 4 %. Bass and drums follow the same pattern.
* Single Expert fret -> output fret (guitar H). Hard keeps it 79-94 % of the time. Medium (no
  orange): orange -> blue 81 %, blue -> yellow 58 % / blue 28 %, yellow -> yellow 51 % / red 40 %.
  Easy (G R Y): orange -> yellow 82 %, blue -> yellow 47 % / red 39 %, yellow -> red 52 %.
  So the choice depends on the phrase, not the note alone.
* 3-note chords become 2 (Hard/Medium) or 1 (Easy). Harmonix Medium keeps about 70 % of Expert
  chords as chords; Neversoft Medium about 30 %.
* Drums: Easy usually keeps either the hand or the kick of a kick+hand hit (H: kick+yellow ->
  yellow 57 %, kick 41 %). Neversoft Easy almost never has two gems at once.
* Neversoft bass Expert uses open notes on 26 % of notes; Easy removes them.
* Sustains: about 10-12 % of notes (H, all levels); Neversoft Easy has more (about 20 %) than its
  Expert (11 %). The reducer only keeps/trims Expert sustains.

Official Neversoft drum charts are mostly **five-lane** (86 of 95 sampled drum tracks). Until
iteration 4 the reader dropped their fifth pad; it now converts them to the four-lane pro layout
the way Clone Hero does (orange -> green cymbal), and converts back when merging into such a file.

## Method (shipped)

1. Boosted trees give each Expert note a keep probability (inputs: metric position, gaps and
   neighbours, density, what else is on the grid, chord/lanes/sustain, tempo, difficulty, style).
   Probabilities are evened out over identical bars, then dynamic programming picks the best set
   with the minimum spacing seen in the charts.
2. Guitar/bass frets: a model scoring whole fret shapes plus a lowest-fret model, decoded over
   the whole part. Drums: one keep/move decision per pad and kick.
3. Medium is limited to Hard's ticks and Easy to Medium's.
4. Frets a difficulty may use are those with at least 2 % of notes in the charts: **Easy G R Y,
   Medium G R Y B, Hard all five** (Neversoft bass Medium/Hard also open notes). Expert is the
   input; the reducer does not create or change it.

`style` ("harmonix" default / "neversoft") is a model input with its own thresholds, spacing and
fret limits: one pooled model that can split on style. Neversoft-only models were re-checked with
835 Neversoft songs. Note models: calibration F1 within .002 of pooled (guitar .8707 / .8717 /
.8719 pooled / own / average; bass .9030 / .9050 / .9055; drums .9303 / .9307 / .9327). Fret
models: slightly worse than pooled (guitar .633 vs .624, bass .796 vs .793). Pooled only ships.

## Evaluation

* `library held-out`: 30 library songs (24 H, 5-6 N), split by title, seed 7. Never trained on,
  nor is any other version of them in the official set.
* `dev`: 40 official songs not in the library (20 H, 20 N), used while iterating.
* `final`: 40 other official songs, never used for any choice. Scored **once per shipped model**:
  once for the library-only model (iteration 3) and once for the all-charts model (iteration 4c).
  The first attempt at the second run was cut off by a server restart before it wrote anything,
  so no number from it existed or was seen; it was then run to completion.
* Externals are never trained on or used for thresholds.

Measures: a note matches only on the exact tick. lane = exact fret/pad set on matched notes;
size = chord size on matched notes; exact = right tick and frets, over human + false notes.
Numbers below are means over the 9 instrument x difficulty cells. These are end to end (the
model also chooses the notes).

### Iterations (note F1 / lane accuracy), per instrument

| iteration | change | guitar lib · dev | bass lib · dev | drums lib · dev |
|---|---|---|---|---|
| 0 | rules baseline (best spacing) | .793/.611 · .782/.592 | .846/.718 · .831/.672 | .879/.721 · .863/.783 |
| 1a | keep trees, thresholds | .848/.655 · .847/.653 | .897/.783 · .868/.745 | .926/.811 · .924/.842 |
| 1b | + spacing search | .848/.656 · .848/.652 | .898/.783 · .869/.745 | .926/.811 · .924/.842 |
| 1c | + second pass over neighbours, nesting, Viterbi frets | .845/.660 · .845/.658 | .896/.812 · .872/.753 | .921/.813 · .918/.842 |
| 2 | experiments only: bigger trees, bar averaging, Neversoft ensemble, fret-shape ranking, more drum context | - | - | - |
| 3 | one note pass + bar averaging, fret-shape ranking, drum pad context | .847/.666 · .852/.656 | .898/.833 · .869/.753 | .925/.809 · .925/.842 |
| 4a | library only (= 3), dev rescored with the five-lane fix | - · .851/.660 | - · .871/.756 | - · .925/.838 |
| 4b | all official charts, same model size | .861/.664 · .868/.670 | .913/.831 · .892/.768 | .934/.820 · .933/.858 |
| 4c (shipped) | bigger trees and more rows, fret limits from 2 % use | .864/.671 · .870/.679 | .912/.831 · .896/.772 | .939/.820 · .935/.862 |

(Held-out drum numbers from iteration 4 are not comparable with 1-3: the Neversoft drum charts
are now read correctly.)

20x more songs gave most of the gain (dev exact .600 -> .637). Going from 63 to 127 leaves added
under .005 F1, so the model is close to what these inputs can give. A fret experiment in iteration
2 that seemed to give +3-5 % on guitar Medium was discarded: it had been fed the human chart's
chord sizes.

### Final, all-charts model (40 unseen official songs)

| method | note F1 | lane acc | chord-size acc | exact |
|---|---|---|---|---|
| rules | .817 | .696 | .933 | .499 |
| learned | **.890** | **.778** | **.953** | **.632** |

The library-only model scored .876 / .768 / .946 / .609 on the same songs (with the five-lane
reading fault, so its Neversoft drum cells are not like for like).

| instrument | diff | style | songs | rules F1 / lane / size | learned P / R / F1 | lane | size | notes vs human |
|---|---|---|---|---|---|---|---|---|
| guitar | hard | harmonix | 20 | 0.855 / 0.892 / 0.972 | 0.889 / 0.876 / **0.882** | 0.897 | 0.973 | 0.99x |
| guitar | hard | neversoft | 20 | 0.866 / 0.654 / 0.964 | 0.919 / 0.863 / **0.890** | 0.679 | 0.957 | 0.94x |
| guitar | hard | all | 40 | 0.861 / 0.775 / 0.968 | 0.903 / 0.869 / **0.886** | 0.790 | 0.965 | 0.96x |
| guitar | medium | harmonix | 20 | 0.713 / 0.567 / 0.908 | 0.806 / 0.833 / **0.819** | 0.631 | 0.909 | 1.03x |
| guitar | medium | neversoft | 20 | 0.760 / 0.438 / 0.856 | 0.872 / 0.923 / **0.897** | 0.625 | 0.850 | 1.06x |
| guitar | medium | all | 40 | 0.738 / 0.497 / 0.880 | 0.842 / 0.882 / **0.862** | 0.628 | 0.875 | 1.05x |
| guitar | easy | harmonix | 20 | 0.598 / 0.513 / 1.000 | 0.749 / 0.751 / **0.750** | 0.623 | 1.000 | 1.00x |
| guitar | easy | neversoft | 20 | 0.737 / 0.551 / 0.964 | 0.777 / 0.879 / **0.825** | 0.666 | 0.964 | 1.13x |
| guitar | easy | all | 40 | 0.674 / 0.536 / 0.978 | 0.766 / 0.826 / **0.795** | 0.650 | 0.977 | 1.08x |
| bass | hard | harmonix | 20 | 0.903 / 0.922 / 0.994 | 0.914 / 0.928 / **0.921** | 0.922 | 0.994 | 1.02x |
| bass | hard | neversoft | 20 | 0.916 / 0.860 / 1.000 | 0.918 / 0.932 / **0.925** | 0.857 | 0.999 | 1.02x |
| bass | hard | all | 40 | 0.910 / 0.890 / 0.997 | 0.916 / 0.930 / **0.923** | 0.888 | 0.997 | 1.02x |
| bass | medium | harmonix | 20 | 0.839 / 0.656 / 0.990 | 0.874 / 0.889 / **0.881** | 0.801 | 0.998 | 1.02x |
| bass | medium | neversoft | 20 | 0.839 / 0.622 / 0.999 | 0.907 / 0.914 / **0.911** | 0.658 | 1.000 | 1.01x |
| bass | medium | all | 40 | 0.839 / 0.637 / 0.995 | 0.892 / 0.903 / **0.897** | 0.721 | 0.999 | 1.01x |
| bass | easy | harmonix | 20 | 0.676 / 0.586 / 1.000 | 0.816 / 0.825 / **0.820** | 0.739 | 1.000 | 1.01x |
| bass | easy | neversoft | 20 | 0.792 / 0.551 / 1.000 | 0.826 / 0.876 / **0.850** | 0.762 | 1.000 | 1.06x |
| bass | easy | all | 40 | 0.741 / 0.565 / 1.000 | 0.822 / 0.855 / **0.838** | 0.753 | 1.000 | 1.04x |
| drums | hard | harmonix | 20 | 0.899 / 0.836 / 0.879 | 0.957 / 0.966 / **0.961** | 0.845 | 0.927 | 1.01x |
| drums | hard | neversoft | 20 | 0.908 / 0.866 / 0.867 | 0.949 / 0.965 / **0.957** | 0.932 | 0.934 | 1.02x |
| drums | hard | all | 40 | 0.904 / 0.851 / 0.873 | 0.953 / 0.965 / **0.959** | 0.887 | 0.930 | 1.01x |
| drums | medium | harmonix | 20 | 0.881 / 0.778 / 0.852 | 0.963 / 0.922 / **0.942** | 0.877 | 0.941 | 0.96x |
| drums | medium | neversoft | 20 | 0.825 / 0.756 / 0.764 | 0.913 / 0.961 / **0.936** | 0.867 | 0.874 | 1.05x |
| drums | medium | all | 40 | 0.853 / 0.767 / 0.809 | 0.937 / 0.941 / **0.939** | 0.872 | 0.907 | 1.00x |
| drums | easy | harmonix | 20 | 0.787 / 0.585 / 0.758 | 0.913 / 0.888 / **0.901** | 0.716 | 0.843 | 0.97x |
| drums | easy | neversoft | 20 | 0.869 / 0.877 / 1.000 | 0.900 / 0.937 / **0.918** | 0.896 | 1.000 | 1.04x |
| drums | easy | all | 40 | 0.831 / 0.747 / 0.892 | 0.906 / 0.913 / **0.910** | 0.811 | 0.926 | 1.01x |

### Library held-out (shipped model)

| instrument | diff | style | songs | rules F1 / lane / size | learned P / R / F1 | lane | size | notes vs human |
|---|---|---|---|---|---|---|---|---|
| guitar | hard | harmonix | 24 | 0.894 / 0.830 / 0.954 | 0.928 / 0.894 / **0.911** | 0.835 | 0.958 | 0.96x |
| guitar | hard | neversoft | 5 | 0.872 / 0.779 / 0.972 | 0.907 / 0.925 / **0.916** | 0.796 | 0.974 | 1.02x |
| guitar | hard | all | 29 | 0.890 / 0.820 / 0.958 | 0.923 / 0.901 / **0.912** | 0.826 | 0.961 | 0.98x |
| guitar | medium | harmonix | 24 | 0.805 / 0.479 / 0.852 | 0.870 / 0.870 / **0.870** | 0.518 | 0.842 | 1.00x |
| guitar | medium | neversoft | 5 | 0.744 / 0.397 / 0.778 | 0.857 / 0.894 / **0.875** | 0.596 | 0.868 | 1.04x |
| guitar | medium | all | 29 | 0.791 / 0.462 / 0.836 | 0.867 / 0.876 / **0.871** | 0.537 | 0.848 | 1.01x |
| guitar | easy | harmonix | 24 | 0.678 / 0.542 / 0.999 | 0.850 / 0.770 / **0.808** | 0.630 | 0.996 | 0.91x |
| guitar | easy | neversoft | 5 | 0.759 / 0.577 / 0.981 | 0.779 / 0.854 / **0.815** | 0.695 | 0.973 | 1.10x |
| guitar | easy | all | 29 | 0.696 / 0.551 / 0.995 | 0.828 / 0.792 / **0.810** | 0.649 | 0.989 | 0.96x |
| bass | hard | harmonix | 24 | 0.933 / 0.961 / 0.995 | 0.937 / 0.937 / **0.937** | 0.962 | 0.997 | 1.00x |
| bass | hard | neversoft | 5 | 0.920 / 0.772 / 0.999 | 0.905 / 0.963 / **0.933** | 0.778 | 0.975 | 1.06x |
| bass | hard | all | 29 | 0.930 / 0.921 / 0.996 | 0.930 / 0.943 / **0.936** | 0.921 | 0.992 | 1.01x |
| bass | medium | harmonix | 24 | 0.855 / 0.668 / 0.991 | 0.936 / 0.898 / **0.917** | 0.835 | 0.997 | 0.96x |
| bass | medium | neversoft | 5 | 0.871 / 0.405 / 0.978 | 0.876 / 0.914 / **0.895** | 0.560 | 0.981 | 1.04x |
| bass | medium | all | 29 | 0.859 / 0.609 / 0.988 | 0.922 / 0.902 / **0.912** | 0.772 | 0.993 | 0.98x |
| bass | easy | harmonix | 24 | 0.711 / 0.687 / 1.000 | 0.924 / 0.828 / **0.874** | 0.812 | 1.000 | 0.90x |
| bass | easy | neversoft | 5 | 0.869 / 0.465 / 1.000 | 0.896 / 0.948 / **0.921** | 0.769 | 1.000 | 1.06x |
| bass | easy | all | 29 | 0.749 / 0.626 / 1.000 | 0.916 / 0.860 / **0.887** | 0.799 | 1.000 | 0.94x |
| drums | hard | harmonix | 24 | 0.928 / 0.812 / 0.849 | 0.955 / 0.974 / **0.965** | 0.880 | 0.922 | 1.02x |
| drums | hard | neversoft | 5 | 0.952 / 0.888 / 0.891 | 0.916 / 0.966 / **0.940** | 0.917 | 0.921 | 1.06x |
| drums | hard | all | 29 | 0.933 / 0.827 / 0.857 | 0.947 / 0.973 / **0.960** | 0.887 | 0.922 | 1.03x |
| drums | medium | harmonix | 24 | 0.851 / 0.730 / 0.782 | 0.968 / 0.954 / **0.961** | 0.835 | 0.877 | 0.99x |
| drums | medium | neversoft | 5 | 0.826 / 0.720 / 0.750 | 0.874 / 0.882 / **0.878** | 0.868 | 0.901 | 1.01x |
| drums | medium | all | 29 | 0.846 / 0.728 / 0.776 | 0.950 / 0.940 / **0.945** | 0.841 | 0.881 | 0.99x |
| drums | easy | harmonix | 24 | 0.855 / 0.528 / 0.714 | 0.922 / 0.919 / **0.921** | 0.696 | 0.833 | 1.00x |
| drums | easy | neversoft | 5 | 0.921 / 0.872 / 0.999 | 0.843 / 0.922 / **0.881** | 0.872 | 0.999 | 1.09x |
| drums | easy | all | 29 | 0.868 / 0.601 / 0.775 | 0.906 / 0.920 / **0.913** | 0.731 | 0.866 | 1.02x |

### External dev (shipped model)

| instrument | diff | style | songs | rules F1 / lane / size | learned P / R / F1 | lane | size | notes vs human |
|---|---|---|---|---|---|---|---|---|
| guitar | hard | harmonix | 20 | 0.840 / 0.805 / 0.989 | 0.883 / 0.896 / **0.889** | 0.831 | 0.987 | 1.01x |
| guitar | hard | neversoft | 20 | 0.856 / 0.671 / 0.934 | 0.901 / 0.885 / **0.893** | 0.718 | 0.936 | 0.98x |
| guitar | hard | all | 40 | 0.848 / 0.734 / 0.960 | 0.892 / 0.890 / **0.891** | 0.772 | 0.960 | 1.00x |
| guitar | medium | harmonix | 20 | 0.809 / 0.481 / 0.911 | 0.861 / 0.922 / **0.890** | 0.579 | 0.906 | 1.07x |
| guitar | medium | neversoft | 20 | 0.757 / 0.450 / 0.812 | 0.842 / 0.914 / **0.877** | 0.557 | 0.812 | 1.09x |
| guitar | medium | all | 40 | 0.781 / 0.465 / 0.859 | 0.850 / 0.918 / **0.883** | 0.567 | 0.854 | 1.08x |
| guitar | easy | harmonix | 20 | 0.656 / 0.584 / 1.000 | 0.780 / 0.827 / **0.803** | 0.693 | 1.000 | 1.06x |
| guitar | easy | neversoft | 20 | 0.763 / 0.572 / 0.971 | 0.837 / 0.875 / **0.855** | 0.699 | 0.969 | 1.04x |
| guitar | easy | all | 40 | 0.717 / 0.577 / 0.982 | 0.816 / 0.857 / **0.836** | 0.697 | 0.980 | 1.05x |
| bass | hard | harmonix | 20 | 0.874 / 0.908 / 0.996 | 0.881 / 0.915 / **0.897** | 0.908 | 0.995 | 1.04x |
| bass | hard | neversoft | 20 | 0.926 / 0.845 / 0.999 | 0.908 / 0.977 / **0.942** | 0.847 | 0.998 | 1.08x |
| bass | hard | all | 40 | 0.900 / 0.876 / 0.998 | 0.895 / 0.946 / **0.920** | 0.876 | 0.996 | 1.06x |
| bass | medium | harmonix | 20 | 0.873 / 0.648 / 0.985 | 0.906 / 0.915 / **0.910** | 0.733 | 1.000 | 1.01x |
| bass | medium | neversoft | 20 | 0.815 / 0.623 / 0.997 | 0.882 / 0.911 / **0.896** | 0.747 | 0.999 | 1.03x |
| bass | medium | all | 40 | 0.843 / 0.635 / 0.991 | 0.893 / 0.913 / **0.903** | 0.741 | 1.000 | 1.02x |
| bass | easy | harmonix | 20 | 0.693 / 0.605 / 1.000 | 0.909 / 0.867 / **0.887** | 0.686 | 1.000 | 0.95x |
| bass | easy | neversoft | 20 | 0.800 / 0.436 / 1.000 | 0.830 / 0.879 / **0.854** | 0.709 | 1.000 | 1.06x |
| bass | easy | all | 40 | 0.752 / 0.506 / 1.000 | 0.859 / 0.874 / **0.867** | 0.700 | 1.000 | 1.02x |
| drums | hard | harmonix | 20 | 0.927 / 0.789 / 0.823 | 0.943 / 0.961 / **0.952** | 0.867 | 0.914 | 1.02x |
| drums | hard | neversoft | 20 | 0.900 / 0.879 / 0.880 | 0.902 / 0.965 / **0.932** | 0.932 | 0.947 | 1.07x |
| drums | hard | all | 40 | 0.913 / 0.837 / 0.854 | 0.920 / 0.963 / **0.941** | 0.902 | 0.932 | 1.05x |
| drums | medium | harmonix | 20 | 0.853 / 0.709 / 0.748 | 0.955 / 0.977 / **0.966** | 0.869 | 0.913 | 1.02x |
| drums | medium | neversoft | 20 | 0.829 / 0.760 / 0.773 | 0.910 / 0.938 / **0.924** | 0.812 | 0.825 | 1.03x |
| drums | medium | all | 40 | 0.840 / 0.736 / 0.761 | 0.931 / 0.956 / **0.944** | 0.839 | 0.867 | 1.03x |
| drums | easy | harmonix | 20 | 0.823 / 0.567 / 0.710 | 0.915 / 0.918 / **0.917** | 0.738 | 0.843 | 1.00x |
| drums | easy | neversoft | 20 | 0.857 / 0.926 / 1.000 | 0.887 / 0.957 / **0.921** | 0.931 | 1.000 | 1.08x |
| drums | easy | all | 40 | 0.842 / 0.767 / 0.871 | 0.899 / 0.940 / **0.919** | 0.846 | 0.931 | 1.04x |

## Limits

* Guitar fret choice on Medium (.63) and Easy (.65) is the weak spot: the official charters
  transpose phrases in ways Expert alone does not determine. Note placement is much closer.
* These scores start from a human Expert chart. From an auto-charted Expert, errors add up.
* Neversoft Easy and Medium output tends to have a few percent more notes than the human chart.
* Star power is copied from Expert; hammer-on forcing is mostly left to the game's natural rule.

## Re-running

    python scripts/autochart/train_reducer.py SONGS --official OFF --external EXT   # train + score
    python scripts/autochart/train_reducer.py SONGS --external EXT --reuse          # score again
    python scripts/autochart/train_reducer.py SONGS --external EXT --final          # once, at the end

Training needs scikit-learn (not a runtime dependency), about 3 GB RAM, about 3 GB in `--work`
for the sampled rows (safe to delete afterwards) and about 70 minutes on two cores. The script
sets OMP_NUM_THREADS=1: with more threads on a busy machine it ran 15x slower.
