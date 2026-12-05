# CSI5137 — ALP Experiment Reproduction

This repository contains the code, tests, input provenance, and result-processing tools for Project 2 in Advanced Topics in Data Management. It studies whether fusing two decoding steps makes ALP faster. The target comes from a paper reviewed in our Project 1 report.

This is a **partial reproduction**: the original experiment used Intel Ice Lake and measured values per CPU cycle. Our setup uses an Apple M5 Mac with 16 GB of memory, portable ALP kernels, and elapsed-time throughput. A separate final course report has not been generated.

## 1. Selected paper

**ALP: Adaptive Lossless Floating-Point Compression**

Azim Afroozeh, Leonardo Kuffó, and Peter Boncz. *Proceedings of the ACM on Management of Data*, volume 1, issue 4, article 230, 2023. Presented at SIGMOD 2024.

- [Paper DOI](https://doi.org/10.1145/3626717)
- [Authors' PDF](https://ir.cwi.nl/pub/33334/33334.pdf)
- [Official code repository](https://github.com/cwida/ALP)

ALP compresses floating-point values while preserving their original values exactly. We selected it because the authors provide code and the chosen experiment uses small, available synthetic inputs.

## 2. Graph to reproduce

The target is the **lower graph of Figure 5**, discussed under **Kernel Fusion in Section 4.2** and shown on page 11 of the authors' PDF. It compares:

- **Fused decoding:** integer unpacking and floating-point reconstruction happen in one kernel.
- **Non-fused decoding:** unpacking produces an intermediate integer array, then a separate step reconstructs the floating-point values.

Both methods process **1,024 values at each of 53 bit widths, from 0 to 52**. Our throughput plot keeps this horizontal axis and uses **decoded values per nanosecond** on the vertical axis. Higher is better. The second plot shows paired speedup, calculated as non-fused time divided by fused time; values above 1 favor fusion.

The comparison with the paper is qualitative: does fusion help, and how does its benefit change with bit width? The paper's approximately 40% median improvement refers to its real-dataset comparison in the upper graph, so it is not a required outcome for this synthetic sweep. We do not treat the artifact's later Intel CSV as verified original figure data, given the driver issues described below.

## 3. Code and experimental setup

The authors' source is included unchanged as the `vendor/alp` Git submodule, pinned to [revision `df2f8fcdb61fc995fcb3fec8303cfb80f01a7eda`](https://github.com/cwida/ALP/tree/df2f8fcdb61fc995fcb3fec8303cfb80f01a7eda). Our C++ harness calls its portable fused kernel and its separate FFOR unpacking and ALP decoding routines. Both paths include the same exception-patching step.

### Build, test, and run

Prerequisites are Git, Python 3.9–3.12, and Clang with a working C++17 toolchain. The saved M5 run used Python 3.9.6, and CI uses Python 3.11. These versions support the dependencies in `requirements.lock`. On macOS, this requires the Xcode Command Line Tools. Run these commands from a terminal:

```sh
git clone --recurse-submodules https://github.com/Ovais09/csi5137-alp-reproduction.git
cd csi5137-alp-reproduction
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock

cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CXX_COMPILER=clang++ \
  -DPython3_EXECUTABLE="$PWD/.venv/bin/python"
cmake --build build -j3
ctest --test-dir build --output-on-failure

python scripts/run_experiment.py --output-dir results/my-run
```

For an existing clone, initialize the source with `git submodule update --init --recursive`. `requirements.txt` lists the two direct dependencies; `requirements.lock` records the full Python package set used for this setup, including CMake and plotting dependencies.

The runner defaults to **three separate, sequential processes**, **seven paired trials per width**, and a **20 ms calibration target per timing batch**. Change these through `--runs`, `--trials`, `--sample-ms`, and `--seed`. Use a new output directory for each experiment. Let builds and tests finish before timing, and avoid other heavy workloads during collection.

To regenerate analysis from saved measurements without rerunning the benchmark:

```sh
python scripts/analyze.py --input results/my-run/raw.csv \
  --output-dir results/my-run-reanalysis
```

### What is timed

Each path receives 2,000 warm-up calls. Calibration starts with 256 iterations and doubles the count until the batch reaches at least the requested duration. That count is then used for the measured trials of that path and width. Counts may differ between paths; every result is normalized by the actual number of decoded values.

Bit widths are shuffled using a recorded seed. The initial method order is seeded, then alternates between trials. Input reading, preparation, checksums, and correctness checks are outside the timed region. Both outputs are checked bit for bit against the original input before measurement and after every timed batch. Every batch is retained.

The Release build uses `-O3`, `-fno-fast-math`, and `-ffp-contract=off`. Native CPU optimization is enabled by default and can be disabled with `-DALP_REPRO_NATIVE=OFF`. The two paths are in a separate translation unit, with inlining and link-time optimization disabled across the harness boundary. A compiler barrier inside the loop prevents repeated output stores from being discarded.

Timing uses `std::chrono::steady_clock`. The upstream Apple timer relies on private performance-counter APIs, so this experiment does not claim CPU-cycle measurements or convert a nominal clock frequency into cycles. Calibrated batches also differ from the specific upstream bit-width driver's fixed three million iterations.

### Corrections to the supplied driver

Our harness addresses three source issues while leaving `vendor/alp` unchanged:

- The [upstream fused call](https://github.com/cwida/ALP/blob/df2f8fcdb61fc995fcb3fec8303cfb80f01a7eda/publication/source_code/generated/x86_64/avx512bw_intrinsic_uf1/x86_64_avx512bw_intrinsic_1024_uf1_falp_bench_bw.cpp#L124-L138) receives `unffor_arr`, which has not been initialized, instead of the populated packed buffer `ffor_arr`. Both paths here receive the same populated buffer.
- That driver reads factor and exponent from descriptors, although adaptive encoding can select different parameters. We use matching, fixed `(0, 0)` parameters for the exact integer inputs, as explained below.
- Some [generated-column descriptor widths](https://github.com/cwida/ALP/blob/df2f8fcdb61fc995fcb3fec8303cfb80f01a7eda/data/include/generated_columns.hpp) are inconsistent: `bw43` lists 60 and `bw52` lists 56. We calculate each packed width and require it to equal the target width.

### Correctness and sanitizer checks

CTest covers all 53 authentic inputs, signed bases, nonzero scaling, and exception restoration, including signed zero, infinities, and a NaN payload. Python tests check input rejection and analysis behavior, including incomplete pairs, invalid timings, and aggregation. These are correctness tests, not evidence of performance.

Use a separate AddressSanitizer/UndefinedBehaviorSanitizer build for additional checks:

```sh
cmake -S . -B build-sanitize -DCMAKE_BUILD_TYPE=Debug \
  -DCMAKE_CXX_COMPILER=clang++ -DALP_REPRO_SANITIZERS=ON \
  -DPython3_EXECUTABLE="$PWD/.venv/bin/python"
cmake --build build-sanitize -j3
ALP_TEST_BINARY="$PWD/build-sanitize/alp_fusion_bench" \
  ctest --test-dir build-sanitize --output-on-failure
```

Use the Release binary for performance collection.

## 4. Data

The experiment reads the authors' original [synthetic files](https://github.com/cwida/ALP/tree/df2f8fcdb61fc995fcb3fec8303cfb80f01a7eda/data/generated), from `generated_doubles_bw0.csv` through `generated_doubles_bw52.csv`.

Each contains exactly 1,024 finite, nonnegative, integer-valued doubles. For width `w`, the minimum is zero and the maximum is `2^w - 1`; width zero contains only zeros. All these integers are represented exactly as doubles. We preserve their order, convert them exactly to integers, and apply the authors' FFOR packer with factor and exponent zero. The authentic inputs need no exceptions.

This preparation deliberately bypasses adaptive ALP parameter selection so that the experiment controls the actual packed bit width. It tests the decoding-kernel comparison, not the complete adaptive compressor or ALP's compression ratio. The runner verifies the submodule revision and clean state, checks every input's SHA-256 hash against the pinned copy, and records the input manifest. The 30 real datasets used elsewhere in the paper are outside this experiment.

## 5. Results and interpretation

The completed [Apple M5 run](results/apple-m5/) contains **2,226 measured timing rows** from three processes, with seven paired trials at each of the 53 widths. All reconstruction and input checks passed. The machine had 16 GiB memory and used AppleClang 21 with the Release settings described above.

| Measured result | Value |
| --- | --- |
| Median of the 53 per-width median paired speedups | **1.1054×**, or about **10.5% higher throughput** |
| Widths whose median favored fusion | **53 / 53** |
| Smallest per-width median speedup | **1.0294×** at width 42 |
| Largest per-width median speedup | **3.9571×** at width 0 |
| Values checked per decoding batch | **1,024**, with zero exceptions in the authentic inputs |

![Measured fused and non-fused decoding throughput](results/apple-m5/fig5_throughput.png)

![Measured paired fusion speedup](results/apple-m5/fusion_speedup.png)

The lower panel of Figure 5 studies how fusion changes decoding performance across bit widths. Our measured curves also show width-dependent behavior. The zero-width constant vector has the largest benefit, while the remaining widths show smaller gains. Fusion has a higher median throughput at every measured width in this M5 run. These are descriptive observations from three processes on one machine. The shaded quartiles describe trial variation and do not establish statistical significance across machines.

The experiment reproduces the input widths, vector size, exact reconstruction requirement, and fused-versus-separate comparison. The CPU, SIMD implementation, initialization, iteration calibration, and throughput units differ from the original. The results therefore support a **partial reproduction** of the fusion experiment. They do not establish the original Intel absolute throughput or a 40% gain for this synthetic sweep.

Each completed run directory contains:

| File | Contents |
| --- | --- |
| `run_001.csv`, `run_002.csv`, … | Every timed batch from each process |
| `run_001.inputs.csv`, … | Actual widths, parameters, counts, and decoded checksums |
| `raw.csv` | Combined raw measurements |
| `metadata.json` | Commands, seeds, timestamps, hardware, software, build information, revisions, and hashes |
| `summary.csv`, `summary.json` | Per-width summaries and overall statistics |
| `fig5_throughput.png` / `.pdf` | Both throughput curves, in values per nanosecond |
| `fusion_speedup.png` / `.pdf` | Paired non-fused/fused time ratios |
| `*.stdout.log`, `*.stderr.log` | Benchmark and analysis logs |
| `COMPLETE` | Marker written after collection and analysis succeed |

Failed or interrupted experiments retain an `INCOMPLETE` marker and their available logs. They should not be reported as completed experiments.

For each width, the analysis pools the recorded trial pairs across processes and reports medians and quartiles. Speedup is calculated within each pair before aggregation. The overall statistic is the median of the 53 per-width median speedups, giving each width equal weight. Plot shading shows the observed interquartile range, not a confidence interval; repeated trials on the same machine are not independent hardware experiments.

These are repeated, in-memory, single-thread kernel measurements. They do not measure storage I/O, a full SQL query, or other machines. Hardware, compiler behavior, operating-system scheduling, and power conditions can change the curves. The source, data provenance, tests, raw results, and plots support the course reproduction; the final report should explain the observed differences from Figure 5 and follow the course guide's separate submission requirements.

## 6. AI assistance

At the user's request, OpenAI Codex assisted with the benchmark implementation, tests, analysis scripts, and documentation. Benchmark results are produced by executing the supplied code; test fixtures are kept separate from measured results. This assistance should also be acknowledged in the final course report as required by the course guide.
