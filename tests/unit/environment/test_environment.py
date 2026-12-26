"""Environment edits protect real file state, secret boundaries and request identity."""
import json

import pytest

from quickquip.environment.store import Store, EnvironmentError
from quickquip.common import runtime_environment as runtime
from quickquip.llm.config import ProviderConfig
from quickquip.llm.provider.openai import OpenAIProviderClient
from quickquip.llm.provider.base import LLMProviderError
from quickquip.llm.provider import LLMRequest
from tests.fixtures.client_fingerprints import protocol_only_config


@pytest.fixture
def store(tmp_path):
    (tmp_path / '.env').write_text('# retained\nEXAMPLE_API_KEY=old-key\nPORT=8080\n')
    return Store(tmp_path)


def save(store, changes, request_id='change1'):
    return store.execute('changes', {'expected_version': store.execute('list')['version'],
                                    'request_id': request_id, 'changes': changes})


def test_private_value_survives_quotes_and_dollars_without_public_echo(store):
    secret = 'sentinel\\path\'"${PORT}\n第二行#value'
    result = save(store, [{'name': 'NEW_API_KEY', 'action': 'create', 'value': secret}])
    assert store.execute('snapshot')['values']['NEW_API_KEY'] == secret
    assert '# retained' in store.path.read_text()
    for action, body in [('list', {}), ('operation', {'id': result['id']})]:
        assert secret not in json.dumps(store.execute(action, body), ensure_ascii=False)
        assert 'value' not in store.execute(action, body)
    assert (store.directory / 'active.json').exists() is False
    assert not (store.directory / 'candidate.env').exists()


def test_stale_edit_and_request_reuse_preserve_committed_value(store):
    body = {'expected_version': store.execute('list')['version'], 'request_id': 'same',
            'changes': [{'name': 'EXAMPLE_API_KEY', 'action': 'replace', 'value': 'new'}]}
    result = store.execute('changes', body)
    assert store.execute('changes', body)['version'] == result['version']
    with pytest.raises(EnvironmentError):
        store.execute('changes', {**body, 'request_id': 'another'})
    with pytest.raises(EnvironmentError):
        store.execute('changes', {**body, 'changes': [
            {'name': 'EXAMPLE_API_KEY', 'action': 'replace', 'value': 'different'}]})
    assert store.execute('snapshot')['values']['EXAMPLE_API_KEY'] == 'new'


def test_empty_and_delete_are_distinct_and_batch_failure_is_atomic(store):
    before = store.path.read_bytes()
    with pytest.raises(EnvironmentError):
        save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'empty'},
                     {'name': 'MISSING', 'action': 'replace', 'value': 'x'}])
    assert store.path.read_bytes() == before
    save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'empty'}])
    assert store.execute('snapshot')['values']['EXAMPLE_API_KEY'] == ''
    save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'delete'}], 'delete')
    assert 'EXAMPLE_API_KEY' not in store.execute('snapshot')['values']


def test_crash_after_file_replace_resumes_metadata_commit(store, monkeypatch):
    original = store._write
    def interrupt(name, value):
        if name == 'state.json' and (store.directory / 'active.json').exists():
            raise OSError('simulated power loss')
        return original(name, value)
    monkeypatch.setattr(store, '_write', interrupt)
    with pytest.raises(OSError):
        save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'replace', 'value': 'committed'}])
    recovered = Store(store.root)
    assert recovered.execute('snapshot')['values']['EXAMPLE_API_KEY'] == 'committed'
    assert recovered.execute('operation', {'id': 'change1'})['phase'] == 'saved'


def test_external_edit_during_recovery_is_not_overwritten(store, monkeypatch):
    original = store._replace
    monkeypatch.setattr(store, '_replace', lambda data: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'replace', 'value': 'candidate'}])
    monkeypatch.setattr(store, '_replace', original)
    store.path.write_text('EXAMPLE_API_KEY=external\n')
    with pytest.raises(EnvironmentError):
        store.execute('snapshot')
    assert store.path.read_text() == 'EXAMPLE_API_KEY=external\n'


