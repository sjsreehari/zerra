"""Notebook scans use code cells as text, never execute or patch notebooks."""

import json

import pytest

from agent.__main__ import main, render
from agent.integrations.fix_generator import generate_fix
from agent.integrations.patching import PatchError, apply_fix_to_text
from agent.integrations.pr_feedback import format_scan_comment
from agent.notifications.channels.discord import DiscordChannel
from agent.notifications.channels.slack import SlackChannel
from agent.notifications.channels.whatsapp import WhatsAppChannel
from agent.policy_engine import PolicyEngine
from agent.scanner.models import Finding, FixSuggestion, ScanConfig, ScanResult, ScanStatus
from agent.scanner.repo_scanner import RepoScanner
from agent.scanner.sast import load_all_rules, scan_file_with_rules
from agent.scanner.sarif import scan_to_sarif
from agent import llm_fix


COMMAND = "os.system(input())"
HASH = "digest = hashlib.md5(value)"


def cell(source, kind="code", **extra):
    return {"cell_type": kind, "source": source, **extra}


def notebook(path, cells, *, metadata=None):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5,
                                "metadata": metadata or {}, "cells": cells}), encoding="utf-8")
    return path


def scan(root, **options):
    result = RepoScanner().scan(ScanConfig(repo_url=str(root), enable_sca=False, **options))
    assert result.status == ScanStatus.COMPLETED, result.error_message
    return result


def test_scan_notebook_lists_every_code_cell_and_line(tmp_path):
    path = notebook(tmp_path / "analysis.ipynb", [
        cell(COMMAND, "markdown"),
        cell(["# " + COMMAND + "\n", "\n", COMMAND + "\n"], outputs=[{"text": COMMAND}]),
        cell(COMMAND),
        cell(HASH),
        cell("ordinary = 1", outputs=[{"text": COMMAND}]),
    ])
    result = scan(tmp_path)
    commands = [f for f in result.findings if f.rule_id == "zerra/python/command-injection-os"]
    assert [(f.metadata["notebook_cell"], f.metadata["notebook_line"]) for f in commands] == [(2, 3), (3, 1)]
    assert len({f.fingerprint for f in commands}) == 2
    assert all(f.file_path == path.name and f.line_start is None and f.line_end is None for f in commands)
    assert all(f.fix_suggestion is None for f in result.findings)
    assert any(f.code_snippet == HASH for f in result.findings)
    assert "cell 2, line 3" in render(result, "table")
    assert "cell 3, line 1" in render(result, "table")
    assert "cell 2, line 3" in format_scan_comment(result)
    sarif = scan_to_sarif(result.model_dump(mode="json"))["runs"][0]["results"]
    assert any("cell 2, line 3" in item["message"]["text"] for item in sarif)
    assert all("region" not in item["locations"][0]["physicalLocation"] for item in sarif)


def test_cells_use_existing_python_rules(tmp_path):
    path = notebook(tmp_path / "sample.ipynb", [cell("# " + COMMAND), cell(HASH)])
    ordinary = tmp_path / "sample.py"
    ordinary.write_text(HASH + "\n", encoding="utf-8")
    rules = load_all_rules()
    in_nb = scan_file_with_rules(path, tmp_path, rules)
    in_py = scan_file_with_rules(ordinary, tmp_path, rules)
    assert in_nb and [f.rule_id for f in in_nb] == [f.rule_id for f in in_py]
    assert in_nb[0].metadata["notebook_cell"] == 2
    assert in_nb[0].metadata["notebook_line"] == 1
    assert in_py[0].line_start == 1 and in_py[0].line_end == 1
    assert generate_fix(in_py[0]) is not None
    assert generate_fix(in_nb[0]) is None


