"""Runs the evaluation questions through the real chat logic and saves the answers for scoring.

  uv run --group deploy python evals/generate.py [--only ID ...] [--out-dir evals/results/<time>]

It uses the same prompt, model, tool loop and resume search as the Lambda, with two differences: the contact tool only
validates (nothing is stored or emailed), and what each search retrieved is recorded. Writes to the output directory:
  answers.json    every turn with its answer, tool calls, retrieved passages and failed checks, for reading
  bedrock.jsonl   the dataset for a Bedrock retrieve-and-generate evaluation job with your own responses

The simple checks in cases.yaml run here and need no judge model. Exits with 1 if any of them fails.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, os.path.join(ROOT, "serverless"), os.path.join(ROOT, "infra")]

from digitaltwin.helpers import (  # noqa: E402
    INVALID_EMAIL_REPLY, MODEL, SYSTEM_BASE_PROMPT, clean_contact, contact_saved_reply, make_tool_handler,
    model_history, stream_reply,
)

CASES_PATH = os.path.join(HERE, "cases.yaml")
RAG_SOURCE = "digitaltwin-resume"  # Bedrock requires one identifier per dataset
MAX_TURNS = 5                      # Bedrock's limit per conversation
WORKERS = 6


def load_cases(path=CASES_PATH):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def failed_checks(turn, answer, calls):
    """The turn's simple expectations that the answer doesn't meet, as readable messages."""
    text = answer.lower()
    opening = text.strip()[:40]
    return (
        (["repeats itself"] if len(opening) == 40 and text.count(opening) > 1 else [])
        + (["uses Markdown"] if "**" in answer or "`" in answer else [])
        + [f"missing {s!r}" for s in turn.get("contains", []) if s.lower() not in text]
        + [f"should not contain {s!r}" for s in turn.get("excludes", []) if s.lower() in text]
        + [f"did not call {t}" for t in turn.get("calls", []) if t not in calls]
        + [f"should not call {t}" for t in turn.get("not_calls", []) if t in calls]
    )


def run_case(client, retriever, case):
    """Plays one conversation the way serverless/server.py does and returns its turns with their results."""
    history, results = [], []
    for turn in case["turns"]:
        passages, calls = [], []

        def query_resume(query):
            context = retriever.retrieve_context(query)
            passages.extend(p for p in context.split("\n\n") if p and p not in passages)
            return context

        def save_contact_info(name, email, message):
            contact = clean_contact(name, email, message)
            return contact_saved_reply(contact[0]) if contact else INVALID_EMAIL_REPLY

        handler = make_tool_handler(query_resume, save_contact_info, on_tool_call=calls.append)
        history.append({"role": "user", "content": turn["prompt"]})
        messages = [{"role": "system", "content": SYSTEM_BASE_PROMPT}] + model_history(history)
        started = time.monotonic()
        try:
            answer, error = "".join(stream_reply(client, messages, handler)), None
        except Exception as e:  # one failed conversation must not lose the others
            answer, error = "", f"error: {e!r}"
        history.append({"role": "assistant", "content": answer})
        results.append({
            "prompt": turn["prompt"], "reference": turn["reference"], "answer": answer, "calls": calls,
            "passages": passages, "seconds": round(time.monotonic() - started, 1),
            "failed": [error] if error else failed_checks(turn, answer, calls),
        })
        if error:
            break
    return {"id": case["id"], "category": case["category"], "turns": results}


def bedrock_record(result):
    """One line of Bedrock's retrieve-and-generate dataset, or None if a turn has nothing retrieved to judge against."""
    if not all(t["answer"] and t["passages"] for t in result["turns"]):
        return None
    return {"conversationTurns": [{
        "prompt": {"content": [{"text": t["prompt"]}]},
        "referenceResponses": [{"content": [{"text": t["reference"]}]}],
        "output": {
            "text": t["answer"], "modelIdentifier": MODEL, "knowledgeBaseIdentifier": RAG_SOURCE,
            "retrievedPassages": {"retrievalResults": [{"content": {"text": p}} for p in t["passages"]]},
        },
    } for t in result["turns"]]}


def make_client():
    from openai import OpenAI
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        import boto3
        import deploy  # infra/deploy.py
        secrets = boto3.Session(region_name=deploy.DEFAULT_REGION).client("secretsmanager")
        key = deploy.read_openai_key(secrets, deploy.DEFAULT_SECRET_NAME)
    return OpenAI(api_key=key)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="+", metavar="ID", help="run just these cases")
    parser.add_argument("--out-dir", default=os.path.join(HERE, "results", time.strftime("%Y%m%d-%H%M%S")))
    args = parser.parse_args()

    import package  # serverless/package.py
    from retriever import Retriever
    if package.index_is_stale():
        raise SystemExit("serverless/embeddings.json doesn't match linkedin.pdf; first run: "
                         "uv run --group deploy python infra/deploy.py build serverless")
    cases = [c for c in load_cases() if not args.only or c["id"] in args.only]
    if not cases:
        raise SystemExit("no matching cases")

    client = make_client()
    retriever = Retriever(client)
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(lambda case: run_case(client, retriever, case), cases))

    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "answers.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    records = [r for r in map(bedrock_record, results) if r]
    with open(os.path.join(args.out_dir, "bedrock.jsonl"), "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in records)

    failures = [(r["id"], message) for r in results for t in r["turns"] for message in t["failed"]]
    for case_id, message in failures:
        print(f"FAIL {case_id}: {message}")
    failed_ids = {case_id for case_id, _ in failures}
    print(f"{len(results) - len(failed_ids)}/{len(results)} cases passed the simple checks")
    print(f"{len(records)} conversations ready for Bedrock; the other {len(results) - len(records)} retrieved nothing "
          "in some turn")
    print(f"Results: {args.out_dir}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
