rem Settings for all jobs. Edit with Notepad, then run the job again. Lines starting with rem are off;
rem the value shown is the default (from winkit\commands.json).

rem ---- fetch: disk budget for audio stems, and space that must stay free (GB)
rem set "STEM_BUDGET_GB=90"
rem set "KEEP_FREE_GB=8"

rem ---- separator fine-tune: stops at FT_STEPS or FT_HOURS, whichever comes first
rem set "FT_HOURS=5"
rem set "FT_STEPS=30000"
rem set "FT_BATCH=6"
rem set "FT_LR=5e-5"

rem ---- separation of the training songs: auto, finetuned, htdemucs or htdemucs_6s
rem set "SEP_MODEL=auto"
rem set "SEP_BATCH=8"
rem set "CACHE_JOBS=8"
rem set "KEEP_SEP=0"

rem ---- chart networks: training steps and width of each
rem set "BEAT_STEPS=24000"
rem set "BEAT_WIDTH=96"
rem set "DRUMS_STEPS=30000"
rem set "DRUMS_WIDTH=112"
rem set "BASS_STEPS=24000"
rem set "BASS_WIDTH=96"
rem set "GUITAR_STEPS=30000"
rem set "GUITAR_WIDTH=112"
rem set "BATCH=32"
rem set "WORKERS=6"
rem set "THREADS=4"
rem set "FRET_WIDTH=256"
rem set "FRET_EPOCHS=12"
