from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from llm_council_for_trae.cli import build_parser, main
from llm_council_for_trae.html_export import export_html
from llm_council_for_trae.stats import (
    DISCLAIMER,
    SAMPLE_THRESHOLD,
    aggregate,
    build_stats_report,
    collect_run_facts,
    fingerprint_tree,
    render_html_report,
    render_markdown,
    report_to_json,
    write_stats_reports,
)
from llm_council_for_trae.store import ArtifactStore
from llm_council_for_trae.utils import write_json, write_text


def ranking(labels: list[str]) -> str:
    return "FINAL RANKING:\n" + "\n".join(f"{index}. {label}" for index, label in enumerate(labels, start=1))


def stage2_review(model: str, labels: list[str], *, status: str = "ok", parse_status: str = "ok") -> dict:
    parsed = labels if parse_status == "ok" else []
    return {
        "reviewer_label": model,
        "model": model,
        "ranking": ranking(labels) if labels else "",
        "parsed_ranking": parsed,
        "parse_status": parse_status,
        "status": status,
        "attempt_role": "primary",
    }


def base_manifest(
    run_id: str,
    *,
    status: str = "ok",
    members: list[str] | None = None,
    chairman: str = "Chair",
    backend: str = "acp",
    genre: str | None = None,
    label_to_model: dict[str, str] | None = None,
    stage1: list[dict] | None = None,
    stage2: list[dict] | None = None,
    aggregate_rankings: list[dict] | None = None,
    chairman_meta: dict | None = None,
) -> dict:
    members = members or ["M1", "M2", "M3"]
    label_to_model = label_to_model or {
        "Response A": members[0],
        "Response B": members[1],
        "Response C": members[2],
    }
    stage1 = stage1 or [
        {"label": label, "model": model, "status": "ok", "attempt_role": "primary"}
        for label, model in label_to_model.items()
    ]
    if stage2 is None:
        labels = list(label_to_model)
        stage2 = [
            stage2_review(model, labels)
            for model in label_to_model.values()
        ]
    metadata = {
        "label_to_model": label_to_model,
        "aggregate_rankings": aggregate_rankings or [{"model": "WRONG", "average_rank": 1.0, "positions": [1]}],
        "chairman": chairman_meta or {"used": chairman, "fallback_from": None, "fallback_used": False},
    }
    if genre is not None:
        metadata["presentation"] = {"genre": genre}
    return {
        "schema_version": 1,
        "run_id": run_id,
        "status": status,
        "config": {
            "members": members,
            "chairman": chairman,
            "runtime_backend": backend,
        },
        "metadata": metadata,
        "stages": {
            "stage1": stage1,
            "stage2": stage2,
            "stage3": {"model": chairman, "status": "ok"},
        },
    }


def write_run(store_base: Path, run_id: str, manifest: dict) -> Path:
    run_dir = store_base / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    write_json(run_dir / "manifest.json", manifest)
    return run_dir


def self_bias_manifest(run_id: str, *, n_subjects: int = 3, genre: str | None = None, backend: str = "acp") -> dict:
    members = [f"M{i}" for i in range(1, n_subjects + 1)]
    labels = [f"Response {chr(65 + i)}" for i in range(n_subjects)]
    label_to_model = dict(zip(labels, members))
    # Each reviewer ranks itself first, then the others in index order.
    # After self-exclusion, nobody has a first-place vote from others.
    stage2 = []
    for model, own_label in zip(members, labels):
        ordered = [own_label] + [label for label in labels if label != own_label]
        stage2.append(stage2_review(model, ordered))
    return base_manifest(
        run_id,
        members=members,
        label_to_model=label_to_model,
        stage2=stage2,
        genre=genre,
        backend=backend,
        aggregate_rankings=[{"model": members[0], "average_rank": 1.0, "positions": [1] * n_subjects}],
    )


