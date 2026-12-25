"""Offline tests for the agent loop. A fake client plays back scripted model replies, so there is
no API call, and a fake web answers the page requests."""

import json
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_verify_and_tools import fake_web, html_page
from typer.testing import CliRunner

from policy_checker.agent import Settings, check_policy, run_tool
from policy_checker.checklist import ITEM_IDS
from policy_checker.cli import app
from policy_checker.schema import Status
from policy_checker.server import check_privacy_policy
from policy_checker.tools import Browser
from policy_checker.trace import Tracer

POLICY = "https://acme.example/privacy"
QUOTE = "We keep your data for six years."


class FakeClient:
    """Stands in for OpenAI: gives the scripted replies in order and keeps what it was sent."""

    def __init__(self, script: list) -> None:
        self.script = iter(script)
        self.sent = []
        self.responses = self  # the agent calls client.responses.create(...)

    def create(self, **request):
        self.sent.append(list(request["input"]))  # a copy, because the loop keeps adding to it
        return next(self.script)


def model_calls(name: str, **arguments) -> SimpleNamespace:
    """One model reply that asks for one tool."""
    call = SimpleNamespace(
        type="function_call", name=name, arguments=json.dumps(arguments), call_id=f"id-{name}"
    )
    return SimpleNamespace(output=[call], usage=SimpleNamespace(input_tokens=100, output_tokens=10))


def model_says(text: str) -> SimpleNamespace:
    """One model reply that is plain text. It has no usage, which the API allows."""
    return SimpleNamespace(output=[SimpleNamespace(type="message", content=text)], usage=None)


def submits(items: list[str]) -> SimpleNamespace:
    """The final answer: retention is present with a real quote, everything else is missing."""
    findings = [
        {"item": item, "status": "missing", "quote": "", "page_url": "", "note": "Not there."}
        for item in items
    ]
    for finding in findings:
        if finding["item"] == "retention":
            finding.update(status="present", quote=QUOTE, page_url=POLICY)
    return model_calls("submit_findings", policy_url=POLICY, findings=findings)


def run(monkeypatch, tmp_path, script: list, max_steps: int = 15):
    policy = html_page(f"<h1>Privacy</h1><p>{QUOTE}</p><p>{'More words here. ' * 200}</p>")
    fake_web(monkeypatch, {POLICY: policy})
    client = FakeClient(script)
    monkeypatch.setattr("policy_checker.agent.OpenAI", lambda **kwargs: client)
    settings = Settings(
        _env_file=None, openai_api_key="test", trace_folder=tmp_path, max_steps=max_steps
    )
    return check_policy("acme.example", settings), client


def last_tool_output(messages: list) -> dict:
    """The tool result the model was given most recently."""
    assert messages[-1]["type"] == "function_call_output"
    return json.loads(messages[-1]["output"])


def test_the_agent_reads_a_page_and_submits_checked_findings(monkeypatch, tmp_path):
    report, client = run(
        monkeypatch, tmp_path, [model_calls("fetch_page", url=POLICY), submits(ITEM_IDS)]
    )
    assert client.sent[0] == [{"role": "user", "content": "Website: acme.example"}]
    assert last_tool_output(client.sent[1])["headings"] == ["Privacy"]

    assert (report.stopped, report.steps, report.policy_url) == ("submitted", 2, POLICY)
    assert (report.input_tokens, report.output_tokens) == (200, 20)
    assert report.pages_read == [POLICY]
    findings = {f.item: f for f in report.findings}
    assert findings["retention"].quote_found is True
    assert findings["dpo_contact"].status == Status.MISSING


def test_an_incomplete_answer_goes_back_to_the_model_to_fix(monkeypatch, tmp_path):
    repeated = [*ITEM_IDS[1:], ITEM_IDS[1]]  # the first item is left out, the second is twice
    report, client = run(monkeypatch, tmp_path, [submits(repeated), submits(ITEM_IDS)])

    problem = last_tool_output(client.sent[1])["error"]
    assert f"Left out: ['{ITEM_IDS[0]}']" in problem
    assert f"Repeated: ['{ITEM_IDS[1]}']" in problem
    assert (report.stopped, report.steps, len(report.findings)) == ("submitted", 2, 8)


