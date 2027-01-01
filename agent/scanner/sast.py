"""Pattern rule engine.

Rules live in ``agent/scanner/rules/*.yaml`` and are matched line by line. A rule
with a ``source`` also follows values: it reports ``pattern`` only where its
``{value}`` is the source itself or a variable set from it in the same function.
A rule with ``multiline`` is matched against whole statements, so a call whose
arguments are written over several lines is still read as one call.
"""

from __future__ import annotations

import json
import logging
import re
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

import yaml

from agent.scanner.files import collect_files, read_source
from agent.scanner.models import Finding, Severity, VulnerabilityType
from agent.scanner.secrets import redact

logger = logging.getLogger(__name__)

MAX_LINE_LENGTH = 2000
MAX_NOTEBOOK_BYTES = 16 * 1024 * 1024

_LANGUAGES = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".go": "go", ".rb": "ruby", ".java": "java",
    ".php": "php", ".rs": "rust", ".cs": "csharp", ".html": "html", ".sql": "sql",
    ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".xml": "xml",
    ".tf": "terraform", ".hcl": "terraform", ".sh": "shell", ".dockerfile": "docker",
}
_HASH_COMMENTS = {"python", "yaml", "shell", "ruby", "docker", "terraform"}
_SLASH_COMMENTS = {
    "javascript", "typescript", "go", "java", "php", "rust", "csharp", "terraform",
}


@dataclass(frozen=True)
class SASTRule:
    """A single pattern-based security rule."""

    id: str
    title: str
    description: str
    severity: Severity
    pattern: re.Pattern[str]
    languages: list[str]
    cwe_id: Optional[str] = None
    owasp_category: Optional[str] = None
    fix_hint: Optional[str] = None
    confidence: float = 0.8
    file_patterns: list[str] = field(default_factory=list)
    # Suppresses the rule for a whole file when it matches anywhere in it.
    negative_pattern: Optional[re.Pattern[str]] = None
    vulnerability_type: VulnerabilityType = VulnerabilityType.SAST
    # Report at most one match per file, for rules about something missing.
    once: bool = False
    # For flow rules: where untrusted values come from, and the sink template.
    source: Optional[str] = None
    template: str = ""
    # Match whole statements, so a call split over several lines is one line.
    multiline: bool = False


def load_rules_from_yaml(yaml_path: Path) -> list[SASTRule]:
    """Parse a rule file. An invalid rule raises, so a typo cannot silently
    disable a check."""
    flags = re.IGNORECASE | re.MULTILINE
    data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    rules = []
    for raw in (data or {}).get("rules", []):
        try:
            negative = raw.get("negative_pattern")
            source, template = raw.get("source"), raw["pattern"]
            if source and "{value}" not in template:
                raise ValueError("a rule with a source needs {value} in its pattern")
            rules.append(SASTRule(
                id=raw["id"],
                title=raw["title"],
                description=raw.get("description", ""),
                severity=Severity(raw.get("severity", "medium").lower()),
                pattern=re.compile(template.replace("{value}", f"(?:{source})") if source else template, flags),
                languages=raw.get("languages", []),
                cwe_id=raw.get("cwe_id"),
                owasp_category=raw.get("owasp_category"),
                fix_hint=raw.get("fix_hint"),
                confidence=float(raw.get("confidence", 0.8)),
                file_patterns=raw.get("file_patterns", []),
                negative_pattern=re.compile(negative, flags) if negative else None,
                vulnerability_type=VulnerabilityType(raw.get("type", "sast")),
                once=bool(raw.get("once", False)),
                source=source,
                template=template,
                multiline=bool(raw.get("multiline", False)),
            ))
        except (KeyError, ValueError, re.error) as error:
            raise ValueError(f"Invalid rule {raw.get('id', '?')} in {yaml_path.name}: {error}") from error
    return rules


@lru_cache(maxsize=8)
def load_all_rules(rules_dir: Path | None = None) -> list[SASTRule]:
    """Load every rule file, sorted by name."""
    folder = rules_dir or Path(__file__).parent / "rules"
    return [rule for path in sorted(folder.glob("*.y*ml")) for rule in load_rules_from_yaml(path)]


