#!/usr/bin/env python3
"""Validate and summarize measured ALP fusion timings for bit widths 0 through 52.

The CSV contains paired trials, identified by (run_id, bit_width, trial). Each
run must cover every width with the same trial identifiers. Results from several
runs are pooled by width; a speedup is calculated within each pair *before*
taking its median. Quartiles use linear interpolation and describe observed
variation, not confidence intervals. No CPU-cycle metric is inferred.
"""

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
import statistics
import sys


CSV_COLUMNS = (
    "run_id", "bit_width", "method", "trial", "iterations",
    "values_per_vector", "elapsed_ns", "ns_per_value", "values_per_second",
    "checksum", "exception_count",
)
METHODS = ("fused", "non_fused")
WIDTHS = tuple(range(53))
VECTOR_SIZE = 1024


class ValidationError(ValueError):
    """The measurements do not satisfy the benchmark's analysis contract."""


@dataclass(frozen=True)
class Measurement:
    """One measured method/trial, with timing in nanoseconds and throughput /s."""

    run_id: str
    bit_width: int
    method: str
    trial: int
    iterations: int
    values_per_vector: int
    elapsed_ns: float
    ns_per_value: float
    values_per_second: float
    checksum: int
    exception_count: int


def _unsigned_integer(value, name, row_number):
    if not re.fullmatch(r"[0-9]+", value):
        raise ValidationError(f"CSV row {row_number}: {name} must be an unsigned decimal integer")
    return int(value)


def _positive_float(value, name, row_number):
    try:
        result = float(value)
    except ValueError as error:
        raise ValidationError(f"CSV row {row_number}: invalid {name}: {value!r}") from error
    if not math.isfinite(result) or result <= 0:
        raise ValidationError(f"CSV row {row_number}: {name} must be finite and positive")
    return result


def read_measurements(path):
    """Read the agreed CSV schema and reject malformed, incomplete or unpaired data."""
    measurements = []
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CSV_COLUMNS:
            raise ValidationError("CSV header must be exactly: " + ",".join(CSV_COLUMNS))
        for row_number, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise ValidationError(f"CSV row {row_number}: wrong number of fields")
            row = {key: value.strip() for key, value in row.items()}
            integers = {
                key: _unsigned_integer(row[key], key, row_number)
                for key in ("bit_width", "trial", "iterations", "values_per_vector", "checksum", "exception_count")
            }
            timings = {
                key: _positive_float(row[key], key, row_number)
                for key in ("elapsed_ns", "ns_per_value", "values_per_second")
            }
            measurements.append(Measurement(
                run_id=row["run_id"], method=row["method"], **integers, **timings
            ))
    validate_measurements(measurements)
    return measurements


