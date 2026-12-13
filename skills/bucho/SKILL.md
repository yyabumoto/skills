---
name: bucho
description: 開発フローのスキル migiude を改善するための監査。過去の Claude Code のセッション履歴（~/.claude/projects の JSONL）のうち migiude が読み込まれたセッションを前処理スクリプトで会話の記録にし、サブエージェントで並列に分析して、根拠付きの改善提案（追加、強化・書き直し、削除・緩和）をレポートにまとめる。ユーザーが ID で選んだ提案だけ migiude を書き換えて PR を作り、個人の CLAUDE.md・rules・メモリから migiude でカバー済みの記述を削除する。skills リポジトリの中で手動で起動する。「bucho」「/bucho」「migiude を監査して」「過去のセッションから migiude の改善点を探して」「migiude の改善提案を出して」のような依頼で発動する。migiude を使った開発の依頼、変更内容が決まっている migiude の修正、セッション履歴の単なる検索には使わない。
---

# bucho: migiude の監査

migiude を良くするための監査。過去のセッションで migiude が守られなかった・足りなかった・過剰だった箇所を、セッションの実例を根拠に提案する。見るのは、タスクでエージェントがどう動き、その成果にユーザーがどう反応したか。

- skills リポジトリ（migiude の配布元）の中で実行することを想定している。起動したリポジトリが skills リポジトリかどうかは機械的に判定しない。
- リポジトリのルートで起動する。作業フォルダをルートの `.bucho/` に置き、分析のサブエージェントに Read で読ませるため（サブディレクトリで起動すると、作業フォルダが起動した場所の外になる）。
- 起動は手動のみ。
- レポート、所見、コミット、PR の文章は `skills/migiude/references/writing.md` に従う（日本語、常体、経緯を書かない）。

## 1. 範囲を決める

範囲を決める前に、記録の場所を決め、ディレクトリを作って記録を読む。記録の形式は [references/formats.md](references/formats.md) の「記録ファイル」。

- 記録の場所は、ユーザーが指定していればそのディレクトリ、指定がなければ `~/.local/state/claude-skills/bucho/`。指定がないときに場所を聞かない。以下の `<記録の場所>` には `~` を展開した絶対パスを入れる（Read と Write に渡すため）。
- 次でディレクトリを作る。レポートと記録には発言の抜粋と消した個人設定の全文が溜まるので、所有者だけが読み書きできる権限で作る（`umask 077` にすると、途中のディレクトリも同じ権限になる）。もとからあるディレクトリの権限は変えない。

  ```bash
  (umask 077; mkdir -p "<記録の場所>"); echo "exit=$?"
  ```

  0 以外なら、ディレクトリを作れない。この監査では記録の場所に書かない（レポートは 5 で一時フォルダに置き、記録は 8 で書かない）。Write で途中のディレクトリを作ると、所有者だけの権限にならないおそれがあるため。
- `<記録の場所>/bucho-state.json` を Read で読む（作れなかったときも読む）。
  - 読めた: 「記録がある」とする。
  - ファイルが存在しない: 初回。記録の無い前提で進める（ファイルは 8 で作る）。
  - 拒否された、ほかのエラー、壊れている: 記録を読めない。記録の無い前提で進め、8 で記録を書かない（あるかもしれない記録を上書きしないため）。
- 結果をユーザーに伝え、返事は待たずに進める。
  - 記録の場所の絶対パスと、記録の状態（ある／初回／読めない）。
  - 指定された場所で初回だったときは、指定した場所に記録が無かったことを伝え、打ち間違いなら言い直してもらう。
  - 作れない・読めないときは、失敗した操作と出力（`Operation not permitted`、Read の拒否のメッセージなど）、この監査で起きること、必要なアクセス（[references/troubleshooting.md](references/troubleshooting.md)）。監査は止めずに続ける。アクセスを付けて起動し直すかは、ユーザーに任せる。この監査で起きることは次のとおり。
    - 記録を読めない: 前回の監査位置と保留の提案を引き継げない。
    - ディレクトリを作れない、または記録を読めない: 今回の採否と監査位置が残らない。
    - ディレクトリを作れない: レポートは一時フォルダに置く。読めた記録の監査位置と保留の提案は使う。

次の順で決める。既定の範囲は設けない。

1. ユーザーが範囲（セッション ID、パス、プロジェクト、期間）を指定していれば、それを前処理スクリプトの引数にする（`--session`、`--path`、`--project`、`--since`、`--until`）。
2. 指定がなく、記録に前回の監査位置（`cursor`）があれば、`--since <cursor>` で読む。
3. どちらもなければ、範囲をユーザーに聞く。聞くときは指定のしかたの例（「12 月 1 日以降」「このプロジェクトの直近 1 週間」「セッション ID」）を添える。

