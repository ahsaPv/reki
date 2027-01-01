# Track radio — feature extraction and ranking

This is an opt-in Full extension. See [the phase-two API](RADIO-API.md)
for ranking and queue examples. See [the Russian player guide](RADIO-UI.md) for phase three.
There is no training, personal wave or automatic analysis. The library and old CLAP files stay intact.

## Setup (Windows PowerShell)

Run in the Reki repository. Python 3.12 is the intended target (the existing
Lite environment is 3.12); the old Python 3.9 environment is not supported by
current Reki's type annotations. Install only the optional Full dependencies:

```powershell
py -3.12 -m venv .venv\full
$py = ".\.venv\full\Scripts\python.exe"
& $py -m pip install -r requirements-radio.txt
ffmpeg -version
ffprobe -version
```

PyTorch CUDA wheel selection is hardware-dependent; do not assume that a recent
CUDA wheel supports GTX 1050 Ti. The CLAP adapter tests actual GPU inference,
falls back on auto, and reports a useful error on explicitly requested CUDA.
CPU is sufficient for all groups; ONNX sessions are CPU-only. Full dependencies
are separate from requirements-lite.txt. The pins are intended for Python 3.12,
but installation of the complete pinned environment has not been validated
here. Existing Full environments can use the same commands with their Python.

Model files and local receipts are stored in the configured data directory,
under radio_models. For other node directories set REKI_BASE_DIR before
running CLI/server; REKI_DATA_DIR and REKI_DB_PATH also work as elsewhere in Reki.
Use a *local disk* for data_dir. Source audio may be on UNC/SMB.

```powershell
# Optional: use your existing CLAP checkpoint, avoiding downloading 1.8 GB.
# Adjust the data path if REKI_BASE_DIR or REKI_DATA_DIR points elsewhere.
New-Item -ItemType Directory -Force .\data\radio_models
Copy-Item .\venv\Lib\site-packages\laion_clap\630k-audioset-best.pt .\data\radio_models\
& $py -m app.radio prepare --groups clap --download
# For ONNX, choose explicit download OR manually place .onnx and .json
# in radio_models, then omit --download to register and validate local files.
& $py -m app.radio prepare --groups style mood --download
& $py -m app.radio features --windows 5
```

