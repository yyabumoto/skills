# 必要なアクセスと、足りないときの症状

bucho は、セッション履歴、個人の設定、skills リポジトリを読み書きする。サンドボックスや権限の設定によっては、そのどれかに届かず途中で止まる。権限の付け方は実行環境ごとに違うので、ここでは手順ごとに「どこに、どんなアクセスが要るか」と「足りないときに何が起きるか」だけを示す。足りないアクセスが分かったら、ユーザーに伝えて、付けるかどうかを任せる。

## 手順ごとに必要なアクセス

| 手順 | 対象 | 必要なアクセス | 足りないときの症状 |
|---|---|---|---|
| 2. 前処理 | `~/.claude/projects` | ディレクトリの一覧（`--project` と期間の指定で、プロジェクトのディレクトリを探すときに使う） | 対象が 0 件になる、または一覧が拒否される。`--path` でプロジェクトのディレクトリを直接渡すと、一覧なしで読める |
| 2. 前処理 | `~/.claude/projects/<プロジェクト>/` の下の `*.jsonl` | 読み取り | 1 つも開けなければ終了コード 3 で、`index.json` の `warnings` に `cannot open … Operation not permitted` が並ぶ。一部だけ開けないときは終了コード 0 で、`totals.unreadable_files` に件数が入る |
| 2. 前処理、3. 分析 | 作業フォルダ（リポジトリの `.bucho/<日時>/`。前処理の出力、メモ） | 作成と書き込み。サブエージェントからの読み取りとメモの書き込み | 作業フォルダを作れない。前処理の出力先を作れなければ終了コード 2 で、stderr に `error: cannot write out-dir: …`。サブエージェントが会話の記録を読めない |
| 3. 分析 | 作業フォルダの `notes/` | 裏で動くサブエージェントからの書き込み（許可を求められても答えられない） | メモが無い・空のまま終わる。所見の候補を文脈の中だけに持つことになり、長いセッションで失われうる。そのセッションは「読み切れなかったときの引き継ぎ」の状態 A で止まる |
| 2. 前処理 | skills リポジトリ | `git fetch origin --tags`（ネットワーク、認証） | 終了コードが 0 以外。止めて原因を伝える。進めると `origin/main` が古いまま次の比較（`git diff --quiet origin/main -- skills/migiude`）を通り、7 で古い版を基準に個人設定を消しうる。版の特定は手元の tag で行うので、欠けるのは取得できなかった新しい tag だけ（その期間のセッションは近い古い tag に寄る） |
| 2. 前処理 | skills リポジトリ | `git diff --quiet origin/main -- skills/migiude` と `git status --porcelain --untracked-files=all -- skills/migiude` | `git diff` が 1 か `git status` に出力があれば、ローカルの `skills/migiude` が古いか書き換え中なので、最新化を頼んで止める。`git diff` が 128 などなら比べられていない（`origin/main` が無い、リポジトリのルートで起動していない）ので、原因を伝えて止める |
| 2. 前処理 | セッション履歴の行の形式 | 前処理が想定する形式（`scripts/claude_format.py`。確かめた版の範囲は `VERIFIED_CLAUDE_CODE_VERSIONS`、形を確かめた行の種類は `KNOWN_NON_EVENT_TYPES`） | `warnings` に `sessions recorded by Claude Code versions whose format is not verified` か `lines of unrecognized types were not read` が出て、`totals.unverified_version_sessions` か `totals.unrecognized_types` が 0 でない。形式が変わっていると、発言・ツール呼び出し・シグナルを黙って取りこぼし、migiude の読み込みを検出できないセッションが出力から外れうる（外れた分は `unverified_version_sessions_not_written`）。監査は続け、レポートの「対象」に取りこぼしのおそれとして書き、形式の更新を提案する。着手はユーザーの指示を待つ。更新では、`claude_format.py` が読む行の種類とキーを新しい版の実データの行と突き合わせて確かめ、判定と確かめた版の範囲・種類の一覧を直す。skills リポジトリへの変更として、migiude に従って監査とは別に進める |
| 3. 分析 | ローカルの `skills/migiude/` | サブエージェントからの読み取り | 最新の migiude を読めず、ルールとの照合ができない |
| 4. 集約 | skills リポジトリ | `git ls-tree --name-only -r <tag> -- skills/migiude`、`git show <tag>:skills/migiude/<file>`、`git log -S`、`git merge-base --is-ancestor <commit> <tag>` | 当時の版を確かめられない（「確かめられなかった」に当たる）。根拠は外さず、「当時の版で確かめられず」の印を付けて strengthen に残す（[audit.md](audit.md) の「集約の手順」5） |
| 5. レポート | `mktemp -d` の一時フォルダ（記録の場所が無いとき） | 作成と書き込み（監督だけが使う） | レポートを書けない |
| 8. 後始末 | 作業フォルダ | 削除 | 作業フォルダが残る。消せなかったパスと、ユーザーが手元で消すコマンドを伝える |
| 6. 採否と PR | skills リポジトリ | worktree の作成、push、PR の作成 | PR を作れない |
| 7. 個人設定の削除 | `~/.claude/CLAUDE.md`、`~/.claude/rules/`、`~/.claude/projects/*/memory/` | 読み取りと編集 | 照合も削除もできない |
| 7. 個人設定の削除 | 監査したセッションの `cwd` のリポジトリの `CLAUDE.md` / `AGENTS.md` | 読み取り | 削除候補を出せない |

## 足りないときの進め方

- 前処理を実行できないなら、範囲の引数と出力先を埋めたコマンドをユーザーに渡し、手元で実行してもらう。出力先は作業フォルダの `pre`（エージェントとサブエージェントが読める場所）にする。
- メモを書けないなら、裏で動くサブエージェントが作業フォルダに書き込めるようにするかをユーザーに任せる。書けないまま進めたセッションは、レポートの「対象」に「メモを書けなかったセッション」として載せる。
- 個人設定を読めないなら、レポートの「個人設定の削除」に、照合できなかったファイルを「未判定」として載せる。推測で消さない。
- 読めなかった対象と、それによって判断できなかったことは、レポートの「対象」の節に書く。