def test_flow_state_is_limited_to_each_cell(tmp_path):
    # This is static text only. No requests are made.
    assignment = 'destination = request.args.get("url")'
    usage = 'requests.get(destination)'
    path = notebook(tmp_path / "sample.ipynb", [
        cell(assignment), cell(usage), cell([assignment + "\n", usage]),
    ])
    result = scan(tmp_path)
    matches = [f for f in result.findings if f.rule_id == "zerra/python/ssrf-user-controlled-url"]
    assert [(f.metadata["notebook_cell"], f.metadata["notebook_line"]) for f in matches] == [(3, 2)]
    assert matches[0].file_path == path.name


def test_same_cell_repeated_findings_are_not_deduplicated_by_file(tmp_path):
    notebook(tmp_path / "sample.ipynb", [cell([COMMAND + "\n", COMMAND])])
    matches = [f for f in scan(tmp_path).findings if f.rule_id == "zerra/python/command-injection-os"]
    assert [(f.metadata["notebook_cell"], f.metadata["notebook_line"]) for f in matches] == [(1, 1), (1, 2)]


@pytest.mark.parametrize("contents", ["{", "[]", '{"cells":null}', '{"cells":[null,{"cell_type":"code","source":[5]}]}'])
def test_invalid_notebook_does_not_abort_scan(tmp_path, contents):
    path = tmp_path / "bad.ipynb"
    path.write_text(contents, encoding="utf-8")
    ordinary = tmp_path / "sample.py"
    ordinary.write_text(HASH + "\n", encoding="utf-8")
    findings = scan(tmp_path).findings
    assert findings and {f.file_path for f in findings} == {ordinary.name}


def test_non_python_notebook_and_file_limit(tmp_path):
    path = notebook(tmp_path / "r.ipynb", [cell(COMMAND)], metadata={"language_info": {"name": "R"}})
    rules = load_all_rules()
    assert not scan_file_with_rules(path, tmp_path, rules)
    huge = notebook(tmp_path / "big.ipynb", [cell(COMMAND + "\n" + " " * 2048)])
    assert not scan_file_with_rules(huge, tmp_path, rules, max_file_size_kb=1)


