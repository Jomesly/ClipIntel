"""Offline cache/load diagnostic, not a speech-quality or production benchmark.

Uses only existing global Python 3.11 packages. No download, installation,
credential access, user-media scan, or cleanup. Retains one JSON report.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def child(model_path):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", OMP_NUM_THREADS="4")
    import socket

    def deny_network(*args, **kwargs):
        raise RuntimeError("Network disabled for offline diagnostic")

    socket.socket.connect = deny_network
    socket.socket.connect_ex = deny_network
    socket.create_connection = deny_network
    import ctranslate2
    import numpy as np
    from faster_whisper import WhisperModel
    start = time.perf_counter()
    model = WhisperModel(model_path, device="cpu", compute_type="int8",
                         cpu_threads=4, num_workers=1, local_files_only=True)
    loaded = time.perf_counter()
    segments, info = model.transcribe(np.zeros(16000, dtype=np.float32),
                                     language="en", beam_size=5, vad_filter=False,
                                     condition_on_previous_text=False)
    segments = list(segments)  # Materialize: inference is lazy.
    print(json.dumps({"status": "passed", "load_seconds": loaded-start,
                      "silence_inference_seconds": time.perf_counter()-loaded,
                      "silence_duration_seconds": info.duration,
                      "silence_segments": len(segments),
                      "compute_type": model.model.compute_type,
                      "cpu_supported_types": sorted(ctranslate2.get_supported_compute_types("cpu"))}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    import psutil  # Existing diagnostic dependency; never auto-install.
    report = {"captured_utc": datetime.now(timezone.utc).isoformat(),
              "scope": "Offline cached-model load and one-second generated silence only",
              "representative_speech": False, "network_used": False,
              "packages_installed": False, "model_downloaded": False,
              "python": sys.version.split()[0], "threads": 4,
              "versions": {p: importlib.metadata.version(p) for p in
                           ("faster-whisper", "ctranslate2", "numpy", "psutil")}}
    root = Path.home()/".cache/huggingface/hub/models--Systran--faster-whisper-small"
    snapshots = sorted((root/"snapshots").glob("*"))
    if len(snapshots) != 1:
        raise SystemExit("Expected exactly one existing small-model snapshot; no model selected")
    model = snapshots[0]
    report["snapshot"] = model.name
    report["files"] = []
    for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
        path = model/name
        size = path.stat().st_size  # Follow Hugging Face cache symlinks.
        if not size:
            raise SystemExit("Empty required cached-model file: " + name)
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024*1024), b""):
                digest.update(block)
        report["files"].append({"name": name, "bytes": size, "sha256": digest.hexdigest()})
    report["model_bytes"] = sum(f["bytes"] for f in report["files"])
    report["available_before_bytes"] = psutil.virtual_memory().available
    report["disk_free_before_bytes"] = psutil.disk_usage(str(root.anchor)).free
    # Small single-load probe, not a recommendation for concurrent real work.
    report["limits"] = {"min_start_available_bytes": 1280*1024**2,
                        "min_remaining_available_bytes": 384*1024**2,
                        "max_child_rss_bytes": 1280*1024**2, "timeout_seconds": 90}
    if report["available_before_bytes"] < report["limits"]["min_start_available_bytes"]:
        report["status"] = "blocked_low_memory"
    else:
        started = time.perf_counter()
        proc = subprocess.Popen([sys.executable, "-B", __file__, "--child", str(model)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        observed = psutil.Process(proc.pid)
        peak_rss = peak_private = 0
        cpu_seconds = 0.0
        min_available = report["available_before_bytes"]
        io_counts = None
        stop_reason = None
        while proc.poll() is None:
            try:
                mem = observed.memory_info()
                peak_rss = max(peak_rss, mem.rss)
                peak_private = max(peak_private, getattr(mem, "private", 0))
                cpu = observed.cpu_times()
                cpu_seconds = max(cpu_seconds, cpu.user+cpu.system)
                io_counts = observed.io_counters()._asdict()
                available = psutil.virtual_memory().available
                min_available = min(min_available, available)
                if available < report["limits"]["min_remaining_available_bytes"]:
                    stop_reason = "stopped_low_memory"
                elif mem.rss > report["limits"]["max_child_rss_bytes"]:
                    stop_reason = "stopped_memory_limit"
                elif time.perf_counter()-started > 90:
                    stop_reason = "stopped_timeout"
                if stop_reason:
                    proc.kill()  # Only this diagnostic child, never the app/user processes.
                    break
            except psutil.NoSuchProcess:
                break
            time.sleep(0.1)
        stdout, stderr = proc.communicate(timeout=5)
        elapsed = time.perf_counter()-started
        report.update(wall_seconds=elapsed, sampled_peak_rss_bytes=peak_rss,
                      sampled_peak_private_bytes=peak_private, sampled_cpu_seconds=cpu_seconds,
                      sampled_machine_cpu_fraction=cpu_seconds/(elapsed*psutil.cpu_count()),
                      minimum_available_bytes=min_available, child_io_counters=io_counts,
                      returncode=proc.returncode)
        if stop_reason:
            report["status"] = stop_reason
        elif proc.returncode:
            report.update(status="failed", diagnostic_error=stderr[-2000:])
        else:
            report.update(json.loads(stdout))
    report["disk_free_after_bytes"] = psutil.disk_usage(str(root.anchor)).free
    report["limitations"] = ["Silence is not authorized representative speech footage",
                             "No caption accuracy, crop/render quality or optimum profile established",
                             "100 ms process sampling can miss short peaks; CPU includes imports/load",
                             "Whole-volume free-space difference includes unrelated machine activity",
                             "Global diagnostic runtime is not the project Python 3.12 environment"]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
        handle.write("\n")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "passed" else 2


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(sys.argv[2])
    else:
        raise SystemExit(main())
