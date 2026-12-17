from __future__ import annotations

import html
import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .council import parse_ranking_from_text
from .utils import write_json, write_text


DISCLAIMER = (
    "同侪偏好统计，非客观能力评测；受题目分布、position bias、文风识别偏差与样本量影响。"
)
BENCHMARK_NOTE = (
    "稳定性 / 格式 / 时延口径见 model_benchmark.py（主动探测）；"
    "本报告只聚合历史互评，两者并排、不合成单一分数。"
)
SAMPLE_THRESHOLD = 5
TERMINAL_STATUSES = {"ok", "degraded_ok"}
SORT_CHOICES = ("n", "mean_normalized", "mean_position", "top1_rate")
UNCLASSIFIED_GENRE = "unclassified"
UNSPECIFIED_BACKEND = "unspecified"
REPORT_MARKDOWN = "stats-report.md"
REPORT_JSON = "stats-report.json"
REPORT_HTML = "stats-report.html"

FORBIDDEN_COMPOSITE_KEYS = (
    "overall_score",
    "composite_score",
    "总分",
    "综合分",
    "rank_score",
)


@dataclass(frozen=True)
class PeerPosition:
    run_id: str
    reviewer_model: str
    subject_model: str
    label: str
    position: int
    n_subjects: int
    normalized: float | None
    is_self: bool
    genre: str
    runtime_backend: str


@dataclass(frozen=True)
class ExcludedRun:
    run_id: str
    reason: str


@dataclass
class RunFacts:
    run_id: str
    status: str
    runtime_backend: str
    genre: str
    chairman_configured: str | None
    chairman_used: str | None
    chairman_fallback_used: bool
    peer_positions: list[PeerPosition] = field(default_factory=list)
    stage1: list[dict[str, Any]] = field(default_factory=list)
    stage2: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class PeerRow:
    model: str
    n: int
    mean_position: float | None
    mean_normalized: float | None
    top1_rate: float | None
    self_excluded: int
    sample_insufficient: bool
    genre: str | None = None
    role: str | None = None
    runtime_backend: str | None = None


@dataclass(frozen=True)
class ReliabilityRow:
    model: str
    stage1_attempts: int
    stage1_failures: int
    stage1_timeouts: int
    stage1_failure_rate: float | None
    stage1_timeout_rate: float | None
    stage2_reviews: int
    stage2_parse_failures: int
    stage2_parse_failure_rate: float | None
    replaced_by_backfill: int
    served_as_backfill: int
    chairman_runs: int
    chairman_fallback_triggers: int
    chairman_fallback_rate: float | None
    sample_insufficient: bool
    genre: str | None = None
    role: str | None = None
    runtime_backend: str | None = None


@dataclass
class StatsReport:
    disclaimer: str
    sort_by: str
    included_run_ids: list[str]
    excluded_runs: list[ExcludedRun]
    self_excluded_positions: int
    peer_preference: list[PeerRow]
    reliability: list[ReliabilityRow]
    peer_by_genre: list[PeerRow]
    peer_by_backend: list[PeerRow]
    reliability_by_role: list[ReliabilityRow]


def collect_run_facts(manifest: dict[str, Any]) -> tuple[RunFacts | None, str | None]:
    if not isinstance(manifest, dict):
        return None, "manifest_not_object"
    run_id = str(manifest.get("run_id") or "") or "unknown"
    status = manifest.get("status")
    if status not in TERMINAL_STATUSES:
        return None, f"status_not_terminal: {status}"

    metadata = manifest.get("metadata") if isinstance(manifest.get("metadata"), dict) else {}
    raw_map = metadata.get("label_to_model")
    label_to_model = _string_map(raw_map)
    if not label_to_model:
        return None, "missing_or_invalid_label_to_model"

    stages = manifest.get("stages") if isinstance(manifest.get("stages"), dict) else {}
    stage2 = stages.get("stage2")
    if not isinstance(stage2, list):
        return None, "missing_or_unparseable_stage2"
    if any(item is not None and not isinstance(item, dict) for item in stage2):
        return None, "missing_or_unparseable_stage2"

    stage1 = stages.get("stage1") if isinstance(stages.get("stage1"), list) else []
    config = manifest.get("config") if isinstance(manifest.get("config"), dict) else {}
    presentation = metadata.get("presentation") if isinstance(metadata.get("presentation"), dict) else {}
    chairman_meta = metadata.get("chairman") if isinstance(metadata.get("chairman"), dict) else {}

    genre = presentation.get("genre")
    genre = genre if isinstance(genre, str) and genre.strip() else UNCLASSIFIED_GENRE
    backend = config.get("runtime_backend")
    backend = backend if isinstance(backend, str) and backend.strip() else UNSPECIFIED_BACKEND
    chairman_configured = config.get("chairman") if isinstance(config.get("chairman"), str) else None
    chairman_used = chairman_meta.get("used") if isinstance(chairman_meta.get("used"), str) else chairman_configured
    chairman_fallback_used = bool(chairman_meta.get("fallback_from") or chairman_meta.get("fallback_used"))

    reviews = [item for item in stage2 if isinstance(item, dict)]
    facts = RunFacts(
        run_id=run_id,
        status=str(status),
        runtime_backend=backend,
        genre=genre,
        chairman_configured=chairman_configured,
        chairman_used=chairman_used,
        chairman_fallback_used=chairman_fallback_used,
        stage1=[item for item in stage1 if isinstance(item, dict)],
        stage2=reviews,
    )
    for review in reviews:
        facts.peer_positions.extend(
            _peer_positions_from_review(
                review,
                label_to_model=label_to_model,
                run_id=run_id,
                genre=genre,
                runtime_backend=backend,
            )
        )
    return facts, None


