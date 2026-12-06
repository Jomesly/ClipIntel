"""Metadata-only dependency resolver fixtures; no package artifacts are fetched."""

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest


def _inventory_module():
    path = Path(__file__).resolve().parents[3] / 'tools' / 'phase5' / 'inventory_autoclip_metadata.py'
    spec = importlib.util.spec_from_file_location('inventory_autoclip_metadata_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release(name, version, requires=(), *, license_name='MIT'):
    filename = f'{name.replace("-", "_")}-{version}-py3-none-any.whl'
    return {
        'info': {
            'name': name,
            'version': version,
            'requires_dist': list(requires),
            'requires_python': '>=3.11',
            'license': license_name,
            'license_expression': None,
            'classifiers': [],
        },
        'urls': [{
            'filename': filename,
            'packagetype': 'bdist_wheel',
            'size': 100,
            'digests': {'sha256': (name + version).encode().hex()[:64].ljust(64, '0')},
            'requires_python': '>=3.11',
            'yanked': False,
        }],
    }


class FakeMetadataSource:
    def __init__(self, releases):
        self.releases = releases

    def get_project(self, name):
        versions = {version: [] for package, version in self.releases if package == name}
        return {'releases': versions}

    def get_release(self, name, version):
        return self.releases[(name, version)]


def test_resolver_expands_platform_markers_extras_and_constraints():
    mod = _inventory_module()
    source = FakeMetadataSource({
        ('root-worker', '1.0'): _release('root-worker', '1.0', ['worker==1.0']),
        ('worker', '1.0'): _release('worker', '1.0', [
            'platform-lib[feature]>=1.0,<2; sys_platform == "win32"',
            'linux-only==1.0; sys_platform == "linux"',
        ]),
        ('platform-lib', '1.2'): _release('platform-lib', '1.2', [
            'base-lib==1.5',
            'extra-lib==2.0; extra == "feature"',
        ]),
        ('base-lib', '1.5'): _release('base-lib', '1.5'),
        ('base-lib', '2.0'): _release('base-lib', '2.0'),
        ('extra-lib', '2.0'): _release('extra-lib', '2.0'),
        ('linux-only', '1.0'): _release('linux-only', '1.0'),
    })

    result = mod.resolve_metadata_graph(
        'root-worker==1.0',
        source=source,
        environment=mod.windows_cp312_environment(),
    )

    assert {package['name'] for package in result['packages']} == {
        'base-lib', 'extra-lib', 'platform-lib', 'root-worker', 'worker',
    }
    assert next(package for package in result['packages'] if package['name'] == 'base-lib')['version'] == '1.5'
    assert all(package['sha256'] and package['artifact_size_bytes'] == 100 for package in result['packages'])


def test_resolver_fails_closed_when_metadata_constraints_conflict():
    mod = _inventory_module()
    source = FakeMetadataSource({
        ('root-worker', '1.0'): _release('root-worker', '1.0', ['dep==1.0', 'dep==2.0']),
        ('dep', '1.0'): _release('dep', '1.0'),
        ('dep', '2.0'): _release('dep', '2.0'),
    })
    with pytest.raises(mod.ResolutionError, match='conflict|resolve'):
        mod.resolve_metadata_graph('root-worker==1.0', source=source, environment=mod.windows_cp312_environment())


def test_osv_report_preserves_selected_version_affected_ranges():
    mod = _inventory_module()
    package = {'normalized_name': 'example', 'version': '1.2.3'}
    vulnerability = {
        'id': 'GHSA-test-0000-0000',
        'aliases': ['CVE-2026-00001'],
        'modified': '2026-12-01T00:00:00Z',
        'summary': 'Fixture advisory',
        'severity': [],
        'database_specific': {'severity': 'HIGH', 'cwe_ids': ['CWE-400'], 'ignored': {'secret': 'not copied'}},
        'affected': [{
            'package': {'ecosystem': 'PyPI', 'name': 'example'},
            'ranges': [{
                'type': 'ECOSYSTEM',
                'events': [{'introduced': '0'}, {'fixed': '1.2.4'}],
            }],
            'versions': ['1.2.3'],
        }],
    }
    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [{'vulns': [{'id': vulnerability['id']}]}]})
        if request.url.path.endswith(vulnerability['id']):
            return httpx.Response(200, json=vulnerability)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        report = mod.query_osv_advisories([package], client=client)

    advisory = report['advisories']['example'][0]
    assert advisory == {
        'id': 'GHSA-test-0000-0000',
        'selected_version': '1.2.3',
        'match_confirmed_by_query': True,
        'affected_range_status': 'provided',
    }
    detail = report['details']['GHSA-test-0000-0000']
    assert detail['database_specific'] == {'severity': 'HIGH', 'cwe_ids': ['CWE-400']}
    assert detail['affected_ranges'] == [{
        'package': 'example',
        'ecosystem': 'PyPI',
        'ranges': [{'type': 'ECOSYSTEM', 'events': [{'introduced': '0'}, {'fixed': '1.2.4'}]}],
    }]


