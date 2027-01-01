"""OCI Functions（Python FDK）の入口。

JSON入力を検証して run_pipeline.py を別プロセスで1回だけ実行し、
監査マニフェストから結果（run_id、検証判定、公開可否）を返す。
判定ロジックは持たず、パイプラインの判定と終了コードをそのまま伝える。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from fdk import response

from run_pipeline import SECRET_PATTERNS

APP_DIR = Path(__file__).resolve().parent
# Functionsで書き込めるのは/tmpだけ。コンテナ破棄で消える（永続化は次工程）。
OUT_DIR = Path("/tmp/pipeline")
ALLOWED_KEYS = {"theme", "trigger", "dry_run"}
TRIGGER_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,31}")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
GUARDRAIL_PREFIX = "[guardrail] "


def log(message: str) -> None:
    """秘密情報らしい文字列を伏せてからログに出す。"""
    for pattern in SECRET_PATTERNS:
        message = pattern.sub("[REDACTED]", message)
    print(message, file=sys.stderr, flush=True)


def parse_input(data) -> dict:
    """入力を検証する。不正なら利用者に返せる文言の ValueError を送出する。"""
    raw = data.read() if data is not None else b""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("入力がJSONではありません") from None
    if not isinstance(body, dict):
        raise ValueError("入力はJSONオブジェクトで指定してください")
    # dry_runの綴り間違いで課金される実行が始まらないよう、未知の項目は拒否する。
    if set(body) - ALLOWED_KEYS:
        raise ValueError("使える項目は theme、trigger、dry_run だけです")
    theme = body.get("theme")
    if not isinstance(theme, str) or not theme.strip():
        raise ValueError("theme を空でない文字列で指定してください")
    if CONTROL_CHARS.search(theme):
        raise ValueError("theme に改行などの制御文字は使えません")
    trigger = body.get("trigger", "manual")
    if not isinstance(trigger, str) or not TRIGGER_PATTERN.fullmatch(trigger):
        raise ValueError("trigger は英小文字で始まる32文字以内の識別子で指定してください")
    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run は true か false で指定してください")
    return {"theme": theme.strip(), "trigger": trigger, "dry_run": dry_run}


def run_pipeline(theme: str, dry_run: bool) -> tuple[int, dict | None, list[str]]:
    """パイプラインを実行し、終了コード・監査マニフェスト・停止理由を返す。"""
    audit_dir = OUT_DIR / "audit"
    before = set(audit_dir.glob("*.json"))
    command = [sys.executable, "run_pipeline.py",
               f"--theme={theme}", f"--out-dir={OUT_DIR}"]
    if dry_run:
        command.append("--dry-run")
    guardrails = []
    with subprocess.Popen(command, cwd=APP_DIR, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace") as process:
        for line in process.stdout:
            line = line.rstrip("\n")
            log(line)
            if line.startswith(GUARDRAIL_PREFIX):
                guardrails.append(line.removeprefix(GUARDRAIL_PREFIX))
    created = sorted(set(audit_dir.glob("*.json")) - before)
    manifest = (json.loads(created[-1].read_text(encoding="utf-8"))
                if created else None)
    return process.returncode, manifest, guardrails


def execute(data) -> dict:
    try:
        request = parse_input(data)
    except ValueError as exc:
        return {"ok": False, "error": {"code": "invalid_input", "message": str(exc)}}

    exit_code, manifest, guardrails = run_pipeline(request["theme"], request["dry_run"])
    result = {"ok": False, "trigger": request["trigger"],
              "dry_run": request["dry_run"], "exit_code": exit_code}
    if manifest is not None:
        result.update({
            "run_id": manifest["run_id"],
            "verification_status": manifest["verification_status"],
            "publishable": manifest["publishable"],
        })
    if exit_code == 2:
        result["error"] = {"code": "guardrail",
                           "message": " / ".join(guardrails) or "ガードレールで停止しました"}
    elif manifest is None or exit_code not in (0, 3, 4):
        result["error"] = {"code": "pipeline_failed",
                           "message": "パイプラインの実行に失敗しました。ログを確認してください"}
    else:
        # 検証fail(3)・警告未受諾(4)も実行自体は完了。公開可否はpublishableで判断する。
        result["ok"] = True
    return result


def handler(ctx, data=None):
    try:
        result = execute(data)
    except Exception as exc:
        # 例外文には設定値が混ざりうるため、型名だけをログに残す。
        log(f"[error] 予期しないエラー: {type(exc).__name__}")
        result = {"ok": False, "error": {"code": "internal_error",
                                         "message": "内部エラーが発生しました"}}
    return response.Response(
        ctx, response_data=json.dumps(result, ensure_ascii=False),
        headers={"Content-Type": "application/json; charset=utf-8"})
