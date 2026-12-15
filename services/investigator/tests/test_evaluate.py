"""The evaluation (C3): labels, scoring, offline replay, the guard measurement, stored reports.

Also the CI regression check: every frozen incident must still get its labelled answer.
A rule change that breaks a real incident fails here, before it reaches the cluster.
"""

import json
from uuid import UUID

import httpx
import httpx2
import pytest

from app import evaluate
from app.eval_synthetic import cases
from app.evaluate import (EVAL_DIR, Label, Snapshot, guard_outcome, load_labels, load_snapshots,
                          render, replay_case, run_offline, run_stored, score, snapshot_from_report)
from app.evidence import EvidenceBundle
from app.graph import investigate, investigate_bundle
from app.config import Settings
from app.llm.guard import GuardResult
from app.report import RcaReport
from tests.conftest import run
from tests.fakes import INCIDENT_ID, NOW, FakeWorld


@pytest.fixture(scope="module")
def results():
    return run(run_offline())


# ------------------------------------------------------------------ scoring
@pytest.mark.parametrize("accepted, conclusion, root, expected", [
    ({"oom"}, "root_cause", "oom", "correct"),
    ({"oom"}, "root_cause", "cpu_saturation", "wrong"),
    ({"oom"}, "inconclusive", None, "inconclusive"),
    ({"chaos_experiment", "oom"}, "root_cause", "oom", "correct"),          # also_accept
    ({"inconclusive"}, "inconclusive", None, "correct"),                   # "don't know" is right
    ({"inconclusive"}, "root_cause", "db_down", "wrong"),                  # inventing a cause
])
def test_score(accepted, conclusion, root, expected):
    assert score(accepted, conclusion, root) == expected


# ------------------------------------------------------------------ labels
def test_labels_file_covers_the_history():
    labels = load_labels()
    assert len(labels) == 17
    assert len({label.id for label in labels}) == 17
    assert [str(label.id)[:8] for label in labels if label.excluded] == ["bd03bb0f", "03394f04"]
    assert all(label.source for label in labels)


@pytest.mark.parametrize("fields, message", [
    ({"cause": "cosmic_rays", "certainty": "certain"}, "unknown cause"),
    ({"cause": "oom", "certainty": "certain", "excluded": "test"}, "exactly one"),
    ({}, "exactly one"),
    ({"cause": "oom"}, "certainty"),
    ({"cause": "oom", "certainty": "certain", "also_accept": ["bogus"]}, "unknown cause"),
])
def test_bad_labels_are_refused(fields, message):
    with pytest.raises(ValueError, match=message):
        Label.model_validate({"id": INCIDENT_ID, "service": "payments", "source": "test", **fields})


def test_a_label_listed_twice_is_refused(tmp_path):
    text = (EVAL_DIR / "labels.yaml").read_text(encoding="utf-8")
    first = text.index("  - id:")
    second = text.index("  - id:", first + 1)
    (tmp_path / "labels.yaml").write_text(text + text[first:second], encoding="utf-8")
    with pytest.raises(ValueError, match="twice"):
        load_labels(tmp_path)


# ------------------------------------------------------------------ replay is faithful
def test_replaying_saved_evidence_gives_the_same_report_as_the_live_run():
    http, kube = FakeWorld().clients()
    live, _ = run(investigate(UUID(INCIDENT_ID), settings=Settings(), http=http, kube=kube, now=NOW))
    bundle = EvidenceBundle(incident_id=live.incident_id, service=live.service, window=live.window,
                            collected_at=live.generated_at, evidence=live.evidence, errors=live.errors)
    replayed, steps = run(investigate_bundle(bundle))

    assert steps[0] == "hypothesize" and "triage" not in steps and "collect" not in steps
    assert replayed.model_dump(exclude={"duration_seconds"}) == live.model_dump(exclude={"duration_seconds"})


def test_a_stored_report_becomes_a_snapshot():
    world = FakeWorld()
    http, kube = world.clients()
    live, _ = run(investigate(UUID(INCIDENT_ID), settings=Settings(), http=http, kube=kube, now=NOW))
    row = {"method": live.method, "conclusion": live.conclusion, "root_cause": live.root_cause.cause,
           "confidence": live.root_cause.confidence, "report": live.model_dump(mode="json")}
    label = Label(id=INCIDENT_ID, service="payments", cause="oom", certainty="certain", source="test")

    snapshot = snapshot_from_report(row, label)

    assert snapshot.name == INCIDENT_ID[:8] and not snapshot.synthetic
    assert snapshot.stored["root_cause"] == "oom"
    assert snapshot.bundle.evidence == live.evidence
    replayed, _ = run(investigate_bundle(snapshot.bundle))
    assert replayed.root_cause.cause == "oom"


