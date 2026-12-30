# Blocking Shell

会話ごとのBashを使い回し、各コマンドの完了まで1回のMCP呼び出しで待つCodex Plugin。
変数・export・関数・alias・作業ディレクトリを保持するため、初期化コードの再送が不要になる。

## 導入

Linux、systemd 254以上の稼働中user manager、Bash、uv、Python 3.11以上、
Plugin対応のCodexが必要。user busへ接続できること。
MCP SDK、tiktoken、tree-sitterはuvが導入する。

```sh
codex plugin marketplace add skmdx/blocking-shell
codex plugin add blocking-shell@blocking-shell
```

ローカル版はmarketplaceの追加先をclone先にする。更新後はMCPを再接続する。
フックの登録は不要。ログの整理にはScratchのdeleteを使える。

## 使い方

長時間のビルド・試験・既存プロセスの非ポーリング待機、および変数・関数・`source`済み環境・作業ディレクトリを本当に引き継ぐ連続処理に使う。
単発のファイル閲覧・短い検査や、出力が長くなり先頭が`output_truncated`で落ちる連結コマンドには通常シェルや限定読取りを使い、大出力になる長時間実行では`max_output_tokens`や`log_path`・`result(detail=true)`参照を適切に使い分ける。
シェル`sleep`によるタイマー・ロック解放待ちは行わず、既存OSプロセスの終了待ちには`tail --pid=PID -f /dev/null`を使う。
通常は`run(cmd=...)`だけでよい。30秒を超える処理では
`run(cmd="make", timeout_seconds=600)`のように実行ごとに制限時間を指定する。

```text
run(cmd="export MODE=debug; n=0; step(){ n=$((n+1)); echo \"$MODE:$n\"; }")
run(cmd="step")    → debug:1
run(cmd="step")    → debug:2
```

`source ./sdk-env.sh`や`cd`も一度実行すれば次の呼び出しへ引き継ぐ。
`declare -p 名前`、`declare -f 関数名`、`compgen -v`などで状態を確認できる。
aliasを使う場合は`shopt -s expand_aliases`を設定する。
同じ会話の呼び出しは直列実行し、別の会話とは分離する。PTY・対話入力は提供しない。

| 操作 | 用途 |
| --- | --- |
| `run(cmd=...)` | 現在のBashで実行し、終了結果を返す |
| `reset()` | 子孫プロセスを停止してBashを作り直す。履歴・ログは残る |
| `result(run_ref=..., detail=false)` | 保存結果を取得する。省略時は最後に受け付けた実行。`detail=true`で全パス・unit・pid・計測値を含める |
| `rerun(run_ref=...)` | 保存したコマンドと条件を現在のBash状態で再実行する |

既存のScratchを使う場合は、最初の`run`と保存先を切り替えるときだけ`scratch_ref`を指定する。
`run`で省略すると、同じ会話で最後に受け付けた実行の保存先を再利用する。`reset`やサーバー再起動後も同様。
初回の省略時や保存先の削除後は、会話所有のScratchを自動作成する（受理前に検証失敗した呼び出しの自動作成分は即座に回収する）。
`rerun`は元の実行の保存先を使う。変更する場合や削除済みの場合は`scratch_ref`で指定する。

保存先は毎回`SCRATCH_DIR`としてexportする。`run`の`workdir`は実行前の明示的なcdで、
`workdir="$SCRATCH_DIR"`とその配下も指定できる。明示指定・自動作成のいずれのScratchも会話所有であり、
`output.log`・`result.json`・再起動後の`result()`復旧・`$SCRATCH_DIR`の成果物を保持するため、
`reset`やサーバー終了では自動削除しない（実行中のみ共有leaseを保持する）。
稼働中`blocking-shell`自身の`$SCRATCH_DIR`を作業途中で削除しないこと（削除すると過去の`result`・`log_path`・`rerun`が失効し、次回`run`で新しいScratchが自動作成される。また`cwd`が削除済みScratch配下にあった場合、次回`run`は既存`workdir`指定か`reset(workdir=...)`を要求して安全に失敗する）。
片付けはゴール実行では完了フックが自動で行う。非ゴール会話では、すべての`blocking-shell`実行とログ参照・成果物退避が終わった最後に一度だけ`scratch.delete`で削除する（シェルを使い続ける場合は先に`cwd`を外へ移し、削除済みrefへ二重実行しない）。

初期作業ディレクトリと一時保存先のルートは、サーバー起動時に存在しなければ作成する。
保存先のルートは`SCRATCH_ROOT`、未指定なら初期作業ディレクトリ下の`tmp`。
Bashの内部通信領域もこのルートを使い、`SCRATCH_ROOT`指定時は既定の`tmp`を必要としない。
明示的な`run`・`reset`の`workdir`は従来どおり既存ディレクトリを指定する。

| 設定 | 既定値・動作 |
| --- | --- |
| 初期作業ディレクトリ | `CODEX_WORK`、未指定なら`~/codex-work` |
| `timeout_seconds` | 呼び出しごとに30秒。1〜86400秒 |
| `memory_max_mib` | Bashと子孫全体で初期8 GiB。変更後は保持。swapはホスト設定に従う |
| `max_output_tokens` | ログ末尾1000トークン。メタデータは含まない |
| `reset(login=false)` | login startupを省略。既定はtrue。BASH_ENVはいずれでも読む |

## 状態と結果

