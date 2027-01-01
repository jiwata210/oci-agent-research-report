# CLAUDE.md — oci-agent-research-report

AIエージェント調査レポート生成システム。テーマを入力すると、調査→要約・執筆→検証→修復のパイプラインで出典付きレポートを生成する。

## 中核ルール

- 出典のない主張は書かない。書けないものは「未確認」と明記する
- コスト推定は単価が未設定なら0円ではなく「未確認」と記録する
- 秘密情報（APIキー、OCI設定識別子、秘密鍵）をコード・ログ・コミットに含めない
- Tavilyへのクエリには公開情報のテーマ文だけを入れる。個人情報・勤務先情報を含めない

## 構成

- `research_agent.py`：調査エージェント。鮮度フィルタ（既定730日をパイプラインから指定）と抽出可否フィルタで出典を採用する。取得日時と抜粋SHA-256を記録する
- `summarize_write_agent.py`：要約・執筆エージェント。`--repair-notes` / `--drop-points` で修復再生成ができる
- `verify_agent.py`：検証エージェント。`--fetch-dates` で発行日補完、`--check-excerpt-changes` で抜粋ハッシュ比較
- `run_pipeline.py`：全体実行。ガードレール、監査マニフェスト、月次台帳、公開可否判定（pass/warn/fail、終了コード0〜4）
- `oci_auth.py`：OCI認証の選択。Functions上はリソース・プリンシパル、それ以外は `~/.oci/config`
- `func.py`：OCI Functionsの入口（Python FDK）。入力検証と結果のJSON化だけを行い、判定はしない

## 作業ルール

- 変更は小さく分け、変更後は関連スクリプトの構文確認（`python3 -m py_compile`）と、可能なら合成データでの動作確認を行う
- 検証の判定基準（警告・エラー条件）を緩める変更は、理由を明記してから行う。警告を消すために基準を下げるのは禁止
- LLM呼び出し回数と外部API呼び出し回数を増やす変更は、利用量への影響を報告する
- 環境変数の値はログに出さない。出すのは「設定されているかどうか」だけ
- 結果報告には、変更ファイル一覧、テスト結果、未確認事項を含める

## Phase 2の方針

- OCI Functions（detached実行）+ API Gateway + Resource Scheduler + Object Storage + Vault
- APIは「実行開始」「状態確認」「結果取得」を分離する（Phase 3の画面を見据える）
- Generative AIはリソース・プリンシパル認証、TavilyキーはVaultから取得する
- リージョンは大阪（ap-osaka-1）に統一する
- 予算は月2,000円以内。実行していない間に課金される構成は避ける
