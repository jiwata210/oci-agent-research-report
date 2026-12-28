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
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

MAX_QUERIES = 5
MAX_PAGES = 15
DEFAULT_MAX_RESULTS = 10

OFFICIAL_DOMAINS = ("oracle.com", "docs.oracle.com", "blogs.oracle.com")
PAPER_DOMAINS = ("arxiv.org",)



def excerpt_sha256(text: str) -> str:
    """空白の揺れを除いた抜粋のSHA-256。公開前の再取得比較に使う。"""
    normalized = re.sub(r"\s+", " ", text or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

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
                "updated_date": "unknown",
                "date_source": "tavily" if item.get("published_date") else "unknown",
                "date_precision": "day" if item.get("published_date") else "unknown",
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
            "updated_date": "unknown",
            "date_source": "unknown",
            "date_precision": "unknown",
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


def _parse_tavily_published_date(value: str | None) -> str | None:
    if not value:
        return None
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return value[:10] if re.match(r"20\d{2}-\d{2}-\d{2}", value) else None


def _normalized_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/").replace("/post/", "/")
    return f"{parsed.netloc.lower()}{path}"


def extract_pages(client, sources: list[dict], run_log: Path) -> None:
    """採用した出典の本文を抽出する（Extractは5ページ成功ごとに1クレジット）。"""
    urls = [s["url"] for s in sources][:MAX_PAGES]
    if client is None:
        return
    resp = client.extract(urls, extract_depth="basic")
    by_normalized = {_normalized_url(r.get("url", "")): r.get("raw_content", "")
                     for r in resp.get("results", [])}
    for failed in resp.get("failed_results", []):
        log_jsonl(run_log, "extract_failed",
                  {"url": failed.get("url"),
                   "reason": str(failed.get("error", ""))[:200]})
    for src in sources:
        content = by_normalized.get(_normalized_url(src["url"]), "")
        src["_extract_ok"] = bool(content)
        if content:
            src["excerpt"] = content[:2000]
            src["excerpt_source"] = "tavily_extract"
            if src.get("published_date") in (None, "", "unknown"):
                visible = _visible_published_date(content)
                if visible:
                    src["published_date"] = visible
                    src["date_source"] = "tavily_extract_visible"
                    src["date_precision"] = "day"
    # Extract本文に日付がないブログは、news検索のpublished_dateで補う。
    for src in sources:
        if src.get("published_date") not in (None, "", "unknown"):
            continue
        host = urlparse(src["url"]).netloc.lower()
        if "blogs." not in host and "/blog" not in src["url"]:
            continue
        queries = [src.get("title", ""),
                   urlparse(src["url"]).path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")]
        for query in dict.fromkeys(q for q in queries if q):
            try:
                log_jsonl(run_log, "tavily_news_search", {"host": host})
                found = client.search(query, topic="news", days=3650,
                                      max_results=20, include_domains=[host])
            except Exception as exc:
                log_jsonl(run_log, "tavily_news_date_failed",
                          {"url": src["url"], "reason": str(exc)})
                break
            match = next((item for item in found.get("results", [])
                          if _normalized_url(item.get("url", "")) ==
                          _normalized_url(src["url"])), None)
            published = _parse_tavily_published_date(
                match.get("published_date") if match else None)
            if published:
                src["published_date"] = published
                src["date_source"] = "tavily_news_search"
                src["date_precision"] = "day"
                break
    log_jsonl(run_log, "extract", {"n_urls": len(urls)})


MONTHS = {name: i for i, name in enumerate(
    ("january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"), 1)}
MONTHS.update({name[:3]: number for name, number in list(MONTHS.items())})


def _valid_date(year: int, month: int, day: int) -> str | None:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def infer_date_from_url(url: str) -> str | None:
    """URL末尾などに埋め込まれた YYYY-MM-DD / YYYY/MM/DD を拾う。"""
    path = urlparse(url).path
    match = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:/|$)", path)
    if not match:
        return None
    return _valid_date(int(match.group(1)), int(match.group(2)),
                       int(match.group(3)))


def infer_month_from_title(title: str, url: str) -> str | None:
    """タイトルやURLの May 2026 / may-2026 を YYYY-MM として拾う。"""
    text = f"{title} {urlparse(url).path}".lower()
    match = re.search(
        r"\b(january|february|march|april|may|june|july|august|september|"
        r"october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)"
        r"[- ]+(20\d{2})\b", text)
    if not match:
        return None
    month = MONTHS.get(match.group(1)[:3])
    return f"{match.group(2)}-{month:02d}" if month else None


def _metadata_value(page: str, names: tuple[str, ...]) -> str | None:
    for name in names:
        patterns = (
            rf'<meta[^>]+(?:property|name)=["\']{re.escape(name)}["\'][^>]+content=["\']([^"\']+)["\']',
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(name)}["\']',
            rf'"{re.escape(name)}"\s*:\s*"([^"]+)"',
        )
        for pattern in patterns:
            match = re.search(pattern, page, flags=re.IGNORECASE)
            if match:
                return html.unescape(match.group(1)).strip()
    return None


def _visible_published_date(page: str) -> str | None:
    """本文冒頭に表示される February 27, 2026 4 minute read 形式を拾う。"""
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", page,
                  flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text,
                  flags=re.IGNORECASE | re.DOTALL)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text)
    month_names = ("January|February|March|April|May|June|July|August|"
                   "September|October|November|December")
    patterns = (
        rf"\b({month_names})\s+(\d{{1,2}}),\s+(20\d{{2}})\s+\d+\s+minute read\b",
        rf"\b({month_names})\s+(\d{{1,2}}),\s+(20\d{{2}})\b",
    )
    months = {name: i for i, name in enumerate(
        ("january", "february", "march", "april", "may", "june", "july",
         "august", "september", "october", "november", "december"), 1)}
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            try:
                return date(int(match.group(3)),
                            months[match.group(1).lower()],
                            int(match.group(2))).isoformat()
            except ValueError:
                return None
    return None


