"""
run_pipeline.py – End-to-end HPLC / GC-MS / FTIR multi-task modeling pipeline.

This is a corrected, source-aware orchestration file intended as a drop-in
replacement for the original monolithic pipeline script. It keeps the original
pipeline shape while fixing the real-data/source-selection issues:

Fixes implemented in this file
------------------------------
1. Selected sources are honored exactly; unselected HPLC/GCMS/FTIR sources are
   never silently generated and added to the feature matrix.
2. Real-data mode no longer falls back to dummy HPLC/GCMS data.
3. Real-data loading supports non-interactive directory/file loading.
4. Real-data sample alignment uses RealDataLoader.loaded_data correctly.
5. Run artifacts are saved regardless of whether ML or DL wins, and also when
   DL is skipped.
6. --safe-write can be disabled with --no-safe-write.
7. --figure-format docx is handled safely by generating PNG figures and then
   compiling them into a Word document, instead of asking matplotlib to save
   plots as .docx.
8. --dl-model is passed to train_dl when the installed training function accepts
   a compatible keyword.
9. --non-interactive avoids optimization/biodata/real-data prompts where a safe
   default or explicit CLI path is available.
10. --compare-sources runs the seven source combinations automatically instead
    of only printing manual instructions.

The file deliberately changes only run_pipeline.py. It expects the existing
project modules to provide MultiTaskDataset, training/evaluation functions,
visualization functions, and data-generation utilities.
"""

from __future__ import annotations

import argparse
import builtins
import contextlib
import copy
import getpass
import inspect
import io
import json
import os
import platform
import socket
import sys
import threading
import time
import warnings
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Ensure project root is on sys.path when running as a script
# ---------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# Optional/lightweight constants fallback
# ---------------------------------------------------------------------------
try:  # pragma: no cover - depends on full project installation
    from HPLC_GCMS_Fingerprint.data_generation.constants import (
        ASSAYS,
        HPLC_RT_CENTERS,
        MZ_BIN_CENTERS,
        PHYLA,
        SOLVENTS,
    )
except Exception:  # Allows --help / syntax validation without full project.
    ASSAYS = ["dpph", "frap"]
    SOLVENTS = ["ethanol", "methanol"]
    HPLC_RT_CENTERS = list(range(1, 26))
    MZ_BIN_CENTERS = list(range(1, 101))
    PHYLA = {}


SOURCE_ORDER = ("FTIR", "HPLC", "GCMS")
SOURCE_ALIASES = {
    "FTIR": "FTIR",
    "HPLC": "HPLC",
    "GCMS": "GCMS",
    "GC-MS": "GCMS",
    "GC_MS": "GCMS",
    "GC/MS": "GCMS",
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="HPLC/GC-MS/FTIR Multi-Task Pipeline")

    # Data/run controls
    p.add_argument("--reps", type=int, default=15, help="Replicates per species for dummy data.")
    p.add_argument("--output", type=str, default=None, help="Path for generated Excel workbook.")
    p.add_argument("--safe-write", dest="safe_write", action="store_true", default=True,
                   help="Back up existing output files before overwriting them. Default: on.")
    p.add_argument("--no-safe-write", dest="safe_write", action="store_false",
                   help="Disable output backup behavior.")
    p.add_argument("--representation", type=str, default="combined",
                   choices=["raw", "binned", "binary", "meta", "combined"],
                   help="Feature representation to use.")
    p.add_argument("--data-mode", type=str, default=None, choices=["dummy", "real"],
                   help="Non-interactive data mode. If omitted, prompts interactively.")
    p.add_argument("--selected-sources", type=str, default=None,
                   help="Comma-separated sources, e.g. FTIR,HPLC,GCMS.")
    p.add_argument("--non-interactive", action="store_true",
                   help="Skip remaining prompts and use safe defaults/CLI paths.")

    # Real data controls
    p.add_argument("--real-data-dir", type=str, default=None,
                   help="Directory containing real source files. Used non-interactively when possible.")
    p.add_argument("--ftir-file", type=str, default=None, help="Explicit FTIR CSV/XLSX file for real mode.")
    p.add_argument("--hplc-file", type=str, default=None, help="Explicit HPLC CSV/XLSX file for real mode.")
    p.add_argument("--gcms-file", type=str, default=None, help="Explicit GCMS CSV/XLSX file for real mode.")
    p.add_argument("--align-samples", action="store_true",
                   help="Align real-data samples across selected sources without prompting.")

    # Unknown-sample application/inference mode
    p.add_argument("--predict-unknown", action="store_true",
                   help=("After training, predict unknown sample profiles and suggest the "
                         "nearest phylum/genus plus antioxidant assay/solvent."))
    p.add_argument("--unknown-data-dir", type=str, default=None,
                   help="Directory containing unknown FTIR/HPLC/GCMS profile files.")
    p.add_argument("--unknown-ftir-file", type=str, default=None,
                   help="Unknown FTIR profile CSV/XLSX file. Labels are not required.")
    p.add_argument("--unknown-hplc-file", type=str, default=None,
                   help="Unknown HPLC profile CSV/XLSX file. Labels are not required.")
    p.add_argument("--unknown-gcms-file", type=str, default=None,
                   help="Unknown GCMS profile CSV/XLSX file. Labels are not required.")
    p.add_argument("--unknown-output", type=str, default=None,
                   help="Output CSV path for unknown-sample predictions.")
    p.add_argument("--top-k-matches", type=int, default=5,
                   help="Number of nearest reference samples to report for unknown matching.")

    # Biodata
    p.add_argument("--add-biodata", action="store_true",
                   help="Collect biodata. In non-interactive mode this only loads --biodata-file.")
    p.add_argument("--biodata-file", type=str, default=None,
                   help="Path to biodata JSON/CSV file to load non-interactively.")

    # Training
    p.add_argument("--epochs", type=int, default=200, help="DL training epochs.")
    p.add_argument("--batch-size", type=int, default=16, help="DL mini-batch size.")
    p.add_argument("--training-display", type=str, default="verbose", choices=["verbose", "progress"],
                   help="Training log style.")
    p.add_argument("--quiet-training", action="store_true",
                   help=("Mask verbose ML/DL training output in the terminal/CMD and show only "
                         "a compact progress/spinner line with elapsed time. Full pipeline "
                         "results still print after each training step."))
    p.add_argument("--step-display", type=str, default=None,
                   help="Per-step overrides, e.g. '5:progress,6:verbose'.")
    p.add_argument("--skip-dl", action="store_true", help="Skip PyTorch DL model.")

    # Model choices
    p.add_argument("--ml-clf", type=str, default="random_forest",
                   choices=["random_forest", "gradient_boosting", "svm", "knn", "logistic_regression"],
                   help="Classifier type for ML species/phylum heads.")
    p.add_argument("--ml-reg", type=str, default="gradient_boosting",
                   choices=["gradient_boosting", "random_forest", "ridge", "lasso", "svm", "knn"],
                   help="Regressor type for ML solvent/assay heads.")
    p.add_argument("--dl-model", type=str, default="mlp", choices=["mlp", "cnn"],
                   help="Deep-learning encoder architecture.")
    p.add_argument("--recommend-model", action="store_true",
                   help="Print data-driven model recommendation.")
    p.add_argument("--skip-optimization", action="store_true",
                   help="Skip hyperparameter optimization and use CLI/default settings.")
    p.add_argument("--nested-cv", action="store_true",
                   help="Run optional nested CV on training split.")
    p.add_argument("--publication-mode", action="store_true",
                   help="Enable nested CV, optimization, and complete metadata exports.")

    # Figures/artifacts
    p.add_argument("--figures-dir", type=str, default=None,
                   help="Figure output directory. Default: per-run artifacts folder.")
    p.add_argument("--skip-figures", action="store_true", help="Skip figure generation.")
    p.add_argument("--figure-format", type=str, default="png",
                   choices=["png", "jpg", "jpeg", "pdf", "svg", "docx"],
                   help=("Figure format. If docx is selected, PNG plots are generated "
                         "and compiled into figures_report.docx."))
    p.add_argument("--figures-docx", action="store_true",
                   help="Also compile generated raster figures into a Word document.")

    # Validation/comparison/logging
    p.add_argument("--validate-species", action="store_true",
                   help="Validate species names against NCBI taxonomy before running.")
    p.add_argument("--compare-sources", action="store_true",
                   help="Automatically run all seven source combinations.")
    p.add_argument("--runner-name", type=str, default="",
                   help="Optional name of the person running the pipeline.")
    p.add_argument("--logs-dir", type=str, default=str(PROJECT_ROOT / "output_logs"),
                   help="Root directory for per-run logs/artifacts.")
    p.add_argument("--ignore-known-warnings", action="store_true",
                   help="Suppress common non-critical warnings.")

    return p.parse_args()


# ---------------------------------------------------------------------------
# Small utility helpers
# ---------------------------------------------------------------------------
def normalize_source(source: str) -> str:
    cleaned = str(source).strip().upper().replace(" ", "_")
    cleaned = SOURCE_ALIASES.get(cleaned, SOURCE_ALIASES.get(cleaned.replace("_", "-"), cleaned))
    if cleaned not in SOURCE_ORDER:
        raise ValueError(f"Unsupported source '{source}'. Supported: {', '.join(SOURCE_ORDER)}")
    return cleaned


def parse_selected_sources(value: str | Iterable[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = [part.strip() for part in value.split(",") if part.strip()]
    else:
        raw = list(value)
    selected: list[str] = []
    for item in raw:
        source = normalize_source(item)
        if source not in selected:
            selected.append(source)
    return selected


def safe_slug(value: str, fallback: str = "unknown") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in value.strip())
    cleaned = cleaned.strip("_")
    return cleaned or fallback


def format_progress_bar(percent: float, width: int = 24) -> str:
    pct = max(0.0, min(100.0, float(percent)))
    filled = int(round((pct / 100.0) * width))
    return f"[{('#' * filled).ljust(width, '.')}] {pct:6.2f}%"


def format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class _QuietSink(io.TextIOBase):
    """Writable sink used to hide noisy model-library stdout/stderr."""

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        return None


@contextlib.contextmanager
def suppress_stdout_stderr(enabled: bool = True):
    """Suppress stdout/stderr inside a block when enabled."""
    if not enabled:
        yield
        return
    sink = _QuietSink()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        yield


@contextlib.contextmanager
def quiet_progress_section(label: str, enabled: bool = True):
    """Mask noisy output while displaying a compact elapsed-time progress line.

    The yielded callback accepts ``callback(percent, info_dict)``. If the wrapped
    training function does not call the callback, the user still sees a spinner
    and elapsed time until the task completes.
    """
    if not enabled:
        yield None
        return

    display_stream = sys.stdout  # usually TeeStream inside the run logger
    sink = _QuietSink()
    lock = threading.Lock()
    state: dict[str, Any] = {
        "done": False,
        "percent": None,
        "message": "running",
        "start": time.monotonic(),
        "spinner": 0,
    }
    spinner_chars = "|/-\\"

    def callback(percent: float | None = None, info: dict[str, Any] | None = None):
        payload = info or {}
        with lock:
            if percent is not None:
                try:
                    state["percent"] = max(0.0, min(100.0, float(percent)))
                except Exception:
                    pass
            if payload.get("message"):
                state["message"] = str(payload["message"])
            elif payload.get("stage"):
                state["message"] = str(payload["stage"])

    def render_line(final: bool = False) -> str:
        with lock:
            elapsed = format_elapsed(time.monotonic() - float(state["start"]))
            percent = 100.0 if final else state["percent"]
            message = "complete" if final else str(state["message"])
            if percent is None:
                spin = spinner_chars[int(state["spinner"]) % len(spinner_chars)]
                state["spinner"] = int(state["spinner"]) + 1
                progress = f"[{spin}]"
            else:
                progress = format_progress_bar(percent)
        return f"  {label:<34s} {progress} elapsed {elapsed}  {message}"

    def worker():
        while True:
            with lock:
                done = bool(state["done"])
            if done:
                break
            try:
                display_stream.write("\r" + render_line(final=False))
                display_stream.flush()
            except Exception:
                pass
            time.sleep(0.5)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            yield callback
    finally:
        with lock:
            state["done"] = True
        thread.join(timeout=1.0)
        try:
            display_stream.write("\r" + render_line(final=True) + "\n")
            display_stream.flush()
        except Exception:
            pass


def make_training_progress_callback(
    training_display: str,
    external_callback: Callable[[float, dict[str, Any]], None] | None = None,
):
    if training_display != "progress":
        return None

    def _callback(percent: float, info: dict[str, Any] | None = None):
        payload = info or {}
        if external_callback is not None:
            try:
                external_callback(percent, payload)
            except Exception:
                pass
            return
        message = payload.get("message", payload.get("stage", "training"))
        end = "\n" if float(percent) >= 100.0 else "\r"
        print(f"  [TRAIN] {format_progress_bar(percent)} {message}", end=end, flush=True)

    return _callback


class TeeStream:
    """Mirror text to console and a file stream."""

    def __init__(self, stream, file_handle):
        self.stream = stream
        self.file_handle = file_handle

    def write(self, text: str) -> int:
        self.stream.write(text)
        self.file_handle.write(text)
        return len(text)

    def flush(self) -> None:
        self.stream.flush()
        self.file_handle.flush()


@contextlib.contextmanager
def tee_print_and_streams(log_file_path: Path):
    """Capture stdout/stderr while keeping console output visible."""
    original_print = builtins.print
    log_file_path.parent.mkdir(parents=True, exist_ok=True)
    with log_file_path.open("w", encoding="utf-8") as log_fh:
        tee_stdout = TeeStream(sys.stdout, log_fh)
        tee_stderr = TeeStream(sys.stderr, log_fh)

        def tee_print(*args, **kwargs):
            original_print(*args, **kwargs)

        builtins.print = tee_print
        try:
            with contextlib.redirect_stdout(tee_stdout), contextlib.redirect_stderr(tee_stderr):
                yield
        finally:
            builtins.print = original_print


def to_json_safe(value: Any) -> Any:
    """Recursively convert dataframes/arrays/scalars to JSON-safe objects."""
    if isinstance(value, pd.DataFrame):
        return value.to_dict(orient="records")
    if isinstance(value, pd.Series):
        return value.to_list()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items() if k != "search_object"}
    if isinstance(value, (list, tuple)):
        return [to_json_safe(v) for v in value]
    return value