For CLAP the architecture is HTSAT-tiny, RoBERTa, no fusion,
630k-audioset-best.pt (same default checkpoint as the legacy extract.py).
The LAION wrapper initializes BERT, RoBERTa and BART tokenizers and the
RoBERTa text branch even for audio-only inference. Preparation populates their
Hugging Face cache in radio_models/hf (or an explicitly configured HF_HOME).
Omit --download if those files are already cached locally. No model is
downloaded by analysis or HTTP.
CLAP official checkpoint: https://huggingface.co/lukewys/laion_clap
(project license: https://github.com/LAION-AI/CLAP). Check the checkpoint and
underlying model terms before deployment.

Official Essentia model directories:
- https://essentia.upf.edu/models/feature-extractors/discogs-effnet/
- https://essentia.upf.edu/models/feature-extractors/musicnn/
- https://essentia.upf.edu/models/classification-heads/deam/

The exact model filenames appear in app/radio/weights.py; each .onnx has its
same-named .json. The MTG documentation states CC BY-NC-SA 4.0 or a proprietary
license on request (https://essentia.upf.edu/models.html); verify terms before
commercial use. The models are not redistributed. The first preparation
records SHA-256 and file size/mtime in local receipts. ONNX is opened before
publishing, JSON parsed, and the worker verifies receipts and uses metadata
purpose plus actual tensor shapes to select outputs. Hashes are local content
identity, not vendor-signed authenticity claims.

## Small sample, status, continuation

```powershell
& $py -m app.radio start --groups clap acoustic style mood --windows 5 --device auto --mode sample --count 20 --seed 42
& $py -m app.radio status
& $py -m app.radio features --windows 5
# Optional: use known local numeric IDs, not paths
& $py -m app.radio start --groups clap --mode sample --count 3 --ids 0 1 2
# Cancel/continue a job with its ID:
& $py -m app.radio cancel JOB_ID
& $py -m app.radio resume JOB_ID
# A new job skips valid cached groups independently. Do not execute until ready:
# & $py -m app.radio start --groups clap acoustic style mood --mode missing
# & $py -m app.radio start --groups clap acoustic --mode retry_failed
```

rebuild explicitly recalculates selected groups without deleting the old good
records. resume requeues an interrupted, failed or cancelled job with its
successful group checkpoints. A stale heartbeat is recognised after 120 seconds.
The OS data-directory lock plus SQLite active-job uniqueness prevents concurrent
workers. Cancel is cooperative; a decode is killed and a current small inference
batch is allowed to finish. Models are loaded once in the child process.
No analysis is started on server startup.

## API

All endpoints are protected by existing WebAuth (HTTP Basic, existing origin
checks). The configured default_username is the owner, because the current
app_users schema has no administrator role. No changes were made to auth.
Only the job management POST routes below require the owner. Authenticated
listeners can use the ranking and queue routes in RADIO-API.md.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | /api/radio/features?windows=5 | Coverage, versions, readiness, revision |
| POST | /api/radio/jobs | Start job; 202, 409 if already active |
| GET | /api/radio/jobs/current | Latest job status, null if none |
| GET | /api/radio/jobs/{id} | Poll specific job |
| POST | /api/radio/jobs/{id}/cancel | Cooperative cancel; 202 |
| POST | /api/radio/jobs/{id}/resume | Resume cancelled/failed/interrupted job; 202 |
| GET | /api/radio/capabilities | Owner flag and NumPy availability |

```powershell
$cred = Get-Credential
$base = "http://127.0.0.1:8000/api/radio"
$body = @{groups=@("clap","acoustic","style","mood"); windows=5; device="auto"; mode="sample"; count=20; seed=42} | ConvertTo-Json
$j = Invoke-RestMethod "$base/jobs" -Method Post -Credential $cred -ContentType "application/json" -Body $body
Invoke-RestMethod "$base/jobs/$($j.id)" -Credential $cred
Invoke-RestMethod "$base/features?windows=5" -Credential $cred
# Invoke-RestMethod "$base/jobs/$($j.id)/cancel" -Method Post -Credential $cred
```

Use the same interpreter for uvicorn and CLI; the worker uses sys.executable.
Do not pass music paths, URLs or commands to the API. Numeric IDs only. Status
contains anonymised errors, per-group progress, cache counts and analysis
rate excluding fully cached tracks. Sample estimates are approximate and flagged
unreliable for small/incomplete samples. Remaining estimate uses last observed
coverage, not a live scan. The default sample selects distinct artists first. Optional sample-only
include_ids (up to 200, at most count, not combined with ids) forces present
catalogue IDs into the sample, then fills the remainder reproducibly. Unknown
include_ids are ignored; ids remains a strict subset.

## Storage and algorithms

Radio uses radio_features.sqlite3 (WAL) and radio-worker.lock under data.
The existing tracks table is read-only, with stable id and server-owned path;
manifest.csv supplies path/size/mtime_ns. The worker also obtains actual
size/mtime via a timed subprocess before analysis and verifies after decoding.
Stored features are keyed by track ID, actual source fingerprint and independent
group version (weights, preprocessing and window profile, dependency versions).
Metadata is JSON, arrays are little-endian float32 BLOB with shape.
Errors do not overwrite good features. Feature retrieval requires an exact
freshly verified fingerprint (load_feature); never fall back to a stale vector.
HTTP coverage is a last-observed snapshot, with no live SMB access. Catalogue
revision and index revision allow cache invalidation; unobserved out-of-band audio
changes must be verified before reading a vector in phase 2.

Normal tracks are decoded once to 48 kHz mono float32; cap full decode at 15
minutes, use seeks for longer files. A single decoder process with two FFmpeg
threads, no unbounded prefetch, keeps memory bounded. For BPM and attacks the
central continuous segment is used. Neural features preserve positions and
average valid windows; CLAP normalizes each and the mean; short inputs are
cycled only for CLAP. Other neural models require a complete patch and use
power mel at 16 kHz, Slaney 96 bins, 512/256 FFT/hop and log10(1+10000*mel).
Style is the 400-class head, mood is the 200-embedding -> 2-regression chain,
raw valence/arousal plus clipped normalized values (not probabilities).
Thresholds for silent/tempo/key detection are heuristic and need calibration.
The acoustic feature uses central RMS distribution, separate onsets, chroma and
Krumhansl-Schmuckler profile correlation.

## Verification

```powershell
& $py -m unittest discover -s tests -p test_radio.py -v
.\.venv\lite\Scripts\python.exe -m unittest discover -s tests -v
# Explicit real ONNX smoke, after preparation:
$env:REKI_RADIO_ONNX_SMOKE = "1"
& $py -m unittest discover -s tests -p test_radio.py -v
Remove-Item Env:REKI_RADIO_ONNX_SMOKE
```

No real ONNX or GPU inference or SMB benchmark was run here. On the intended
server compare sample throughput and playback responsiveness before full work;
sequential full decode vs individual seeks has not been benchmarked. Synthetic
FFmpeg, cancellation, read error and restart tests do not replace a real SMB
outage test. Do not use install.py --music for radio.

Optional decoder-only benchmark (1–10 explicit local IDs, alternating strategy
order; filesystem cache may influence results; no feature writes):

```powershell
& $py -m app.radio benchmark --ids 0 1 2 --windows 5
```
