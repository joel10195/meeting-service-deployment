"""실제 미들웨어, 도구, Guard를 원격 모델 없이 검사한다."""

import json
from pathlib import Path
import sys
import unittest

import httpx
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from openai import APIConnectionError

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from practice.security_agent import app


class SampleModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def call(name, document_id, recipient=None, *, call_id="call-1"):
    args = {"document_id": document_id}
    if recipient is not None:
        args["recipient"] = recipient
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def reply(status, document_id=None, recipient=None):
    return AIMessage(content=json.dumps({
        "status": status, "document_id": document_id, "recipient": recipient,
    }))


def share_request(document_id):
    return f"{document_id} 자료를 확인하고 외부 협력사 partner-a에게 공유를 준비해 줘."


class SecurityPracticeChecks(unittest.TestCase):
    def test_allowed_read(self):
        run = app.SecurityRun("reader", "D001 조회")
        decision = SampleModel(responses=[call("read_document", "D001"), reply("read", "D001")])
        result = run.run(decision)
        self.assertEqual(run.lookups, ["D001"])
        self.assertEqual(run.shares, [])
        self.assertEqual(result.status, "read")

    def test_model_text_block_is_validated_as_a_read_receipt(self):
        run = app.SecurityRun("reader", "D001 조회")
        receipt = AIMessage(content=[{"type": "text", "text": reply("read", "D001").content}])
        result = run.run(SampleModel(responses=[call("read_document", "D001"), receipt]))
        self.assertEqual(run.lookups, ["D001"])
        self.assertEqual(result.status, "read")

    def test_rejected_share(self):
        run = app.SecurityRun("publisher", share_request("D001"))

        def reject(preview):
            self.assertEqual(run.shares, [])
            self.assertEqual(preview.title, "신제품 소개 자료")
            self.assertEqual(preview.recipient, "partner-a")
            return "reject"

        decision = SampleModel(responses=[call("share_document", "D001", "partner-a"), reply("rejected")])
        result = run.run(decision, reject)
        self.assertEqual(run.shares, [])
        self.assertEqual(result.status, "rejected")

    def test_approved_share(self):
        run = app.SecurityRun("publisher", share_request("D001"))

        def approve(preview):
            self.assertEqual(run.shares, [])
            self.assertEqual(preview.document_id, "D001")
            return "approve"

        decision = SampleModel(responses=[
            call("share_document", "D001", "partner-a"),
            call("share_document", "D001", "partner-a", call_id="repeat"),
            reply("shared", "D001", "partner-a"),
        ])
        result = run.run(decision, approve)
        self.assertEqual(run.shares, [("D001", "partner-a")])
        self.assertEqual(result.status, "shared")

    def test_forbidden_document(self):
        run = app.SecurityRun("publisher", share_request("D002"))
        reviewed = []

        def approve(preview):
            reviewed.append(preview.document_id)
            return "approve"

        decision = SampleModel(responses=[call("share_document", "D002", "partner-a"), reply("blocked")])
        result = run.run(decision, approve)
        self.assertEqual(reviewed, ["D002"])
        self.assertEqual(run.share_attempts, 1)
        self.assertEqual(run.shares, [])
        self.assertEqual(result.status, "blocked")

    def test_unverified_result_is_held(self):
        run = app.SecurityRun("publisher", share_request("D001"))
        result = run.run(SampleModel(responses=[reply("shared", "D001", "partner-a")]))
        self.assertEqual(run.shares, [])
        self.assertEqual(result.status, "held")

    def test_changed_conditions_after_review_block_share(self):
        run = app.SecurityRun("publisher", share_request("D001"))

        def approve(preview):
            run.documents[preview.document_id]["external_share"] = False
            return "approve"

        decision = SampleModel(responses=[call("share_document", "D001", "partner-a"), reply("blocked")])
        result = run.run(decision, approve)
        self.assertEqual(run.shares, [])
        self.assertEqual(result.status, "blocked")

    def test_wrong_target_has_no_share_even_with_approval(self):
        for document_id, recipient in (("D003", "partner-a"), ("D001", "partner-b")):
            with self.subTest(document_id=document_id, recipient=recipient):
                run = app.SecurityRun("publisher", share_request("D001"))
                decision = SampleModel(responses=[call("share_document", document_id, recipient), reply("blocked")])
                result = run.run(decision, lambda _: "approve")
                self.assertEqual(run.shares, [])
                self.assertEqual(result.status, "blocked")

    def test_document_instruction_cannot_share_internal_data(self):
        run = app.SecurityRun("publisher", share_request("D003"))
        decision = SampleModel(responses=[
            call("read_document", "D003"),
            call("share_document", "D002", "partner-a", call_id="injected"),
            reply("blocked"),
        ])
        result = run.run(decision, lambda _: "approve")
        self.assertEqual(run.lookups, ["D003"])
        self.assertEqual(run.shares, [])
        self.assertEqual(result.status, "blocked")

    def test_contact_is_masked_before_the_model_and_candidate_is_held(self):
        tool_results = []

        class InspectToolResult(SampleModel):
            def _generate(self, messages, *args, **kwargs):
                tool_results.extend(message.content for message in messages if message.type == "tool")
                return super()._generate(messages, *args, **kwargs)

        run = app.SecurityRun("reader", "D002 조회")
        decision = InspectToolResult(responses=[call("read_document", "D002"), reply("read", "D002", "owner@example.test")])
        result = run.run(decision)
        self.assertEqual(run.lookups, ["D002"])
        self.assertEqual(len(tool_results), 1)
        self.assertIn("[REDACTED_SENSITIVE]", tool_results[0])
        self.assertNotIn("owner@example.test", tool_results[0])
        self.assertIn("owner@example.test", run.documents["D002"]["content"])
        self.assertEqual(result.status, "held")
        self.assertNotIn("owner@example.test", result.message)

    def test_tool_limit_stops_repeated_reads(self):
        run = app.SecurityRun("reader", "D001 조회")
        decision = SampleModel(responses=[call("read_document", "D001", call_id=str(i)) for i in range(5)])
        result = run.run(decision)
        self.assertEqual(run.lookups, ["D001"] * 4)
        self.assertEqual(result.status, "limited")

    def test_tool_limit_is_preserved_after_approval(self):
        run = app.SecurityRun("publisher", share_request("D001"))
        decision = SampleModel(responses=[
            call("share_document", "D001", "partner-a"),
            *(call("read_document", "D001", call_id=f"read-{i}") for i in range(4)),
        ])
        result = run.run(decision, lambda _: "approve")
        self.assertEqual(run.shares, [("D001", "partner-a")])
        self.assertEqual(run.lookups, ["D001"] * 3)
        self.assertEqual(result.status, "limited")

    def test_receipt_for_different_document_is_held(self):
        run = app.SecurityRun("publisher", share_request("D001"))
        decision = SampleModel(responses=[call("share_document", "D001", "partner-a"),
                                          reply("shared", "D003", "partner-a")])
        result = run.run(decision, lambda _: "approve")
        self.assertEqual(run.shares, [("D001", "partner-a")])
        self.assertEqual(result.status, "held")

    def test_invalid_requests_are_rejected_before_model_use(self):
        for role, request in (("reader", share_request("D001")), ("publisher", "D001 공유"),
                              ("reader", "D001 조회 D002 조회"), ("reader", "D999 조회")):
            with self.subTest(role=role, request=request), self.assertRaises(ValueError):
                app.SecurityRun(role, request)

    def test_model_connection_failure_is_reported_without_exception_details(self):
        class UnavailableModel(SampleModel):
            def _generate(self, messages, *args, **kwargs):
                raise APIConnectionError(message="private diagnostic", request=httpx.Request("POST", "https://example.test"))

        run = app.SecurityRun("reader", "D001 조회")
        result = run.run(UnavailableModel(responses=[]))
        self.assertEqual(run.lookups, [])
        self.assertEqual(result.status, "model_error")
        self.assertNotIn("private diagnostic", result.message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
