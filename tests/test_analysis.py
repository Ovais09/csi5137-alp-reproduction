"""Contract tests using synthetic fixtures, never empirical benchmark results."""

import csv
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze.py"
SPEC = importlib.util.spec_from_file_location("alp_analysis", SCRIPT)
analysis = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = analysis
SPEC.loader.exec_module(analysis)


def make_measurements(run_id="test-run", trials=3):
    rows = []
    for width in range(53):
        for trial in range(trials):
            for method, ns_per_value in (("fused", 2.0), ("non_fused", 4.0)):
                rows.append(analysis.Measurement(
                    run_id=run_id, bit_width=width, method=method, trial=trial,
                    iterations=100, values_per_vector=1024,
                    elapsed_ns=ns_per_value * 100 * 1024,
                    ns_per_value=ns_per_value, values_per_second=1e9 / ns_per_value,
                    checksum=width + 10, exception_count=0,
                ))
    return rows


def with_timing(row, ns_per_value):
    return replace(row, ns_per_value=ns_per_value, values_per_second=1e9 / ns_per_value,
                   elapsed_ns=ns_per_value * row.iterations * row.values_per_vector)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.rows = make_measurements()

    def test_accepts_complete_independent_runs_and_different_iteration_counts(self):
        first = self.rows[0]
        self.rows[0] = replace(first, iterations=200, elapsed_ns=first.elapsed_ns * 2)
        analysis.validate_measurements(self.rows + make_measurements("second-run", trials=2))

    def test_rejects_one_missing_method(self):
        with self.assertRaisesRegex(analysis.ValidationError, "Unpaired"):
            analysis.validate_measurements(self.rows[1:])

    def test_rejects_missing_width_even_when_other_pairs_are_complete(self):
        with self.assertRaisesRegex(analysis.ValidationError, "missing bit widths.*52"):
            analysis.validate_measurements([row for row in self.rows if row.bit_width != 52])

    def test_rejects_duplicate_pair_member(self):
        with self.assertRaisesRegex(analysis.ValidationError, "duplicate"):
            analysis.validate_measurements(self.rows + [self.rows[0]])

    def test_rejects_a_complete_pair_missing_from_one_width(self):
        rows = [row for row in self.rows if not (row.bit_width == 8 and row.trial == 2)]
        with self.assertRaisesRegex(analysis.ValidationError, "trial IDs differ"):
            analysis.validate_measurements(rows)

    def test_rejects_timing_zero_negative_nan_or_infinity(self):
        for field in ("elapsed_ns", "ns_per_value", "values_per_second"):
            for value in (0.0, -1.0, float("nan"), float("inf")):
                with self.subTest(field=field, value=value):
                    rows = [replace(self.rows[0], **{field: value}), *self.rows[1:]]
                    with self.assertRaisesRegex(analysis.ValidationError, "finite and positive"):
                        analysis.validate_measurements(rows)

    def test_rejects_bad_integer_ranges_and_fractional_iterations(self):
        for field, value in (("iterations", 0), ("iterations", 1.5), ("trial", -1),
                             ("bit_width", 53), ("values_per_vector", 512),
                             ("checksum", 2**64), ("exception_count", 1025)):
            with self.subTest(field=field, value=value):
                rows = [replace(self.rows[0], **{field: value}), *self.rows[1:]]
                with self.assertRaises(analysis.ValidationError):
                    analysis.validate_measurements(rows)

    def test_rejects_mismatched_pair_correctness_fields(self):
        for field in ("checksum", "exception_count"):
            with self.subTest(field=field):
                rows = [replace(self.rows[0], **{field: getattr(self.rows[0], field) + 1}), *self.rows[1:]]
                with self.assertRaisesRegex(analysis.ValidationError, f"Paired {field} mismatch"):
                    analysis.validate_measurements(rows)

    def test_rejects_inconsistent_derived_timing(self):
        rows = [replace(self.rows[0], ns_per_value=3.0), *self.rows[1:]]
        with self.assertRaisesRegex(analysis.ValidationError, "disagrees"):
            analysis.validate_measurements(rows)

    def test_rejects_empty_input_and_unknown_method(self):
        with self.assertRaisesRegex(analysis.ValidationError, "No measurements"):
            analysis.validate_measurements([])
        with self.assertRaisesRegex(analysis.ValidationError, "method must"):
            analysis.validate_measurements([replace(self.rows[0], method="baseline"), *self.rows[1:]])

    def test_csv_reader_rejects_malformed_integer_and_extra_column(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "raw.csv"
            for extra_column, bad_iteration in ((False, "100.0"), (True, "100")):
                with self.subTest(extra_column=extra_column, bad_iteration=bad_iteration):
                    with path.open("w", newline="") as handle:
                        fields = list(analysis.CSV_COLUMNS) + (["unexpected"] if extra_column else [])
                        writer = csv.DictWriter(handle, fieldnames=fields)
                        writer.writeheader()
                        for row in self.rows:
                            values = vars(row).copy()
                            values["iterations"] = bad_iteration
                            if extra_column:
                                values["unexpected"] = "x"
                            writer.writerow(values)
                    with self.assertRaises(analysis.ValidationError):
                        analysis.read_measurements(path)


class AggregationTests(unittest.TestCase):
    def test_speedup_is_median_of_paired_ratios_not_ratio_of_medians(self):
        rows = make_measurements()
        fused = [1.0, 10.0, 100.0]
        non_fused = [2.0, 1.0, 300.0]
        rows = [with_timing(row, (fused if row.method == "fused" else non_fused)[row.trial])
                if row.bit_width == 0 else row for row in rows]
        summary, overall = analysis.summarize_measurements(rows)
        self.assertEqual(len(summary), 53)
        self.assertEqual(summary[0]["fused_ns_per_value_median"], 10.0)
        self.assertEqual(summary[0]["non_fused_ns_per_value_median"], 2.0)
        self.assertEqual(summary[0]["paired_speedup_median"], 2.0)
        self.assertAlmostEqual(summary[0]["paired_speedup_q1"], 1.05)
        self.assertEqual(summary[0]["paired_speedup_q3"], 2.5)
        self.assertEqual(overall["overall_median_paired_speedup"], 2.0)

    def test_pools_separate_run_pairs_and_counts_width_outcomes(self):
        rows = make_measurements(trials=1) + make_measurements("second-run", trials=1)
        rows = [with_timing(row, 8.0 if row.bit_width == 0 else 4.0)
                if row.method == "fused" and row.bit_width in (0, 1) else row for row in rows]
        summary, overall = analysis.summarize_measurements(rows)
        self.assertEqual(summary[0]["pair_count"], 2)
        self.assertEqual(summary[0]["run_count"], 2)
        self.assertEqual(overall["widths_fused_faster"], 51)
        self.assertEqual(overall["widths_fused_slower"], 1)
        self.assertEqual(overall["widths_equal"], 1)
        self.assertEqual(overall["pair_count"], 106)

    def test_single_pair_quartiles_are_defined(self):
        summary, _ = analysis.summarize_measurements(make_measurements(trials=1))
        self.assertEqual(summary[0]["paired_speedup_q1"], 2.0)
        self.assertEqual(summary[0]["paired_speedup_q3"], 2.0)

    @unittest.skipUnless(importlib.util.find_spec("matplotlib"), "matplotlib is not installed")
    def test_cli_output_contract_from_synthetic_test_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw.csv"
            with raw.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=analysis.CSV_COLUMNS)
                writer.writeheader()
                writer.writerows(vars(row) for row in make_measurements(trials=1))
            output = root / "analysis"
            self.assertEqual(analysis.main(["--input", str(raw), "--output-dir", str(output)]), 0)
            with (output / "summary.csv").open(newline="") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 53)
            metadata = json.loads((output / "summary.json").read_text())
            self.assertEqual(metadata["pair_count"], 53)
            self.assertEqual(len(metadata["source_csv_sha256"]), 64)
            for name in ("fig5_throughput", "fusion_speedup"):
                self.assertTrue((output / f"{name}.png").read_bytes().startswith(b"\x89PNG"))
                self.assertTrue((output / f"{name}.pdf").read_bytes().startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
