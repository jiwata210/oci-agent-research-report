#!/usr/bin/env python3
"""第3週：要約・執筆エージェント（たたき台）

設計書「第3週-要約・執筆エージェント設計.md」の実装。
第2週の収集ログ（collection_log.json）を入力すると、
  要約エージェント: 出典IDに紐づく要点メモ（notes.json）を作る
  執筆エージェント: 要点メモから出典参照 [S1] 付きレポート（report.md）を書く
の2段を通す。要約は抜粋の範囲でのみ行い、出典にない内容は足さない。

使い方:
    python summarize_write_agent.py --input ./out/collection_log.json --out-dir ./out3
    python summarize_write_agent.py --input ./out/collection_log.json --out-dir ./out3 --dry-run

LLM（任意）:
    pip install oci
    ~/.oci/config にプロファイルを用意し、環境変数を設定する
      OCI_USE_LLM=1 / OCI_PROFILE（既定 DEFAULT）
      OCI_GENAI_COMPARTMENT_ID / OCI_GENAI_MODEL_ID（大阪リージョンのモデル）
    OCI_USE_LLM が未設定、またはLLM呼び出しに失敗した場合は
    テンプレート方式にフォールバックして処理を継続する（設計書 6）。

制約（設計書 7）:
    - 対象ソースは最大10件、要点は1ソース最大2件、LLM呼び出しは最大11回（要約=ソース数 + 執筆1回）
    - 抜粋は1ソース2,000字まで、執筆への入力は要点メモ12,000字まで
    - リトライはしない。失敗したらテンプレート方式で継続する
    - 各ステップの入出力をJSON Lines形式でログに残す
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

MAX_SOURCES = 10
MAX_POINTS_PER_SOURCE = 2
MAX_EXCERPT_CHARS = 2000
MAX_NOTES_CHARS = 12000
SUMMARY_MAX_TOKENS = 1024
WRITE_MAX_TOKENS = 4096
LLM_TEMPERATURE = 0.2
# Gemini 2.5 Flashのようなthinkingモデルでは、推論トークンがmax_tokensを
# 使い切って本文が空になることがある。要約・執筆では推論を止めて本文に使う。
LLM_REASONING_EFFORT = "NONE"
OCI_GENAI_ENDPOINT = "https://inference.generativeai.ap-osaka-1.oci.oraclecloud.com"


def log_jsonl(path: Path, step: str, payload: dict) -> None:
    """各ステップの入出力をJSON Linesで残す（設計書 9）。"""
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"step": step, **payload}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 要約エージェント

def _clean_excerpt_text(excerpt: str) -> str:
    """抜粋からMarkdownの見出し・リンク記法などを除き、本文だけにする。"""
    lines = []
    for raw_line in excerpt.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 見出し行は主張ではないため除く。見出ししかない場合は後段で拾う。
        if re.match(r"^#{1,6}\s+", line):
            continue
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)          # 画像
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)      # リンクは表示文だけ残す
        line = re.sub(r"<[^>]+>", " ", line)                      # HTMLタグ
        line = re.sub(r"^[-*+>]\s+", "", line)                    # 箇条書き・引用記号
        line = line.replace("**", "").replace("__", "").replace("`", "")
        if line:
            lines.append(line)
    text = " ".join(lines)
    if not text:
        # 本文がなく見出しだけの抜粋では、見出し記号を除いた文を使う。
        text = re.sub(r"^#{1,6}\s+", "", excerpt.strip(), flags=re.MULTILINE)
        text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def template_summarize(source: dict) -> list[dict]:
    """テンプレート要約（設計書 6）：抜粋の先頭文をそのまま主張とする。

    LLM未接続時の既定方式であり、LLM失敗時のfallbackでもある。
    Markdownの見出しやリンク記法は除き、本文の文だけを主張にする。
    """
    excerpt = (source.get("excerpt") or "").strip()
    if not excerpt:
        return []
    cleaned = _clean_excerpt_text(excerpt)
    if not cleaned:
        return []
    sentences = [s.strip() for s in re.split(r"(?<=。)|(?<=\. )", cleaned) if s.strip()]
    if not sentences:
        sentences = [cleaned]
    claim = sentences[0]
    if len(claim) < 80 and len(sentences) > 1:
        claim = f"{claim} {sentences[1]}".strip()
    basis = claim
    if len(claim) > 220:
        cut = claim[:220].rsplit(" ", 1)[0].rstrip(" ,;:") or claim[:220].rstrip()
        claim = cut + "…"
    return [{"claim": claim, "basis_excerpt": basis[:300]}]


def summarize_with_llm(theme: str, source: dict, call_llm) -> list[dict]:
    """OCI Generative AIで1ソースぶんを要約する（差し替えポイント経由）。

    応答はJSON配列を期待する。basis_excerpt が元の抜粋に含まれない主張は
    「出典にない内容の混入」として落とす（設計書 3.3 / 6）。
    """
    excerpt = (source.get("excerpt") or "")[:MAX_EXCERPT_CHARS]
    prompt = (
        "あなたは要約担当です。次の抜粋の範囲でのみ要点を抽出してください。\n"
        "抜粋に書かれていない事実・数値・固有名詞を足してはいけません。\n"
        "claimの主語・役割・目的・効果は、basis_excerptに明記された範囲だけにしてください。\n"
        "basis_excerptはclaim全体を裏付ける完全な文を選び、claimをbasisより広く言い換えないでください。\n"
        f"重要な要点を最大{MAX_POINTS_PER_SOURCE}件まで選んでください。\n"
        "出力はJSON配列のみ。各要素は {\"claim\": \"主張を1文で\", "
        "\"basis_excerpt\": \"根拠になった抜粋の一部\"} の形にしてください。\n"
        "読み取れる要点がない場合は空配列 [] を返してください。\n\n"
        f"テーマ: {theme}\n出典ID: {source['source_id']}\n抜粋:\n{excerpt}"
    )
    raw = call_llm(prompt, SUMMARY_MAX_TOKENS)
    # LLMが ```json フェンスや前置き文を付けても読めるように、JSON配列部分だけを取り出す
    match = re.search(r"\[.*\]", raw, flags=re.DOTALL)
    items = json.loads(match.group(0) if match else raw)
    points = []
    accepted = 0
    for item in items:
        if accepted >= MAX_POINTS_PER_SOURCE:
            break
        claim = str(item.get("claim", "")).strip()
        basis = str(item.get("basis_excerpt", "")).strip()
        if not claim or not basis:
            continue
        if basis not in excerpt:
            points.append({"_dropped": claim, "_reason": "basis_excerptが抜粋に含まれない"})
            continue
        points.append({"claim": claim, "basis_excerpt": basis})
        accepted += 1
    return points


def summarize_sources(theme: str, sources: list[dict], use_llm: bool,
                      call_llm, run_log: Path) -> tuple[list[dict], str]:
    """全ソースを要約し、要点メモの points を返す。戻り値2つ目は実際に使った方式。"""
    points: list[dict] = []
    mode_used = "template"
    seq = 0
    for source in sources:
        made: list[dict] = []
        if use_llm:
            try:
                made = summarize_with_llm(theme, source, call_llm)
                mode_used = "llm"
            except Exception as exc:  # 失敗したらテンプレートで継続（設計書 6）
                log_jsonl(run_log, "fallback",
                          {"stage": "summarize", "source_id": source["source_id"],
                           "reason": f"LLM失敗: {exc}"})
                made = template_summarize(source)
        else:
            made = template_summarize(source)
        for item in made:
            if "_dropped" in item:
                log_jsonl(run_log, "drop_claim",
                          {"source_id": source["source_id"], "reason": item["_reason"],
                           "claim": item["_dropped"]})
                continue
            seq += 1
            points.append({
                "point_id": f"P{seq}",
                "claim": item["claim"],
                "source_ids": [source["source_id"]],
                "basis_excerpt": item["basis_excerpt"],
            })
        log_jsonl(run_log, "summarize",
                  {"source_id": source["source_id"], "n_points": len(made)})
    return points, mode_used


# ---------------------------------------------------------------- 執筆エージェント

def template_write(theme: str, notes: dict) -> str:
    """テンプレート執筆（設計書 4.2）：要点メモを決定的にMarkdown化する。"""
    today = notes["generated_date"]
    lines = [f"# 調査レポート：{theme}", "",
             f"生成日：{today} / 要約方式：{notes['summarizer']}", "", "## 概要", ""]
    kinds = "、".join(sorted({s.get("source_type", "other") for s in notes["sources"]})) or "なし"
    lines.append(f"テーマ「{theme}」について、{len(notes['sources'])}件の出典"
                 f"（種別：{kinds}）から{len(notes['points'])}件の要点を抽出した。"
                 "各要点には出典参照を付け、根拠は要点メモ（notes.json）で追える。")
    lines += ["", "## 要点", ""]
    if notes["points"]:
        for p in notes["points"]:
            refs = "".join(f"[{sid}]" for sid in p["source_ids"])
            lines.append(f"- {p['claim']} {refs}")
    else:
        lines.append("- 未確認（採用ソースから要点を抽出できなかった）")
    lines += ["", "## 出典一覧", ""]
    for s in notes["sources"]:
        lines.append(f"- [{s['source_id']}] {s['title']} — {s['publisher']}"
                     f"（{s['published_date']}） {s['url']}")
    return "\n".join(lines) + "\n"


def write_with_llm(theme: str, notes: dict, call_llm, run_log: Path) -> str:
    """OCI Generative AIでレポート本文を生成する（差し替えポイント経由）。

    入力は要点メモのみ。存在しない出典IDへの参照を含む文は落とす（設計書 4.3）。
    """
    # basis_excerptまで渡すと入力上限で後半の出典が切れるため、執筆には
    # 主張・出典ID・出典メタデータだけを渡す（根拠全文はnotes.jsonに残る）。
    writer_notes = {
        "theme": notes["theme"],
        "generated_date": notes["generated_date"],
        "summarizer": notes["summarizer"],
        # point_id（P14など）を渡すと、LLMが[S14]のような存在しない
        # 出典参照に変換することがあるため、執筆入力には含めない。
        "points": [
            {"claim": p["claim"], "source_ids": p["source_ids"]}
            for p in notes["points"]
        ],
        "sources": notes["sources"],
    }
    notes_json = json.dumps(writer_notes, ensure_ascii=False)[:MAX_NOTES_CHARS]
    prompt = (
        "あなたは執筆担当です。要点メモのJSONだけをもとに、Markdownの調査レポートを書いてください。\n"
        "各主張には対応する出典参照 [S1] の形式を必ず付けてください。\n"
        "特定の出典だけに偏らず、要点メモにある出典をできるだけ幅広く使ってください。\n"
        "要点メモにない主張を足してはいけません。足りない観点は「未確認」と書いてください。\n"
        "構成は「# 調査レポート：テーマ」「## 概要」「## 要点」の順にしてください。出典一覧は書かないでください（後段で機械的に付けます）。\n\n"
        f"要点メモ:\n{notes_json}"
    )
    raw = call_llm(prompt, WRITE_MAX_TOKENS)
    # LLMが書いた出典一覧は使わず、後段でnotes.jsonから機械的に付ける。
    raw = re.split(r"^##\s*出典一覧\s*$", raw, flags=re.MULTILINE)[0]
    valid_ids = {s["source_id"] for s in notes["sources"]}
    kept = []
    for line in raw.splitlines():
        refs = set(re.findall(r"\[(S\d+)\]", line))
        bad = refs - valid_ids
        if bad:
            log_jsonl(run_log, "drop_ref",
                      {"reason": f"存在しない出典ID {sorted(bad)} への参照", "line": line})
            for sid in bad:
                line = line.replace(f"[{sid}]", "")
            line = re.sub(r"\s+([。、])", r"\1", line).rstrip()
            # 箇条書きで有効な出典参照が残らない行は、根拠不明として落とす。
            if line.lstrip().startswith("-") and not (
                    set(re.findall(r"\[(S\d+)\]", line)) & valid_ids):
                continue
        kept.append(line)
    body = "\n".join(kept).strip()
    source_lines = ["", "## 出典一覧", ""]
    for s in notes["sources"]:
        source_lines.append(
            f"- [{s['source_id']}] {s['title']} — {s['publisher']}"
            f"（{s['published_date']}） {s['url']}")
    return body + "\n" + "\n".join(source_lines) + "\n"


# ---------------------------------------------------------------- LLM接続（差し替えポイント）

def make_oci_llm():
    """OCI Generative AI（大阪）への呼び出し関数を返す（設計書 5）。

    認証は ~/.oci/config のプロファイルを使う。APIキーや秘密鍵の中身は
    コードに書かない。compartment ID とモデルIDは環境変数で渡す。
    依存: pip install oci
    """
    import os

    import oci  # 遅延import（テンプレート方式では不要なため）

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


# ---------------------------------------------------------------- メイン

def load_collection_log(path: Path) -> tuple[str, list[dict]]:
    """収集ログを読み、テーマと出典ID付きソース一覧を返す（設計書 2 / 6）。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    sources = []
    for i, s in enumerate(data.get("sources", [])[:MAX_SOURCES], 1):
        sources.append({
            "source_id": f"S{i}",
            "title": s.get("title", ""),
            "url": s.get("url", ""),
            "publisher": s.get("publisher", ""),
            "published_date": s.get("published_date", "unknown"),
            "source_type": s.get("source_type", "other"),
            "excerpt": s.get("excerpt", ""),
        })
    return data.get("theme", ""), sources


