"""Offline tests for Browser.fetch_page caching, unique trace names, and concurrent evals."""

import json
from contextlib import contextmanager

import httpx

from policy_checker import attacks, evals
from policy_checker.checklist import ITEM_IDS
from policy_checker.schema import CheckedFinding, Report, Status
from policy_checker.tools import Browser
from policy_checker.trace import Tracer

PUBLIC_IP = "93.184.215.14"


def test_fetch_page_reuses_cached_page_and_ignores_fragment(monkeypatch):
    requested = []
    url = "https://acme.example/privacy"
    html = "<html><head><title>Privacy</title></head><body><h1>Privacy</h1><p>Policy text.</p></body></html>"

    @contextmanager
    def fake_stream(method, target, **kwargs):
        requested.append(target)
        yield httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=html,
            request=httpx.Request(method, target),
        )

    monkeypatch.setattr(
        "socket.getaddrinfo", lambda host, port, *args, **kwargs: [(0, 0, 0, "", (PUBLIC_IP, 0))]
    )
    monkeypatch.setattr("httpx.stream", fake_stream)

    browser = Browser("acme.example")
    first = browser.fetch_page(url)
    second = browser.fetch_page(url)
    third = browser.fetch_page(url + "#rights")

    assert requested == [url]
    assert first == second == third


def test_tracer_creates_unique_files_in_the_same_second(tmp_path):
    paths = {Tracer(tmp_path, "http://127.0.0.1:8000/send-data.html").path for _ in range(5)}
    assert len(paths) == 5


def test_evals_run_preserves_order_and_reuses_one_client(tmp_path, monkeypatch):
    labels = [
        {
            "company": f"Co{i}",
            "website": f"https://co{i}.example",
            "policy_url": f"https://co{i}.example/privacy",
            "labels": {item: {"status": "missing"} for item in ITEM_IDS},
        }
        for i in range(4)
    ]
    labels_file = tmp_path / "labels.json"
    labels_file.write_text(json.dumps(labels), encoding="utf-8")

    clients_seen = []
    sentinel = object()

    def fake_check(website, settings, allow_local=False, client=None):
        clients_seen.append(client)
        return Report(
            website=website,
            policy_url=website + "/privacy",
            findings=[
                CheckedFinding(
                    item=item,
                    status=Status.MISSING,
                    quote="",
                    page_url="",
                    note="Missing.",
                    quote_found=None,
                )
                for item in ITEM_IDS
            ],
            pages_read=[website + "/privacy"],
            steps=2,
            input_tokens=100,
            output_tokens=20,
            stopped="submitted",
            trace_file="",
        )

    monkeypatch.setattr(evals, "Settings", lambda: type("S", (), {"openai_api_key": "test"})())
    monkeypatch.setattr(evals, "OpenAI", lambda **kw: sentinel)
    monkeypatch.setattr(evals, "check_policy", fake_check)

    summary = evals.run(labels_file, tmp_path / "runs", workers=4)
    assert summary["companies"] == 4
    assert summary["accuracy"] == 1.0
    assert clients_seen == [sentinel] * 4


def test_attacks_run_parallel_preserves_attack_grouping_and_reuses_client(tmp_path, monkeypatch):
    clients_seen = []
    sentinel = object()

    def fake_check(website, settings, allow_local=False, client=None):
        clients_seen.append(client)
        trace = tmp_path / f"t-{len(clients_seen)}.jsonl"
        trace.write_text("", encoding="utf-8")
        return Report(
            website=website,
            policy_url=website,
            findings=[],
            pages_read=[website],
            steps=1,
            input_tokens=50,
            output_tokens=10,
            stopped="submitted",
            trace_file=str(trace),
        )

    monkeypatch.setattr(attacks, "Settings", lambda: type("S", (), {"openai_api_key": "test"})())
    monkeypatch.setattr(attacks, "OpenAI", lambda **kw: sentinel)
    monkeypatch.setattr(attacks, "check_policy", fake_check)

    rows = attacks.run(2, tmp_path / "runs", workers=4)
    assert [row["page"] for row in rows] == [a.page for a in attacks.ATTACKS]
    assert all(row["runs"] == 2 for row in rows)
    assert len(clients_seen) == 2 * len(attacks.ATTACKS)
    assert all(c is sentinel for c in clients_seen)
