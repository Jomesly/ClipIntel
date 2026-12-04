"""Generate, or check, the single JSON input contract from authoritative Python models."""
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'apps/local-worker'))
from clipintel.management.models import MODELS, PermissionEvidenceInput

schemas = {kind:model.model_json_schema() for kind,model in {**MODELS,'permission':PermissionEvidenceInput}.items()}
text = json.dumps({'schema_version':1,'inputs':schemas},ensure_ascii=False,indent=2)+'\n'
target = ROOT/'packages/shared-types/management.schema.json'
if '--check' in sys.argv:
    if target.read_text(encoding='utf-8')!=text:
        raise SystemExit('Shared schema is stale; run scripts/generate-contract.py')
    print('Shared schema matches Python input contracts.')
else:
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_text(text,encoding='utf-8')
    print('Generated packages/shared-types/management.schema.json')

# Discovery is a separate versioned contract; preserve management v1 byte-for-byte.
from clipintel.discovery.routes import SourceRequest, BindingConfirm, SettingsPatch, RefreshRequest
from clipintel.discovery.models import CandidateOutput, CandidatePageOutput
discovery = {'schema_version':1,
             'inputs':{model.__name__:model.model_json_schema() for model in (SourceRequest,BindingConfirm,SettingsPatch,RefreshRequest)},
             'outputs':{model.__name__:model.model_json_schema() for model in (CandidateOutput,CandidatePageOutput)}}
discovery_text=json.dumps(discovery,ensure_ascii=False,indent=2)+'\n'
discovery_target=ROOT/'packages/shared-types/discovery.schema.json'
if '--check' in sys.argv:
    if not discovery_target.exists() or discovery_target.read_text(encoding='utf-8')!=discovery_text:
        raise SystemExit('Discovery schema is stale; run scripts/generate-contract.py')
    print('Discovery schema matches Python route contracts.')
else:
    discovery_target.write_text(discovery_text,encoding='utf-8')
    print('Generated packages/shared-types/discovery.schema.json')

from clipintel.discovery.manual_models import ManualInput,ManualPatch,SegmentInput,ManualOutput,ManualPageOutput
from clipintel.discovery.youtube_routes import VideoOutput,VideoPageOutput
for name,inputs,outputs in (
    ('manual-discovery',(ManualInput,ManualPatch,SegmentInput),(ManualOutput,ManualPageOutput)),
    ('youtube-discovery',(RefreshRequest,),(VideoOutput,VideoPageOutput)),
):
    contract={'schema_version':1,'inputs':{m.__name__:m.model_json_schema() for m in inputs},
              'outputs':{m.__name__:m.model_json_schema() for m in outputs}}
    rendered=json.dumps(contract,ensure_ascii=False,indent=2)+'\n'
    destination=ROOT/'packages/shared-types'/f'{name}.schema.json'
    if '--check' in sys.argv:
        if not destination.exists() or destination.read_text(encoding='utf-8')!=rendered:
            raise SystemExit(f'{name} schema is stale; run scripts/generate-contract.py')
        print(f'{name} schema matches Python contracts.')
    else:
        destination.write_text(rendered,encoding='utf-8')
        print(f'Generated {destination.relative_to(ROOT)}')

from clipintel.synchronization.models import SyncEnvelope,SyncPage,ConfigChunk,SyncStatus,AuthorityGrant
sync={'schema_version':1,'models':{m.__name__:m.model_json_schema() for m in (SyncEnvelope,SyncPage,ConfigChunk,SyncStatus,AuthorityGrant)}}
rendered=json.dumps(sync,ensure_ascii=False,indent=2)+'\n'
destination=ROOT/'packages/shared-types/synchronization.schema.json'
if '--check' in sys.argv:
    if not destination.exists() or destination.read_text(encoding='utf-8')!=rendered:
        raise SystemExit('Synchronization schema is stale; run scripts/generate-contract.py')
    print('Synchronization schema matches Python contracts.')
else:
    destination.write_text(rendered,encoding='utf-8')
    print(f'Generated {destination.relative_to(ROOT)}')
