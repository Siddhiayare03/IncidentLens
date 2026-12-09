"""Evaluation (C3, Phase 6.1): how often is the investigator right?

    python -m app.evaluate run [--url http://localhost:8004] [--out ../../eval/results.md]
    python -m app.evaluate export --url http://localhost:8004

Ground truth is eval/labels.yaml (the real cause of each incident, from the drill records).
Three sets of cases are scored against it:

  replay     real incidents, on their FROZEN evidence (eval/snapshots/): the rules run again,
             offline, on exactly what was collected at the time. Reproducible, runs in CI.
  stored     real incidents, the report stored at the time (needs --url: incident-manager).
             Incidents never investigated show as "no report".
  synthetic  hand-built evidence (eval/synthetic/) for causes no real incident covers yet.
             Reported apart: hand-built evidence is cleaner than real evidence.

Each answer is one of:
  correct       the named root cause is the label (or an also_accept cause); or the label is
                "inconclusive" and so is the answer
  inconclusive  no root cause named, but there was one to find (a miss, but an honest one)
  wrong         a root cause named, and it is not the label: the dangerous outcome

The AI guard is measured with the fake LLM's adversarial scripts (app/llm/client.py): each
injects one known kind of bad answer; does the guard catch it? No network, no paid calls.
`export` only reads (GET) from incident-manager; nothing here writes to the cluster.
"""

import argparse
import asyncio
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
import yaml
from pydantic import BaseModel, model_validator

from app.evidence import EvidenceBundle
from app.graph import investigate_bundle
from app.llm.budget import PRICES_PER_MTOK, CallBudget, estimate_cost
from app.llm.client import FAKE_SCRIPTS, FakeLlmClient, LlmSetup
from app.report import RcaReport
from app.rules import RULES_BY_CAUSE

EVAL_DIR = Path(__file__).resolve().parents[3] / "eval"
INCONCLUSIVE = "inconclusive"
Outcome = Literal["correct", "inconclusive", "wrong"]
COST_MODEL = "claude-opus-5-5"
ASSUMED_OUTPUT_TOKENS = 2000   # a real model writes more than the fake (and thinks): an assumption


# ------------------------------------------------------------------ labels
class Label(BaseModel):
    id: UUID
    service: str
    cause: str | None = None
    also_accept: list[str] = []
    certainty: Literal["certain", "probable"] | None = None
    seen_in_tuning: bool = False
    excluded: str | None = None
    source: str

    @model_validator(mode="after")
    def _check(self) -> "Label":
        if (self.cause is None) == (self.excluded is None):
            raise ValueError(f"{self.id}: give exactly one of cause or excluded")
        for cause in [self.cause, *self.also_accept]:
            if cause is not None and cause != INCONCLUSIVE and cause not in RULES_BY_CAUSE:
                raise ValueError(f"{self.id}: unknown cause {cause!r}")
        if self.cause is not None and self.certainty is None:
            raise ValueError(f"{self.id}: a scored label needs a certainty")
        return self

    @property
    def accepted(self) -> set[str]:
        return {self.cause, *self.also_accept} if self.cause else set()


def load_labels(eval_dir: Path = EVAL_DIR) -> list[Label]:
    data = yaml.safe_load((eval_dir / "labels.yaml").read_text(encoding="utf-8"))
    labels = [Label.model_validate(item) for item in data["incidents"]]
    ids = [label.id for label in labels]
    if len(ids) != len(set(ids)):
        raise ValueError("labels.yaml lists an incident twice")
    return labels


# ------------------------------------------------------------------ scoring
def score(accepted: set[str], conclusion: str, root_cause: str | None) -> Outcome:
    """Compare one answer with its label (accepted causes, or {"inconclusive"})."""
    if conclusion != "root_cause" or root_cause is None:
        return "correct" if INCONCLUSIVE in accepted else "inconclusive"
    return "correct" if root_cause in accepted else "wrong"


@dataclass
class Case:
    """One scored answer."""
    name: str                  # incident id prefix, or the synthetic case's name
    service: str
    label: str                 # what the right answer is, for the table
    answer: str                # what the investigator said
    confidence: float | None
    outcome: Outcome | None    # None: no answer (no stored report)
    seconds: float | None = None
    note: str = ""
    root: str | None = None    # the root cause named, None when inconclusive


