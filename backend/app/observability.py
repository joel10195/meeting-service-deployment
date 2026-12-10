"""HTTP 기록과 에이전트 실행을 연결하고 원격 전송 항목을 제한한다."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import lru_cache
import logging
import os
import re
from uuid import UUID, uuid4

from langsmith import Client, trace, tracing_context


logger = logging.getLogger("schedule.observation")
_current = ContextVar("schedule_observation", default=None)
_STATUSES = {"ok", "error", "verified", "time_ready", "no_time", "no_room", "needs_recheck",
             "awaiting_confirmation", "needs_clarification", "saved", "cancelled", "incomplete",
             "lookup_unavailable", "stopped", "invalid", "unsupported", "rejected"}
_NAMES = {"LangGraph", "ChatOpenAI", "RunnableSequence", "RunnableLambda", "PydanticToolsParser",
          "JsonOutputParser", "ScheduleRoute", "intake", "supervisor", "model", "tools",
          "find_times", "find_rooms", "transfer_to_supervisor", "investigate_schedule",
          "request_clarification", "finish_coordination", "schedule.message", "schedule.decision"}
_ERRORS = {"NotFoundError", "RateLimitError", "AuthenticationError", "APITimeoutError",
           "APIConnectionError", "BadRequestError", "TimeoutError", "RuntimeError", "ValueError"}
_KINDS = {"chain", "llm", "tool", "retriever", "prompt", "parser", "embedding"}
_VERSION = re.compile(r"(?:development|release-\d+|v\d+|git-[0-9a-f]{40}-run-\d+-\d+)\Z")


def safe_metadata(values):
    """생성 ID·배포 태그·제한된 상태와 숫자만 남긴다. 임의 문자열은 받지 않는다."""
    result = {}
    for key, value in values.items():
        if key in {"http_request_id", "trace_id", "schedule_id"}:
            try:
                result[key] = str(UUID(str(value)))
            except (ValueError, TypeError, AttributeError):
                pass
        elif key == "app_version" and isinstance(value, str) and _VERSION.fullmatch(value):
            result[key] = value
        elif key == "operation" and value in ("message", "decision"):
            result[key] = value
        elif key == "status" and isinstance(value, str) and value in _STATUSES:
            result[key] = value
        elif key in {"revision", "refresh_count", "time_tool_calls", "http_status"} and type(value) is int and 0 <= value <= 1000000:
            result[key] = value
    return result


def error_category(error):
    return next((name for name in sorted(_ERRORS) if re.search(r"\b" + name + r"\b", str(error))), "execution_failed")


def sanitize_runs(runs):
    """SDK가 전송할 생성·수정 run을 같은 허용 목록으로 처리한다."""
    project = os.getenv("LANGSMITH_PROJECT", "meeting-service")
    result = []
    for run in runs:
        # ID와 시각은 부모-자식 연결·지연 계산에 필요하다. 본문·첨부·이벤트·모델 설정은 제외한다.
        clean = {key: run[key] for key in ("id", "trace_id", "parent_run_id", "dotted_order", "start_time", "end_time")
                 if key in run}
        kind = run.get("run_type", "chain")
        if "run_type" in run:
            clean["run_type"] = kind if kind in _KINDS else "chain"
        if "name" in run:
            clean["name"] = run["name"] if run["name"] in _NAMES else clean.get("run_type", "chain")
        if "session_name" in run:
            clean["session_name"] = project
        if "inputs" in run:
            clean["inputs"] = {}
        if "outputs" in run:
            clean["outputs"] = {}
        if "error" in run:
            clean["error"] = error_category(run["error"]) if run["error"] else None
        if "extra" in run:
            clean["extra"] = {"metadata": safe_metadata((run.get("extra") or {}).get("metadata") or {})}
        if "tags" in run:
            clean["tags"] = ["meeting-service"]
        result.append(clean)
    return result


def _tracing_error(_error):
    logger.warning("stage=tracing status=unavailable")


@lru_cache(maxsize=1)
def tracing_client():
    # 입력·출력 외에도 error/metadata/첨부를 전송 직전에 거른다. 패키지는 기존 lock을 사용한다.
    return Client(process_buffered_run_ops=sanitize_runs, run_ops_buffer_size=1,
                  omit_traced_runtime_info=True, tracing_error_callback=_tracing_error)


class CorrelationFilter(logging.Filter):
    def filter(self, record):
        current = _current.get() or {}
        record.http_request_id = current.get("http_request_id", "-")
        record.trace_id = current.get("trace_id", "-")
        return True


def configure_logging():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s http_request_id=%(http_request_id)s trace_id=%(trace_id)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(CorrelationFilter())
    for name in ("httpx", "openai"):
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def observe_request(http_request_id, app_version, operation=None):
    """같은 요청의 async 작업에 문맥을 전달한다. 업무 본문은 추적에 넣지 않는다."""
    state = {"http_request_id": http_request_id, "app_version": app_version}
    token = _current.set(state)
    stack, span = ExitStack(), None
    enabled = os.getenv("LANGSMITH_TRACING", "false").lower() == "true" and operation is not None
    try:
        try:
            client = tracing_client() if enabled else None
            stack.enter_context(tracing_context(enabled=enabled, client=client))
            if enabled:
                state.update(trace_id=str(uuid4()), operation=operation)
                span = stack.enter_context(trace("schedule." + operation, inputs={},
                    metadata=safe_metadata(state), run_id=state["trace_id"], client=client,
                    project_name=os.getenv("LANGSMITH_PROJECT", "meeting-service")))
        except Exception:
            stack.close()
            stack = ExitStack()
            stack.enter_context(tracing_context(enabled=False))
            state.pop("trace_id", None)
            logger.warning("stage=tracing status=unavailable")
        try:
            yield state
        finally:
            if span is not None:
                try:
                    span.add_metadata(safe_metadata(state))
                    span.end(outputs={}, error="operation_failed" if state.get("http_status", 200) >= 500 else None)
                except Exception:
                    logger.warning("stage=tracing status=unavailable")
    finally:
        try:
            stack.close()
        except Exception:
            logger.warning("stage=tracing status=unavailable")
        _current.reset(token)


def observe_result(request, status, result=None):
    """업무 본문 대신 생성 ID와 검증 상태를 같은 HTTP 실행에 연결한다."""
    state = _current.get()
    if state is not None:
        state.update(safe_metadata({"schedule_id": request["request_id"], "revision": request["revision"],
                     "status": status, "refresh_count": (result or {}).get("counters", {}).get("refreshes", 0),
                     "time_tool_calls": (result or {}).get("counters", {}).get("time_tool_calls")}))


def flush_tracing():
    if tracing_client.cache_info().currsize:
        try:
            tracing_client().flush()
        except Exception:
            logger.warning("stage=tracing status=unavailable")
