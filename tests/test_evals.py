"""Tests for evals/generate.py: the question set is well-formed, and answers are recorded and checked correctly."""
import importlib.util
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def generate(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))  # the script extends it
    spec = importlib.util.spec_from_file_location("evals_generate", os.path.join(ROOT, "evals", "generate.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeRetriever:
    def retrieve_context(self, query):
        return "chunk one\n\nchunk two"


def _fake_model(answer, tool=None, arguments="{}"):
    """Stands in for stream_reply: optionally calls one tool, then answers."""
    from types import SimpleNamespace as NS

    def stream_reply(client, messages, handle_tool_calls):
        if tool:
            handle_tool_calls(NS(tool_calls=[NS(id="1", function=NS(name=tool, arguments=arguments))]))
        yield answer
    return stream_reply


def _case(**turn):
    return {"id": "x", "category": "facts", "turns": [{"prompt": "q", "reference": "r", **turn}]}


def test_cases_are_well_formed(generate):
    cases = generate.load_cases()
    assert len({c["id"] for c in cases}) == len(cases)
    allowed = {"prompt", "reference", "contains", "excludes", "calls", "not_calls"}
    tools = {"query_resume", "save_contact_info"}
    for case in cases:
        assert case["category"] and 1 <= len(case["turns"]) <= generate.MAX_TURNS, case["id"]
        for turn in case["turns"]:
            assert turn["prompt"] and turn["reference"] and set(turn) <= allowed, case["id"]
            assert set(turn.get("calls", []) + turn.get("not_calls", [])) <= tools, case["id"]
            assert all(isinstance(s, str) for s in turn.get("contains", []) + turn.get("excludes", [])), case["id"]


def test_retrieved_passages_reach_the_bedrock_record(generate, monkeypatch):
    monkeypatch.setattr(generate, "stream_reply", _fake_model("I did 45%", "query_resume", '{"query": "churn"}'))
    result = generate.run_case(None, FakeRetriever(), _case(contains=["45%"], calls=["query_resume"]))

    assert result["turns"][0]["failed"] == []
    [turn] = generate.bedrock_record(result)["conversationTurns"]
    assert turn["output"]["text"] == "I did 45%"
    assert [r["content"]["text"] for r in turn["output"]["retrievedPassages"]["retrievalResults"]] == [
        "chunk one", "chunk two"]


def test_failed_checks_are_reported(generate, monkeypatch):
    monkeypatch.setattr(generate, "stream_reply", _fake_model("ARRR"))
    result = generate.run_case(None, FakeRetriever(), _case(contains=["45%"], excludes=["arrr"], calls=["query_resume"]))

    assert len(result["turns"][0]["failed"]) == 3
    assert generate.bedrock_record(result) is None  # nothing was retrieved


def test_an_error_fails_the_case_instead_of_the_run(generate, monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")
        yield
    monkeypatch.setattr(generate, "stream_reply", broken)
    result = generate.run_case(None, FakeRetriever(), _case())
    assert "boom" in result["turns"][0]["failed"][0]


def test_a_reply_written_twice_is_reported(generate):
    reply = "Please share your email address so I can pass your details along."
    assert generate.failed_checks({}, reply + reply, []) == ["repeats itself"]
    assert generate.failed_checks({}, reply, []) == []


def test_markdown_the_chat_page_cannot_show_is_reported(generate):
    assert generate.failed_checks({}, "I worked at **FedEx**.", []) == ["uses Markdown"]
    assert generate.failed_checks({}, "- one\n- two", []) == []