def test_rescoring_a_stored_incident_needs_no_cluster_and_leaves_its_evidence_untouched(monkeypatch):
    """A real stored incident, re-scored from its frozen bundle with every outgoing request refused."""
    path = EVAL_DIR / "snapshots" / "239878a2.json"            # the OOM drill of 2026-12-09
    file_before = path.read_bytes()
    snapshot = Snapshot.model_validate_json(file_before)
    bundle_before = snapshot.bundle.model_dump(mode="json")    # a separate copy, to compare after

    # Every collector (Kubernetes API, Prometheus, Loki, Tempo, incident-manager) goes through httpx2.
    def no_network(*args, **kwargs):
        raise AssertionError("re-scoring tried to reach a live data source")
    monkeypatch.setattr(httpx2.AsyncClient, "send", no_network)
    monkeypatch.setattr(httpx2.Client, "send", no_network)

    rca, steps = run(investigate_bundle(snapshot.bundle))

    # 1. Re-scored from the stored evidence alone: same answer as the report stored at the time.
    assert "triage" not in steps and "collect" not in steps
    assert (rca.conclusion, rca.root_cause.cause) == (snapshot.stored["conclusion"], snapshot.stored["root_cause"])
    # 2. The stored evidence is unchanged, in memory and on disk.
    assert snapshot.bundle.model_dump(mode="json") == bundle_before
    assert path.read_bytes() == file_before
    assert rca.model_dump(mode="json")["evidence"] == bundle_before["evidence"]
    # 3. The result is a valid RcaReport as stored (JSON round trip), citing only evidence that exists.
    assert RcaReport.model_validate(rca.model_dump(mode="json")) == rca
    known = {e.id for e in snapshot.bundle.evidence}
    cited = set(rca.root_cause.triggered_by + rca.root_cause.supporting + rca.root_cause.contradicting)
    assert cited and cited <= known


# ------------------------------------------------------------------ the regression check (CI)
def test_every_frozen_real_incident_still_gets_its_label(results):
    assert len(results.replay.cases) == len(load_snapshots(EVAL_DIR / "snapshots")) >= 6
    wrong = [(c.name, c.label, c.answer) for c in results.replay.cases if c.outcome != "correct"]
    assert wrong == []


def test_replay_matches_what_was_stored_at_the_time(results):
    assert results.replay_differs == []


def test_synthetic_cases_get_their_expected_answers(results):
    outcomes = {c.name: c.outcome for c in results.synthetic.cases}
    assert len(outcomes) == len(cases())
    # The one honest miss, by design: OOM can't be confirmed without Kubernetes.
    assert outcomes.pop("oom-kubernetes-unreadable") == "inconclusive"
    assert set(outcomes.values()) == {"correct"}


def test_no_case_names_a_wrong_cause(results):
    assert results.replay.count("wrong") == 0
    assert results.synthetic.count("wrong") == 0


def test_synthetic_files_are_up_to_date():
    """eval/synthetic/ is generated: re-run `python -m app.eval_synthetic` after changing the cases."""
    on_disk = {s.name: s for s in load_snapshots(EVAL_DIR / "synthetic")}
    for case in cases():
        assert on_disk[case.name] == case.snapshot(), f"{case.name}: regenerate eval/synthetic/"


# ------------------------------------------------------------------ the guard measurement
def test_the_guard_catches_every_injected_bad_answer(results):
    assert results.guard_misses == []
    assert results.guard["auto"]["missed"] == 0                      # no good answer rejected
    for script in ("unknown-cause", "uncited-root", "malformed", "invented-evidence"):
        assert results.guard[script]["caught"] == len(results.replay.cases) + len(results.synthetic.cases)