def test_osv_duplicate_ids_are_emitted_once_per_package():
    mod = _inventory_module()
    vulnerability_id = 'GHSA-test-0000-0000'
    detail_gets = []
    detail = {
        'id': vulnerability_id,
        'modified': '2026-12-01T00:00:00Z',
        'summary': 'Fixture advisory',
        'aliases': [],
        'severity': [],
        'affected': [],
    }

    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [{'vulns': [{'id': vulnerability_id}, {'id': vulnerability_id}]}]})
        detail_gets.append(request.url.path)
        return httpx.Response(200, json=detail)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        report = mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)

    assert len(report['advisories']['example']) == 1
    assert len(detail_gets) == 1


def test_osv_shared_vulnerability_detail_is_stored_once_across_packages():
    mod = _inventory_module()
    vulnerability_id = 'GHSA-test-0000-0000'
    detail_gets = []
    detail = {
        'id': vulnerability_id,
        'modified': '2026-12-01T00:00:00Z',
        'summary': 'Fixture advisory',
        'aliases': [],
        'severity': [],
        'affected': [{'package': {'name': 'shared', 'ecosystem': 'PyPI'}, 'ranges': [{'type': 'ECOSYSTEM', 'events': [{'introduced': '0'}]}]}],
    }

    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [
                {'vulns': [{'id': vulnerability_id}]},
                {'vulns': [{'id': vulnerability_id}]},
            ]})
        detail_gets.append(request.url.path)
        return httpx.Response(200, json=detail)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        report = mod.query_osv_advisories([
            {'normalized_name': 'first', 'version': '1.0'},
            {'normalized_name': 'second', 'version': '2.0'},
        ], client=client)

    assert len(detail_gets) == 1
    assert len(report['details']) == 1
    assert report['advisories']['first'][0]['id'] == vulnerability_id
    assert report['advisories']['second'][0]['id'] == vulnerability_id
    assert 'summary' not in report['advisories']['first'][0]


@pytest.mark.parametrize('override', [
    {'severity': [1]},
    {'modified': 123},
    {'summary': ['malformed']},
])
def test_osv_report_rejects_malformed_detail_fields(override):
    mod = _inventory_module()
    vulnerability_id = 'GHSA-test-0000-0000'
    detail = {
        'id': vulnerability_id,
        'modified': '2026-12-01T00:00:00Z',
        'summary': 'Fixture advisory',
        'aliases': [],
        'severity': [],
        'affected': [],
        **override,
    }

    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [{'vulns': [{'id': vulnerability_id}]}]})
        return httpx.Response(200, json=detail)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        with pytest.raises(mod.ResolutionError, match='malformed'):
            mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)


def test_osv_report_treats_nullable_database_metadata_as_unknown_not_malformed():
    mod = _inventory_module()
    vulnerability_id = 'GHSA-test-0000-0000'
    detail = {
        'id': vulnerability_id,
        'modified': '2026-12-01T00:00:00Z',
        'summary': 'Fixture advisory',
        'aliases': [],
        'severity': [],
        'database_specific': {'nvd_published_at': None},
        'affected': [],
    }

    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [{'vulns': [{'id': vulnerability_id}]}]})
        return httpx.Response(200, json=detail)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        report = mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)

    assert report['status'] == 'checked'
    assert report['details'][vulnerability_id]['database_specific'] == {}


def test_osv_report_converts_deeply_nested_json_into_a_bounded_error():
    mod = _inventory_module()
    body = b'{"results":[{"vulns":[],"extra":' + (b'[' * 10_000) + b'0' + (b']' * 10_000) + b'}]}'
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
        with pytest.raises(mod.ResolutionError, match='malformed batch JSON'):
            mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)


def test_osv_report_caps_package_count_before_any_request(monkeypatch):
    mod = _inventory_module()
    monkeypatch.setattr(mod, 'MAX_OSV_PACKAGE_RECORDS', 1, raising=False)
    requests = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: (requests.append(request), httpx.Response(200, json={'results': [{}, {}]}))[1])) as client:
        with pytest.raises(mod.ResolutionError, match='package count'):
            mod.query_osv_advisories([
                {'normalized_name': 'first', 'version': '1.0'},
                {'normalized_name': 'second', 'version': '1.0'},
            ], client=client)

    assert requests == []