通常の非ゼロ終了では状態を保持する。`exit`・`exec`・`set -e`によるシェル終了、
タイムアウト、キャンセル、OOMではcgroup全体（`KillMode=control-group`）を停止して`state_lost`を返し、再開には`reset`が必要。
Bashの起動設定を変更する場合もresetを使う。省略したreset設定は現在のcwd・login・メモリ制限を保持する。
MCPサーバーの再起動はBash状態を失う。会話の圧縮だけなら、サーバーが存続している限り保持する。
削除済みのcwdから`run`や`reset`を呼ぶ場合は既存の`workdir`（`run`では`workdir="$SCRATCH_DIR"`も可）を指定する。`run`は検証失敗で生存中のBash状態を失わない。

Codexへの応答はMCPの`structuredContent`に一度だけ置き、`content`は空にする（Antigravityなどテキスト専用ホストへはコンパクトJSONで返す）。
完了済み応答では`state`を省略し、正常完了では`status`も省略する（失敗・タイムアウト・キャンセル時のみ`status`を返す）。
空の`output_tail`と`output_truncated=false`は省略する。`workdir`と`scratch_ref`は初回と変更時のみ、`log_path`は出力省略時のみ返す。`output_truncated`がtrueのときは同じコマンドを再実行せず`log_path`を直接読む。
`unit`・`pid`・`result_path`は通常の応答から省き、`systemd_log_path`・`unit_result`は`state_lost`時のみ返す。
リソース計測（`elapsed_seconds`・`cpu_seconds`・`session_memory_peak_bytes`・`io_read_bytes`・`io_write_bytes`）は、
実行時間5秒以上・CPU 5秒以上・IO合計64 MiB以上、または`timeout`・`state_lost`・`accounting_error`発生時に自動添付する（`cpu_seconds`は応答では小数3桁丸め）。
完全ログと詳細JSONは従来どおりディスク（`output.log`・`result.json`）へ保存し、短時間実行の計測値や`result_path`・`unit`・`pid`が必要な場合は`result(run_ref=..., detail=true)`で取得する。
CPU・IOは実行区間のcgroupカウンタ差分で、並行するバックグラウンド処理も含む。
`session_memory_peak_bytes`はBash起動から`reset`・終了までのセッション累積ピーク（コマンド単位ではリセットされない）。取得不能はnullであり、ゼロではない。
`accounting_error`・`cleanup_error`があれば確認する。
出力制限はo200k_baseによる計数で、課金トークン数ではない。

バックグラウンドジョブは同じcgroupを共有して次の呼び出しへ残り、終了・reset・`state_lost`（タイムアウト等）・サーバーの正常終了で停止する。
シグナルで中断されるバックグラウンド処理（`codex-control job steer`等）を短いタイムアウトの実行と混在させない。完了を評価する作業はフォアグラウンドで実行する。
タイムアウトには独立したsystemd timerも設定し、サーバーの強制終了後も停止期限を守る。
強制終了時の結果確定やBash状態の復元は行わない。

通信失敗時は再実行する前にresultを使う。確定済みならrunと同じ要約を返し、detail=trueで完全なパス・識別子・計測値を含める。
未確定はstate=running、所有者も結果も失われた場合はstate=unknown、ログ削除済みはstate=expiredを返す。
履歴はサーバー再起動後も残る。rerunは副作用を繰り返すため、通常のrunと同じ実行許可が必要。

共通の環境設定はCodexユーザー設定の`shell_environment_policy.set.BASH_ENV`を参照し、
未指定時はサーバー起動時のBASH_ENVを継承する。Bashの起動時に一度だけ読む。
Codexからの呼び出しではMCPメタデータの`threadId`（未指定時はサーバー環境の`CODEX_THREAD_ID`）をBash起動時および`reset`後の`CODEX_THREAD_ID`へ引き継ぐ。
従来のset_env・bashrc登録ツールと圧縮フックは削除した。export・unset・sourceを直接使う。
旧登録内容は自動適用しない。履歴DBは従来と同じ
`$XDG_STATE_HOME/blocking-shell`（既定`~/.local/state/blocking-shell`）に置き、
`BLOCKING_SHELL_STATE_DIR`で変更できる。

内部通信にはFD 197・198と`__blocking_shell_`で始まる名前を予約する。
これらを変更しない。コードはBashのトップレベルでsourceされ、関数やサブシェルでは包まない。

長い類似コマンドが同じ会話・cwdで繰り返される場合は、任意の`suggestion`で共通化を提案する（提案計算が失敗しても実行結果の保存・返却は継続し、`suggestion_error`に記録する）。
400文字以上・32 KiB以下のBash/Python本文を対象に最近64候補を保持し、3回目に一度だけ通知する。
コマンドの書換えや自動実行は行わない。

## 開発時の検証

TMPDIRを既存の一時保存先に設定して実行する。実MCP通信とsystemdを使用する。

```sh
uv run --script plugins/blocking-shell/tests/test_startup.py
uv run --script plugins/blocking-shell/tests/test_repl.py
uv run --script plugins/blocking-shell/tests/test_lifecycle.py
uv run --script plugins/blocking-shell/tests/test_thread_env.py
uv run --script plugins/blocking-shell/tests/test_recovery.py
uv run --script plugins/blocking-shell/tests/test_history.py
uv run --script plugins/blocking-shell/tests/test_patterns.py
uv run --script plugins/blocking-shell/tests/test_suggestions.py
```

`tests/smoke_codex.py`は明示的な実行時のみCodex利用枠を使い、実Codexでビルドと直接呼び出しを確認する。
`experiments/template_similarity.py`は取得済みの履歴に対するオフライン分析であり、コマンドは実行しない。

エージェント向けの手順は[スキル](plugins/blocking-shell/skills/blocking-shell/SKILL.md)、
未解決の制約は[TODO](TODO.md)を参照。MIT License。