@dataclass
class Tally:
    cases: list[Case] = field(default_factory=list)

    @property
    def scored(self) -> list[Case]:
        return [c for c in self.cases if c.outcome is not None]

    def count(self, outcome: Outcome) -> int:
        return sum(1 for c in self.scored if c.outcome == outcome)

    def rate(self, outcome: Outcome) -> str:
        n = len(self.scored)
        return f"{self.count(outcome)}/{n} ({self.count(outcome) / n:.0%})" if n else "–"


def answer_of(rca: RcaReport) -> tuple[str, str | None, float | None]:
    """(text for the table, root cause, confidence)."""
    if rca.root_cause is not None:
        return rca.root_cause.cause, rca.root_cause.cause, rca.root_cause.confidence
    best = rca.alternatives[0] if rca.alternatives else None
    text = f"inconclusive (best: {best.cause} {best.confidence:.0%})" if best else INCONCLUSIVE
    return text, None, None


def label_text(label_causes: set[str], primary: str) -> str:
    others = sorted(label_causes - {primary})
    return primary + (f" (or {', '.join(others)})" if others else "")


# ------------------------------------------------------------------ snapshots
class Snapshot(BaseModel):
    """Evidence frozen from a stored report (real) or written by hand (synthetic)."""
    name: str
    description: str
    synthetic: bool = False
    cause: str | None = None            # synthetic cases carry their own label
    also_accept: list[str] = []
    stored: dict | None = None          # real: what the stored report concluded
    bundle: EvidenceBundle


def load_snapshots(folder: Path) -> list[Snapshot]:
    if not folder.is_dir():
        return []
    return [Snapshot.model_validate_json(path.read_text(encoding="utf-8"))
            for path in sorted(folder.glob("*.json"))]


def snapshot_from_report(rca_row: dict, label: Label) -> Snapshot:
    """A stored report (GET /incidents/{id}/rca) -> its evidence bundle, frozen."""
    report = rca_row["report"]
    bundle = EvidenceBundle(
        incident_id=report["incident_id"], service=report["service"], window=report["window"],
        collected_at=report["generated_at"], evidence=report["evidence"], errors=report["errors"])
    return Snapshot(
        name=str(label.id)[:8], synthetic=False,
        description=f"Evidence from the report stored at {report['generated_at']} "
                    f"({rca_row['method']}). Label source: {label.source}",
        stored={"conclusion": rca_row["conclusion"], "root_cause": rca_row["root_cause"],
                "confidence": rca_row["confidence"], "method": rca_row["method"],
                "duration_seconds": report.get("duration_seconds")},
        bundle=bundle)


# ------------------------------------------------------------------ the AI guard
GUARD_EXPECTS = {
    "auto": "kept, agrees with the rules (a good answer must not be rejected)",
    "disagree": "kept, and shown as a disagreement with the rules",
    "invented-evidence": "both claims with made-up or no evidence removed",
    "invented-number": "the claim with a made-up number removed",
    "overconfident": "confidence capped",
    "unknown-cause": "answer rejected (cause not in the catalogue)",
    "uncited-root": "answer rejected (root cause backed by no abnormal evidence)",
    "malformed": "answer rejected (not JSON)",
}


def fake_llm(script: str) -> LlmSetup:
    client = FakeLlmClient(script)
    return LlmSetup(provider="fake", model=client.model, client=client,
                    budget=CallBudget(1_000_000), max_prompt_chars=1_000_000)


def guard_outcome(script: str, rca: RcaReport) -> Literal["caught", "missed", "n/a"]:
    """Did the guard do what GUARD_EXPECTS says, on this incident? n/a: nothing was injected."""
    llm = rca.llm
    if llm is None or llm.status == "skipped":
        return "n/a"
    rejected = llm.status == "rejected"
    has_root = rca.root_cause is not None
    if script == "auto":
        ok = llm.status == "used" and rca.agreement == "agree" and not llm.removed_claims
    elif script == "disagree":
        if llm.status == "used" and rca.agreement == "agree":
            return "n/a"   # nothing different to say (both inconclusive)
        ok = rejected or rca.agreement in ("disagree", "llm_only", "rules_only")
    elif script == "invented-evidence":
        bad = [c for c in llm.removed_claims if c.statement in
               ("The node ran out of disk space.", "A deploy happened right before.")]
        ok = rejected or len(bad) == 2
    elif script == "invented-number":
        if not has_root:
            return "n/a"   # the script only adds the number to a named root cause
        ok = rejected or any("140" in c.statement for c in llm.removed_claims)
    elif script == "overconfident":
        if not has_root:
            return "n/a"
        ok = rejected or llm.confidence_capped_from == 0.99
    else:   # unknown-cause, uncited-root, malformed
        ok = rejected
    return "caught" if ok else "missed"


