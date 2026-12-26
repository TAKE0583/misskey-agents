# misskey-agents バックログ（2026-12-08 初版）

状態: Ready（着手可） / Blocked（fujisawa の決定待ち） / WIP（作業中・要整理） / Done
優先順位は上から。開発ループの手順は `dev/LOOP.md`。

## WIP — 先に整理するもの

（なし）
- 内容: `win5.py` / `tests/run_win5_checks.py` に、年跨ぎ一覧の
  row_year 判定（例: 「2027年1月24日まで」のページに載る 2026年12月行）と、
  WIN5 の曜日ゲート撤廃（2026-11-23 ルール変更の反映）の差分がある。
- 次の一手: モカが差分とテストをレビューし、問題なければ fujisawa の
  承認でコミットする。GLM には触らせない（既存差分の保全が先）。
- 備考: 2026-12-05 に報告された「2027-01 の不正な行が残る」件が
  この差分で解消しているかも合わせて確認する。

## Ready — 承認されれば着手できるもの

（DEV-001 は Done へ移動）

（DEV-002 は Done へ移動）

（DEV-003 は Done へ移動）

### DEV-004: A/B 台帳の "pre" 集計から除外 AI を外すか決める
- 背景: DEV-002 の棚卸しで発見（2026-12-09）。`ab_ledger.py:162-173`
  の pre 集計は `state["excluded"]` を見ておらず、debate 段階で
  除外された AI の初期票が「討論前」集計に入る（post は final_marks
  ベースで正しく除外）。合成実験では pre のトップピックが反転し
  roi 0.0→1.6 と動いた。佐賀6R（2026-12-06、@local debate 除外）の
  A/B 記録もこの歪みを含む。
- 決めること: pre を「除外を除いた初期集計」に直す（＝討論効果の
  測定対象パネルを実際に討論した AI に揃える）か、pre の定義を
  「除外を含む全初期票」と明文化して現状維持にするか。
  直す場合は過去の A/B 記録の扱い（再計算するか、記録時点の仕様と
  して残すか）も合わせて決める。
- 規模: 小（コード自体は数行。判断と過去記録の扱いが本体）

## Blocked — fujisawa の決定待ち

### DEV-010: ファセット・パネル Phase 1 パイロット
- 設計: `facet-panel-design-20261203.md`（2026-12-03 起案）
- 決定待ち5件:
  1. ファセットの顔ぶれ（展開／能力・近走／馬場・枠・コース／
     騎手・厩舎／市場の5面でよいか）
  2. 市場ファセットと既存 market ballot の役割分担
  3. A/B 台帳の pre 定義（Phase A 集約案でよいか）
  4. パイロットの範囲と開始時期（次回窓: 2026-12-13 阪神JF、
     @claude 単独・G1のみが第一候補）
  5. @local の参加時期とファセット数（Phase 2 以降が第一候補）
- 規模: 大（決定後にブリーフを複数本に分割する）

## Done

### DEV-011: 収支メトリクス exporter（Zabbix グラフ監視用）（2026-12-26）
- metrics_export.py + tests/run_metrics_checks.py（49件）を新規追加。本体変更ゼロ、
  標準ライブラリのみ。新規＋既存6スイート ALL PASS、本番 runs の dump が
  設計スナップショットと一致、serve/認証スモーク確認済み。詳細: dev/reviews/DEV-011.md。
  残作業（別件）: 常駐化と Zabbix 登録・backfill はマージ後に実施。


### DEV-003: take-pc / @local の途中離脱の検知強化（2026-12-14）
- 結果 dict のトップレベルに `local_status` を追加（orchestrator.py
  +13行）。`excluded` から導出するのみで新規の状態は持たず、@local が
  ロースターにいないランではキーを入れない。新規テスト10件
  （tests/run_local_status_checks.py）＋既存全9スイート通過。
  実装は Antigravity CLI（gemini-4-neon-high）の試運転で実施 —
  GLM 5.3 以外の実装担当の初適用。詳細: dev/reviews/DEV-003.md。
  対象外のまま残るもの: OllamaProvider のタイムアウト（600秒）自体の
  見直し、mc_prose の失敗記録。

### DEV-002: 検証除外された bot の扱いの明文化とテスト追加（2026-12-09）
- 段階ごとの除外挙動を棚卸しし、不足分（精算の段階非依存ガード、
  run_review での反省文スキップ）のテスト7件を
  tests/run_exclusion_checks.py に追加。仕様変更なし。
  分担の仕組み（multi_agent_roles 軽量版）の初適用: 司令塔
  サブエージェント→GLM 実装→検査実行役の独立再実行（全8スイート
  395 PASS）→Opus レビュワー ACCEPT。詳細: dev/reviews/DEV-002.md。
  棚卸しで A/B "pre" 集計の除外漏れを発見 → DEV-004 に起票。

### DEV-001: 中止レースの返還精算（2026-12-09）
- 中止検出（build_fixture.detect_cancellation）→全額返還精算
  （settlement）→中止専用回顧文＋A/B・反省スキップ
  （review_text/orchestrator）を実装。新規テスト22件＋既存全スイート
  通過、実データ（2026-12-06 高知11R・佐賀6R）で検出・返還・冪等性・
  run_review 完走まで検証済み。詳細: dev/reviews/DEV-001.md。
  対象外のまま残るもの: 個馬の出走取消・競走除外の返還、WIN5 の返還。

### DEV-000: win5.py の未コミット変更のレビューと確定（2026-12-09）
- 曜日ゲート撤廃（2026-11-23 ルール変更への追随）と年跨ぎ row_year 判定を
  確定。残件だった 2027-01-05 の malformed（別表の日付行が WIN5 行を
  shadow）も修正・テスト追加・実ページ検証まで完了。全テスト通過。
  詳細: dev/reviews/DEV-000.md
