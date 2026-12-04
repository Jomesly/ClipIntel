"""Resolve PyPI JSON metadata for this Windows Python; never download/install wheels.

Uses packaging already bundled with pip. This bounded resolver supports the
Phase 1 graph without extras; it fails rather than guessing on conflicts.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from pip._vendor.packaging.markers import default_environment
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.tags import sys_tags
from pip._vendor.packaging.utils import canonicalize_name, parse_wheel_filename
from pip._vendor.packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[2]
CACHE: dict[str, dict] = {}


def metadata(name: str, version: str | None = None) -> dict:
    key = name + ("/" + version if version else "")
    if key not in CACHE:
        request = Request("https://pypi.org/pypi/" + key + "/json", headers={"User-Agent": "ClipIntel-dependency-review/1"})
        with urlopen(request, timeout=30) as response:
            CACHE[key] = json.load(response)
    return CACHE[key]


def resolve() -> None:
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12):
        raise SystemExit("Run with the existing Windows py -3.12 interpreter.")
    direct = [Requirement(line) for line in (ROOT / "requirements-phase1.in").read_text().splitlines()
              if line.strip() and not line.startswith("#")]
    environment = default_environment() | {"extra": ""}
    tags = {tag: rank for rank, tag in enumerate(sys_tags())}
    constraints: dict[str, set[str]] = {}
    selected: dict[str, dict] = {}
    pending = list(direct)
    while pending:
        requirement = pending.pop(0)
        if requirement.extras or requirement.url:
            raise RuntimeError("Extras/URL requirements need separate review: " + str(requirement))
        if requirement.marker and not requirement.marker.evaluate(environment):
            continue
        name = canonicalize_name(requirement.name)
        constraints.setdefault(name, set()).add(str(requirement.specifier))
        specifier = SpecifierSet(",".join(sorted(constraints[name])))
        if name in selected:
            if Version(selected[name]["version"]) not in specifier:
                raise RuntimeError("New constraint conflicts; review exact pins for " + name + ": " + str(specifier))
            continue
        if len(selected) > 80:
            raise RuntimeError("Unexpected dependency expansion: stop for review")
        latest = metadata(name)
        candidates = []
        for value in latest["releases"]:
            try:
                version = Version(value)
            except InvalidVersion:
                continue
            if version in specifier and not version.is_prerelease and not version.is_devrelease:
                candidates.append(version)
        chosen = None
        for version in sorted(candidates, reverse=True):
            document = metadata(name, str(version))
            info = document["info"]
            if environment["python_full_version"] not in SpecifierSet(info.get("requires_python") or ""):
                continue
            wheels = []
            for item in document["urls"]:
                if item["yanked"] or not item["filename"].endswith(".whl"):
                    continue
                if item.get("requires_python") and environment["python_full_version"] not in SpecifierSet(item["requires_python"]):
                    continue
                _, _, _, wheel_tags = parse_wheel_filename(item["filename"])
                overlap = wheel_tags & tags.keys()
                if overlap:
                    wheels.append((min(tags[tag] for tag in overlap), item))
            if not wheels:
                continue
            wheel = min(wheels, key=lambda pair: (pair[0], pair[1]["filename"]))[1]
            requires = [str(req) for text in info.get("requires_dist") or []
                        if not (req := Requirement(text)).marker or req.marker.evaluate(environment)]
            chosen = {"name": name, "version": str(version), "direct": any(canonicalize_name(r.name) == name for r in direct),
                      "license": info.get("license_expression") or info.get("license"),
                      "license_classifiers": [value for value in info.get("classifiers", []) if value.startswith("License")],
                      "requires_python": info.get("requires_python"), "requirements": requires,
                      "metadata_url": f"https://pypi.org/pypi/{name}/{version}/json",
                      "wheel": {key: wheel[key] for key in ("filename", "size", "url", "digests", "upload_time_iso_8601")},
                      "vulnerabilities": document.get("vulnerabilities", [])}
            break
        if chosen is None:
            raise RuntimeError("No compatible unyanked wheel: " + name + str(specifier))
        selected[name] = chosen
        pending.extend(Requirement(text) for text in chosen["requirements"])
    # Check the complete graph, including constraints introduced after a node was chosen.
    for package in selected.values():
        for text in package["requirements"]:
            req = Requirement(text)
            target = selected[canonicalize_name(req.name)]
            if Version(target["version"]) not in req.specifier:
                raise RuntimeError("Unsatisfied edge: " + text)
    packages = sorted(selected.values(), key=lambda item: item["name"])
    output = ROOT / "docs/phase-1"
    output.mkdir(parents=True, exist_ok=True)
    report = {"captured_utc": datetime.now(timezone.utc).isoformat(), "target": environment,
              "method": "PyPI JSON metadata only; no wheel archive/body retrieved or code executed",
              "package_count": len(packages), "compressed_wheel_bytes": sum(p["wheel"]["size"] for p in packages),
              "known_advisories_from_pypi": sum(len(p["vulnerabilities"]) for p in packages), "packages": packages}
    (output / "python-inventory.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lock = ["# Windows x64 / CPython 3.12 only. Proposed; installation requires approval.",
            "# Exact complete graph and selected wheel SHA-256 values from PyPI JSON."]
    for package in packages:
        lock.append(f"{package['name']}=={package['version']} --hash=sha256:{package['wheel']['digests']['sha256']}")
    (ROOT / "requirements-phase1.lock").write_text("\n".join(lock) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("package_count", "compressed_wheel_bytes", "known_advisories_from_pypi")}))
    for package in packages:
        print(f"{package['name']}=={package['version']} ({package['wheel']['size']} bytes; {package['license']})")


if __name__ == "__main__":
    resolve()