前回までの `pending`（返事の無かった）提案は、範囲に関わらず記録から一覧に戻す（[references/audit.md](references/audit.md) の「集約の手順」7）。範囲は新しい根拠を探すためのもので、保留中の提案を出すかどうかには関わらない。

## 2. 前処理

1. 最新の origin/main と tag を取得し、作業ツリーの `skills/migiude` が最新の migiude（`origin/main`）と同じ中身かを確かめる。前処理（3）より前に確かめるので、ここで止めても前処理が無駄にならない。tag は版の特定と照合に、origin/main は PR の派生元にも使う。

   ```bash
   git fetch origin --tags; echo "exit=$?"
   ```

   0 以外なら、原因（ネットワーク、認証など）を伝えて止める。取得できないまま進むと、次の比較が古い `origin/main` と比べて通り、7 で古い版を基準に個人設定を消しうる。

   ```bash
   git diff --quiet origin/main -- skills/migiude; echo "exit=$?"
   git status --porcelain --untracked-files=all -- skills/migiude; echo "exit=$?"
   ```

   - `git diff` が 0 で、`git status` の出力が空（未追跡のファイルも無い）なら、ローカルの `skills/migiude/`（リポジトリのルートからの相対パス。チェックアウトしているブランチは問わない）を最新の migiude として、3 のブリーフと 4 の集約、7 の照合で参照する。
   - `git diff` が 1 か、`git status` に出力があるなら、ローカルが古いか手元で書き換え中（未追跡のファイルを含む）なので、止めて最新化（`origin/main` に追いつかせるか、書き換え中の変更を片付ける）をユーザーに頼む。
   - `git diff` がそれ以外（128 など）なら、`origin/main` が無い、リポジトリのルートで起動していないなど、比べられていない。stderr を添えて原因を伝え、止める。

   古い版や書き換え中の版で進むと、3 の分析も 7 の照合も誤る。
2. 作業フォルダを、リポジトリのルートの `.bucho/<YYYYMMDD-HHMMSS>/` に作る。`.bucho/.gitignore` が無ければ `*` の 1 行で作る（中身を git が追跡しないようにし、リポジトリのファイルには手を入れない）。前処理の出力（会話の記録）とサブエージェントのメモを、分析の間だけここに置く。レポートはここに置かない（5）。

   ```bash
   w="$(git rev-parse --show-toplevel)/.bucho/$(date +%Y%m%d-%H%M%S)"; mkdir -p "$w" && { test -f "${w%/*}/.gitignore" || printf '*\n' > "${w%/*}/.gitignore"; }; echo "exit=$?"; echo "$w"
   ```

   作業フォルダを作れなければ、原因を伝えて止める（[references/troubleshooting.md](references/troubleshooting.md)）。
3. 次を実行する。スクリプトはこのスキルのディレクトリの `scripts/preprocess.py`。見つからなければリポジトリの `skills/bucho/scripts/preprocess.py` を使う。出力先の `pre` はスクリプトが作る。

   ```bash
   python3 <scripts>/preprocess.py <範囲の引数> --repo . --only-migiude --out-dir "<作業フォルダ>/pre"; echo "exit=$?"
   ```

4. 終了コードで分ける。
   - 0: 続ける。`index.json` の `warnings` と `totals`（`unreadable_files`、`bad_json_lines`、`oversized_lines`、`empty_sessions`、`non_human_user_lines`、`unverified_version_sessions`、`unverified_version_sessions_not_written`、`unrecognized_types`）を確かめ、0 でない件数と warnings はレポートの「対象」の節に書く。次の 3 つは、どれも行の形式が前処理の想定と違うかもしれない印なので、まとめて「取りこぼしのおそれ」として「対象」に書き、ユーザーに伝える。3 つとも、出力しなかったセッション（中身が無い、`--only-migiude` で外した）の分も数えてある。形式が変わって migiude の読み込みやイベントを検出できないと、セッションが出力から黙って外れうるため。
     - `warnings` の `sessions recorded by Claude Code versions whose format is not verified`（`totals.unverified_version_sessions`。うち出力しなかった数は `unverified_version_sessions_not_written`）: 形式を確かめていない版のセッションがある。
     - `warnings` の `user lines with unknown turnOrigin` や `unknown origin.kind`: 形を確かめていない由来の user 行を発言にしなかった。人の発言を取りこぼしているおそれがある。
     - `warnings` の `lines of unrecognized types were not read`（`totals.unrecognized_types`）: 形を確かめていない種類の行を読まなかった（形を確かめた種類は `claude_format.py` の `KNOWN_NON_EVENT_TYPES`）。会話の行が新しい種類で記録されているおそれがある。
   - 2: 範囲の引数か出力先の誤り。stderr の内容を直して実行し直す。
   - 3: 対象のファイルを 1 つも開けなかった。[references/troubleshooting.md](references/troubleshooting.md) に従い、読めない場所と進め方をユーザーに伝えて止める。
   - それ以外（1 など）: スクリプトの不具合。stderr を添えて伝え、止める。