def aggregate(facts: list[RunFacts], *, sort_by: str = "n") -> StatsReport:
    sort_by = sort_by if sort_by in SORT_CHOICES else "n"
    peer_all = [pos for run in facts for pos in run.peer_positions]
    self_excluded = sum(1 for pos in peer_all if pos.is_self)
    usable = [pos for pos in peer_all if not pos.is_self]

    peer_preference = _peer_rows(usable, peer_all, key=lambda pos: (pos.subject_model,))
    peer_by_genre = _peer_rows(usable, peer_all, key=lambda pos: (pos.subject_model, pos.genre), labeled="genre")
    peer_by_backend = _peer_rows(
        usable,
        peer_all,
        key=lambda pos: (pos.subject_model, pos.runtime_backend),
        labeled="runtime_backend",
    )

    reliability = _reliability_rows(facts)
    reliability_by_role = _reliability_rows_by_role(facts)

    return StatsReport(
        disclaimer=DISCLAIMER,
        sort_by=sort_by,
        included_run_ids=sorted({run.run_id for run in facts}),
        excluded_runs=[],
        self_excluded_positions=self_excluded,
        peer_preference=_sort_peer_rows(peer_preference, sort_by),
        reliability=_sort_reliability_rows(reliability),
        peer_by_genre=_sort_peer_rows(peer_by_genre, sort_by),
        peer_by_backend=_sort_peer_rows(peer_by_backend, sort_by),
        reliability_by_role=_sort_reliability_rows(reliability_by_role),
    )


def scan_store(store_base: Path, run_ids: list[str] | None = None) -> tuple[list[RunFacts], list[ExcludedRun]]:
    requested = list(run_ids) if run_ids else discover_run_ids(store_base)
    seen: set[str] = set()
    ordered: list[str] = []
    for run_id in requested:
        if run_id not in seen:
            seen.add(run_id)
            ordered.append(run_id)

    facts: list[RunFacts] = []
    excluded: list[ExcludedRun] = []
    for run_id in ordered:
        run_dir = store_base / run_id
        manifest_path = run_dir / "manifest.json"
        if not run_dir.exists():
            excluded.append(ExcludedRun(run_id, "run_not_found"))
            continue
        if not manifest_path.is_file():
            excluded.append(ExcludedRun(run_id, "missing_manifest"))
            continue
        manifest, reason = read_manifest_file(manifest_path)
        if manifest is None:
            excluded.append(ExcludedRun(run_id, reason or "unreadable_manifest"))
            continue
        run_facts, exclude_reason = collect_run_facts(manifest)
        if run_facts is None:
            excluded.append(ExcludedRun(run_id, exclude_reason or "excluded"))
            continue
        facts.append(run_facts)
    return facts, excluded


def build_stats_report(
    store_base: Path,
    *,
    run_ids: list[str] | None = None,
    sort_by: str = "n",
) -> StatsReport:
    facts, excluded = scan_store(store_base, run_ids)
    report = aggregate(facts, sort_by=sort_by)
    report.excluded_runs = excluded
    return report


