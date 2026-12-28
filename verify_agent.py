#!/usr/bin/env python3
"""第4週：検証エージェント（たたき台）

第2週 collection_log.json、第3週 notes.json / report.md を入力し、
出典・要点・レポート参照の問題を verification.json / verification.md に出す。

使い方:
    python verify_agent.py \
      --collection ./out/collection_log.json \
      --notes ./out/week3-llm/notes.json \
      --report ./out/week3-llm/report.md \
      --out-dir ./out/week4

OCI_USE_LLM=1 の場合は、主張と根拠抜粋の意味的な一致を
OCI Generative AIで1回だけ確認する。失敗しても決定的チェックは残る。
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
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

OCI_GENAI_ENDPOINT = "https://inference.generativeai.ap-osaka-1.oci.oraclecloud.com"
LLM_MAX_TOKENS = 4096
LLM_TEMPERATURE = 0.0
LLM_REASONING_EFFORT = "NONE"
MAX_LLM_POINTS = 20


def log_jsonl(path: Path, step: str, payload: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"step": step, **payload}, ensure_ascii=False) + "\n")


def issue(severity: str, code: str, message: str, **context) -> dict:
    return {"severity": severity, "code": code, "message": message, **context}


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()



def excerpt_sha256(text: str) -> str:
    """調査エージェントと同じ正規化で抜粋ハッシュを作る。"""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()

def parse_date(value: str) -> date | None:
    value = (value or "").strip()
    if not value or value.lower() == "unknown":
        return None
    # ISO形式や日付時刻の先頭部分を優先する。
    match = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", value)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    match = re.fullmatch(r"(20\d{2})-(\d{1,2})", value)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), 1)
        except ValueError:
            return None
    match = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", value)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def date_hints(source: dict) -> list[str]:
    """発行日不明の出典について、タイトル・抜粋内の日付候補を拾う。"""
    text = f"{source.get('title', '')}\n{source.get('excerpt', '')[:2000]}"
    hints = []
    patterns = [
        r"20\d{2}[-/]\d{1,2}[-/]\d{1,2}",
        r"20\d{2}年\d{1,2}月\d{1,2}日",
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}, 20\d{2}",
        r"\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* 20\d{2}",
    ]
    for pattern in patterns:
        hints.extend(re.findall(pattern, text))
    # 年だけの表記は弱い候補として最後に拾う。
    hints.extend(re.findall(r"\b20\d{2}\b", text))
    result = []
    for hint in hints:
        if hint not in result:
            result.append(hint)
    return result[:3]


def infer_published_date(source: dict) -> tuple[str, str]:
    """旧形式の収集ログでも、URL末尾の日付とタイトルの年月を補う。"""
    raw = str(source.get("published_date", "unknown")).strip()
    if raw and raw.lower() != "unknown":
        return raw, str(source.get("date_source", "recorded"))

    match = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:/|$)",
                      urlparse(source.get("url", "")).path)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)),
                        int(match.group(3))).isoformat(), "url"
        except ValueError:
            pass

    months = {name: i for i, name in enumerate(
        ("january", "february", "march", "april", "may", "june", "july",
         "august", "september", "october", "november", "december"), 1)}
    text = f"{source.get('title', '')} {urlparse(source.get('url', '')).path}".lower()
    match = re.search(
        r"\b(january|february|march|april|may|june|july|august|september|"
        r"october|november|december)[- ]+(20\d{2})\b", text)
    if match:
        return f"{match.group(2)}-{months[match.group(1)]:02d}", "title_or_url_month"
    return "unknown", "unknown"


def is_living_document(source: dict) -> bool:
    """発行日ではなく更新日・取得日で鮮度を見るページか。"""
    parsed = urlparse(source.get("url", ""))
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    return (
        host == "docs.oracle.com"
        or "/releasenotes/" in path
        or (host.endswith("oracle.com") and "/news/" not in path
            and "blogs.oracle.com" not in host)
    )


def load_inputs(collection_path: Path, notes_path: Path, report_path: Path):
    collection = json.loads(collection_path.read_text(encoding="utf-8"))
    notes = json.loads(notes_path.read_text(encoding="utf-8"))
    report = report_path.read_text(encoding="utf-8")

    sources = []
    for i, source in enumerate(collection.get("sources", []), 1):
        sources.append({
            "source_id": f"S{i}",
            "title": source.get("title", ""),
            "url": source.get("url", ""),
            "publisher": source.get("publisher", ""),
            "published_date": source.get("published_date", "unknown"),
            "updated_date": source.get("updated_date", "unknown"),
            "retrieved_date": source.get("retrieved_date",
                                         collection.get("retrieved_date", "unknown")),
            "date_source": source.get("date_source", "unknown"),
            "date_precision": source.get("date_precision", "unknown"),
            "source_type": source.get("source_type", "other"),
            "excerpt": source.get("excerpt", ""),
            "retrieved_at": source.get("retrieved_at",
                                        collection.get("retrieved_at", "unknown")),
            "excerpt_sha256": source.get("excerpt_sha256", ""),
            "excerpt_chars": source.get("excerpt_chars"),
        })
    return collection, notes, report, sources


def check_sources(sources: list[dict], today: date,
                  stale_warn_days: int, stale_error_days: int) -> list[dict]:
    issues = []
    if not sources:
        return [issue("error", "no_sources", "採用出典が0件です")]

    urls = [s["url"] for s in sources if s["url"]]
    for url, count in Counter(urls).items():
        if count > 1:
            issues.append(issue("warning", "duplicate_url",
                                f"同じURLが{count}件あります", url=url))

    for source in sources:
        sid = source["source_id"]
        for field, label in (("title", "タイトル"), ("url", "URL"),
                             ("publisher", "発行元")):
            if not str(source.get(field, "")).strip():
                issues.append(issue("error", "missing_source_field",
                                    f"{sid} の{label}が空です", source_id=sid))

        parsed = urlparse(source["url"])
        if source["url"] and parsed.scheme not in ("http", "https"):
            issues.append(issue("error", "invalid_url",
                                f"{sid} のURL形式が不正です", source_id=sid,
                                url=source["url"]))

        raw_date, date_source = infer_published_date(source)
        published = parse_date(raw_date)
        if raw_date.lower() == "unknown" or not raw_date:
            updated = parse_date(str(source.get("updated_date", "unknown")))
            retrieved = parse_date(str(source.get("retrieved_date", "unknown")))
            if is_living_document(source) and (updated or retrieved):
                basis = updated or retrieved
                label = "更新日" if updated else "取得日"
                issues.append(issue(
                    "info", "living_document_date",
                    f"{sid} は継続更新ページのため、発行日ではなく{label} "
                    f"{basis.isoformat()} で鮮度を確認します",
                    source_id=sid, date_basis=label,
                    basis_date=basis.isoformat()))
            elif updated:
                issues.append(issue(
                    "info", "updated_date_only",
                    f"{sid} は発行日不明ですが、更新日 {updated.isoformat()} があります",
                    source_id=sid, updated_date=updated.isoformat()))
            else:
                hints = date_hints(source)
                message = f"{sid} の発行日が不明です"
                if hints:
                    message += f"（日付候補: {', '.join(hints)}）"
                issues.append(issue("warning", "unknown_published_date", message,
                                    source_id=sid, date_hints=hints))
        elif published is None:
            issues.append(issue("warning", "unparseable_published_date",
                                f"{sid} の発行日を日付として読めません: {raw_date}",
                                source_id=sid, published_date=raw_date))
        elif published > today:
            issues.append(issue("error", "future_published_date",
                                f"{sid} の発行日が未来です: {published.isoformat()}",
                                source_id=sid, published_date=published.isoformat()))
        else:
            age_days = (today - published).days
            if age_days >= stale_error_days:
                issues.append(issue(
                    "error", "very_stale_source",
                    f"{sid} は発行から{age_days}日経過しています: {raw_date}（{date_source}）",
                    source_id=sid, published_date=raw_date,
                    date_source=date_source, age_days=age_days))
            elif age_days >= stale_warn_days:
                issues.append(issue(
                    "warning", "stale_source",
                    f"{sid} は発行から{age_days}日経過しています: {raw_date}（{date_source}）",
                    source_id=sid, published_date=raw_date,
                    date_source=date_source, age_days=age_days))
    return issues


def check_notes(notes: dict, sources: list[dict]) -> list[dict]:
    issues = []
    source_by_id = {s["source_id"]: s for s in sources}
    note_source_ids = [s.get("source_id") for s in notes.get("sources", [])]
    expected_ids = [s["source_id"] for s in sources]
    if note_source_ids != expected_ids:
        issues.append(issue(
            "error", "source_id_mismatch",
            "notes.json の出典IDが collection_log.json の採用順と一致しません",
            expected=expected_ids, actual=note_source_ids))

    points = notes.get("points", [])
    if not points:
        issues.append(issue("error", "no_points", "要点が0件です"))
        return issues

    claims = [normalize_text(p.get("claim", "")) for p in points]
    for claim, count in Counter(c for c in claims if c).items():
        if count > 1:
            issues.append(issue("warning", "duplicate_claim",
                                f"同じ主張が{count}件あります", claim=claim[:200]))

    for point in points:
        pid = point.get("point_id", "(no-id)")
        claim = str(point.get("claim", "")).strip()
        basis = str(point.get("basis_excerpt", "")).strip()
        source_ids = point.get("source_ids", [])

        if not claim:
            issues.append(issue("error", "empty_claim",
                                f"{pid} の主張が空です", point_id=pid))
        if not basis:
            issues.append(issue("error", "empty_basis",
                                f"{pid} の根拠抜粋が空です", point_id=pid))
        if not source_ids:
            issues.append(issue("error", "missing_source_ids",
                                f"{pid} に出典IDがありません", point_id=pid))
            continue

        valid_sources = []
        for sid in source_ids:
            if sid not in source_by_id:
                issues.append(issue("error", "unknown_source_id",
                                    f"{pid} が存在しない出典 {sid} を参照しています",
                                    point_id=pid, source_id=sid))
            else:
                valid_sources.append(source_by_id[sid])

        if basis and valid_sources:
            normalized_basis = normalize_text(basis)
            if not any(normalized_basis in normalize_text(s.get("excerpt", ""))
                       for s in valid_sources):
                issues.append(issue(
                    "error", "basis_not_in_excerpt",
                    f"{pid} の根拠抜粋が、対応する出典の元抜粋に含まれていません",
                    point_id=pid, source_ids=source_ids))
    return issues


def check_report(report: str, sources: list[dict]) -> list[dict]:
    issues = []
    valid_ids = {s["source_id"] for s in sources}
    parts = re.split(r"^##\s*出典一覧\s*$", report, flags=re.MULTILINE)
    body = parts[0]
    source_list = parts[1] if len(parts) > 1 else ""

    if not source_list.strip():
        issues.append(issue("error", "missing_source_list",
                            "レポートに出典一覧がありません"))

    refs = re.findall(r"\[(S\d+)\]", body)
    invalid_refs = sorted(set(refs) - valid_ids)
    for sid in invalid_refs:
        issues.append(issue("error", "invalid_report_ref",
                            f"レポートが存在しない出典 [{sid}] を参照しています",
                            source_id=sid))

    for line_no, line in enumerate(body.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("- ") and not re.search(r"\[S\d+\]", stripped):
            issues.append(issue(
                "warning", "bullet_without_ref",
                f"レポート{line_no}行目の箇条書きに出典参照がありません",
                line=line_no, text=stripped[:200]))

    listed_refs = set(re.findall(r"\[(S\d+)\]", source_list))
    for sid in sorted(set(refs) & valid_ids):
        if sid not in listed_refs:
            issues.append(issue("error", "cited_source_not_listed",
                                f"引用された [{sid}] が出典一覧にありません",
                                source_id=sid))

    unused = sorted(valid_ids - set(refs))
    if unused:
        issues.append(issue("info", "unused_sources",
                            f"採用されたが引用されていない出典: {', '.join(unused)}",
                            source_ids=unused))
    return issues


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
    path = parsed.path.rstrip("/")
    path = path.replace("/post/", "/")
    return f"{parsed.netloc.lower()}{path}"


def _fetch_dates_with_tavily(sources: list[dict], run_log: Path) -> None:
    """直接取得できないページをTavily Extractの本文冒頭から補う。"""
    targets = [s for s in sources
               if str(s.get("published_date", "unknown")).lower() == "unknown"]
    if not targets or not os.environ.get("TAVILY_API_KEY"):
        return
    try:
        from tavily import TavilyClient
        client = TavilyClient(api_key=os.environ["TAVILY_API_KEY"])
        response = client.extract([s["url"] for s in targets],
                                  extract_depth="basic")
    except Exception as exc:
        log_jsonl(run_log, "tavily_date_failed", {"reason": str(exc)})
        return
    by_url = {r.get("url"): r.get("raw_content", "")
              for r in response.get("results", [])}
    for source in targets:
        visible = _visible_published_date(by_url.get(source["url"], ""))
        if visible:
            source["published_date"] = visible
            source["date_source"] = "tavily_extract_visible"
            source["date_precision"] = "day"
    # Extract本文に日付がないブログは、news検索のpublished_dateで補う。
    # URLが一致した結果だけを採用し、似た記事の日付は使わない。
    for source in targets:
        if str(source.get("published_date", "unknown")).lower() != "unknown":
            continue
        host = urlparse(source["url"]).netloc.lower()
        if "blogs." not in host and "/blog" not in source["url"]:
            continue
        queries = [source.get("title", ""),
                   urlparse(source["url"]).path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")]
        for query in dict.fromkeys(q for q in queries if q):
            try:
                log_jsonl(run_log, "tavily_news_search", {"host": host})
                found = client.search(query, topic="news", days=3650,
                                      max_results=20,
                                      include_domains=[host])
            except Exception as exc:
                log_jsonl(run_log, "tavily_news_date_failed",
                          {"source_id": source.get("source_id"),
                           "reason": str(exc)})
                break
            match = next((item for item in found.get("results", [])
                          if _normalized_url(item.get("url", "")) ==
                          _normalized_url(source["url"])), None)
            published = _parse_tavily_published_date(
                match.get("published_date") if match else None)
            if published:
                source["published_date"] = published
                source["date_source"] = "tavily_news_search"
                source["date_precision"] = "day"
                break
    log_jsonl(run_log, "tavily_fetch_dates", {"n_sources": len(targets)})


def fetch_source_dates(sources: list[dict], run_log: Path) -> None:
    """旧形式の収集ログ向けに、ページmeta / JSON-LDから日付を補う。"""
    for source in sources:
        if str(source.get("published_date", "unknown")).lower() != "unknown":
            continue
        request = urllib.request.Request(
            source["url"],
            headers={"User-Agent": "oci-agent-research-report/verify-agent"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read(512_000)
                charset = response.headers.get_content_charset() or "utf-8"
            page = raw.decode(charset, errors="replace")
        except Exception as exc:
            log_jsonl(run_log, "date_metadata_failed",
                      {"source_id": source["source_id"], "reason": str(exc)})
            continue
        published = _metadata_value(page, (
            "article:published_time", "datePublished", "publish_date",
            "publication_date", "dc.date", "dcterms.date"))
        updated = _metadata_value(page, (
            "article:modified_time", "dateModified", "last-modified",
            "dcterms.modified"))
        if not published:
            published = _visible_published_date(page)
        if updated:
            source["updated_date"] = updated[:10]
        if published:
            source["published_date"] = published[:10]
            source["date_source"] = "page_metadata"
            source["date_precision"] = "day"
    _fetch_dates_with_tavily(sources, run_log)
    log_jsonl(run_log, "fetch_dates", {"n_sources": len(sources)})



def _refetch_excerpts(sources: list[dict], run_log: Path) -> dict[str, str]:
    """Tavily Extractで出典本文を再取得する。調査時と同じbasic抽出を使う。

    返ってきたURLの末尾スラッシュ等の揺れで取りこぼさないよう、
    正規化URLで対応付ける。basicで取れなかった分だけadvancedで1回再試行する。
    """
    if not os.environ.get("TAVILY_API_KEY"):
        log_jsonl(run_log, "excerpt_refetch_skipped", {"reason": "TAVILY_API_KEY未設定"})
        return {}
    try:
        from tavily import TavilyClient
        client = TavilyClient(api_key=os.environ["TAVILY_API_KEY"])
    except Exception as exc:
        log_jsonl(run_log, "excerpt_refetch_failed", {"reason": str(exc)})
        return {}

    def extract(urls: list[str], depth: str) -> dict[str, str]:
        response = client.extract(urls, extract_depth=depth)
        log_jsonl(run_log, "tavily_extract_excerpt_check",
                  {"n_sources": len(urls), "depth": depth})
        for failed in response.get("failed_results", []):
            log_jsonl(run_log, "excerpt_refetch_url_failed",
                      {"url": failed.get("url"), "depth": depth,
                       "reason": str(failed.get("error", ""))[:200]})
        by_normalized = {_normalized_url(r.get("url", "")): r.get("raw_content", "")
                         for r in response.get("results", [])}
        return {url: by_normalized.get(_normalized_url(url), "") for url in urls}

    urls = [s["url"] for s in sources if s["url"]]
    try:
        found = extract(urls, "basic")
        missing = [url for url in urls if not found.get(url)]
        if missing:
            found.update({url: text for url, text in
                          extract(missing, "advanced").items() if text})
    except Exception as exc:
        log_jsonl(run_log, "excerpt_refetch_failed", {"reason": str(exc)})
        return {}
    return {url: text for url, text in found.items() if text}

def check_excerpt_changes(sources: list[dict], notes: dict,
                          refetched: dict[str, str]) -> list[dict]:
    """保存した抜粋ハッシュと再取得本文を比べ、根拠が残っているか見る。

    ハッシュが変わっても根拠抜粋が本文に残っていれば情報扱い。
    根拠抜粋が見つからなくなった場合だけ警告にする。
    """
    issues = []
    basis_by_source: dict[str, list[tuple[str, str]]] = {}
    for point in notes.get("points", []):
        for sid in point.get("source_ids", []):
            basis_by_source.setdefault(sid, []).append(
                (point.get("point_id", "(no-id)"),
                 str(point.get("basis_excerpt", ""))))
    for source in sources:
        sid = source["source_id"]
        stored_hash = str(source.get("excerpt_sha256", "")).strip()
        if not stored_hash:
            issues.append(issue(
                "info", "excerpt_hash_missing",
                f"{sid} は旧形式のため抜粋ハッシュがなく、変更確認を省略しました",
                source_id=sid))
            continue
        if excerpt_sha256(source.get("excerpt", "")) != stored_hash:
            issues.append(issue(
                "error", "excerpt_hash_mismatch",
                f"{sid} の保存抜粋が記録済みハッシュと一致しません",
                source_id=sid))
            continue
        content = refetched.get(source["url"], "")
        if not content:
            issues.append(issue(
                "warning", "excerpt_change_unchecked",
                f"{sid} の本文を再取得できず、変更確認ができませんでした",
                source_id=sid, url=source["url"]))
            continue
        if excerpt_sha256(content[:2000]) == stored_hash:
            continue
        missing = [pid for pid, basis in basis_by_source.get(sid, [])
                   if basis and normalize_text(basis) not in normalize_text(content)]
        if missing:
            issues.append(issue(
                "warning", "basis_no_longer_in_source",
                f"{sid} の本文が取得時から変わり、根拠抜粋が見つからない要点があります: "
                f"{', '.join(missing)}",
                source_id=sid, point_ids=missing,
                retrieved_at=source.get("retrieved_at", "unknown")))
        else:
            issues.append(issue(
                "info", "excerpt_changed_basis_intact",
                f"{sid} の本文は取得時から変わっていますが、根拠抜粋は残っています",
                source_id=sid,
                retrieved_at=source.get("retrieved_at", "unknown")))
    return issues


def check_urls(sources: list[dict], timeout: float = 10.0) -> list[dict]:
    issues = []
    for source in sources:
        sid = source["source_id"]
        url = source["url"]
        if not url:
            continue
        request = urllib.request.Request(
            url, method="GET",
            headers={"User-Agent": "oci-agent-research-report/verify-agent"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
        except Exception as exc:
            issues.append(issue("warning", "url_unreachable",
                                f"{sid} のURLへ接続できませんでした: {exc}",
                                source_id=sid, url=url))
            continue

        if 200 <= status < 400:
            continue
        if status in (401, 403, 429):
            issues.append(issue(
                "warning", "url_access_limited",
                f"{sid} のURLはHTTP {status}でした（bot制限の可能性）",
                source_id=sid, url=url, status=status))
        else:
            issues.append(issue(
                "warning", "url_http_error",
                f"{sid} のURLはHTTP {status}でした",
                source_id=sid, url=url, status=status))
    return issues


def make_oci_llm():
    """OCI Generative AI（大阪）への呼び出し関数を返す。"""
    import oci

    config = oci.config.from_file(
        os.environ.get("OCI_CONFIG_FILE", "~/.oci/config"),
        os.environ.get("OCI_PROFILE", "DEFAULT"))
    compartment_id = os.environ["OCI_GENAI_COMPARTMENT_ID"]
    model_id = os.environ["OCI_GENAI_MODEL_ID"]
    client = oci.generative_ai_inference.GenerativeAiInferenceClient(
        config, service_endpoint=OCI_GENAI_ENDPOINT)

    def call(prompt: str, max_tokens: int) -> str:
        chat_details = oci.generative_ai_inference.models.ChatDetails(
            compartment_id=compartment_id,
            serving_mode=oci.generative_ai_inference.models.OnDemandServingMode(
                model_id=model_id),
            chat_request=oci.generative_ai_inference.models.GenericChatRequest(
                api_format=oci.generative_ai_inference.models.BaseChatRequest.API_FORMAT_GENERIC,
                messages=[oci.generative_ai_inference.models.Message(
                    role="USER",
                    content=[oci.generative_ai_inference.models.TextContent(text=prompt)])],
                max_tokens=max_tokens,
                temperature=LLM_TEMPERATURE,
                reasoning_effort=LLM_REASONING_EFFORT,
            ),
        )
        resp = client.chat(chat_details)
        choices = resp.data.chat_response.choices or []
        if not choices:
            raise RuntimeError("LLM応答にchoicesがありません")
        choice = choices[0]
        message = getattr(choice, "message", None)
        contents = getattr(message, "content", None) or []
        text = "".join(getattr(c, "text", "") or "" for c in contents).strip()
        if not text:
            finish_reason = getattr(choice, "finish_reason", "unknown")
            raise RuntimeError(f"LLM応答本文が空です (finish_reason={finish_reason})")
        return text

    return call


def check_with_llm(notes: dict, sources: list[dict], call_llm) -> tuple[list[dict], list[dict]]:
    source_by_id = {s["source_id"]: s for s in sources}
    points = notes.get("points", [])[:MAX_LLM_POINTS]
    payload = []
    for point in points:
        source_meta = []
        for sid in point.get("source_ids", []):
            source = source_by_id.get(sid, {})
            source_meta.append({
                "source_id": sid,
                "title": source.get("title", ""),
                "published_date": source.get("published_date", "unknown"),
            })
        payload.append({
            "point_id": point.get("point_id", ""),
            "claim": point.get("claim", ""),
            "basis_excerpt": point.get("basis_excerpt", ""),
            "sources": source_meta,
        })

    prompt = (
        "あなたは検証担当です。各要点について、主張が根拠抜粋で裏付けられるか判定してください。\n"
        "根拠抜粋に書かれていない事実を補ってはいけません。\n"
        "判定は supported / partial / unsupported / contradiction のいずれかです。\n"
        "partial は一部だけ裏付けられる、または主張が根拠より強い場合です。\n"
        "contradiction は別の要点と矛盾する場合です。\n"
        "出力はJSON配列のみ。各要素は "
        "{\"point_id\": \"P1\", \"verdict\": \"supported\", \"reason\": \"短い理由\", "
        "\"conflicts_with\": []} の形にしてください。\n\n"
        f"要点:\n{json.dumps(payload, ensure_ascii=False)}"
    )
    raw = call_llm(prompt, LLM_MAX_TOKENS)
    match = re.search(r"\[.*\]", raw, flags=re.DOTALL)
    verdicts = json.loads(match.group(0) if match else raw)

    issues = []
    known_point_ids = {p.get("point_id") for p in points}
    seen = set()
    for verdict in verdicts:
        pid = str(verdict.get("point_id", ""))
        result = str(verdict.get("verdict", "")).strip().lower()
        reason = str(verdict.get("reason", "")).strip()
        if pid not in known_point_ids:
            issues.append(issue("warning", "llm_unknown_point",
                                f"LLM検証が存在しない要点 {pid} を返しました",
                                point_id=pid))
            continue
        seen.add(pid)
        if result == "partial":
            issues.append(issue("warning", "llm_partial_support",
                                f"{pid} は根拠で一部しか裏付けられません: {reason}",
                                point_id=pid))
        elif result == "unsupported":
            issues.append(issue("error", "llm_unsupported",
                                f"{pid} は根拠抜粋で裏付けられません: {reason}",
                                point_id=pid))
        elif result == "contradiction":
            conflicts = verdict.get("conflicts_with", [])
            issues.append(issue("error", "llm_contradiction",
                                f"{pid} が他の要点と矛盾します: {reason}",
                                point_id=pid, conflicts_with=conflicts))
        elif result != "supported":
            issues.append(issue("warning", "llm_unknown_verdict",
                                f"{pid} のLLM判定を読めません: {result}",
                                point_id=pid))

    missing = sorted(known_point_ids - seen)
    if missing:
        issues.append(issue("warning", "llm_missing_verdicts",
                            f"LLM検証で判定が返らなかった要点: {', '.join(missing)}",
                            point_ids=missing))
    return issues, verdicts


def render_markdown(result: dict) -> str:
    counts = result["counts"]
    lines = [
        f"# 検証レポート：{result['theme']}",
        "",
        f"検証日：{result['verified_date']} / 総合判定：**{result['status']}**",
        "",
        f"- エラー：{counts['error']}件",
        f"- 警告：{counts['warning']}件",
        f"- 情報：{counts['info']}件",
        f"- 出典：{result['n_sources']}件",
        f"- 要点：{result['n_points']}件",
        f"- LLM意味チェック：{result['llm_check']}",
        "",
    ]
    labels = {"error": "エラー", "warning": "警告", "info": "情報"}
    for severity in ("error", "warning", "info"):
        items = [i for i in result["issues"] if i["severity"] == severity]
        lines += [f"## {labels[severity]}", ""]
        if items:
            lines += [f"- [{i['code']}] {i['message']}" for i in items]
        else:
            lines.append("- なし")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="検証エージェント（第4週）")
    parser.add_argument("--collection", required=True,
                        help="第2週 collection_log.json のパス")
    parser.add_argument("--notes", required=True, help="第3週 notes.json のパス")
    parser.add_argument("--report", required=True, help="第3週 report.md のパス")
    parser.add_argument("--out-dir", default="./out/week4")
    parser.add_argument("--stale-warn-days", type=int, default=730)
    parser.add_argument("--stale-error-days", type=int, default=1460)
    parser.add_argument("--check-excerpt-changes", action="store_true",
                        help="出典本文を再取得し、保存した抜粋ハッシュと比べる")
    parser.add_argument("--check-urls", action="store_true",
                        help="出典URLへ実際にアクセスして到達確認する")
    parser.add_argument("--fetch-dates", action="store_true",
                        help="発行日不明の出典について、ページのメタデータから日付を補う")
    parser.add_argument("--dry-run", action="store_true",
                        help="LLM意味チェックを行わない")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    run_log = out_dir / "run.jsonl"
    if run_log.exists():
        run_log.unlink()

    try:
        collection, notes, report, sources = load_inputs(
            Path(args.collection), Path(args.notes), Path(args.report))
    except Exception as exc:
        print(f"入力ファイルが読めませんでした: {exc}", file=sys.stderr)
        return 2

    theme = notes.get("theme") or collection.get("theme", "")
    today = date.today()
    if args.fetch_dates:
        fetch_source_dates(sources, run_log)
    issues = []
    issues += check_sources(sources, today, args.stale_warn_days,
                            args.stale_error_days)
    issues += check_notes(notes, sources)
    issues += check_report(report, sources)

    if args.check_excerpt_changes:
        issues += check_excerpt_changes(
            sources, notes, _refetch_excerpts(sources, run_log))

    if args.check_urls:
        issues += check_urls(sources)
        log_jsonl(run_log, "check_urls", {"n_sources": len(sources)})

    llm_check = "not_run"
    llm_verdicts = []
    use_llm = (not args.dry_run) and os.environ.get("OCI_USE_LLM") == "1"
    if use_llm:
        try:
            call_llm = make_oci_llm()
            llm_issues, llm_verdicts = check_with_llm(notes, sources, call_llm)
            issues += llm_issues
            llm_check = "completed"
            log_jsonl(run_log, "llm_check",
                      {"n_verdicts": len(llm_verdicts),
                       "n_issues": len(llm_issues)})
        except Exception as exc:
            llm_check = "fallback"
            log_jsonl(run_log, "fallback",
                      {"stage": "llm_check", "reason": str(exc)})
            issues.append(issue(
                "warning", "llm_check_fallback",
                f"LLM意味チェックに失敗したため、決定的チェックのみで判定しました: {exc}"))

    counts = Counter(i["severity"] for i in issues)
    counts = {severity: counts.get(severity, 0)
              for severity in ("error", "warning", "info")}
    status = "fail" if counts["error"] else "warn" if counts["warning"] else "pass"

    result = {
        "theme": theme,
        "verified_date": today.isoformat(),
        "status": status,
        "counts": counts,
        "n_sources": len(sources),
        "n_points": len(notes.get("points", [])),
        "llm_check": llm_check,
        "issues": issues,
        "llm_verdicts": llm_verdicts,
    }
    (out_dir / "verification.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "verification.md").write_text(
        render_markdown(result), encoding="utf-8")
    log_jsonl(run_log, "verify", {"status": status, **counts})

    print(f"テーマ: {theme}")
    print(f"総合判定: {status}（エラー {counts['error']}件 / "
          f"警告 {counts['warning']}件 / 情報 {counts['info']}件）")
    print(f"LLM意味チェック: {llm_check}")
    print(f"出力: {out_dir / 'verification.json'} / {out_dir / 'verification.md'}")
    return 1 if status == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main())
