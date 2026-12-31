# 変更履歴

0.11.3 からの版の番号は、対応する `delta_trace_db` と同じです。このパッケージだけの更新には、Python版は `0.11.3.post1`、Dart版は `0.11.3+1` のように枝番を付けます。
0.6.0 からの版は、Python版と Dart版の両方です。

## 0.12.0

**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- `delta_trace_db` 0.12.0 に合わせました。JSON のクエリの誤った型の値や、100段を超える入れ子の条件を断るなど、互換性のない変更があります。
  詳しくは、`delta_trace_db` の変更履歴を見てください。
- `history()` は、復元できないクエリがあっても止まらず、その確定の `query` か `cause` を空にして、新しい `HistoryEntry.error` に理由を入れるようにしました。
  0.11.4 までに保存したクエリに、今は断る値が含まれているときに起こります。クエリを再実行する前に、`error` を確かめてください。
- `patch` で、上限より1段深いデータを保存できた不具合を直しました。
- Dart版: 文字列の大小を Python版と同じ順（Unicode のコードポイント順）にしました。絵文字などを含む値での `>` や `<` の検索にも、索引を使うようになりました。

## 0.11.4.post3（Python版）、0.11.4+3（Dart版）

**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- `collection_permissions`（Dart は `collectionPermissions`）を指定した `UndoQuery` で、権限の確認に抜けがあった問題を直しました。
  権限の無いコレクションの確定を取り消そうとしたときに衝突情報から中身や変更理由が漏れること、また権限無しでコレクションの削除や連番の変更ができることを防ぎました。
  コレクションを新しく作った確定を取り消して、コレクションごと消えるときにも、`removeCollection` の権限が必要になります。
- `collection_permissions`（Dart は `collectionPermissions`）を指定した `HistoryQuery` で、複数のコレクションにまたがる確定から、
  他のコレクションの変更理由（`cause`）やコピー元の名前などが漏れることがある問題を直しました。
- 細工されたデータベースのファイル（ログの目次 `.dtx` の巨大な展開、壊れた見出しや位置、余分な `log-*` ファイルなど）や、
  極端に深い・範囲外のクエリ入力で、メモリを使い切ったり想定外のエラーで止まったりする問題を直しました。
- `HistoryQuery` の `item_node`（Dart は `itemNode`）で、1つのトランザクションに新規作成と更新、または大きな要素への複数の変更や削除が含まれるときに、
  エラーになったり変更が二重に反映されたりする不具合を直しました。
- `patch` に `return_data=True`（Dart は `returnData: true`）を指定したとき、返した要素の入れ子の値を書き換えると、複製した別コレクションのキャッシュにも影響することがある不具合を直しました。
- Python版: 複数のスレッドから同時に使うときの競合（`execute_dry_run` と `patch` によるキャッシュの破壊、ログの目次の共有、ログ切り替え直後の履歴検索、リスナーの登録・解除、`LocalServer` の `query` ツールでの書き込み排他）と、`.dtt` のファイルハンドル・辞書の後始末の漏れを直しました。
- Dart版: 非同期版の `close()` が、直前に頼んだ `createSavepoint` や `purgeHistory` を途中で止めてしまう不具合と、`Isolate.spawn` 失敗時のポートの閉じ忘れ、`merge` での I/O 例外の握りつぶし、`formatTime` の年の範囲確認、空の `cause` を含む `UndoQuery.fromDict` の扱いを直しました。
- Dart版: `HistoryQuery` の `limit` に極端に大きな値を指定するとエラーになる不具合と、中身の壊れたログの目次を2回目に調べたときに、
  エラーではなく「履歴なし」になる不具合を直しました。
- 複数のコレクションを変えた確定を取り消すと、取り消しの `cause` がその全てのコレクションの履歴に出ることと、`copyCollection` と `merge` の `cause` が元のコレクションの権限の無い人にも見えることを、説明と Agent Skill に書きました。

## 0.11.4.post2（Python版）、0.11.4+2（Dart版）

**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- 前の版のシンボリックリンクの確認に抜けがあり、ログの番号を細工すると、フォルダの外のファイルを上書きできる問題を直しました。
  データベースのフォルダの中にシンボリックリンクがあれば、名前によらず、開かずに `DiskDatabaseError`（Dart は `DiskDatabaseException`）にします。
