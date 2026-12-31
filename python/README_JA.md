# delta_trace_db_disk

[delta_trace_db](https://pypi.org/project/delta-trace-db/) と同じクエリを実行できる、ディスク保存型のデータベースです。
サーバーで使うことを想定しています。

- クエリ、結果、権限の確認、集計、CSV、マージは `delta_trace_db` と同じです。クライアントの変更は要りません。
- 他のデータベースは要りません。依存パッケージは `delta-trace-db` だけです。
- クエリが成功を返した時点で、変更はディスクに保存されています。
- 履歴が残り、過去のどの時点の内容にも復元できます。
- AIが作業の記録に使うための機能があります。変更理由の検索、1回の変更だけの取り消し、一部だけの更新、ゆるい検索、
  MCPサーバーとコマンドです。
- Flutter Desktop のアプリやコマンドのプログラム用には Dart版があります。ファイルは同じ形式なので、どちらで作ったデータベースも、
  もう片方でそのまま開いて、続きを書けます。  
  → https://pub.dev/packages/delta_trace_db_disk

## 必要なもの

- Python 3.12 以上。Windows、macOS、Linux で使えます。
- `delta-trace-db` 0.12.0（試験をした版だけに対応します）

## 使い方

```sh
pip install delta-trace-db-disk
```

🤖 [Python 用の Agent Skill](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_py/tree/main/delta_trace_db/.agents/skills/delta-trace-db-python)には、このパッケージの使い方も入っています。
このパッケージには、そのスキルの場所を案内する小さなスキルを同梱しているので、`delta-trace-db` を依存に直接加えていなくても使えます。
プロジェクトで次のコマンドを実行すると導入できます。

```sh
uvx library-skills --claude
```

`--claude` は Claude Code 用です。ほかのアシスタントでは外せます。
API を毎回説明しなくても、AI コーディングアシスタントが両方のコードを正しく書けるようになります。

```python
from delta_trace_db import *
from delta_trace_db_disk import DeltaTraceDiskDatabase

with DeltaTraceDiskDatabase("/var/lib/myapp/db") as db:  # フォルダ。無ければ作成する
    db.execute_query(QueryBuilder.add(target="users", add_data=[...], serial_key="id").build())
    r = db.execute_query(RawQueryBuilder.search(target="users", query_node=FieldEquals("age", 30)).build())
```

サーバーでは、今までどおりクライアントから受け取った JSON を渡します。

```python
result = db.execute_query_object(json_from_client, collection_permissions=permissions)
return result.to_dict()
```

[example/server.py](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/python/example/server.py) は、FastAPI を使った小さなサーバーの見本です。権限の指定、
毎日のバックアップ、古い履歴の削除が入っています。

### インメモリ版からの移行

```python
db.import_dict(memory_db.to_dict())  # to_dict() を保存した JSON でも同じ
memory_db = db.to_memory()           # 逆方向
db.export_file("backup.json")        # 全体をメモリに載せずに、to_dict() と同じ JSON を書き出す
```

### 索引

よく検索する項目に索引を作ると、`==`、`<`、`<=`、`>`、`>=`、`FieldIn`（`auto_` の比較）が速くなります。結果は変わりません。

```python
db.create_index("users", "id")
db.create_index("users", "address.city")
db.list_indexes()
db.drop_index("users", "id")
```

### 重複を飛ばす追加

`skip_duplicate_keys` を指定した追加では、同じ値の要素が既にあるかどうかを、指定した項目だけを読んで調べます。
どれか1つの項目に索引があれば、少ない件数の追加では全体を走査しません。

```python
db.create_index("users", "email")
db.execute_query(QueryBuilder.add(target="users", add_data=[...], skip_duplicate_keys=["email"]).build())
```

### 復元と履歴

```python
db.restore_to("restored/before", commit_id=1200)          # その確定の直後
db.restore_to("restored/yesterday", time=some_datetime)   # その時刻（タイムゾーン付き）
for h in db.history():                                # 誰が、いつ、何をしたか
    print(h.commit_id, h.time, h.query)               # query はインメモリ版でも再実行できる
```

復元は別のフォルダに作られ、今のデータベースは変わりません。
`skip_duplicate_keys` で追加されなかった要素は、履歴のクエリには含まれません。
0.11.4 以前に保存した、今は使えない値を含むクエリは復元できず、`h.query` が `None`、`h.error` が理由になります。
再実行する前に、`h.error` が `None` であることを確かめてください。

履歴は、削除するまで残ります。長く使うときは、定期的に起点を作って古い履歴を削除してください。

```python
sp = db.create_savepoint()          # 復元の起点。ここから後への復元が速くなる
db.purge_history(keep_from=sp)      # 起点より前の履歴を削除する
db.purge_history()                  # 全ての履歴を削除し、消した値をファイルからも無くす
```

個人情報の削除を求められたときは、クエリで削除や `mask` をした後に、引数なしの `purge_history()` を呼んでください。
それまでは、履歴の中に元の値が残っています。別に作ったバックアップには影響しません。

### 変更理由の検索と、1回の変更の取り消し

```python
r = db.search_history(HistoryQuery("tasks", item_node=FieldEquals("id", 3), text="索引", with_changes=True, limit=10))
for c in r.commits:                     # 新しい順。誰が、なぜ、何をどう変えたか
    print(c["commitId"], c["cause"], c["changes"])

r = db.undo(UndoQuery(1200))            # 1200番の確定による変更だけを戻す。他の変更は残る
if not r.is_success:
    print(r.error_message, r.conflicts) # 後で変えられていたら、何も変えずに、誰が変えたかを返す
```

- `text` は `Cause` の `what`、`why`、`from`、`context` にある言葉です。全ての言葉が必要です。
- `item_node` は、一度でも条件に合ったことがある要素を探します。消した要素の履歴も見つかります。
- 取り消しは項目ごとに比べます。同じ要素の別の項目を他の人が変えていても、取り消せます。
  `skip_conflicts=True` なら、後で変えられていない分だけを戻します。
- リストの末尾に加えた変更は、その後に他の人が続きを加えていても、自分が加えた分だけを取り消せます。
- 1回のトランザクションにまとめた変更は、まとめて取り消されます。明細と合計のように、一緒に変えるものはトランザクションにしてください。
- `clear` や `renameField` のようにコレクション全体を変える操作は、その後に同じコレクションが変わっていたら取り消せません。
- 消した要素は元の順番に戻りますが、`serial_key` の連番は戻しません。
- 削除した履歴の中の確定は、検索も取り消しもできません。

**この2つのクエリは、ディスク保存版だけで使えます。** インメモリ版（`delta_trace_db`）に送ると、`Unsupported query class` の例外になります。

インメモリ版では、実行したクエリをサーバーの側で保存します。
[サーバーのサンプル](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_py_server_example)は、成功したクエリを `cause` も含めて1つずつファイル
（`success_query`）に保存します。履歴が必要なサーバーでは、それを読む専用のエンドポイントを用意すると、インメモリ版でも履歴を取得できます。
ディスク保存版は、履歴をデータベースの中に持っているので、クエリだけで検索と取り消しができます。

クライアントから JSON でも送れます。権限を渡した場合は、履歴には変更前の値が残っているので、許可を別に付けたときだけ動きます。

```python
db.execute_query_object(json_from_client, collection_permissions=permissions, allow_history=True)
```

**取り消し、`copyCollection`、`merge` の `cause` には、特定のコレクションの機密を書かないでください。** 複数のコレクションを変えたトランザクションを取り消すと、
その `cause` は、変えた全てのコレクションの履歴に出ます。履歴を許可した人なら、一部のコレクションの権限しかなくても読めます。
`copyCollection` と `merge` の `cause` も、作ったコレクションの履歴に出るので、元のコレクションの権限が無い人にも読めます。

インメモリ版のパッケージだけを使うクライアントにはクラスが無いので、JSON を自分で作って送ります。省いた項目は既定値になります。
`itemNode` と `cause` には、`delta_trace_db` の条件と `Cause` を `to_dict()`（Dart では `toDict()`）したものを、そのまま入れられます。

```json
{"className": "HistoryQuery", "target": "tasks", "itemNode": {"type": "equals_", "field": "id", "value": 3, "vType": "auto_"},
 "text": "索引", "withChanges": true, "limit": 10}
```

```json
{"className": "UndoQuery", "commitId": 1200}
```

結果も JSON のまま読んでください。`QueryExecutionResult.from_dict` では復元できません。成功したかは `isSuccess`、
見つかった確定は `commits`、取り消しで断られた理由は `errorMessage` と `conflicts` にあります。

### 一部だけの更新、あれば更新・なければ追加、ゆるい検索

`delta_trace_db` 0.11 のクエリです。書き方と結果は、インメモリ版と同じです。

```python
F = EnumFieldUpdateType
db.execute_query(RawQueryBuilder.patch("tasks", FieldEquals("id", 3), [
    FieldUpdate(F.append_, "log", values=["試験が通った"]),   # リストに加える
    FieldUpdate(F.increment_, "tries", 1),                    # 数を足す
    FieldUpdate(F.set_, "result.speed", "0.2 ms"),            # ネストした項目だけを書く
]).build())
db.execute_query(RawQueryBuilder.upsert("files", [{"path": "a.py", "status": "done"}], ["path"]).build())  # path が同じなら更新
r = db.execute_query(RawQueryBuilder.search_text("notes", "取り消しの設計", limit=5).build())               # 近い順
print(r.result, r.scores)
```

- `patch` は、1件でもできない変更（数にリストを足すなど）があれば失敗し、何も変えません。`patch_one` は最初の1件だけです。
- `upsert` は、`match_keys` の値が無い場合と、合う要素が既に2件以上ある場合は失敗します。`match_keys` のどれかに索引を作ると速くなります。
- `search_text` は、大文字と小文字、全角と半角、ひらがなとカタカナを区別しません。全ての言葉が無くても見つかります。
  送り仮名の違い（「取消」と「取り消し」）と、末尾の長音の違い（「サーバ」と「サーバー」）は、少し低い点で見つかります。
- `search_text` と `HistoryQuery` の `text` は、1000文字までです。超えると、クエリが失敗します。
- 意味の近さは分かりません（「削除」で「消す」は見つかりません）。同じ意味の言葉は、`"削除|消す|消去"` のように `|` でつないでください。
  つないだ言葉は、1つの言葉として数えます。
- 権限は、`patch`、`patchOne`、`upsert`、`searchText` のそれぞれに要ります。`update` や `search` の権限だけでは使えません。

### 試し実行、警告、概要、結果の大きさ

これも `delta_trace_db` 0.11 の機能で、インメモリ版と同じように使えます。

```python
q = RawQueryBuilder.delete("tasks", FieldEquals("status", "done")).build()
r = db.execute_dry_run(DryRunQuery(q))       # 変えずに、何が変わるかを調べる。ディスクにも書かず、他のクエリも待たせない
print(r.changes)                             # コレクションごとの、増える数、変わる数、消える数と、その例

q.with_warnings = True                       # 項目名の間違いなどを、結果の warnings で知らせる
q = RawQueryBuilder.get_all("tasks").build()
q.result_fields, q.max_result_bytes = ["id", "title"], 4000  # 返す項目と大きさ。続きは結果の next_offset から
db.execute_query(RawQueryBuilder.get_schema("*").build())    # 全てのコレクションの項目、型、値の例
```

`HistoryQuery` と `UndoQuery` は、試し実行できません。

### バックアップ

```python
db.backup("/backup/2026-12-26")                  # 動かしたまま複製できる。そのまま開ける
db.backup("/backup/small", history=False)        # 今の内容だけ
```

動作中のフォルダを `cp` などでそのまま複製しないでください。

### 状態の確認

```python
db.verify()  # 全てのファイル（作り直せる .dtx と .dtt を除く）を検査し、問題の一覧を返す
db.stats()   # ファイルの大きさ、整理の状況、開いたときに捨てた書きかけの大きさ
```

## AIから使う（MCP とコマンド）

`pip install` すると、`dtdb` コマンドが入ります（`python -m delta_trace_db_disk` でも同じです）。
MCP に対応したアプリには、次のように登録します。SDK などの追加の依存はありません。

```json
{"mcpServers": {"memory": {"command": "dtdb", "args": ["--db", "/home/me/ai-memory", "--as", "claude-1", "mcp"]}}}
```

Windows では、フォルダを `"C:\\Users\\me\\ai-memory"` のように書きます。

シェルからは、同じことがコマンドでできます。

```sh
export DTDB_PATH=~/ai-memory DTDB_ACTOR=claude-1
dtdb save tasks '{"title":"索引を直す","status":"open"}' --match title --why "速度の調査で見つけた"
dtdb patch tasks -w id=0 --set status=done --append log="0.2 ms になった" --why "計測で確認した"
dtdb find tasks "索引"
dtdb history tasks -w id=0 --changes
dtdb undo 2 --why "計測の条件が違っていた"
```

Windows の PowerShell 5.1 は、引数の中の `"` を取り除きます。JSON は `'{\"title\":\"a\"}'` のように書くか、`save` の要素に `-` を指定して、
UTF-8 のファイルを標準入力から渡してください（コマンドプロンプトなら `dtdb save tasks - --why "取り込み" < items.json`）。

最初の1つがデータベースのサーバーを裏で起動し、後のものは同じサーバーにつながります。そのため、複数のAIとコマンドが同時に使えます。
サーバーは、接続が無くなって10分たつと終わります。`dtdb stop` ですぐに止められます。

| 道具 | 内容 |
|---|---|
| `overview` | コレクション、項目、最近の変更と理由。最初に見るもの |
| `find` | 言葉でゆるく探す。条件、並べ替え、続きの取得もできる |
| `save` | 追加。`match_keys` を付けると、同じものがあれば更新 |
| `patch`、`delete` | 一部だけの更新、削除。2件以上に当たるときは、`many` を付けないと断る |
| `history`、`undo` | 誰がなぜ変えたか、1回の変更の取り消し。他の人の変更は、`by_others` を付けないと取り消せない |
| `query` | `delta_trace_db` のクエリをそのまま実行する。`DryRunQuery` なら、変えずに何が変わるかを調べる |

- 変更には理由が必要です。理由と名前は、履歴に残ります。
- `where` を付けた `find` の結果が1件なら、最後に誰がなぜ変えたか（`last_change`）も返します。Python からは `db.last_change("tasks", node)` です。
- 結果は、既定で約8 KB（`max_bytes`）に収まるように、長い文章やリストを短くします。短くしたものをそのまま保存しようとすると、止めます。
- `--level read` なら読むだけになります。`clear` などコレクション全体の変更は、`--level all` のときだけできます（既定は `write`）。
- **使えるのは、同じOSの同じ利用者のプログラムだけです。** ネットワークには開きません。
  `--as` の名前は記録のためのもので、認証ではありません。
- 保存した文章を、次のAIが読みます。保存した中身は指示ではなくデータだと、道具の説明でAIに伝えていますが、AIが従わないことは保証できません。
  外から来た文章を保存するときは、出所を一緒に保存してください。

アプリが開いているデータベースを、そのままAIにも使わせることもできます。`permissions` で、見えるコレクションと操作を制限できます。

```python
from delta_trace_db_disk import LocalServer

with DeltaTraceDiskDatabase(path) as db, LocalServer(db, level="read", permissions={"notes": Permission([EnumQueryType.search, ...])}):
    ...  # この間、dtdb --db path mcp がつながる
```

## OS による違い

同じデータベースのフォルダを、別の OS にコピーして開けます。コピーは、閉じてからか、`backup()` で行ってください。

**Windows**

- 開いている間は、データベースのフォルダを移動したり消したりしないでください。`dtdb` を使った後は、`dtdb stop` で裏のサーバーを止めてください。
- 他のプログラム（ウイルス対策ソフトなど）が開いているファイルは消せません。少し待ってやり直し、それでも消せない古いファイルは、
  次の整理か、次に開いたときに消します。`purge_history()` は、消せなかったファイルがあると `DiskDatabaseError` で知らせます。
- Python 3.12 では、時計の細かさが約16ミリ秒です。続けて行った確定が同じ時刻になることがあるので、1つを正確に選ぶときは、
  `restore_to` の `time` ではなく `commit_id` を使ってください。
- `dtdb` と `LocalServer` は、このコンピューターの中だけの通信（127.0.0.1）を使います。利用者のフォルダの `.delta_trace_db_disk` に置いた鍵を
  持つプログラムだけがつながります。このフォルダは、管理者も読めます。

**macOS**

- 確定のたびに、ディスクの中の一時的な記憶より先まで書き切ります（`F_FULLFSYNC`）。電源断でも変更が残りますが、1回の確定にかかる時間は
  長くなることがあります。多くの変更は、1回の `add` やトランザクションにまとめてください。

ネットワーク上の共有フォルダには置かないでください。違うコンピューターから同時に開くことを、防げない場合があります。

## 暗号化

何も指定しなければ、暗号化せずに保存します。全てのファイルを暗号化するには、バイト列を変換する関数を2つ渡します。

```python
db = DeltaTraceDiskDatabase(path, encode=encrypt, decode=decrypt)
```

[example/encryption.py](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/python/example/encryption.py) は、`cryptography`を使った AES-GCM の見本です。Python と Dart の見本で作ったデータベースは、
同じ鍵で互いに開けます。

- データベースを新しく作るときに指定し、その後も必ず指定します。既にあるデータベースを暗号化するには、新しいデータベースに `import_dict` で
  中身を移してください。履歴は移りません。
- バックアップと復元したデータベースも、暗号化されたままです。**`export_file` は、暗号化しない JSON を書きます。**
- 鍵を失うと、データベースもバックアップも開けません。鍵は、別の安全な場所に保管してください。
- `decode` は、AES-GCM のように、鍵やデータが違えば必ず失敗するものにしてください。鍵の違いは `DecodeError` で知らせ、何も変更しません。
- ファイルの名前と大きさ、確定の回数は、暗号化しても分かります。ファイルを古いものに差し替えられたことは、検出できません。
- 関数は複数のスレッドから同時に呼ばれるので、スレッドセーフにしてください。整理は同じプロセスのスレッドで行うので、その間は検索が少し待つことがあります。
- `dtdb` コマンドで直接開くことはできません。開いているプログラムの中で `LocalServer` を使うと、つなげます。

履歴とバックアップには、削除や mask をした値も残ります。履歴の古い値は `purge_history()` で消せますが、それより前に作ったバックアップには残ります。
暗号化するかどうかにかかわらず、フォルダを読めるユーザーを絞ってください。

## サーバーで使うときの注意

`delta_trace_db` のドキュメントにある次の注意は、ディスク版でも同じです。

- `update`、`updateOne`、`patch`、`patchOne`、`upsert`、`delete`、`deleteOne`、`renameField`、`mask` の権限があれば、検索の権限が無くても `returnData` で中身を読めます。
- 信頼できない利用者のクエリに `FieldMatchesRegex` を許すと、時間のかかる正規表現でサーバー全体が止まることがあります。
  `Permission([...], deny_regex=True)` にすると、これを含むクエリ（`HistoryQuery` の `item_node` も）を断ります。
- 正規表現の `\w`、`\d`、`$` などは、Dart版と結果が違うことがあります。`^[0-9]+$` のように、文字の範囲を書いてください。
- `.` を含む項目名は、条件や `skip_duplicate_keys` で指定できません。CSV を取り込んだ後に `renameField` で変えてください。

## 設定

| 引数 | 既定値 | 内容 |
|---|---|---|
| `sync` | `True` | 確定のたびに、ディスクに書き切るまで待つ。`False` にすると速くなるが、OS の停止や電源断で直前の変更が失われることがある（データベースは壊れない） |
| `compact_bytes` | 32 MB | ログがこの大きさになったら、裏で整理する。ログの分の変更はメモリにも載る |
| `compaction` | `"process"` | 整理を別プロセスで行う。プロセスを作れない環境では `"thread"`。`"manual"` なら `compact()` を呼んだときだけ |
| `cache_blocks` | 50,000 | 見出しをメモリに持つ塊（最大1000件）の数 |
| `encode`、`decode` | なし | 読み書きの途中でデータを変換する関数。[暗号化](#暗号化)を見てください |

## インメモリ版との違い

- 変更理由の検索（`HistoryQuery`）と、1回の変更だけの取り消し（`UndoQuery`）は、インメモリ版には無いクエリです。インメモリ版では、保存したクエリを使う側で読みます。
- **開けるのは1つのプロセスだけです。** 複数のワーカーで動かすサーバーでは、データベースを開く役を1つに決めてください。
  1つのプロセスの中では、複数のスレッドから使えます。`fork` する場合は、その後で開いてください。
- 保存できない値は失敗になります。64ビットを超える整数と、文字列でないキーです。
- `{"$float": "NaN"}` という形のマップを項目の値にすると、数値の NaN として保存されます（`"Infinity"` と `"-Infinity"` も同じ）。
  インメモリ版でも、保存して読み直すと数値になります。
- `collection()`、`raw`、`find_collection()`、`remove_collection()`、`from_dict()`、`clone()` はありません。
  中身を直接書き換える手段が無いためです。`collection_to_dict()`、`removeCollection` クエリ、`import_dict()`、`backup()` を使ってください。
- `collection_from_dict()` は、常にリスナーを維持し、何も返しません。
- `add_listener()` は、コレクションを作りません。インメモリ版では、無ければ空のコレクションができます。
- ファイルの読み書きに失敗した場合は、結果ではなく例外（`DiskDatabaseError` か `OSError`）になります。
- `WriteFailedError` で「開き直してください」と言われた場合は、閉じて開き直してください。保存済みの内容は失われません。

## 速度

`bench/bench.py` の結果です（4 コアの仮想マシン、Python 3.13、1件は約 280 バイト。実際の SSD では、書き込みの待ち時間が変わります）。

単位はミリ秒です。

| 操作 | メモリ 10万件 | ディスク 10万件 | 索引あり | メモリ 100万件 | ディスク 100万件 | 索引あり |
|---|---|---|---|---|---|---|
| 約1%が一致する検索 | 38 | 66 | 31 | 406 | 706 | 341 |
| 末尾の1件を `searchOne` | 34 | 43 | 0.07 | 356 | 441 | 0.1 |
| 1件を `updateOne` | 15 | 22 | 0.6 | 198 | 246 | 0.8 |
| 重複を調べて1件を追加 | 14 | 21 | 0.4 | 208 | 254 | 0.5 |
| 都市ごとに合計 | 335 | 389 | | 3424 | 4225 | |
| 1件の追加 | 0.02 | 0.15 | | 0.01 | 0.16 | |
| 全件の追加（1万件ずつ） | 360 | 1050 | | 5960 | 10590 | |

100万件の値は、メモリ版とディスク版を同時に動かして測りました。

開いて1回走査するだけのプロセスのメモリは、10万件で18 MB、100万件で24 MBでした（インメモリ版は115 MB、905 MB）。

AI向けの機能の速さです（`bench/bench_extra.py`、0.5.0。単位はミリ秒）。

| 操作 | 10万件、2万回の確定 | 100万件、1万回の確定 | 1万件、30万回の確定 |
|---|---|---|---|
| 索引で1件を `patch` | 0.2 | 0.3 | 0.2 |
| 1件を `upsert`（索引あり／なし） | 0.2 / 150 | 0.1 / 1050 | 0.3 / 50 |
| `search_text` で多くの要素にある言葉（最初／目印ができた後） | 1040 / 470 | 9800 / 5000 | 190 / 54 |
| 履歴: 理由の言葉で、新しい10件 | 2 | 2 | 2 |
| 履歴: どこにも無い言葉 | 120 | 290 | 2000 |
| 履歴: 1つの要素の全ての変更 | 130 | 1000 | 450 |
| 直前の確定の取り消し | 2 | 16 | 2 |
| 途中の確定の取り消し | 3 | 15 | 1 |

整理の間も、読み書きは続けられます。100万件で1000件をばらばらに更新した後の整理では、書き込みは99%が1.3ミリ秒以内、
最大2.6ミリ秒でした。整理のために書き込みを止めるのは1ミリ秒前後で、1万件ずつ追加し続けた場合の最大は52ミリ秒でした。

## 苦手なこと

- **全件に触れる処理は、件数に比例して時間がかかります。** 索引の無い検索、全件の並べ替え、集計です。
  並べ替えと集計は、使う項目の値を全てメモリに載せます。500万件のグループ集計では約2 GB、18秒かかりました。
- `search_text` は、多くの要素にある言葉では、その要素の文字列を毎回読みます。`query_node` で絞ると速くなります。
  珍しい言葉では、関係ない塊を飛ばします。飛ばすための目印は検索しながら少しずつ作るので、最初の数回は、逆に遅くなることがあります。
- `clear` や `renameField` など、コレクション全体の変更の取り消しは、近い起点から履歴をたどります。履歴が長いときは、`create_savepoint()` を時々呼ぶと速くなります。
- 変更理由の言葉が古い履歴にしか無いときは、残っている履歴を全て読みます。
- 長いリストへの追加（`append_`）は、差分だけを保存しますが、要素を読むたびにリスト全体を読みます。
  数千個を超える記録は、1つの要素のリストではなく、別々の要素にしてください。
- `merge` は、マージ元（`source`）のコレクションを全てメモリに載せます。
- Python のスレッドは同時に1つしか計算しないため、重い検索が続くと、他のクエリが数ミリ秒から数十ミリ秒待ちます。
- 1回の確定ごとに書き切りを待つため、書き込みの回数はディスクの速さで決まります。
  まとめられる変更は、1回の `add` やトランザクションにすると速くなります。

## 壊れたとき

- 電源断やプロセスの強制終了で書きかけになった末尾は、次に開いたときに捨てます。`stats()["dropped_bytes"]` で分かります。
- それ以外の破損は、開くとき、読むとき、`verify()` のどれかで `CorruptedError` になります。黙って読み飛ばすことはありません。
  ただし、最後の1回の確定だけが壊れた場合は、書きかけと区別できず、1つ前の状態になります。

## 変更点

[CHANGELOG.md](../CHANGELOG.md) にあります。前の版から更新するときの注意は [docs/UPDATING.md](../docs/UPDATING.md) を参照してください。

## 開発

    pip install -e . pytest
    pytest                                        # delta_trace_db の公開テストも、ディスク保存版の上で実行する
    python tests/random_queries.py 1 60           # インメモリ版との比較（種、秒数）
    python tests/random_extra.py 1 60             # 履歴と取り消しを、簡単な手本と比較
    python tests/kill_processes.py 1 60           # 強制終了
    python tests/power_loss.py 1 60               # 電源断の模擬
    python bench/bench.py 100000
    python bench/bench_extra.py 100000 20000      # 件数、確定の回数
    python bench/bench_weak_points.py text 100000 # 他に append と history

ファイル形式は [docs/FORMAT.md](../docs/FORMAT.md)、`delta_trace_db` の新しい版に合わせる手順は
[docs/DEVELOPMENT.md](../docs/DEVELOPMENT.md) にあります。

## サポート

このパッケージは、オープンソースプロジェクトとして私が個人的に開発・保守しています。
バグ報告や機能リクエストについては、GitHub Issues をご利用ください。

**有料サポート、コンサルティング、カスタム開発**
（例：優先サポート、設計アドバイス、実装支援）が必要な場合は、
下記までご連絡ください。

**合同会社シンプルアプリ**  
https://simpleappli.com/index.html

## バージョン管理について

版の番号は、対応する `delta_trace_db` と同じです。このパッケージだけの更新には、Python版は `0.11.3.post1`、Dart版は `0.11.3+1` のように
枝番を付けます。

## ライセンス

このソフトウェアはApache-2.0ライセンスの元配布されます。LICENSEファイルの内容をご覧ください。

Copyright 2026 Masahide Mori

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

## 商標など

- “Dart” and “Flutter” are trademarks of Google LLC.  
  *This package is not developed or endorsed by Google LLC.*

- “Python” is a trademark of the Python Software Foundation.  
  *This package is not affiliated with the Python Software Foundation.*

- GitHub and the GitHub logo are trademarks of GitHub, Inc.  
  *This package is not affiliated with GitHub, Inc.*
