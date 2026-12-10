#!/usr/bin/env python3
"""第2週：調査エージェント単体（たたき台）

設計書「第2週-調査エージェント設計.md」の実装。
テーマを入力すると、一次情報を中心に集めて「出典メタデータ付きの収集ログ」
(JSON + Markdown) を返す。要約はしない（第3週の要約エージェントの仕事）。

使い方:
    pip install tavily-python
    export TAVILY_API_KEY="tvly-..."   # Tavily無料枠（月1,000クレジット）で十分
    python research_agent.py --theme "OCIの新しいAIサービス" --out-dir ./out
    python research_agent.py --theme "OCIの新しいAIサービス" --dry-run --out-dir ./out

制約（設計書どおり）:
    - 1回の実行で検索は最大5クエリ、取得は最大15ページまで
    - ログインが必要なページ、ペイウォールの内側は取得しない
    - 発行日が取れない資料は推定しない（"unknown" のまま残す）
    - 各ステップの入出力をJSON Lines形式でログに残す

コスト目安（Tavily無料枠・basic検索）:
    - 検索 5クエリ = 5クレジット、抽出 15ページ = 3クレジット、計8クレジット/回
    - 無料枠1,000クレジット/月なら約125回/月まで無料の範囲
    - 料金は変動するため、利用開始時に公式ページで再確認すること
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

MAX_QUERIES = 5
MAX_PAGES = 15
DEFAULT_MAX_RESULTS = 10

OFFICIAL_DOMAINS = ("oracle.com", "docs.oracle.com", "blogs.oracle.com")
PAPER_DOMAINS = ("arxiv.org",)


def log_jsonl(path: Path, step: str, payload: dict) -> None:
    """各ステップの入出力をJSON Linesで残す（設計書 5）。"""
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"step": step, **payload}, ensure_ascii=False) + "\n")


def generate_queries(theme: str) -> list[str]:
    """テーマから検索クエリを3〜5本生成する（設計書 3-1）。

    既定は固定テンプレート（設計書 7の「削る順番」2番目にあたる簡易版）。
    OCI Generative AI（大阪）での生成は generate_queries_with_oci() に
    差し替える想定で、未設定の場合はテンプレートにフォールバックする。
    日本語と英語の両方を含める（一次情報は英語が早いことが多いため）。
    """
    if os.environ.get("OCI_USE_LLM") == "1":
        try:
            return generate_queries_with_oci(theme)
        except Exception as exc:
            print(f"[warn] OCIでのクエリ生成に失敗したためテンプレートに切替: {exc}", file=sys.stderr)
    # 英語クエリはテーマの機械的な置換では崩れるため、既定の英語テーマを使う。
    # テーマが変わる場合はここをそのテーマの英訳に置き換えること。
    theme_en = "OCI new AI services"
    return [
        theme,
        f"{theme} 公式",
        f"{theme_en} site:oracle.com",
        f"{theme_en} site:docs.oracle.com",
        f"{theme_en} 2026",
    ][:MAX_QUERIES]


def generate_queries_with_oci(theme: str) -> list[str]:
    """OCI Generative AIでクエリを生成する（差し替えポイント）。

    依存: pip install oci
    必要な環境変数: OCI_CONFIG_FILE / OCI_PROFILE、OCI_GENAI_COMPARTMENT_ID、
    OCI_GENAI_MODEL_ID（大阪リージョンのモデル）。
    未実装のまま呼ぶと NotImplementedError になる。
    """
    raise NotImplementedError(
        "OCI Generative AI連携は未実装です。oci SDKの導入とモデルIDの設定後に実装してください。"
        "それまではテンプレート生成（OCI_USE_LLM未設定）が使われます。"
    )


def classify_source_type(url: str) -> str:
    """発行元ドメインから source_type を判定する（設計書 2）。"""
    host = urlparse(url).netloc.lower()
    if host.endswith(OFFICIAL_DOMAINS):
        return "official"
    if host.endswith(PAPER_DOMAINS):
        return "paper"
    return "media" if host else "other"


def search_tavily(client, queries: list[str], run_log: Path) -> list[dict]:
    """Tavilyで検索する。basic検索は1クレジット/回。"""
    results: list[dict] = []
    for query in queries:
        resp = client.search(query, search_depth="basic", max_results=5)
        log_jsonl(run_log, "search", {"query": query, "n_results": len(resp.get("results", []))})
        for item in resp.get("results", []):
            results.append({
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "publisher": urlparse(item.get("url", "")).netloc,
                "published_date": item.get("published_date") or "unknown",
                "source_type": classify_source_type(item.get("url", "")),
                "excerpt": item.get("content", ""),
                "_score": item.get("score", 0),
            })
    return results


def dry_run_results(theme: str) -> list[dict]:
    """APIキーなしで出力形式を確認するためのサンプル結果。"""
    return [
        {
            "title": f"【dry-runサンプル】{theme} に関する公式ドキュメント",
            "url": "https://docs.oracle.com/en-us/iaas/releasenotes/index.htm",
            "publisher": "docs.oracle.com",
            "published_date": "unknown",
            "source_type": "official",
            "excerpt": "dry-runのため本文は取得していません。--dry-run を外して実行してください。",
            "_score": 0.9,
        },
    ]


def select_sources(candidates: list[dict], max_results: int, run_log: Path):
    """重複を除き、一次情報（official / paper）を優先して採用する（設計書 3-5）。"""
    seen: set[str] = set()
    unique: list[dict] = []
    rejected: list[dict] = []
    for cand in candidates:
        url = cand.get("url", "")
        if not url:
            rejected.append({**cand, "reason": "URLなし"})
            continue
        if url in seen:
            rejected.append({**cand, "reason": "重複"})
            continue
        seen.add(url)
        unique.append(cand)
    rank = {"official": 0, "paper": 1, "media": 2, "other": 3}
    unique.sort(key=lambda c: (rank.get(c["source_type"], 3), -c.get("_score", 0)))
    adopted = unique[:max_results]
    for cand in unique[max_results:]:
        rejected.append({**cand, "reason": "上限件数を超えたため不採用"})
    log_jsonl(run_log, "select", {"adopted": len(adopted), "rejected": len(rejected)})
    return adopted, rejected


def extract_pages(client, sources: list[dict], run_log: Path) -> None:
    """採用した出典の本文を抽出する（Extractは5ページ成功ごとに1クレジット）。"""
    urls = [s["url"] for s in sources][:MAX_PAGES]
    if client is None:
        return
    resp = client.extract(urls, extract_depth="basic")
    by_url = {r.get("url"): r.get("raw_content", "") for r in resp.get("results", [])}
    for failed in resp.get("failed_results", []):
        log_jsonl(run_log, "extract_failed", {"url": failed.get("url")})
    for src in sources:
        content = by_url.get(src["url"], "")
        if content:
            src["excerpt"] = content[:2000]
    log_jsonl(run_log, "extract", {"n_urls": len(urls)})


def write_outputs(out_dir: Path, theme: str, queries: list[str],
                  adopted: list[dict], rejected: list[dict]) -> None:
    """収集ログをJSONとMarkdownの両形式で保存する（設計書 3-6）。"""
    today = date.today().isoformat()
    clean = [{k: v for k, v in s.items() if not k.startswith("_")} | {"retrieved_date": today}
             for s in adopted]
    rejected_clean = [{k: v for k, v in s.items() if not k.startswith("_")}
                      for s in rejected]
    data = {
        "theme": theme,
        "queries": queries,
        "retrieved_date": today,
        "sources": clean,
        "rejected": rejected_clean,
    }
    (out_dir / "collection_log.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"# 収集ログ：{theme}", "", f"取得日：{today}", "", "## 検索クエリ"]
    lines += [f"- {q}" for q in queries]
    lines += ["", "## 採用した出典"]
    for i, s in enumerate(clean, 1):
        lines += [f"### {i}. {s['title']}",
                  f"- URL: {s['url']}",
                  f"- 発行元: {s['publisher']}（{s['source_type']}）",
                  f"- 発行日: {s['published_date']} / 取得日: {today}",
                  f"- 抜粋: {s['excerpt'][:300]}", ""]
    if rejected_clean:
        lines += ["## 採用しなかった候補"]
        for s in rejected_clean:
            lines.append(f"- {s.get('title', s.get('url', ''))} — {s.get('reason', '')}")
    (out_dir / "collection_log.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="調査エージェント単体（第2週）")
    parser.add_argument("--theme", required=True, help="調査テーマ（必須）")
    parser.add_argument("--max-results", type=int, default=DEFAULT_MAX_RESULTS)
    parser.add_argument("--out-dir", default="./out")
    parser.add_argument("--dry-run", action="store_true",
                        help="APIを呼ばず出力形式だけ確認する")
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    run_log = out_dir / "run.jsonl"
    if run_log.exists():
        run_log.unlink()
    queries = generate_queries(args.theme)
    log_jsonl(run_log, "queries", {"queries": queries})
    if args.dry_run:
        candidates = dry_run_results(args.theme)
        client = None
    else:
        api_key = os.environ.get("TAVILY_API_KEY")
        if not api_key:
            print("TAVILY_API_KEY が設定されていません。Tavilyで無料アカウントを作り、"
                  "APIキーを環境変数に設定してください。形式だけ試す場合は --dry-run を使います。",
                  file=sys.stderr)
            return 2
        from tavily import TavilyClient  # pip install tavily-python
        client = TavilyClient(api_key=api_key)
        candidates = search_tavily(client, queries, run_log)
    adopted, rejected = select_sources(candidates, args.max_results, run_log)
    extract_pages(client, adopted, run_log)
    write_outputs(out_dir, args.theme, queries, adopted, rejected)
    print(f"テーマ: {args.theme}")
    print(f"採用: {len(adopted)}件 / 不採用: {len(rejected)}件")
    print(f"出力: {out_dir / 'collection_log.json'} / {out_dir / 'collection_log.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
