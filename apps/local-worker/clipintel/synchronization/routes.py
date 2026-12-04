"""Existing loopback middleware owns authentication, Host/Origin and CSRF."""
from fastapi import APIRouter
from pydantic import BaseModel,ConfigDict,StrictBool,StrictInt,Field


class PauseRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    paused: StrictBool
    expected_revision: StrictInt=Field(ge=1)


class RefreshRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')


def router(runtime):
    routes=APIRouter(prefix='/api/v1/synchronization')
    @routes.get('/status')
    def status():return runtime.status()
    @routes.post('/pause')
    def pause(request:PauseRequest):return runtime.pause(request.paused,request.expected_revision)
    @routes.post('/refresh')
    def refresh(request:RefreshRequest):return runtime.tick(force=True)
    return routes
