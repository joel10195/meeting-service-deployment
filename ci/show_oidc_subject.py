"""현재 Actions 실행의 OIDC 신원에서 신뢰 정책에 필요한 항목만 표시한다."""

import base64
import json
import os
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen


def selected_claims(token):
    """전체 토큰과 다른 필드는 출력하지 않고 aud·sub·repository만 반환한다."""
    pieces = token.split(".")
    if len(pieces) != 3:
        raise ValueError("OIDC 토큰 형식 오류")
    payload = pieces[1]
    raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    claims = json.loads(raw)
    selected = {name: claims[name] for name in ("aud", "sub", "repository")}
    if any(not isinstance(value, str) or not value for value in selected.values()):
        raise ValueError("OIDC 신원 항목 오류")
    if selected["aud"] != "sts.amazonaws.com":
        raise ValueError("AWS용 audience가 아닙니다.")
    return selected


def main():
    request_url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    bearer = os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    parts = urlsplit(request_url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "audience"]
    query.append(("audience", "sts.amazonaws.com"))
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    request = Request(url, headers={"Authorization": "Bearer " + bearer})
    with urlopen(request, timeout=10) as response:
        token = json.load(response)["value"]
    print(json.dumps(selected_claims(token), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 네트워크 오류의 원문이나 토큰 값을 로그에 출력하지 않는다.
        print("OIDC 신원 확인 실패: " + type(error).__name__)
        raise SystemExit(1) from None