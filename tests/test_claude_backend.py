"""Verifies the Claude backend's wire format without network access or an API key."""

import json

import anthropic
import httpx2 as httpx

from warroom import scenarios
from warroom.llm import ClaudeReasoner
from warroom.schemas import Plan


def test_planner_request_uses_structured_output_and_fallbacks():
    captured = {}
    plan = {"hypotheses": ["bad deploy"], "rationale": "r",
            "tasks": [{"id": "T1-logs", "specialist": "logs", "objective": "o", "focus_services": [], "priority": 1}]}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": json.dumps(plan)}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10}})

    client = anthropic.Anthropic(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    reasoner = ClaudeReasoner(client=client)
    result = reasoner.plan(scenarios.load("checkout-db-pool").incident)

    assert isinstance(result, Plan) and result.tasks[0].specialist == "logs"
    body = captured["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["output_config"]["effort"] == "high"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in captured["headers"]["anthropic-beta"]
    assert "thinking" not in body  # Opus 5.5 runs adaptive thinking by default
