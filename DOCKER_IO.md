# Docker Input / Output Reference

This document describes exactly what the Docker container ([Dockerfile](Dockerfile)) reads,
what it writes, and how config values map onto the underlying CrowdSurf (`github.com/ryanleh/secure-inference`)
`benches` binary. The container's entrypoint is [wrapper.py](wrapper.py); every claim below
was traced against [benches/benches.go](benches/benches.go), [benches/lhe_query.go](benches/lhe_query.go),
[benches/lhe_preprocessing.go](benches/lhe_preprocessing.go), [benches/lhe_throughput.go](benches/lhe_throughput.go),
[benches/consts.go](benches/consts.go), [batching/bucketing.go](batching/bucketing.go),
[crypto/constants.go](crypto/constants.go), and [lhe/simple_client.go](lhe/simple_client.go).

## How it runs

```
docker run --rm -v /path/to/shared_volume:/benchmark crowdsurf-bench:latest
```

- **Input** is read from `/benchmark/config.json` (inside the container).
- **Output** is written to `/benchmark/results.json` (inside the container).
- The wrapper never invokes the binary directly with your config — it derives CLI flags
  (`-q`, `-p`, `-rows`, `-cols`, `-bits`, `-mode`) and shells out to
  `/usr/local/bin/crowdsurf-benches` (env-overridable via `CROWDSURF_BIN`), built at image
  build time from the local source tree (`go build -o /usr/local/bin/crowdsurf-benches ./benches`,
  step 8 of the [Dockerfile](Dockerfile)).
- There is no network: client and server run in-process in a single Go binary. Communication
  sizes are computed analytically, not measured over sockets.
- Optional env vars read by `wrapper.py` (not part of `config.json`):
  - `CROWDSURF_MODE` = `hybrid` | `none` (default `hybrid`) — selects the RLWE-hint-compression
    variant vs. plain LWE. Anything else silently falls back to `hybrid`.
  - `CROWDSURF_TRIALS` = int (default `5`) — number of wrapper-level repetitions of the
    `server_answer` (headline) benchmark; `max(1, int(...))`.
  - `CROWDSURF_BIN` = path to binary (default `/usr/local/bin/crowdsurf-benches`).

### Build-time source patches (Dockerfile step 7) that affect every run

- `-march=native` is rewritten to `-march=x86-64-v3` (AVX2) in the cgo directives of
  `matrix/matrix.go`, `matrix/math.go`, `matrix/squish.go`, `crypto/rlwe/rlwe.go`,
  `matrix/gpu/gpu.go` — for reproducibility across build hosts, not something `config.json`
  controls.
- `benches/consts.go`'s `var ks = []uint64{1, 8, 32, ..., 2048}` (cross-client batch sizes
  swept by `benchmarkThroughput`) is rewritten by `sed` to `var ks = []uint64{1}`. This means
  the throughput bench **only ever measures a single query (k=1)** even though the compiled-in
  default sweeps up to k=2048; the Dockerfile build fails (`grep -q` guard) if this patch
  doesn't take. This is why `wrapper.py`'s regex parsing only needs to find one
  `Throughput(...)` line per invocation.
- GPU support is compiled out functionally: `matrix/gpu/cuda` is built with `CUDACXX` unset,
  producing a no-op shim (`ffi_noop.cpp`) where `gpu.UseGPU()` returns `false`. So
  `benchmarkPreprocessing`'s GPU branch in `lhe_preprocessing.go` is dead code in this image;
  the CPU path (`m.Mul(db.Data, A)` or `ctx.RingContext.ComputeHint`) always runs.

## Input: `config.json`

```json
{
  "database": {
    "num_records": 16384,
    "record_bytes": 256
  },
  "crypto": {
    "lattice_dimension": 1024
  },
  "benchmark": {
    "mode": "single",
    "batch_size": 1
  }
}
```