def config():
    return protocol_only_config(ProviderConfig(
        id='test', protocol='openai', base_url='https://example.test/v1',
        api_key_env='EXAMPLE_API_KEY', default_model='model', models=['model'],
        header_templates={'X-Test-Auth': 'Bearer ${EXAMPLE_API_KEY}'},
    ))


async def test_rotation_new_provider_and_deletion_reach_real_request_builder(store, monkeypatch):
    monkeypatch.setenv('EXAMPLE_API_KEY', 'stale-docker-key')
    monkeypatch.setattr(runtime, '_values', None)
    monkeypatch.setattr(runtime, '_version', None)
    import os
    baseline = dict(os.environ)
    first = store.execute('snapshot')
    runtime.install_snapshot(first, baseline)
    request = LLMRequest(
        model='model', system_prompt='', messages=[], max_output_tokens=1, temperature=0
    )
    with runtime.credential_scope():
        old = OpenAIProviderClient(config())
        save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'replace', 'value': 'rotated'}])
        new = store.execute('snapshot')
        runtime.install_snapshot(new, baseline)
        # Even a new client in the same logical task retains the pinned credential.
        retry = OpenAIProviderClient(config())
        _, old_headers, _ = await old._build_request_parts(request)
        _, retry_headers, _ = await retry._build_request_parts(request)
        assert old_headers['authorization'] == retry_headers['authorization']
        assert old_headers['authorization'] == 'Bearer stale-docker-key'
    _, headers, _ = await OpenAIProviderClient(config())._build_request_parts(request)
    assert headers['authorization'] == headers['X-Test-Auth'] == 'Bearer rotated'
    save(store, [{'name': 'NEW_API_KEY', 'action': 'create', 'value': 'initial'}], 'new')
    new = store.execute('snapshot')
    runtime.install_snapshot(new, baseline)
    from dataclasses import replace
    _, headers, _ = await OpenAIProviderClient(replace(
        config(), api_key_env='NEW_API_KEY', header_templates={}
    ))._build_request_parts(request)
    assert headers['authorization'] == 'Bearer initial'
    save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'delete'}], 'delete')
    new = store.execute('snapshot')
    runtime.install_snapshot(new, baseline)
    with pytest.raises(LLMProviderError):
        await OpenAIProviderClient(config())._build_request_parts(request)


def test_reading_credentials_during_verified_deployment_start_is_allowed(store):
    directory = store.root / 'data/config-sync'
    directory.mkdir(parents=True)
    (directory / 'maintenance.json').write_text(json.dumps(
        {'protocol': 2, 'token': 'deployment', 'allow_start': True}))
    assert store.execute('snapshot')['values']['EXAMPLE_API_KEY'] == 'old-key'
    from quickquip.common.config_writes import ConfigurationBusy
    with pytest.raises(ConfigurationBusy):
        save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'empty'}])


def test_native_restart_and_dependent_reference_keep_literals(store, monkeypatch):
    save(store, [{'name': 'LITERAL', 'action': 'create', 'value': '${PORT}'}])
    with store.path.open('a') as stream:
        stream.write('COPY=${LITERAL}\n')
    from quickquip.common.dotenv import load_dotenv
    monkeypatch.delenv('LITERAL', raising=False)
    monkeypatch.delenv('COPY', raising=False)
    load_dotenv(store.path)
    import os
    assert os.environ['LITERAL'] == os.environ['COPY'] == '${PORT}'
    assert store.execute('snapshot')['values']['COPY'] == '${PORT}'