5. migiude が読み込まれたセッションが 0 件なら、その旨と範囲を伝え、3（分析）を飛ばす。
   - 記録に `pending` の提案があれば、4〜6（集約、レポートと一覧、採否と PR）は記録の提案だけで行う。
   - 無ければ 4〜6 も飛ばして 7（個人設定の削除）と 8（記録）に進む。レポートは「対象」「個人設定の削除」「削除候補」の節だけで書く（7 で消す前に対象を載せるため）。

セッション履歴の JSONL の行の形式は Claude Code の内部形式で、版ごとに変わる（[公式ドキュメントの "Where transcripts are stored"](https://code.claude.com/docs/en/sessions.md)）。前処理の形式に依存する判定は `scripts/claude_format.py` に集め、形式を実データで確かめた版の範囲を `VERIFIED_CLAUDE_CODE_VERSIONS` に、形を確かめた行の種類を `KNOWN_NON_EVENT_TYPES` に置いてある。上の警告が出たら、レポートで形式の更新を提案し、着手はユーザーの指示を待つ。更新するときは、`claude_format.py` が読む行の種類とキー（`type`、`message.content` のブロック、`isMeta`・`origin`・`turnOrigin`・`toolUseResult` など）を、新しい版の実データの行と突き合わせて確かめ、判定と確かめた版の範囲・種類の一覧を直す。これは skills リポジトリへの変更として、migiude に従って進める（監査とは別の作業にする）。

前処理や後の手順が、読み取りや書き込みの拒否で止まったときは [references/troubleshooting.md](references/troubleshooting.md) を見る。会話の記録（`index.json`、`meta.json`、part）の読み方は [references/audit.md](references/audit.md) の「会話の記録の読み方」、出力のスキーマはスクリプトの docstring（`python3 <scripts>/preprocess.py --help` で引数）にある。

## 3. 分析（サブエージェントに分担する）

- 1 つのセッションを 1 体のサブエージェントが分析する（[references/audit.md](references/audit.md) の「分担」）。複数のセッションを 1 体に渡さない。セッションをまたいで E 番号を取り違えないようにするため。
- サブエージェントが Read で読む migiude は、最新の版（ローカルの `skills/migiude/`）だけ。セッションの時点の版はブリーフに渡さない。サブエージェントは、当時あったはずのルールを `rule_at_session` の候補として挙げるだけにし、当時の版に実際にあったかは 4 の集約で監督が `git show <tag>:skills/migiude/<file>` で確かめる。
- 立てる前に、セッション数（立てるサブエージェントの数と同じ）、part の数、会話の記録の文字数（`index.json` の `transcript_chars`）の合計をチャットで伝える。合計が 1,000,000 文字以下なら返事を待たずに立てる。超えるときは、範囲を狭めるか、このまま進めるかを聞き、返事を待つ。
- セッションごとにサブエージェントを立て、[references/audit.md](references/audit.md) の「ブリーフの雛形」を埋めて渡す。メモの置き場所は `<作業フォルダ>/notes/<名前>.md`（`<名前>` は会話の記録の `sessions/<名前>/` と同じ。`notes/` は先に作っておく）。サブエージェントを裏で並列に動かせるなら並列にする。一度に動かすのは最大 4 体で、残りは終わり次第に立てる。
- サブエージェントは、そのセッションの part を先頭から順にすべて読み、part を 1 つ読み終えるごとに所見の候補をメモに書き足す。元の JSONL は読まない。分析は前処理の出力だけで完結させる。
- サブエージェントは migiude の書き換えも、メモ以外のファイルの変更もしない。返すのは所見の一覧だけ。
- サブエージェントがセッションを読み切れなかったときだけ、同じメモと残りの part を渡した続きのサブエージェントを立てる（[references/audit.md](references/audit.md) の「読み切れなかったときの引き継ぎ」）。同じセッションを同時に読むのは常に 1 体。

## 4. 集約

[references/audit.md](references/audit.md) の「集約の手順」で、所見を統合・選別し、提案 P1, P2, … を作る。根拠ごとに、`meta.json` の `entry_uuids` から元の行の `uuid` を引いておく（作業フォルダは後で消すため）。

## 5. レポートと一覧

- レポートを Markdown で書き、記録の場所に置いて、パスを伝える。1 でディレクトリを作れなかったとき、ここで書き込みが失敗したときは、一時フォルダ（`mktemp -d` で作る。作業フォルダとは別）に置き、失敗した操作と出力を添えて伝える。形式は [references/formats.md](references/formats.md) の「レポート」。
- チャットには ID 付きの一覧（[references/formats.md](references/formats.md) の「チャットの一覧」）を出し、「P1,P3 を採用」のように ID で選んでもらう。採否は bucho が決めない。

## 6. 採否と PR

- ユーザーが選んだ ID だけを採用する。文言の調整などの注文が付いたら、それに従う。1 件も採用されなければ PR は作らない。
- 採用分は、起動したリポジトリの中で `origin/main` から worktree を切り、migiude（このリポジトリの `skills/migiude/`）を書き換える。進め方は migiude に従う（ブランチ名、Conventional Commits、意味単位のコミット、監督モード）。migiude のタスク定義は、採用した提案の「変更案」と「入る場所」から作る。文言の変更なので、取り返しがつく変更として扱われる。
- 採用分は 1 本の PR にまとめ、提案ごとに 1 コミットにする。
- PR 本文とコミットメッセージには、提案ごとに「〇〇となっていたため、〇〇に変更」程度の、変更前の状態と変更の理由だけを書く。件数、セッション ID、リポジトリ名、発言の抜粋は書かない。
- リリースには関わらない（main へのマージで publish-skills のワークフローがタグを付ける）。

## 7. 個人設定の削除

監査のたびに行う（採用が 0 件でも、migiude が読み込まれたセッションが 0 件でも行う）。PR がある監査では PR の後に行う。手順は [references/cleanup.md](references/cleanup.md)。

- 照合の相手は最新の migiude（2 の 1 で `origin/main` と同じ中身だと確かめたローカルの `skills/migiude/`）。6 の PR はまだマージされていないので、照合に含めない（6 の書き換えは別の worktree で行い、ローカルの `skills/migiude/` は変えない）。
- 消すのは、効く場面が開発の依頼（migiude が発動する場面）に限られ、migiude ですでにカバーされている記述だけ。言語・文体・秘密情報・ツールの使い方のように場面を問わない記述は、migiude に同じルールがあっても消さない。
- 消す対象をレポートの「個人設定の削除」の節に全文で載せてから消す。
- リポジトリ内の CLAUDE.md / AGENTS.md は、削除候補としてレポートに載せるだけにする。

## 8. 記録と後始末

監査の位置と提案の採否を、記録の場所の `bucho-state.json` に書く（[references/formats.md](references/formats.md) の「記録ファイル」）。1 でディレクトリを作れなかったとき、記録を読めなかったときは書かず、書かなかったことを伝える。ここで書き込みが失敗したときは、失敗した操作と出力、残らなかったもの（今回の採否と監査の位置）を伝える。リポジトリには push しない。

- 採否: ユーザーが ID で答えたら、選ばれた ID を `adopted`、それ以外の ID を `rejected` にする。返事が無いまま終えるときだけ、すべてを `pending` にする。前回保留から戻した提案も同じ。
- 提案ごとに、一覧と PR に要る項目（種類、入る場所、要約、変更案、根拠の件数、根拠の位置（`session_id`、`turn`、`entry`、`uuid`））を残す。保留のまま次回に戻すときと、次回の集約で同じ提案の根拠を除くときに使う。
- 前回保留から戻した提案は、前回の要素を `carried` にして今回の要素に引き継ぐ。
- `cursor` は [references/formats.md](references/formats.md) の「cursor」の規則でだけ更新する。最後まで読めなかったセッション、所見を作れなかったセッション、メモを書けなかったセッションがあれば、それらより後には進めない。

最後に、作業フォルダ（`.bucho/<日時>/`）を消す（`.bucho/.gitignore` は残す）。レポートは 7 までで書き終わっていて、記録は作業フォルダを使わないので、消しても後の手順に影響しない。2〜8 のどこかで止めるときも、作業フォルダを作った後なら消してから止める。消したことと、レポートのパスを伝える。

```bash
rm -rf "<作業フォルダ>"; echo "exit=$?"; test ! -e "<作業フォルダ>"; echo "exit=$?"
```

消せなかったとき（終了コードが 0 でない、フックや権限の設定に止められた、後の `test` で残っていると分かった）は、繰り返し試したり別の方法で消そうとしたりしない。消せなかったパスと、ユーザーが手元で消すためのコマンド（`rm -rf "<作業フォルダの絶対パス>"`）を伝える。作業フォルダには会話の記録の全文（秘密情報を含みうる）が残っているので、消すまでコミットしないよう添える。

## 常に守ること

- 採否は bucho が決めない。
- 削除は、消す対象をレポートに載せてから行う。
- 会話の記録にはトークンなどの秘密情報が含まれうる（伏せ字にしない）。レポートとサブエージェントの所見に、秘密情報を書き写さない。作業フォルダの中身をコミットせず、監査の終わりに消す。