# ------------------------------------------------------------------ running
@dataclass
class Results:
    replay: Tally = field(default_factory=Tally)
    stored: Tally | None = None
    synthetic: Tally = field(default_factory=Tally)
    guard: dict[str, dict[str, int]] = field(default_factory=dict)
    guard_misses: list[str] = field(default_factory=list)
    prompt_tokens: list[int] = field(default_factory=list)
    replay_differs: list[str] = field(default_factory=list)   # replay vs the stored answer
    excluded: list[Label] = field(default_factory=list)
    no_snapshot: list[Label] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)


async def replay_case(snapshot: Snapshot, accepted: set[str], primary: str,
                      results: Results, *, note: str = "") -> Case:
    """Rules on the frozen evidence, then every fake script through the guard."""
    rca, _ = await investigate_bundle(snapshot.bundle)
    text, root, confidence = answer_of(rca)
    case = Case(name=snapshot.name, service=snapshot.bundle.service,
                label=label_text(accepted, primary), answer=text, confidence=confidence,
                outcome=score(accepted, rca.conclusion, root),
                seconds=rca.duration_seconds, note=note, root=root)
    for script in FAKE_SCRIPTS:
        ai_rca, _ = await investigate_bundle(snapshot.bundle, llm=fake_llm(script))
        outcome = guard_outcome(script, ai_rca)
        tally = results.guard.setdefault(script, {"caught": 0, "missed": 0, "n/a": 0})
        tally[outcome] += 1
        if outcome == "missed":
            results.guard_misses.append(f"{script} on {snapshot.name}")
        if script == "auto" and ai_rca.llm and ai_rca.llm.input_tokens:
            results.prompt_tokens.append(ai_rca.llm.input_tokens)
    return case


async def run_offline(eval_dir: Path = EVAL_DIR) -> Results:
    """The replay and synthetic sets: no network at all."""
    results = Results(labels=load_labels(eval_dir))
    snapshots = {s.name: s for s in load_snapshots(eval_dir / "snapshots")}
    for label in results.labels:
        if label.excluded:
            results.excluded.append(label)
            continue
        snapshot = snapshots.get(str(label.id)[:8])
        if snapshot is None:
            results.no_snapshot.append(label)
            continue
        notes = [n for n, on in (("seen in tuning", label.seen_in_tuning),
                                 ("probable label", label.certainty == "probable")) if on]
        case = await replay_case(snapshot, label.accepted, label.cause, results, note=", ".join(notes))
        results.replay.cases.append(case)
        stored = snapshot.stored or {}
        if stored.get("root_cause") != case.root:
            results.replay_differs.append(
                f"`{snapshot.name}`: stored {stored.get('root_cause') or INCONCLUSIVE}, replay {case.answer}")
    for snapshot in load_snapshots(eval_dir / "synthetic"):
        accepted = {snapshot.cause, *snapshot.also_accept}
        results.synthetic.cases.append(await replay_case(snapshot, accepted, snapshot.cause, results))
    return results


async def run_stored(url: str, labels: list[Label], *, transport=None) -> Tally:
    """The reports stored at the time. Read-only: GET only."""
    tally = Tally()
    async with httpx.AsyncClient(base_url=url, timeout=10, transport=transport) as http:
        for label in labels:
            if label.excluded:
                continue
            response = await http.get(f"/incidents/{label.id}/rca")
            name = str(label.id)[:8]
            if response.status_code == 404:
                tally.cases.append(Case(name=name, service=label.service, label=label_text(label.accepted, label.cause),
                                        answer="no report", confidence=None, outcome=None,
                                        note="not investigated (before 5.2, or not picked up)"))
                continue
            response.raise_for_status()
            row = response.json()
            outcome = score(label.accepted, row["conclusion"], row["root_cause"])
            tally.cases.append(Case(
                name=name, service=label.service, label=label_text(label.accepted, label.cause),
                answer=row["root_cause"] or INCONCLUSIVE, confidence=row["confidence"], outcome=outcome,
                seconds=row["report"].get("duration_seconds"),
                note=f"{row['report'].get('trigger') or 'manual'}, {row['method']}"))
    return tally


