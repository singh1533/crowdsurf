# CrowdSurf (distributional PIR) — standardized benchmark image
# =============================================================================
# Builds the LOCAL CrowdSurf source tree (Go + cgo/C++/SEAL) for x86-64 so it
# can be driven by the uniform benchmarking platform.
#
#   docker run --rm -v <host_dir>:/benchmark crowdsurf-bench:latest
#     reads  /benchmark/config.json
#     writes /benchmark/results.json
#
# NOTES
#   * CrowdSurf is a Go project (module github.com/ryanleh/secure-inference), NOT
#     Rust — so the RUSTFLAGS / build.rs guidance does not apply. The equivalent
#     hazard here is cgo: matrix/*.go, crypto/rlwe/rlwe.go and matrix/gpu/gpu.go
#     hard-code `-march=native` in their #cgo directives. We rewrite those to a
#     deterministic `-march=x86-64-v3` (AVX2) at build time (see step 6).
#   * CrowdSurf's own C kernels contain NO AVX-512 intrinsics (verified) and rely
#     on compiler auto-vectorization, so x86-64-v3 (AVX2) is sufficient and the
#     binary runs under Rosetta 2. Only Intel HEXL (optional, OFF by default)
#     would add AVX-512, and it is runtime-dispatched.
#   * external/SEAL is an (empty) git submodule pointing at the ryanleh/SEAL fork
#     and is a HARD dependency (crypto always constructs an RLWE/SEAL context,
#     even in plain-LWE mode). We fetch it ONLY if the local copy did not already
#     ship it, so any local SEAL fixes are respected. external/hintless_pir and
#     external/cutlass are NOT needed: only service/* imports them, and we build
#     just ./benches.
# =============================================================================
FROM --platform=linux/amd64 ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

# Go must be exactly 1.22.12 (README: newer versions are unsupported).
ARG GO_VERSION=1.22.12
# Deterministic x86 target for all cgo C/C++ (AVX2). Use `native` for a
# publication rebuild ON the target x86-64 server.
ARG TARGET_MARCH=x86-64-v3
# Intel HEXL is a performance-only accel for SEAL. OFF keeps the build simple,
# fast, and free of AVX-512 concerns. Turn ON for native publication builds
# (you must then also add `-lhexl` to crypto/rlwe/rlwe.go's #cgo LDFLAGS).
ARG SEAL_USE_HEXL=OFF

# ---- 1) System build tools -------------------------------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential g++ gcc make cmake git ca-certificates wget \
        libgmp-dev pkg-config python3 \
    && rm -rf /var/lib/apt/lists/*

# ---- 2) Go toolchain (pinned) ----------------------------------------------
RUN wget -q "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" -O /tmp/go.tgz \
    && tar -C /usr/local -xzf /tmp/go.tgz \
    && rm /tmp/go.tgz
ENV PATH="/usr/local/go/bin:/root/go/bin:${PATH}" \
    GOTOOLCHAIN=local \
    CGO_ENABLED=1

WORKDIR /app

# ---- 3) Copy the LOCAL scheme (may contain fixes not in upstream) ----------
COPY . /app

# ---- 4) Fetch SEAL only if the local tree did not include it ---------------
# (respects local SEAL fixes; clones the ryanleh fork from .gitmodules if empty)
RUN if [ ! -f external/SEAL/CMakeLists.txt ]; then \
        echo ">> external/SEAL missing — cloning ryanleh/SEAL fork"; \
        rm -rf external/SEAL; \
        git clone --depth 1 https://github.com/ryanleh/SEAL external/SEAL; \
    else \
        echo ">> using local external/SEAL"; \
    fi

# ---- 5) Build + install SEAL 4.1 into the path the cgo directive expects ----
# cgo looks for headers in external/SEAL/build/include/SEAL-4.1 and the static
# lib -lseal-4.1 in external/SEAL/build/lib. Compression/MSGSL deps are disabled
# so the only extra link libs are the ones the cgo LDFLAGS already list (-lgmp).
RUN cmake -S external/SEAL -B external/SEAL/build \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_INSTALL_PREFIX=/app/external/SEAL/build \
        -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
        -DSEAL_USE_INTEL_HEXL=${SEAL_USE_HEXL} \
        -DSEAL_BUILD_DEPS=ON \
        -DSEAL_USE_MSGSL=OFF \
        -DSEAL_USE_ZLIB=OFF \
        -DSEAL_USE_ZSTD=OFF \
        -DSEAL_BUILD_EXAMPLES=OFF \
        -DSEAL_BUILD_TESTS=OFF \
        -DSEAL_BUILD_SEAL_C=OFF \
    && cmake --build external/SEAL/build -j"$(nproc)" \
    && cmake --install external/SEAL/build

# ---- 6) CPU-only GPU shim so matrix/gpu's cgo can link -lgpu ----------------
# With CUDACXX unset the CMake builds ffi_noop.cpp -> libgpu.so (use_gpu()=false).
# cgo links it via -L.../cuda/build with an rpath, so it must remain in /app.
RUN cmake -S matrix/gpu/cuda -B matrix/gpu/cuda/build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build matrix/gpu/cuda/build -j"$(nproc)"

# ---- 7) Deterministic build-time source patches ----------------------------
#  (a) -march=native  -> -march=${TARGET_MARCH}   (AVX2, reproducible x86 target)
#  (b) drop Mac Homebrew -I/-L paths and -Werror from the SEAL cgo (Linux + a
#      different compiler than upstream would otherwise fail spuriously)
#  (c) throughput sweep ks -> {1}  so the server-answer bench measures a SINGLE
#      query (avoids building/answering batches up to k=2048 -> OOM/slow)
RUN sed -i "s/-march=native/-march=${TARGET_MARCH}/g" \
        matrix/matrix.go matrix/math.go matrix/squish.go \
        crypto/rlwe/rlwe.go matrix/gpu/gpu.go \
 && sed -i "s#-I/opt/homebrew/include ##g; s#-L/opt/homebrew/lib ##g; s/ -Werror//g" \
        crypto/rlwe/rlwe.go \
 && sed -i "s/var ks = \[\]uint64{[^}]*}/var ks = []uint64{1}/" benches/consts.go \
 && grep -q "var ks = \[\]uint64{1}" benches/consts.go   # fail build if patch missed

# ---- 8) Build ONLY the benchmark binary ------------------------------------
# (./benches avoids crypto/hint_compr + service, which need the hintless_pir
#  submodule and Bazel.)
# (output path must NOT collide with the ./benches source directory)
RUN go mod download \
 && go build -o /usr/local/bin/crowdsurf-benches ./benches

# ---- 9) Wrapper + shared volume mount point --------------------------------
COPY wrapper.py /app/wrapper.py
RUN mkdir -p /benchmark

ENTRYPOINT ["python3", "/app/wrapper.py"]