def discover_run_ids(store_base: Path) -> list[str]:
    if not store_base.is_dir():
        return []
    ids: list[str] = []
    for child in sorted(store_base.iterdir(), key=lambda path: path.name):
        if child.is_dir() and not child.name.startswith("."):
            ids.append(child.name)
    return ids


def read_manifest_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except OSError:
        return None, "unreadable_manifest"
    except json.JSONDecodeError:
        return None, "unreadable_manifest"
    if not isinstance(data, dict):
        return None, "manifest_not_object"
    return data, None


def report_to_json(report: StatsReport) -> dict[str, Any]:
    payload = {
        "schema_version": 1,
        "disclaimer": report.disclaimer,
        "benchmark_note": BENCHMARK_NOTE,
        "sort_by": report.sort_by,
        "included_run_ids": list(report.included_run_ids),
        "excluded_runs": [{"run_id": item.run_id, "reason": item.reason} for item in report.excluded_runs],
        "self_excluded_positions": report.self_excluded_positions,
        "peer_preference": [_peer_row_json(row) for row in report.peer_preference],
        "reliability": [_reliability_row_json(row) for row in report.reliability],
        "slices": {
            "genre": [_peer_row_json(row) for row in report.peer_by_genre],
            "runtime_backend": [_peer_row_json(row) for row in report.peer_by_backend],
            "role": [_reliability_row_json(row) for row in report.reliability_by_role],
        },
    }
    _assert_no_composite(payload)
    return payload