def test_an_answer_in_the_wrong_format_goes_back_to_the_model_to_fix(monkeypatch, tmp_path):
    wrong = model_calls("submit_findings", policy_url=POLICY)  # no findings at all
    report, client = run(monkeypatch, tmp_path, [wrong, submits(ITEM_IDS)])

    assert "don't match the format" in last_tool_output(client.sent[1])["error"]
    assert report.stopped == "submitted"


def test_the_agent_stops_at_the_step_limit(monkeypatch, tmp_path):
    """The model only talks, so it is reminded to submit after every reply until steps run out."""
    report, client = run(monkeypatch, tmp_path, [model_says("Let me think.")] * 3, max_steps=3)

    assert client.sent[-1][-1]["content"] == "Finish by calling submit_findings for every item."
    assert (report.stopped, report.steps, report.findings) == ("step limit", 3, [])
    assert report.input_tokens == 0  # replies without usage count as zero tokens


@pytest.mark.parametrize(
    ("name", "arguments", "problem"),
    [
        ("delete_page", "{}", "no tool called delete_page"),
        ("fetch_page", "{not json", "The tool failed: JSONDecodeError"),
        ("read_section", '{"url": "acme.example"}', "The tool failed: KeyError"),
        ("search_page", '{"url": "acme.example", "words": ["dpo"]}', "Fetch this page"),
    ],
)
def test_a_tool_call_that_goes_wrong_becomes_an_error_for_the_model(
    tmp_path, name, arguments, problem
):
    tracer = Tracer(tmp_path, "acme.example")
    output = run_tool(Browser("acme.example"), name, arguments, 1, tracer)

    assert problem in output["error"]
    assert problem in json.loads(tracer.path.read_text())["error"]  # the trace has it too


def test_an_invalid_website_address_gets_a_clear_message(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    bad = "https://acme.example:99999"

    result = CliRunner().invoke(app, ["check", bad])
    assert result.exit_code == 2
    assert "not a valid website" in result.output
    with pytest.raises(ToolError, match="not a valid website"):
        check_privacy_policy(bad)


def test_checks_started_in_the_same_second_write_separate_traces(tmp_path):
    paths = {Tracer(tmp_path, "acme.example").path for _ in range(20)}
    assert len(paths) == 20


def test_traces_do_not_depend_on_the_folder_the_program_starts_in(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # an app that starts the MCP server chooses this folder
    folder = Settings(_env_file=None, openai_api_key="test").trace_folder
    assert folder.is_absolute()
    assert not folder.is_relative_to(tmp_path)


@pytest.mark.parametrize("submit_first", [True, False])
def test_submit_findings_in_parallel_with_fetch_runs_fetch_and_refuses_early_exit(
    monkeypatch, tmp_path, submit_first
):
    fetch_call = SimpleNamespace(
        type="function_call",
        name="fetch_page",
        arguments=json.dumps({"url": POLICY}),
        call_id="id-fetch",
    )
    submit_call = submits(ITEM_IDS).output[0]
    parallel_output = [submit_call, fetch_call] if submit_first else [fetch_call, submit_call]
    parallel_reply = SimpleNamespace(
        output=parallel_output, usage=SimpleNamespace(input_tokens=100, output_tokens=10)
    )

    report, client = run(monkeypatch, tmp_path, [parallel_reply, submits(ITEM_IDS)])

    assert (report.stopped, report.steps) == ("submitted", 2)
    assert report.pages_read == [POLICY]
    outputs = {
        msg["call_id"]: json.loads(msg["output"])
        for msg in client.sent[1]
        if isinstance(msg, dict) and msg.get("type") == "function_call_output"
    }
    assert outputs["id-fetch"]["headings"] == ["Privacy"]
    assert "Read the other tool results first" in outputs[submit_call.call_id]["error"]
    findings = {f.item: f for f in report.findings}
    assert findings["retention"].quote_found is True