def language_of(path: Path) -> str | None:
    """Return the rule language for a file, or None when no rules apply."""
    if path.name.lower() == "dockerfile" or path.name.lower().startswith("dockerfile."):
        return "docker"
    return _LANGUAGES.get(path.suffix.lower())


def _is_comment(line: str, language: str) -> bool:
    if language in _HASH_COMMENTS and line.startswith("#"):
        return True
    return language in _SLASH_COMMENTS and line.startswith(("//", "/*", "* "))


_FUNCTION_EDGE = re.compile(r"(?:func|def|async def|class|function|async function|export)\b|\}")
_ASSIGNMENT = re.compile(r"\s*(?:(?:const|let|var)\s+)?(\w+)(?:\s*,\s*\w+)*\s*(?::=|=(?!=))(.*)")


def _flow_matches(rule: SASTRule, lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Lines where a value from the rule's source reaches its sink.

    This follows plain assignments inside one function. It does not see calls
    into other functions, so it misses some flows rather than guessing.
    """
    source = re.compile(rule.source or "", re.IGNORECASE)
    tainted: set[str] = set()
    matches = []
    for number, line in lines:
        if _FUNCTION_EDGE.match(line):
            tainted = set()
        names = "|".join(sorted(map(re.escape, tainted)))
        value = f"(?:{rule.source}" + (rf"|\b(?:{names})\b" if names else "") + ")"
        reached = re.search(rule.template.replace("{value}", value), line, re.IGNORECASE)
        if reached:
            matches.append((number, line))
        assignment = _ASSIGNMENT.match(line)
        if assignment:
            target, expression = assignment.groups()
            used = names and re.search(rf"\b(?:{names})\b", expression)
            if not reached and (source.search(expression) or used):
                tainted.add(target)
            else:
                tainted.discard(target)
    return matches


_TOKEN = re.compile(r"""//|\#|'''|\"\"\"|["'()\[\]{}]""")


def _escaped(text: str, index: int) -> bool:
    """Whether the character at ``index`` is preceded by an odd backslash run."""
    backslashes = 0
    while index > 0 and text[index - 1] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 1


def _statement_blocks(lines: list[tuple[int, str]], language: str) -> list[list[tuple[int, str]]]:
    """Group lines into statements, so a call split over several lines reads as one.

    A statement continues while a bracket or a quoted string is still open, or
    the line ends with a backslash. Brackets inside strings and comments do not
    count. Returns an empty list when every statement fits on one line.
    """
    hash_comments = language in _HASH_COMMENTS
    slash_comments = language in _SLASH_COMMENTS
    blocks: list[list[tuple[int, str]]] = []
    block: list[tuple[int, str]] = []
    depth = 0
    quote = ""
    for number, line in lines:
        balanced = (line.count("(") == line.count(")") and line.count("[") == line.count("]")
                    and line.count("{") == line.count("}"))
        if (depth == 0 and not quote and balanced and "'''" not in line and '"""' not in line
                and not line.rstrip().endswith("\\")):
            if block:
                block.append((number, line))
                blocks.append(block)
                block = []
            else:
                blocks.append([(number, line)])
            continue
        code_end = len(line)
        index = 0
        while index < len(line):
            if quote:
                end = line.find(quote, index)
                if len(quote) == 1:
                    while end != -1 and _escaped(line, end):
                        end = line.find(quote, end + 1)
                if end == -1:
                    break
                index = end + len(quote)
                quote = ""
                continue
            token = _TOKEN.search(line, index)
            if token is None:
                break
            text = token.group(0)
            index = token.end()
            if (text == "//" and slash_comments) or (text == "#" and hash_comments):
                code_end = token.start()
                break
            if text in ("'''", '"""', '"', "'"):
                quote = text
            elif text in "([{":
                depth += 1
            elif text in ")]}":
                depth = max(depth - 1, 0)
        code = line[:code_end]
        block.append((number, code))
        if depth == 0 and not quote and not code.rstrip().endswith("\\"):
            blocks.append(block)
            block = []
    if block:
        blocks.append(block)
    if all(len(item) == 1 for item in blocks):
        return []
    return blocks


def _argument_end(text: str, open_index: int) -> int:
    """Where the first argument of the call at ``text[open_index]`` ends.

    The result is the index of the comma after the first argument, or of the
    closing bracket when the call has only one argument.
    """
    depth = 0
    quote = ""
    index = open_index + 1
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if text.startswith(quote, index):
                index += len(quote)
                quote = ""
                continue
            index += 1
            continue
        if char in "\"'":
            quote = char * 3 if text.startswith(char * 3, index) else char
            index += len(quote)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return index
            depth -= 1
        elif char == "," and depth == 0:
            return index
        index += 1
    return len(text)


_CALL = re.compile(r"[A-Za-z_][\w.]*\s*\(")


def _block_matches(
    rule: SASTRule,
    blocks: list[list[tuple[int, str]]],
    reported: set[int],
) -> list[tuple[int, str, int]]:
    """Find matches a single line does not show, reading each statement whole.

    Only matches inside the first argument of a call count, so a pattern cannot
    run on past the call or into the next argument. ``reported`` holds the
    lines the line scan already reported. Returns ``(start line, statement,
    end line)`` for every new match.
    """
    matches: list[tuple[int, str, int]] = []
    for block in blocks:
        if len(block) < 2:
            continue
        pieces: list[str] = []
        starts: list[tuple[int, int]] = []
        offset = 0
        for number, text in block:
            text = text.strip()
            starts.append((offset, number))
            pieces.append(text)
            offset += len(text) + 1
        joined = " ".join(pieces)
        positions = [start for start, _ in starts]
        seen: set[int] = set()
        for call in _CALL.finditer(joined):
            fragment = joined[call.start():_argument_end(joined, call.end() - 1)]
            for hit in rule.pattern.finditer(fragment):
                start = call.start() + hit.start()
                if start in seen:
                    continue
                seen.add(start)
                line = starts[max(bisect_right(positions, start) - 1, 0)][1]
                end = starts[max(bisect_right(positions, start + hit.end() - 1) - 1, 0)][1]
                if line == end and line in reported:
                    continue
                matches.append((line, joined, end))
    return matches


def _notebook_cells(content: bytes) -> Iterator[tuple[int, str]]:
    """Read Python code cells from notebook JSON, without executing them.

    Cell numbers refer to the position among all cells, including Markdown.
    Jupyter permits either one string or an array of source strings.
    """
    try:
        notebook = json.loads(content)
    except (ValueError, RecursionError):
        return
    if not isinstance(notebook, dict) or not isinstance(notebook.get("cells"), list):
        return
    metadata = notebook.get("metadata")
    if isinstance(metadata, dict):
        language_info = metadata.get("language_info")
        kernelspec = metadata.get("kernelspec")
        language = language_info.get("name") if isinstance(language_info, dict) else None
        if not language and isinstance(kernelspec, dict):
            language = kernelspec.get("language")
        if isinstance(language, str) and language.lower() not in ("python", "python2", "python3"):
            return
    for cell_number, cell in enumerate(notebook["cells"], start=1):
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        source = cell.get("source")
        if isinstance(source, list) and all(isinstance(line, str) for line in source):
            source = "".join(source)
        if isinstance(source, str):
            yield cell_number, source


def _scan_notebook(
    path: Path, relative: str, rules: list[SASTRule], source_budget: int, warnings: list[str] | None,
) -> list[Finding]:
    """Bound the JSON container separately from the total decoded Python source."""
    def skip(reason: str) -> list[Finding]:
        message = f"Skipped {relative}: {reason}."
        if warnings is not None:
            warnings.append(message)
        else:
            logger.warning("%s", message)
        return []

    file_limit = f"notebook file exceeds {MAX_NOTEBOOK_BYTES:,} bytes"
    if path.stat().st_size > MAX_NOTEBOOK_BYTES:
        return skip(file_limit)
    with path.open("rb") as stream:
        raw = stream.read(MAX_NOTEBOOK_BYTES + 1)
    if len(raw) > MAX_NOTEBOOK_BYTES:
        return skip(file_limit)

    # Check the whole budget before scanning: do not return partial results.
    cells: list[tuple[int, str]] = []
    remaining = source_budget
    for number, source in _notebook_cells(raw):
        remaining -= len(source.encode("utf-8", errors="surrogatepass"))
        if remaining < 0:
            return skip(f"combined code cell source exceeds {source_budget:,} bytes")
        cells.append((number, source))
    return [finding for number, source in cells
            for finding in _scan_source(source, path, relative, "python", rules, cell_number=number)]


def scan_file_with_rules(
    file_path: Path,
    repo_root: Path,
    rules: list[SASTRule],
    *,
    max_file_size_kb: int = 500,
    warnings: list[str] | None = None,
) -> list[Finding]:
    """Scan one file against every applicable rule."""
    notebook = file_path.suffix.lower() == ".ipynb"
    language = "python" if notebook else language_of(file_path)
    if language is None:
        return []
    relative = file_path.relative_to(repo_root).as_posix()
    try:
        if notebook:
            return _scan_notebook(file_path, relative, rules, max_file_size_kb * 1024, warnings)
        if file_path.stat().st_size > max_file_size_kb * 1024:
            return []
        content = read_source(file_path)
    except OSError:
        return []
    return _scan_source(content, file_path, relative, language, rules)


def _scan_source(
    content: str,
    file_path: Path,
    relative: str,
    language: str,
    rules: list[SASTRule],
    *,
    cell_number: int | None = None,
) -> list[Finding]:
    lines = [
        (number, line) for number, line in enumerate(content.splitlines(), start=1)
        if len(line) <= MAX_LINE_LENGTH and not _is_comment(line.strip(), language)
    ]
    findings: list[Finding] = []
    blocks: list[list[tuple[int, str]]] | None = None
    for rule in rules:
        if rule.languages and language not in rule.languages:
            continue
        if rule.file_patterns and not any(file_path.match(pattern) for pattern in rule.file_patterns):
            continue
        if rule.negative_pattern and rule.negative_pattern.search(content):
            continue
        if rule.multiline:
            matches = [(number, line, number) for number, line in lines if rule.pattern.search(line)]
            if blocks is None:
                blocks = _statement_blocks(lines, language)
            if blocks:
                matches += _block_matches(rule, blocks, {number for number, _, _ in matches})
        elif rule.source:
            matches = [(number, line, number) for number, line in _flow_matches(rule, lines)]
        else:
            matches = [(number, line, number) for number, line in lines if rule.pattern.search(line)]
        for number, line, end in matches:
            metadata = {"fix_hint": rule.fix_hint} if rule.fix_hint else {}
            description = rule.description
            if cell_number is not None:
                metadata.update(notebook_cell=cell_number, notebook_line=number)
                description = f"{description} (Notebook cell {cell_number}, line {number}.)"
            findings.append(Finding(
                title=rule.title,
                description=description,
                severity=rule.severity,
                vulnerability_type=rule.vulnerability_type,
                cwe_id=rule.cwe_id,
                owasp_category=rule.owasp_category,
                file_path=relative,
                # Cell-relative lines are not physical lines in the JSON file.
                line_start=number if cell_number is None else None,
                line_end=end if cell_number is None else None,
                code_snippet=redact(line.strip())[:300],
                rule_id=rule.id,
                confidence=rule.confidence,
                metadata=metadata,
            ))
            if rule.once:
                break
    return findings


def scan_directory_with_rules(
    repo_path: str | Path,
    rules: list[SASTRule] | None = None,
    excluded_dirs: list[str] | None = None,
    max_file_size_kb: int = 500,
) -> list[Finding]:
    """Scan a folder with the pattern rules."""
    project = collect_files(repo_path, excluded_dirs)
    active = load_all_rules() if rules is None else rules
    return [
        finding for path, _ in project
        for finding in scan_file_with_rules(path, project.root, active, max_file_size_kb=max_file_size_kb)
    ]