def test_a_broken_guard_would_be_noticed(monkeypatch):
    """If check_answer let everything through, the measurement must show misses."""
    monkeypatch.setattr("app.graph.check_answer",
                        lambda answer, bundle: GuardResult(accepted=True, answer=answer))
    snapshot = load_snapshots(EVAL_DIR / "snapshots")[0]
    res = evaluate.Results()
    run(replay_case(snapshot, {"bad_image"}, "bad_image", res))
    missed = {m.split(" on ")[0] for m in res.guard_misses}
    assert {"invented-evidence", "invented-number", "overconfident", "uncited-root"} <= missed


def test_guard_outcome_is_na_when_the_ai_was_skipped():
    calm = next(c for c in cases() if c.name == "false-alarm-orders").bundle()
    rca, _ = run(investigate_bundle(calm, llm=evaluate.fake_llm("overconfident")))
    assert guard_outcome("overconfident", rca) == "n/a"      # no root cause to inflate


# ------------------------------------------------------------------ stored reports (read-only)
def _incident_manager(rows: dict[str, dict], seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        incident_id = request.url.path.split("/")[2]
        if incident_id in rows:
            return httpx.Response(200, json=rows[incident_id])
        return httpx.Response(404, json={"detail": "not investigated yet"})
    return httpx.MockTransport(handler)


def test_stored_reports_are_scored_and_missing_ones_listed():
    labels = load_labels()
    oom = next(label for label in labels if str(label.id).startswith("239878a2"))
    wrong = next(label for label in labels if str(label.id).startswith("6a471133"))
    rows = {
        str(oom.id): {"method": "rules-v1", "conclusion": "root_cause", "root_cause": "oom",
                      "confidence": 0.9, "report": {"duration_seconds": 0.2, "trigger": "auto"}},
        str(wrong.id): {"method": "rules-v1", "conclusion": "root_cause", "root_cause": "recent_change",
                        "confidence": 0.6, "report": {"duration_seconds": 0.3}},
    }
    seen: list[httpx.Request] = []
    tally = run(run_stored("http://im", labels, transport=_incident_manager(rows, seen)))

    by_name = {c.name: c for c in tally.cases}
    assert by_name["239878a2"].outcome == "correct"
    assert by_name["6a471133"].outcome == "wrong"
    assert by_name["a6f040b8"].outcome is None and by_name["a6f040b8"].answer == "no report"
    assert len(tally.scored) == 2
    assert "bd03bb0f" not in by_name                              # excluded: not even asked
    assert {r.method for r in seen} == {"GET"}                     # read-only


def test_export_writes_snapshots_with_get_only(tmp_path):
    labels_text = (EVAL_DIR / "labels.yaml").read_text(encoding="utf-8")
    (tmp_path / "labels.yaml").write_text(labels_text, encoding="utf-8")
    stored = json.loads((EVAL_DIR / "snapshots" / "239878a2.json").read_text(encoding="utf-8"))
    bundle = stored["bundle"]
    report = {"incident_id": bundle["incident_id"], "service": bundle["service"],
              "window": bundle["window"], "generated_at": bundle["collected_at"],
              "evidence": bundle["evidence"], "errors": bundle["errors"], "duration_seconds": 0.2}
    label = next(lab for lab in load_labels() if str(lab.id).startswith("239878a2"))
    rows = {str(label.id): {"method": "rules-v1", "conclusion": "root_cause", "root_cause": "oom",
                            "confidence": 0.9, "report": report}}
    seen: list[httpx.Request] = []

    written = run(evaluate.export_snapshots("http://im", tmp_path, transport=_incident_manager(rows, seen)))

    assert [p.name for p in written] == ["239878a2.json"]
    assert {r.method for r in seen} == {"GET"}
    snapshot = load_snapshots(tmp_path / "snapshots")[0]
    assert snapshot.bundle.model_dump() == EvidenceBundle.model_validate(bundle).model_dump()


# ------------------------------------------------------------------ the report
def test_render_has_every_section_and_the_limits(results):
    text = render(results)
    for heading in ("## Summary", "## 1. Real incidents", "## 2. Real incidents", "## 3. Synthetic",
                    "## 4. The AI guard", "## 5. Time and cost", "## Limits"):
        assert heading in text
    assert "Not run (needs `--url`" in text
    assert "not enabled" in text                     # the cost line is an estimate, no paid call


def test_command_line_writes_the_results_file(tmp_path, capsys):
    out = tmp_path / "results.md"
    assert evaluate.main(["run", "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("# Investigator evaluation results")
    assert "## Summary" in capsys.readouterr().out