def configure_warning_filters(ignore_known_warnings: bool) -> None:
    if not ignore_known_warnings:
        return
    warnings.filterwarnings("ignore", category=FutureWarning)
    warnings.filterwarnings("ignore", category=UserWarning)


def collect_runtime_metadata(args: argparse.Namespace, runner_name: str) -> dict[str, Any]:
    return {
        "runner_name": runner_name,
        "host": socket.gethostname(),
        "platform": platform.platform(),
        "python_version": sys.version,
        "working_directory": os.getcwd(),
        "process_id": os.getpid(),
        "cli_args": vars(args),
        "start_time_iso": datetime.now().isoformat(),
    }


def call_with_supported_kwargs(func: Callable, /, *args, **kwargs):
    """Call func with only kwargs supported by its signature.

    This keeps run_pipeline.py compatible with older/newer project functions.
    """
    try:
        sig = inspect.signature(func)
    except Exception:
        return func(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return func(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return func(*args, **filtered)


# ---------------------------------------------------------------------------
# Run context and data containers
# ---------------------------------------------------------------------------
@dataclass
class RunContext:
    runner_name: str
    runner_slug: str
    run_ts: str
    run_root: Path
    output_path: Path
    log_file_path: Path
    runtime_metadata: dict[str, Any]


@dataclass
class SourceData:
    hplc_df: pd.DataFrame | None = None
    gcms_df: pd.DataFrame | None = None
    ftir_df: pd.DataFrame | None = None

    def as_dict(self) -> dict[str, pd.DataFrame | None]:
        return {"HPLC": self.hplc_df, "GCMS": self.gcms_df, "FTIR": self.ftir_df}

    def loaded_sources(self) -> list[str]:
        return [source for source, df in self.as_dict().items() if df is not None]

    def enforce_selected_only(self, selected_sources: list[str]) -> "SourceData":
        selected = set(selected_sources)
        return SourceData(
            hplc_df=self.hplc_df if "HPLC" in selected else None,
            gcms_df=self.gcms_df if "GCMS" in selected else None,
            ftir_df=self.ftir_df if "FTIR" in selected else None,
        )


def initialize_run(args: argparse.Namespace) -> RunContext:
    runner_name = args.runner_name.strip() or getpass.getuser()
    runner_slug = safe_slug(runner_name, fallback="runner")
    run_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    date_folder = datetime.now().strftime("%Y-%m-%d")
    run_root = Path(args.logs_dir) / date_folder / runner_slug / f"run_{run_ts}"
    run_root.mkdir(parents=True, exist_ok=True)

    output_path = Path(args.output) if args.output else run_root / "data" / "fingerprint_data.xlsx"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    runtime_metadata = collect_runtime_metadata(args, runner_name)
    (run_root / "runtime_metadata.json").write_text(
        json.dumps(to_json_safe(runtime_metadata), indent=2), encoding="utf-8"
    )

    return RunContext(
        runner_name=runner_name,
        runner_slug=runner_slug,
        run_ts=run_ts,
        run_root=run_root,
        output_path=output_path,
        log_file_path=run_root / "test_output.log",
        runtime_metadata=runtime_metadata,
    )


def backup_if_exists(path: Path, run_root: Path, safe_write: bool) -> None:
    if not path.exists() or not safe_write:
        return
    backups = run_root / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backups / f"{path.name}.{ts}.bak"
    try:
        path.rename(dest)
        print(f"[SAFE-WRITE] Existing file moved to backup: {dest}")
    except Exception as exc:
        print(f"[WARN] Could not backup {path} before overwrite: {exc}")


# ---------------------------------------------------------------------------
# Selection / biodata / template helpers
# ---------------------------------------------------------------------------
def select_data_mode(args: argparse.Namespace) -> str:
    if args.data_mode:
        print(f"[AUTO] Using data mode from CLI: {args.data_mode}")
        return args.data_mode
    if args.non_interactive:
        print("[AUTO] --non-interactive set and --data-mode omitted; defaulting to dummy.")
        return "dummy"

    try:
        from HPLC_GCMS_Fingerprint.modules.sample_data_generator import SampleDataGenerator
        return SampleDataGenerator().ask_data_mode()
    except Exception:
        while True:
            mode = input("Select data mode (dummy/real): ").strip().lower()
            if mode in {"dummy", "real"}:
                return mode
            print("Please enter 'dummy' or 'real'.")


def select_sources(args: argparse.Namespace) -> list[str]:
    if args.selected_sources:
        selected = parse_selected_sources(args.selected_sources)
        print(f"[AUTO] Using selected sources from CLI: {', '.join(selected)}")
        return selected
    if args.non_interactive:
        print("[AUTO] --non-interactive set and --selected-sources omitted; defaulting to HPLC,GCMS.")
        return ["HPLC", "GCMS"]

    try:
        from HPLC_GCMS_Fingerprint.modules.data_input_validator import DataSourceSelector
        source_selector = DataSourceSelector()
        source_selector.print_welcome()
        selected = [normalize_source(s) for s in source_selector.ask_source_selection()]
        print(f"\n[OK] Selected sources: {', '.join(selected)}")
        return selected
    except Exception:
        print("\nAvailable Data Sources:")
        print("  1. FTIR")
        print("  2. HPLC")
        print("  3. GCMS")
        menu = {"1": "FTIR", "2": "HPLC", "3": "GCMS"}
        while True:
            raw = input("Enter source numbers comma-separated, e.g. 1,2,3: ").strip()
            try:
                selected = [menu[token.strip()] for token in raw.split(",") if token.strip()]
                selected = parse_selected_sources(selected)
                if selected:
                    print(f"\n[OK] Selected sources: {', '.join(selected)}")
                    return selected
            except Exception:
                pass
            print("Please enter valid numbers from 1, 2, 3.")


def load_biodata(args: argparse.Namespace, output_path: Path) -> Any | None:
    if args.biodata_file:
        bf = Path(args.biodata_file)
        if not bf.exists():
            print(f"[WARN] Biodata file not found: {bf}")
            return None
        try:
            if bf.suffix.lower() in {".json", ".jsonl"}:
                biodata = json.loads(bf.read_text(encoding="utf-8"))
            elif bf.suffix.lower() in {".csv", ".tsv"}:
                sep = "\t" if bf.suffix.lower() == ".tsv" else ","
                biodata = pd.read_csv(bf, sep=sep).to_dict(orient="records")
            else:
                biodata = json.loads(bf.read_text(encoding="utf-8"))
            print(f"[AUTO] Loaded biodata from: {bf}")
            return biodata
        except Exception as exc:
            print(f"[WARN] Could not load biodata file {bf}: {exc}")
            return None

    if args.non_interactive or not args.add_biodata:
        print("\n[Skipping biodata collection]")
        return None

    try:
        from HPLC_GCMS_Fingerprint.modules.biodata_collector import BiodataCollector
    except Exception as exc:
        print(f"[WARN] BiodataCollector unavailable: {exc}")
        return None

    add_biodata = "y" if args.add_biodata else input(
        "\nWould you like to add sample metadata and growth conditions? (y/n): "
    ).strip().lower()
    if add_biodata not in {"y", "yes"}:
        print("\n[Skipping biodata collection]")
        return None

    collector = BiodataCollector(output_dir=output_path.parent / "biodata")
    collector.print_welcome()
    if input("\nCollect experiment metadata? (y/n, default: y): ").strip().lower() != "n":
        collector.collect_experiment_metadata()
    if input("\nCollect growth conditions? (y/n, default: y): ").strip().lower() != "n":
        collector.collect_growth_conditions()
    if input("\nCollect medium and nutrient information? (y/n, default: y): ").strip().lower() != "n":
        collector.collect_medium_and_nutrients()
    if input("\nCollect environmental conditions? (y/n, default: y): ").strip().lower() != "n":
        collector.collect_environmental_conditions()
    if input("\nSave biodata to file? (y/n, default: y): ").strip().lower() != "n":
        collector.save_biodata(format="json")
        print(f"[OK] Biodata saved to: {collector.output_dir}")
    print("\n[OK] Biodata collection complete")
    return collector.biodata


def write_templates(output_path: Path) -> None:
    templates_dir = output_path.parent / "source_templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    try:
        from HPLC_GCMS_Fingerprint.data_generation import generate_gcms, generate_hplc
        from HPLC_GCMS_Fingerprint.modules.sample_data_generator import SampleDataGenerator

        generate_hplc(n_replicates=1, random_seed=101).to_csv(templates_dir / "template_hplc.csv", index=False)
        generate_gcms(n_replicates=1, random_seed=102).to_csv(templates_dir / "template_gcms.csv", index=False)

        ftir_df = SampleDataGenerator().generate_ftir_data(n_samples=1)
        for solvent in SOLVENTS:
            ftir_df.setdefault(f"activity_{solvent}", 0.0) if hasattr(ftir_df, "setdefault") else None
            if f"activity_{solvent}" not in ftir_df.columns:
                ftir_df[f"activity_{solvent}"] = 0.0
            for assay in ASSAYS:
                if f"{assay}_{solvent}" not in ftir_df.columns:
                    ftir_df[f"{assay}_{solvent}"] = 0.0
        ftir_df.to_csv(templates_dir / "template_ftir.csv", index=False)
    except Exception as exc:
        print(f"  [WARN] Could not write data templates: {exc}")

    (templates_dir / "README.txt").write_text(
        "Templates for FTIR, HPLC, and GCMS real-data input files.\n\n"
        "Required metadata columns: sample_id, species, phylum, replicate.\n"
        "FTIR feature columns: wn_*\n"
        "HPLC feature columns: intensity_RT_*\n"
        "GCMS feature columns: intensity_mz_*\n"
        "Optional target columns: activity_<solvent>, <assay>_<solvent>.\n",
        encoding="utf-8",
    )
    print(f"  Example data templates written to: {templates_dir}")


# ---------------------------------------------------------------------------
# Data loading/generation
# ---------------------------------------------------------------------------
def generate_dummy_sources(args: argparse.Namespace, selected_sources: list[str], source_artifacts_dir: Path) -> SourceData:
    """Generate dummy data only for selected sources. No hidden fallbacks."""
    from HPLC_GCMS_Fingerprint.data_generation import generate_gcms, generate_hplc
    from HPLC_GCMS_Fingerprint.modules.sample_data_generator import SampleDataGenerator

    source_artifacts_dir.mkdir(parents=True, exist_ok=True)
    data_gen = SampleDataGenerator()
    out = SourceData()

    print(f"\n[Dummy Data Mode] Generating data for exactly: {', '.join(selected_sources)}")

    if "FTIR" in selected_sources:
        n_samples = args.reps * len(getattr(data_gen, "algae_species", [None] * 6))
        out.ftir_df = data_gen.generate_ftir_data(n_samples=n_samples)
        rng = np.random.default_rng(123)
        if not any(str(col).startswith("activity_") for col in out.ftir_df.columns):
            for solvent in SOLVENTS:
                out.ftir_df[f"activity_{solvent}"] = rng.uniform(0, 100, size=len(out.ftir_df))
                for assay in ASSAYS:
                    out.ftir_df[f"{assay}_{solvent}"] = rng.uniform(0, 100, size=len(out.ftir_df))
        out.ftir_df.to_csv(source_artifacts_dir / "ftir_dummy_data.csv", index=False)
        print(f"  FTIR samples generated: {len(out.ftir_df)}")

    if "HPLC" in selected_sources:
        out.hplc_df = generate_hplc(n_replicates=args.reps, random_seed=42)
        out.hplc_df.to_csv(source_artifacts_dir / "hplc_dummy_data.csv", index=False)
        print(f"  HPLC samples generated: {len(out.hplc_df)}")

    if "GCMS" in selected_sources:
        out.gcms_df = generate_gcms(n_replicates=args.reps, random_seed=43)
        out.gcms_df.to_csv(source_artifacts_dir / "gcms_dummy_data.csv", index=False)
        print(f"  GC-MS samples generated: {len(out.gcms_df)}")

    out = out.enforce_selected_only(selected_sources)
    print(f"\n[OK] Generated data for {len(out.loaded_sources())} selected source(s)")
    return out


def explicit_real_file_mapping(args: argparse.Namespace, selected_sources: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if "FTIR" in selected_sources and args.ftir_file:
        mapping["FTIR"] = args.ftir_file
    if "HPLC" in selected_sources and args.hplc_file:
        mapping["HPLC"] = args.hplc_file
    if "GCMS" in selected_sources and args.gcms_file:
        mapping["GCMS"] = args.gcms_file
    return mapping


def load_real_sources(args: argparse.Namespace, selected_sources: list[str], source_artifacts_dir: Path) -> SourceData:
    """Load real source data. Never generates dummy fallbacks."""
    from HPLC_GCMS_Fingerprint.modules.real_data_loader import RealDataLoader, prompt_for_real_data

    print(f"\n[Real Data Mode] Loading data for exactly: {', '.join(selected_sources)}")
    source_artifacts_dir.mkdir(parents=True, exist_ok=True)

    loader = RealDataLoader(selected_sources)
    mapping = explicit_real_file_mapping(args, selected_sources)

    if set(mapping) == set(selected_sources):
        print("[AUTO] Loading real data from explicit --ftir-file/--hplc-file/--gcms-file paths")
        real_data = loader.load_from_files(mapping)
        if args.align_samples and len([v for v in real_data.values() if v is not None]) > 1:
            real_data = loader.align_samples()
    elif args.real_data_dir and (args.non_interactive or mapping):
        if mapping:
            missing = sorted(set(selected_sources) - set(mapping))
            raise SystemExit(
                "[ERROR] In non-interactive real mode, either provide all selected explicit files "
                f"or omit explicit files. Missing explicit file(s) for: {', '.join(missing)}"
            )
        print(f"[AUTO] Loading real data from directory: {args.real_data_dir}")
        real_data = loader.load_from_directory(args.real_data_dir)
        if args.align_samples and len([v for v in real_data.values() if v is not None]) > 1:
            real_data = loader.align_samples()
    elif args.non_interactive:
        raise SystemExit(
            "[ERROR] --data-mode real with --non-interactive requires --real-data-dir "
            "or explicit --ftir-file/--hplc-file/--gcms-file paths for all selected sources."
        )
    else:
        # Interactive helper may ask whether to align. It returns a data mapping.
        real_data = prompt_for_real_data(selected_sources, default_data_dir=args.real_data_dir)
        # If caller explicitly requested alignment, align safely using loaded_data, not loader.data.
        if args.align_samples and len([v for v in real_data.values() if v is not None]) > 1:
            loader.loaded_data = {source: real_data.get(source) for source in loader.selected_sources}
            real_data = loader.align_samples()

    out = SourceData(
        hplc_df=real_data.get("HPLC") if "HPLC" in selected_sources else None,
        gcms_df=real_data.get("GCMS") if "GCMS" in selected_sources else None,
        ftir_df=real_data.get("FTIR") if "FTIR" in selected_sources else None,
    ).enforce_selected_only(selected_sources)

    if not out.loaded_sources():
        raise SystemExit("[ERROR] No selected real data sources were loaded.")

    # Persist exact loaded inputs for reproducibility.
    if out.hplc_df is not None:
        out.hplc_df.to_csv(source_artifacts_dir / "hplc_real_data.csv", index=False)
    if out.gcms_df is not None:
        out.gcms_df.to_csv(source_artifacts_dir / "gcms_real_data.csv", index=False)
    if out.ftir_df is not None:
        out.ftir_df.to_csv(source_artifacts_dir / "ftir_real_data.csv", index=False)

    print(f"\n[OK] Loaded {len(out.loaded_sources())} selected real source(s)")
    for source, df in out.as_dict().items():
        if df is not None:
            print(f"  {source}: {len(df)} samples, {len(df.columns)} columns")
    return out


def export_dummy_workbook_if_possible(source_data: SourceData, output_path: Path) -> None:
    """Export dummy workbook if the legacy exporter can support the loaded sources."""
    try:
        from HPLC_GCMS_Fingerprint.data_generation import export_to_excel
    except Exception as exc:
        print(f"  [WARN] export_to_excel unavailable: {exc}")
        return

    # Legacy exporter usually expects HPLC and GCMS. Do not generate fallbacks;
    # simply skip workbook export if required sheets are absent.
    if source_data.hplc_df is None or source_data.gcms_df is None:
        print("  [INFO] Skipping legacy Excel export because HPLC and GCMS are not both selected.")
        return
    export_to_excel(source_data.hplc_df, source_data.gcms_df, output_path=output_path)
    print(f"  Workbook exported: {output_path}")


# ---------------------------------------------------------------------------
# Unknown-sample application mode
# ---------------------------------------------------------------------------
def source_feature_prefix(source: str) -> str:
    source = normalize_source(source)
    return {"FTIR": "wn_", "HPLC": "intensity_RT_", "GCMS": "intensity_mz_"}[source]


def source_dataframe(source_data: SourceData, source: str) -> pd.DataFrame | None:
    source = normalize_source(source)
    return {"FTIR": source_data.ftir_df, "HPLC": source_data.hplc_df, "GCMS": source_data.gcms_df}[source]


def source_feature_columns(df: pd.DataFrame | None, source: str) -> list[str]:
    if df is None:
        return []
    prefix = source_feature_prefix(source)
    return [str(col) for col in df.columns if str(col).startswith(prefix)]


def read_profile_table(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix in {".xlsx", ".xlsm", ".xls"}:
        return pd.read_excel(path)
    raise ValueError(f"Unsupported profile file extension: {path}. Use .csv or .xlsx.")


def discover_profile_file(data_dir: Path, source: str) -> Path | None:
    source = normalize_source(source)
    keywords = {
        "FTIR": ("ftir", "infrared", "wavenumber", "spectral"),
        "HPLC": ("hplc", "lc", "retention", "rt"),
        "GCMS": ("gcms", "gc-ms", "gc_ms", "gc ms", "mass", "mz"),
    }[source]
    files = sorted(
        path for path in data_dir.glob("*")
        if path.is_file() and path.suffix.lower() in {".csv", ".xlsx", ".xlsm", ".xls"}
    )
    matches = [path for path in files if any(key in path.name.lower() for key in keywords)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(path.name for path in matches)
        raise ValueError(f"Multiple unknown {source} files found: {names}. Use --unknown-{source.lower()}-file.")
    return None


def prepare_unknown_profile_df(path: Path, source: str) -> pd.DataFrame:
    df = read_profile_table(path).copy()
    df.columns = [str(col).strip() for col in df.columns]
    feature_cols = source_feature_columns(df, source)
    if not feature_cols:
        raise ValueError(
            f"No {source} feature columns found in {path}. Expected columns starting with "
            f"'{source_feature_prefix(source)}'."
        )
    if "sample_id" not in df.columns:
        df.insert(0, "sample_id", [f"UNK_{i + 1:03d}" for i in range(len(df))])
    df["sample_id"] = df["sample_id"].astype(str).str.strip()
    for col in feature_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.reset_index(drop=True)


def load_unknown_profiles(args: argparse.Namespace, training_selected_sources: list[str]) -> SourceData:
    """Load unknown profiles without requiring labels/targets.

    Unknown files may contain only sample_id and the source-specific fingerprint
    features. species/phylum/replicate/activity columns are optional and ignored
    for inference.
    """
    paths: dict[str, Path] = {}
    explicit = {
        "FTIR": args.unknown_ftir_file,
        "HPLC": args.unknown_hplc_file,
        "GCMS": args.unknown_gcms_file,
    }
    for source, value in explicit.items():
        if value:
            paths[source] = Path(value).expanduser().resolve()

    if args.unknown_data_dir:
        data_dir = Path(args.unknown_data_dir).expanduser().resolve()
        if not data_dir.exists() or not data_dir.is_dir():
            raise ValueError(f"Unknown data directory does not exist: {data_dir}")
        for source in SOURCE_ORDER:
            if source not in paths:
                discovered = discover_profile_file(data_dir, source)
                if discovered is not None:
                    paths[source] = discovered

    # Keep only unknown sources that were part of the model's training feature set.
    ignored = sorted(set(paths) - set(training_selected_sources))
    if ignored:
        print(
            "  [INFO] Ignoring unknown source file(s) not present in trained model: "
            + ", ".join(ignored)
        )
    paths = {source: path for source, path in paths.items() if source in training_selected_sources}
    if not paths:
        raise ValueError(
            "No unknown profile files were provided/found for the trained source set. "
            "Use --unknown-data-dir or --unknown-ftir-file/--unknown-hplc-file/--unknown-gcms-file."
        )

    out = SourceData()
    for source, path in paths.items():
        if not path.exists():
            raise ValueError(f"Unknown {source} file not found: {path}")
        df = prepare_unknown_profile_df(path, source)
        if source == "FTIR":
            out.ftir_df = df
        elif source == "HPLC":
            out.hplc_df = df
        elif source == "GCMS":
            out.gcms_df = df
        print(f"  Unknown {source}: {len(df)} sample(s), {len(source_feature_columns(df, source))} feature(s) from {path}")
    return out


def union_unknown_sample_ids(unknown_data: SourceData) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for source in SOURCE_ORDER:
        df = source_dataframe(unknown_data, source)
        if df is None or "sample_id" not in df.columns:
            continue
        for sample_id in df["sample_id"].astype(str):
            if sample_id not in seen:
                seen.add(sample_id)
                ids.append(sample_id)
    return ids


def build_unknown_feature_matrix(
    *,
    unknown_data: SourceData,
    training_source_data: SourceData,
    selected_sources: list[str],
    dataset,
) -> tuple[np.ndarray, list[str], list[str]]:
    """Build an unknown feature matrix compatible with the trained dataset.

    The best case is when the dataset exposes feature_names or uses raw source
    columns. If the project's MultiTaskDataset uses additional engineered
    features without a public transform method, the function safely pads/truncates
    with training medians and emits a warning note.
    """
    sample_ids = union_unknown_sample_ids(unknown_data)
    if not sample_ids:
        raise ValueError("Unknown profile files contain no samples.")

    notes: list[str] = []
    raw_keys: list[tuple[str, str]] = []
    train_medians: dict[tuple[str, str], float] = {}
    for source in selected_sources:
        train_df = source_dataframe(training_source_data, source)
        if train_df is None:
            continue
        for col in source_feature_columns(train_df, source):
            key = (source, col)
            raw_keys.append(key)
            vals = pd.to_numeric(train_df[col], errors="coerce")
            median = float(vals.median()) if not vals.dropna().empty else 0.0
            train_medians[key] = median

    raw_matrix = np.zeros((len(sample_ids), len(raw_keys)), dtype=float)
    for j, (source, col) in enumerate(raw_keys):
        default = train_medians.get((source, col), 0.0)
        unknown_df = source_dataframe(unknown_data, source)
        if unknown_df is None or col not in unknown_df.columns:
            raw_matrix[:, j] = default
            continue
        indexed = unknown_df.set_index(unknown_df["sample_id"].astype(str), drop=False)
        for i, sample_id in enumerate(sample_ids):
            if sample_id in indexed.index:
                value = pd.to_numeric(pd.Series([indexed.loc[sample_id, col]]), errors="coerce").iloc[0]
                raw_matrix[i, j] = default if pd.isna(value) else float(value)
            else:
                raw_matrix[i, j] = default

    n_model_features = int(dataset.X.shape[1])
    dataset_medians = np.nanmedian(np.asarray(dataset.X, dtype=float), axis=0)
    dataset_medians = np.where(np.isfinite(dataset_medians), dataset_medians, 0.0)

    # Case 1: raw selected source features match the trained model dimensions.
    if raw_matrix.shape[1] == n_model_features:
        return raw_matrix, sample_ids, notes

    # Case 2: dataset exposes names; align by feature name where possible.
    feature_names = getattr(dataset, "feature_names", None)
    if feature_names is not None and len(feature_names) == n_model_features:
        name_to_raw_col = {col: idx for idx, (_source, col) in enumerate(raw_keys)}
        name_to_source_col = {f"{source}::{col}": idx for idx, (source, col) in enumerate(raw_keys)}
        X = np.tile(dataset_medians, (len(sample_ids), 1))
        matched = 0
        for out_idx, name in enumerate(map(str, feature_names)):
            raw_idx = name_to_raw_col.get(name)
            if raw_idx is None:
                raw_idx = name_to_source_col.get(name)
            if raw_idx is not None:
                X[:, out_idx] = raw_matrix[:, raw_idx]
                matched += 1
        if matched:
            if matched < n_model_features:
                notes.append(
                    f"Aligned {matched}/{n_model_features} model features by name; remaining features filled with training medians."
                )
            return X, sample_ids, notes

    # Case 3: conservative fallback. This permits application-style use even if
    # engineered features are not publicly transformable, but the output should be
    # interpreted as approximate.
    X = np.tile(dataset_medians, (len(sample_ids), 1))
    n_copy = min(raw_matrix.shape[1], n_model_features)
    if n_copy:
        X[:, :n_copy] = raw_matrix[:, :n_copy]
    notes.append(
        "Unknown feature transformation used positional fallback because the trained dataset "
        "does not expose a compatible unknown-sample transform/feature_names. For best inference, "
        "train with --representation raw or add a project-level transform_unknown_sources method."
    )
    return X, sample_ids, notes


def label_from_prediction(value: Any, names: Iterable[str]) -> str:
    names_list = list(names)
    try:
        if isinstance(value, (np.integer, int)) and 0 <= int(value) < len(names_list):
            return str(names_list[int(value)])
        if isinstance(value, (np.floating, float)) and float(value).is_integer() and 0 <= int(value) < len(names_list):
            return str(names_list[int(value)])
    except Exception:
        pass
    return str(value)


def genus_from_species_label(species_label: str) -> str:
    label = str(species_label).strip()
    if not label:
        return "Unknown"
    return label.replace("_", " ").split()[0]


def majority_label(labels: list[str]) -> tuple[str, float]:
    from collections import Counter
    if not labels:
        return "Unknown", 0.0
    counts = Counter(labels)
    label, count = counts.most_common(1)[0]
    return label, count / len(labels)


def fallback_antioxidant_recommendation(preds: Mapping[str, Any], row_idx: int, dataset) -> dict[str, Any]:
    solvent_names = list(getattr(dataset, "solvent_names", []))
    assay_names = list(getattr(dataset, "assay_names", []))
    solvent_scores = np.asarray(preds.get("pred_solvents", [[]])[row_idx], dtype=float)
    assay_scores = np.asarray(preds.get("pred_assays", [[]])[row_idx], dtype=float)
    best_solvent = solvent_names[int(np.nanargmax(solvent_scores))] if len(solvent_scores) and solvent_names else "Unknown"
    best_assay = assay_names[int(np.nanargmax(assay_scores))] if len(assay_scores) and assay_names else "Unknown"
    return {
        "best_solvent": best_solvent,
        "best_assay": best_assay,
        "solvent_activities": {name: float(solvent_scores[i]) for i, name in enumerate(solvent_names[: len(solvent_scores)])},
        "assay_performances": {name: float(assay_scores[i]) for i, name in enumerate(assay_names[: len(assay_scores)])},
    }


def prompt_for_unknown_prediction_args(
    args: argparse.Namespace,
    selected_sources: list[str],
) -> argparse.Namespace | None:
    """Interactively ask, at the end of training, whether to analyse unknown data.

    This is intentionally separate from --predict-unknown so normal CLI/batch
    runs can stay non-interactive, while application-style runs can ask for an
    unknown FTIR/HPLC/GCMS profile after the trained model is ready.
    """
    print("\n" + "=" * 60)
    print("  Unknown Sample Prediction")
    print("=" * 60)
    print(
        "  You can now provide unknown profile file(s) for any trained source: "
        + ", ".join(selected_sources)
    )
    print("  Unknown files only need sample_id and feature columns; labels are optional.")
    print("  Tip: train with FTIR,HPLC,GCMS if you want to accept any single unknown profile type.\n")

    answer = input("Analyse unknown sample profile(s) now? (y/n, default: n): ").strip().lower()
    if answer not in {"y", "yes"}:
        print("  [Skipping unknown-sample prediction]")
        return None

    prompted = copy.deepcopy(args)
    prompted.predict_unknown = True

    folder = input(
        "\nEnter a folder containing unknown FTIR/HPLC/GCMS files, "
        "or press Enter to provide individual file paths: "
    ).strip()
    if folder:
        prompted.unknown_data_dir = folder
    else:
        # Reset explicit unknown files so a previous CLI/default value does not
        # accidentally carry into the interactive end-of-run prompt.
        prompted.unknown_ftir_file = None
        prompted.unknown_hplc_file = None
        prompted.unknown_gcms_file = None
        any_file = False
        for source in selected_sources:
            value = input(f"  Enter unknown {source} file path, or press Enter if not available: ").strip()
            if not value:
                continue
            any_file = True
            if source == "FTIR":
                prompted.unknown_ftir_file = value
            elif source == "HPLC":
                prompted.unknown_hplc_file = value
            elif source == "GCMS":
                prompted.unknown_gcms_file = value
        if not any_file:
            print("  [No unknown files provided; skipping unknown-sample prediction]")
            return None

    top_k = input(f"\nNumber of nearest matches to report (default: {args.top_k_matches}): ").strip()
    if top_k:
        try:
            prompted.top_k_matches = max(1, int(top_k))
        except ValueError:
            print(f"  [WARN] Invalid top-k value '{top_k}', using {args.top_k_matches}.")

    output = input("Optional output CSV path, or press Enter for run folder default: ").strip()
    if output:
        prompted.unknown_output = output

    return prompted


def run_unknown_prediction_app(
    *,
    args: argparse.Namespace,
    training_source_data: SourceData,
    selected_sources: list[str],
    dataset,
    ml_model,
    run_root: Path,
) -> dict[str, Any]:
    """Application-style inference for unknown FTIR/HPLC/GCMS profiles."""
    from sklearn.neighbors import NearestNeighbors
    from sklearn.preprocessing import StandardScaler

    try:
        from HPLC_GCMS_Fingerprint.evaluation import recommend
    except Exception:
        recommend = None

    print("\n" + "=" * 60)
    print("  Step 8b – Unknown Sample Matching & Antioxidant Test Suggestion")
    print("=" * 60)

    unknown_data = load_unknown_profiles(args, selected_sources)
    X_unknown, sample_ids, notes = build_unknown_feature_matrix(
        unknown_data=unknown_data,
        training_source_data=training_source_data,
        selected_sources=selected_sources,
        dataset=dataset,
    )
    for note in notes:
        print(f"  [NOTE] {note}")

    preds = ml_model.predict(X_unknown)
    scaler = StandardScaler()
    X_ref = np.asarray(dataset.X, dtype=float)
    X_ref_scaled = scaler.fit_transform(X_ref)
    X_unknown_scaled = scaler.transform(X_unknown)
    k = max(1, min(int(args.top_k_matches), len(X_ref)))
    nn = NearestNeighbors(n_neighbors=k, metric="euclidean")
    nn.fit(X_ref_scaled)
    distances, indices = nn.kneighbors(X_unknown_scaled)

    species_names = list(getattr(dataset, "species_names", []))
    phylum_names = list(getattr(dataset, "phylum_names", []))
    rows: list[dict[str, Any]] = []
    detailed: list[dict[str, Any]] = []

    for i, sample_id in enumerate(sample_ids):
        pred_species = label_from_prediction(preds.get("pred_species", ["Unknown"])[i], species_names)
        pred_phylum = label_from_prediction(preds.get("pred_phylum", ["Unknown"])[i], phylum_names)
        pred_genus = genus_from_species_label(pred_species)

        neighbor_payload: list[dict[str, Any]] = []
        neighbor_phyla: list[str] = []
        neighbor_genera: list[str] = []
        for rank, (dist, idx) in enumerate(zip(distances[i], indices[i]), start=1):
            ref_species = label_from_prediction(dataset.species[idx], species_names)
            ref_phylum = label_from_prediction(dataset.phylum[idx], phylum_names)
            ref_genus = genus_from_species_label(ref_species)
            similarity = 1.0 / (1.0 + float(dist))
            neighbor_phyla.append(ref_phylum)
            neighbor_genera.append(ref_genus)
            neighbor_payload.append({
                "rank": rank,
                "reference_index": int(idx),
                "distance": float(dist),
                "similarity": similarity,
                "species": ref_species,
                "genus": ref_genus,
                "phylum": ref_phylum,
            })

        nearest_phylum, phylum_vote_fraction = majority_label(neighbor_phyla)
        nearest_genus, genus_vote_fraction = majority_label(neighbor_genera)

        if recommend is not None:
            try:
                rec = recommend(
                    ml_model,
                    X_unknown[i],
                    solvent_names=dataset.solvent_names,
                    assay_names=dataset.assay_names,
                    species_names=dataset.species_names,
                    phylum_names=dataset.phylum_names,
                    is_dl=False,
                )
            except Exception:
                rec = fallback_antioxidant_recommendation(preds, i, dataset)
        else:
            rec = fallback_antioxidant_recommendation(preds, i, dataset)

        assay_scores = rec.get("assay_performances", {}) or {}
        solvent_scores = rec.get("solvent_activities", {}) or {}
        top_assays = sorted(assay_scores.items(), key=lambda kv: kv[1], reverse=True)[:3]
        top_solvents = sorted(solvent_scores.items(), key=lambda kv: kv[1], reverse=True)[:3]

        row = {
            "sample_id": sample_id,
            "available_unknown_sources": "+".join(unknown_data.loaded_sources()),
            "model_predicted_phylum": pred_phylum,
            "model_predicted_genus": pred_genus,
            "model_predicted_species_or_nearest_species": pred_species,
            "nearest_neighbor_phylum": nearest_phylum,
            "nearest_neighbor_phylum_vote_fraction": phylum_vote_fraction,
            "nearest_neighbor_genus": nearest_genus,
            "nearest_neighbor_genus_vote_fraction": genus_vote_fraction,
            "top_match_similarity": neighbor_payload[0]["similarity"] if neighbor_payload else 0.0,
            "recommended_antioxidant_assay": rec.get("best_assay", "Unknown"),
            "recommended_solvent": rec.get("best_solvent", "Unknown"),
            "top_3_assays": json.dumps(top_assays),
            "top_3_solvents": json.dumps(top_solvents),
            "nearest_matches": json.dumps(neighbor_payload),
        }
        rows.append(row)
        detailed.append({**row, "nearest_matches_detail": neighbor_payload, "recommendation_detail": rec})

        print(
            f"  {sample_id}: phylum≈{nearest_phylum} (model={pred_phylum}), "
            f"genus≈{nearest_genus} (model={pred_genus}), "
            f"suggest {row['recommended_antioxidant_assay']} in {row['recommended_solvent']}"
        )

    predictions_dir = run_root / "unknown_predictions"
    predictions_dir.mkdir(parents=True, exist_ok=True)
    output_csv = Path(args.unknown_output).expanduser().resolve() if args.unknown_output else predictions_dir / "unknown_predictions.csv"
    output_json = output_csv.with_suffix(".json")
    pd.DataFrame(rows).to_csv(output_csv, index=False)
    output_json.write_text(json.dumps(to_json_safe(detailed), indent=2), encoding="utf-8")
    print(f"\n  Unknown prediction CSV : {output_csv}")
    print(f"  Unknown prediction JSON: {output_json}")

    return {
        "n_unknown_samples": len(rows),
        "output_csv": str(output_csv),
        "output_json": str(output_json),
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Dataset / taxonomy / optimization / training
# ---------------------------------------------------------------------------
def build_dataset(args: argparse.Namespace, source_data: SourceData):
    from HPLC_GCMS_Fingerprint.ingestion import MultiTaskDataset

    try:
        dataset = MultiTaskDataset.from_sources(
            hplc_df=source_data.hplc_df,
            gcms_df=source_data.gcms_df,
            ftir_df=source_data.ftir_df,
            representation=args.representation,
        )
    except TypeError:
        # Compatibility with older from_sources signatures lacking representation.
        dataset = MultiTaskDataset.from_sources(
            hplc_df=source_data.hplc_df,
            gcms_df=source_data.gcms_df,
            ftir_df=source_data.ftir_df,
        )
    return dataset


def fetch_taxonomy_table(species_names: list[str], cache_path: Path, output_path: Path) -> pd.DataFrame:
    try:
        from HPLC_GCMS_Fingerprint.modules.taxonomy_fetcher import NCBITaxonomyFetcher
    except Exception as exc:
        print(f"  [WARN] Taxonomy fetcher unavailable: {exc}")
        return pd.DataFrame()

    fetcher = NCBITaxonomyFetcher(cache_file=cache_path)
    try:
        taxonomy_df = fetcher.fetch_batch_taxonomy(species_names)
    except Exception as exc:
        print(f"  [WARN] Taxonomy fetch failed: {exc}")
        return pd.DataFrame()

    if not taxonomy_df.empty:
        if "species_input" in taxonomy_df.columns:
            taxonomy_df["origin"] = taxonomy_df["species_input"].map(PHYLA).fillna(
                taxonomy_df.get("phylum", "Unknown")
            )
            taxonomy_df["species_label"] = taxonomy_df["species_input"]
        taxonomy_df.to_csv(output_path, index=False)
    try:
        fetcher.save_cache()
    except Exception:
        pass
    return taxonomy_df


def species_names_from_sources(source_data: SourceData) -> list[str]:
    names: set[str] = set()
    for df in source_data.as_dict().values():
        if df is not None and "species" in df.columns:
            names.update(str(v) for v in df["species"].dropna().unique())
    return sorted(names)


def aggregate_model_score(results: dict) -> float:
    cls_terms = [
        float(results["species"]["accuracy"]),
        float(results["species"]["f1_macro"]),
        float(results["phylum"]["accuracy"]),
        float(results["phylum"]["f1_macro"]),
        float(results.get("best_solvent_accuracy", 0.0)),
        float(results.get("best_assay_accuracy", 0.0)),
    ]
    regression_errors = [
        float(results.get("solvents", {}).get("MAE_overall", 0.0)),
        float(results.get("solvents", {}).get("RMSE_overall", 0.0)),
        float(results.get("assays", {}).get("MAE_overall", 0.0)),
        float(results.get("assays", {}).get("RMSE_overall", 0.0)),
    ]
    reg_terms = [1.0 / (1.0 + max(0.0, err)) for err in regression_errors]
    return float(np.mean(cls_terms + reg_terms))


def optimize_ml_configs(train_ds, val_ds, progress_callback=None) -> dict[str, Any]:
    from HPLC_GCMS_Fingerprint.training import train_ml
    from HPLC_GCMS_Fingerprint.evaluation import evaluate_ml

    trials: list[dict[str, Any]] = []
    clf_candidates = ["random_forest", "gradient_boosting", "svm", "logistic_regression"]
    reg_candidates = ["gradient_boosting", "random_forest", "ridge", "lasso"]
    configs: list[dict[str, Any]] = []
    for clf_type in clf_candidates:
        clf_est_grid = [300, 500] if clf_type in {"random_forest", "gradient_boosting"} else [300]
        for reg_type in reg_candidates:
            reg_est_grid = [200, 400] if reg_type in {"random_forest", "gradient_boosting"} else [200]
            for n_estimators_clf in clf_est_grid:
                for n_estimators_reg in reg_est_grid:
                    configs.append({
                        "clf_type": clf_type,
                        "reg_type": reg_type,
                        "n_estimators_clf": n_estimators_clf,
                        "n_estimators_reg": n_estimators_reg,
                    })

    total = max(1, len(configs))
    for idx, cfg in enumerate(configs, start=1):
        if progress_callback is not None:
            progress_callback(((idx - 1) / total) * 100.0, {"message": f"ML tuning trial {idx}/{total}"})
        try:
            model = call_with_supported_kwargs(
                train_ml,
                train_ds,
                clf_type=cfg["clf_type"],
                reg_type=cfg["reg_type"],
                n_estimators_clf=cfg["n_estimators_clf"],
                n_estimators_reg=cfg["n_estimators_reg"],
                random_state=42,
                verbose=False if progress_callback is not None else True,
            )
            results = evaluate_ml(model, val_ds)
            trials.append({**cfg, "score": aggregate_model_score(results)})
        except Exception as exc:
            if progress_callback is None:
                print(f"  [ML OPT] Skipping clf={cfg['clf_type']}, reg={cfg['reg_type']}: {exc}")
        finally:
            if progress_callback is not None:
                progress_callback((idx / total) * 100.0, {"message": f"ML tuning trial {idx}/{total}"})
    if not trials:
        return {"best": {"clf_type": "random_forest", "reg_type": "gradient_boosting",
                         "n_estimators_clf": 300, "n_estimators_reg": 200, "score": -1.0},
                "trials": []}
    trials.sort(key=lambda row: row["score"], reverse=True)
    return {"best": trials[0], "trials": trials}


def optimize_dl_configs(train_ds, val_ds, args: argparse.Namespace, progress_callback=None) -> dict[str, Any] | None:
    from HPLC_GCMS_Fingerprint.training import train_dl
    from HPLC_GCMS_Fingerprint.evaluation import evaluate_dl

    trials: list[dict[str, Any]] = []
    tune_epochs = min(args.epochs, 120)
    tune_patience = min(20, max(8, tune_epochs // 4))
    search_configs = [
        {"lr": 1e-3, "dropout": 0.3, "batch_size": args.batch_size},
        {"lr": 5e-4, "dropout": 0.3, "batch_size": args.batch_size},
        {"lr": 1e-3, "dropout": 0.2, "batch_size": max(8, args.batch_size)},
    ]
    total = max(1, len(search_configs))
    for idx, cfg in enumerate(search_configs, start=1):
        if progress_callback is not None:
            progress_callback(((idx - 1) / total) * 100.0, {"message": f"DL tuning trial {idx}/{total}"})
        try:
            model, _history = call_with_supported_kwargs(
                train_dl,
                train_ds,
                val_ds,
                epochs=tune_epochs,
                batch_size=cfg["batch_size"],
                lr=cfg["lr"],
                dropout=cfg["dropout"],
                patience=tune_patience,
                model_type=args.dl_model,
                architecture=args.dl_model,
                encoder_type=args.dl_model,
                verbose=False if progress_callback is not None else True,
                progress_callback=progress_callback,
            )
            results = evaluate_dl(model, val_ds)
            trials.append({
                "epochs": args.epochs,
                "batch_size": cfg["batch_size"],
                "lr": cfg["lr"],
                "dropout": cfg["dropout"],
                "patience": max(20, tune_patience),
                "score": aggregate_model_score(results),
            })
        except Exception as exc:
            if progress_callback is None:
                print(f"  [DL OPT] Skipping lr={cfg['lr']}, dropout={cfg['dropout']}: {exc}")
        finally:
            if progress_callback is not None:
                progress_callback((idx / total) * 100.0, {"message": f"DL tuning trial {idx}/{total}"})
    if not trials:
        return None
    trials.sort(key=lambda row: row["score"], reverse=True)
    return {"best": trials[0], "trials": trials}


def run_ml_sklearn_search(train_ds, search_mode: str = "randomized", random_state: int = 42, n_iter: int = 18):
    from sklearn.model_selection import GridSearchCV, KFold, ParameterGrid, RandomizedSearchCV
    from HPLC_GCMS_Fingerprint.models import MLMultiTaskSearchEstimator, pack_multitask_targets

    param_space = {
        "clf_type": ["random_forest", "gradient_boosting", "svm", "logistic_regression"],
        "reg_type": ["gradient_boosting", "random_forest", "ridge", "lasso"],
        "n_estimators_clf": [150, 300, 500],
        "n_estimators_reg": [100, 200, 400],
    }
    y = pack_multitask_targets(train_ds.species, train_ds.phylum, train_ds.y_solvents, train_ds.y_assays)
    cv = KFold(n_splits=max(2, min(3, len(train_ds))), shuffle=True, random_state=random_state)
    estimator = MLMultiTaskSearchEstimator(random_state=random_state)
    if search_mode == "grid":
        search = GridSearchCV(estimator=estimator, param_grid=param_space, cv=cv, n_jobs=-1, refit=True)
    else:
        total = len(ParameterGrid(param_space))
        search = RandomizedSearchCV(
            estimator=estimator,
            param_distributions=param_space,
            n_iter=min(n_iter, total),
            cv=cv,
            random_state=random_state,
            n_jobs=-1,
            refit=True,
        )
    search.fit(train_ds.X, y)
    return {
        "search_mode": search_mode,
        "best_params": search.best_params_,
        "best_score": float(search.best_score_),
        "search_object": search,
        "cv_results": pd.DataFrame(search.cv_results_),
    }


def choose_hyperparameters(args: argparse.Namespace, train_ds) -> tuple[dict[str, Any], dict[str, Any] | None, str, dict[str, Any] | None]:
    selected_ml = {
        "clf_type": args.ml_clf,
        "reg_type": args.ml_reg,
        "n_estimators_clf": 300,
        "n_estimators_reg": 200,
    }
    selected_dl = {
        "epochs": args.epochs,
        "batch_size": args.batch_size,
        "lr": 1e-3,
        "dropout": 0.3,
        "patience": 40,
    }
    ml_tuning_mode = "manual"
    ml_search_results = None

    if args.skip_optimization:
        return selected_ml, selected_dl, ml_tuning_mode, ml_search_results

    print("\n" + "=" * 60)
    print("  Step 4c – Hyperparameter Optimization")
    print("=" * 60)
    opt_train_ds, opt_val_ds = train_ds.train_test_split(test_size=0.25, random_state=42)

    if args.non_interactive:
        use_sklearn_search = "n"
        print("  [AUTO] Non-interactive mode: using manual internal ML optimization.")
    else:
        use_sklearn_search = input(
            "  Switch ML tuning to scikit-learn GridSearchCV/RandomizedSearchCV? (y/n, default: n): "
        ).strip().lower()

    if use_sklearn_search in {"y", "yes"}:
        if args.non_interactive:
            search_kind = "randomized"
        else:
            search_kind = input("  Choose search type [grid/randomized] (default: randomized): ").strip().lower() or "randomized"
        ml_tuning_mode = "grid" if search_kind.startswith("g") else "randomized"
        print(f"  [ML] Using sklearn {ml_tuning_mode.title()}SearchCV...")
        with quiet_progress_section("ML sklearn hyperparameter search", enabled=args.quiet_training) as quiet_cb:
            ml_search_results = run_ml_sklearn_search(opt_train_ds, search_mode=ml_tuning_mode, random_state=42)
            if quiet_cb is not None:
                quiet_cb(100.0, {"message": "search complete"})
        best = ml_search_results["best_params"]
    else:
        print("  [ML] Using current manual tuning settings...")
        with quiet_progress_section("ML hyperparameter optimization", enabled=args.quiet_training) as quiet_cb:
            ml_opt = optimize_ml_configs(opt_train_ds, opt_val_ds, progress_callback=quiet_cb)
        best = ml_opt["best"]

    selected_ml.update({
        "clf_type": best["clf_type"],
        "reg_type": best["reg_type"],
        "n_estimators_clf": best["n_estimators_clf"],
        "n_estimators_reg": best["n_estimators_reg"],
    })
    print("  [ML] Best params -> "
          f"clf={selected_ml['clf_type']}, reg={selected_ml['reg_type']}, "
          f"n_estimators_clf={selected_ml['n_estimators_clf']}, "
          f"n_estimators_reg={selected_ml['n_estimators_reg']}")

    if not args.skip_dl:
        print("  [DL] Searching best training parameters...")
        with quiet_progress_section("DL hyperparameter optimization", enabled=args.quiet_training) as quiet_cb:
            dl_opt = optimize_dl_configs(opt_train_ds, opt_val_ds, args, progress_callback=quiet_cb)
        if dl_opt is not None:
            selected_dl = dl_opt["best"]
            print("  [DL] Best params -> "
                  f"lr={selected_dl['lr']}, dropout={selected_dl['dropout']}, "
                  f"batch_size={selected_dl['batch_size']}, epochs={selected_dl['epochs']}")
    return selected_ml, selected_dl, ml_tuning_mode, ml_search_results


def train_and_evaluate_models(
    args: argparse.Namespace,
    train_ds,
    test_ds,
    selected_ml: dict[str, Any],
    selected_dl: dict[str, Any],
    progress_callback_ml=None,
    progress_callback_dl=None,
    ml_display: str = "verbose",
    dl_display: str = "verbose",
):
    from HPLC_GCMS_Fingerprint.training import train_dl, train_ml
    from HPLC_GCMS_Fingerprint.evaluation import evaluate_dl, evaluate_ml, print_results

    print("\n" + "=" * 60)
    print("  Step 5 – Train ML Multi-Task Baseline (sklearn)")
    print("=" * 60)
    print(f"  Classifier : {selected_ml['clf_type']}   |  Regressor: {selected_ml['reg_type']}")
    with quiet_progress_section("ML baseline training", enabled=args.quiet_training) as quiet_cb:
        effective_ml_callback = quiet_cb if quiet_cb is not None else progress_callback_ml
        ml_model = call_with_supported_kwargs(
            train_ml,
            train_ds,
            clf_type=selected_ml["clf_type"],
            reg_type=selected_ml["reg_type"],
            n_estimators_clf=selected_ml["n_estimators_clf"],
            n_estimators_reg=selected_ml["n_estimators_reg"],
            random_state=42,
            progress_callback=effective_ml_callback,
            verbose=False if args.quiet_training else (ml_display != "progress"),
        )
        if quiet_cb is not None:
            quiet_cb(100.0, {"message": "model fitted"})
    ml_results = evaluate_ml(ml_model, test_ds)
    print_results(ml_results, model_name=f"ML Baseline ({selected_ml['clf_type']} + {selected_ml['reg_type']})")

    dl_model = None
    dl_history: list[dict[str, Any]] = []
    dl_results = None
    if not args.skip_dl:
        print("\n" + "=" * 60)
        print(f"  Step 6 – Train DL Multi-Task Model (PyTorch {args.dl_model.upper()})")
        print("=" * 60)
        dl_train_ds, dl_val_ds = train_ds.train_test_split(test_size=0.2, random_state=42)
        with quiet_progress_section(f"DL {args.dl_model.upper()} training", enabled=args.quiet_training) as quiet_cb:
            effective_dl_callback = quiet_cb if quiet_cb is not None else progress_callback_dl
            dl_model, dl_history = call_with_supported_kwargs(
                train_dl,
                dl_train_ds,
                dl_val_ds,
                epochs=selected_dl["epochs"],
                batch_size=selected_dl["batch_size"],
                lr=selected_dl["lr"],
                dropout=selected_dl["dropout"],
                patience=selected_dl["patience"],
                random_state=42,
                progress_callback=effective_dl_callback,
                verbose=False if args.quiet_training else (dl_display != "progress"),
                model_type=args.dl_model,
                architecture=args.dl_model,
                encoder_type=args.dl_model,
            )
            if quiet_cb is not None:
                quiet_cb(100.0, {"message": "model fitted"})
        dl_results = evaluate_dl(dl_model, test_ds)
        print_results(dl_results, model_name=f"DL Multi-Task Model (PyTorch {args.dl_model.upper()})")
    else:
        print("\n  [Skipping DL training as requested]")

    return ml_model, ml_results, dl_model, dl_history, dl_results


# ---------------------------------------------------------------------------
# Recommendation and figures
# ---------------------------------------------------------------------------
def print_recommendation(rec: dict) -> None:
    print(f"     Predicted species  : {rec['predicted_species']}")
    print(f"     Predicted phylum   : {rec['predicted_phylum']}")
    print(f"     Best solvent       : {rec['best_solvent']}")
    print("     Solvent activities : " + ", ".join(f"{k}={v:.3f}" for k, v in rec["solvent_activities"].items()))
    print(f"     Best assay         : {rec['best_assay']}")
    print("     Assay performances : " + ", ".join(f"{k}={v:.3f}" for k, v in rec["assay_performances"].items()))


def demonstrate_recommendation(dataset, test_ds, ml_model, dl_model) -> None:
    from HPLC_GCMS_Fingerprint.evaluation import recommend

    print("\n" + "=" * 60)
    print("  Step 8 – Demonstrate per-sample recommendation")
    print("=" * 60)
    x_new = test_ds.X[0]
    print("\n  -> ML Baseline recommendation:")
    rec_ml = recommend(
        ml_model, x_new,
        solvent_names=dataset.solvent_names,
        assay_names=dataset.assay_names,
        species_names=dataset.species_names,
        phylum_names=dataset.phylum_names,
        is_dl=False,
    )
    print_recommendation(rec_ml)

    if dl_model is not None:
        print("\n  -> DL Model recommendation:")
        rec_dl = recommend(
            dl_model, x_new,
            solvent_names=dataset.solvent_names,
            assay_names=dataset.assay_names,
            species_names=dataset.species_names,
            phylum_names=dataset.phylum_names,
            is_dl=True,
        )
        print_recommendation(rec_dl)

    try:
        true_species = dataset.species_names[test_ds.species[0]]
        true_solvent = test_ds.best_solvent[0]
        true_assay = test_ds.best_assay[0]
        print(f"\n  Ground truth -> species: {true_species} | best_solvent: {true_solvent} | best_assay: {true_assay}")
    except Exception:
        pass


def actual_figure_format_and_docx(args: argparse.Namespace) -> tuple[str, bool]:
    if args.figure_format == "docx":
        return "png", True
    return args.figure_format, args.figures_docx


def compile_figures_docx(figures_dir: Path, image_files: list[str], output_path: Path) -> str | None:
    try:
        from docx import Document
        from docx.shared import Inches
    except Exception as exc:
        print(f"  [WARN] Could not create DOCX figure report because python-docx is unavailable: {exc}")
        return None

    doc = Document()
    doc.add_heading("HPLC / GC-MS / FTIR Pipeline Figure Report", 0)
    doc.add_paragraph(f"Generated: {datetime.now().isoformat(timespec='seconds')}")
    for filename in image_files:
        path = figures_dir / filename
        if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        doc.add_heading(path.stem, level=1)
        try:
            doc.add_picture(str(path), width=Inches(6.5))
        except Exception as exc:
            doc.add_paragraph(f"Could not embed {filename}: {exc}")
    doc.save(output_path)
    print(f"  DOCX figure report: {output_path}")
    return str(output_path)


def generate_figures(
    *,
    source_data: SourceData,
    dataset,
    taxonomy_df,
    train_ds,
    test_ds,
    ml_model,
    ml_results,
    dl_model,
    dl_history,
    figures_dir: Path,
    figure_format: str = "png",
    selected_sources: list[str],
    make_docx: bool = False,
) -> dict[str, Any]:
    import torch
    from HPLC_GCMS_Fingerprint.visualization import (
        plot_assay_boxplots,
        plot_assay_heatmap,
        plot_best_solvent_distribution,
        plot_confusion_matrix,
        plot_feature_importance,
        plot_ftir_spectrum,
        plot_gcms_spectrum,
        plot_hplc_chromatogram,
        plot_pca_biplot,
        plot_phylum_assay_recommendation,
        plot_plsda_biplot,
        plot_prediction_scatter,
        plot_radar_solvent,
        plot_solvent_assay_interaction,
        plot_solvent_barplots,
        plot_solvent_heatmap,
        plot_training_curves,
    )
    try:
        from HPLC_GCMS_Fingerprint.visualization import plot_phylogenetic_tree
    except Exception:
        plot_phylogenetic_tree = None

    figures_dir.mkdir(parents=True, exist_ok=True)
    ext = f".{figure_format}"
    selected_sources = [normalize_source(s) for s in selected_sources]
    sources_str = " + ".join(selected_sources)
    generated_count = 0

    def mark(label: str):
        nonlocal generated_count
        generated_count += 1
        print(f"    ✓ {label}")

    print(f"\n  [Figures] Generating visualizations for: {', '.join(selected_sources)}")

    if "HPLC" in selected_sources and source_data.hplc_df is not None:
        plot_hplc_chromatogram(source_data.hplc_df, HPLC_RT_CENTERS, output_path=figures_dir / f"01_hplc_chromatograms{ext}")
        mark("HPLC chromatograms")
    if "GCMS" in selected_sources and source_data.gcms_df is not None:
        plot_gcms_spectrum(source_data.gcms_df, MZ_BIN_CENTERS, output_path=figures_dir / f"02_gcms_spectra{ext}")
        mark("GC-MS spectra")
    if "FTIR" in selected_sources and source_data.ftir_df is not None and not source_data.ftir_df.empty:
        plot_ftir_spectrum(source_data.ftir_df, output_path=figures_dir / f"02b_ftir_spectra{ext}")
        mark("FTIR spectra")

    if "HPLC" in selected_sources and source_data.hplc_df is not None:
        plot_assay_heatmap(source_data.hplc_df, ASSAYS, SOLVENTS, output_path=figures_dir / f"03_assay_heatmap{ext}")
        mark("Assay score heatmap")
        plot_solvent_heatmap(source_data.hplc_df, SOLVENTS, output_path=figures_dir / f"04_solvent_heatmap{ext}")
        mark("Solvent heatmap")
        plot_assay_boxplots(source_data.hplc_df, ASSAYS, SOLVENTS, output_path=figures_dir / f"05_assay_boxplots{ext}")
        mark("Assay boxplots")
        plot_solvent_barplots(source_data.hplc_df, SOLVENTS, output_path=figures_dir / f"06_solvent_barplots{ext}")
        mark("Solvent barplots")

    plot_pca_biplot(dataset.X, dataset.phylum, dataset.phylum_names, output_path=figures_dir / f"07_pca_biplot{ext}")
    mark("PCA biplot")
    plot_plsda_biplot(dataset.X, dataset.phylum, dataset.phylum_names, output_path=figures_dir / f"07b_plsda_biplot{ext}")
    mark("PLS-DA biplot")

    ml_preds = ml_model.predict(test_ds.X)
    plot_confusion_matrix(test_ds.species, ml_preds["pred_species"], class_names=dataset.species_names,
                          title=f"Species Classification – ML Baseline [{sources_str}]",
                          output_path=figures_dir / f"08a_confusion_species_ml{ext}")
    mark("Confusion matrix – Species (ML)")
    plot_confusion_matrix(test_ds.phylum, ml_preds["pred_phylum"], class_names=dataset.phylum_names,
                          title=f"Phylum Classification – ML Baseline [{sources_str}]",
                          output_path=figures_dir / f"08b_confusion_phylum_ml{ext}")
    mark("Confusion matrix – Phylum (ML)")

    dl_out = None
    if dl_model is not None:
        dev = torch.device("cpu")
        X_t = torch.tensor(test_ds.X, dtype=torch.float32).to(dev)
        with torch.no_grad():
            dl_out = dl_model.predict(X_t)
        plot_confusion_matrix(test_ds.species, dl_out["pred_species"].cpu().numpy(), class_names=dataset.species_names,
                              title=f"Species Classification – DL Model [{sources_str}]",
                              output_path=figures_dir / f"08c_confusion_species_dl{ext}")
        mark("Confusion matrix – Species (DL)")
        plot_confusion_matrix(test_ds.phylum, dl_out["pred_phylum"].cpu().numpy(), class_names=dataset.phylum_names,
                              title=f"Phylum Classification – DL Model [{sources_str}]",
                              output_path=figures_dir / f"08d_confusion_phylum_dl{ext}")
        mark("Confusion matrix – Phylum (DL)")

    if dl_history:
        plot_training_curves(dl_history, output_path=figures_dir / f"09_training_curves{ext}")
        mark("Training curves")

    # Feature importance, with dynamic names instead of hardcoded HPLC+GCMS lengths.
    def extract_feature_importances(estimator, X, y):
        if hasattr(estimator, "feature_importances_"):
            return np.asarray(estimator.feature_importances_, dtype=float)
        if hasattr(estimator, "coef_"):
            coef = np.asarray(estimator.coef_, dtype=float)
            return np.abs(coef) if coef.ndim == 1 else np.mean(np.abs(coef), axis=0)
        try:
            from sklearn.inspection import permutation_importance
            result = permutation_importance(estimator, X, y, n_repeats=5, random_state=42, scoring="accuracy", n_jobs=-1)
            return np.asarray(result.importances_mean, dtype=float)
        except Exception:
            return None

    try:
        clf = ml_model.head_species.named_steps["clf"]
    except Exception:
        clf = getattr(ml_model, "head_species", ml_model)
    importances = extract_feature_importances(clf, test_ds.X, test_ds.species)
    if importances is not None:
        feature_names = getattr(dataset, "feature_names", None) or [f"feat_{i}" for i in range(len(importances))]
        if len(feature_names) != len(importances):
            feature_names = [f"feat_{i}" for i in range(len(importances))]
        plot_feature_importance(importances, feature_names, title="ML Feature Importance – Species Head",
                                output_path=figures_dir / f"10_feature_importance{ext}")
        mark("Feature importance")
    else:
        print("    • Feature importance skipped")

    plot_prediction_scatter(test_ds.y_solvents, ml_preds["pred_solvents"], output_names=dataset.solvent_names,
                            title=f"Solvent Activity – ML Predicted vs True [{sources_str}]",
                            output_path=figures_dir / f"11a_scatter_solvents_ml{ext}")
    mark("Solvent predictions scatter (ML)")
    plot_prediction_scatter(test_ds.y_assays, ml_preds["pred_assays"], output_names=dataset.assay_names,
                            title=f"Assay Performance – ML Predicted vs True [{sources_str}]",
                            output_path=figures_dir / f"11b_scatter_assays_ml{ext}")
    mark("Assay predictions scatter (ML)")

    if dl_model is not None and dl_out is not None:
        with torch.no_grad():
            dl_sol_pred = dl_out["pred_solvents"].cpu().numpy()
            dl_ass_pred = dl_out["pred_assays"].cpu().numpy()
        plot_prediction_scatter(test_ds.y_solvents, dl_sol_pred, output_names=dataset.solvent_names,
                                title=f"Solvent Activity – DL Predicted vs True [{sources_str}]",
                                output_path=figures_dir / f"11c_scatter_solvents_dl{ext}")
        mark("Solvent predictions scatter (DL)")
        plot_prediction_scatter(test_ds.y_assays, dl_ass_pred, output_names=dataset.assay_names,
                                title=f"Assay Performance – DL Predicted vs True [{sources_str}]",
                                output_path=figures_dir / f"11d_scatter_assays_dl{ext}")
        mark("Assay predictions scatter (DL)")

    if "HPLC" in selected_sources and source_data.hplc_df is not None:
        plot_radar_solvent(source_data.hplc_df, SOLVENTS, output_path=figures_dir / f"12_radar_solvent{ext}")
        mark("Radar chart – Solvent performance")
        plot_phylum_assay_recommendation(source_data.hplc_df, ASSAYS, SOLVENTS,
                                         output_path=figures_dir / f"13_phylum_assay_recommendation{ext}")
        mark("Phylum × assay recommendation")
        plot_solvent_assay_interaction(source_data.hplc_df, ASSAYS, SOLVENTS,
                                      output_path=figures_dir / f"14_solvent_assay_interaction{ext}")
        mark("Solvent × assay interaction")
        plot_best_solvent_distribution(source_data.hplc_df, SOLVENTS,
                                       output_path=figures_dir / f"15_best_solvent_distribution{ext}")
        mark("Best solvent distribution")

    if taxonomy_df is not None and not taxonomy_df.empty and plot_phylogenetic_tree is not None:
        plot_phylogenetic_tree(taxonomy_df=taxonomy_df, output_path=figures_dir / f"16_phylogenetic_tree{ext}")
        mark("Phylogenetic tree")

    expected_ids = [
        "07_pca_biplot", "07b_plsda_biplot", "08a_confusion_species_ml", "08b_confusion_phylum_ml",
        "10_feature_importance", "11a_scatter_solvents_ml", "11b_scatter_assays_ml",
    ]
    if "HPLC" in selected_sources:
        expected_ids.extend(["01_hplc_chromatograms", "03_assay_heatmap", "04_solvent_heatmap", "05_assay_boxplots",
                             "06_solvent_barplots", "12_radar_solvent", "13_phylum_assay_recommendation",
                             "14_solvent_assay_interaction", "15_best_solvent_distribution"])
    if "GCMS" in selected_sources:
        expected_ids.append("02_gcms_spectra")
    if "FTIR" in selected_sources:
        expected_ids.append("02b_ftir_spectra")
    if dl_model is not None:
        expected_ids.extend(["08c_confusion_species_dl", "08d_confusion_phylum_dl", "09_training_curves",
                             "11c_scatter_solvents_dl", "11d_scatter_assays_dl"])
    if taxonomy_df is not None and not taxonomy_df.empty:
        expected_ids.append("16_phylogenetic_tree")

    generated_files = sorted(p.name for p in figures_dir.glob(f"*{ext}"))
    generated_ids = sorted({Path(name).stem for name in generated_files})
    missing_expected = sorted(set(expected_ids) - set(generated_ids))

    docx_report = None
    if make_docx:
        raster_files = sorted(p.name for p in figures_dir.glob("*.png")) + sorted(p.name for p in figures_dir.glob("*.jpg")) + sorted(p.name for p in figures_dir.glob("*.jpeg"))
        docx_report = compile_figures_docx(figures_dir, raster_files, figures_dir / "figures_report.docx")

    print("\n  " + "=" * 70)
    print("  FIGURE GENERATION SUMMARY")
    print("  " + "=" * 70)
    print(f"  Data Sources Selected: {', '.join(selected_sources)}")
    print(f"  Source Combination: [{sources_str}]")
    print(f"  Total Figures Generated: {generated_count}")
    print(f"  Output Directory: {figures_dir}")
    if missing_expected:
        print("\n  [WARNING] Some expected figures were not generated:")
        for missing in missing_expected:
            print(f"    - {missing}{ext}")
    else:
        print("\n  [OK] Figure coverage check passed for this combination.")
    print("  " + "=" * 70 + "\n")

    return {
        "selected_sources": selected_sources,
        "source_combination": sources_str,
        "figure_format": figure_format,
        "output_directory": str(figures_dir),
        "generated_count": int(generated_count),
        "generated_files": generated_files,
        "generated_ids": generated_ids,
        "expected_ids": sorted(expected_ids),
        "missing_expected": missing_expected,
        "docx_report": docx_report,
    }


# ---------------------------------------------------------------------------
# Artifact saving
# ---------------------------------------------------------------------------
def flatten_metrics_for_csv(results: dict[str, Any], model_name: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    metric_paths = [
        ("species_accuracy", ["species", "accuracy"]),
        ("species_f1_macro", ["species", "f1_macro"]),
        ("phylum_accuracy", ["phylum", "accuracy"]),
        ("phylum_f1_macro", ["phylum", "f1_macro"]),
        ("solvents_mae", ["solvents", "MAE_overall"]),
        ("solvents_rmse", ["solvents", "RMSE_overall"]),
        ("assays_mae", ["assays", "MAE_overall"]),
        ("assays_rmse", ["assays", "RMSE_overall"]),
        ("best_solvent_accuracy", ["best_solvent_accuracy"]),
        ("best_assay_accuracy", ["best_assay_accuracy"]),
    ]
    for metric, path in metric_paths:
        current: Any = results
        try:
            for part in path:
                current = current[part]
            rows.append({"model": model_name, "metric": metric, "value": float(current)})
        except Exception:
            pass
    try:
        rows.append({"model": model_name, "metric": "aggregate_score", "value": aggregate_model_score(results)})
    except Exception:
        pass
    return rows


def save_run_artifacts(
    *,
    output_root: Path,
    run_root: Path,
    args: argparse.Namespace,
    dataset,
    selected_sources: list[str],
    selected_ml: dict[str, Any],
    selected_dl: dict[str, Any] | None,
    ml_results: dict[str, Any],
    dl_results: dict[str, Any] | None,
    best_model_name: str,
    dl_history: list[dict[str, Any]],
    nested_cv_summary: dict[str, Any] | None = None,
    ml_tuning_mode: str = "manual",
    ml_search_results: dict[str, Any] | None = None,
    runtime_metadata: dict[str, Any] | None = None,
    test_output_log_path: Path | None = None,
) -> dict[str, str]:
    legacy_results_dir = output_root / "results"
    legacy_results_dir.mkdir(parents=True, exist_ok=True)
    run_results_dir = run_root / "metrics"
    run_results_dir.mkdir(parents=True, exist_ok=True)
    reports_dir = run_root / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    score_board = {"ML": aggregate_model_score(ml_results)}
    if dl_results is not None:
        score_board["DL"] = aggregate_model_score(dl_results)

    summary_payload = {
        "timestamp": ts,
        "cli_args": vars(args),
        "data_summary": {
            "n_samples": int(len(dataset)),
            "n_features": int(dataset.X.shape[1]),
            "n_species": int(len(getattr(dataset, "species_names", []))),
            "n_phyla": int(len(getattr(dataset, "phylum_names", []))),
            "n_solvents": int(len(getattr(dataset, "solvent_names", []))),
            "n_assays": int(len(getattr(dataset, "assay_names", []))),
        },
        "selected_sources": selected_sources,
        "selected_ml": selected_ml,
        "selected_dl": selected_dl,
        "score_board": score_board,
        "best_model": best_model_name,
        "nested_cv": nested_cv_summary or {},
        "ml_tuning_mode": ml_tuning_mode,
        "runtime_metadata": runtime_metadata or {},
        "test_output_log": str(test_output_log_path) if test_output_log_path else "",
        "run_root": str(run_root),
    }

    summary_path = run_results_dir / "run_summary.json"
    full_metrics_json_path = run_results_dir / "full_metrics.json"
    model_details_path = run_results_dir / "model_details.json"
    summary_path.write_text(json.dumps(to_json_safe(summary_payload), indent=2), encoding="utf-8")
    (legacy_results_dir / f"run_summary_{ts}.json").write_text(
        json.dumps(to_json_safe(summary_payload), indent=2), encoding="utf-8"
    )

    pd.DataFrame(flatten_metrics_for_csv(ml_results, "ML")).to_csv(run_results_dir / "metrics_ml.csv", index=False)
    if dl_results is not None:
        pd.DataFrame(flatten_metrics_for_csv(dl_results, "DL")).to_csv(run_results_dir / "metrics_dl.csv", index=False)
    if dl_history:
        pd.DataFrame(dl_history).to_csv(run_results_dir / "dl_history.csv", index=False)
    if ml_search_results is not None:
        cv_results = ml_search_results.get("cv_results")
        if isinstance(cv_results, pd.DataFrame) and not cv_results.empty:
            cv_results.to_csv(run_results_dir / "ml_search_cv_results.csv", index=False)

    full_metrics_json_path.write_text(json.dumps(to_json_safe({"ML": ml_results, "DL": dl_results}), indent=2), encoding="utf-8")
    model_details_path.write_text(json.dumps(to_json_safe({
        "selected_ml": selected_ml,
        "selected_dl": selected_dl,
        "best_model": best_model_name,
        "score_board": score_board,
        "selected_sources": selected_sources,
    }), indent=2), encoding="utf-8")

    (reports_dir / "ml_species_classification_report.txt").write_text(
        str(ml_results.get("species", {}).get("report", "")), encoding="utf-8"
    )
    (reports_dir / "ml_phylum_classification_report.txt").write_text(
        str(ml_results.get("phylum", {}).get("report", "")), encoding="utf-8"
    )
    if dl_results is not None:
        (reports_dir / "dl_species_classification_report.txt").write_text(
            str(dl_results.get("species", {}).get("report", "")), encoding="utf-8"
        )
        (reports_dir / "dl_phylum_classification_report.txt").write_text(
            str(dl_results.get("phylum", {}).get("report", "")), encoding="utf-8"
        )

    return {
        "summary_json": str(summary_path),
        "full_metrics_json": str(full_metrics_json_path),
        "model_details_json": str(model_details_path),
        "metrics_dir": str(run_results_dir),
    }


# ---------------------------------------------------------------------------
# Single-run and comparison orchestration
# ---------------------------------------------------------------------------
def parse_step_display_overrides(raw: str | None) -> dict[int, str]:
    overrides: dict[int, str] = {}
    if not raw:
        return overrides
    try:
        for part in str(raw).split(","):
            if not part.strip():
                continue
            k, v = part.split(":")
            overrides[int(k.strip())] = v.strip()
    except Exception:
        print("[WARN] Could not parse --step-display, ignoring overrides.")
    return overrides


def run_single_pipeline(
    args: argparse.Namespace,
    ctx: RunContext,
    *,
    selected_sources_override: list[str] | None = None,
    run_root_override: Path | None = None,
    training_progress_callback: Callable[[float, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    run_root = run_root_override or ctx.run_root
    run_root.mkdir(parents=True, exist_ok=True)
    output_path = ctx.output_path if run_root == ctx.run_root else run_root / "data" / "fingerprint_data.xlsx"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    backup_if_exists(output_path, run_root, args.safe_write)

    if args.publication_mode:
        args.nested_cv = True
        args.skip_optimization = False
        print("\n[Publication mode enabled] Nested CV and optimization are on; artifacts will be exported.")

    print("\n" + "=" * 60)
    print("  Step 0 – Data Mode and Source Selection")
    print("=" * 60)
    data_mode = select_data_mode(args)
    selected_sources = selected_sources_override or select_sources(args)
    selected_sources = parse_selected_sources(selected_sources)
    if not selected_sources:
        raise SystemExit("[ERROR] No data sources selected.")

    combo_slug = safe_slug("_".join(sorted(selected_sources)), fallback="UNSPECIFIED")
    default_figures_dir = run_root / "graphs" / f"combo_{combo_slug}"
    figures_dir = Path(args.figures_dir) if args.figures_dir and selected_sources_override is None else default_figures_dir
    figures_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[OK] Using {data_mode.upper()} data mode for analysis")
    print(f"[OK] Selected sources: {', '.join(selected_sources)}")
    print(f"[OK] Graphs for this run will be stored at: {figures_dir}")

    print("\n" + "=" * 60)
    print("  Step 0.5 – Optional Biodata")
    print("=" * 60)
    biodata = load_biodata(args, output_path)

    source_artifacts_dir = output_path.parent / "source_inputs"
    write_templates(output_path)

    print("\n" + "=" * 60)
    print("  Step 0.6 – Load Data for Selected Sources")
    print("=" * 60)
    if data_mode == "real":
        source_data = load_real_sources(args, selected_sources, source_artifacts_dir)
    else:
        source_data = generate_dummy_sources(args, selected_sources, source_artifacts_dir)

    # Final guard: selected sources only. This is the critical no-fallback line.
    source_data = source_data.enforce_selected_only(selected_sources)

    if data_mode == "dummy":
        print("\n" + "=" * 60)
        print("  Step 1 – Export to Excel")
        print("=" * 60)
        export_dummy_workbook_if_possible(source_data, output_path)

    print("\n" + "=" * 60)
    print("  Step 3 – Load, validate, engineer features")
    print("=" * 60)
    dataset = build_dataset(args, source_data)
    print(f"  {dataset}")
    train_ds, test_ds = dataset.train_test_split(test_size=0.2, random_state=42)
    print(f"  Train: {len(train_ds)} samples  |  Test: {len(test_ds)} samples")

    print("\n" + "=" * 60)
    print("  Step 4a – Fetch NCBI taxonomy for all species")
    print("=" * 60)
    species_names = species_names_from_sources(source_data)

    if args.validate_species and species_names:
        try:
            from HPLC_GCMS_Fingerprint.modules.taxonomy_fetcher import NCBITaxonomyFetcher
            print("  Validating species names against NCBI taxonomy...")
            validator = NCBITaxonomyFetcher(cache_file=output_path.parent / "taxonomy_cache.csv")
            validation_results = validator.validate_species_names(species_names)
            if validation_results.get("failed"):
                print("\n[ERROR] Species validation failed. Please fix these names before running:")
                for species in validation_results["failed"]:
                    print(f"  - {species}")
                raise SystemExit(1)
            print("  [OK] All species names validated successfully.")
        except SystemExit:
            raise
        except Exception as exc:
            print(f"  [WARN] Species validation could not be completed: {exc}")

    taxonomy_df = fetch_taxonomy_table(
        species_names=species_names,
        cache_path=output_path.parent / "taxonomy_cache.csv",
        output_path=output_path.parent / "species_taxonomy.csv",
    ) if species_names else pd.DataFrame()
    if not taxonomy_df.empty:
        print(f"  Taxonomy records saved: {len(taxonomy_df)}")
    else:
        print("  [No taxonomy records available]")

    if args.recommend_model:
        try:
            from HPLC_GCMS_Fingerprint.models import recommend_model
            rec = recommend_model(n_samples=len(dataset), n_features=dataset.X.shape[1], skip_dl=args.skip_dl)
            print(rec.get("reasoning", rec))
        except Exception as exc:
            print(f"[WARN] Model recommendation unavailable: {exc}")

    selected_ml, selected_dl, ml_tuning_mode, ml_search_results = choose_hyperparameters(args, train_ds)

    # Nested CV placeholder: keep disabled here unless full project-specific routines are added.
    nested_cv_summary: dict[str, Any] = {}
    if args.nested_cv:
        print("\n" + "=" * 60)
        print("  Step 4d – Nested Cross-Validation")
        print("=" * 60)
        print("  [INFO] Nested CV orchestration is project-specific; primary train/test run will continue.")

    step_overrides = parse_step_display_overrides(args.step_display)
    ml_display = step_overrides.get(5, args.training_display)
    dl_display = step_overrides.get(6, args.training_display)
    progress_callback_ml = make_training_progress_callback(ml_display, external_callback=training_progress_callback)
    progress_callback_dl = make_training_progress_callback(dl_display, external_callback=training_progress_callback)

    ml_model, ml_results, dl_model, dl_history, dl_results = train_and_evaluate_models(
        args,
        train_ds,
        test_ds,
        selected_ml,
        selected_dl,
        progress_callback_ml=progress_callback_ml,
        progress_callback_dl=progress_callback_dl,
        ml_display=ml_display,
        dl_display=dl_display,
    )

    print("\n" + "=" * 60)
    print("  Step 7b – Select Best Model")
    print("=" * 60)
    model_scores = {"ML": aggregate_model_score(ml_results)}
    if dl_results is not None:
        model_scores["DL"] = aggregate_model_score(dl_results)
    for model_name, score in model_scores.items():
        print(f"  {model_name} aggregate score: {score:.4f}")
    best_model_name = max(model_scores, key=model_scores.get)
    print(f"\n  [BEST MODEL] {best_model_name} (highest aggregate score)")

    # FIX: Save artifacts regardless of whether ML or DL wins.
    run_artifacts = save_run_artifacts(
        output_root=output_path.parent,
        run_root=run_root,
        args=args,
        dataset=dataset,
        selected_sources=selected_sources,
        selected_ml={
            "clf": selected_ml["clf_type"],
            "reg": selected_ml["reg_type"],
            "n_estimators_clf": selected_ml["n_estimators_clf"],
            "n_estimators_reg": selected_ml["n_estimators_reg"],
        },
        selected_dl=selected_dl if dl_results is not None else None,
        ml_results=ml_results,
        dl_results=dl_results,
        best_model_name=best_model_name,
        dl_history=dl_history,
        nested_cv_summary=nested_cv_summary,
        ml_tuning_mode=ml_tuning_mode,
        ml_search_results=ml_search_results,
        runtime_metadata=ctx.runtime_metadata,
        test_output_log_path=ctx.log_file_path,
    )
    print(f"\n  Run metadata exported: {run_artifacts['summary_json']}")

    demonstrate_recommendation(dataset, test_ds, ml_model, dl_model)

    unknown_summary = None
    unknown_args = args if args.predict_unknown else None
    requested_unknown_by_cli = bool(args.predict_unknown)
    if unknown_args is None and not args.non_interactive:
        unknown_args = prompt_for_unknown_prediction_args(args, selected_sources)

    if unknown_args is not None:
        try:
            unknown_summary = run_unknown_prediction_app(
                args=unknown_args,
                training_source_data=source_data,
                selected_sources=selected_sources,
                dataset=dataset,
                ml_model=ml_model,
                run_root=run_root,
            )
        except Exception as exc:
            print(f"\n  [ERROR] Unknown-sample prediction failed: {exc}")
            if requested_unknown_by_cli:
                raise
            print("  Pipeline will continue without unknown-sample prediction outputs.")

    figure_summary = None
    if not args.skip_figures:
        print("\n" + "=" * 60)
        print("  Step 9 – Generating Figures")
        print("=" * 60)
        actual_format, make_docx = actual_figure_format_and_docx(args)
        figure_summary = generate_figures(
            source_data=source_data,
            dataset=dataset,
            taxonomy_df=taxonomy_df,
            train_ds=train_ds,
            test_ds=test_ds,
            ml_model=ml_model,
            ml_results=ml_results,
            dl_model=dl_model,
            dl_history=dl_history,
            figures_dir=figures_dir,
            figure_format=actual_format,
            selected_sources=selected_sources,
            make_docx=make_docx,
        )
        manifest_path = run_root / "graphs" / "figure_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(to_json_safe(figure_summary), indent=2), encoding="utf-8")
        print(f"\n  All figures saved to: {figures_dir}/")
        print(f"  Figure manifest: {manifest_path}")

    print("\n✅  Pipeline completed successfully.\n")
    print(f"Run artifacts root: {run_root}")

    return {
        "selected_sources": selected_sources,
        "data_mode": data_mode,
        "run_root": str(run_root),
        "figures_dir": str(figures_dir),
        "best_model": best_model_name,
        "model_scores": model_scores,
        "run_artifacts": run_artifacts,
        "unknown_summary": unknown_summary,
        "figure_summary": figure_summary,
        "biodata_loaded": biodata is not None,
    }


def source_combinations() -> list[list[str]]:
    return [
        ["FTIR"],
        ["HPLC"],
        ["GCMS"],
        ["FTIR", "HPLC"],
        ["FTIR", "GCMS"],
        ["HPLC", "GCMS"],
        ["FTIR", "HPLC", "GCMS"],
    ]


def run_source_comparison(args: argparse.Namespace, ctx: RunContext) -> None:
    print("\n" + "=" * 90)
    print("  AUTOMATED SOURCE COMBINATION COMPARISON")
    print("=" * 90)
    print("This will run all 7 source combinations in sequence.")
    print("Each run gets its own artifacts folder under the current run root.\n")
    if not args.non_interactive:
        confirm = input("Continue with all 7 combinations? (y/n): ").strip().lower()
        if confirm not in {"y", "yes"}:
            print("[Cancelled] Use --compare-sources to run again.\n")
            return

    comparison_root = ctx.run_root / "source_comparison"
    comparison_root.mkdir(parents=True, exist_ok=True)
    summaries: list[dict[str, Any]] = []

    base_args = copy.deepcopy(args)
    base_args.compare_sources = False
    # Avoid repeated prompts inside comparison. User should pass data-mode and, for real mode, paths.
    base_args.non_interactive = True
    # Keep comparison tractable unless user explicitly asks for DL/optimization.
    if not args.publication_mode:
        base_args.skip_optimization = True

    for i, sources in enumerate(source_combinations(), start=1):
        combo_name = " + ".join(sources)
        combo_slug = safe_slug(combo_name.replace(" + ", "_"))
        combo_root = comparison_root / f"combo_{i:02d}_{combo_slug}"
        print("\n" + "=" * 90)
        print(f"  [{i}/7] Testing: {combo_name}")
        print("=" * 90)
        combo_args = copy.deepcopy(base_args)
        combo_args.selected_sources = ",".join(sources)
        try:
            result = run_single_pipeline(
                combo_args,
                ctx,
                selected_sources_override=sources,
                run_root_override=combo_root,
            )
            summaries.append({"test": i, "sources": combo_name, **to_json_safe(result)})
        except Exception as exc:
            print(f"  [ERROR] Combination {combo_name} failed: {exc}")
            summaries.append({"test": i, "sources": combo_name, "error": str(exc)})

    summary_json = comparison_root / "source_comparison_summary.json"
    summary_csv = comparison_root / "source_comparison_summary.csv"
    summary_json.write_text(json.dumps(to_json_safe(summaries), indent=2), encoding="utf-8")
    pd.DataFrame(summaries).to_csv(summary_csv, index=False)

    print("\n" + "=" * 90)
    print("  COMPARISON SUMMARY")
    print("=" * 90)
    for row in summaries:
        if "error" in row:
            print(f"  [{row['test']}] {row['sources']:25s} -> ERROR: {row['error']}")
        else:
            score = row.get("model_scores", {}).get(row.get("best_model", ""), np.nan)
            print(f"  [{row['test']}] {row['sources']:25s} -> best={row.get('best_model')} score={score}")
    print(f"\n  JSON summary: {summary_json}")
    print(f"  CSV summary : {summary_csv}")
    print("=" * 90 + "\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(
    *,
    training_display: str | None = None,
    training_progress_callback: Callable[[float, dict[str, Any]], None] | None = None,
) -> None:
    args = parse_args()
    if training_display is not None:
        args.training_display = training_display
    configure_warning_filters(args.ignore_known_warnings)
    ctx = initialize_run(args)

    with tee_print_and_streams(ctx.log_file_path):
        print("\n" + "=" * 80)
        print("  RUN ARTIFACT INITIALIZATION")
        print("=" * 80)
        print(f"  Runner       : {ctx.runner_name}")
        print(f"  Run ID       : {ctx.run_ts}")
        print(f"  Run folder   : {ctx.run_root}")
        print(f"  Output log   : {ctx.log_file_path}")
        print("=" * 80 + "\n")

        if args.compare_sources:
            run_source_comparison(args, ctx)
            return

        run_single_pipeline(args, ctx, training_progress_callback=training_progress_callback)


if __name__ == "__main__":
    main()
