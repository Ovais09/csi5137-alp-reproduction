#!/usr/bin/env python3
"""Run separate ALP benchmark processes and preserve an auditable result set."""

import argparse
import csv
import datetime as dt
import hashlib
from importlib import metadata as package_metadata
import json
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
PINNED_ALP = "df2f8fcdb61fc995fcb3fec8303cfb80f01a7eda"
FIELDS = [
    "run_id", "bit_width", "method", "trial", "iterations",
    "values_per_vector", "elapsed_ns", "ns_per_value", "values_per_second",
    "checksum", "exception_count",
]
METHODS = {"fused", "non_fused"}
MANIFEST_FIELDS = ["bit_width", "actual_bit_width", "values", "factor", "exponent",
                   "base", "exception_count", "checksum"]
ANALYSIS_OUTPUTS = ["summary.csv", "summary.json", "fig5_throughput.png",
                    "fig5_throughput.pdf", "fusion_speedup.png", "fusion_speedup.pdf"]


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def clean_text(value):
    """Avoid recording the account name through local absolute paths."""
    return str(value).replace(str(ROOT), "<repo>").replace(str(Path.home()), "<home>")


def clean_json(value):
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, list):
        return [clean_json(item) for item in value]
    if isinstance(value, dict):
        return {key: clean_json(item) for key, item in value.items()}
    return value


def resolve_path(value):
    path = Path(value).expanduser()
    return (ROOT / path).resolve() if not path.is_absolute() else path.resolve()


def command_path(path):
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_text(path, text):
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_metadata(directory, metadata):
    atomic_text(directory / "metadata.json", json.dumps(metadata, indent=2, sort_keys=True) + "\n")


def capture(command, cwd=ROOT, required=False):
    try:
        result = subprocess.run(command, cwd=str(cwd), capture_output=True, text=True,
                                errors="replace", timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        if required:
            raise RuntimeError(clean_text(error)) from error
        return None
    if result.returncode:
        if required:
            raise RuntimeError(clean_text(result.stderr.strip() or "Command failed: " + " ".join(command)))
        return None
    return clean_text(result.stdout.strip())


def git_state(path, required=False):
    return {
        "head": capture(["git", "rev-parse", "HEAD"], cwd=path, required=required),
        "status_porcelain": capture(
            ["git", "status", "--porcelain=v1", "--untracked-files=all"], cwd=path, required=required),
    }


def verify_vendor():
    vendor = ROOT / "vendor" / "alp"
    state = git_state(vendor, required=True)
    if state["head"] != PINNED_ALP:
        raise RuntimeError("vendor/alp must be checked out at " + PINNED_ALP)
    if state["status_porcelain"]:
        raise RuntimeError("vendor/alp has modified or untracked files; refusing an unpinned artifact")
    return state


def input_manifest(data_root):
    manifest = []
    canonical = ROOT / "vendor" / "alp" / "data" / "generated"
    for width in range(53):
        name = "generated_doubles_bw{}.csv".format(width)
        path = data_root / name
        if not path.is_file():
            raise RuntimeError("Missing input: " + clean_text(path))
        content = path.read_bytes()
        if len(content.split()) != 1024:
            raise RuntimeError("{} must contain exactly 1,024 values".format(name))
        digest = hashlib.sha256(content).hexdigest()
        if digest != sha256(canonical / name):
            raise RuntimeError("Input differs from the pinned authors' data: " + name)
        manifest.append({"bit_width": width, "file": name, "values": 1024,
                         "bytes": len(content), "sha256": digest})
    return manifest


def environment(binary):
    system = platform.system()
    cpu = platform.processor() or platform.machine()
    memory = None
    if system == "Darwin":
        cpu = capture(["sysctl", "-n", "machdep.cpu.brand_string"]) or cpu
        raw_memory = capture(["sysctl", "-n", "hw.memsize"])
        if raw_memory and raw_memory.isdigit():
            memory = int(raw_memory)
    else:
        try:
            memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, AttributeError):
            pass
        cpuinfo = Path("/proc/cpuinfo")
        if cpuinfo.is_file():
            for line in cpuinfo.read_text(errors="replace").splitlines():
                if line.startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
    cache_path = binary.parent / "CMakeCache.txt"
    cache = {}
    if cache_path.is_file():
        for line in cache_path.read_text(errors="replace").splitlines():
            if not line.startswith(("#", "//")) and ":" in line and "=" in line:
                key_type, value = line.split("=", 1)
                key = key_type.split(":", 1)[0]
                if key in {"CMAKE_BUILD_TYPE", "CMAKE_CXX_COMPILER", "CMAKE_CXX_FLAGS",
                           "CMAKE_CXX_FLAGS_RELEASE", "CMAKE_CXX_FLAGS_RELWITHDEBINFO"}:
                    cache[key] = value
    compiler = cache.get("CMAKE_CXX_COMPILER") or shutil.which("clang++") or shutil.which("c++")
    compiler_version = capture([compiler, "--version"]) if compiler else None
    packages = {}
    for distribution in package_metadata.distributions():
        name = distribution.metadata.get("Name")
        if name:
            packages[name] = distribution.version
    flags = binary.parent / "CMakeFiles" / "alp_fusion_bench.dir" / "flags.make"
    return {
        "os": system, "os_release": platform.release(), "os_version": clean_text(platform.version()),
        "architecture": platform.machine(), "cpu": cpu, "logical_cpu_count": os.cpu_count(),
        "physical_memory_bytes": memory, "python_version": platform.python_version(),
        "compiler": clean_text(compiler) if compiler else None, "compiler_version": compiler_version,
        "compiler_detection": "CMakeCache.txt" if cache.get("CMAKE_CXX_COMPILER") else "PATH; not verified build provenance",
        "cmake_cache_settings": {key: clean_text(value) for key, value in cache.items()},
        "target_compile_flags": clean_text(flags.read_text(errors="replace")) if flags.is_file() else None,
        "cmake_version": capture(["cmake", "--version"]) if shutil.which("cmake") else None,
        "python_packages": dict(sorted(packages.items(), key=lambda pair: pair[0].lower())),
    }


