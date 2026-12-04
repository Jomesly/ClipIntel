"""Bounded installed-tool smoke test. Generated patterns/tones, never creator footage."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from time import perf_counter


def main() -> int:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        print("BLOCKED: ffmpeg/ffprobe missing; nothing installed.", file=sys.stderr)
        return 2
    base = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "ClipIntel" / "phase0-benchmarks"
    base.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(base).free < 2_000_000_000:
        print("BLOCKED: less than 2 GB free; nothing rendered.", file=sys.stderr)
        return 2
    work = Path(tempfile.mkdtemp(prefix="cpu-smoke-", dir=base))
    output = work / "generated-pattern-and-tone.mp4"
    command = [ffmpeg, "-hide_banner", "-nostdin", "-n", "-benchmark",
               "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
               "-t", "10", "-map", "0:v:0", "-map", "1:a:0",
               "-vf", "crop=608:1080:(iw-608)/2:0,scale=1080:1920",
               "-c:v", "libx264", "-threads", "4", "-preset", "medium", "-crf", "22",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
               "-movflags", "+faststart", str(output)]
    report = {"captured_at_utc": datetime.now(timezone.utc).isoformat(),
              "kind": "generated-pattern CPU render smoke; not representative speech/video benchmark",
              "synthetic_test_only": True, "encoder": "libx264", "threads": 4,
              "preset": "medium", "crf": 22, "duration_seconds": 10,
              "network_used": False, "packages_installed": False,
              "artifact_relative_to_localappdata": str(output.relative_to(base.parent.parent)),
              "command_arguments": [Path(ffmpeg).name, *command[1:-1], "<unique-appdata-output.mp4>"],
              "limitations": ["No transcription, subtitles, real source decode or human quality acceptance.",
                              "Not evidence of production render speed, campaign compliance or Phase 6 completion.",
                              "No existing files overwritten or deleted; generated artifacts retained outside repository."]}
    started = perf_counter()
    try:
        encode = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        report["elapsed_seconds"] = round(perf_counter() - started, 3)
        report["encode_returncode"] = encode.returncode
        report["ffmpeg_benchmark"] = [line for line in encode.stderr.splitlines() if line.startswith("bench:")]
        if encode.returncode != 0:
            raise RuntimeError("encode failed: " + encode.stderr[-2000:])
        probe = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)],
                               capture_output=True, text=True, timeout=20, check=True)
        metadata = json.loads(probe.stdout)
        video = next(s for s in metadata["streams"] if s["codec_type"] == "video")
        audio = next(s for s in metadata["streams"] if s["codec_type"] == "audio")
        checks = {"video_h264": video["codec_name"] == "h264",
                  "dimensions_1080_1920": (video["width"], video["height"]) == (1080, 1920),
                  "pixel_format_yuv420p": video["pix_fmt"] == "yuv420p",
                  "audio_aac_48khz": audio["codec_name"] == "aac" and audio["sample_rate"] == "48000",
                  "duration_10s": abs(float(metadata["format"]["duration"]) - 10) < 0.15,
                  "nonempty_file": output.stat().st_size > 0}
        decode = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-i", str(output),
                                 "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
                                capture_output=True, text=True, timeout=60, check=False)
        checks["full_decode"] = decode.returncode == 0 and not decode.stderr.strip()
        report.update(checks=checks, passed=all(checks.values()), bytes=output.stat().st_size,
                      sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                      output_summary={"video_codec": video["codec_name"], "width": video["width"],
                                      "height": video["height"], "pixel_format": video["pix_fmt"],
                                      "audio_codec": audio["codec_name"], "sample_rate": audio["sample_rate"],
                                      "duration_seconds": float(metadata["format"]["duration"])})
    except (subprocess.SubprocessError, RuntimeError, OSError, ValueError, KeyError, StopIteration) as exc:
        report.update(passed=False, error=str(exc))
    (work / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "elapsed_seconds": report.get("elapsed_seconds"),
                      "checks": report.get("checks"), "report": str(work / "report.json")}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