- `MANIFEST` の `log` と `next_file` が 1 から 99999999 の整数であることも確かめるようにしました。

## 0.11.4.post1（Python版）、0.11.4+1（Dart版）

**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- 細工されたデータベースを開いて複製やバックアップを作ると、フォルダの外のファイルを上書きするおそれがある問題を直しました。
  `MANIFEST` と復元の起点にあるデータファイルの名前を確かめ、正しい形でなければ `CorruptedError`（Dart は `CorruptedException`）にします。
- 細工されたシンボリックリンクを含むデータベースを開くと、フォルダの外のファイルを上書きするおそれがある問題を直しました。
  データベースが使うファイルがシンボリックリンクなら、開かずに `DiskDatabaseError`（Dart は `DiskDatabaseException`）にします。
  フォルダ自体は、これまでどおりリンクでもかまいません。
- Python版: `MANIFEST` の `commit` が整数であることも確かめるようにしました。

## 0.11.4

**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- `delta-trace-db`（Dart は `delta_trace_db`）0.11.4 に合わせました。機能は変わりません。
- README に、Python版と Dart版の相互のリンクと、AI 向けのスキルの導入コマンドを加えました。
- `delta_trace_db` のスキルを案内する、AI 向けの小さなスキル（Agent Skill）を、両方のパッケージに同梱しました。

## 0.11.3.post1（Python版）、0.11.3+1（Dart版）

**変換しないデータベースのファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- 読み書きの途中でデータを変換する関数（`encode` と `decode`）を、開くときに渡せるようになりました。全てのファイルを暗号化できます。
  AES-GCM の見本は `python/example/encryption.py` と `encryption_example` です。指定しなければ、これまでと同じです。
- `verify` が、書き終えた古いログの先頭の破損も見つけるようになりました。
- Python版: `compaction="thread"` のとき、データベースを閉じた後もファイルが開いたまま残ることがある問題を直しました。
- Python版: 復元の起点（`savepoint-*.dts`）が壊れていて、開くのに失敗したとき、ログのファイルが開いたまま残る問題を直しました。
- サーバーの見本（`python/example/server.py`）を加え、README と AI 向けの説明を改良しました。

## 0.11.3

最初の公開版です。`delta_trace_db` の版と対応が分かるように、0.7.0 の次を 0.11.3 にしました。

`delta-trace-db` 0.11.3 に合わせました。**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- `delta-trace-db`（Dart は `delta_trace_db`）0.11.3 が要ります。内部の処理も使うので、試験をした版だけに絞りました。
- **`searchText` と `HistoryQuery` の `text` は、1000文字までになりました。** 超えると、クエリが失敗します。長い文章では、データの量に応じて時間がかかるためです。
  Dart版で、「ー」で終わる約3万3千文字以上の言葉を渡すと、例外が起きる不具合もなくなります。
- `Permission` の `deny_regex`（Dart は `denyRegex`）を真にすると、`FieldMatchesRegex` を含むクエリを断ります。`HistoryQuery` の `item_node`（`itemNode`）も同じです。

## 0.7.0

