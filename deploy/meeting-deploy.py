#!/usr/bin/python3
"""지정한 이미지 태그를 배포하고, 교체 실패 시 확인한 이전 태그로 복원한다."""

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
ENV_FILE = PROJECT / '.env.deploy'
TAG = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
COMPOSE = ['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.https.yaml']


def record(stage, status, **values):
    print(json.dumps({'stage': stage, 'status': status, **values}), flush=True)


def run(arguments, *, image_tag=None, input_text=None, timeout=240):
    environment = dict(os.environ)
    for name in ('IMAGE_TAG', 'IMAGE_REGISTRY', 'DOMAIN_NAME', 'ACME_EMAIL', 'COMPOSE_PROJECT_NAME', 'COMPOSE_FILE'):
        environment.pop(name, None)
    if image_tag is not None:
        environment['IMAGE_TAG'] = image_tag
    result = subprocess.run(arguments, cwd=PROJECT, env=environment, input=input_text,
                            text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f'{arguments[0]} exited {result.returncode}')
    return result.stdout


def setting(text, name):
    values = re.findall(rf'^{re.escape(name)}=(.*)$', text, re.M)
    if len(values) != 1:
        raise RuntimeError(f'{name} must occur once in .env.deploy')
    tokens = shlex.split(values[0], comments=True)
    if len(tokens) != 1:
        raise RuntimeError(f'{name} must contain one value')
    return tokens[0]


def replace_settings(content):
    """같은 폴더의 임시 파일을 완성한 뒤 교체해 중간 내용이 읽히지 않게 한다."""
    previous = ENV_FILE.stat()
    descriptor, temporary = tempfile.mkstemp(prefix='.env.deploy.', dir=PROJECT)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), previous.st_mode & 0o777)
            os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, ENV_FILE)
    finally:
        Path(temporary).unlink(missing_ok=True)


def verify(domain, expected):
    """같은 서버의 Caddy에 TLS로 접속해 상태와 기대 버전을 함께 확인한다."""
    for attempt in range(5):
        try:
            arguments = ['curl', '--fail', '--silent', '--show-error', '--noproxy', '*', '--connect-timeout', '3',
                         '--max-time', '5', '--resolve', f'{domain}:443:127.0.0.1']
            health = json.loads(run([*arguments, f'https://{domain}/api/health'], timeout=8))
            version = json.loads(run([*arguments, f'https://{domain}/api/version'], timeout=8))
            if health.get('status') == 'ok' and version.get('app_version') == expected:
                return
        except (RuntimeError, ValueError, AttributeError, subprocess.TimeoutExpired):
            pass
        if attempt < 4:
            time.sleep(2)
    raise RuntimeError('TLS health/version verification failed')


@contextmanager
def deployment_lock():
    descriptor = os.open('/run/lock/meeting-service-deploy.lock',
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        record('lock', 'waiting')
        fcntl.flock(lock, fcntl.LOCK_EX)
        record('lock', 'acquired')
        yield


def deploy(requested):
    if not TAG.fullmatch(requested):
        raise RuntimeError('Invalid image tag')
    with deployment_lock():
        original = ENV_FILE.read_bytes()
        text = original.decode('utf-8')
        previous = setting(text, 'IMAGE_TAG')
        domain = setting(text, 'DOMAIN_NAME')
        registry = setting(text, 'IMAGE_REGISTRY')
        if not TAG.fullmatch(previous) or not re.fullmatch(r'[A-Za-z0-9.-]+', domain):
            raise RuntimeError('Invalid previous tag or domain')
        if not re.fullmatch(r'\d{12}\.dkr\.ecr\.ap-northeast-2\.amazonaws\.com', registry):
            raise RuntimeError('Invalid registry')
        record('baseline', 'checking', previous=previous, requested=requested)
        for service in ('api', 'web'):
            container = run([*COMPOSE, 'ps', '-q', service], image_tag=previous).strip()
            if not container or len(container.splitlines()) != 1:
                raise RuntimeError(f'{service} must have one running container')
            actual = run(['docker', 'inspect', '--format', '{{.State.Running}}|{{.Config.Image}}', container]).strip()
            if actual != f'true|{registry}/meeting-{service}:{previous}':
                raise RuntimeError(f'{service} does not match the previous image tag')
        verify(domain, previous)
        if requested == previous:
            record('release', 'unchanged', image_tag=previous)
            return 0
        # ECR 비밀번호는 프로그램 사이로만 전달하고 로그에 출력하지 않는다.
        record('authenticate', 'starting')
        password = run(['aws', 'ecr', 'get-login-password', '--region', 'ap-northeast-2'], timeout=30)
        run(['docker', 'login', '--username', 'AWS', '--password-stdin', registry], input_text=password, timeout=30)
        record('configuration', 'checking')
        run([*COMPOSE, 'config', '--quiet'], image_tag=requested)
        record('pull', 'starting', image_tag=requested)
        run([*COMPOSE, 'pull', 'api', 'web'], image_tag=requested)
        changed = re.sub(r'^IMAGE_TAG=.*$', f'IMAGE_TAG={requested}', text, count=1, flags=re.M).encode('utf-8')
        try:
            record('replace', 'starting', image_tag=requested)
            replace_settings(changed)
            run([*COMPOSE, 'up', '-d', '--wait', '--wait-timeout', '120', 'api', 'web'], image_tag=requested, timeout=180)
            verify(domain, requested)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            record('replace', 'failed', error_type=type(error).__name__, detail=str(error) if isinstance(error, RuntimeError) else '')
            try:
                replace_settings(original)
                run([*COMPOSE, 'up', '-d', '--wait', '--wait-timeout', '120', 'api', 'web'], image_tag=previous, timeout=180)
                verify(domain, previous)
                record('rollback', 'verified', image_tag=previous)
                return 3
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as recovery_error:
                record('rollback', 'failed', image_tag=previous, error_type=type(recovery_error).__name__,
                       detail=str(recovery_error) if isinstance(recovery_error, RuntimeError) else '')
                return 4
        record('release', 'verified', image_tag=requested)
        return 0


if __name__ == '__main__':
    try:
        if len(sys.argv) != 2:
            raise RuntimeError('Pass exactly one image tag')
        sys.exit(deploy(sys.argv[1]))
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        record('release', 'stopped', error_type=type(error).__name__, detail=str(error) if isinstance(error, RuntimeError) else '')
        sys.exit(2)
