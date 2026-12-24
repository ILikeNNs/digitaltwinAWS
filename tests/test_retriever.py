"""Tests for serverless/retriever.py, the in-memory resume search used by the Lambda."""
import importlib.util
import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _retriever(monkeypatch, tmp_path, chunks, query_vector):
    monkeypatch.syspath_prepend(ROOT)
    spec = importlib.util.spec_from_file_location("retriever_under_test", os.path.join(ROOT, "serverless", "retriever.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    index = tmp_path / "embeddings.json"
    index.write_text(json.dumps({"chunks": [{"text": t, "embedding": e} for t, e in chunks]}), encoding="utf-8")
    create = lambda model, input: SimpleNamespace(data=[SimpleNamespace(embedding=query_vector)])
    return module.Retriever(SimpleNamespace(embeddings=SimpleNamespace(create=create)), str(index))


def test_best_matches_come_back_in_resume_order(monkeypatch, tmp_path):
    chunks = [("first", [0.5, 0]), ("second", [0, 1]), ("third", [1, 0])]
    retriever = _retriever(monkeypatch, tmp_path, chunks, [1, 0])
    assert retriever.retrieve_context("q", n_results=2) == "first\n\nthird"
    assert retriever.retrieve_context("q") == "first\n\nsecond\n\nthird"
    assert retriever.retrieve_context("") == ""