| Key | Required | Used? | Description |
|---|---|---|---|
| `database.num_records` | Yes | ✅ Yes | Number of DB entries. Fed into `approx_square_dims()` (a line-for-line Python port of `batching.ApproxSquareDims[Elem32]`, verified against [batching/bucketing.go:50-70](batching/bucketing.go)), which derives `rows`, `cols`, and the plaintext modulus `p`. Coerced to `int`; if `< 1` it is clamped to `1` inside `approx_square_dims`. Must parse as an int or the wrapper exits with an error. |
| `database.record_bytes` | Yes | ✅ Yes | Converted to bits (`bits = record_bytes * 8`) and passed as `-bits=<bits>` to the binary, also used in `approx_square_dims()` to compute `elem_width`. Must be `>= 1`; `record_bytes` that yields `bits < 1` triggers `error_exit`. |
| `crypto.lattice_dimension` | No | ❌ **Ignored — not forwarded** | Whatever value you set is read into `lattice_dimension` and only echoed back in `results.json`'s `unmapped_parameters.lattice_dimension`. The real LWE secret dimension is compiled-in as `crypto.secretDims[32] = 2048` (see [crypto/constants.go:6-9](crypto/constants.go)); there is no `-n` flag on the binary (`benches/benches.go` flag set has no such flag) so this cannot be changed via config. No warning is printed to stdout, only a note in the JSON. |
| `benchmark.mode` | No | ❌ Read but not forwarded | Read into `req_mode` and used only to decide whether to add a `batch_size` note to `unmapped_parameters` (`if req_mode == "batch" ...`). It never becomes a CLI flag; the binary is always invoked without `-bench=pbc`/`-bench=dpir`/batching paths — only `-bench=preprocessing`, `-bench=query`, and `-bench=throughput` are ever run, i.e. the "single-record LHE" path (`lhe.SimpleClient`/`lhe.SimpleServer`) regardless of what `mode` says. |
| `benchmark.batch_size` | No | ❌ Ignored — always single-record | Read but never passed to `-batch` (the binary's real batch flag, default `1`, defined in `benches/benches.go:89`). If `batch_size > 1` a note is appended to `unmapped_parameters.batch_size` explaining that CrowdSurf's batch codes (`dpir`) need extra cutoff/bit parameters the generic config schema doesn't supply, so the run stays single-record. This is distinct from the throughput sweep's own `k` (cross-client fan-out), which is separately hardcoded to `{1}` at build time (see above) — two different notions of "batch" both end up fixed at 1. |

**No network parameters exist.** Client and server objects (`lhe.SimpleClient`, `lhe.SimpleServer`)
are constructed and driven in the same process; there are no ports, hosts, or transport settings
anywhere in `config.json` or the binary's flags.

### What actually reaches the compiled binary

Only fields derived from `num_records`/`record_bytes` (plus the env-controlled mode) become CLI
arguments:

```
-q=32                  # hardcoded LOG_Q in wrapper.py; only 32 or 64 are valid per benches.go,
                        # but the wrapper never passes 64 — always 32
-p=<p_mod>              # auto-selected by approx_square_dims from crypto/constants.go's
                        # PMod32 table, NOT taken from config
-rows=<bench_rows>      # rows_enc / elem_width
-cols=<bench_cols>      # cols from approx_square_dims
-bits=<bits>            # record_bytes * 8
-mode=<hybrid|none>     # from CROWDSURF_MODE env var, default "hybrid"; NOT from config.json
```

`-batch`, `-cutoff`, `-hash`, `-packing`, `-memprofile` (all real flags on the binary, see
`benches/benches.go:80-91`) are never set by the wrapper and keep the binary's own compiled-in
defaults (`batch=1`, `cutoff=0`, `hash=cuckoo`, `packing=balanced`).

## Output: `results.json`

```json
{
  "scheme": "CrowdSurf",
  "variant": "hybrid",
  "parameters_echo": { ... your raw input config.json ... },
  "phases": { ... },
  "communication": { ... },
  "unmapped_parameters": { ... },
  "notes": [ ... ]
}
```

On any failure (bad config, binary crash, unparseable output, zero usable throughput samples)
the wrapper instead writes a `{"scheme": ..., "status": "error", "error": "...", ...}` payload
and exits non-zero — `results.json` in that case has none of the fields below.

### `phases` — per-phase measured values

| Field | Measured? | Notes |
|---|---|---|
| `setup.mean_ms` | ✅ Yes (or `null` on parse failure) | Runs `-bench=preprocessing -test.benchtime=1x`, which calls `lhe.NewDB` + either `ctx.RingContext.ComputeHint` (hybrid mode) or `m.Mul(db.Data, A)` (none mode) — see [benches/lhe_preprocessing.go](benches/lhe_preprocessing.go). This **is** real server hint-generation, not a fake/stub — unlike some sibling schemes' `FakeSetup()`, CrowdSurf's benches binary always does the real preprocessing math. Only 1 internal iteration (`benchtime=1x`); parsed from `Avg. Latency(...): X s` via regex — `null` if the regex fails to match (e.g. unexpected stdout format) or the process exits non-zero without crashing (signal). |
| `client_offline_download.mean_ms` | ❌ **No — always `null`** | Not a compute phase at all: this is a one-time hint download with no client-side computation to time in this code path. Only its size (`offline_download_bytes`) is reported. |
| `query_generation.mean_ms` | ✅ Yes (or `null` on parse failure) | Runs `-bench=query -test.benchtime=5x`, timing `client.Query(input)` in [benches/lhe_query.go](benches/lhe_query.go), i.e. `lhe.SimpleClient.Query`. Averaged over 5 internal Go-benchmark iterations (`b.N` target from `benchtime=5x`); microseconds converted to ms. |
| `server_answer.mean_ms` | ✅ Yes — **the headline metric** | Runs `-bench=throughput -test.benchtime=1x` **`CROWDSURF_TRIALS` times** (default 5), each invocation a fresh process. Because the `ks` sweep is patched to `{1}` at build time, each run measures exactly `server.Answer(queries)` for a single query (`k=1`) in [benches/lhe_throughput.go](benches/lhe_throughput.go). The wrapper does **not** read the binary's self-reported `Throughput(...) GB/s` as the latency directly — it re-derives per-trial latency as `DB_GB / throughput_GBps * 1000` (ms), where `DB_GB` comes from a separately printed `DB with size: X.XXGB` line. Both are 2-decimal-place prints, so **precision is lost for small DBs** (databases under ~0.1 GB round to `0.00GB`/`0.05GB` etc., producing visibly quantized derived latencies) — the wrapper explicitly warns about this in `notes`. Trials with `db_gb <= 0` or `tput <= 0` (i.e., failed/garbage parses) are dropped and logged in `parse_warnings`; if **all** trials are unusable the wrapper hard-fails via `error_exit` rather than emitting a null. `std_dev_ms` is `null` if fewer than 2 usable trials remain. |
| `client_extract.mean_ms` | ❌ **No — always `null`** | Neither `benchmarkQuery` nor `benchmarkThroughput` ever call `SimpleClient.Recover()` (the decode/correctness step, defined in [lhe/simple_client.go:158](lhe/simple_client.go)) — confirmed by grepping the `benches/*.go` sources: `Recover` only appears in `lhe/lhe_test.go`'s `BenchmarkSimpleRecover32/64`, which the `benches` CLI binary does not expose via any `-bench=` value. This isolates server/query timings from the client decode overhead. |

### `communication` — sizes

| Field | Real? | Notes |
|---|---|---|
| `offline_download_bytes` | ✅ Yes, computed (not binary-reported) | `rows_enc * LWE_N * ELEM_BYTES` where `LWE_N=2048` (`crypto.secretDims[32]`) and `ELEM_BYTES=4` (`32/8`). Verified equivalent to the real `SimpleClient.StateSize()` formula `hint.Size() * bitlen/8` in [lhe/simple_client.go:224-229](lhe/simple_client.go) — the wrapper computes this analytically from dimensions rather than parsing it out of stdout, since the binary never prints it. |
| `query_upload_bytes` | ❌ **Always `null`** | No code path computes or parses this; the `-bench=query`/`-bench=throughput` binary invocations never print a query-size figure, and the wrapper does not derive one analytically for this field (unlike `offline_download_bytes`). |
| `response_bytes` | ❌ **Always `null`** | Same as above — not printed by the binary and not derived by the wrapper. |

### `unmapped_parameters` and `notes`

- `unmapped_parameters.lattice_dimension` always appears, documenting that the config value is
  dead.
- `unmapped_parameters.batch_size` appears only if `benchmark.mode == "batch"` or
  `batch_size > 1`, explaining why batching wasn't run.
- `notes` is a fixed list of caveats: single-record scope, dimension-derivation summary,
  which config keys were dropped, the small-DB throughput-rounding caveat, how
  `offline_download_bytes` was computed, and a warning that Apple-Silicon/Rosetta timings are
  for pipeline validation only (publication numbers need native x86-64 — see the Dockerfile's
  `SIGILL`/`SIGSEGV` handling in `wrapper.py`'s `signal_note()` for the AVX-512/HEXL caveat).

### To get the values that are `null` here

`client_offline_download.mean_ms` and `client_extract.mean_ms` are architecturally unavailable
through this wrapper: the `benches` CLI has no flag that benchmarks `Recover()` or a "download"
step. To measure them you would need to add a new `-bench=` case to `benches/benches.go` (or run
`go test -bench BenchmarkSimpleRecover -v ./lhe`, which exists in `lhe/lhe_test.go` but is a Go
test target, not something this Docker image's binary or wrapper invokes). `query_upload_bytes`
and `response_bytes` would need to be either parsed from new debug output added to the binary or
computed analytically the way `offline_download_bytes` already is (e.g. from `SimpleSecret`/query
matrix dimensions), which the wrapper currently does not do.

## Summary: fixed vs. configurable

| Configurable via `config.json` | Fixed / not configurable |
|---|---|
| `database.num_records` | `crypto.lattice_dimension` (always 2048 via `secretDims[32]`, config value ignored) |
| `database.record_bytes` | `-q` / log q (always 32, wrapper never passes 64) |
| | Plaintext modulus `p` (auto-selected from `PMod32` table by dimensions, not user-settable) |
| Mode, via `CROWDSURF_MODE` env var (`hybrid`/`none`), **not** via `config.json` | `benchmark.mode` in config.json (read, never forwarded) |
| Trial count, via `CROWDSURF_TRIALS` env var | `benchmark.batch_size` (config value ignored; real `-batch` flag stays at its default of 1) |
| Binary path, via `CROWDSURF_BIN` env var | Throughput cross-client sweep `ks` (build-time patched to `{1}`, was `{1,8,...,2048}`) |
| | `-hash`, `-packing`, `-cutoff`, `-memprofile` (binary defaults, never touched by the wrapper) |
| | GPU acceleration (compiled out — no-op shim, CPU path always used) |
| | `-march` target (AVX2 `x86-64-v3`, build-time `sed` patch) |
| | Any network/transport setting (none exist — client and server run in one process) |
