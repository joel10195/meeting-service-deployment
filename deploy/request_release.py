"""고정 SSM 배포 문서에 태그를 전달하고, 같은 명령·인스턴스의 결과를 기다린다."""

import argparse
import json
import re
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--image-tag', required=True)
    parser.add_argument('--profile')
    args = parser.parse_args()
    if not re.fullmatch(r'i-(?:[0-9a-f]{8}|[0-9a-f]{17})', args.instance_id):
        parser.error('EC2 인스턴스 ID를 입력하세요.')
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', args.image_tag):
        parser.error('유효한 Docker 이미지 태그를 입력하세요.')
    options = ['--region', 'ap-northeast-2', '--output', 'json', '--no-cli-pager']
    if args.profile:
        options += ['--profile', args.profile]
    request = {'DocumentName': 'MeetingServiceRelease', 'DocumentVersion': '1', 'InstanceIds': [args.instance_id],
               'Parameters': {'ImageTag': [args.image_tag]}, 'TimeoutSeconds': 60}
    try:
        sent = subprocess.run(['aws', 'ssm', 'send-command', '--cli-input-json', json.dumps(request), *options],
                              text=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        print(json.dumps({'instance_id': args.instance_id, 'remote_status': 'unconfirmed'}), flush=True)
        raise RuntimeError('전송 결과 미확인. SSM 명령 기록에서 기존 작업을 찾은 뒤 다음 실행을 판단하세요.')
    if sent.returncode:
        raise RuntimeError(f'SSM command submission failed: {sent.stderr.strip()}')
    command_id = json.loads(sent.stdout)['Command']['CommandId']
    print(json.dumps({'command_id': command_id, 'instance_id': args.instance_id,
                      'image_tag': args.image_tag, 'status': 'submitted'}), flush=True)
    deadline = time.monotonic() + 1000
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(['aws', 'ssm', 'get-command-invocation', '--command-id', command_id,
                                     '--instance-id', args.instance_id, *options],
                                    text=True, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
            print(json.dumps({'command_id': command_id, 'remote_status': 'unconfirmed'}), flush=True)
            raise RuntimeError('결과 대기 중단. 같은 command_id의 실제 상태를 확인하세요.')
        if result.returncode:
            if 'InvocationDoesNotExist' in result.stderr:
                time.sleep(5)
                continue
            print(json.dumps({'command_id': command_id, 'remote_status': 'unconfirmed'}), flush=True)
            raise RuntimeError('명령 결과 조회 실패. 출력된 command_id로 원격 실행 상태를 확인하세요.')
        value = json.loads(result.stdout)
        status = value['Status']
        if status in ('Pending', 'InProgress', 'Delayed', 'Cancelling'):
            time.sleep(5)
            continue
        print(json.dumps({'command_id': command_id, 'status': status,
                          'response_code': value.get('ResponseCode')}), flush=True)
        if status in ('Cancelled', 'TimedOut'):
            print(json.dumps({'command_id': command_id, 'remote_status': 'unconfirmed'}), flush=True)
        for field in ('StandardOutputContent', 'StandardErrorContent'):
            if value.get(field):
                print(value[field].rstrip(), flush=True)
        return 0 if status == 'Success' and value.get('ResponseCode') == 0 else 1
    print(json.dumps({'command_id': command_id, 'remote_status': 'unconfirmed'}), flush=True)
    raise RuntimeError('명령 대기 한도 초과. 새 배포를 보내기 전에 command_id의 실제 상태를 확인하세요.')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
        print(f'배포 확인 중단: {error}', file=sys.stderr)
        sys.exit(1)
