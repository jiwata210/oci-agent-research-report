# oci-agent-research-report

> Multi-agent system that researches a topic and generates a sourced report — every claim backed by cited sources, verified before publication.

出典付きの調査レポートを、調査・要約・執筆・検証の4つのエージェントの役割分担で生成するポートフォリオシステムです。週4時間 × 6週間、月の運用コスト目安2,000円以内で、公開可能なMVPを目指しました。

核になるルールは1つです。

> 出典のない主張は書かない。書けないものは「未確認」と明記する。

## 現在の状態（Phase 1・第6週）

- [x] 第1週：リポジトリ作成、OCI予算アラート設定（月2,000円の予算に、実績75％＝1,500円と100％＝2,000円の2段階アラート）
- [x] 第2週：調査エージェント（`research_agent.py`）。実検索で出典メタデータ付き収集ログの生成を確認
- [x] 第3週：要約・執筆エージェント（`summarize_write_agent.py`）。OCI Generative AI（Gemini 2.5 Flash、大阪リージョン）への実接続を確認
- [x] 第4週：検証エージェント（`verify_agent.py`）。発行日の補完、鮮度判定、主張と根拠の意味チェック
- [x] 第5週：ガードレール・監査ログ・コスト確認（`run_pipeline.py`）。検証で落ちた要点を落として再生成する修復ループまで含め、検証 `pass`・公開可を確認
- [x] 第6週：仕上げ・公開デモ準備。出典本文の変更を検知する抜粋ハッシュ比較を実装し、実実行で検証pass・公開可を確認（2026-12-29）

現時点では、PythonスクリプトはGitHub Codespacesで実行し、LLM推論だけをOCI Generative AIへ依頼しています。システム全体がOCI上で動いている状態ではありません。

## 連載

