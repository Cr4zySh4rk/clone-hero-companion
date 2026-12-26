# Score the generator on the unseen test songs with the kit's Python, several jobs in parallel.
#   powershell -ExecutionPolicy Bypass -File eval_styles.ps1 [-Out D:\chc-winkit\eval_out] [-Jobs "dev --mode sep","final --mode sep"]
# Needs: the kit (D:\chc-winkit\.venv, tools\ffmpeg), data\external\{dev,final}, data\sep (separated test songs),
# data\official\manifest.json + charts (for "officials"), and this repo checked out at D:\chc-winkit\app2.
# Results: <Out>\<job>.json (+ .log/.err). eval_styles.py --help lists the options (--styles, --instruments, --step-bonus).
# Another conventions file: set $env:CHC_AUTOCHART_CONVENTIONS before running (for threshold sweeps).
param(
  [string]$Kit = "D:\chc-winkit",
  [string]$Repo = "D:\chc-winkit\app2",
  [string]$Out = "D:\chc-winkit\eval_out",
  [string[]]$Jobs = @("dev --mode sep", "final --mode sep")
)
Set-Location "$Repo\scripts\autochart"
$env:CHC_AC_DATA = "$Kit\data"; $env:CHC_AC_SEP = "$Kit\data\sep"
$env:CHC_AC_CACHE = "$Kit\work\cache_eval"
$env:CHC_FFMPEG = "$Kit\tools\ffmpeg\bin\ffmpeg.exe"; $env:PATH = "$Kit\tools\ffmpeg\bin;$env:PATH"
$env:PYTHONUTF8 = "1"; $env:PYTHONWARNINGS = "ignore"; $env:OMP_NUM_THREADS = "2"
Remove-Item Env:CHC_AC_OUT -ErrorAction SilentlyContinue      # score the models shipped in the repo
$py = "$Kit\.venv\Scripts\python.exe"
New-Item -ItemType Directory -Force $Out, $env:CHC_AC_CACHE | Out-Null
$procs = foreach ($j in $Jobs) {
  $name = ($j -replace '[^A-Za-z0-9]+', '_').Trim('_')
  Start-Process $py -ArgumentList "-u eval_styles.py $j --json $Out\$name.json" -NoNewWindow -PassThru `
    -RedirectStandardOutput "$Out\$name.log" -RedirectStandardError "$Out\$name.err"
}
$procs | Wait-Process
"exit codes: " + (($procs | ForEach-Object { $_.ExitCode }) -join ",") | Out-File "$Out\DONE.txt"
