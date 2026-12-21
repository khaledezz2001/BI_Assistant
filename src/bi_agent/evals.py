"""Evaluation harness: run golden questions through the agent and score the answers.

Golden file format (evals/golden.yaml):

    snapshot_as_at: "23 Nov 2026"     # data date the expected facts were written for
    defaults:
      require_as_at: true             # answer must state the data date ("as at" / "as of")
      must_not_include: ["status: empty", "not_available"]
    questions:
      - id: q1_outstanding
        question: "What is outstanding for Veridis and Sucaba?"
        expect_tools: [search_client, get_client_briefing]
        max_steps: 6
        must_include:
          - AD2600282                       # plain text
          - ["8,400", "8400"]               # list = any of these
          - any: ["Opening Bank Account"]   # dict form, can be marked as a known gap:
            known_gap: "service description not in the briefing yet"
        must_not_include: ["32,517"]
      - id: q3_ambiguous
        question: "how much does Veridus owe?"
        expect_clarification: true      # pass = the answer asks which client (no data date needed)
        must_include: ["Veridis", "Veridas"]

Matching ignores case, extra spaces and thousands separators ("AED 8,400" == "aed 8400").
`known_gap` checks are reported but do not fail the question: they track what the
system cannot do yet, so you can see them flip to passing as you improve it.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .orchestrator import AgentResponse, BIAgent

AS_AT_PATTERN = re.compile(r"\bas (at|of)\b", re.IGNORECASE)
_THRESHOLD_BEFORE = re.compile(
    r"\b(over|more than|less than|under|at least|above|below|older than|newer than|up to)\s*(aed\s*)?$",
    re.IGNORECASE,
)
_NUM_PATTERN = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])-?\d+(?:\.\d+)?")


# ---------------------------------------------------------------- golden file


@dataclass
class Check:
    options: list[str]
    known_gap: str = ""

    @property
    def label(self) -> str:
        return " | ".join(self.options)


@dataclass
class GoldenQuestion:
    id: str
    question: str
    must_include: list[Check] = field(default_factory=list)
    must_not_include: list[str] = field(default_factory=list)
    expect_tools: list[str] = field(default_factory=list)
    max_steps: int | None = None
    require_as_at: bool = True
    expect_clarification: bool = False
    notes: str = ""


@dataclass
class GoldenSet:
    questions: list[GoldenQuestion]
    snapshot_as_at: str = ""


def _to_check(item: Any) -> Check:
    if isinstance(item, str):
        return Check([item])
    if isinstance(item, list):
        return Check([str(x) for x in item])
    if isinstance(item, dict):
        opts = item.get("any") or item.get("text")
        opts = [opts] if isinstance(opts, str) else list(opts or [])
        return Check([str(x) for x in opts], known_gap=str(item.get("known_gap") or ""))
    raise ValueError(f"Unsupported must_include item: {item!r}")


def load_golden(path: Path) -> GoldenSet:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = data.get("defaults") or {}
    default_not = list(defaults.get("must_not_include") or [])
    questions = []
    for q in data.get("questions") or []:
        questions.append(
            GoldenQuestion(
                id=str(q["id"]),
                question=str(q["question"]),
                must_include=[_to_check(x) for x in q.get("must_include") or []],
                must_not_include=default_not + list(q.get("must_not_include") or []),
                expect_tools=list(q.get("expect_tools") or []),
                max_steps=q.get("max_steps"),
                require_as_at=bool(q.get("require_as_at", defaults.get("require_as_at", True))),
                expect_clarification=bool(q.get("expect_clarification", False)),
                notes=str(q.get("notes") or ""),
            )
        )
    return GoldenSet(questions=questions, snapshot_as_at=str(data.get("snapshot_as_at") or ""))


# ---------------------------------------------------------------- scoring


def normalize(text: str) -> str:
    """Lower-case, collapse whitespace, drop thousands separators."""
    t = (text or "").lower()
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _numbers(text: str) -> set[float]:
    out: set[float] = set()
    for m in _NUM_PATTERN.findall(text or ""):
        try:
            out.add(round(float(m.replace(",", "")), 2))
        except ValueError:
            pass
    return out


def unverified_numbers(answer: str, tool_outputs: list[str]) -> list[str]:
    """Numbers in the answer (>= 100, not a year) that appear in no tool output.

    Not every hit is a hallucination (a correct sum is also 'unverified'), but a
    rising count is a strong warning sign, so it is reported, not failed.
    """
    seen = set()
    for out in tool_outputs:
        seen |= _numbers(out)
    flagged = []
    for m in _NUM_PATTERN.finditer(answer or ""):
        raw = m.group(0)
        val = round(float(raw.replace(",", "")), 2)
        is_year = "," not in raw and "." not in raw and 1900 <= val <= 2100
        # "over 700 days", "more than 300": rounded thresholds, not figures from the data
        is_threshold = bool(_THRESHOLD_BEFORE.search(answer[max(0, m.start() - 20):m.start()]))
        if abs(val) < 100 or is_year or is_threshold or val in seen:
            continue
        if raw not in flagged:
            flagged.append(raw)
    return flagged


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""
    known_gap: str = ""


@dataclass
class QuestionResult:
    id: str
    question: str
    answer: str
    passed: bool
    checks: list[CheckResult]
    tools_called: list[str]
    tool_errors: int
    steps: int
    elapsed_ms: int
    unverified_numbers: list[str]
    error: str = ""

    @property
    def scored(self) -> list[CheckResult]:
        return [c for c in self.checks if not c.known_gap]

    @property
    def score(self) -> float:
        s = self.scored
        return sum(c.passed for c in s) / len(s) if s else 1.0


def score_answer(q: GoldenQuestion, res: AgentResponse) -> QuestionResult:
    answer = res.answer or ""
    norm = normalize(answer)
    checks: list[CheckResult] = []

    for chk in q.must_include:
        hit = next((o for o in chk.options if normalize(o) in norm), None)
        checks.append(CheckResult(f"includes {chk.label}", hit is not None, known_gap=chk.known_gap))
    for bad in q.must_not_include:
        found = normalize(bad) in norm
        checks.append(CheckResult(f"excludes {bad}", not found))

    called = [t.name for t in res.tool_calls]
    for tool in q.expect_tools:
        checks.append(CheckResult(f"calls {tool}", tool in called))
    if q.max_steps is not None:
        checks.append(CheckResult(f"steps <= {q.max_steps}", res.steps <= q.max_steps, f"took {res.steps}"))
    if q.require_as_at and not q.expect_clarification:
        checks.append(CheckResult("states data date", bool(AS_AT_PATTERN.search(answer))))
    if q.expect_clarification:
        checks.append(CheckResult("asks the user to choose", "?" in answer))
    if "maximum number of tool-calling steps" in answer:
        checks.append(CheckResult("finished within step limit", False))

    unverified = unverified_numbers(answer, [t.output or t.preview for t in res.tool_calls])
    passed = all(c.passed for c in checks if not c.known_gap)
    return QuestionResult(
        id=q.id,
        question=q.question,
        answer=answer,
        passed=passed,
        checks=checks,
        tools_called=called,
        tool_errors=sum(t.is_error for t in res.tool_calls),
        steps=res.steps,
        elapsed_ms=res.elapsed_ms,
        unverified_numbers=unverified,
    )


# ---------------------------------------------------------------- runner


async def run_eval(
    agent: BIAgent,
    golden: GoldenSet,
    only: list[str] | None = None,
    on_result: Any | None = None,
) -> tuple[list[QuestionResult], dict[str, Any] | None]:
    results: list[QuestionResult] = []
    as_at: dict[str, Any] | None = None
    for q in golden.questions:
        if only and q.id not in only:
            continue
        try:
            res = await agent.ask(q.question)
            as_at = as_at or res.as_at
            qr = score_answer(q, res)
        except Exception as e:  # keep going: one broken question must not stop the run
            qr = QuestionResult(q.id, q.question, "", False, [], [], 0, 0, 0, [], error=f"{type(e).__name__}: {e}")
        results.append(qr)
        if on_result:
            on_result(qr)
    return results, as_at


def summarize(results: list[QuestionResult]) -> dict[str, Any]:
    n = len(results)
    gaps = [c for r in results for c in r.checks if c.known_gap]
    return {
        "questions": n,
        "passed": sum(r.passed for r in results),
        "avg_score": round(sum(r.score for r in results) / n, 3) if n else 0.0,
        "known_gaps_closed": f"{sum(c.passed for c in gaps)}/{len(gaps)}",
        "unverified_numbers": sum(len(r.unverified_numbers) for r in results),
        "tool_errors": sum(r.tool_errors for r in results),
        "avg_steps": round(sum(r.steps for r in results) / n, 1) if n else 0.0,
        "avg_seconds": round(sum(r.elapsed_ms for r in results) / n / 1000, 1) if n else 0.0,
    }


def write_report(
    results: list[QuestionResult],
    out_dir: Path,
    meta: dict[str, Any],
) -> tuple[Path, Path]:
    """Write <stamp>.json (machine-readable) and <stamp>.md (readable) and return both paths."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    summary = summarize(results)

    json_path = out_dir / f"eval_{stamp}.json"
    json_path.write_text(
        json.dumps(
            {"meta": meta, "summary": summary, "results": [asdict(r) for r in results]},
            ensure_ascii=False, indent=2, default=str,
        ),
        encoding="utf-8",
    )

    lines = [f"# Eval run {stamp}", ""]
    for k, v in meta.items():
        lines.append(f"- **{k}:** {v}")
    lines += ["", "## Summary", ""]
    for k, v in summary.items():
        lines.append(f"- **{k}:** {v}")
    for r in results:
        lines += ["", f"## {'PASS' if r.passed else 'FAIL'} · {r.id} · score {r.score:.0%}", "",
                  f"**Question:** {r.question}", ""]
        if r.error:
            lines += [f"**Error:** {r.error}", ""]
        for c in r.checks:
            mark = "x" if c.passed else " "
            gap = f" _(known gap: {c.known_gap})_" if c.known_gap else ""
            detail = f" ({c.detail})" if c.detail else ""
            lines.append(f"- [{mark}] {c.name}{detail}{gap}")
        lines += ["", f"Tools: {', '.join(r.tools_called) or 'none'} · steps {r.steps} · "
                      f"{r.elapsed_ms / 1000:.1f}s · tool errors {r.tool_errors}"]
        if r.unverified_numbers:
            lines.append(f"Numbers not found in any tool result: {', '.join(r.unverified_numbers)}")
        lines += ["", "**Answer:**", "", r.answer or "_(no answer)_"]
    md_path = out_dir / f"eval_{stamp}.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path