def run_logged(command, directory, prefix):
    stdout_path = directory / (prefix + ".stdout.log")
    stderr_path = directory / (prefix + ".stderr.log")
    started = utc_now()
    start_clock = time.monotonic()
    try:
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            with subprocess.Popen(command, cwd=str(ROOT), stdout=stdout, stderr=stderr) as process:
                try:
                    returncode = process.wait()
                except BaseException:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    raise
    finally:
        for path in (stdout_path, stderr_path):
            if path.exists():
                atomic_text(path, clean_text(path.read_text(errors="replace")))
    record = {
        "command": [clean_text(item) for item in command], "started_at_utc": started,
        "finished_at_utc": utc_now(), "wall_seconds": time.monotonic() - start_clock,
        "exit_code": returncode, "stdout_log": stdout_path.name, "stderr_log": stderr_path.name,
    }
    return record


def read_measurements(path, run_id, trials):
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != FIELDS:
            raise RuntimeError("Unexpected CSV schema in " + path.name)
        rows = list(reader)
    expected_count = 53 * 2 * trials
    if len(rows) != expected_count:
        raise RuntimeError("{} has {} rows; expected {}".format(path.name, len(rows), expected_count))
    seen = set()
    trial_ids = set()
    checksums = {}
    for row in rows:
        if None in row or any(value is None or value == "" for value in row.values()):
            raise RuntimeError("Incomplete or malformed CSV row in " + path.name)
        try:
            width, trial = int(row["bit_width"]), int(row["trial"])
            iterations, values = int(row["iterations"]), int(row["values_per_vector"])
            correct_run = int(row["run_id"]) == run_id
            exceptions = int(row["exception_count"])
            elapsed = float(row["elapsed_ns"])
            per_value = float(row["ns_per_value"])
            throughput = float(row["values_per_second"])
        except (TypeError, ValueError) as error:
            raise RuntimeError("Invalid numeric CSV field in " + path.name) from error
        method = row["method"]
        if not correct_run or width not in range(53) or method not in METHODS:
            raise RuntimeError("Unexpected run, bit width, or method in " + path.name)
        if iterations <= 0 or values != 1024 or exceptions != 0:
            raise RuntimeError("Invalid iterations/vector size or unexpected exceptions in " + path.name)
        if not all(math.isfinite(value) and value > 0 for value in (elapsed, per_value, throughput)):
            raise RuntimeError("Nonpositive or nonfinite timing in " + path.name)
        if not math.isclose(per_value, elapsed / (iterations * values), rel_tol=1e-4):
            raise RuntimeError("Inconsistent ns_per_value in " + path.name)
        if not math.isclose(throughput, 1e9 / per_value, rel_tol=1e-4):
            raise RuntimeError("Inconsistent values_per_second in " + path.name)
        key = (width, method, trial)
        if key in seen:
            raise RuntimeError("Duplicate measurement in " + path.name)
        seen.add(key)
        trial_ids.add(trial)
        checksum = row["checksum"]
        if width in checksums and checksums[width] != checksum:
            raise RuntimeError("Decoded checksums differ across methods/trials at width {}".format(width))
        checksums[width] = checksum
    if trial_ids != set(range(trials)):
        raise RuntimeError("Trial identifiers are not a complete consecutive range in " + path.name)
    expected = {(width, method, trial) for width in range(53) for method in METHODS for trial in trial_ids}
    if seen != expected:
        raise RuntimeError("Missing width/method/trial combinations in " + path.name)
    return rows, checksums