def test_other_writers_cannot_overwrite_interrupted_environment_commit(store, monkeypatch):
    monkeypatch.setattr(store, '_replace', lambda data: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        save(store, [{'name': 'EXAMPLE_API_KEY', 'action': 'empty'}])
    from quickquip.common.config_writes import configuration_write, ConfigurationBusy
    with pytest.raises(ConfigurationBusy):
        with configuration_write(store.root / 'data'):
            pytest.fail('Other writers must not enter an interrupted environment transaction')


def test_startup_status_clears_after_new_boot_and_hides_comparison_proofs(store):
    import time
    current = store.execute('snapshot')
    startup = dict(current['values'])
    def ack(boot, values):
        store.execute('ack', {'role': 'web', 'boot_id': boot,
                             'version': store.execute('snapshot')['version'],
                             'names': sorted(values), 'updated_at': time.time(),
                             'startup_values': values})
    ack('before', startup)
    assert next(row for row in store.execute('list')['variables']
                if row['name'] == 'PORT')['states']['web'] == 'loaded'
    save(store, [{'name': 'PORT', 'action': 'replace', 'value': '9999'}])
    ack('before', startup)
    assert next(row for row in store.execute('list')['variables']
                if row['name'] == 'PORT')['states']['web'] == 'restart'
    ack('after', store.execute('snapshot')['values'])
    public = store.execute('list')
    assert next(row for row in public['variables']
                if row['name'] == 'PORT')['states']['web'] == 'loaded'
    assert '_startup' not in json.dumps(public)


def test_operation_reclassifies_a_new_key_after_provider_is_saved(store):
    import time
    from quickquip.llm.config_service import ConfigService
    before = store.execute('snapshot')
    result = save(store, [{'name': 'NEW_KEY', 'action': 'create', 'value': 'first'}])
    assert result['changes'][0]['mode'] == 'unknown'
    assert result['states']['NEW_KEY']['web'] == 'waiting'
    ack = {'role': 'web', 'boot_id': 'running', 'version': before['version'],
           'updated_at': time.time(), 'names': sorted(before['values']),
           'startup_values': before['values']}
    store.execute('ack', ack)
    assert store.execute('operation', {'id': result['id']})['states']['NEW_KEY']['web'] == 'loading'
    current = store.execute('snapshot')
    store.execute('ack', {**ack, 'version': current['version'],
                          'names': sorted(current['values'])})
    operation = store.execute('operation', {'id': result['id']})
    assert operation['states']['NEW_KEY']['web'] == 'synced'
    row = next(row for row in store.execute('list')['variables'] if row['name'] == 'NEW_KEY')
    assert row['mode'] == 'unknown'
    assert row['states']['web'] == 'synced'
    service = ConfigService(store.root / 'config/managed/config.db')
    service.initialize()
    draft = service.read()
    document = draft['document']
    document['providers'] = [{
        'id': 'new-provider', 'protocol': 'openai', 'base_url': 'https://example.test/v1',
        'api_key_env': 'NEW_KEY', 'default_model': 'test', 'models': [{'model': 'test'}],
    }]
    service.replace(document, draft['revision'])
    operation = store.execute('operation', {'id': result['id']})
    assert operation['changes'][0]['mode'] == 'credential'
    assert operation['states']['NEW_KEY']['web'] == 'loaded'
    row = next(row for row in store.execute('list')['variables'] if row['name'] == 'NEW_KEY')
    assert row['mode'] == 'credential'
    assert row['references'] == ['new-provider']
    save(store, [{'name': 'NEW_KEY', 'action': 'replace', 'value': 'second'}], 'later')
    assert store.execute('operation', {'id': result['id']})['phase'] == 'superseded'


def test_preview_distinguishes_known_startup_parameters_from_unclassified_names(store):
    names = (
        'NEW_PROVIDER_API_KEY', 'WEB_ADMIN_CUSTOM_API_KEY', 'WEB_ADMIN_PORT',
        'TIEBA_FORUM_KEYWORDS',
    )
    changes = [{'name': name, 'action': 'create', 'value': 'example'} for name in names]
    preview = store.execute('preview', {'expected_version': store.execute('list')['version'],
                                        'changes': changes})
    modes = {row['name']: row['mode'] for row in preview['changes']}
    assert modes == {
        'NEW_PROVIDER_API_KEY': 'unknown', 'WEB_ADMIN_CUSTOM_API_KEY': 'unknown',
        'WEB_ADMIN_PORT': 'restart', 'TIEBA_FORUM_KEYWORDS': 'hot',
    }
    with pytest.raises(EnvironmentError, match='blocked_variable'):
        store.execute('preview', {
            'expected_version': store.execute('list')['version'],
            'changes': [
                {'name': 'QUICKQUIP_DEPLOY_LOCATION', 'action': 'create', 'value': 'local'},
            ],
        })


def test_metadata_is_read_as_utf8_in_a_non_utf8_native_process(store):
    import os
    import subprocess
    import sys
    program = (
        'from quickquip.environment.store import Store; '
        f's=Store({str(store.root)!r}); '
        "s.execute('changes', {'expected_version':s.execute('list')['version'], "
        "'request_id':'locale', 'changes':[{'name':'PORT','action':'replace','value':'9999'}]}); "
        "assert s.execute('operation', {'id':'locale'})['phase']=='saved'"
    )
    subprocess.run([sys.executable, '-c', program], check=True, env={
        **os.environ, 'PYTHONUTF8': '0', 'PYTHONCOERCECLOCALE': '0', 'LC_ALL': 'C',
        'PYTHONPATH': os.pathsep.join(map(str, sys.path)),
    })


def test_directory_is_opt_in_and_reuses_documents_without_exposing_values(store, monkeypatch):
    from quickquip.llm.config_service import ConfigService
    from quickquip.environment import policy
    service = ConfigService(store.root / 'config/managed/config.db')
    service.initialize()
    draft = service.read()
    draft['document']['providers'] = [{
        'id': 'new-provider', 'protocol': 'openai', 'base_url': 'https://example.test/v1',
        'api_key_env': 'EXAMPLE_API_KEY', 'default_model': 'test',
        'models': [{'model': 'test'}],
    }, {
        'id': 'missing-provider', 'protocol': 'openai', 'base_url': 'https://example.test/v1',
        'api_key_env': 'MISSING_KEY', 'default_model': 'test', 'models': [{'model': 'test'}],
    }]
    service.replace(draft['document'], draft['revision'])
    generation = store.root / 'config/generation.toml'
    generation.write_text('''
[generation.image]
enabled = true
[[generation.image.providers]]
id = "shared-image"
protocol = "minimax_images"
api_key_env = "EXAMPLE_API_KEY"
''')
    calls = 0
    original = policy.read_llm_documents
    def counted(root, errors=None):
        nonlocal calls
        calls += 1
        return original(root, errors=errors)
    monkeypatch.setattr(policy, 'read_llm_documents', counted)

    baseline = store.execute('list')
    calls = 0
    result = store.execute('list', {'include_directory': True})

    assert 'directory' not in baseline
    assert 'directory_errors' not in baseline
    assert baseline['variables'] == result['variables']
    assert baseline['suggestions'] == result['suggestions']
    assert calls == 1
    shared = next(row for row in result['directory'] if row['name'] == 'EXAMPLE_API_KEY')
    assert shared['groups'] == ['services.native.generation', 'services.native.llm']
    missing = next(row for row in result['directory'] if row['name'] == 'MISSING_KEY')
    assert missing['states'] == {} and missing['assigned'] is False
    assert missing['relations'][0]['required_action'] == 'publish'
    assert 'old-key' not in json.dumps(result)
    preview = store.execute('preview', {
        'expected_version': result['version'],
        'changes': [{'name': 'OTHER_KEY', 'action': 'create', 'value': 'sentinel'}],
    })
    assert 'directory' not in preview and 'sentinel' not in json.dumps(preview)


def test_missing_document_stores_are_not_created_by_readonly_projection(tmp_path):
    from quickquip.environment.policy import read_llm_documents
    assert read_llm_documents(tmp_path) == []
    assert not (tmp_path / 'config/managed/config.db').exists()
    assert not (tmp_path / 'data/config_runtime.db').exists()


def test_handshake_actions_do_not_block_on_global_write_lock(store):
    import time
    from quickquip.common.config_writes import write_lock

    sync_dir = store.root / 'data/config-sync'
    sync_dir.mkdir(parents=True)
    (sync_dir / 'maintenance.json').write_text(
        json.dumps({'protocol': 2, 'token': 'deploy', 'allow_start': True}), encoding='utf-8'
    )
    with write_lock(sync_dir.resolve()):
        assert store.execute('initialize') == {'initialized': True}
        snap = store.execute('snapshot')
        assert snap['values']['EXAMPLE_API_KEY'] == 'old-key'
        assert store.execute('ack', {
            'role': 'bot', 'version': snap['version'], 'boot_id': 'b1',
            'updated_at': time.time(), 'names': sorted(snap['values']),
            'startup_values': snap['values'],
        }) == {'acknowledged': True}

    (sync_dir / 'maintenance.json').write_text('{corrupt', encoding='utf-8')
    with pytest.raises(EnvironmentError, match='installation is in progress'):
        store.execute('snapshot')


def test_corrupt_policy_db_and_malformed_providers_degrade_safely(store):
    from quickquip.environment.policy import provider_references, read_llm_documents

    bad_db = store.root / 'config/managed/config.db'
    bad_db.parent.mkdir(parents=True)
    bad_db.write_bytes(b'not-a-sqlite-database')
    errors = []
    assert read_llm_documents(store.root, errors=errors) == []
    assert errors == [{'component': 'llm', 'code': 'directory_source_unavailable'}]
    listing = store.execute('list', {'include_directory': True})
    assert {'component': 'llm', 'code': 'directory_source_unavailable'} in listing[
        'directory_errors'
    ]
    refs = provider_references(store.root, [
        ('draft', 'not-a-dict'),
        ('draft', {'providers': 'not-a-list'}),
        ('draft', {'providers': [
            'not-a-dict',
            {'id': 123, 'api_key_env': 'BAD_ID'},
            {'id': 'ok', 'api_key_env': 42, 'headers': 'not-a-dict'},
            {'id': 'good', 'api_key_env': 'GOOD_KEY',
             'headers': {'X-A': 'Bearer ${HEADER_KEY}', 'X-B': 99}},
        ]}),
    ])
    assert refs == {'GOOD_KEY': ['good'], 'HEADER_KEY': ['good']}


def test_adopt_deletions_skips_malformed_or_conflicting_dotenv(tmp_path, caplog):
    env_file = tmp_path / '.env'
    env_file.write_text('CONFLICT_KEY=secret-sentinel\n# quickquip:deleted CONFLICT_KEY\n')
    store = Store(tmp_path)
    with caplog.at_level('WARNING'):
        assert store.execute('initialize') == {'initialized': True}
    assert 'secret-sentinel' not in caplog.text
    assert 'CONFLICT_KEY=secret-sentinel' in env_file.read_text()


@pytest.mark.parametrize('bad_ack', [
    {'role': 'admin', 'version': 'v', 'boot_id': 'b', 'updated_at': 1.0, 'names': []},
    {'role': 'bot', 'version': 'v' * 129, 'boot_id': 'b', 'updated_at': 1.0, 'names': []},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b' * 129, 'updated_at': 1.0, 'names': []},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b', 'updated_at': float('nan'), 'names': []},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b', 'updated_at': True, 'names': []},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b', 'updated_at': 1.0, 'names': ['bad-name']},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b', 'updated_at': 1.0,
     'names': [f'K{i}' for i in range(513)]},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b', 'updated_at': 1.0, 'names': [],
     'startup_values': {'K': 'x' * 65537}},
    {'role': 'bot', 'version': 'v', 'boot_id': 'b', 'updated_at': 1.0, 'names': [],
     'startup_values': {'K': 123}},
])
def test_ack_validation_and_non_dict_body_rejected(store, bad_ack):
    with pytest.raises(EnvironmentError):
        store.execute('ack', bad_ack)
    with pytest.raises(EnvironmentError):
        store.execute('list', ['not-a-dict'])