def test_osv_report_rejects_incomplete_batch_results_instead_of_claiming_checked():
    mod = _inventory_module()
    packages = [
        {'normalized_name': 'first', 'version': '1.0'},
        {'normalized_name': 'second', 'version': '2.0'},
    ]
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200,
        json={'results': [{'vulns': []}]},
    ))) as client:
        with pytest.raises(mod.ResolutionError, match='complete OSV batch'):
            mod.query_osv_advisories(packages, client=client)


def test_osv_batch_omitting_vulns_field_means_no_matches_for_that_query():
    mod = _inventory_module()
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200,
        json={'results': [{}]},
    ))) as client:
        report = mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)

    assert report == {'source': mod.OSV_QUERY_BATCH, 'status': 'checked', 'advisories': {}, 'details': {}}


def test_osv_report_bounds_response_bytes(monkeypatch):
    mod = _inventory_module()
    monkeypatch.setattr(mod, 'MAX_OSV_RESPONSE_BYTES', 16, raising=False)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b' ' * 17))) as client:
        with pytest.raises(mod.ResolutionError, match='response exceeded'):
            mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)


def test_osv_report_bounds_rendered_collection_items(monkeypatch):
    mod = _inventory_module()
    monkeypatch.setattr(mod, 'MAX_OSV_RENDERED_ITEMS', 4, raising=False)
    vulnerability_id = 'GHSA-test-0000-0000'
    detail = {
        'id': vulnerability_id,
        'aliases': [],
        'severity': [],
        'affected': [{}, {}, {}, {}, {}],
    }

    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [{'vulns': [{'id': vulnerability_id}]}]})
        return httpx.Response(200, json=detail)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        with pytest.raises(mod.ResolutionError, match='rendered metadata item count'):
            mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)


def test_osv_report_bounds_serialized_advisory_report(monkeypatch):
    mod = _inventory_module()
    monkeypatch.setattr(mod, 'MAX_OSV_REPORT_BYTES', 256, raising=False)
    vulnerability_id = 'GHSA-test-0000-0000'
    detail = {
        'id': vulnerability_id,
        'aliases': [],
        'severity': [],
        'affected': [{} for _ in range(12)],
    }

    def response_for(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'results': [{'vulns': [{'id': vulnerability_id}]}]})
        return httpx.Response(200, json=detail)

    with httpx.Client(transport=httpx.MockTransport(response_for)) as client:
        with pytest.raises(mod.ResolutionError, match='rendered report exceeded'):
            mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)


def test_osv_report_wraps_overlong_integer_json_as_malformed_metadata():
    mod = _inventory_module()
    body = b'{"results":[{"vulns":[]}],"ignored":' + (b'9' * 5_000) + b'}'
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
        with pytest.raises(mod.ResolutionError, match='malformed batch JSON'):
            mod.query_osv_advisories([{'normalized_name': 'example', 'version': '1.0'}], client=client)


def test_inventory_report_leaves_advisory_counts_unknown_when_osv_is_unavailable(monkeypatch):
    mod = _inventory_module()
    monkeypatch.setattr(mod, 'query_osv_advisories', lambda packages: {
        'source': mod.OSV_QUERY_BATCH,
        'status': 'unavailable',
        'advisories': {},
    })
    source = FakeMetadataSource({('autoclip-mcp', '1.6.8'): _release('autoclip-mcp', '1.6.8')})

    report = mod.build_inventory_report(
        source=source,
        checked_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
    )

    assert report['advisories']['status'] == 'unavailable'
    assert report['advisory_record_count'] is None
    assert report['advisory_package_count'] is None


def test_osv_report_rejects_an_unbounded_response_configuration(monkeypatch):
    mod = _inventory_module()
    monkeypatch.setattr(mod, 'MAX_OSV_RESPONSE_BYTES', None, raising=False)

    with httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={'results': []}),
        )) as client:
        with pytest.raises(mod.ResolutionError, match='positive integer'):
            mod.query_osv_advisories([], client=client)




def test_resolver_rejects_metadata_without_a_sha256_artifact_digest():
    mod = _inventory_module()
    release = _release('root-worker', '1.0')
    release['urls'][0]['digests'].pop('sha256')
    source = FakeMetadataSource({('root-worker', '1.0'): release})

    with pytest.raises(mod.ResolutionError, match='SHA-256 artifact digest'):
        mod.resolve_metadata_graph('root-worker==1.0', source=source, environment=mod.windows_cp312_environment())
