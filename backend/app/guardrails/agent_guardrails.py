"""같은 업무 에이전트에 PII·모델/도구 호출 한도를 연결한다."""

from langchain.agents.middleware import (
    PIIMiddleware,
    ToolCallLimitMiddleware,
    ModelCallLimitMiddleware,
)

from .security_policy import SENSITIVE


def build_middlewares():
    """한 에이전트 실행의 개인정보 처리·도구 요청·모델 호출을 제한한다."""
    return [
        # 여러 탐지 규칙을 한 번에 적용해 기존 그래프 노드 수를 유지한다.
        PIIMiddleware("sensitive", detector=SENSITIVE.pattern, strategy="redact",
                      apply_to_input=True, apply_to_tool_results=True),
        ToolCallLimitMiddleware(run_limit=4, exit_behavior="error"),
        ModelCallLimitMiddleware(run_limit=6, exit_behavior="error"),
    ]