def test_store_replace_passes_mode_to_durable_write(store, monkeypatch):
    import os
    from quickquip.environment import store as store_mod

    if os.name == 'nt':
        pytest.skip('POSIX permissions')
    os.chmod(store.path, 0o640)
    calls = []
    real_write = store_mod.durable_write

    def spy(path, content, *, mode=None):
        calls.append((path, mode))
        return real_write(path, content, mode=mode)

    monkeypatch.setattr(store_mod, 'durable_write', spy)
    store._replace(b'PORT=8080\n')
    assert calls == [(store.path, 0o640)]
    assert (store.path.stat().st_mode & 0o777) == 0o640


@pytest.mark.parametrize('payload', [b'', b'{"ok":true}', b'not-json\n', b'[]\n'])
def test_transport_call_converts_bad_responses_to_oserror(tmp_path, monkeypatch, payload):
    import os
    import socket
    import threading
    from quickquip.environment import transport

    if not hasattr(socket, 'AF_UNIX'):
        pytest.skip('Unix sockets unavailable')
    sock_path = tmp_path / 'ctl.sock'
    monkeypatch.setenv('QUICKQUIP_ENV_MANAGEMENT_ENABLED', 'true')
    monkeypatch.setenv('QUICKQUIP_ENV_SOCKET', str(sock_path))

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    server.listen(1)

    def serve():
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            if payload:
                conn.sendall(payload)
        server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with pytest.raises(OSError):
            transport.call('snapshot')
    finally:
        thread.join(timeout=2)


