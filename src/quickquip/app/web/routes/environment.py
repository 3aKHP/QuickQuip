"""Write-only root environment administration."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr

from quickquip.app.web import auth
from quickquip.app.web.audit import audit_logger
from quickquip.app.web.settings import get_web_admin_password
from quickquip.common.env import environment_management_enabled
from quickquip.configuration.errors import ConfigError
from quickquip.environment.transport import call
from quickquip.environment.store import EnvironmentError
from quickquip.app.web.routes.llm_configuration import ConfigurationRoute

router = APIRouter(prefix='/environment', route_class=ConfigurationRoute)


class Change(BaseModel):
    name: str = Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]*$', max_length=256)
    action: Literal['create', 'replace', 'empty', 'delete']
    value: SecretStr = Field(default=SecretStr(''))


class Preview(BaseModel):
    expected_version: str
    changes: list[Change] = Field(min_length=1, max_length=256)


class Submission(Preview):
    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    password: SecretStr | None = None


def invoke(action, body=None):
    if not environment_management_enabled():
        raise ConfigError('environment_management_disabled',
                          'Enable environment management and restart Bot/Web first')
    try:
        return call(action, body)
    except EnvironmentError:
        raise HTTPException(409, 'Environment operation failed; refresh and retry') from None
    except OSError:
        raise HTTPException(503, 'Environment service unavailable') from None


def payload(body):
    return {'expected_version': body.expected_version, 'changes': [
        {'name': c.name, 'action': c.action, 'value': c.value.get_secret_value()}
        for c in body.changes]}


@router.get('')
def listing(include_directory: bool = False):
    enabled = environment_management_enabled()
    capabilities = {'enabled': enabled, 'restart_required': not enabled,
                    'backend_available': False, 'reason': 'environment_management_disabled'}
    empty = {'version': '', 'variables': [], 'consumers': {}, 'suggestions': []}
    if include_directory:
        empty.update(taxonomy=[], directory=[], directory_errors=[])
    if not enabled:
        return {**empty, **capabilities}
    try:
        result = (call('list', {'include_directory': True}) if include_directory
                  else call('list'))
    except (OSError, EnvironmentError):
        return {**empty, **capabilities, 'reason': 'environment_backend_unavailable'}
    return {**result, **capabilities, 'backend_available': True, 'reason': None}


@router.post('/preview')
def preview(body: Preview):
    return invoke('preview', payload(body))


@router.post('/changes')
def changes(body: Submission, request: Request):
    # Single consistent step-up decision: never fall through with neither Sudo nor password.
    step_up = auth.get_step_up_status()
    if step_up.state in {'enabled', 'unavailable'}:
        auth.ensure_sudo_or_raise(request, status=step_up, fresh=True)
    else:
        ip = auth._get_client_ip(request)
        auth._check_login_rate_limit(ip)
        expected = get_web_admin_password()
        if not expected:
            raise HTTPException(500, detail='WEB_ADMIN_PASSWORD not configured')
        candidate = body.password.get_secret_value() if body.password is not None else ''
        if not candidate or not auth.compare_password(candidate, expected):
            auth._record_login_failure(ip)
            raise HTTPException(403, 'Administrator password incorrect')
        auth._clear_login_failures(ip)
    result = invoke('changes', {**payload(body), 'request_id': body.request_id})
    audit_logger.log(request, 'environment_change', 'environment', result['id'],
                     summary_after={'names': [c.name for c in body.changes]})
    return result


@router.get('/operations/{operation}')
def operation(operation: str):
    return invoke('operation', {'id': operation})


@router.post('/operations/{operation}/retry', dependencies=auth.sudo_dependencies)
def retry(operation: str):
    return invoke('retry', {'id': operation})
