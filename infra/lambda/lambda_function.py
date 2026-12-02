"""일정 서비스의 상태와 실행 버전을 조회하고 한 번의 점검 기록을 남긴다."""

from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    """설정한 점검 주소의 응답을 읽고, 다른 주소로 자동 이동하지 않는다."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


HTTP = build_opener(NoRedirect)
MAX_RESPONSE_BYTES = 64 * 1024


def configuration():
    """점검 대상은 함수 환경변수에서만 읽는다. 호출 이벤트는 대상을 바꾸지 않는다."""
    target = os.environ.get("BASE_URL", "").strip().rstrip("/")
    parsed = urlsplit(target)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.path
            or parsed.query or parsed.fragment):
        raise ValueError("BASE_URL에 경로·계정 정보가 없는 http/https 서버 주소를 설정하세요.")
    parsed.port  # 포트가 쓰였다면 URL의 숫자 범위도 검사한다.
    timeout = float(os.environ.get("HTTP_TIMEOUT_SECONDS", "3"))
    if not 0 < timeout <= 5:
        raise ValueError("HTTP_TIMEOUT_SECONDS는 0보다 크고 5 이하인 초 단위 값입니다.")
    return target, timeout


def check_endpoint(target, path, timeout):
    """응답 코드·본문·지연을 읽는다. 조회 실패도 결과에 남겨 다음 경로를 확인한다."""
    started = perf_counter()
    row = {"path": path, "http_status": None, "latency_ms": None,
           "status": "error", "error": None}
    payload = None
    try:
        request = Request(target + path, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        with HTTP.open(request, timeout=timeout) as response:
            row["http_status"] = response.status
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if row["http_status"] != 200:
            raise ValueError("HTTP 200 응답이 필요합니다.")
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("응답 본문이 64 KiB를 넘었습니다.")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("JSON 객체 응답이 필요합니다.")
        row["status"] = "ok"
    except HTTPError as error:
        row["http_status"] = error.code
        row["error"] = f"HTTP {error.code}"
        error.close()
    except (URLError, OSError, HTTPException, ValueError) as error:
        row["error"] = f"{type(error).__name__}: {error}"
    row["latency_ms"] = round((perf_counter() - started) * 1000, 1)
    return row, payload


def lambda_handler(event, context):
    """한 번 호출할 때 두 경로를 조회하고 같은 보고서를 로그와 반환값에 남긴다."""
    target, timeout = configuration()
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    health, health_body = check_endpoint(target, "/api/health", timeout)
    version, version_body = check_endpoint(target, "/api/version", timeout)

    # HTTP 연결 성공에 더해, 일정 API가 약속한 필드의 값도 확인한다.
    if health["status"] == "ok" and health_body.get("status") != "ok":
        health.update(status="error", error="health.status가 ok가 아닙니다.")
    app_version = version_body.get("app_version") if isinstance(version_body, dict) else None
    if version["status"] == "ok" and (not isinstance(app_version, str) or not app_version.strip()):
        version.update(status="error", error="app_version 문자열이 없습니다.")
    if version["status"] != "ok":
        app_version = None

    report = {
        "observed_at": observed_at,
        "target": target,
        "overall_status": "healthy" if health["status"] == version["status"] == "ok" else "unhealthy",
        "app_version": app_version,
        "checks": {"health": health, "version": version},
    }
    # 점검 대상이 비정상이면 unhealthy를 기록한다. 함수 호출 자체는 결과를 반환한다.
    print(json.dumps(report, ensure_ascii=False))
    return report