def test_bounded_unix_server_caps_concurrent_connections(tmp_path):
    import socket
    import socketserver
    import threading
    from quickquip.environment.transport import BoundedThreadingUnixStreamServer

    if not hasattr(socket, 'AF_UNIX'):
        pytest.skip('Unix sockets unavailable')
    sock_path = tmp_path / 'bounded.sock'
    entered = threading.Event()
    release = threading.Event()

    class SlowHandler(socketserver.StreamRequestHandler):
        def handle(self):
            entered.set()
            release.wait(timeout=3)
            try:
                self.wfile.write(b'{"ok":true}\n')
            except OSError:
                pass

    with BoundedThreadingUnixStreamServer(str(sock_path), SlowHandler, max_connections=1) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as first:
                first.settimeout(3)
                first.connect(str(sock_path))
                assert entered.wait(timeout=2)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as second:
                    second.settimeout(2)
                    second.connect(str(sock_path))
                    # Excess connection must be closed immediately instead of spawning a thread.
                    assert second.recv(16) == b''
                release.set()
                assert first.recv(64) == b'{"ok":true}\n'
        finally:
            release.set()
            srv.shutdown()
            t.join(timeout=2)


def test_runtime_environment_start_sanitizes_ack_payload_for_strict_agent(store, monkeypatch):
    import os
    import threading

    monkeypatch.setattr(runtime, '_values', None)
    monkeypatch.setattr(runtime, '_version', None)
    fake_env = dict(os.environ)
    fake_env.update({
        'EXAMPLE_API_KEY': 'old-key',
        'PORT': '8080',
        'WEB_ADMIN_PORT': '5104',
        'PROGRAMFILES(X86)': 'C:\\Program Files (x86)',
        'BASH_FUNC_which%%': '() { :; }',
        'HUGE_UNRELATED_VAR': 'x' * (70 * 1024),
        **{f'UNRELATED_ENV_{i:04d}': 'v' for i in range(600)},
    })
    monkeypatch.setattr(runtime.os, 'environ', fake_env)

    class NoopThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(threading, 'Thread', NoopThread)
    acked = []

    def acknowledge(body):
        acked.append(body)
        return store.execute('ack', body)

    runtime.start(lambda: store.execute('snapshot'), acknowledge, 'bot')
    assert runtime.get('PROGRAMFILES(X86)') == 'C:\\Program Files (x86)'
    assert runtime.get('BASH_FUNC_which%%') == '() { :; }'
    assert len(acked) == 1
    body = acked[0]
    assert len(body['names']) == 512
    assert len(body['startup_values']) == 512
    assert 'EXAMPLE_API_KEY' in body['names']
    assert 'PORT' in body['names']
    assert 'EXAMPLE_API_KEY' in body['startup_values']
    assert 'PORT' in body['startup_values']
    assert 'WEB_ADMIN_PORT' in body['names']
    assert 'WEB_ADMIN_PORT' in body['startup_values']
    assert 'PROGRAMFILES(X86)' not in body['names']
    assert 'BASH_FUNC_which%%' not in body['names']
    assert 'HUGE_UNRELATED_VAR' not in body['startup_values']


