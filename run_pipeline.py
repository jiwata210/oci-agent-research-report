#!/usr/bin/env python3
"""第5週: ガードレール・監査ログ・コスト確認つきパイプライン実行。

調査→要約・執筆→検証を1コマンドで実行し、実行ごとの監査マニフェストと
月次利用台帳を残す。秘密情報の値は記録しない（有無だけ）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

SECRET_PATTERNS = [
    re.compile(r"tvly-[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"ocid1\.[a-z0-9._-]{20,}"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def git_commit() -> str | None:
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                                text=True, timeout=5)
        return result.stdout.strip() or None
    except Exception:
        return None


def preflight(theme: str, max_results: int, dry_run: bool) -> list[str]:
    problems = []
    if not theme.strip():
        problems.append("テーマが空です")
    if len(theme) > 200:
        problems.append("テーマが200文字を超えています")
    if any(p.search(theme) for p in SECRET_PATTERNS):
        problems.append("テーマに個人情報・秘密情報らしい文字列が含まれています")
    if not 1 <= max_results <= 10:
        problems.append("--max-results は1〜10で指定してください")
    for script in ("research_agent.py", "summarize_write_agent.py", "verify_agent.py"):
        if not Path(script).exists():
            problems.append(f"{script} がカレントディレクトリにありません")
    if not dry_run:
        if not os.environ.get("TAVILY_API_KEY"):
            problems.append("TAVILY_API_KEY が未設定です")
        if os.environ.get("OCI_USE_LLM") == "1":
            for name in ("OCI_GENAI_MODEL_ID", "OCI_GENAI_COMPARTMENT_ID"):
                if not os.environ.get(name):
                    problems.append(f"{name} が未設定です")
    return problems


def monthly_usage(ledger: Path) -> dict:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    rows = [r for r in read_jsonl(ledger)
            if str(r.get("started_at", "")).startswith(month)]
    return {"month": month, "runs": len(rows),
            "estimated_cost_jpy": round(sum(
                r.get("estimated_cost_jpy") or 0 for r in rows), 2),
            "cost_unknown_runs": sum(
                1 for r in rows if r.get("estimated_cost_jpy") is None)}


def run_stage(name: str, command: list[str], env: dict) -> dict:
    started = now_iso()
    print(f"[{name}] {' '.join(command)}", flush=True)
    result = subprocess.run(command, env=env)
    return {"stage": name, "command": command, "started_at": started,
            "finished_at": now_iso(), "exit_code": result.returncode}


def count_usage(run_dir: Path, notes: dict, verification: dict) -> dict:
    research = read_jsonl(run_dir / "research" / "run.jsonl")
    summarize = read_jsonl(run_dir / "week3-llm" / "run.jsonl")
    verify = []
    for verify_log in sorted(run_dir.glob("week4*/run.jsonl")):
        verify += read_jsonl(verify_log)
    llm_calls = 0
    if notes.get("summarizer") == "llm":
        llm_calls += len(notes.get("sources", [])) + 1
    if verification.get("llm_check") == "completed":
        llm_calls += 1
    return {
        "tavily_search_calls": sum(1 for r in research if r.get("step") == "search")
        + sum(1 for r in research + verify if r.get("step") == "tavily_news_search"),
        "tavily_extract_calls": sum(1 for r in research if r.get("step") == "extract")
        + sum(1 for r in verify if r.get("step") in
              ("tavily_fetch_dates", "tavily_extract_excerpt_check")),
        "llm_calls_estimated": llm_calls,
        "fallback_events": sum(1 for r in summarize + verify
                               if r.get("step") == "fallback"),
    }


def estimate_cost(usage: dict) -> float | None:
    prices = {
        "tavily_search_calls": os.environ.get("COST_TAVILY_SEARCH_JPY"),
        "tavily_extract_calls": os.environ.get("COST_TAVILY_EXTRACT_JPY"),
        "llm_calls_estimated": os.environ.get("COST_LLM_CALL_JPY"),
    }
    if any(v is None for v in prices.values()):
        return None
    return round(sum(usage[k] * float(v) for k, v in prices.items()), 2)


def main() -> int:
    parser = argparse.ArgumentParser(description="ガードレール付き調査レポート生成")
    parser.add_argument("--theme", required=True)
    parser.add_argument("--out-dir", default="./out/pipeline")
    parser.add_argument("--max-results", type=int, default=10)
    parser.add_argument("--max-source-age-days", type=int, default=730,
                        help="調査段階で採用する出典の発行日上限（日）")
    parser.add_argument("--monthly-run-limit", type=int, default=20)
    parser.add_argument("--monthly-budget-jpy", type=float, default=2000)
    parser.add_argument("--no-excerpt-check", action="store_true",
                        help="公開前の抜粋ハッシュ比較を行わない")
    parser.add_argument("--accept-warnings", action="store_true",
                        help="検証warnを人間が確認済みとして公開可にする")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    problems = preflight(args.theme, args.max_results, args.dry_run)
    if problems:
        for problem in problems:
            print(f"[guardrail] {problem}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    audit_dir = out_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    ledger = audit_dir / "usage.jsonl"
    before = monthly_usage(ledger)
    if not args.dry_run and before["runs"] >= args.monthly_run_limit:
        print(f"[guardrail] 今月の実行上限{args.monthly_run_limit}回に達しています",
              file=sys.stderr)
        return 2
    if before["estimated_cost_jpy"] >= args.monthly_budget_jpy:
        print("[guardrail] 推定コストが月次予算に達しています", file=sys.stderr)
        return 2

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    run_dir = out_dir / run_id
    research_dir = run_dir / "research"
    write_dir = run_dir / "week3-llm"
    verify_dir = run_dir / "week4"
    env = dict(os.environ)
    if args.dry_run:
        env["OCI_USE_LLM"] = "0"

    stages = []
    research_cmd = [sys.executable, "research_agent.py", "--theme", args.theme,
                    "--max-results", str(args.max_results),
                    "--max-source-age-days", str(args.max_source_age_days),
                    "--out-dir", str(research_dir)]
    if args.dry_run:
        research_cmd.append("--dry-run")
    stages.append(run_stage("research", research_cmd, env))
    if stages[-1]["exit_code"] == 0:
        stages.append(run_stage("summarize_write", [
            sys.executable, "summarize_write_agent.py",
            "--input", str(research_dir / "collection_log.json"),
            "--out-dir", str(write_dir)], env))
    if stages and stages[-1]["exit_code"] == 0:
        verify_cmd = [sys.executable, "verify_agent.py",
                      "--collection", str(research_dir / "collection_log.json"),
                      "--notes", str(write_dir / "notes.json"),
                      "--report", str(write_dir / "report.md"),
                      "--out-dir", str(verify_dir), "--fetch-dates"]
        if not args.no_excerpt_check and not args.dry_run:
            verify_cmd.append("--check-excerpt-changes")
        if args.dry_run:
            verify_cmd.append("--dry-run")
        stages.append(run_stage("verify", verify_cmd, env))

    def load_json(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    notes = load_json(write_dir / "notes.json")
    verification = load_json(verify_dir / "verification.json")
    for repair_round in range(1, 4):
        partial_ids = [i.get("point_id") for i in verification.get("issues", [])
                       if i.get("code") == "llm_partial_support" and i.get("point_id")]
        if not partial_ids or verification.get("counts", {}).get("error", 0) != 0:
            break
        if len(notes.get("points", [])) - len(partial_ids) < 5:
            break
        repair_dir = run_dir / (f"repair{repair_round}" if repair_round > 1 else "repair")
        stages.append(run_stage(f"repair_write_{repair_round}", [
            sys.executable, "summarize_write_agent.py",
            "--repair-notes", str(write_dir / "notes.json"),
            "--drop-points", ",".join(partial_ids),
            "--out-dir", str(repair_dir)], env))
        if stages[-1]["exit_code"] != 0:
            break
        write_dir = repair_dir
        verify_dir = run_dir / f"week4-repair{repair_round}"
        verify_cmd = [sys.executable, "verify_agent.py",
                      "--collection", str(research_dir / "collection_log.json"),
                      "--notes", str(write_dir / "notes.json"),
                      "--report", str(write_dir / "report.md"),
                      "--out-dir", str(verify_dir), "--fetch-dates"]
        if not args.no_excerpt_check and not args.dry_run:
            verify_cmd.append("--check-excerpt-changes")
        if args.dry_run:
            verify_cmd.append("--dry-run")
        stages.append(run_stage(f"verify_repair_{repair_round}", verify_cmd, env))
        notes = load_json(write_dir / "notes.json")
        verification = load_json(verify_dir / "verification.json")
    status = verification.get("status", "not_run")
    publishable = status == "pass" or (status == "warn" and args.accept_warnings)
    usage = count_usage(run_dir, notes, verification)
    repair_rounds = sum(1 for s in stages if s["stage"].startswith("repair_write_"))
    usage["llm_calls_estimated"] += repair_rounds * 2
    cost = estimate_cost(usage)
    outputs = {}
    for label, path in {
        "collection_log": research_dir / "collection_log.json",
        "notes": write_dir / "notes.json",
        "report": write_dir / "report.md",
        "verification": verify_dir / "verification.json",
    }.items():
        outputs[label] = {"path": str(path), "sha256": sha256_file(path)}

    manifest = {
        "run_id": run_id, "started_at": stages[0]["started_at"] if stages else now_iso(),
        "finished_at": now_iso(), "theme": args.theme, "dry_run": args.dry_run,
        "git_commit": git_commit(),
        "environment_present": {
            name: bool(os.environ.get(name)) for name in
            ("TAVILY_API_KEY", "OCI_USE_LLM", "OCI_GENAI_MODEL_ID",
             "OCI_GENAI_COMPARTMENT_ID")},
        "model_id": os.environ.get("OCI_GENAI_MODEL_ID"),
        "max_source_age_days": args.max_source_age_days,
        "excerpt_check": not args.no_excerpt_check and not args.dry_run,
        "stages": stages, "verification_status": status,
        "publishable": publishable, "accept_warnings": args.accept_warnings,
        "usage": usage, "estimated_cost_jpy": cost,
        "monthly_before": before, "outputs": outputs,
    }
    manifest_path = audit_dir / f"{run_id}.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "run_id": run_id, "started_at": manifest["started_at"],
            "theme": args.theme, "dry_run": args.dry_run,
            "verification_status": status, "publishable": publishable,
            "usage": usage, "estimated_cost_jpy": cost,
        }, ensure_ascii=False) + "\n")

    print(f"実行ID: {run_id}")
    print(f"検証判定: {status} / 公開可: {publishable}")
    print(f"利用量: {usage}")
    print(f"推定コスト: {cost if cost is not None else '未確認（単価未設定）'}")
    print(f"監査マニフェスト: {manifest_path}")
    print(f"レポート: {write_dir / 'report.md'}")
    if any(s["exit_code"] != 0 for s in stages) and status != "fail":
        return 1
    if status == "fail":
        return 3
    if status == "warn" and not args.accept_warnings:
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
