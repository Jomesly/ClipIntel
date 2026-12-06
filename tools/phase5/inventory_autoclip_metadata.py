"""Resolve a Windows CPython 3.12 dependency graph from PyPI/OSV JSON only.

No wheel, sdist, source archive, installer, model, or runtime is downloaded or run.
Artifact sizes and hashes come from PyPI metadata; installed-byte estimates are
explicit heuristics and must be measured after separate download approval.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote

import httpx
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version


PYPI_JSON = 'https://pypi.org/pypi'
OSV_QUERY_BATCH = 'https://api.osv.dev/v1/querybatch'
OSV_VULNERABILITY = 'https://api.osv.dev/v1/vulns'
ROOT_PACKAGE = 'autoclip-mcp'
ROOT_VERSION = '1.6.8'
MAX_BRANCHES_PER_PACKAGE = 100
MAX_OSV_PACKAGE_RECORDS = 500
MAX_OSV_RESPONSE_BYTES = 10_000_000
MAX_OSV_DETAIL_RECORDS = 200
MAX_OSV_PACKAGE_MATCHES = 5_000
MAX_OSV_RENDERED_ITEMS = 10_000
MAX_OSV_REPORT_BYTES = 10_000_000


class ResolutionError(RuntimeError):
    pass


def windows_cp312_environment() -> dict[str, str]:
    environment = default_environment()
    environment.update({
        'implementation_name': 'cpython',
        'implementation_version': '3.12.10',
        'os_name': 'nt',
        'platform_machine': 'AMD64',
        'platform_python_implementation': 'CPython',
        'platform_release': '',
        'platform_system': 'Windows',
        'platform_version': '',
        'python_full_version': '3.12.10',
        'python_version': '3.12',
        'sys_platform': 'win32',
        'extra': '',
    })
    return environment


class PyPIMetadataSource:
    """Access only PyPI JSON metadata endpoints; never follows artifact URLs."""

    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=httpx.Timeout(25.0), trust_env=False, follow_redirects=False)
        self._projects = {}
        self._releases = {}

    def get_project(self, name: str) -> dict:
        key = canonicalize_name(name)
        if key not in self._projects:
            response = self.client.get(f'{PYPI_JSON}/{quote(key, safe="")}/json')
            if response.status_code != 200:
                raise ResolutionError(f'PyPI metadata unavailable for {key}')
            self._projects[key] = response.json()
        return self._projects[key]

    def get_release(self, name: str, version: str) -> dict:
        key = canonicalize_name(name), str(version)
        if key not in self._releases:
            response = self.client.get(f'{PYPI_JSON}/{quote(key[0], safe="")}/{quote(key[1], safe="")}/json')
            if response.status_code != 200:
                raise ResolutionError(f'PyPI release metadata unavailable for {key[0]}=={key[1]}')
            self._releases[key] = response.json()
        return self._releases[key]


def _target_tags():
    tags = list(cpython_tags((3, 12), abis=['cp312', 'abi3'], platforms=['win_amd64']))
    tags.extend(compatible_tags((3, 12), interpreter='cp312', platforms=['win_amd64']))
    return {tag: index for index, tag in enumerate(dict.fromkeys(tags))}


def _python_compatible(spec: str | None, environment: dict[str, str]) -> bool:
    if not spec:
        return True
    try:
        return SpecifierSet(spec).contains(environment['python_full_version'], prereleases=True)
    except (InvalidVersion, ValueError):
        return False


def _select_artifact(release: dict, environment: dict[str, str]) -> dict | None:
    info = release.get('info') or {}
    if not _python_compatible(info.get('requires_python'), environment):
        return None
    tag_rank = _target_tags()
    wheels = []
    sdists = []
    for file in release.get('urls') or ():
        if file.get('yanked'):
            continue
        if not _python_compatible(file.get('requires_python'), environment):
            continue
        kind = file.get('packagetype')
        if kind == 'bdist_wheel':
            try:
                _, _, _, tags = parse_wheel_filename(file['filename'])
            except (InvalidVersion, ValueError, KeyError):
                continue
            ranks = [tag_rank[tag] for tag in tags if tag in tag_rank]
            if ranks:
                wheels.append((min(ranks), file))
        elif kind == 'sdist':
            sdists.append(file)
    if wheels:
        return min(wheels, key=lambda row: (row[0], row[1]['filename']))[1]
    return sorted(sdists, key=lambda file: file['filename'])[0] if sdists else None


def _requirements_satisfied(requirements: list[Requirement], version: str) -> bool:
    try:
        parsed = Version(version)
    except InvalidVersion:
        return False
    for requirement in requirements:
        if requirement.url:
            return False
        if requirement.specifier and not requirement.specifier.contains(parsed, prereleases=True):
            return False
    return True


def _active_requirement(raw: str, environment: dict[str, str], extra: str) -> Requirement | None:
    try:
        requirement = Requirement(raw)
    except Exception as error:
        raise ResolutionError('Malformed Requires-Dist metadata') from error
    if requirement.url:
        raise ResolutionError('Direct URL requirements are outside the metadata-only resolver scope')
    if requirement.marker and not requirement.marker.evaluate({**environment, 'extra': extra}):
        return None
    return requirement


def _candidate_versions(source, name: str, requirements: list[Requirement], environment: dict[str, str]):
    project = source.get_project(name)
    candidates = []
    for raw_version, file_rows in (project.get('releases') or {}).items():
        try:
            version = Version(raw_version)
        except InvalidVersion:
            continue
        if not _requirements_satisfied(requirements, raw_version):
            continue
        exact_pin = any(
            spec.operator in {'==', '==='} and not spec.version.endswith('.*')
            for req in requirements for spec in req.specifier
        )
        if not exact_pin and version.is_prerelease:
            continue
        if file_rows and not any(not row.get('yanked') and _python_compatible(row.get('requires_python'), environment) for row in file_rows):
            continue
        candidates.append(version)
    return sorted(candidates, reverse=True)[:MAX_BRANCHES_PER_PACKAGE]


def resolve_metadata_graph(root_requirement: str, *, source, environment: dict[str, str] | None = None) -> dict:
    """Resolve active dependency constraints without downloading distribution files."""
    target = environment or windows_cp312_environment()
    try:
        root = Requirement(root_requirement)
    except Exception as error:
        raise ResolutionError('Invalid root requirement') from error
    root_name = canonicalize_name(root.name)
    requirements = {root_name: {str(root): root}}
    selected: dict[str, str] = {}
    metadata: dict[tuple[str, str], dict] = {}
    expanded: set[tuple[str, str]] = set()
    attempts = 0

    def search(selected_state, requirement_state, expanded_state):
        nonlocal attempts
        selected_state = dict(selected_state)
        requirement_state = {name: dict(rows) for name, rows in requirement_state.items()}
        expanded_state = set(expanded_state)

        progress = True
        while progress:
            progress = False
            for name, version in list(selected_state.items()):
                if not _requirements_satisfied(list(requirement_state.get(name, {}).values()), version):
                    return None
                cache_key = name, version
                if cache_key not in metadata:
                    metadata[cache_key] = source.get_release(name, version)
                release = metadata[cache_key]
                info = release.get('info') or {}
                incoming_extras = {extra for req in requirement_state.get(name, {}).values() for extra in req.extras}
                for extra in sorted({''} | incoming_extras):
                    marker_key = name, extra
                    if marker_key in expanded_state:
                        continue
                    expanded_state.add(marker_key)
                    for raw in info.get('requires_dist') or ():
                        dependency = _active_requirement(raw, target, extra)
                        if dependency is None:
                            continue
                        dep_name = canonicalize_name(dependency.name)
                        key = str(dependency)
                        if key not in requirement_state.setdefault(dep_name, {}):
                            requirement_state[dep_name][key] = dependency
                            progress = True

        unresolved = sorted(name for name in requirement_state if name not in selected_state)
        if not unresolved:
            return selected_state, requirement_state, expanded_state

        def priority(name):
            rows = list(requirement_state[name].values())
            exact_count = sum(
                1 for req in rows for spec in req.specifier
                if spec.operator in {'==', '==='} and not spec.version.endswith('.*')
            )
            return (-exact_count, -len(rows), name)

        name = min(unresolved, key=priority)
        attempts += 1
        if attempts > 20_000:
            raise ResolutionError('Metadata solver exceeded its bounded search')
        reqs = list(requirement_state[name].values())
        candidates = _candidate_versions(source, name, reqs, target)
        for version in candidates:
            release = source.get_release(name, str(version))
            artifact = _select_artifact(release, target)
            if artifact is None:
                continue
            next_selected = dict(selected_state)
            next_selected[name] = str(version)
            result = search(next_selected, requirement_state, expanded_state)
            if result is not None:
                return result
        return None

    result = search(selected, requirements, expanded)
    if result is None:
        raise ResolutionError('Could not resolve a compatible Windows CPython 3.12 dependency graph')
    resolved, resolved_requirements, _ = result

    packages = []
    for name, version in sorted(resolved.items()):
        release = metadata.get((name, version)) or source.get_release(name, version)
        info = release.get('info') or {}
        artifact = _select_artifact(release, target)
        if artifact is None:
            raise ResolutionError(f'No compatible artifact remains for {name}=={version}')
        artifact_hash = (artifact.get('digests') or {}).get('sha256')
        if not isinstance(artifact_hash, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', artifact_hash):
            raise ResolutionError(f'Missing valid SHA-256 artifact digest for {name}=={version}')
        artifact_size = artifact.get('size')
        if type(artifact_size) is not int or artifact_size < 0:
            raise ResolutionError(f'Missing valid artifact size for {name}=={version}')
        license_value = info.get('license_expression') or info.get('license')
        license_classifiers = [
            classifier.rsplit(' :: ', 1)[-1]
            for classifier in info.get('classifiers') or ()
            if classifier.startswith('License ::')
        ]
        active_requires = []
        contexts = {''} | {extra for req in resolved_requirements.get(name, {}).values() for extra in req.extras}
        for extra in contexts:
            for raw in info.get('requires_dist') or ():
                dependency = _active_requirement(raw, target, extra)
                if dependency is not None:
                    rendered = str(dependency)
                    if rendered not in active_requires:
                        active_requires.append(rendered)
        packages.append({
            'name': info.get('name') or name,
            'normalized_name': name,
            'version': version,
            'artifact_filename': artifact.get('filename'),
            'artifact_type': artifact.get('packagetype'),
            'artifact_size_bytes': artifact_size,
            'sha256': artifact_hash.lower(),
            'license_metadata': license_value,
            'license_classifiers': license_classifiers,
            'license_status': 'metadata_present' if license_value or license_classifiers else 'metadata_missing',
            'requires_python': info.get('requires_python'),
            'selected_requires_dist': sorted(active_requires),
            'build_required': artifact.get('packagetype') == 'sdist',
            'wheel_yanked': bool(artifact.get('yanked')),
        })

    lock_lines = [f"{package['normalized_name']}=={package['version']} --hash=sha256:{package['sha256']}" for package in packages]
    return {
        'root_requirement': str(root),
        'target': 'Windows x64 / CPython 3.12.10',
        'packages': packages,
        'lock_lines': lock_lines,
        'artifact_download_bytes': sum(package['artifact_size_bytes'] or 0 for package in packages),
        'solver_attempts': attempts,
    }


def query_osv_advisories(packages: list[dict], *, client: httpx.Client | None = None) -> dict:
    if any(
        type(limit) is not int or limit <= 0
        for limit in (
            MAX_OSV_PACKAGE_RECORDS,
            MAX_OSV_RESPONSE_BYTES,
            MAX_OSV_DETAIL_RECORDS,
            MAX_OSV_PACKAGE_MATCHES,
            MAX_OSV_RENDERED_ITEMS,
            MAX_OSV_REPORT_BYTES,
        )
    ):
        raise ResolutionError('OSV package, response, detail-record, match, rendered-item, and report limits must be positive integers')
    if not isinstance(packages, list) or len(packages) > MAX_OSV_PACKAGE_RECORDS:
        raise ResolutionError('OSV package count exceeds its configured limit')
    for package in packages:
        if (
            not isinstance(package, dict)
            or not isinstance(package.get('normalized_name'), str)
            or not package['normalized_name']
            or len(package['normalized_name']) > 200
            or not isinstance(package.get('version'), str)
            or not package['version']
            or len(package['version']) > 200
        ):
            raise ResolutionError('OSV package query metadata is invalid')
    owned_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(30.0), trust_env=False, follow_redirects=False)
    try:
        queries = [
            {'package': {'name': row['normalized_name'], 'ecosystem': 'PyPI'}, 'version': row['version']}
            for row in packages
        ]
        consumed_bytes = 0
        rendered_item_count = 0
        matched_by_package = {}
        total_matches = 0

        def bounded_items(rows, *, label: str):
            nonlocal rendered_item_count
            if not isinstance(rows, list):
                raise ResolutionError(f'OSV returned malformed {label}')
            rendered_item_count += len(rows)
            if rendered_item_count > MAX_OSV_RENDERED_ITEMS:
                raise ResolutionError('OSV rendered metadata item count exceeded its configured limit')
            return rows

        def read_bounded_json(response, *, failure_label: str):
            nonlocal consumed_bytes
            response_body = bytearray()
            for chunk in response.iter_bytes():
                if consumed_bytes + len(chunk) > MAX_OSV_RESPONSE_BYTES:
                    raise ResolutionError('OSV response exceeded its configured byte limit')
                consumed_bytes += len(chunk)
                response_body.extend(chunk)
            try:
                return json.loads(response_body)
            except (ValueError, RecursionError):
                raise ResolutionError(f'OSV returned malformed {failure_label} JSON metadata') from None

        for offset in range(0, len(queries), 100):
            batch = queries[offset:offset + 100]
            with http.stream('POST', OSV_QUERY_BATCH, json={'queries': batch}) as response:
                if response.status_code != 200:
                    raise ResolutionError('OSV metadata query failed')
                body = read_bounded_json(response, failure_label='batch')
            if not isinstance(body, dict):
                raise ResolutionError('OSV returned malformed batch metadata')
            results = body.get('results')
            if not isinstance(results, list) or len(results) != len(batch):
                raise ResolutionError('OSV returned an incomplete OSV batch')
            for index, result in enumerate(results):
                if not isinstance(result, dict):
                    raise ResolutionError('OSV returned malformed package results')
                rows = result.get('vulns', [])
                if not isinstance(rows, list):
                    raise ResolutionError('OSV returned malformed package results')
                rows = bounded_items(rows, label='package results')
                if rows:
                    package = packages[offset + index]
                    package_seen = set()
                    for vulnerability in rows:
                        if not isinstance(vulnerability, dict) or not isinstance(vulnerability.get('id'), str):
                            raise ResolutionError('OSV returned malformed vulnerability metadata')
                        identifier = vulnerability['id']
                        if identifier in package_seen:
                            continue
                        package_seen.add(identifier)
                        total_matches += 1
                        if total_matches > MAX_OSV_PACKAGE_MATCHES:
                            raise ResolutionError('OSV package match count exceeded its configured limit')
                        matched_by_package.setdefault(package['normalized_name'], []).append((package, identifier))

        vulnerability_ids = sorted({identifier for matches in matched_by_package.values() for _, identifier in matches})
        if len(vulnerability_ids) > MAX_OSV_DETAIL_RECORDS:
            raise ResolutionError('OSV advisory detail count exceeded its configured limit')

        details_by_id = {}
        for identifier in vulnerability_ids:
            if not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', identifier):
                raise ResolutionError('OSV returned an invalid vulnerability identifier')
            with http.stream('GET', f'{OSV_VULNERABILITY}/{quote(identifier, safe="")}') as response:
                if response.status_code != 200:
                    raise ResolutionError('OSV vulnerability detail query failed')
                detail = read_bounded_json(response, failure_label='vulnerability detail')
            if not isinstance(detail, dict) or detail.get('id') != identifier:
                raise ResolutionError('OSV returned mismatched vulnerability detail')
            details_by_id[identifier] = detail

        rendered_details = {}
        for identifier, vulnerability in details_by_id.items():
            raw_affected = vulnerability.get('affected')
            if raw_affected is None:
                raw_affected = []
            raw_affected = bounded_items(raw_affected, label='affected-version metadata')
            affected_ranges = []
            for affected in raw_affected:
                if not isinstance(affected, dict):
                    raise ResolutionError('OSV returned malformed affected-version metadata')
                affected_package = affected.get('package') or {}
                if not isinstance(affected_package, dict):
                    raise ResolutionError('OSV returned malformed affected package metadata')
                raw_ranges = affected.get('ranges') or []
                raw_ranges = bounded_items(raw_ranges, label='affected ranges')
                rendered_ranges = []
                for version_range in raw_ranges:
                    if not isinstance(version_range, dict):
                        raise ResolutionError('OSV returned malformed affected ranges')
                    raw_events = bounded_items(version_range.get('events') or [], label='affected range events')
                    events = []
                    for event in raw_events:
                        if not isinstance(event, dict):
                            raise ResolutionError('OSV returned malformed affected range events')
                        safe_event = {
                            key: value for key, value in event.items()
                            if key in {'introduced', 'fixed', 'last_affected', 'limit'} and isinstance(value, str)
                        }
                        if safe_event:
                            events.append(safe_event)
                    rendered_ranges.append({
                        'type': version_range.get('type') if isinstance(version_range.get('type'), str) else None,
                        'events': events,
                    })
                versions = affected.get('versions')
                if versions is not None:
                    versions = bounded_items(versions, label='affected version list')
                    if any(not isinstance(value, str) for value in versions):
                        raise ResolutionError('OSV returned malformed affected version list')
                affected_ranges.append({
                    'package': affected_package.get('name') if isinstance(affected_package.get('name'), str) else 'unknown',
                    'ecosystem': affected_package.get('ecosystem') if isinstance(affected_package.get('ecosystem'), str) else 'unknown',
                    'ranges': rendered_ranges,
                })
            aliases = vulnerability.get('aliases') or []
            aliases = bounded_items(aliases, label='vulnerability aliases')
            if any(not isinstance(alias, str) for alias in aliases):
                raise ResolutionError('OSV returned malformed vulnerability aliases')
            severity = vulnerability.get('severity') or []
            severity = bounded_items(severity, label='severity metadata')
            if any(
                not isinstance(item, dict)
                or not isinstance(item.get('type'), str)
                or not isinstance(item.get('score'), str)
                or len(item['type']) > 32
                or len(item['score']) > 512
                for item in severity
            ):
                raise ResolutionError('OSV returned malformed severity metadata')
            severity = [{'type': item['type'], 'score': item['score']} for item in severity]
            modified = vulnerability.get('modified')
            if modified is not None:
                if not isinstance(modified, str) or len(modified) > 64:
                    raise ResolutionError('OSV returned malformed modified timestamp metadata')
                try:
                    parsed_modified = datetime.fromisoformat(modified.replace('Z', '+00:00'))
                except ValueError:
                    raise ResolutionError('OSV returned malformed modified timestamp metadata') from None
                if parsed_modified.tzinfo is None:
                    raise ResolutionError('OSV returned malformed modified timestamp metadata')
            raw_database_specific = vulnerability.get('database_specific') or {}
            if not isinstance(raw_database_specific, dict):
                raise ResolutionError('OSV returned malformed database-specific metadata')
            database_specific = {
                key: value for key, value in raw_database_specific.items()
                if key in {'severity', 'cwe_ids', 'github_reviewed', 'github_reviewed_at', 'nvd_published_at'}
                and isinstance(value, (str, bool, list))
                and (not isinstance(value, list) or all(isinstance(item, str) for item in value))
            }
            summary = vulnerability.get('summary') or ''
            if not isinstance(summary, str):
                raise ResolutionError('OSV returned malformed summary metadata')
            database_field_types = {
                'severity': str,
                'cwe_ids': list,
                'github_reviewed': bool,
                'github_reviewed_at': str,
                'nvd_published_at': str,
            }
            for key, expected_type in database_field_types.items():
                if key in raw_database_specific and raw_database_specific[key] is not None and type(raw_database_specific[key]) is not expected_type:
                    raise ResolutionError('OSV returned malformed database-specific metadata')
            if raw_database_specific.get('cwe_ids') is not None and any(not isinstance(item, str) for item in raw_database_specific['cwe_ids']):
                raise ResolutionError('OSV returned malformed database-specific metadata')
            if raw_database_specific.get('cwe_ids') is not None:
                bounded_items(raw_database_specific['cwe_ids'], label='database-specific metadata')
            rendered_details[identifier] = {
                'id': identifier,
                'source_url': f'https://osv.dev/vulnerability/{identifier}',
                'aliases': aliases,
                'modified': modified,
                'summary': summary[:500],
                'severity': severity,
                'database_specific': database_specific,
                'affected_ranges': affected_ranges,
                'affected_range_status': 'provided' if any(row['ranges'] for row in affected_ranges) else 'missing_or_empty',
            }

        found = {}
        for package_name, matches in matched_by_package.items():
            found[package_name] = [
                {
                    'id': identifier,
                    'selected_version': package['version'],
                    'match_confirmed_by_query': True,
                    'affected_range_status': rendered_details[identifier]['affected_range_status'],
                }
                for package, identifier in matches
            ]
        report = {'source': OSV_QUERY_BATCH, 'status': 'checked', 'advisories': found, 'details': rendered_details}
        report_size = 0
        # ensure_ascii keeps encoded JSON chunks ASCII, so character count equals byte count.
        for chunk in json.JSONEncoder(indent=2, sort_keys=True).iterencode(report):
            report_size += len(chunk)
            if report_size > MAX_OSV_REPORT_BYTES:
                raise ResolutionError('OSV rendered report exceeded its configured byte limit')
        return report
    finally:
        if owned_client:
            http.close()


def build_inventory_report(*, source=None, checked_at: datetime | None = None) -> dict:
    resolver_source = source or PyPIMetadataSource()
    graph = resolve_metadata_graph(f'{ROOT_PACKAGE}=={ROOT_VERSION}', source=resolver_source)
    try:
        advisories = query_osv_advisories(graph['packages'])
    except (httpx.HTTPError, ResolutionError, ValueError):
        advisories = {'source': OSV_QUERY_BATCH, 'status': 'unavailable', 'advisories': {}}
    wheel_size = sum(row['artifact_size_bytes'] or 0 for row in graph['packages'] if row['artifact_type'] == 'bdist_wheel')
    sdist_size = sum(row['artifact_size_bytes'] or 0 for row in graph['packages'] if row['artifact_type'] == 'sdist')
    advisories_by_package = advisories.get('advisories') or {}
    advisory_status_checked = advisories.get('status') == 'checked'
    advisory_count = sum(len(rows) for rows in advisories_by_package.values()) if advisory_status_checked else None
    advisory_package_count = len(advisories_by_package) if advisory_status_checked else None
    source_archives = [
        {
            'normalized_name': row['normalized_name'],
            'version': row['version'],
            'filename': row['artifact_filename'],
            'size_bytes': row['artifact_size_bytes'],
            'sha256': row['sha256'],
        }
        for row in graph['packages'] if row['artifact_type'] == 'sdist'
    ]
    missing_license_metadata = [
        row['normalized_name'] for row in graph['packages'] if row['license_status'] == 'metadata_missing'
    ]
    gate_reasons = [
        'artifact files have not been downloaded or inspected',
        'installed and scratch sizes are not measured',
        'third-party license metadata is not a legal license review',
        'source-distribution build requirements are unresolved',
        'runtime filesystem, network, and child-process containment has not been proven',
    ]
    if advisories.get('status') != 'checked':
        gate_reasons.append('OSV advisory status is unavailable')
    elif advisory_count:
        gate_reasons.append(f'{advisory_count} OSV advisory records across {len(advisories_by_package)} package groups require range and severity review')
    return {
        'schema_version': 1,
        'checked_at_utc': (checked_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        'metadata_only': True,
        'package_artifacts_downloaded': False,
        'packages_installed': False,
        'target': graph['target'],
        'root_requirement': graph['root_requirement'],
        'packages': graph['packages'],
        'lock_lines': graph['lock_lines'],
        'artifact_download_bytes': graph['artifact_download_bytes'],
        'artifact_size_scope': 'Selected runtime distribution artifacts only; unresolved PEP 517 build dependencies are excluded.',
        'estimated_installed_bytes_heuristic': wheel_size * 4 + sdist_size * 8,
        'pip_cache_bytes_if_retained': graph['artifact_download_bytes'],
        'scratch_bytes_allowance': 2_000_000_000,
        'scratch_allowance_source': 'docs/phase-5/DEPENDENCIES.md provisional 2 GB allowance; not measured',
        'installed_size_method': 'Heuristic only: 4x selected wheel archive sizes and 8x selected sdist sizes; metadata has no unpacked size. Must be measured after separate artifact-download approval.',
        'license_review': {
            'status': 'not_performed',
            'source': 'PyPI JSON metadata only; artifacts and upstream license texts were not inspected',
            'license_metadata_is_legal_clearance': False,
            'packages_with_license_metadata': len(graph['packages']) - len(missing_license_metadata),
            'packages_missing_license_metadata': missing_license_metadata,
        },
        'source_distribution_build': {
            'status': 'unresolved',
            'artifacts_requiring_build': source_archives,
            'build_dependencies_inspected': False,
            'reason': 'PEP 517 build-system metadata is inside source archives; no source archive was downloaded or inspected',
        },
        'advisory_record_count': advisory_count,
        'advisory_count_note': 'Unknown when OSV status is unavailable; otherwise raw records, where aliases can make multiple records refer to one underlying vulnerability.',
        'advisory_package_count': advisory_package_count,
        'osv_query_limits': {
            'package_records': MAX_OSV_PACKAGE_RECORDS,
            'total_decoded_response_bytes': MAX_OSV_RESPONSE_BYTES,
            'unique_detail_records': MAX_OSV_DETAIL_RECORDS,
            'package_advisory_matches': MAX_OSV_PACKAGE_MATCHES,
            'rendered_items': MAX_OSV_RENDERED_ITEMS,
            'rendered_report_bytes': MAX_OSV_REPORT_BYTES,
        },
        'advisories': advisories,
        'resolver_attempts': graph['solver_attempts'],
        'install_gate': 'BLOCKED: ' + '; '.join(gate_reasons) + '.',
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='Optional JSON report path; defaults to stdout')
    args = parser.parse_args(argv)
    try:
        report = build_inventory_report()
    except (httpx.HTTPError, ResolutionError) as error:
        parser.error(str(error))
    serialized = json.dumps(report, indent=2, sort_keys=True) + '\n'
    if args.output:
        args.output.write_text(serialized, encoding='utf-8')
    else:
        sys.stdout.write(serialized)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