class StatsUnitTests(unittest.TestCase):
    def test_normalized_position_formula(self):
        # 3 subjects: pos 1 -> 0.0, pos 2 -> 0.5, pos 3 -> 1.0
        manifest = base_manifest(
            "run-norm",
            stage2=[
                stage2_review("M1", ["Response B", "Response C", "Response A"]),
            ],
        )
        facts, reason = collect_run_facts(manifest)
        self.assertIsNone(reason)
        usable = {pos.subject_model: pos for pos in facts.peer_positions if not pos.is_self}
        self.assertEqual(usable["M2"].position, 1)
        self.assertEqual(usable["M2"].normalized, 0.0)
        self.assertEqual(usable["M3"].position, 2)
        self.assertEqual(usable["M3"].normalized, 0.5)
        self_pos = next(pos for pos in facts.peer_positions if pos.is_self)
        self.assertEqual(self_pos.subject_model, "M1")
        self.assertEqual(self_pos.position, 3)
        self.assertEqual(self_pos.normalized, 1.0)

    def test_self_reviews_are_excluded_and_counted(self):
        facts, reason = collect_run_facts(self_bias_manifest("run-self"))
        self.assertIsNone(reason)
        self.assertEqual(sum(1 for pos in facts.peer_positions if pos.is_self), 3)
        report = aggregate([facts])
        self.assertEqual(report.self_excluded_positions, 3)
        by_model = {row.model: row for row in report.peer_preference}
        # After dropping self-first ranks, remaining positions are 2 and 3.
        self.assertEqual(by_model["M1"].n, 2)
        self.assertEqual(by_model["M1"].self_excluded, 1)
        self.assertEqual(by_model["M1"].mean_position, 2.0)
        self.assertEqual(by_model["M1"].top1_rate, 0.0)

    def test_does_not_use_aggregate_rankings(self):
        facts, _ = collect_run_facts(self_bias_manifest("run-ignore-agg"))
        report = aggregate([facts])
        by_model = {row.model: row for row in report.peer_preference}
        self.assertNotEqual(by_model["M1"].mean_position, 1.0)

    def test_three_vs_four_subject_normalization_is_comparable(self):
        three = collect_run_facts(
            base_manifest(
                "run-3",
                stage2=[stage2_review("M2", ["Response A", "Response B", "Response C"])],
            )
        )[0]
        four_map = {
            "Response A": "M1",
            "Response B": "M2",
            "Response C": "M3",
            "Response D": "M4",
        }
        four = collect_run_facts(
            base_manifest(
                "run-4",
                members=["M1", "M2", "M3", "M4"],
                label_to_model=four_map,
                stage1=[{"label": label, "model": model, "status": "ok", "attempt_role": "primary"} for label, model in four_map.items()],
                stage2=[stage2_review("M2", ["Response A", "Response B", "Response C", "Response D"])],
            )
        )[0]
        pos3 = next(pos for pos in three.peer_positions if pos.subject_model == "M1")
        pos4 = next(pos for pos in four.peer_positions if pos.subject_model == "M1")
        self.assertEqual(pos3.position, 1)
        self.assertEqual(pos4.position, 1)
        self.assertEqual(pos3.normalized, 0.0)
        self.assertEqual(pos4.normalized, 0.0)

    def test_exclude_failed_missing_map_and_bad_stage2(self):
        failed, reason = collect_run_facts(base_manifest("run-failed", status="failed"))
        self.assertIsNone(failed)
        self.assertTrue(reason.startswith("status_not_terminal"))

        degraded, reason = collect_run_facts(base_manifest("run-degraded", status="degraded_ok"))
        self.assertIsNone(reason)
        self.assertEqual(degraded.status, "degraded_ok")

        missing_map = base_manifest("run-map")
        missing_map["metadata"]["label_to_model"] = {}
        self.assertEqual(collect_run_facts(missing_map)[1], "missing_or_invalid_label_to_model")

        bad_stage2 = base_manifest("run-s2")
        bad_stage2["stages"]["stage2"] = "not-a-list"
        self.assertEqual(collect_run_facts(bad_stage2)[1], "missing_or_unparseable_stage2")

    def test_sample_threshold_marks_insufficient(self):
        facts, _ = collect_run_facts(self_bias_manifest("run-n"))
        report = aggregate([facts])
        self.assertTrue(all(row.n < SAMPLE_THRESHOLD for row in report.peer_preference))
        self.assertTrue(all(row.sample_insufficient for row in report.peer_preference))
        self.assertTrue(all(row.sample_insufficient for row in report.reliability))
        markdown = render_markdown(report)
        reliability_md = markdown.split("## 可靠性", 1)[1].split("## 切片", 1)[0]
        self.assertIn("| 模型 | 样本 |", reliability_md)
        self.assertIn("样本不足", reliability_md)
        html = render_html_report(report)
        reliability_html = html.split("<h2>可靠性</h2>", 1)[1].split("<h2>切片：genre</h2>", 1)[0]
        self.assertIn("insufficient", reliability_html)
        self.assertIn("样本不足", reliability_html)
        self.assertIn("样本不足", markdown)
        self.assertNotIn("最强", markdown)
        self.assertNotIn("第一名", markdown)
        self.assertNotIn("综合分", markdown)
        self.assertNotIn("总分", markdown)

    def test_reliability_timeout_backfill_and_chairman_fallback(self):
        manifest = base_manifest(
            "run-rel",
            chairman="ChairA",
            chairman_meta={"used": "ChairB", "fallback_from": "ChairA", "fallback_used": True},
            stage1=[
                {"label": "Response A", "model": "M1", "status": "ok", "attempt_role": "primary"},
                {"label": "Response B", "model": "M2", "status": "timeout", "error": "timeout", "attempt_role": "primary"},
                {"label": "Response C", "model": "M3", "status": "ok", "attempt_role": "backfill"},
            ],
            stage2=[
                stage2_review("M1", ["Response A", "Response B", "Response C"]),
                {
                    "model": "M2",
                    "ranking": "",
                    "parsed_ranking": [],
                    "parse_status": "incomplete",
                    "status": "failed",
                    "error": "timeout",
                    "attempt_role": "primary",
                },
            ],
        )
        facts, reason = collect_run_facts(manifest)
        self.assertIsNone(reason)
        report = aggregate([facts])
        by_model = {row.model: row for row in report.reliability}
        self.assertEqual(by_model["M2"].stage1_timeouts, 1)
        self.assertEqual(by_model["M2"].replaced_by_backfill, 1)
        self.assertEqual(by_model["M3"].served_as_backfill, 1)
        self.assertEqual(by_model["M2"].stage2_parse_failures, 1)
        self.assertEqual(by_model["ChairA"].chairman_runs, 1)
        self.assertEqual(by_model["ChairA"].chairman_fallback_triggers, 1)
        self.assertEqual(by_model["ChairA"].chairman_fallback_rate, 1.0)

    def test_backend_passthrough_no_inference(self):
        facts, _ = collect_run_facts(base_manifest("run-direct", backend="direct"))
        self.assertEqual(facts.runtime_backend, "direct")
        facts, _ = collect_run_facts(base_manifest("run-missing-backend", backend=""))
        # empty string is treated as unspecified; rewrite via raw config
        manifest = base_manifest("run-no-backend")
        del manifest["config"]["runtime_backend"]
        facts, _ = collect_run_facts(manifest)
        self.assertEqual(facts.runtime_backend, "unspecified")

    def test_default_sort_is_sample_size_not_position(self):
        small = self_bias_manifest("run-small", n_subjects=3)
        large_members = ["M1", "M2", "M3", "M4", "M5"]
        labels = [f"Response {chr(65 + i)}" for i in range(5)]
        large_map = dict(zip(labels, large_members))
        large_stage2 = []
        for model, own in zip(large_members, labels):
            ordered = [own] + [label for label in labels if label != own]
            large_stage2.append(stage2_review(model, ordered))
        large = base_manifest(
            "run-large",
            members=large_members,
            label_to_model=large_map,
            stage1=[{"label": label, "model": model, "status": "ok", "attempt_role": "primary"} for label, model in large_map.items()],
            stage2=large_stage2,
        )
        report = aggregate([collect_run_facts(small)[0], collect_run_facts(large)[0]], sort_by="n")
        self.assertGreaterEqual(report.peer_preference[0].n, report.peer_preference[-1].n)
        sorted_by_position = aggregate([collect_run_facts(small)[0], collect_run_facts(large)[0]], sort_by="mean_position")
        self.assertEqual(sorted_by_position.sort_by, "mean_position")

    def test_json_payload_has_no_composite_score(self):
        report = aggregate([collect_run_facts(self_bias_manifest("run-json"))[0]])
        payload = report_to_json(report)
        blob = json.dumps(payload, ensure_ascii=False)
        self.assertIn("disclaimer", payload)
        self.assertEqual(payload["disclaimer"], DISCLAIMER)
        for token in ("overall_score", "composite_score", "总分", "综合分"):
            self.assertNotIn(token, blob)


class StatsStoreAndCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = self.root / "runs"
        self.output = self.root / "out"
        self.store.mkdir()
        self.output.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def seed_fixture_runs(self) -> None:
        write_run(self.store, "run-ok-a", self_bias_manifest("run-ok-a", genre="decision_matrix", backend="acp"))
        write_run(self.store, "run-ok-b", self_bias_manifest("run-ok-b", n_subjects=4, genre="unclassified", backend="direct"))
        write_run(self.store, "run-failed", base_manifest("run-failed", status="failed"))
        write_run(self.store, "run-corrupt", {"this is": "not used"})
        (self.store / "run-corrupt" / "manifest.json").write_text("{not json", encoding="utf-8")
        (self.store / "run-empty").mkdir()
        write_run(
            self.store,
            "run-ok-b-extra",
            self_bias_manifest("run-ok-b-extra"),
        )
        extra = self.store / "run-ok-a" / "stage2" / "should-not-be-read.md"
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text("secret-stage-file\n", encoding="utf-8")

    def test_scan_excludes_bad_runs_without_failing(self):
        self.seed_fixture_runs()
        report = build_stats_report(self.store)
        self.assertIn("run-ok-a", report.included_run_ids)
        self.assertIn("run-ok-b", report.included_run_ids)
        reasons = {item.run_id: item.reason for item in report.excluded_runs}
        self.assertTrue(reasons["run-failed"].startswith("status_not_terminal"))
        self.assertEqual(reasons["run-corrupt"], "unreadable_manifest")
        self.assertEqual(reasons["run-empty"], "missing_manifest")

    def test_readonly_store_fingerprint(self):
        self.seed_fixture_runs()
        before = fingerprint_tree(self.store)
        build_stats_report(self.store)
        write_stats_reports(
            build_stats_report(self.store),
            self.output,
            write_json_file=True,
            write_html_file=True,
        )
        self.assertEqual(fingerprint_tree(self.store), before)
        self.assertTrue((self.output / "stats-report.md").exists())
        self.assertTrue((self.output / "stats-report.json").exists())
        self.assertTrue((self.output / "stats-report.html").exists())
        self.assertFalse((self.store / "stats-report.md").exists())

    def test_markdown_and_json_snapshots_are_deterministic(self):
        self.seed_fixture_runs()
        report = build_stats_report(self.store, run_ids=["run-ok-a", "run-ok-b", "run-failed", "run-corrupt", "run-empty"])
        md1 = render_markdown(report)
        md2 = render_markdown(report)
        json1 = json.dumps(report_to_json(report), ensure_ascii=False, indent=2)
        json2 = json.dumps(report_to_json(report), ensure_ascii=False, indent=2)
        self.assertEqual(md1, md2)
        self.assertEqual(json1, json2)
        self.assertIn(DISCLAIMER, md1)
        self.assertIn("run-failed", md1)
        self.assertIn("unreadable_manifest", md1)
        html = render_html_report(report)
        self.assertIn("insufficient", html)
        self.assertIn(DISCLAIMER, html)

    def test_cli_stats_json_and_parser(self):
        self.seed_fixture_runs()
        parser = build_parser()
        args = parser.parse_args(
            ["stats", "--store", str(self.store), "--output", str(self.output), "--run-id", "run-ok-a", "run-failed", "--json"]
        )
        self.assertEqual(args.command, "stats")
        self.assertEqual(args.store, str(self.store))
        self.assertEqual(args.run_ids, ["run-ok-a", "run-failed"])
        self.assertTrue(args.json_output)
        parent_store = parser.parse_args(["--store", str(self.store), "stats", "--output", str(self.output)])
        self.assertEqual(parent_store.store, str(self.store))
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            parent_code = main(
                [
                    "--store",
                    str(self.store),
                    "stats",
                    "--output",
                    str(self.output),
                    "--run-id",
                    "run-ok-a",
                    "--json",
                ]
            )
        self.assertEqual(parent_code, 0)
        parent_payload = json.loads(stdout.getvalue())
        self.assertEqual(parent_payload["included_run_ids"], ["run-ok-a"])
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = main(
                [
                    "stats",
                    "--store",
                    str(self.store),
                    "--output",
                    str(self.output),
                    "--run-id",
                    "run-ok-a",
                    "run-failed",
                    "--json",
                    "--html",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["included_run_ids"], ["run-ok-a"])
        self.assertEqual(payload["excluded_runs"][0]["run_id"], "run-failed")
        self.assertTrue((self.output / "stats-report.md").is_file())
        self.assertTrue((self.output / "stats-report.json").is_file())
        self.assertTrue((self.output / "stats-report.html").is_file())

    def test_cli_refuses_output_inside_store(self):
        self.seed_fixture_runs()
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            code = main(["stats", "--store", str(self.store), "--output", str(self.store / "run-ok-a")])
        self.assertEqual(code, 1)
        self.assertIn("must not be inside the run store", stdout.getvalue())

    def test_single_run_html_export_stays_isolated_from_stats(self):
        store = ArtifactStore.create(self.root / "html-run-base", "run-html-iso")
        manifest = self_bias_manifest("run-html-iso")
        store.write_manifest(manifest)
        for relative in [
            "input.md",
            "config.json",
            "runtime/doctor.json",
            "runtime/traecli.models.json",
            "stage1/member.prompt.md",
            "stage1/A.response.md",
            "stage1/B.response.md",
            "stage1/C.response.md",
            "stage2/review.prompt.md",
            "stage3/chairman.prompt.md",
            "stage3/final.md",
        ]:
            write_text(store.root / relative, "fixture\n")
        export_html(store)
        html_text = (store.root / "html" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn(DISCLAIMER, html_text)
        self.assertNotIn("stats-report", html_text)
        self.assertNotIn("归一化位次", html_text)

    def test_manifest_only_no_stage_files_required(self):
        write_run(self.store, "run-manifest-only", self_bias_manifest("run-manifest-only"))
        report = build_stats_report(self.store, run_ids=["run-manifest-only"])
        self.assertEqual(report.included_run_ids, ["run-manifest-only"])
        self.assertGreater(report.peer_preference[0].n, 0)

    def test_stats_module_does_not_import_html_export(self):
        import llm_council_for_trae.stats as stats_mod
        import llm_council_for_trae.html_export as html_mod

        self.assertNotIn("llm_council_for_trae.html_export", getattr(stats_mod, "__dict__", {}))
        source = Path(stats_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("html_export", source)
        html_source = Path(html_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("llm_council_for_trae.stats", html_source)
        self.assertNotIn("from .stats", html_source)


if __name__ == "__main__":
    unittest.main()
