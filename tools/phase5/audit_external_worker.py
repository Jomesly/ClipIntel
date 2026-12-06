"""Read-only heuristic scanner for an isolated worker source tree.

This tool never imports or executes scanned code and never establishes runtime
containment. A clean report is only a source-review aid; it cannot enable a worker.
"""

import argparse
import ast
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys


MAX_SOURCE_FILES = 20_000
MAX_FILE_BYTES = 2_000_000
MAX_TOTAL_BYTES = 50_000_000
MAX_FINDINGS = 2_000

_MODULE_CATEGORIES = {
    'requests': 'network',
    'httpx': 'network',
    'httpcore': 'network',
    'aiohttp': 'network',
    'urllib': 'network',
    'urllib3': 'network',
    'socket': 'network',
    'websockets': 'network',
    'ftplib': 'network',
    'smtplib': 'network',
    'sentry_sdk': 'telemetry',
    'posthog': 'telemetry',
    'mixpanel': 'telemetry',
    'analytics': 'telemetry',
    'playwright': 'browser_automation',
    'selenium': 'browser_automation',
    'webbrowser': 'browser_automation',
    'subprocess': 'process_execution',
    'pip': 'runtime_install',
    'ensurepip': 'runtime_install',
    'huggingface_hub': 'model_install',
    'transformers': 'model_runtime_or_download',
    'keyring': 'credential_persistence',
}
_CALL_CATEGORIES = {
    'eval': 'dynamic_execution',
    'exec': 'dynamic_execution',
    'compile': 'dynamic_execution',
    '__import__': 'dynamic_execution',
    'import_module': 'dynamic_execution',
    'system': 'process_execution',
    'popen': 'process_execution',
    'spawn': 'process_execution',
    'snapshot_download': 'model_install',
    'hf_hub_download': 'model_install',
    'from_pretrained': 'model_runtime_or_download',
    'download': 'network_or_install',
    'install': 'runtime_install',
    'urlretrieve': 'network',
    'publish': 'publication',
    'upload': 'publication',
    'submit': 'publication',
}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    category: str
    symbol: str


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _dotted_name(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f'{parent}.{node.attr}' if parent else node.attr
    return ''


def _module_category(module: str) -> str | None:
    root = module.split('.', 1)[0].lower()
    return _MODULE_CATEGORIES.get(root)


def audit_source(source_root: Path) -> dict:
    """Read Python ASTs under source_root; do not import, execute, or mutate them."""
    root = Path(source_root).absolute()
    if _is_link(root) or not root.is_dir():
        raise ValueError('Source root must be an existing non-linked directory')
    root = root.resolve(strict=True)

    findings: list[Finding] = []
    scanned = 0
    total_bytes = 0
    walk_errors = []

    def add(path: Path, category: str, symbol: str, line: int = 0):
        if len(findings) < MAX_FINDINGS:
            findings.append(Finding(path.relative_to(root).as_posix(), line, category, symbol[:160]))

    def onerror(error):
        walk_errors.append(str(getattr(error, 'filename', '') or 'unreadable-path'))

    for directory, subdirs, filenames in os.walk(root, topdown=True, followlinks=False, onerror=onerror):
        directory_path = Path(directory)
        kept_dirs = []
        for name in sorted(subdirs):
            child = directory_path / name
            if _is_link(child):
                add(child, 'linked_source_skipped', 'directory symlink or junction')
            else:
                kept_dirs.append(name)
        subdirs[:] = kept_dirs

        for name in sorted(filenames):
            path = directory_path / name
            if path.suffix.lower() != '.py':
                continue
            scanned += 1
            if scanned > MAX_SOURCE_FILES:
                add(path, 'scan_limit', 'source file count exceeds scanner limit')
                break
            if _is_link(path):
                add(path, 'linked_source_skipped', 'source symlink or junction')
                continue
            try:
                size = path.stat(follow_symlinks=False).st_size
            except OSError:
                add(path, 'unreadable_source', 'stat failed')
                continue
            if size > MAX_FILE_BYTES:
                add(path, 'scan_limit', 'source file exceeds scanner byte limit')
                continue
            total_bytes += size
            if total_bytes > MAX_TOTAL_BYTES:
                add(path, 'scan_limit', 'source tree exceeds scanner byte limit')
                break
            try:
                source = path.read_text(encoding='utf-8')
                tree = ast.parse(source, filename=path.name)
            except (OSError, UnicodeError, SyntaxError):
                add(path, 'source_parse_error', 'source could not be parsed as UTF-8 Python')
                continue

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        category = _module_category(alias.name)
                        if category:
                            add(path, category, alias.name, node.lineno)
                elif isinstance(node, ast.ImportFrom):
                    category = _module_category(node.module or '')
                    if category:
                        add(path, category, node.module or '', node.lineno)
                elif isinstance(node, ast.Call):
                    name = _dotted_name(node.func)
                    leaf = name.rsplit('.', 1)[-1].lower()
                    category = _CALL_CATEGORIES.get(leaf)
                    if name in {'os.system', 'os.popen', 'os.execv', 'os.execve', 'os.spawnv', 'os.spawnve'}:
                        category = 'process_execution'
                    if category:
                        add(path, category, name, node.lineno)

    if not scanned:
        add(root, 'no_python_sources', 'source tree contains no Python files')
    for _ in walk_errors:
        add(root, 'unreadable_source', 'source tree contains unreadable paths')
    findings.sort(key=lambda finding: (finding.path, finding.line, finding.category, finding.symbol))
    return {
        'source_files_scanned': min(scanned, MAX_SOURCE_FILES),
        'source_bytes_scanned': min(total_bytes, MAX_TOTAL_BYTES),
        'findings': [finding.__dict__ for finding in findings],
        'runtime_containment_proven': False,
        'safe_to_enable': False,
        'scope_note': 'Static AST review only; this report does not prove filesystem, network, or child-process containment.',
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = audit_source(args.source_root)
    except ValueError as error:
        parser.error(str(error))
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write('\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
