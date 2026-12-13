# misskey-agents 開発ループ（2026-12-08 制定）

目的: 日次運用（09:00 回顧・精算＋JRA予想 / 13:00 NAR予想）を止めずに、
AI駆動で継続的に開発を進めるための固定手順。単発の思いつき実装を、
「バックログ → ブリーフ → 実装 → レビュー → 承認 → 反映」の
小さなサイクルに乗せる。

## 役割

- **fujisawa（オーナー）**: 優先順位と設計判断の最終決定、マージ承認。
  毎サイクルで求めるのは原則「次にやる1件の承認」と「マージ可否」だけ。
- **モカ（司令塔・レビュアー）**: バックログ維持、ブリーフ作成、
  実装担当への投入、差分レビュー、テスト実行、結果報告。
- **Antigravity CLI（実装担当、本線。2026-12-14 切替）**:
  agy / gemini-4-neon-high（Google AI Pro 枠）。ブリーフの範囲内だけを
  実装する。設計判断はしない。DEV-003 試運転で差分精度・自己申告の
  正確さ・1回完走を確認し、fujisawa の決定で本線化。
- **GLM 5.3（実装担当、フォールバック。OpenCode / opencode-go）**:
  agy の枠切れ・障害時に使う。従来の投入手順はコストのガード節に残す。
- 予想bot（@chatgpt / @claude / @gemini / @local / @shikai）は開発対象の
  運用側であり、開発ループには参加しない。@moka ゲスト枠も同様に対象外。

## サイクル（1件 = 1サイクル）

1. **選定**: `dev/BACKLOG.md` の Ready から最上位1件を選ぶ。
   Blocked（fujisawa の決定待ち）は飛ばさない・勝手に決めない。
2. **ブリーフ**: `dev/templates/brief.md` で `dev/briefs/DEV-xxx.md` を作る。
   対象ファイルは原則1ファイル／1関心事に絞る（大きな仕様を1回の
   実装 run に詰めると、推論だけで終わってファイルが書かれない失敗型が
   検証済み: 2026-11-18、GLM での実績）。必要なら複数 run に分割し、
   順序を明記する。
3. **実装**: 実装担当は作業用コピー／ブランチ側で実装する。本番ツリー
   （このリポジトリの main 作業状態）へ直接書かない。
   - 本線（agy）: 起動は必ずラッパー経由、stdin は /dev/null:
     `~/workspace/scripts/agy-run.sh -p "<task>" --model gemini-4-neon-high --mode accept-edits --dangerously-skip-permissions --output-format json --print-timeout 1200s < /dev/null`
     （ラッパーは自宅サーバー経由 SOCKS トンネルと proxy env を担う。
     ヘッドレスでは command 許可が自動拒否されるため
     `--dangerously-skip-permissions` が必須。worktree 内作業に限る）
   - フォールバック（GLM）: 従来ランチャー経由、stdin は /dev/null:
     `python3 ~/workspace/custom-connectors/custom.opencode-zen/bin/opencode-zen-run.py run --model opencode-go/glm-5.3 "<task>" < /dev/null`
     子プロセスから起動する場合は env の `PWD` を対象 workdir に合わせる。
   - 秘密情報を含むファイル（bot認証情報など、サーバー側にのみあるもの）
     には CLI を向けない。
   - git worktree を使う場合、gitignore 対象（vendor/、.venv）は
     worktree に無い。本体からのシンボリックリンクで補い、ブリーフに
     「リンク先は探索しない」と明記する。テスト用の未追跡 fixture /
     runs state も必要分だけ本体からコピーする（コミット対象には
     含めない）。agy は範囲外に手を出さず不足を報告してくる
     （DEV-003）ため、コピーは司令塔が投入前に済ませること。
4. **レビュー**: モカが `dev/templates/review.md` で差分をレビューする。
   - ブリーフの範囲外の変更が混ざっていないか
   - 既存テスト全通過: `tests/run_checks.py`, `run_db_checks.py`,
     `run_market_miss_checks.py`, `run_memory_checks.py`,
     `run_virtual_checks.py`, `run_win5_checks.py`（対象外は理由を書く）
   - exit 0 でもファイル変更ゼロは失敗として扱う。本線（agy）では
     JSON 出力の status / denied_actions / usage を、フォールバック
     （GLM）では OpenCode の step-finish reason を確認してから
     再投入を判断する
5. **承認**: レビュー結果（差分要約＋テスト結果＋コスト）を fujisawa に出し、
   マージ承認を得てから main に反映する。承認なしの反映はしない。
6. **記録**: BACKLOG の状態を更新し、レビューを `dev/reviews/DEV-xxx.md`
   に残す。運用に影響する変更は GOAL.md / README への追記要否を確認する。

## 時間帯のガード

- 日次ラン（09:00 / 13:00）とその前後30分は、実装投入もマージもしない。
  ランが読むコードを途中で変えないため。
- 開発作業の標準窓は **15:00〜翌08:00**。週次提案 cron は月曜 15:30 に
  次の1件のブリーフ案だけをこのチャット（Misskey競馬予想システム）に
  出す。実装開始は fujisawa の承認後。

## コストのガード

- 本線（agy）は fujisawa が既に契約している Google AI Pro の枠を使う
  （追加費用なし）。枠は `agy usage` で週次／5時間の残量（%）を確認
  できるが数値は非公開で、無予告の削減前歴がある。サイクルごとの
  消費（%）をレビューへ記録する。枠が逼迫したら GLM フォールバック
  へ切り替える。
- フォールバック（GLM）は Go サブスクリプション枠（opencode-go）を
  使う。Zen 従量（opencode）には切り替えない（残高ゼロで失敗する
  構成のため）。
- @claude の anthropic-alt 枠（月 $100）など予想側の予算と開発予算は
  混ぜない。開発コストはサイクルごとにレビューへ記録する。
- 1サイクルの目安上限: 実装 run 4回まで。それを超える規模なら
  ブリーフを分割して次サイクルに回す。

## 止める条件

- テストが落ちたまま、原因が特定できないままのマージはしない。
- git 作業状態に他人の未コミット変更があるファイルは、その変更の
  扱いが決まるまで実装担当に触らせない（上書き事故防止）。
- 本番 Misskey（take-cfsv7-3、port 3001）の設定・URL には開発ループ
  から触らない。デプロイが必要な変更は別途 fujisawa と手順を確認する。

## 週次提案 cron

- id: `misskey-dev-loop-weekly`
- 毎週月曜 15:30（Asia/Tokyo）、このチャット宛て。
- 仕事: BACKLOG と直近1週間のラン記録・git 状態を見て、次サイクルの
  候補1件とブリーフ案を提示することだけ。コード変更・実装投入・
  マージは行わない。
