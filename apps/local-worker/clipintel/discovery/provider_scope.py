"""Trusted SQL scopes shared by policy/lifecycle; never accepts SQL from clients."""


def scope_sql(table, namespace):
    if table=='sync_operations':
        scope="((kind='authority' AND json_extract(result,'$.request.account_id') IS NOT NULL) OR (kind LIKE 'sync:%' AND json_type(result,'$.account_ids')='array' AND json_array_length(result,'$.account_ids')>0))"
        if namespace is None:return scope,()
        return scope+" AND (EXISTS(SELECT 1 FROM provider_accounts a WHERE a.owner_id=sync_operations.owner_id AND a.id=json_extract(sync_operations.result,'$.request.account_id') AND a.adapter_namespace=?) OR EXISTS(SELECT 1 FROM json_each(sync_operations.result,'$.namespaces') n WHERE n.value=?))",(namespace,namespace)
    if namespace is None:
        return '1=1', ()
    if table in ('sync_cursors','sync_inbox','sync_aliases'):
        return f'{table}.namespace=?',(namespace,)
    if table=='sync_authorities':
        return ('EXISTS(SELECT 1 FROM provider_accounts a WHERE a.owner_id=sync_authorities.owner_id AND a.id=sync_authorities.account_id AND a.adapter_namespace=?)'),(namespace,)
    if table in ('provider_accounts', 'content_items'):
        return f'{table}.adapter_namespace=?', (namespace,)
    if table in ('source_bindings', 'processing_jobs', 'monitoring_runs', 'discovery_schedules', 'youtube_channels', 'youtube_upload_scans', 'youtube_video_details'):
        return (f'EXISTS(SELECT 1 FROM provider_accounts a WHERE a.owner_id={table}.owner_id '
                f'AND a.id={table}.account_id AND a.adapter_namespace=?)'), (namespace,)
    if table in ('content_source_observations', 'metric_snapshots', 'clip_candidates', 'manual_content_references'):
        return (f'EXISTS(SELECT 1 FROM content_items i WHERE i.owner_id={table}.owner_id '
                f'AND i.id={table}.content_id AND i.adapter_namespace=?)'), (namespace,)
    if table == 'ranking_results':
        return ('EXISTS(SELECT 1 FROM clip_candidates c JOIN content_items i ON i.owner_id=c.owner_id AND i.id=c.content_id '
                'WHERE c.owner_id=ranking_results.owner_id AND c.id=ranking_results.candidate_id AND i.adapter_namespace=?)'), (namespace,)
    if table == 'discovery_windows':
        return ('EXISTS(SELECT 1 FROM processing_jobs j JOIN provider_accounts a ON a.owner_id=j.owner_id AND a.id=j.account_id '
                'WHERE j.owner_id=discovery_windows.owner_id AND j.id=discovery_windows.job_id AND a.adapter_namespace=?)'), (namespace,)
    raise ValueError('Unsupported provider table scope')