def validate_measurements(measurements):
    """Require complete 53-width paired runs and consistent normalized timings.

    Trial IDs may start at zero or one. Iteration counts may differ between
    paired methods. The derived CSV metrics must agree with elapsed time to
    1e-5 relative tolerance, allowing serialization with six significant digits.
    Checksums and exception counts must match within a pair. Exceptions are
    recorded, not silently excluded, and must lie between zero and 1,024.
    """
    if not measurements:
        raise ValidationError("No measurements found")
    pairs = defaultdict(dict)
    trials_by_run = defaultdict(lambda: defaultdict(set))
    for item in measurements:
        key = (item.run_id, item.bit_width, item.trial)
        label = f"run={item.run_id!r}, width={item.bit_width}, trial={item.trial}, method={item.method!r}"
        if not isinstance(item.run_id, str) or not item.run_id.strip():
            raise ValidationError("run_id must not be empty")
        if item.method not in METHODS:
            raise ValidationError(f"{label}: method must be fused or non_fused")
        limits = {
            "bit_width": (0, 52), "trial": (0, None), "iterations": (1, None),
            "values_per_vector": (VECTOR_SIZE, VECTOR_SIZE),
            "checksum": (0, 2**64 - 1), "exception_count": (0, VECTOR_SIZE),
        }
        for name, (minimum, maximum) in limits.items():
            value = getattr(item, name)
            if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
                upper = "unbounded" if maximum is None else str(maximum)
                raise ValidationError(f"{label}: {name} must be an integer in [{minimum}, {upper}]")
        for name in ("elapsed_ns", "ns_per_value", "values_per_second"):
            value = getattr(item, name)
            if not math.isfinite(value) or value <= 0:
                raise ValidationError(f"{label}: {name} must be finite and positive")
        try:
            expected_ns = item.elapsed_ns / (item.iterations * item.values_per_vector)
            expected_rate = 1e9 / expected_ns
        except (OverflowError, ZeroDivisionError) as error:
            raise ValidationError(f"{label}: timing normalization is out of range") from error
        for name, expected in (("ns_per_value", expected_ns), ("values_per_second", expected_rate)):
            if not math.isfinite(expected) or expected <= 0 or not math.isclose(
                getattr(item, name), expected, rel_tol=1e-5, abs_tol=0.0
            ):
                raise ValidationError(f"{label}: {name} disagrees with elapsed_ns / measured value count")
        if item.method in pairs[key]:
            raise ValidationError(f"{label}: duplicate measurement")
        pairs[key][item.method] = item
        trials_by_run[item.run_id][item.bit_width].add(item.trial)

    for key, methods in pairs.items():
        if set(methods) != set(METHODS):
            raise ValidationError(f"Unpaired measurement at run, width, trial = {key!r}")
        for name in ("checksum", "exception_count"):
            if getattr(methods["fused"], name) != getattr(methods["non_fused"], name):
                raise ValidationError(f"Paired {name} mismatch at run, width, trial = {key!r}")
        speedup = methods["non_fused"].ns_per_value / methods["fused"].ns_per_value
        if not math.isfinite(speedup) or speedup <= 0:
            raise ValidationError(f"Paired speedup is out of range at {key!r}")

    for run_id, trials_by_width in trials_by_run.items():
        missing = sorted(set(WIDTHS) - trials_by_width.keys())
        if missing:
            raise ValidationError(f"Run {run_id!r} is missing bit widths: {missing}")
        expected_trials = trials_by_width[0]
        for width in WIDTHS:
            if trials_by_width[width] != expected_trials:
                raise ValidationError(f"Run {run_id!r}, width {width}: trial IDs differ from width 0")


def _distribution(values):
    ordered = sorted(values)

    def quantile(fraction):
        position = (len(ordered) - 1) * fraction
        left = int(position)
        right = min(left + 1, len(ordered) - 1)
        return ordered[left] + (ordered[right] - ordered[left]) * (position - left)

    return {"median": statistics.median(ordered), "q1": quantile(0.25), "q3": quantile(0.75)}


def summarize_measurements(measurements):
    """Return (53 width summaries, overall metadata) from validated paired trials.

    Each run/trial pair contributes one speedup: non_fused ns/value divided by
    fused ns/value. The overall statistic gives each width equal weight by
    taking the median of its 53 median paired speedups. It is neither a ratio
    of pooled medians nor a throughput improvement for a complete query.
    """
    validate_measurements(measurements)
    by_width = defaultdict(lambda: defaultdict(dict))
    for item in measurements:
        by_width[item.bit_width][(item.run_id, item.trial)][item.method] = item
    summaries = []
    for width in WIDTHS:
        pairs = by_width[width]
        row = {"bit_width": width, "pair_count": len(pairs), "run_count": len({key[0] for key in pairs})}
        for method in METHODS:
            for metric in ("ns_per_value", "values_per_second"):
                stats = _distribution([getattr(pair[method], metric) for pair in pairs.values()])
                row.update({f"{method}_{metric}_{stat}": value for stat, value in stats.items()})
        speedups = [pair["non_fused"].ns_per_value / pair["fused"].ns_per_value for pair in pairs.values()]
        row.update({f"paired_speedup_{stat}": value for stat, value in _distribution(speedups).items()})
        row["paired_speedup_min"] = min(speedups)
        row["paired_speedup_max"] = max(speedups)
        summaries.append(row)
    medians = [row["paired_speedup_median"] for row in summaries]
    runs = sorted({item.run_id for item in measurements})
    overall = {
        "schema_version": 1,
        "run_ids": runs,
        "run_count": len(runs),
        "measurement_count": len(measurements),
        "pair_count": len(measurements) // 2,
        "bit_width_count": len(WIDTHS),
        "values_per_vector": VECTOR_SIZE,
        "trials_per_width_by_run": {
            run_id: sum(item.run_id == run_id and item.bit_width == 0 and item.method == "fused" for item in measurements)
            for run_id in runs
        },
        "overall_median_paired_speedup": statistics.median(medians),
        "widths_fused_faster": sum(value > 1 for value in medians),
        "widths_fused_slower": sum(value < 1 for value in medians),
        "widths_equal": sum(value == 1 for value in medians),
        "exception_count_min": min(item.exception_count for item in measurements),
        "exception_count_max": max(item.exception_count for item in measurements),
        "speedup_definition": "paired non_fused ns/value divided by fused ns/value; greater than 1 favors fused",
        "overall_definition": "median across the 53 per-width median paired speedups",
        "aggregation": "pool (run_id, trial) pairs within each width; each pair has equal weight",
        "spread_definition": "25th and 75th percentiles by linear interpolation; observed spread, not confidence intervals",
        "throughput_units": "values/second in summary.csv; values/nanosecond in throughput plots",
        "timing_units": "nanoseconds; CPU cycles are not measured or inferred",
    }
    return summaries, overall


