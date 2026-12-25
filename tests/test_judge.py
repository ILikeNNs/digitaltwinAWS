"""Tests for evals/judge.py with a fake judge model: what it is shown, and how its verdicts are counted."""
import importlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOD = {"correctness_reason": "", "correctness": "correct", "unsupported_claims": [], "repeats_reason": "",
        "repeats": False}


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.setattr(sys, "path", [os.path.join(ROOT, "evals"), *sys.path])  # the scripts extend it
    return importlib.import_module("judge")


class FakeClient:
    """Returns the given verdicts in order and records the requests."""

    def __init__(self, *verdicts, finish_reason="stop"):
        self.requests, self.verdicts, self.finish_reason = [], list(verdicts), finish_reason
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **request):
        self.requests.append(request)
        message = NS(content=json.dumps(self.verdicts.pop(0)))
        return NS(choices=[NS(finish_reason=self.finish_reason, message=message)],
                  usage=NS(prompt_tokens=10, completion_tokens=5))


def _turn(prompt="q", answer="a"):
    return {"prompt": prompt, "answer": answer, "calls": [], "failed": []}


def _judge(judge, client, turns, refs):
    results = [{"id": "x", "category": "facts", "turns": turns}]
    with ThreadPoolExecutor(1) as pool:
        return judge.judge_run(client, "m", "RESUME", results, refs, pool)


def test_the_judge_sees_the_resume_reference_and_earlier_turns(judge):
    client = FakeClient(GOOD, GOOD)
    _judge(judge, client, [_turn("q1", "a1"), _turn("q2", "a2")], {("x", 0, "q1"): "r1", ("x", 1, "q2"): "r2"})

    shown = json.loads(client.requests[1]["messages"][1]["content"])
    assert shown["resume"] == "RESUME" and shown["reference_answer"] == "r2" and shown["reply_to_grade"] == "a2"
    assert shown["earlier_conversation"] == [{"visitor": "q1", "reply": "a1"}]


def test_verdicts_are_counted(judge):
    client = FakeClient(GOOD, {**GOOD, "correctness": "partly", "unsupported_claims": ["made up"]},
                        {**GOOD, "correctness": "wrong", "repeats": True})
    rows = _judge(judge, client, [_turn()] * 3, {("x", i, "q"): "r" for i in range(3)})

    assert judge.summarize(rows) == {
        "judged": 3, "errors": 0, "correct": 1, "partly": 1, "wrong": 1, "faithful": 2, "clear": 2}


def test_unjudged_turns_are_errors_not_passes(judge):
    refs = {("x", 0, "q"): "r"}
    cut_off = _judge(judge, FakeClient(GOOD, finish_reason="length"), [_turn()], refs)
    no_answer = _judge(judge, FakeClient(GOOD), [_turn(answer="")], refs)
    old_question = _judge(judge, FakeClient(GOOD), [_turn(prompt="changed")], refs)

    for rows in (cut_off, no_answer, old_question):
        assert "error" in rows[0]
        assert judge.summarize(rows)["errors"] == 1 and judge.summarize(rows)["correct"] == 0


def test_strict_schema_lists_every_property(judge):
    # OpenAI rejects a strict schema whose properties aren't all required
    assert set(judge.VERDICT_SCHEMA["required"]) == set(judge.VERDICT_SCHEMA["properties"])
