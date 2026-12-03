"""외부 HTTPS 경로의 상태와 실제 릴리스 표식을 대조한다. 서버를 변경하지 않는다."""

import argparse
from http.client import HTTPException
import json
import sys
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--service-url', required=True)
    parser.add_argument('--expected-image-tag', required=True)
    args = parser.parse_args()
    address = args.service_url.rstrip('/')
    parts = urlsplit(address)
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
            or parts.path or parts.query or parts.fragment):
        parser.error('경로·계정 정보가 없는 HTTPS 서버 주소를 입력하세요.')
    http = build_opener(NoRedirect)
    for attempt in range(3):
        try:
            values = []
            for path in ('/api/health', '/api/version'):
                request = Request(address + path, headers={'Cache-Control': 'no-cache'})
                with http.open(request, timeout=10) as response:
                    raw = response.read(65537)
                    if response.status != 200 or len(raw) > 65536:
                        raise ValueError('HTTP 200·64 KiB 이하의 응답이 필요합니다.')
                    values.append(json.loads(raw))
            health, version = values
            if health.get('status') != 'ok' or version.get('app_version') != args.expected_image_tag:
                raise ValueError('정상 상태 또는 기대 릴리스가 확인되지 않았습니다.')
            print(json.dumps({'target': address, 'status': 'verified',
                              'app_version': version['app_version']}))
            return 0
        except (URLError, HTTPException, TimeoutError, OSError, ValueError, AttributeError) as error:
            print(f'외부 확인 {attempt + 1}/3: {type(error).__name__}', file=sys.stderr)
            if attempt < 2:
                time.sleep(3)
    print('외부 경로 확인 실패. SSM 실행 결과와 서버 내부 검사를 먼저 대조하세요.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
