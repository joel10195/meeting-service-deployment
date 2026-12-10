"""실제 미들웨어와 기존 호출 지점을 unittest로 확인한다. 원격 모델·DB·AWS 호출은 없다."""
import sys
from pathlib import Path
import unittest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langsmith import tracing_context

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.guardrails import agent_guardrails as safety


class SampleModel(FakeMessagesListChatModel):
    """준비한 AIMessage를 순서대로 돌려준다. 미들웨어와 Python 도구는 실제 실행된다."""
    def bind_tools(self, tools, **kwargs):
        return self


# 모두 가상 표본이다. 실제 연락처·토큰을 입력하지 않는다.
CONTACT = "sample@example.com 010-2345-6789 Bearer demo-access-token-12345 sk-lab_example_key_12345"
BUSINESS = "김민준 P001 ROOM-A 2026-12-01 10:00 10:30"


@tool
def find_times() -> str:
    """제공된 시간 조회 결과 표본."""
    return "available; " + BUSINESS + "; contact=" + CONTACT


def proposal(call_id="time-1", name="find_times"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id, "type": "tool_call"}])


class PIIChecks(unittest.TestCase):
    def run_example(self, text):
        model = SampleModel(responses=[proposal(), AIMessage(content="조회했습니다.")])
        agent = create_agent(model, tools=[find_times], middleware=safety.build_middlewares())
        with tracing_context(enabled=False):
            return agent.invoke({"messages": [{"role": "user", "content": text}]})

    def test_contact_and_credentials_are_masked(self):
        result = self.run_example(BUSINESS + " 연락처 " + CONTACT)
        visible = [m for m in result["messages"] if m.type in {"human", "tool"}]
        self.assertEqual(len(visible), 2)
        for message in visible:
            with self.subTest(role=message.type):
                for value in CONTACT.split():
                    # Bearer라는 접두 대신 실제 토큰 값이 제거됐는지 확인한다.
                    if value != "Bearer":
                        self.assertNotIn(value, message.content)
                self.assertEqual(message.content.count("[REDACTED_SENSITIVE]"), 4)
        self.assertEqual(sum(m.type == "tool" for m in result["messages"]), 1)

    def test_business_values_are_preserved(self):
        result = self.run_example(BUSINESS + " 조회해 줘.")
        visible = [m for m in result["messages"] if m.type in {"human", "tool"}]
        for message in visible:
            for value in BUSINESS.split():
                with self.subTest(role=message.type, value=value):
                    self.assertIn(value, message.content)

class ExistingAgentChecks(unittest.TestCase):
    def test_four_existing_agents_use_input_masking(self):
        from app.agents.workers import create_time_agent, create_room_agent
        from app.agents.coordination import create_coordination_agents
        model = SampleModel(responses=[AIMessage(content="안내 표본입니다.")])
        agents = [create_time_agent(model, find_times), create_room_agent(model, find_times),
                  *create_coordination_agents(model, find_times, find_times, find_times)]
        for name, agent in zip(("time", "room", "intake", "supervisor"), agents):
            with self.subTest(agent=name), tracing_context(enabled=False):
                result = agent.invoke({"messages": [{"role": "user", "content": BUSINESS + " " + CONTACT}]})
                for value in ("sample@example.com", "010-2345-6789", "demo-access-token-12345", "sk-lab_example_key_12345"):
                    self.assertNotIn(value, result["messages"][0].content)
                self.assertIn("P001", result["messages"][0].content)

class LimitChecks(unittest.TestCase):
    def check_limit(self, kind, limit):
        # 한도를 넘는 제안을 준비한다. 실제 조회 함수가 실행된 횟수를 따로 센다.
        from langchain.agents.middleware import ToolCallLimitMiddleware, ModelCallLimitMiddleware
        calls = []
        @tool
        def read_status() -> str:
            """상태 조회 표본."""
            calls.append("read")
            return "ready"
        expected = ToolCallLimitMiddleware if kind == "tool" else ModelCallLimitMiddleware
        selected = [m for m in safety.build_middlewares() if isinstance(m, expected)]
        self.assertEqual(len(selected), 1)
        model = SampleModel(responses=[proposal(str(i), "read_status") for i in range(10)])
        agent = create_agent(model, tools=[read_status], middleware=selected)
        # 반복은 표본이 만든다. 높은 recursion_limit은 미들웨어 한도까지 도달하게 하기 위한 검사 설정이다.
        with tracing_context(enabled=False), self.assertRaisesRegex(Exception, "limit"):
            agent.invoke({"messages": [{"role": "user", "content": "상태 확인"}]}, {"recursion_limit": 200})
        self.assertEqual(len(calls), limit)

    def test_tool_calls_stop_at_four(self):
        self.check_limit("tool", 4)

    def test_model_calls_stop_at_six(self):
        self.check_limit("model", 6)

if __name__ == "__main__":
    unittest.main(verbosity=2)