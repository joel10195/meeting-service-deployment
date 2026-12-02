"""유한한 HTTP 요청으로 실제 릴리스 응답과 오류 횟수를 관찰한다."""

import argparse
from http.client import HTTPException
from collections import Counter
from datetime import datetime
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url", help="예: http://meeting-alb-123.ap-northeast-2.elb.amazonaws.com")
    parser.add_argument("--count", type=int, default=60, help="요청 횟수, 1~300")
    parser.add_argument("--interval", type=float, default=1, help="요청 사이 간격(초), 0~5")
    args = parser.parse_args()
    base = urlsplit(args.base_url)
    if base.scheme not in ("http", "https") or not base.netloc or base.username or base.password:
        parser.error("계정 정보가 없는 http/https 주소를 입력하세요.")
    if not 1 <= args.count <= 300 or not 0 <= args.interval <= 5:
        parser.error("count는 1~300, interval은 0~5 범위로 입력하세요.")
    totals = Counter()
    for index in range(args.count):
        url = urlunsplit((base.scheme, base.netloc, "/api/version", f"probe={time.time_ns()}", ""))
        request = Request(url, headers={"Cache-Control": "no-cache", "Connection": "close"})
        try:
            with urlopen(request, timeout=5) as response:
                payload = json.load(response)
            version = payload.get("app_version") if isinstance(payload, dict) else None
            if not isinstance(version, str) or not version.strip():
                raise ValueError("app_version 문자열이 없습니다.")
            label = version
        except (HTTPError, URLError, HTTPException, TimeoutError, OSError, ValueError) as error:
            label = f"ERROR:{type(error).__name__}"
        totals[label] += 1
        print(f"{datetime.now().strftime('%H:%M:%S')} {index + 1:03d} {label}", flush=True)
        if index + 1 < args.count:
            time.sleep(args.interval)
    print("실제 관찰 횟수", json.dumps(dict(totals), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()