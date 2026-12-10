#!/usr/bin/python3
"""현재 API를 관측하고, 정해 둔 조건에 맞을 때만 한 번 재시작한다."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time

PROJECT = Path('/home/ubuntu/meeting-service-deployment')
STATE = Path('/var/lib/meeting-service-ops')
LOCK = '/run/lock/meeting-service-deploy.lock'
COMPOSE = ['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.https.yaml']
COOLDOWN_SECONDS = 600


def record(stage, status, incident_id=None, **values):
    print(json.dumps({'stage': stage, 'status': status, 'incident_id': incident_id, **values}), flush=True)


def run(arguments, *, timeout=15):
    environment = dict(os.environ)
    for name in ('IMAGE_TAG', 'IMAGE_REGISTRY', 'DOMAIN_NAME', 'ACME_EMAIL', 'COMPOSE_PROJECT_NAME', 'COMPOSE_FILE'):
        environment.pop(name, None)
    result = subprocess.run(arguments, cwd=PROJECT, env=environment, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f'{arguments[0]} exited {result.returncode}')
    return result.stdout


def settings():
    text = (PROJECT / '.env.deploy').read_text(encoding='utf-8')
    values = {}
    for name, pattern in [('IMAGE_TAG', r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}'),
                          ('IMAGE_REGISTRY', r'\d{12}\.dkr\.ecr\.ap-northeast-2\.amazonaws\.com'),
                          ('DOMAIN_NAME', r'[A-Za-z0-9.-]+')]:
        matches = re.findall(rf'^{name}=(.*)$', text, re.M)
        tokens = shlex.split(matches[0], comments=True) if len(matches) == 1 else []
        if len(tokens) != 1 or not re.fullmatch(pattern, tokens[0]):
            raise RuntimeError(f'Invalid {name} setting')
        values[name] = tokens[0]
    return values


def probe(domain, path):
    arguments = ['curl', '--silent', '--show-error', '--noproxy', '*', '--connect-timeout', '2',
                 '--max-time', '4', '--max-filesize', '65536', '--resolve', f'{domain}:443:127.0.0.1',
                 '--write-out', '\n%{http_code}', f'https://{domain}{path}']
    try:
        body, code = run(arguments, timeout=6).rsplit('\n', 1)
        code = int(code)
        try:
            return code, json.loads(body)
        except ValueError:
            return code, None
    except (RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None, None


def observe(config):
    containers = run([*COMPOSE, 'ps', '--all', '--quiet', 'api']).split()
    base = {'expected_tag': config['IMAGE_TAG'], 'maintenance': (STATE / 'maintenance').exists()}
    if len(containers) != 1:
        return {**base, 'status': 'blocked', 'reason': 'api_container_count'}
    template = ('{"api_state":{{json .State.Status}},"paused":{{json .State.Paused}},'
                '"restart_count":{{json .RestartCount}},"image":{{json .Config.Image}},'
                '"health_status":"{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"}')
    actual = json.loads(run(['docker', 'inspect', '--format', template, containers[0]]))
    base.update({key: actual[key] for key in ('api_state', 'health_status', 'restart_count')})
    if actual['image'] != f"{config['IMAGE_REGISTRY']}/meeting-api:{config['IMAGE_TAG']}":
        return {**base, 'status': 'blocked', 'reason': 'current_image_mismatch'}
    health_code, health = probe(config['DOMAIN_NAME'], '/api/health')
    version_code, version = probe(config['DOMAIN_NAME'], '/api/version')
    observed_tag = version.get('app_version') if isinstance(version, dict) else None
    base.update(local_health=health_code, local_version=version_code)
    if isinstance(observed_tag, str):
        base['observed_tag'] = observed_tag
    if version_code == 200 and observed_tag != config['IMAGE_TAG']:
        return {**base, 'status': 'blocked', 'reason': 'version_mismatch'}
    if (version_code == 200 and health_code == 200 and isinstance(health, dict)
            and health.get('status') == 'ok' and actual['api_state'] == 'running'):
        return {**base, 'status': 'healthy', 'reason': 'local_tls_verified'}
    if version_code == 200 and health_code == 503:
        return {**base, 'status': 'dependency_unavailable', 'reason': 'inspect_database_connection'}
    if actual['paused'] or actual['api_state'] in ('restarting', 'created') or actual['health_status'] == 'starting':
        return {**base, 'status': 'blocked', 'reason': 'paused_or_starting'}
    if actual['api_state'] in ('exited', 'dead') or (actual['api_state'] == 'running'
            and actual['health_status'] == 'unhealthy' and version_code in (None, 502, 504)):
        return {**base, 'status': 'unhealthy', 'reason': 'api_not_responding'}
    return {**base, 'status': 'blocked', 'reason': 'inspect_proxy_tls_or_dependency'}


@contextmanager
def lock_service():
    descriptor = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def save_state(value):
    descriptor, temporary = tempfile.mkstemp(prefix='.state-', dir=STATE)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, STATE / 'state.json')
    finally:
        Path(temporary).unlink(missing_ok=True)


def recover(incident_id):
    if not re.fullmatch(r'[a-f0-9]{32,64}', incident_id):
        raise RuntimeError('Invalid IncidentId')
    with lock_service():
        config = settings()
        observed = observe(config)
        record('status', observed.pop('status'), incident_id, **observed)
        if observed['maintenance']:
            record('recovery', 'blocked', incident_id, reason='maintenance')
            return 0
        state_file = STATE / 'state.json'
        state = json.loads(state_file.read_text()) if state_file.exists() else {'incidents': {}}
        if (not isinstance(state, dict) or not isinstance(state.get('incidents'), dict)
                or not isinstance(state.get('last_attempt_at', 0), (int, float))):
            raise RuntimeError('Invalid recovery state; inspect before another action')
        if state.get('inflight'):
            record('recovery', 'unconfirmed', incident_id, reason='previous_attempt_unconfirmed')
            return 2
        if incident_id in state['incidents']:
            record('recovery', 'blocked', incident_id, reason='duplicate_incident')
            return 0
        if time.time() - state.get('last_attempt_at', 0) < COOLDOWN_SECONDS:
            record('recovery', 'blocked', incident_id, reason='cooldown')
            return 0
        # 이전 경보만으로 실행하지 않고, 잠금 안에서 현재 상태를 두 번 다시 읽는다.
        for check in range(2):
            observed = observe(config)
            if observed['status'] != 'unhealthy':
                outcome = 'unchanged' if observed['status'] == 'healthy' else 'blocked'
                record('recovery', outcome, incident_id, **{k: v for k, v in observed.items() if k != 'status'})
                return 0
            if check == 0:
                time.sleep(2)
        state.update(inflight=incident_id, last_attempt_at=time.time())
        state['incidents'][incident_id] = 'started'
        save_state(state)
        record('restart', 'started', incident_id, expected_tag=config['IMAGE_TAG'])
        try:
            # 설정과 이미지를 바꾸지 않고 기존 API 컨테이너만 재시작한다.
            run([*COMPOSE, 'restart', '--no-deps', '--timeout', '10', 'api'], timeout=45)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                observed = observe(config)
                if observed['status'] == 'healthy':
                    state['incidents'][incident_id], state['inflight'] = 'verified', None
                    save_state(state)
                    record('recovery', 'verified', incident_id, **{k: v for k, v in observed.items() if k != 'status'})
                    return 0
                time.sleep(5)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            # 재시작의 종료가 불확실하면 inflight를 남겨 다음 조치를 막는다.
            state['incidents'][incident_id] = 'unconfirmed'
            save_state(state)
            record('recovery', 'unconfirmed', incident_id, reason=type(error).__name__)
            return 2
        state['incidents'][incident_id], state['inflight'] = 'failed', None
        save_state(state)
        record('recovery', 'failed', incident_id, reason='verification_timeout', expected_tag=config['IMAGE_TAG'])
        return 1


def reconcile(incident_id):
    """원격 작업 종료를 확인한 뒤 관리자 터미널에서 현재 회복 상태를 기록한다."""
    if not re.fullmatch(r'[a-f0-9]{32,64}', incident_id):
        raise RuntimeError('Invalid IncidentId')
    with lock_service():
        state = json.loads((STATE / 'state.json').read_text())
        if state.get('inflight') != incident_id:
            raise RuntimeError('No matching unconfirmed incident')
        observed = observe(settings())
        if observed['status'] != 'healthy':
            raise RuntimeError('Inspect the unresolved service before reconciliation')
        state['incidents'][incident_id], state['inflight'] = 'verified_after_review', None
        save_state(state)
        record('recovery', 'verified', incident_id, reason='manual_reconciliation',
               expected_tag=observed['expected_tag'], observed_tag=observed['observed_tag'])
        return 0


if __name__ == '__main__':
    incident = sys.argv[2] if len(sys.argv) == 3 else None
    try:
        if sys.argv[1:] == ['status']:
            value = observe(settings())
            record('status', value.pop('status'), **value)
            sys.exit(0)
        if len(sys.argv) == 3 and sys.argv[1] == 'recover':
            sys.exit(recover(incident))
        if len(sys.argv) == 3 and sys.argv[1] == 'reconcile':
            sys.exit(reconcile(incident))
        raise RuntimeError('Use status, recover IncidentId, or reconcile IncidentId')
    except BlockingIOError:
        record('recovery', 'blocked', incident, reason='deployment_or_recovery_busy')
        sys.exit(0)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        record('recovery' if incident else 'status', 'unconfirmed', incident, reason=type(error).__name__)
        sys.exit(2)
