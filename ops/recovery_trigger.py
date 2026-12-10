"""지정 경보의 상태 전환을 고정 SSM 복구 문서에 전달한다. 직접 복구를 수행하지 않는다."""

from datetime import datetime, timezone
import hashlib
import json
import os
import re

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


def lambda_handler(event, context):
    alarm = os.environ['ALARM_ARN']
    instance = os.environ['INSTANCE_ID']
    if (not re.fullmatch(r'arn:aws:cloudwatch:ap-northeast-2:\d{12}:alarm:meeting-service-unhealthy', alarm)
            or not re.fullmatch(r'i-(?:[0-9a-f]{8}|[0-9a-f]{17})', instance)):
        raise ValueError('ALARM_ARN과 INSTANCE_ID를 확인하세요.')
    state = event.get('alarmData', {}).get('state', {})
    if event.get('source') != 'aws.cloudwatch' or event.get('alarmArn') != alarm or state.get('value') != 'ALARM':
        raise ValueError('지정 경보의 ALARM 상태 전환만 처리합니다.')
    timestamp = state.get('timestamp', '')
    observed = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    age = (datetime.now(timezone.utc) - observed).total_seconds()
    if not 0 <= age <= 900:
        raise ValueError('15분 안의 경보 전환만 처리합니다.')
    incident = hashlib.sha256(f'{alarm}|{timestamp}'.encode()).hexdigest()
    client = boto3.client('ssm', region_name='ap-northeast-2', config=Config(
        retries={'total_max_attempts': 1}, connect_timeout=3, read_timeout=10))
    report = {'stage': 'dispatch', 'incident_id': incident}
    try:
        response = client.send_command(DocumentName='MeetingServiceRecover', DocumentVersion='1',
            InstanceIds=[instance], Parameters={'IncidentId': [incident]}, TimeoutSeconds=60,
            Comment=f'meeting-recovery:{incident}')
        report.update(status='submitted', command_id=response['Command']['CommandId'])
    except ClientError as error:
        # 명시적 권한·입력 거절은 실패, 서버·전송 오류는 실행 결과 미확인으로 남긴다.
        code = error.response.get('Error', {}).get('Code', '')
        known = code in {'AccessDeniedException', 'InvalidDocument', 'InvalidInstanceId', 'InvalidParameters'}
        report.update(status='failed' if known else 'unconfirmed', reason=code or 'ClientError')
    except BotoCoreError as error:
        report.update(status='unconfirmed', reason=type(error).__name__)
    # 전송 결과가 불확실해도 재전송하지 않는다. 같은 incident의 SSM 기록을 먼저 조회한다.
    print(json.dumps(report), flush=True)
    return report