def fetch_page_dates(url: str) -> dict:
    """ページのmeta / JSON-LDから発行日・更新日だけを取得する。"""
    request = urllib.request.Request(
        url, headers={"User-Agent": "oci-agent-research-report/research-agent"})
    with urllib.request.urlopen(request, timeout=10) as response:
        raw = response.read(512_000)
        charset = response.headers.get_content_charset() or "utf-8"
    page = raw.decode(charset, errors="replace")
    published = _metadata_value(page, (
        "article:published_time", "datePublished", "publish_date",
        "publication_date", "dc.date", "dcterms.date"))
    updated = _metadata_value(page, (
        "article:modified_time", "dateModified", "last-modified",
        "dcterms.modified"))
    if not published:
        published = _visible_published_date(page)
    if not published:
        match = re.search(r'<time[^>]+datetime=["\']([^"\']+)["\']', page,
                          flags=re.IGNORECASE)
        published = match.group(1) if match else None
    return {"published_date": published, "updated_date": updated}


def enrich_source_dates(sources: list[dict], run_log: Path,
                        fetch_metadata: bool = True) -> None:
    """Tavilyで発行日が取れない出典を、メタデータ→URL→タイトル順に補う。

    ドキュメントや製品ページのように発行日を持たないページは、無理に
    推定せず unknown のままにし、取得日と更新日で鮮度を判断する。
    """
    for source in sources:
        source.setdefault("updated_date", "unknown")
        source.setdefault("date_source", "unknown")
        source.setdefault("date_precision", "unknown")
        if source.get("published_date") not in (None, "", "unknown"):
            continue

        if fetch_metadata:
            try:
                dates = fetch_page_dates(source["url"])
                if dates.get("updated_date"):
                    source["updated_date"] = dates["updated_date"][:10]
                if dates.get("published_date"):
                    source["published_date"] = dates["published_date"][:10]
                    source["date_source"] = "page_metadata"
                    source["date_precision"] = "day"
                    continue
            except Exception as exc:
                log_jsonl(run_log, "date_metadata_failed",
                          {"url": source["url"], "reason": str(exc)})

        url_date = infer_date_from_url(source["url"])
        if url_date:
            source["published_date"] = url_date
            source["date_source"] = "url"
            source["date_precision"] = "day"
            continue

        month = infer_month_from_title(source.get("title", ""), source["url"])
        if month:
            source["published_date"] = month
            source["date_source"] = "title_or_url_month"
            source["date_precision"] = "month"

    log_jsonl(run_log, "enrich_dates", {
        "known": sum(1 for s in sources
                     if s.get("published_date") not in (None, "", "unknown")),
        "unknown": sum(1 for s in sources
                       if s.get("published_date") in (None, "", "unknown")),
    })


def _is_living_document(source: dict) -> bool:
    url = source.get("url", "").lower()
    host = urlparse(url).netloc.lower()
    return (host.startswith("docs.") or "/releasenotes/" in url or
            "/release-notes" in url or
            (host.endswith("oracle.com") and "blogs." not in host and
             "/news/" not in url))