def write_outputs(measurements, output_dir, source_path=None):
    """Write summary.csv/json and PNG/PDF figures using measured time-based units.

    Matplotlib is imported lazily, so CSV validation and aggregation can be used
    without the plotting dependency. Shading shows trial-pair quartiles.
    """
    summaries, overall = summarize_measurements(measurements)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    if source_path is not None:
        source_path = Path(source_path)
        overall["source_csv"] = source_path.name
        overall["source_csv_sha256"] = hashlib.sha256(source_path.read_bytes()).hexdigest()
    with (output_dir / "summary.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(summaries[0]))
        writer.writeheader()
        writer.writerows(summaries)
    (output_dir / "summary.json").write_text(json.dumps(overall, indent=2, allow_nan=False) + "\n", encoding="utf-8")

    with plt.rc_context({"font.size": 11, "axes.spines.top": False, "axes.spines.right": False}):
        figure, axis = plt.subplots(figsize=(9, 4.8), layout="constrained")
        for method, label, color in (("fused", "Fused", "#087f8c"), ("non_fused", "Non-fused", "#b64e32")):
            prefix = f"{method}_values_per_second_"
            axis.plot(WIDTHS, [row[prefix + "median"] / 1e9 for row in summaries], label=label, color=color, linewidth=2)
            axis.fill_between(WIDTHS, [row[prefix + "q1"] / 1e9 for row in summaries],
                              [row[prefix + "q3"] / 1e9 for row in summaries], color=color, alpha=0.15)
        axis.set(title="ALP decoding throughput by bit width", xlabel="Integer bit width",
                 ylabel="Decoded values per nanosecond (higher is better)", xlim=(0, 52), ylim=(0, None))
        axis.set_xticks([0, 8, 16, 24, 32, 40, 48, 52])
        axis.grid(axis="y", alpha=0.2)
        axis.legend(title="Median; shading = IQR", frameon=False)
        for suffix in ("png", "pdf"):
            figure.savefig(output_dir / f"fig5_throughput.{suffix}", dpi=200)
        plt.close(figure)

        figure, axis = plt.subplots(figsize=(9, 4.8), layout="constrained")
        axis.plot(WIDTHS, [row["paired_speedup_median"] for row in summaries], color="#087f8c", linewidth=2,
                  label="Median paired speedup")
        axis.fill_between(WIDTHS, [row["paired_speedup_q1"] for row in summaries],
                          [row["paired_speedup_q3"] for row in summaries], color="#087f8c", alpha=0.15, label="IQR")
        axis.axhline(1.0, color="#555555", linestyle="--", linewidth=1, label="Equal speed")
        axis.set(title="Measured benefit of decoder fusion", xlabel="Integer bit width",
                 ylabel="Non-fused time / fused time (above 1 favors fused)", xlim=(0, 52))
        axis.set_xticks([0, 8, 16, 24, 32, 40, 48, 52])
        axis.grid(axis="y", alpha=0.2)
        axis.legend(frameon=False)
        for suffix in ("png", "pdf"):
            figure.savefig(output_dir / f"fusion_speedup.{suffix}", dpi=200)
        plt.close(figure)
    return overall


def main(argv=None):
    """Command-line entry point; invalid measurements exit with an explanatory error."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Measured benchmark CSV")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for summaries and figures")
    args = parser.parse_args(argv)
    try:
        measurements = read_measurements(args.input)
        overall = write_outputs(measurements, args.output_dir, source_path=args.input)
    except (ValidationError, OSError, ImportError, csv.Error) as error:
        parser.exit(2, f"Analysis failed: {error}\n")
    print(f"Validated {overall['run_count']} run(s), {overall['pair_count']} pairs, and 53 bit widths.")
    print(f"Median of per-width paired speedups: {overall['overall_median_paired_speedup']:.4f}x")
    print(f"Wrote summaries and figures to {args.output_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