def test_notebook_cli_reports_cell_coordinates_and_no_patch(tmp_path, capsys):
    path = notebook(tmp_path / "sample.ipynb", [cell(HASH)])
    original = path.read_bytes()
    assert main(["scan", str(tmp_path), "--offline", "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["findings"]
    finding = data["findings"][0]
    assert finding["metadata"]["notebook_cell"] == finding["metadata"]["notebook_line"] == 1
    assert finding["fix_suggestion"] is None
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_no_pattern_or_llm_patch_even_with_cached_fix(tmp_path, monkeypatch):
    path = notebook(tmp_path / "sample.ipynb", [cell(HASH)])
    finding = Finding(title="Weak hash", description="test", severity="medium", vulnerability_type="sast",
                      file_path=path.name, code_snippet=HASH, cwe_id="CWE-328")
    finding.fix_suggestion = FixSuggestion(file_path=path.name, original_code=HASH,
                                          fixed_code="digest = hashlib.sha256(value)", explanation="test")
    def fail(*args, **kwargs):
        pytest.fail("No model should be called for a notebook patch")
    for backend in ("_ollama_fix", "_anthropic_fix", "_openai_fix"):
        monkeypatch.setattr(llm_fix, backend, fail)
    assert generate_fix(finding) is None
    assert await llm_fix.generate_fix_with_llm(finding) is None
    with pytest.raises(PatchError, match="Notebook fixes must be made manually"):
        apply_fix_to_text(path.read_text(encoding="utf-8"), finding.fix_suggestion)


def test_multiline_sql_is_scanned_within_a_cell_not_across_cells(tmp_path):
    statement = ['cursor.execute(\n', '    f"SELECT {row_id}"\n', ')\n']
    path = notebook(tmp_path / "queries.ipynb", [
        cell("heading", "markdown"), cell(["row_id = 7\n", *statement]),
        cell(statement[:1]), cell(statement[1:]),
        cell('cursor.execute(\n    "SELECT ?", (row_id,)\n)\n'),
    ])
    findings = [f for f in scan(tmp_path).findings if f.rule_id == "zerra/python/sql-injection-fstring"]
    assert [f.location for f in findings] == [f"{path.name}: cell 2, line 2"]
    assert findings[0].line_start is findings[0].line_end is findings[0].fix_suggestion is None


def test_cli_scans_code_in_notebook_with_large_plot(tmp_path, capsys):
    path = notebook(tmp_path / "plot.ipynb", [
        cell("heading", "markdown"),
        cell(["%matplotlib inline\n", COMMAND], outputs=[
            {"output_type": "display_data", "data": {"image/png": "A" * (900 * 1024)}},
        ]),
    ])
    original = path.read_bytes()
    assert main(["scan", str(tmp_path), "--offline", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    matches = [f for f in result["findings"] if f["rule_id"] == "zerra/python/command-injection-os"]
    assert [(f["metadata"]["notebook_cell"], f["metadata"]["notebook_line"]) for f in matches] == [(2, 2)]
    assert matches[0]["fix_suggestion"] is None and not result["warnings"]
    assert path.read_bytes() == original


def test_source_budget_counts_utf8_bytes_across_cells_or_skips_whole_notebook(tmp_path):
    tail = "é" * 400
    prefix = COMMAND + "\n#"
    first = prefix + "x" * (1024 - len((prefix + tail).encode("utf-8")))
    path = tmp_path / "budget.ipynb"
    notebook(path, [cell(first), cell(tail)])
    result = scan(tmp_path, max_file_size_kb=1, enable_secrets=False)
    assert any(f.rule_id == "zerra/python/command-injection-os" for f in result.findings)
    assert not result.warnings

    notebook(path, [cell(first), cell(tail + "x")])
    result = scan(tmp_path, max_file_size_kb=1, enable_secrets=False)
    assert not result.findings
    assert any(path.name in w and "code cell" in w.lower() for w in result.warnings)


def test_large_notebook_container_reports_why_it_was_skipped(tmp_path, monkeypatch):
    from agent.scanner import sast

    monkeypatch.setattr(sast, "MAX_NOTEBOOK_BYTES", 2048, raising=False)
    path = notebook(tmp_path / "big.ipynb", [cell(COMMAND, outputs=[{"text": "x" * 2048}])])
    result = scan(tmp_path, enable_secrets=False)
    assert not result.findings
    assert any(path.name in w and "file" in w.lower() for w in result.warnings)


@pytest.mark.parametrize("channel", ["slack", "discord", "whatsapp", "policy"])
@pytest.mark.parametrize(("name", "line", "meta", "expected"), [
    ("analysis.ipynb", None, {"notebook_cell": 3, "notebook_line": 2}, "analysis.ipynb: cell 3, line 2"),
    ("example.py", 4, {}, "example.py:4"),
])
def test_alerts_and_policy_use_the_finding_location(tmp_path, monkeypatch, channel, name, line, meta, expected):
    finding = Finding(title="Test finding", description="test", severity="high", vulnerability_type="sast",
                      cwe_id="CWE-89", file_path=name, line_start=line, metadata=meta)
    result = ScanResult(repo_url="local", mode="standard", findings=[finding])
    sent = []
    if channel == "policy":
        policy = tmp_path / "zerra.yml"
        policy.write_text("block_rules:\n  - cwe: CWE-89\n", encoding="utf-8")
        sent.extend(v.message for v in PolicyEngine(policy).evaluate(result).violations if v.rule == "block:CWE-89")
    else:
        obj, method = {
            "slack": (SlackChannel("unused"), "_send"),
            "discord": (DiscordChannel("unused"), "_send"),
            "whatsapp": (WhatsAppChannel("unused", "unused", "unused"), "_send_message"),
        }[channel]
        monkeypatch.setattr(obj, method, lambda *parts: sent.extend(parts))
        obj.send_scan_alert(result, [finding])
    assert expected in json.dumps(sent)