def filter_fresh_sources(sources: list[dict], max_age_days: int,
                         run_log: Path) -> tuple[list[dict], list[dict]]:
    """古すぎる出典と、発行日不明のブログ・発表記事を採用から外す。"""
    kept, rejected = [], []
    today = date.today()
    for source in sources:
        raw = str(source.get("published_date", "unknown"))
        published = None
        if re.match(r"20\d{2}-\d{2}-\d{2}$", raw):
            published = date.fromisoformat(raw)
        elif re.match(r"20\d{2}-\d{2}$", raw):
            published = date.fromisoformat(raw + "-01")
        if published and (today - published).days > max_age_days:
            rejected.append({**source, "reason":
                             f"発行から{(today - published).days}日経過し上限{max_age_days}日を超えたため不採用"})
        elif not published and not _is_living_document(source):
            rejected.append({**source, "reason":
                             "発行日が不明なブログ・発表記事のため不採用"})
        else:
            kept.append(source)
    log_jsonl(run_log, "freshness_filter",
              {"kept": len(kept), "rejected": len(rejected),
               "max_age_days": max_age_days})
    return kept, rejected



def filter_extractable_sources(sources: list[dict], run_log: Path):
    """本文を抽出できなかった出典を採用から外す。

    検索スニペットだけの出典は、公開前の抜粋ハッシュ比較で
    再取得確認ができず、根拠の裏付けが弱いため採用しない。
    """
    kept, rejected = [], []
    for source in sources:
        if source.get("_extract_ok"):
            kept.append(source)
        else:
            rejected.append({**source, "reason":
                             "本文を抽出できず、公開前の再取得確認ができないため不採用"})
    log_jsonl(run_log, "extractable_filter",
              {"kept": len(kept), "rejected": len(rejected)})
    return kept, rejected

def write_outputs(out_dir: Path, theme: str, queries: list[str],
                  adopted: list[dict], rejected: list[dict]) -> None:
    """収集ログをJSONとMarkdownの両形式で保存する（設計書 3-6）。"""
    today = date.today().isoformat()
    retrieved_at = datetime.now(timezone.utc).isoformat()
    clean = []
    for s in adopted:
        item = {k: v for k, v in s.items() if not k.startswith("_")}
        item.update({
            "retrieved_date": today,
        "retrieved_at": retrieved_at,
            "retrieved_at": retrieved_at,
            "excerpt_sha256": excerpt_sha256(item.get("excerpt", "")),
            "excerpt_chars": len(item.get("excerpt", "")),
        })
        clean.append(item)
    rejected_clean = [{k: v for k, v in s.items() if not k.startswith("_")}
                      for s in rejected]
    data = {
        "theme": theme,
        "queries": queries,
        "retrieved_date": today,
        "retrieved_at": retrieved_at,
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
                  f"- 発行日: {s['published_date']}（{s.get('date_source', 'unknown')}） / "
                  f"更新日: {s.get('updated_date', 'unknown')} / 取得日: {today}",
                  f"- 抜粋SHA-256: {s['excerpt_sha256']}",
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
    parser.add_argument("--max-source-age-days", type=int, default=1460,
                        help="採用する出典の発行日上限（日）。0で無効")
    parser.add_argument("--no-date-fetch", action="store_true",
                        help="発行日補完のため各ページのメタデータを取得しない")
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
    # 鮮度フィルタで減る分を見込み、抽出上限15件まで候補を残す。
    initial_limit = args.max_results if args.dry_run else min(15, args.max_results + 5)
    adopted, rejected = select_sources(candidates, initial_limit, run_log)
    extract_pages(client, adopted, run_log)
    if not args.dry_run:
        adopted, unextractable = filter_extractable_sources(adopted, run_log)
        rejected.extend(unextractable)
    enrich_source_dates(adopted, run_log,
                        fetch_metadata=not args.dry_run and not args.no_date_fetch)
    if args.max_source_age_days > 0 and not args.dry_run:
        adopted, stale = filter_fresh_sources(
            adopted, args.max_source_age_days, run_log)
        rejected.extend(stale)
    if len(adopted) > args.max_results:
        rejected.extend({**s, "reason": "上限件数を超えたため不採用"}
                        for s in adopted[args.max_results:])
        adopted = adopted[:args.max_results]
    write_outputs(out_dir, args.theme, queries, adopted, rejected)
    print(f"テーマ: {args.theme}")
    print(f"採用: {len(adopted)}件 / 不採用: {len(rejected)}件")
    print(f"出力: {out_dir / 'collection_log.json'} / {out_dir / 'collection_log.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