def test_initialize_deletion_adoption_respects_maintenance_and_write_lock(tmp_path):
    from quickquip.common.config_writes import write_lock

    def seed_pending_delete(root):
        env_path = root / '.env'
        env_path.write_text('PORT=8080\nOLD_KEY=restored-manually\n', encoding='utf-8')
        s = Store(root)
        # Seed historical delete for REMOVED_KEY (absent from .env and markers).
        s.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        s._write('operations.json', {
            'del1': {
                'id': 'del1',
                'phase': 'saved',
                'saved_at': 1.0,
                'changes': [{'name': 'REMOVED_KEY', 'action': 'delete'}],
            }
        })
        return s, env_path

    # (a) Maintenance marker with allow_start=True skips adoption so .env stays intact.
    root_a = tmp_path / 'maint'
    root_a.mkdir()
    store_a, env_a = seed_pending_delete(root_a)
    sync_a = root_a / 'data/config-sync'
    sync_a.mkdir(parents=True)
    (sync_a / 'maintenance.json').write_text(
        json.dumps({'protocol': 2, 'token': 'deploy', 'allow_start': True}), encoding='utf-8'
    )
    before_a = env_a.read_bytes()
    assert store_a.execute('initialize') == {'initialized': True}
    assert env_a.read_bytes() == before_a

    # (b) External write.lock skips optional adoption without deadlocking or mutating .env.
    root_b = tmp_path / 'locked'
    root_b.mkdir()
    store_b, env_b = seed_pending_delete(root_b)
    sync_b = root_b / 'data/config-sync'
    sync_b.mkdir(parents=True)
    before_b = env_b.read_bytes()
    with write_lock(sync_b.resolve()):
        assert store_b.execute('initialize') == {'initialized': True}
    assert env_b.read_bytes() == before_b

    # (c) Normal initialize (no maintenance, lock free) still adopts pending deletion.
    root_c = tmp_path / 'normal'
    root_c.mkdir()
    store_c, env_c = seed_pending_delete(root_c)
    assert store_c.execute('initialize') == {'initialized': True}
    assert '# quickquip:deleted REMOVED_KEY' in env_c.read_text(encoding='utf-8')


def test_transport_imports_cleanly_without_unix_stream_server(monkeypatch):
    import importlib
    import socketserver
    from quickquip.environment import transport

    monkeypatch.delattr(socketserver, 'ThreadingUnixStreamServer', raising=False)
    reloaded = importlib.reload(transport)
    try:
        assert reloaded.BoundedThreadingUnixStreamServer is None
        with pytest.raises(OSError, match='Unix domain sockets'):
            reloaded.main()
    finally:
        monkeypatch.undo()
        importlib.reload(transport)
