"""Generated API contract includes real route inputs and response models."""
import json
from pathlib import Path


def test_discovery_contract_matches_python_route_models():
    from clipintel.discovery.routes import SourceRequest,BindingConfirm,SettingsPatch,RefreshRequest
    from clipintel.discovery.models import CandidateOutput,CandidatePageOutput
    path=Path(__file__).resolve().parents[3]/'packages/shared-types/discovery.schema.json'
    contract=json.loads(path.read_text(encoding='utf-8'))
    assert contract['schema_version']==1
    for model in (SourceRequest,BindingConfirm,SettingsPatch,RefreshRequest):
        assert contract['inputs'][model.__name__]==model.model_json_schema()
    for model in (CandidateOutput,CandidatePageOutput):
        assert contract['outputs'][model.__name__]==model.model_json_schema()