def main() -> int:
    parser = argparse.ArgumentParser(description="要約・執筆エージェント（第3週）")
    parser.add_argument("--input", help="第2週の collection_log.json のパス")
    parser.add_argument("--repair-notes", help="既存notes.jsonから要点を落として再執筆する")
    parser.add_argument("--drop-points", default="", help="落とすpoint_id（カンマ区切り）")
    parser.add_argument("--out-dir", default="./out3")
    parser.add_argument("--dry-run", action="store_true",
                        help="LLMを使わずテンプレート方式で出力形式だけ確認する")
    args = parser.parse_args()

    import os
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    run_log = out_dir / "run.jsonl"
    if run_log.exists():
        run_log.unlink()

    repair_notes = None
    if args.repair_notes:
        try:
            repair_notes = json.loads(Path(args.repair_notes).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"notes.jsonが読めませんでした: {exc}", file=sys.stderr)
            return 2
        theme = repair_notes.get("theme", "")
        sources = repair_notes.get("sources", [])
    elif args.input:
        try:
            theme, sources = load_collection_log(Path(args.input))
        except Exception as exc:
            print(f"収集ログが読めませんでした: {exc}", file=sys.stderr)
            return 2
    else:
        parser.error("--input か --repair-notes のどちらかが必要です")
    if not sources:
        print("採用ソースが0件のため、レポートは作りません。", file=sys.stderr)
        return 2
    log_jsonl(run_log, "load", {"theme": theme, "n_sources": len(sources),
                                "repair": bool(repair_notes)})

    use_llm = (not args.dry_run) and os.environ.get("OCI_USE_LLM") == "1"
    call_llm = None
    if use_llm:
        try:
            call_llm = make_oci_llm()
        except Exception as exc:
            print(f"[warn] OCI接続の準備に失敗したためテンプレート方式で継続: {exc}",
                  file=sys.stderr)
            log_jsonl(run_log, "fallback", {"stage": "connect", "reason": str(exc)})
            use_llm = False

    if repair_notes:
        drop = {x.strip() for x in args.drop_points.split(",") if x.strip()}
        points = [pt for pt in repair_notes.get("points", [])
                  if pt.get("point_id") not in drop]
        mode_used = repair_notes.get("summarizer", "template")
        log_jsonl(run_log, "repair_drop_points", {"dropped": sorted(drop)})
        notes = {**repair_notes, "generated_date": date.today().isoformat(),
                 "points": points}
    else:
        points, mode_used = summarize_sources(theme, sources, use_llm, call_llm, run_log)
        notes = {
            "theme": theme,
            "generated_date": date.today().isoformat(),
            "summarizer": mode_used,
            "points": points,
            "sources": [{k: v for k, v in s.items() if k != "excerpt"} for s in sources],
        }
    (out_dir / "notes.json").write_text(
        json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
    log_jsonl(run_log, "notes", {"n_points": len(points), "summarizer": mode_used})

    report = None
    if use_llm:
        try:
            report = write_with_llm(theme, notes, call_llm, run_log)
        except Exception as exc:
            print(f"[warn] LLMでの執筆に失敗したためテンプレート方式で継続: {exc}",
                  file=sys.stderr)
            log_jsonl(run_log, "fallback", {"stage": "write", "reason": str(exc)})
    if report is None:
        report = template_write(theme, notes)
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    log_jsonl(run_log, "write", {"chars": len(report)})

    print(f"テーマ: {theme}")
    print(f"要点: {len(points)}件（要約方式: {mode_used}）")
    print(f"出力: {out_dir / 'notes.json'} / {out_dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
