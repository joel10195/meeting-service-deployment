# 보안 적용 수업의 시작 기준본

기존 수업의 개인 서비스 저장소가 있으면 그 저장소를 그대로 사용한다. 이 ZIP은 파일이 없을 때 별도 폴더에서 합류하기 위한 자료다. 기존 작성 코드와 환경 위에 압축을 풀지 않는다.

실습은 처음부터 개인 서비스 저장소에서 진행한다. 기존 인증·일정 조회·사용자 확인·저장은 이어 사용하며, 보안 연결 코드는 수업 본문에서 추가한다. 실제 비밀값·Git 이력·보안 답안은 포함하지 않는다.

## CI/CD 기준

실제 수업은 `.github/workflows/ci-cd.yaml` 하나에 `verify → publish → deploy`를 연결했다. ZIP의 `setup/prerequisites/ci-cd.yaml.example`은 그 수업 완료 시점의 참고본이다. 자동 실행되는 `.github/workflows` 파일로 미리 넣지 않았다.

- 기존 `ci-cd.yaml`이 있으면 그대로 사용하고 덮어쓰지 않는다.
- `ci.yaml`만 있다면 수업 본문의 이름 정리 절차를 적용한다.
- ZIP으로 새로 합류해 workflow가 없다면 아래 명령으로 참고본을 복사한다. 파일이 이미 있으면 덮어쓰지 않고 멈춘다.

```bash
python -c "from pathlib import Path; src=Path('setup/prerequisites/ci-cd.yaml.example'); dst=Path('.github/workflows/ci-cd.yaml'); dst.parent.mkdir(parents=True, exist_ok=True); dst.open('x', encoding='utf-8').write(src.read_text(encoding='utf-8'))"
```

기존 계정·역할·서버·도메인은 개인 저장소의 설정을 유지한다. ZIP을 받은 것과 실제 AWS 배포 준비가 끝난 것은 별도로 확인한다.

## 검사 파일 이동

기준본에는 보안 적용 전 위치인 `ci/check_service.py`가 있다. 수업 본문의 이동 명령과 workflow의 변경 전·후 코드 블록에 따라 `tests/test_service.py`로 옮긴다. 이미 옮긴 파일은 다시 이동하지 않는다. 기본 업무 검사는 5개다.

```bash
uv run --project backend --frozen python tests/test_service.py
```

이 명령은 파일 이동 후 실행한다. 이후 추가할 에이전트 검사도 5개이며, 입력·응답 정책 10개·HTTP 검사 25개와 구분한다.

## 합류 확인

| 구분 | 준비할 것 |
| --- | --- |
| 로컬 코드 확인 | 개인 Git 저장소·Python/uv. HTTP·업무·에이전트 검사는 통제 표본 사용 |
| 실제 모델 정책 확인 | 기존 개인 `.env`의 모델·키. 문맥 판정 검사에는 실제 모델 호출이 필요 |
| 실제 일정 서비스 실행 | 개인 API·DB 설정. 기존 업무 DB는 초기화하지 않음 |
| 기존 HTTPS 배포 재개 | 개인 `.env.deploy`와 기존 계정·역할·EC2·ECR·SSM·로그·HTTPS 설정 |

공유 자원 설정은 예시다. 개인 `.env`·`.env.deploy`·키·작성 파일을 덮어쓰지 않는다. 비교용 ECS 실험과 이전 생성 기록은 이 최소 기준본에 추가하지 않았다.