def render_markdown(report: StatsReport) -> str:
    lines = [
        "# 同侪偏好统计",
        "",
        f"> {DISCLAIMER}",
        ">",
        "> 本报告不合成单一分数，也不把模型比较写成能力排行榜。表格默认按样本量 n 降序。n < 5 的格子标为样本不足。",
        ">",
        f"> {BENCHMARK_NOTE}",
        "",
        "## 覆盖范围",
        "",
        f"- 纳入 run：{len(report.included_run_ids)}"
        + (f"（{', '.join(report.included_run_ids)}）" if report.included_run_ids else ""),
        f"- 排除 run：{len(report.excluded_runs)}",
        f"- 自评剔除：{report.self_excluded_positions} 条位置",
        f"- 排序：{report.sort_by}",
        "",
        "## 同侪偏好",
        "",
        "| 模型 | n | 样本 | 平均位次 | 归一化位次 | 首位率 |",
        "|---|---:|---|---:|---:|---:|",
    ]
    if report.peer_preference:
        lines.extend(_peer_markdown_rows(report.peer_preference))
    else:
        lines.append("| — | 0 | 样本不足 | — | — | — |")
    lines.extend(
        [
            "",
            "## 可靠性",
            "",
            "| 模型 | 样本 | Stage 1 尝试 | 失败率 | 超时率 | Stage 2 评审 | parse 失败率 | 被 backfill 顶替 | 担任 backfill | 主席场次 | 主席 fallback 率 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    if report.reliability:
        lines.extend(_reliability_markdown_rows(report.reliability))
    else:
        lines.append("| — | 样本不足 | 0 | — | — | 0 | — | 0 | 0 | 0 | — |")
    lines.extend(["", "## 切片：genre", ""])
    lines.extend(_slice_peer_markdown(report.peer_by_genre, "genre"))
    lines.extend(["", "## 切片：runtime_backend", ""])
    lines.extend(_slice_peer_markdown(report.peer_by_backend, "runtime_backend"))
    lines.extend(
        [
            "",
            "## 切片：角色",
            "",
            "| 角色 | 模型 | Stage 1 尝试 | 失败率 | 主席场次 | 主席 fallback 率 | 样本 |",
            "|---|---|---:|---:|---:|---:|---|",
        ]
    )
    if report.reliability_by_role:
        for row in report.reliability_by_role:
            lines.append(
                "| {role} | {model} | {attempts} | {fail} | {chair} | {fb} | {sample} |".format(
                    role=row.role or "member",
                    model=row.model,
                    attempts=row.stage1_attempts,
                    fail=_rate_cell(row.stage1_failure_rate),
                    chair=row.chairman_runs,
                    fb=_rate_cell(row.chairman_fallback_rate),
                    sample=_sample_label(row.sample_insufficient),
                )
            )
    else:
        lines.append("| — | — | 0 | — | 0 | — | 样本不足 |")
    lines.extend(
        [
            "",
            "## 排除附录",
            "",
            "| run_id | 原因 |",
            "|---|---|",
        ]
    )
    if report.excluded_runs:
        for item in report.excluded_runs:
            lines.append(f"| {item.run_id} | {item.reason} |")
    else:
        lines.append("| — | 无 |")
    lines.append("")
    text = "\n".join(lines)
    _assert_no_forbidden_language(text)
    return text


def render_html_report(report: StatsReport) -> str:
    peer_rows = "".join(_peer_html_rows(report.peer_preference)) or _empty_peer_html_row()
    reliability_rows = "".join(_reliability_html_rows(report.reliability)) or _empty_reliability_html_row()
    genre_rows = "".join(_peer_html_rows(report.peer_by_genre, extra="genre")) or _empty_peer_html_row("genre")
    backend_rows = "".join(_peer_html_rows(report.peer_by_backend, extra="runtime_backend")) or _empty_peer_html_row(
        "runtime_backend"
    )
    role_rows = "".join(_role_html_rows(report.reliability_by_role)) or (
        "<tr><td>—</td><td>—</td><td>0</td><td>—</td><td>0</td><td>—</td>"
        "<td class='insufficient'>样本不足</td></tr>"
    )
    excluded_rows = "".join(
        f"<tr><td>{html.escape(item.run_id)}</td><td>{html.escape(item.reason)}</td></tr>"
        for item in report.excluded_runs
    ) or "<tr><td>—</td><td>无</td></tr>"
    included = ", ".join(html.escape(run_id) for run_id in report.included_run_ids) or "无"
    body = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>同侪偏好统计</title>
<style>
body {{ font-family: sans-serif; margin: 2rem auto; max-width: 1100px; color: #1f2933; }}
.disclaimer {{ background: #fff6d8; border: 1px solid #e6d089; padding: 1rem 1.2rem; }}
table {{ border-collapse: collapse; width: 100%; margin: 1rem 0 2rem; }}
th, td {{ border: 1px solid #d9e2ec; padding: .45rem .6rem; text-align: left; }}
th {{ background: #f0f4f8; }}
.insufficient {{ color: #829ab1; }}
.meta {{ color: #627d98; }}
</style>
</head>
<body>
<h1>同侪偏好统计</h1>
<div class="disclaimer">
<p>{html.escape(DISCLAIMER)}</p>
<p>本报告不合成单一分数，也不把模型比较写成能力排行榜。表格默认按样本量 n 降序。</p>
<p>{html.escape(BENCHMARK_NOTE)}</p>
</div>
<p class="meta">纳入 run：{len(report.included_run_ids)}（{included}）；排除 run：{len(report.excluded_runs)}；自评剔除：{report.self_excluded_positions}；排序：{html.escape(report.sort_by)}</p>
<h2>同侪偏好</h2>
<table>
<thead><tr><th>模型</th><th>n</th><th>样本</th><th>平均位次</th><th>归一化位次</th><th>首位率</th></tr></thead>
<tbody>{peer_rows}</tbody>
</table>
<h2>可靠性</h2>
<table>
<thead><tr><th>模型</th><th>样本</th><th>Stage 1 尝试</th><th>失败率</th><th>超时率</th><th>Stage 2 评审</th><th>parse 失败率</th><th>被 backfill 顶替</th><th>担任 backfill</th><th>主席场次</th><th>主席 fallback 率</th></tr></thead>
<tbody>{reliability_rows}</tbody>
</table>
<h2>切片：genre</h2>
<table>
<thead><tr><th>genre</th><th>模型</th><th>n</th><th>样本</th><th>平均位次</th><th>归一化位次</th><th>首位率</th></tr></thead>
<tbody>{genre_rows}</tbody>
</table>
<h2>切片：runtime_backend</h2>
<table>
<thead><tr><th>runtime_backend</th><th>模型</th><th>n</th><th>样本</th><th>平均位次</th><th>归一化位次</th><th>首位率</th></tr></thead>
<tbody>{backend_rows}</tbody>
</table>
<h2>切片：角色</h2>
<table>
<thead><tr><th>角色</th><th>模型</th><th>Stage 1 尝试</th><th>失败率</th><th>主席场次</th><th>主席 fallback 率</th><th>样本</th></tr></thead>
<tbody>{role_rows}</tbody>
</table>
<h2>排除附录</h2>
<table>
<thead><tr><th>run_id</th><th>原因</th></tr></thead>
<tbody>{excluded_rows}</tbody>
</table>
</body>
</html>
"""
    _assert_no_forbidden_language(body)
    return body


def write_stats_reports(
    report: StatsReport,
    output_dir: Path,
    *,
    write_json_file: bool,
    write_html_file: bool,
) -> dict[str, str | None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown_path = output_dir / REPORT_MARKDOWN
    write_text(markdown_path, render_markdown(report))
    paths: dict[str, str | None] = {
        "markdown": str(markdown_path),
        "json": None,
        "html": None,
    }
    if write_json_file:
        json_path = output_dir / REPORT_JSON
        write_json(json_path, report_to_json(report))
        paths["json"] = str(json_path)
    if write_html_file:
        html_path = output_dir / REPORT_HTML
        write_text(html_path, render_html_report(report))
        paths["html"] = str(html_path)
    return paths


def assert_output_outside_store(output_dir: Path, store_base: Path) -> None:
    if not store_base.exists():
        return
    if _path_is_inside(output_dir, store_base):
        raise ValueError("stats --output must not be inside the run store")


def fingerprint_tree(root: Path) -> dict[str, tuple[int, str]]:
    records: dict[str, tuple[int, str]] = {}
    if not root.exists():
        return records
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = str(path.relative_to(root))
        stat = path.stat()
        records[relative] = (stat.st_mtime_ns, path.read_bytes().hex())
    return records


def _peer_positions_from_review(
    review: dict[str, Any],
    *,
    label_to_model: dict[str, str],
    run_id: str,
    genre: str,
    runtime_backend: str,
) -> list[PeerPosition]:
    if review.get("status") != "ok" or review.get("parse_status") != "ok":
        return []
    reviewer_model = review.get("model")
    if not isinstance(reviewer_model, str) or not reviewer_model:
        return []
    parsed = review.get("parsed_ranking")
    if not isinstance(parsed, list) or not parsed:
        parsed = parse_ranking_from_text(str(review.get("ranking") or ""))
    labels = [label for label in parsed if isinstance(label, str)]
    n_subjects = len(label_to_model)
    positions: list[PeerPosition] = []
    seen: set[str] = set()
    for position, label in enumerate(labels, start=1):
        if label not in label_to_model or label in seen:
            continue
        seen.add(label)
        subject_model = label_to_model[label]
        normalized = None if n_subjects <= 1 else (position - 1) / (n_subjects - 1)
        positions.append(
            PeerPosition(
                run_id=run_id,
                reviewer_model=reviewer_model,
                subject_model=subject_model,
                label=label,
                position=position,
                n_subjects=n_subjects,
                normalized=normalized,
                is_self=subject_model == reviewer_model,
                genre=genre,
                runtime_backend=runtime_backend,
            )
        )
    return positions


def _peer_rows(
    usable: list[PeerPosition],
    all_positions: list[PeerPosition],
    *,
    key,
    labeled: str | None = None,
) -> list[PeerRow]:
    grouped: dict[tuple, list[PeerPosition]] = defaultdict(list)
    for pos in usable:
        grouped[key(pos)].append(pos)
    self_counts: dict[tuple, int] = defaultdict(int)
    for pos in all_positions:
        if pos.is_self:
            self_counts[key(pos)] += 1
    rows: list[PeerRow] = []
    for group_key, items in grouped.items():
        model = group_key[0]
        n = len(items)
        mean_position = round(sum(item.position for item in items) / n, 4) if n else None
        normalized_values = [item.normalized for item in items if item.normalized is not None]
        mean_normalized = (
            round(sum(normalized_values) / len(normalized_values), 4) if normalized_values else None
        )
        top1_rate = round(sum(1 for item in items if item.position == 1) / n, 4) if n else None
        extras = {"genre": None, "runtime_backend": None}
        if labeled == "genre" and len(group_key) > 1:
            extras["genre"] = group_key[1]
        if labeled == "runtime_backend" and len(group_key) > 1:
            extras["runtime_backend"] = group_key[1]
        rows.append(
            PeerRow(
                model=model,
                n=n,
                mean_position=mean_position,
                mean_normalized=mean_normalized,
                top1_rate=top1_rate,
                self_excluded=self_counts.get(group_key, 0),
                sample_insufficient=n < SAMPLE_THRESHOLD,
                **extras,
            )
        )
    return rows


def _reliability_rows(facts: list[RunFacts]) -> list[ReliabilityRow]:
    models = _all_models(facts)
    rows: list[ReliabilityRow] = []
    for model in models:
        rows.append(_reliability_for_model(facts, model))
    return rows


def _reliability_rows_by_role(facts: list[RunFacts]) -> list[ReliabilityRow]:
    member_facts = [
        replace(run, chairman_configured=None, chairman_used=None, chairman_fallback_used=False)
        for run in facts
    ]
    rows: list[ReliabilityRow] = []
    for model in _all_models(facts):
        member_row = _reliability_for_model(member_facts, model, chairman_scope=False)
        if member_row.stage1_attempts or member_row.stage2_reviews:
            rows.append(
                replace(
                    member_row,
                    role="member",
                    chairman_runs=0,
                    chairman_fallback_triggers=0,
                    chairman_fallback_rate=None,
                )
            )
        chair_runs = [run for run in facts if run.chairman_configured == model]
        if chair_runs:
            chair_row = _reliability_for_model(chair_runs, model, chairman_scope=True)
            rows.append(
                replace(
                    chair_row,
                    role="chairman",
                    stage1_attempts=0,
                    stage1_failures=0,
                    stage1_timeouts=0,
                    stage1_failure_rate=None,
                    stage1_timeout_rate=None,
                    stage2_reviews=0,
                    stage2_parse_failures=0,
                    stage2_parse_failure_rate=None,
                    replaced_by_backfill=0,
                    served_as_backfill=0,
                )
            )
    return rows


def _reliability_for_model(
    facts: list[RunFacts],
    model: str,
    *,
    chairman_scope: bool = False,
) -> ReliabilityRow:
    stage1 = [item for run in facts for item in run.stage1 if item.get("model") == model]
    stage2 = [item for run in facts for item in run.stage2 if item.get("model") == model]
    failures = [item for item in stage1 if item.get("status") != "ok"]
    timeouts = [item for item in stage1 if _is_timeout(item)]
    parse_failures = [item for item in stage2 if item.get("parse_status") != "ok"]
    replaced = [
        item
        for item in stage1
        if item.get("attempt_role") == "primary" and item.get("status") != "ok"
    ]
    served = [item for item in stage1 if item.get("attempt_role") == "backfill"]
    chair_runs = [run for run in facts if run.chairman_configured == model]
    fallbacks = [run for run in chair_runs if run.chairman_fallback_used]
    attempts = len(stage1)
    reviews = len(stage2)
    chair_n = len(chair_runs)
    sample_n = chair_n if chairman_scope else max(attempts, reviews, chair_n)
    return ReliabilityRow(
        model=model,
        stage1_attempts=attempts,
        stage1_failures=len(failures),
        stage1_timeouts=len(timeouts),
        stage1_failure_rate=_safe_rate(len(failures), attempts),
        stage1_timeout_rate=_safe_rate(len(timeouts), attempts),
        stage2_reviews=reviews,
        stage2_parse_failures=len(parse_failures),
        stage2_parse_failure_rate=_safe_rate(len(parse_failures), reviews),
        replaced_by_backfill=len(replaced),
        served_as_backfill=len(served),
        chairman_runs=chair_n,
        chairman_fallback_triggers=len(fallbacks),
        chairman_fallback_rate=_safe_rate(len(fallbacks), chair_n),
        sample_insufficient=sample_n < SAMPLE_THRESHOLD,
    )


def _all_models(facts: list[RunFacts]) -> list[str]:
    models: set[str] = set()
    for run in facts:
        for item in run.stage1:
            if isinstance(item.get("model"), str):
                models.add(item["model"])
        for item in run.stage2:
            if isinstance(item.get("model"), str):
                models.add(item["model"])
        for pos in run.peer_positions:
            models.add(pos.subject_model)
            models.add(pos.reviewer_model)
        if run.chairman_configured:
            models.add(run.chairman_configured)
        if run.chairman_used:
            models.add(run.chairman_used)
    return sorted(models)


def _sort_peer_rows(rows: list[PeerRow], sort_by: str) -> list[PeerRow]:
    def key(row: PeerRow) -> tuple:
        empty = 1 if row.n == 0 else 0
        if sort_by == "mean_position":
            value = row.mean_position if row.mean_position is not None else 10**9
            return (empty, value, -row.n, row.model, row.genre or "", row.runtime_backend or "")
        if sort_by == "mean_normalized":
            value = row.mean_normalized if row.mean_normalized is not None else 10**9
            return (empty, value, -row.n, row.model, row.genre or "", row.runtime_backend or "")
        if sort_by == "top1_rate":
            value = -(row.top1_rate if row.top1_rate is not None else -1.0)
            return (empty, value, -row.n, row.model, row.genre or "", row.runtime_backend or "")
        return (empty, -row.n, row.model, row.genre or "", row.runtime_backend or "")

    return sorted(rows, key=key)


def _sort_reliability_rows(rows: list[ReliabilityRow]) -> list[ReliabilityRow]:
    return sorted(
        rows,
        key=lambda row: (
            -(row.stage1_attempts + row.stage2_reviews + row.chairman_runs),
            row.role or "",
            row.model,
        ),
    )


def _peer_row_json(row: PeerRow) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": row.model,
        "n": row.n,
        "mean_position": row.mean_position,
        "mean_normalized": row.mean_normalized,
        "top1_rate": row.top1_rate,
        "self_excluded": row.self_excluded,
        "sample_insufficient": row.sample_insufficient,
    }
    if row.genre is not None:
        payload["genre"] = row.genre
    if row.role is not None:
        payload["role"] = row.role
    if row.runtime_backend is not None:
        payload["runtime_backend"] = row.runtime_backend
    return payload


def _reliability_row_json(row: ReliabilityRow) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": row.model,
        "stage1_attempts": row.stage1_attempts,
        "stage1_failures": row.stage1_failures,
        "stage1_timeouts": row.stage1_timeouts,
        "stage1_failure_rate": row.stage1_failure_rate,
        "stage1_timeout_rate": row.stage1_timeout_rate,
        "stage2_reviews": row.stage2_reviews,
        "stage2_parse_failures": row.stage2_parse_failures,
        "stage2_parse_failure_rate": row.stage2_parse_failure_rate,
        "replaced_by_backfill": row.replaced_by_backfill,
        "served_as_backfill": row.served_as_backfill,
        "chairman_runs": row.chairman_runs,
        "chairman_fallback_triggers": row.chairman_fallback_triggers,
        "chairman_fallback_rate": row.chairman_fallback_rate,
        "sample_insufficient": row.sample_insufficient,
    }
    if row.genre is not None:
        payload["genre"] = row.genre
    if row.role is not None:
        payload["role"] = row.role
    if row.runtime_backend is not None:
        payload["runtime_backend"] = row.runtime_backend
    return payload


def _peer_markdown_rows(rows: list[PeerRow]) -> list[str]:
    out: list[str] = []
    for row in rows:
        out.append(
            "| {model} | {n} | {sample} | {mean_pos} | {mean_norm} | {top1} |".format(
                model=row.model,
                n=row.n,
                sample=_sample_label(row.sample_insufficient),
                mean_pos=_num_cell(row.mean_position),
                mean_norm=_num_cell(row.mean_normalized),
                top1=_rate_cell(row.top1_rate),
            )
        )
    return out


def _reliability_markdown_rows(rows: list[ReliabilityRow]) -> list[str]:
    out: list[str] = []
    for row in rows:
        out.append(
            "| {model} | {sample} | {s1} | {fail} | {timeout} | {s2} | {parse} | {replaced} | {served} | {chair} | {fb} |".format(
                model=row.model,
                sample=_sample_label(row.sample_insufficient),
                s1=row.stage1_attempts,
                fail=_rate_cell(row.stage1_failure_rate),
                timeout=_rate_cell(row.stage1_timeout_rate),
                s2=row.stage2_reviews,
                parse=_rate_cell(row.stage2_parse_failure_rate),
                replaced=row.replaced_by_backfill,
                served=row.served_as_backfill,
                chair=row.chairman_runs,
                fb=_rate_cell(row.chairman_fallback_rate),
            )
        )
    return out


def _slice_peer_markdown(rows: list[PeerRow], extra: str) -> list[str]:
    header_name = extra
    lines = [
        f"| {header_name} | 模型 | n | 样本 | 平均位次 | 归一化位次 | 首位率 |",
        "|---|---|---:|---|---:|---:|---:|",
    ]
    if not rows:
        lines.append("| — | — | 0 | 样本不足 | — | — | — |")
        return lines
    for row in rows:
        extra_value = row.genre if extra == "genre" else row.runtime_backend
        lines.append(
            "| {extra} | {model} | {n} | {sample} | {mean_pos} | {mean_norm} | {top1} |".format(
                extra=extra_value or "—",
                model=row.model,
                n=row.n,
                sample=_sample_label(row.sample_insufficient),
                mean_pos=_num_cell(row.mean_position),
                mean_norm=_num_cell(row.mean_normalized),
                top1=_rate_cell(row.top1_rate),
            )
        )
    return lines


def _peer_html_rows(rows: list[PeerRow], extra: str | None = None) -> list[str]:
    out: list[str] = []
    for row in rows:
        sample_class = " class='insufficient'" if row.sample_insufficient else ""
        cells = []
        if extra == "genre":
            cells.append(f"<td>{html.escape(row.genre or '—')}</td>")
        if extra == "runtime_backend":
            cells.append(f"<td>{html.escape(row.runtime_backend or '—')}</td>")
        cells.extend(
            [
                f"<td>{html.escape(row.model)}</td>",
                f"<td>{row.n}</td>",
                f"<td{sample_class}>{html.escape(_sample_label(row.sample_insufficient))}</td>",
                f"<td>{html.escape(_num_cell(row.mean_position))}</td>",
                f"<td>{html.escape(_num_cell(row.mean_normalized))}</td>",
                f"<td>{html.escape(_rate_cell(row.top1_rate))}</td>",
            ]
        )
        out.append("<tr>" + "".join(cells) + "</tr>")
    return out


def _empty_peer_html_row(extra: str | None = None) -> str:
    prefix = "<td>—</td>" if extra else ""
    return (
        f"<tr>{prefix}<td>—</td><td>0</td><td class='insufficient'>样本不足</td>"
        "<td>—</td><td>—</td><td>—</td></tr>"
    )


def _empty_reliability_html_row() -> str:
    return (
        "<tr><td>—</td><td class='insufficient'>样本不足</td><td>0</td><td>—</td><td>—</td>"
        "<td>0</td><td>—</td><td>0</td><td>0</td><td>0</td><td>—</td></tr>"
    )


def _reliability_html_rows(rows: list[ReliabilityRow]) -> list[str]:
    out: list[str] = []
    for row in rows:
        sample_class = " class='insufficient'" if row.sample_insufficient else ""
        out.append(
            "<tr>"
            f"<td>{html.escape(row.model)}</td>"
            f"<td{sample_class}>{html.escape(_sample_label(row.sample_insufficient))}</td>"
            f"<td>{row.stage1_attempts}</td>"
            f"<td>{html.escape(_rate_cell(row.stage1_failure_rate))}</td>"
            f"<td>{html.escape(_rate_cell(row.stage1_timeout_rate))}</td>"
            f"<td>{row.stage2_reviews}</td>"
            f"<td>{html.escape(_rate_cell(row.stage2_parse_failure_rate))}</td>"
            f"<td>{row.replaced_by_backfill}</td>"
            f"<td>{row.served_as_backfill}</td>"
            f"<td>{row.chairman_runs}</td>"
            f"<td>{html.escape(_rate_cell(row.chairman_fallback_rate))}</td>"
            "</tr>"
        )
    return out


def _role_html_rows(rows: list[ReliabilityRow]) -> list[str]:
    out: list[str] = []
    for row in rows:
        sample_class = " class='insufficient'" if row.sample_insufficient else ""
        out.append(
            "<tr>"
            f"<td>{html.escape(row.role or 'member')}</td>"
            f"<td>{html.escape(row.model)}</td>"
            f"<td>{row.stage1_attempts}</td>"
            f"<td>{html.escape(_rate_cell(row.stage1_failure_rate))}</td>"
            f"<td>{row.chairman_runs}</td>"
            f"<td>{html.escape(_rate_cell(row.chairman_fallback_rate))}</td>"
            f"<td{sample_class}>{html.escape(_sample_label(row.sample_insufficient))}</td>"
            "</tr>"
        )
    return out


def _sample_label(insufficient: bool) -> str:
    return "样本不足" if insufficient else "充足"


def _num_cell(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _rate_cell(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def _safe_rate(count: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(count / total, 4)


def _is_timeout(record: dict[str, Any]) -> bool:
    status = str(record.get("status") or "").lower()
    error = str(record.get("error") or "").lower()
    return status == "timeout" or "timeout" in error or "context deadline exceeded" in error


def _string_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    mapping: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, str) and key and value:
            mapping[key] = value
    return mapping


def _path_is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _assert_no_composite(payload: Any) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in FORBIDDEN_COMPOSITE_KEYS:
                raise ValueError(f"stats must not emit composite score key: {key}")
            _assert_no_composite(value)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_composite(item)


def _assert_no_forbidden_language(text: str) -> None:
    for token in ("最强", "第一名", "总分", "综合分"):
        if token in text:
            raise ValueError(f"stats report must not contain {token!r}")