- A1：[OCIでAIエージェント基盤を作る：全体設計と考え方](https://zenn.dev/falcon0001/articles/acc15667e96aa6)（Zenn）
- A2：[OCIで月2,000円以内に収めるための予算アラート設定 — 個人開発の最初にやったこと](https://qiita.com/jiwata210/items/9a03877c393675097280)（Qiita）
- A3：[調査・要約・執筆を分けてみた — 出典付きレポートが通るまで](https://zenn.dev/falcon0001/articles/bdeda05209fd3a)
- A4：[検証エージェントを作ったら、出典の鮮度が一番難しかった](https://zenn.dev/falcon0001/articles/3e1b35fafcba8f)（Zenn）
- A5：[検証で止めるだけでは足りなかった — 修復ループと監査ログ](https://zenn.dev/falcon0001/articles/ed4b58c949e4fb)
- A6：[読者の指摘から生まれた抜粋ハッシュ比較 — Phase 1振り返り](https://zenn.dev/falcon0001/articles/2993b98628df4b)

## 何を作るのか

テーマを1つ入力すると、調査・要約・執筆・検証が順に働き、出典一覧付きのレポートを1本出力します。公開してよいかは検証結果で機械的に決まります。

| エージェント | 役割 |
|---|---|
| 調査 | 一次情報を中心に集め、出典のURL・発行日・取得日時・抜粋ハッシュを記録する。古すぎる出典と発行日不明のブログは採用しない |
| 要約 | 主張ごとに根拠抜粋と出典IDを対応付けた要点メモを作る。1出典あたり最大2件 |
| 執筆 | 要点メモだけからレポートを書く。存在しない出典参照は除去し、出典一覧はプログラムで付ける |
| 検証 | 出典の鮮度・参照の正しさ・主張と根拠の一致を確認する。本文を再取得して抜粋ハッシュと比べ、根拠が消えていないかも見る |

検証で「根拠で一部しか裏付けられない」要点が出た場合は、その要点を落として再執筆・再検証する修復ループが最大3回まで回ります。

## 動かし方

### パイプライン（推奨）

必要なもの：TavilyのAPIキー、OCI Generative AIを使う場合は `pip install oci` と `~/.oci/config`。キーはコードやリポジトリに書かず、環境変数で渡します。

```bash
pip install tavily-python oci
export TAVILY_API_KEY=<your-key>
export OCI_USE_LLM=1
export OCI_GENAI_COMPARTMENT_ID=<your-compartment-ocid>
export OCI_GENAI_MODEL_ID=google.gemini-2.5-flash
python run_pipeline.py --theme "AIAgentService"
```

- 出力：`out/pipeline/<実行ID>/` 配下に収集ログ・要点メモ・レポート・検証レポート、`out/pipeline/audit/` に監査マニフェストと月次利用台帳
- 公開可否：検証 `pass` は公開可、`warn` は `--accept-warnings` を付けた場合だけ公開可、`fail` は常に公開不可。終了コードでも判定できます（0=公開可、3=検証fail、4=警告未受諾、2=ガードレール停止、1=実行失敗）
- テーマにメールアドレス・APIキー・秘密鍵・OCIDらしい文字列が含まれると、実行前に止まります。監査ログに秘密情報の値は残しません（有無だけ）
- 推定コストは単価の環境変数（`COST_TAVILY_SEARCH_JPY` など）が揃った場合だけ計算し、未設定なら「未確認」と記録します。0円とは扱いません
- 出典の採用上限は既定730日（`--max-source-age-days`）。歴史的なテーマでは明示的に緩められます
- 公開前の抜粋ハッシュ比較は既定で有効です（`--no-excerpt-check` で無効化）

### 個別実行

```bash
python research_agent.py --theme "OCIの新しいAIサービス" --out-dir ./out
python summarize_write_agent.py --input ./out/collection_log.json --out-dir ./out/week3-llm
python verify_agent.py --collection ./out/collection_log.json --notes ./out/week3-llm/notes.json --report ./out/week3-llm/report.md --out-dir ./out/week4 --fetch-dates --check-excerpt-changes
cat out/week4/verification.md
```

APIキーなしで出力形式だけ確認する場合は、調査エージェントとパイプラインに `--dry-run` を付けます（テンプレート方式）。

### OCI Functionsでの認証（リソース・プリンシパル）

Functions上では `~/.oci/config` を使わず、リソース・プリンシパルで認証します。Functionsが設定する環境変数 `OCI_RESOURCE_PRINCIPAL_VERSION` の有無で自動的に切り替わるため、追加の設定は不要です。この環境変数があるのに認証できない場合、`~/.oci/config` には切り替わりません（テンプレート方式になり、`fallback` が記録されます）。

OCI側には動的グループとポリシーが必要です（実環境での動作は未確認）。

```text
# 動的グループの一致ルール
ALL {resource.type = 'fnfunc', resource.compartment.id = '<functions-compartment-ocid>'}

# ポリシー
Allow dynamic-group <group-name> to use generative-ai-chat in compartment <genai-compartment-name>
```

## 注意点

- regionは大阪（ap-osaka-1）を想定しています。テナンシが大阪リージョンを購読していないと、APIキーが正しくても401になります
- この実装はGENERIC形式でモデルを呼ぶため、Cohere系モデル（`cohere.command-*`）はそのままでは使えません
- Gemini 2.5 Flashはthinkingモデルのため `reasoning_effort=NONE` を指定しています。推論トークンで出力上限を使い切ると本文が空になります
- LLM呼び出しが失敗した場合はテンプレート方式に切り替わり、`run.jsonl` に `fallback` として記録されます。要約方式が `llm` でも、`fallback` がないことまで確認してください
- 発行日は推定しません。ページのメタデータ、URL内の日付、タイトルの年月、URLが一致したニュース検索結果の順で補い、取れなければ「unknown」のまま扱います。継続更新ページ（ドキュメント・リリースノート・製品ページ）は更新日・取得日で鮮度を見ます
- 秘密鍵やAPIキーを、コード・チャット・リポジトリに書かない／上げないこと

## 完成条件（Phase 1）

- テーマ入力からレポート出力までが一気通貫で動くこと
- レポートの主張にはすべて出典（URL・発行日）が付いていること
- 検証エージェントが、出典のない主張・古い情報・矛盾を指摘できること
- 月の運用コストが2,000円以内に収まること（単価未設定のため推定は未確認。OCI予算アラートで実支出を監視）
- 構築の記録が連載記事シリーズA（A1〜A6）になっていること

## OCI構成（想定）

以下は目指す構成で、まだ全てが実装済みではありません。

- 入口：API Gateway（認証・スロットリング・入力検証を集約）
- 実行：Compute（エージェントの実行層、プライベートサブネット）
- モデル：OCI Generative AI（データはテナンシ内に留める）
- 入出力検査：Generative AI Guardrails
- 監査：Logging / Audit Log
- 対象外：個人情報は扱わない。影響の大きい操作は人間承認を挟む

## 作業ルール

- 出典のない主張は書かない。書けないものは「未確認」と明記する
- 毎週、作った内容をその週のうちに連載の下書きに残す
- スコープを広げない。迷ったらPhase 1の完成条件に立ち返る
- コストは毎週確認し、2,000円を超えそうならその週に手を打つ