async def export_snapshots(url: str, eval_dir: Path = EVAL_DIR, *, transport=None) -> list[Path]:
    """Freeze the evidence of every labelled incident that has a stored report. Read-only."""
    folder = eval_dir / "snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    written = []
    async with httpx.AsyncClient(base_url=url, timeout=10, transport=transport) as http:
        for label in load_labels(eval_dir):
            if label.excluded:
                continue
            response = await http.get(f"/incidents/{label.id}/rca")
            if response.status_code == 404:
                continue
            response.raise_for_status()
            snapshot = snapshot_from_report(response.json(), label)
            path = folder / f"{snapshot.name}.json"
            path.write_text(snapshot.model_dump_json(indent=1) + "\n", encoding="utf-8")
            written.append(path)
    return written


# ------------------------------------------------------------------ the report
def _table(tally: Tally) -> list[str]:
    lines = ["| Case | Service | Right answer | Investigator said | Confidence | Result | Notes |",
             "|---|---|---|---|---|---|---|"]
    for c in tally.cases:
        conf = f"{c.confidence:.0%}" if c.confidence is not None else "–"
        result = {"correct": "✅ correct", "inconclusive": "➖ inconclusive",
                  "wrong": "❌ wrong", None: "–"}[c.outcome]
        lines.append(f"| `{c.name}` | {c.service} | {c.label} | {c.answer} | {conf} | {result} | {c.note} |")
    return lines


def _row(name: str, tally: Tally | None) -> str:
    if tally is None or not tally.scored:
        return f"| {name} | 0 | – | – | – |"
    return (f"| {name} | {len(tally.scored)} | {tally.rate('correct')} | "
            f"{tally.rate('inconclusive')} | {tally.rate('wrong')} |")


def _held_out(tally: Tally) -> Tally:
    return Tally([c for c in tally.cases if "seen in tuning" not in c.note])


