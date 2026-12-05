"""Exercise the executable's input rejection before any measurements are produced."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("ALP_TEST_BINARY", ROOT / "build" / "alp_fusion_bench"))


@unittest.skipUnless(BINARY.is_file(), "Build alp_fusion_bench before CLI regression tests")
class BenchmarkInputTests(unittest.TestCase):
    def run_invalid(self, arguments):
        result = subprocess.run([str(BINARY)] + arguments, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR", result.stderr)
        return result

    def test_missing_input_file(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_invalid(["--data-dir", directory, "--validate-only"])
        self.assertIn("Cannot open input", result.stderr)

    def test_short_long_and_invalid_vectors(self):
        for contents in ("0\n" * 1023, "0\n" * 1025, "invalid\n", "nan\n", "-0\n"):
            with self.subTest(contents=contents[:20]), tempfile.TemporaryDirectory() as directory:
                (Path(directory) / "generated_doubles_bw0.csv").write_text(contents)
                self.run_invalid(["--data-dir", directory, "--validate-only"])

    def test_wrong_bit_width(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "generated_doubles_bw0.csv").write_text("1\n" * 1024)
            result = self.run_invalid(["--data-dir", directory, "--validate-only"])
        self.assertIn("endpoints", result.stderr)

    def test_invalid_numeric_options(self):
        for option, value in (("--trials", "0"), ("--sample-ms", "-1"),
                              ("--sample-ms", "nan"), ("--trials", "1001")):
            with self.subTest(option=option, value=value):
                self.run_invalid(["--data-dir", ".", "--validate-only", option, value])

    def test_output_paths_cannot_collide(self):
        result = self.run_invalid(["--data-dir", ".", "--output", "same.csv", "--manifest", "./same.csv"])
        self.assertIn("different output paths", result.stderr)


if __name__ == "__main__":
    unittest.main()