Python版も Dart版も、Windows、macOS、Linux で使えるようになりました。**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- Python版: Windows で使えます。`dtdb` コマンドと MCP サーバーも動きます。OS による違いは、[説明](python/README_JA.md#os-による違い)にあります。
- Python版と Dart版: macOS で、確定したときの書き切りを確かなものにしました。電源断で、直前の変更が消えることを防ぎます。
  Dart版では全ての書き切りが、Python版ではフォルダの書き切りと一部のファイルが、ディスクの中の一時的な記憶までで終わっていました。
- Python版: macOS での `dtdb` のサーバーの置き場所を、一時フォルダから、利用者のフォルダの `.delta_trace_db_disk` に変えました。
  大文字と小文字の書き方が違うパスでも、同じサーバーにつながります。
- Python版: `dtdb` のサーバーが終わる瞬間に送った命令は、実行されなかったことを確かめて、自動で送り直します。前の版では、macOS でまれに失敗しました。
- Python版: `close()` の後は、閉じたオブジェクトを持ったままでも、データベースのファイルを開いたままにしません。
- Python版: 1つの実行ファイルにまとめたアプリ（PyInstaller など）では、整理をスレッドで行います。前の版では、整理のたびにアプリ自身を起動していました。

## 0.6.1

`delta-trace-db` 0.11.2 に合わせました。**ファイル形式は変わりません。** 前の版のデータベースは、そのまま開けます。

- `delta-trace-db`（Dart は `delta_trace_db`）0.11.2 以上、0.12 未満が要ります。
- Python版: `max_result_bytes` の大きさを、小数を Dart版の書き方で数えるようになりました。`1e16` や `1e-7` のような小数があるときに、
  Python版と Dart版で返る件数が違うことがなくなります。Python版では、返る件数が前の版と変わることがあります。
- 使い方の説明を見直しました。

## 0.6.0

`delta-trace-db` 0.11.1 に合わせました。**ファイル形式は変わりません。** 0.1.0 から 0.5.0 のデータベースは、そのまま開けます。

### 使う側に影響する変更

- `delta-trace-db`（Dart は `delta_trace_db`）0.11.1 以上、0.12 未満が要ります。
- `delta_trace_db` に同じものが入ったので、`ExtraQuery`、`EnumExtraQueryType`、`ExtraQueryResult` と、このパッケージの `FieldUpdate`、
  `EnumFieldUpdateType` を無くしました。`RawQueryBuilder.patch(...).build()` などと、`QueryResult` を使ってください。書き換えの表は、
  [前の版からの更新](docs/UPDATING.md)にあります。JSON の形は同じです。
- **`patch`、`patchOne`、`upsert`、`searchText` は、それぞれの権限が要ります。** 0.5.0 では、`update`、`add`、`search` の権限で使えました。
  `delta_trace_db` と同じにしたものです。`patch` は、項目を消すこともできるためです。
- JSON のクエリの値が間違っているときは、`QueryFormatError` になり、どこがどう間違いかを知らせます。
  `HistoryQuery` と `UndoQuery` も同じです。
- Dart版: 条件の JSON に `value` が無いと、エラーになります。0.5.0 では null と比べていたので、`delete` で、その項目を持たない要素まで
  消えることがありました（`delta_trace_db` 0.11.0 の修正）。
- `HistoryQuery` と `UndoQuery` は、これまでどおりディスク保存版だけの機能です。

### 加えたもの

`delta_trace_db` 0.11 の次の機能が使えます。結果は、インメモリ版と同じです。

- `getSchema`。一部だけを調べる指定（`limit`）では、調べる要素だけを読みます。
- `DryRunQuery`（`execute_dry_run`、`executeDryRun`）。ディスクには何も書きません。Python版では、他のクエリも待たせません。
- `withWarnings`、`resultFields`、`maxResultBytes`。大きさを決めたときは、返す分だけを読みます。
- MCP サーバーと `dtdb` の `query` で、`DryRunQuery` と `getSchema` が使え、間違いと思われるところを知らせます。

### 直した不具合

| 何が起きていたか | 言語 | データへの影響 |
|---|---|---|
| `UndoQuery` の JSON で `"skipConflicts": "false"`（文字列）と書くと、真とみなされた。断られるはずの取り消しが、一部だけ行われた。`HistoryQuery` の `oldestFirst` と `withChanges` も同じ | Python | **あり**（取り消しの内容が、指定と違う） |
| `searchText` と `HistoryQuery` の言葉に長い文章を渡すと、長さの2乗の時間がかかった。2万文字で約6秒。言葉は利用者が書くので、サーバーを止められる | 両方 | なし |
| 上と同じことが、漢字だけが長く続く文章と、`_` や `-` が長く続く文章（Dart だけ）でも起きた | 両方 | なし |
| 許される深さ（100段）の端に NaN か無限大がある要素を、自分で書き出した JSON から取り込めなかった | Python | なし（取り込みが失敗し、何も変わらない） |
| MCP の `find` で、整数と小数が混ざった項目で並べ替えると、理由の分からないエラーになった | Python | なし |
| `patch` の失敗の理由が、最初に失敗した要素のものではないことがあった | Python | なし |
| `HistoryQuery` の JSON で、`withChanges` と一緒に `"maxChanges": null` と書くと、例外になった | Python | なし |

速さは、変わっていません（Python版の `bench/bench.py`、5万件で比較）。

## 0.5.0 まで

[docs/UPDATING.md](docs/UPDATING.md) にあります。