def validate_run_manifest(path, checksums):
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != MANIFEST_FIELDS:
            raise RuntimeError("Unexpected input manifest schema in " + path.name)
        rows = list(reader)
    if len(rows) != 53:
        raise RuntimeError("Input manifest must contain exactly 53 widths")
    seen = set()
    for row in rows:
        if None in row or any(value is None or value == "" for value in row.values()):
            raise RuntimeError("Malformed input manifest row")
        try:
            width = int(row["bit_width"])
            actual_width = int(row["actual_bit_width"])
            values = int(row["values"])
            factor, exponent = int(row["factor"]), int(row["exponent"])
            base, exceptions = int(row["base"]), int(row["exception_count"])
        except (ValueError, TypeError) as error:
            raise RuntimeError("Invalid input manifest numeric field") from error
        if width not in range(53) or width in seen or actual_width != width:
            raise RuntimeError("Input manifest widths are incorrect or duplicated")
        if values != 1024 or (factor, exponent, base, exceptions) != (0, 0, 0, 0):
            raise RuntimeError("Unexpected input vector size, transform, base, or exceptions")
        if row["checksum"] != checksums[width]:
            raise RuntimeError("Input manifest and decoded result checksums differ")
        seen.add(width)


def write_merged(path, rows):
    fd, temporary = tempfile.mkstemp(prefix=".raw.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3, help="Separate sequential benchmark processes (default: 3)")
    parser.add_argument("--trials", type=int, default=7, help="Measured trials per width/method/process (default: 7)")
    parser.add_argument("--sample-ms", type=int, default=20, help="Target duration of one sample in milliseconds (1-1000)")
    parser.add_argument("--seed", type=int, default=2026, help="First process seed; incremented for each later process")
    parser.add_argument("--output-dir", default="results/local", help="New or empty result directory, relative to repository")
    parser.add_argument("--binary", default="build/alp_fusion_bench")
    parser.add_argument("--data-root", default="vendor/alp/data/generated")
    args = parser.parse_args(argv)
    if args.runs < 1 or not 1 <= args.trials <= 1000:
        parser.error("--runs must be positive and --trials must be in 1..1000")
    if not 1 <= args.sample_ms <= 1000:
        parser.error("--sample-ms must be in 1..1000")
    if args.seed < 1 or args.seed + args.runs - 1 > 2**64 - 1:
        parser.error("process seeds must be positive unsigned 64-bit integers")
    return args


def main(argv=None):
    args = parse_args(argv)
    directory = resolve_path(args.output_dir)
    binary = resolve_path(args.binary)
    data_root = resolve_path(args.data_root)
    try:
        if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
            raise RuntimeError("Output directory already exists and is not empty; choose a new --output-dir")
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "INCOMPLETE").open("x", encoding="utf-8") as stream:
            stream.write("Started " + utc_now() + "; do not treat this directory as a completed experiment.\n")
    except (OSError, RuntimeError) as error:
        print("ERROR: " + clean_text(error), file=sys.stderr)
        return 1

    metadata = {
        "schema_version": 1, "status": "running", "started_at_utc": utc_now(),
        "parameters": {"runs": args.runs, "trials": args.trials, "sample_ms": args.sample_ms,
                       "seed": args.seed, "seeds": list(range(args.seed, args.seed + args.runs)),
                       "binary": clean_text(binary), "data_root": clean_text(data_root),
                       "output_dir": clean_text(directory)},
        "measurement": {"timer": "std::chrono::steady_clock", "metric": "elapsed nanoseconds per value",
                        "cpu_cycles_measured": False, "vector_length": 1024, "bit_widths": list(range(53)),
                        "methods": sorted(METHODS), "processes_run_sequentially": True},
        "reproduction": {"target": "ALP Figure 5 lower panel", "extent": "partial reproduction",
                         "original_platform": "Intel Ice Lake", "original_metric": "tuples per CPU cycle",
                         "adaptation": "Portable kernels and elapsed-time throughput; the original CPU-cycle axis is not reproduced",
                         "nominal_frequency_conversion": False},
        "process_runs": [],
    }
    write_metadata(directory, metadata)
    try:
        metadata["vendor_alp"] = verify_vendor()
        metadata["repository"] = git_state(ROOT)
        metadata["inputs"] = input_manifest(data_root)
        if not binary.is_file() or not os.access(str(binary), os.X_OK):
            raise RuntimeError("Benchmark binary is missing or not executable: " + clean_text(binary))
        analysis = ROOT / "scripts" / "analyze.py"
        if not analysis.is_file():
            raise RuntimeError("Missing scripts/analyze.py")
        metadata["binary_sha256"] = sha256(binary)
        metadata["analysis_script_sha256"] = sha256(analysis)
        metadata["runner_sha256"] = sha256(Path(__file__))
        source_files = ([ROOT / "CMakeLists.txt"] + sorted((ROOT / "src").glob("*"))
                        + sorted(ROOT.glob("requirements*")))
        metadata["source_sha256"] = {command_path(path): sha256(path) for path in source_files if path.is_file()}
        metadata["environment"] = environment(binary)
        metadata["reproduction"]["actual_platform"] = {
            key: metadata["environment"][key] for key in ("cpu", "architecture", "os")
        }
        compile_commands = binary.parent / "compile_commands.json"
        if compile_commands.is_file():
            saved_commands = directory / "build_commands.json"
            commands = clean_json(json.loads(compile_commands.read_text(encoding="utf-8")))
            atomic_text(saved_commands, json.dumps(commands, indent=2, sort_keys=True) + "\n")
            metadata["build_commands"] = {"file": saved_commands.name, "sha256": sha256(saved_commands),
                                          "paths_normalized": True}
        else:
            metadata["build_commands"] = {"available": False, "reason": "compile_commands.json not found beside binary"}
        write_metadata(directory, metadata)
        all_rows = []
        expected_checksums = None
        for run_id in range(1, args.runs + 1):
            prefix = "run_{:03d}".format(run_id)
            output = directory / (prefix + ".csv")
            manifest = directory / (prefix + ".inputs.csv")
            command = [str(binary), "--data-dir", command_path(data_root),
                       "--output", command_path(output), "--manifest", command_path(manifest),
                       "--trials", str(args.trials), "--sample-ms", format(args.sample_ms, "g"),
                       "--run-id", str(run_id), "--seed", str(args.seed + run_id - 1)]
            print("Running process {}/{}...".format(run_id, args.runs), flush=True)
            record = run_logged(command, directory, prefix)
            record.update({"run_id": run_id, "seed": args.seed + run_id - 1,
                           "csv": output.name, "input_manifest": manifest.name})
            metadata["process_runs"].append(record)
            write_metadata(directory, metadata)
            if record["exit_code"] != 0:
                raise RuntimeError("Benchmark process {} failed; inspect {}".format(run_id, record["stderr_log"]))
            if not manifest.is_file() or not manifest.stat().st_size:
                raise RuntimeError("Benchmark did not produce its input manifest")
            rows, checksums = read_measurements(output, run_id, args.trials)
            validate_run_manifest(manifest, checksums)
            if expected_checksums is not None and checksums != expected_checksums:
                raise RuntimeError("Decoded checksums changed between benchmark processes")
            expected_checksums = checksums
            record["csv_sha256"] = sha256(output)
            record["input_manifest_sha256"] = sha256(manifest)
            record["validated_measurement_rows"] = len(rows)
            all_rows.extend(rows)
            write_metadata(directory, metadata)

        verify_vendor()
        if sha256(binary) != metadata["binary_sha256"] or input_manifest(data_root) != metadata["inputs"]:
            raise RuntimeError("Binary or input data changed during the experiment")
        if sha256(analysis) != metadata["analysis_script_sha256"]:
            raise RuntimeError("Analysis script changed during the experiment")
        raw = directory / "raw.csv"
        write_merged(raw, all_rows)
        metadata["raw_csv"] = {"file": raw.name, "sha256": sha256(raw), "measurement_rows": len(all_rows)}
        write_metadata(directory, metadata)
        analysis_command = [sys.executable, command_path(analysis), "--input", command_path(raw),
                            "--output-dir", command_path(directory)]
        metadata["analysis"] = run_logged(analysis_command, directory, "analysis")
        write_metadata(directory, metadata)
        if metadata["analysis"]["exit_code"] != 0:
            raise RuntimeError("Analysis failed; inspect analysis.stderr.log")
        metadata["analysis_outputs"] = {}
        for name in ANALYSIS_OUTPUTS:
            path = directory / name
            if not path.is_file() or not path.stat().st_size:
                raise RuntimeError("Analysis did not produce a nonempty " + name)
            metadata["analysis_outputs"][name] = {"sha256": sha256(path), "bytes": path.stat().st_size}
        if sha256(raw) != metadata["raw_csv"]["sha256"]:
            raise RuntimeError("Analysis modified raw measurements")
        metadata["status"] = "complete"
        metadata["finished_at_utc"] = utc_now()
        write_metadata(directory, metadata)
        atomic_text(directory / "COMPLETE", "Completed " + metadata["finished_at_utc"] + "\n")
        (directory / "INCOMPLETE").unlink()
        print("Completed experiment: " + clean_text(directory), flush=True)
        return 0
    except BaseException as error:
        metadata["status"] = "failed"
        metadata["finished_at_utc"] = utc_now()
        metadata["error"] = clean_text(error) or type(error).__name__
        try:
            write_metadata(directory, metadata)
            if (directory / "COMPLETE").exists():
                (directory / "COMPLETE").unlink()
        except OSError:
            pass
        print("ERROR: " + metadata["error"] + "; incomplete results retained in " + clean_text(directory), file=sys.stderr)
        return 130 if isinstance(error, KeyboardInterrupt) else 1


if __name__ == "__main__":
    sys.exit(main())
