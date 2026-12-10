"""같은 일정 서비스에서 상태 조회 → 제한 복구 → 자동 복구 관찰을 실행한다."""
from recovery_client import RecoveryLab

# 1. 처음 한 번은 앞 수업에서 사용한 본인 설정을 옮긴다.
PROFILE = "course-deploy"
REGION = "ap-northeast-2"
ACCOUNT_ID = "ACCOUNT_ID"
INSTANCE_ID = "EC2_INSTANCE_ID"
SERVICE_URL = "https://YOUR-DOMAIN"

# 2. 이후에는 ACTION만 바꾸어 이 파일을 Run한다.
ACTION = "status"
WATCH_SECONDS = 900


def main():
    """통신·기록은 제공하고, 실제 서버의 판단과 반환을 읽는다."""
    lab = RecoveryLab(action=ACTION, profile=PROFILE, region=REGION,
                      account_id=ACCOUNT_ID, instance_id=INSTANCE_ID,
                      service_url=SERVICE_URL, watch_seconds=WATCH_SECONDS)
    # status: 현재 상태 / recover: 정상에서 조치 없음 / watch: 실제 자동 경로 읽기
    # watch는 복구를 직접 실행하지 않는다. 기존 경보·Lambda·SSM이 실행한다.
    return lab.run()


if __name__ == "__main__":
    raise SystemExit(main())
