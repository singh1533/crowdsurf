#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CrowdSurf PIR benchmark wrapper (platform integration).

    reads  /benchmark/config.json   (uniform platform input)
    writes /benchmark/results.json  (canonical platform output)

Drives the compiled CrowdSurf `benches` binary (built from the LOCAL source at
image-build time) and maps its stdout onto the platform's canonical phase /
communication schema. The binary has no JSON-output flag, so we parse stdout.

Phase mapping (single-record LHE query, the core CrowdSurf PIR):
    setup                    <- `-bench=preprocessing`  (server hint generation)
    query_generation         <- `-bench=query`          (client.Query)
    server_answer  HEADLINE  <- `-bench=throughput` k=1 (server.Answer)
    client_offline_download  <- not timed by binary (hint download); size derived
    client_extract           <- not timed by binary (no Recover latency bench)

Parameter mapping (config.json -> CrowdSurf CLI):
    database.num_records  + database.record_bytes  -> -rows/-cols/-p via a port
                                                       of batching.ApproxSquareDims
    crypto.lattice_dimension -> UNMAPPED (n is compiled-in = 2048 for log q=32)
    benchmark.mode / batch_size -> read but NOT forwarded (single-record run)

Env overrides:
    CROWDSURF_MODE   = hybrid | none   (default hybrid; the paper's scheme)
    CROWDSURF_TRIALS = int             (server_answer samples, default 5)
    CROWDSURF_BIN    = path to binary  (default /app/benches)
"""

import json
import math
import os
import re
import signal
import statistics
import subprocess
import sys
import traceback

CONFIG_PATH = "/benchmark/config.json"
RESULTS_PATH = "/benchmark/results.json"
BENCH_BIN = os.environ.get("CROWDSURF_BIN", "/usr/local/bin/crowdsurf-benches")

SCHEME_NAME = "CrowdSurf"
LOG_Q = 32               # compiled-in ciphertext modulus size; selects n = 2048
LWE_N = 2048             # crypto/constants.go: secretDims[32]
ELEM_BYTES = LOG_Q // 8  # 4 bytes per Z_q element

# Plaintext-modulus tables from crypto/constants.go for log q = 32.
# batching.getOptions[Elem32]() (no GPU) returns (PModOptions32, PMod32).
PMOD_OPTIONS_32 = [1 << 15, 1 << 16, 1 << 17, 1 << 18, 1 << 19, 1 << 20]
PMOD_32 = {
    1 << 15: 997, 1 << 16: 838, 1 << 17: 705,
    1 << 18: 593, 1 << 19: 498, 1 << 20: 419,
}

NUM_ANSWER_TRIALS = max(1, int(os.environ.get("CROWDSURF_TRIALS", "5")))
CROWDSURF_MODE = os.environ.get("CROWDSURF_MODE", "hybrid").strip().lower()
if CROWDSURF_MODE not in ("hybrid", "none"):
    CROWDSURF_MODE = "hybrid"

# ---- stdout parsers (benches print formats) --------------------------------
# preprocessing: "Avg. Latency(RxC, p, mode): 1.23s"
RE_SEC = re.compile(r"Avg\. Latency\([^)]*\):\s*([0-9]+(?:\.[0-9]+)?)s")
# query: "Avg. Latency(RxC, p, mode): 1.23µs"
RE_MICRO = re.compile(r"Avg\. Latency\([^)]*\):\s*([0-9]+(?:\.[0-9]+)?)\s*(?:µs|us)")
# throughput: "Throughput(...): 3.21 GB/s"
RE_TPUT = re.compile(r"Throughput\([^)]*\):\s*([0-9]+(?:\.[0-9]+)?)\s*GB/s")


def approx_square_dims(entries, bits):
    """Port of batching.ApproxSquareDims[Elem32] (log q = 32, no GPU).

    Returns (rows_enc, cols, p_mod, elem_width) for the *encoded* Z_p matrix,
    where rows_enc*cols ~= entries*elem_width and rows_enc % elem_width == 0.
    """
    if entries < 1:
        entries = 1
    for cutoff in PMOD_OPTIONS_32:
        p = PMOD_32[cutoff]
        elem_width = max(1, math.ceil(bits / math.log2(p)))
        size = entries * elem_width
        rows = math.isqrt(size)          # floor(sqrt(size))
        if rows < 1:
            rows = 1
        while rows % elem_width != 0:
            rows += 1
        cols = math.ceil(size / rows)
        if cols <= cutoff:
            return rows, cols, p, elem_width
    raise ValueError(
        "num_records/record_bytes exceed CrowdSurf's supported LWE parameter "
        "range: the query column dimension would exceed 2^20 for every valid "
        "plaintext modulus. Reduce num_records or record_bytes."
    )


def run_and_tee(cmd):
    """Run cmd, streaming stdout+stderr live while also capturing it.

    Deliberately does NOT use capture_output=True so progress streams for the
    operator; we tee into a buffer to parse the structured numbers afterwards.
    Returns (returncode, captured_text).
    """
    print("\n$ " + " ".join(cmd), flush=True)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    chunks = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        chunks.append(line)
    proc.wait()
    return proc.returncode, "".join(chunks)


def signal_note(rc):
    """Human-readable note for a negative (signal) return code."""
    if rc is None or rc >= 0:
        return None
    sig = -rc
    try:
        name = signal.Signals(sig).name
    except ValueError:
        name = str(sig)
    note = "benches was terminated by signal %d (%s)." % (sig, name)
    if sig in (int(signal.SIGILL), int(signal.SIGSEGV)):
        note += (
            " A SIGILL/SIGSEGV under Rosetta 2 usually means an illegal "
            "instruction: Rosetta emulates only up to AVX2, not AVX-512. "
            "CrowdSurf's own Go/C kernels target x86-64-v3 (AVX2) and do NOT "
            "need AVX-512, so this most likely comes from an AVX-512 path in "
            "Intel HEXL (only if the image was built with SEAL_USE_HEXL=ON). "
            "Run on native x86-64 (Intel Ice Lake or newer) for AVX-512, or "
            "rebuild with SEAL_USE_HEXL=OFF."
        )
    return note


def error_exit(config, message, extra=None):
    """Write an error results.json and exit non-zero."""
    payload = {
        "scheme": SCHEME_NAME,
        "status": "error",
        "error": message,
        "parameters_echo": config,
    }
    if extra:
        payload.update(extra)
    try:
        with open(RESULTS_PATH, "w") as fh:
            json.dump(payload, fh, indent=2)
    except Exception as exc:  # pragma: no cover
        print("Failed to write results.json: %s" % exc, file=sys.stderr)
    print("\nERROR: %s" % message, file=sys.stderr)
    sys.exit(1)


def main():
    # ---- read config -------------------------------------------------------
    try:
        with open(CONFIG_PATH) as fh:
            config = json.load(fh)
    except Exception as exc:
        error_exit({}, "could not read %s: %s" % (CONFIG_PATH, exc))

    try:
        db = config["database"]
        num_records = int(db["num_records"])
        record_bytes = int(db["record_bytes"])
    except Exception as exc:
        error_exit(config, "invalid config.database: %s" % exc)

    crypto = config.get("crypto", {}) or {}
    lattice_dimension = crypto.get("lattice_dimension", None)

    bench = config.get("benchmark", {}) or {}
    req_mode = str(bench.get("mode", "single")).lower()
    batch_size = bench.get("batch_size", 1)

    bits = record_bytes * 8
    if bits < 1:
        error_exit(config, "record_bytes must be >= 1 (got %d)" % record_bytes)

    # ---- derive scheme dimensions -----------------------------------------
    try:
        rows_enc, cols, p_mod, elem_width = approx_square_dims(num_records, bits)
    except ValueError as exc:
        error_exit(config, str(exc))

    bench_rows = rows_enc // elem_width           # raw record-rows for `-rows`
    bench_cols = cols                             # sample dimension M for `-cols`
    mode_flag = CROWDSURF_MODE                    # "hybrid" | "none"
    variant = "hybrid" if mode_flag == "hybrid" else "plain-lwe"

    # Mirrors lhe_throughput.go's own dbSizeGB computation exactly (matrix of
    # bench_rows*numLimbs x bench_cols elements mod p_mod). Computed analytically
    # instead of re-parsing the binary's "DB with size: 0.00GB" print, which is
    # rounded to 2 decimals and reads as zero for any DB under ~10MB.
    num_limbs = math.ceil(bits / 32.0)
    analytic_db_gb = (
        math.log2(p_mod) * bench_rows * num_limbs * bench_cols / 8.0 / (1024.0 ** 3)
    )

    # L (encoded DB height) == rows_enc; hint downloaded once is an L x n matrix.
    offline_download_bytes = int(rows_enc) * LWE_N * ELEM_BYTES

    def base_cmd():
        return [
            BENCH_BIN,
            "-q=%d" % LOG_Q,
            "-p=%d" % p_mod,
            "-rows=%d" % bench_rows,
            "-cols=%d" % bench_cols,
            "-bits=%d" % bits,
            "-mode=%s" % mode_flag,
        ]

    print("=" * 70)
    print("CrowdSurf benchmark  (variant=%s, log q=%d, n=%d)" % (variant, LOG_Q, LWE_N))
    print("  num_records=%d  record_bytes=%d (bits=%d)" % (num_records, record_bytes, bits))
    print("  -> rows=%d  cols=%d  p=%d  elem_width=%d  (encoded L=%d)"
          % (bench_rows, bench_cols, p_mod, elem_width, rows_enc))
    print("=" * 70)

    notes = [
        "Core single-record CrowdSurf LHE query (derived from Tiptoe/underhood; "
        "SimplePIR-style). variant=%s." % variant,
        "Dimensions derived from (num_records, record_bytes) via a port of "
        "batching.ApproxSquareDims: rows=%d, cols=%d, plaintext modulus p=%d "
        "(p is auto-selected, not taken from config)." % (bench_rows, bench_cols, p_mod),
        "benchmark.mode=%r and batch_size=%r were read but NOT forwarded: this "
        "run is single-record (supports_batch=false)." % (req_mode, batch_size),
        "server_answer latency is derived as DB_GB / throughput_GBps from the "
        "throughput bench (k=1). DB_GB is computed analytically (mirroring the "
        "binary's own dbSizeGB formula) rather than parsed from its 2-decimal "
        "print, so small DBs no longer read as zero.",
        "communication.offline_download_bytes is the one-time hint download, "
        "computed as L*n*ceil(logq/8) = %d*%d*%d (== client.StateSize()); it is "
        "not parsed from the binary." % (rows_enc, LWE_N, ELEM_BYTES),
        "Timings collected on Apple Silicon via Rosetta are for pipeline "
        "validation only; collect publication numbers on native x86-64.",
    ]

    # ---- unmapped parameters ----------------------------------------------
    unmapped = {
        "lattice_dimension": {
            "value": lattice_dimension,
            "note": "LWE secret dimension is compiled-in (crypto/constants.go "
                    "secretDims[%d]=%d); it is not a runtime flag, so it is not "
                    "forwarded to the binary." % (LOG_Q, LWE_N),
        }
    }
    if req_mode == "batch" or (isinstance(batch_size, int) and batch_size > 1):
        unmapped["batch_size"] = {
            "value": batch_size,
            "note": "CrowdSurf's single-record LHE path is benchmarked. Its batch "
                    "codes (dPIR) require per-batch cutoff/bit parameters that the "
                    "generic config does not provide, so batch_size is not "
                    "forwarded (run is single-record).",
        }

    # ---- phase: setup (server preprocessing / hint generation) -------------
    setup_ms = None
    setup_note = ("Server preprocessing: hint generation "
                  "(%s). Measured once (benchtime=1x)."
                  % ("RLWE ComputeHint" if mode_flag == "hybrid" else "DB x A"))
    rc, out = run_and_tee(base_cmd() + ["-bench=preprocessing", "-test.benchtime=1x"])
    if rc == 0:
        m = RE_SEC.search(out)
        if m:
            setup_ms = float(m.group(1)) * 1000.0
        else:
            setup_note += " (could not parse timing from stdout)"
    else:
        sn = signal_note(rc)
        # A signal here will recur for the headline bench too -> fail hard.
        if sn:
            error_exit(config, "setup bench crashed. " + sn,
                       {"variant": variant, "phase": "setup"})
        setup_note += " (preprocessing exited with code %d)" % rc

    # ---- phase: query_generation (client.Query) ----------------------------
    query_ms = None
    query_note = "Client query generation (client.Query), mean over internal iters."
    rc, out = run_and_tee(base_cmd() + ["-bench=query", "-test.benchtime=5x"])
    if rc == 0:
        m = RE_MICRO.search(out)
        if m:
            query_ms = float(m.group(1)) / 1000.0   # microseconds -> ms
        else:
            query_note += " (could not parse timing from stdout)"
    else:
        sn = signal_note(rc)
        if sn:
            error_exit(config, "query bench crashed. " + sn,
                       {"variant": variant, "phase": "query_generation"})
        query_note += " (query exited with code %d)" % rc

    # ---- phase: server_answer (HEADLINE) -----------------------------------
    answer_samples = []
    parse_warnings = []
    for t in range(NUM_ANSWER_TRIALS):
        rc, out = run_and_tee(base_cmd() + ["-bench=throughput", "-test.benchtime=1x"])
        if rc != 0:
            sn = signal_note(rc) or ("throughput exited with code %d" % rc)
            error_exit(
                config,
                "server_answer (headline) bench failed on trial %d. %s" % (t, sn),
                {"variant": variant, "phase": "server_answer",
                 "trials_completed": len(answer_samples)},
            )
        mt = RE_TPUT.search(out)
        if not mt:
            parse_warnings.append("trial %d: could not parse throughput output" % t)
            continue
        tput = float(mt.group(1))
        if tput <= 0.0:
            parse_warnings.append(
                "trial %d: unusable throughput value (%.2f GB/s)" % (t, tput))
            continue
        answer_samples.append((analytic_db_gb / tput) * 1000.0)   # seconds -> ms

    if not answer_samples:
        error_exit(
            config,
            "server_answer produced no usable samples. " + " ; ".join(parse_warnings),
            {"variant": variant, "phase": "server_answer"},
        )

    answer_mean = statistics.mean(answer_samples)
    answer_std = statistics.stdev(answer_samples) if len(answer_samples) > 1 else None
    answer_note = (
        "server.Answer latency for a single query (batch k=1), derived as "
        "DB_GB/throughput_GBps; %d wrapper-level trials, each benchtime=1x."
        % len(answer_samples))
    if parse_warnings:
        answer_note += " Warnings: " + " ; ".join(parse_warnings)

    # ---- assemble canonical results ---------------------------------------
    results = {
        "scheme": SCHEME_NAME,
        "variant": variant,
        "parameters_echo": config,
        "phases": {
            "setup": {"mean_ms": setup_ms, "note": setup_note},
            "client_offline_download": {
                "mean_ms": None,
                "note": "Not timed by the benches binary (one-time hint download; "
                        "no local compute in this path). Size is reported under "
                        "communication.offline_download_bytes.",
            },
            "query_generation": {"mean_ms": query_ms, "note": query_note},
            "server_answer": {
                "mean_ms": answer_mean,
                "std_dev_ms": answer_std,
                "all_trials_ms": answer_samples,
                "num_trials": len(answer_samples),
                "note": answer_note,
            },
            "client_extract": {
                "mean_ms": None,
                "note": "Not timed by the benches binary (no client.Recover "
                        "latency benchmark is exposed by the CLI).",
            },
        },
        "communication": {
            "offline_download_bytes": offline_download_bytes,
            "query_upload_bytes": None,
            "response_bytes": None,
        },
        "unmapped_parameters": unmapped,
        "notes": notes,
    }

    with open(RESULTS_PATH, "w") as fh:
        json.dump(results, fh, indent=2)

    print("\n" + "=" * 70)
    print("Wrote %s" % RESULTS_PATH)
    print("  setup_ms          = %s" % setup_ms)
    print("  query_gen_ms      = %s" % query_ms)
    print("  server_answer_ms  = %.4f (n=%d, std=%s)"
          % (answer_mean, len(answer_samples), answer_std))
    print("  offline_dl_bytes  = %d" % offline_download_bytes)
    print("=" * 70)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        cfg = {}
        try:
            with open(CONFIG_PATH) as fh:
                cfg = json.load(fh)
        except Exception:
            pass
        error_exit(cfg, "unhandled wrapper exception (see traceback above)")