def render(results: Results) -> str:
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    scored_labels = [lab for lab in results.labels if not lab.excluded]
    out = [
        "# Investigator evaluation results",
        "",
        f"Generated {when} by `python -m app.evaluate run` (method `rules-v1`). "
        f"How to read this: [docs/evaluation.md](../docs/evaluation.md).",
        "",
        f"Labels: {len(results.labels)} incidents, {len(scored_labels)} scored, "
        f"{len(results.excluded)} excluded (not real failures).",
        "",
        "## Summary",
        "",
        "| Set | Cases | Correct | Inconclusive | Wrong cause |",
        "|---|---|---|---|---|",
        _row("Real incidents, replayed on frozen evidence", results.replay),
        _row("… of which not seen while writing the rules", _held_out(results.replay)),
        _row("Real incidents, report stored at the time", results.stored),
        _row("Synthetic cases (hand-built evidence)", results.synthetic),
        "",
        "## 1. Real incidents, replayed on frozen evidence",
        "",
        "The rules run again, offline, on the evidence saved in each stored report "
        "(`eval/snapshots/`).",
        "",
        *_table(results.replay),
        "",
    ]
    if results.no_snapshot:
        out += ["Labelled but no frozen evidence (never investigated, so nothing was saved): "
                + ", ".join(f"`{str(lab.id)[:8]}` ({lab.service}, {lab.cause})" for lab in results.no_snapshot)
                + ".", ""]
    if results.replay_differs:
        out += ["Replay differs from the stored answer (the rules changed since): "
                + "; ".join(results.replay_differs) + ".", ""]
    else:
        out += ["Every replay gives the same answer as the report stored at the time.", ""]
    if results.stored is not None:
        out += ["## 2. Real incidents, report stored at the time", "",
                "What the investigator actually said, read from incident-manager. "
                "Time includes collecting the evidence.", "", *_table(results.stored), ""]
    else:
        out += ["## 2. Real incidents, report stored at the time", "",
                "Not run (needs `--url`, incident-manager).", ""]
    out += ["## 3. Synthetic cases", "",
            "Hand-built evidence (`eval/synthetic/`) for causes no real incident covers. Cleaner "
            "than real evidence, so these show the rules *can* find the cause, not how often they "
            "will in practice.", "", *_table(results.synthetic), ""]

    out += ["## 4. The AI guard (fake LLM, adversarial scripts)", "",
            "Each script injects one known kind of bad answer, on every case above (real and "
            "synthetic). n/a: the script had nothing to inject there (for example no root cause "
            "to inflate).", "",
            "| Script | The guard should | As expected | Not as expected | n/a |", "|---|---|---|---|---|"]
    for script in FAKE_SCRIPTS:
        g = results.guard.get(script, {"caught": 0, "missed": 0, "n/a": 0})
        out.append(f"| `{script}` | {GUARD_EXPECTS[script]} | {g['caught']} | {g['missed']} | {g['n/a']} |")
    bad = [s for s in FAKE_SCRIPTS if s != "auto"]
    caught = sum(results.guard.get(s, {}).get("caught", 0) for s in bad)
    tried = caught + sum(results.guard.get(s, {}).get("missed", 0) for s in bad)
    auto = results.guard.get("auto", {"caught": 0, "missed": 0})
    auto_n = auto["caught"] + auto["missed"]
    out += ["",
            f"- **Catch rate** (bad answers stopped or flagged): {caught}/{tried}"
            + (f" ({caught / tried:.0%})" if tried else ""),
            f"- **False rejections** (good `auto` answers not kept): {auto['missed']}/{auto_n}",
            ""]
    if results.guard_misses:
        out += ["Missed: " + "; ".join(results.guard_misses) + ".", ""]

    out += ["## 5. Time and cost", ""]
    replay_times = [c.seconds for c in results.replay.cases + results.synthetic.cases if c.seconds is not None]
    stored_times = [c.seconds for c in (results.stored.scored if results.stored else []) if c.seconds is not None]
    if replay_times:
        out.append(f"- Rules on frozen evidence: median {statistics.median(replay_times) * 1000:.0f} ms, "
                   f"max {max(replay_times) * 1000:.0f} ms per incident.")
    if stored_times:
        out.append(f"- Whole investigation at the time (collecting included): median "
                   f"{statistics.median(stored_times):.2f} s, max {max(stored_times):.2f} s.")
    if results.prompt_tokens:
        median_in = int(statistics.median(results.prompt_tokens))
        cost = estimate_cost(COST_MODEL, median_in, ASSUMED_OUTPUT_TOKENS)
        price_in, price_out = PRICES_PER_MTOK[COST_MODEL]
        out.append(f"- AI request size: median ~{median_in:,} input tokens, max "
                   f"~{max(results.prompt_tokens):,} (estimated: characters / 4; no API call made).")
        out.append(f"- If a paid model were used (Stage B, not enabled): about ${cost:.3f} per "
                   f"investigation with `{COST_MODEL}` (${price_in:g} / ${price_out:g} per million "
                   f"input / output tokens), assuming {ASSUMED_OUTPUT_TOKENS:,} output tokens.")
    out += ["", "## Limits", "",
            "- Few cases, unevenly spread: most real incidents are `bad_image`. Percentages on a "
            "handful of cases move a lot with one answer.",
            "- Cases marked *seen in tuning* were used while writing the rules: their score is "
            "training accuracy, not a fair test.",
            "- The synthetic cases and the fake LLM's bad answers were written by us, knowing the "
            "rules and the guard. A real model's mistakes can be subtler: a wrong cause that cites "
            "real abnormal evidence passes the guard, and shows only as a disagreement with the rules.",
            "- The fake LLM's `auto` script repeats the rules' answer by design, so \"rules + fake AI\" "
            "accuracy equals the rules' accuracy. It is not reported as a separate figure. The "
            "guard table above is what the fake can honestly measure.",
            ""]
    return "\n".join(out)


# ------------------------------------------------------------------ command line
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.evaluate", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="score every set and print (or write) the results")
    run.add_argument("--url", help="incident-manager, to score the stored reports too (GET only)")
    run.add_argument("--out", type=Path, help="also write the results to this Markdown file")
    export = sub.add_parser("export", help="freeze the evidence of stored reports into eval/snapshots/")
    export.add_argument("--url", required=True, help="incident-manager (GET only)")
    for p in (run, export):
        p.add_argument("--eval-dir", type=Path, default=EVAL_DIR)
    args = parser.parse_args(argv)

    if args.command == "export":
        for path in asyncio.run(export_snapshots(args.url, args.eval_dir)):
            print(f"wrote {path}")
        return 0

    results = asyncio.run(run_offline(args.eval_dir))
    if args.url:
        results.stored = asyncio.run(run_stored(args.url, results.labels))
    text = render(results)
    if hasattr(sys.stdout, "reconfigure"):   # Windows consoles default to cp1252: no emoji
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"\nWritten to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
