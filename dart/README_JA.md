# delta_trace_db_disk（Dart版）

[delta_trace_db](https://pub.dev/packages/delta_trace_db) と同じクエリを実行できる、ディスク保存型のデータベースです。
Flutter Desktop のアプリと、コマンドのプログラムで使うことを想定しています。

- クエリ、結果、権限の確認、集計、CSV、マージは `delta_trace_db` と同じです。
- 読み書きと検索は全て別の isolate で行います。重い処理の間も、アプリの画面は止まりません。
- クエリが成功を返した時点で、変更はディスクに保存されています。
- 履歴が残り、過去のどの時点の内容にも復元できます。1回の変更だけを取り消すこともできます。
- サーバー用には Python版があります。ファイルは同じ形式なので、どちらで作ったデータベースも、もう片方でそのまま開いて、続きを書けます。  
  → https://pypi.org/project/delta-trace-db-disk/
- 他のデータベースやネイティブのライブラリは要りません。

## 必要なもの

- Dart 3.8.1 以上（Flutter 3.32 以上）。試験をしたのは Dart 3.14 と Flutter 3.50.4 です
- `delta_trace_db` 0.12.0（試験をした版だけに対応します）

Windows、macOS、Linux で使えます。Web では使えません。Android と iOS では試していません。

## 組み込み方

```sh
flutter pub add delta_trace_db delta_trace_db_disk path_provider
```

コマンドのプログラムでは、`dart pub add delta_trace_db delta_trace_db_disk` とします。

🤖 [Dart 用の Agent Skill](https://github.com/MasahideMori-SimpleAppli/delta_trace_db/tree/main/skills/delta-trace-db-dart)には、このパッケージの使い方も入っています。
このパッケージには、そのスキルの場所を案内する小さなスキルを同梱しているので、`delta_trace_db` を依存に直接加えていなくても使えます。
プロジェクトで次のコマンドを実行すると導入できます。

```sh
dart run skills@ get
```

API を毎回説明しなくても、AI コーディングアシスタントが両方のコードを正しく書けるようになります。

## 使い方

```dart
import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:flutter/material.dart';
import 'package:path_provider/path_provider.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final dir = await getApplicationSupportDirectory();
  final db = await DeltaTraceDiskDatabase.open("${dir.path}/my_db"); // 無ければ作る
  runApp(MyApp(db: db));
}
```

データベースは、起動時に1回だけ開き、アプリ全体で共有してください。画面ごとに開くと、2つ目は開けません。

```dart
final r = await db.executeQuery<Map<String, dynamic>>(
  RawQueryBuilder.search(target: "users", queryNode: FieldEquals("age", 30)).build(),
);
if (r.isSuccess) print(r.result);
```

メモリ版との違いは、`await` が付くことだけです。`executeQueryObject` と `executeTransactionQuery` も同じです。
クエリは、呼び出した順に1つずつ実行されます。

### 画面の更新

```dart
@override
void initState() {
  super.initState();
  db.addListener("users", _reload); // 変更が保存された後に呼ばれる
  _reload();
}

@override
void dispose() {
  db.removeListener("users", _reload);
  super.dispose();
}

Future<void> _reload() async {
  final r = await db.executeQuery<Map<String, dynamic>>(query);
  if (!mounted) return; // 待っている間に、画面が閉じていることがある
  setState(() => _items = r.result);
}
```

動く見本が [flutter_example](../flutter_example) にあります。メモの追加、検索、削除、元に戻す操作と、10万件を追加しても
画面が止まらないことを試せます。

### Windows での置き場所

`getApplicationSupportDirectory()` の中に、専用のフォルダを作ってください。
`getApplicationDocumentsDirectory()`（ドキュメント）は、OneDrive で同期されていることが多く、同期するプログラムがファイルを開いたり、
書いている途中のものを複製したりするので、避けてください。ネットワークドライブも避けてください。

### 終わり方

ウィンドウを閉じてアプリが終わるとき、`close()` を呼ばなくても、成功を返した変更は残ります。
アプリを動かしたまま開き直すときや、フォルダを消すときは、`await db.close()` を呼んでください。

開発中の hot restart では、`close()` を呼ばなくても開き直せます。ただし Windows では、再起動の前に開いていたファイルが残って
消せないことがあり、その間は `purgeHistory()` が例外になることがあります。アプリを起動し直せば直ります。

### 例外

クエリの条件に合わないなどの失敗は、結果の `isSuccess` が偽になります。ファイルの問題は例外になります。

| 例外 | 意味と対応 |
|---|---|
| `DatabaseLockedException` | 既に開かれている。アプリの二重起動が多い。`open` は、`lockTimeout`（既定は3秒）まで待ってから、これを投げる |
| `CorruptedException` | ファイルが壊れている。バックアップから戻す |
| `UnsupportedFormatException` | 新しい版で作られたファイル |
| `WriteFailedException` | 保存できなかった（容量不足など）。変更は無かったことになる。以後の書き込みも断られるときは、閉じて開き直す |
| `FileSystemException` | フォルダに書く権限が無いなど |

最初の4つは `DiskDatabaseException` でまとめて受けられます。

### インメモリ版からの移行

```dart
await db.importDict(memoryDb.toDict()); // 保存してある JSON を jsonDecode したものでも同じ
final memoryDb = await db.toMemory();   // 逆方向
await db.exportFile("backup.json");     // 全体をメモリに載せずに、toDict() と同じ JSON を書き出す
```

### 索引

よく検索する項目に索引を作ると、`==`、`<`、`<=`、`>`、`>=`、`FieldIn`（`auto_` の比較）が速くなります。結果は変わりません。
索引は残るので、作るのは1回だけです。

```dart
if (!((await db.listIndexes())["users"]?.contains("id") ?? false)) {
  await db.createIndex("users", "id");
}
```

### 履歴、取り消し、復元

```dart
final h = await db.searchHistory(
  HistoryQuery(target: "tasks", itemNode: FieldEquals("id", 3), withChanges: true, limit: 10),
); // 誰が、なぜ、何をどう変えたか（新しい順）

final u = await db.undo(UndoQuery(1200)); // 1200番の確定による変更だけを戻す
if (!u.isSuccess) print(u.errorMessage); // 後で変えられていたら、何も変えずに理由を返す

await db.restoreTo(dest, commitId: 1200); // その時点の内容を、別のフォルダに作る
await db.restoreTo(dest, time: DateTime.now().subtract(const Duration(days: 1)));
// Windows の時計は細かくないので、続けて行った確定は同じ時刻になることがある。1つを正確に選ぶなら commitId を使う
await db.backup(dest); // 動かしたまま複製できる。そのまま開ける
```

コレクションを丸ごと入れ替えた変更を、行った順番と違う順番で取り消した後は、取り消せるはずの変更でも、まれに断られます。

履歴は、削除するまで残ります。長く使うときは、定期的に古い履歴を削除してください。

```dart
final sp = await db.createSavepoint(); // 復元の起点
await db.purgeHistory(keepFrom: sp);   // 起点より前の履歴を削除する
await db.purgeHistory();               // 全ての履歴を削除し、消した値をファイルからも無くす
```

クエリに `cause` を付けておくと、変更の理由が履歴に残ります。個人情報を消すときは、クエリで消した後に、引数なしの
`purgeHistory()` を呼んでください。それまでは、履歴の中に元の値が残っています。

**取り消し、`copyCollection`、`merge` の `cause` には、特定のコレクションの機密を書かないでください。** 複数のコレクションを変えたトランザクションを取り消すと、
その `cause` は、変えた全てのコレクションの履歴に出ます。履歴を許可した人なら、一部のコレクションの権限しかなくても読めます。
`copyCollection` と `merge` の `cause` も、作ったコレクションの履歴に出るので、元のコレクションの権限が無い人にも読めます。

**`HistoryQuery` と `UndoQuery` は、ディスク保存版だけで使えます。** メモリ版（`delta_trace_db`）の `executeQueryObject` に渡すと、
`Unsupported query class` の例外になります。

メモリ版では、実行したクエリを、サーバーなどの使う側で保存します。
[サーバーのサンプル](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_py_server_example)のように、`cause` も含めて保存しておき、
それを読む専用のエンドポイントを用意すると、メモリ版でも履歴を取得できます。ディスク保存版は、履歴をデータベースの中に
持っているので、クエリだけで検索と取り消しができます。

このパッケージを使わず、`delta_trace_db` だけを使うアプリから、ディスク保存版のサーバーへ送るときは、JSON を自分で作り、
結果も JSON のまま読みます。書き方は [python/README_JA.md](../python/README_JA.md) の「変更理由の検索と、1回の変更の取り消し」にあります。

### 一部だけの更新、あれば更新・なければ追加、ゆるい検索

`delta_trace_db` 0.11 のクエリです。書き方と結果は、メモリ版と同じです。

```dart
await db.executeQuery(RawQueryBuilder.patch(
  target: "tasks",
  queryNode: FieldEquals("id", 3),
  updates: [
    FieldUpdate(EnumFieldUpdateType.append_, "log", values: ["試験が通った"]),
    FieldUpdate(EnumFieldUpdateType.increment_, "tries", value: 1),
    FieldUpdate(EnumFieldUpdateType.set_, "result.speed", value: "0.2 ms"),
  ],
).build());
await db.executeQuery(RawQueryBuilder.upsert(
  target: "files", rawAddData: [{"path": "a.dart", "status": "done"}], matchKeys: ["path"],
).build());
final r = await db.executeQuery(
  RawQueryBuilder.searchText(target: "notes", text: "取り消しの設計", limit: 5).build(),
); // 点は r.scores
```

`searchText` と `HistoryQuery` の `text` は、1000文字までです。超えると、クエリが失敗します。

権限を使うときは、`Permission([...], denyRegex: true)` にすると、`FieldMatchesRegex` を含むクエリ（`HistoryQuery` の `itemNode` も）を
断ります。時間のかかる正規表現で処理が止まることを防げます。

細かい決まりは Python版と同じです。[python/README_JA.md](../python/README_JA.md) を参照してください。

### 試し実行、警告、概要、結果の大きさ

これも `delta_trace_db` 0.11 の機能で、メモリ版と同じように使えます。

```dart
final q = RawQueryBuilder.delete(target: "tasks", queryNode: FieldEquals("status", "done")).build();
final dry = await db.executeDryRun(DryRunQuery(q)); // 変えずに、何が変わるかを調べる。ディスクにも書かない
print(dry.changes); // コレクションごとの、増える数、変わる数、消える数と、その例

q.withWarnings = true; // 項目名の間違いなどを、結果の warnings で知らせる
final all = RawQueryBuilder.getAll(target: "tasks").build()
  ..resultFields = ["id", "title"]
  ..maxResultBytes = 4000; // 返す項目と大きさ。続きは結果の nextOffset から
await db.executeQuery(RawQueryBuilder.getSchema(target: "*").build()); // 全てのコレクションの項目、型、値の例
```

`HistoryQuery` と `UndoQuery` は、試し実行できません。

### 状態の確認

```dart
await db.verify(); // 全てのファイルを検査し、問題の一覧を返す（空なら正常）
await db.stats();  // ファイルの大きさ、整理の状況、開いたときに捨てた書きかけの大きさ
```

記録は、パッケージ `logging` の `delta_trace_db_disk` という名前で出ます。

## 暗号化

何も指定しなければ、暗号化せずに保存します。全てのファイルを暗号化するには、バイト列を変換する関数を2つ渡します。

```dart
final db = await DeltaTraceDiskDatabase.open(path, encode: encrypt, decode: decrypt);
```

[encryption_example](../encryption_example) は、`webcrypto`（Dart 3.13.3 以上）を使った AES-GCM の見本です。Python と Dart の見本で作ったデータベースは、
同じ鍵で互いに開けます。

- データベースを新しく作るときに指定し、その後も必ず指定します。既にあるデータベースを暗号化するには、新しいデータベースに `importDict` で
  中身を移してください。履歴は移りません。
- バックアップと復元したデータベースも、暗号化されたままです。**`exportFile` は、暗号化しない JSON を書きます。**
- 鍵を失うと、データベースもバックアップも開けません。鍵は、別の安全な場所に保管してください。
- `decode` は、AES-GCM のように、鍵やデータが違えば必ず失敗するものにしてください。鍵の違いは `DecodeException` で知らせ、何も変更しません。
- ファイルの名前と大きさ、確定の回数は、暗号化しても分かります。ファイルを古いものに差し替えられたことは、検出できません。
- 関数は同期のものにしてください。他の isolate にも送るので、送れないオブジェクトを中で使うことはできません。

履歴とバックアップには、削除や mask をした値も残ります。履歴の古い値は `purgeHistory()` で消せますが、それより前に作ったバックアップには残ります。
暗号化するかどうかにかかわらず、フォルダを読めるユーザーを絞ってください。

## 設定（`open` の引数）

| 引数 | 既定値 | 内容 |
|---|---|---|
| `sync` | `true` | 確定のたびに、ディスクに書き切るまで待つ。`false` にすると速くなるが、OS の停止や電源断で直前の変更が失われることがある（データベースは壊れない） |
| `compactBytes` | 32 MB | ログがこの大きさになったら、裏で整理する。ログの分の変更はメモリにも載る |
| `autoCompact` | `true` | `false` なら、`compact()` を呼んだときだけ整理する |
| `cacheBlocks` | 50,000 | 見出しをメモリに持つ塊（最大1000件）の数 |
| `lockTimeout` | 3秒 | 既に開かれているときに待つ時間 |
| `encode`、`decode` | なし | 読み書きの途中でデータを変換する関数。[暗号化](#暗号化)を見てください |

## メモリ版との違い

- 変更理由の検索（`HistoryQuery`）と、1回の変更だけの取り消し（`UndoQuery`）は、メモリ版には無いクエリです。メモリ版では、保存したクエリを使う側で読みます。
- 結果は全て `Future` です。コマンドラインのツールなど、止まってもよい所では、同期で使える `DeltaTraceDiskDatabaseSync` もあります。
- 結果の中身は写しです。書き換えても、データベースは変わりません。
- `collection()`、`raw`、`findCollection()`、`fromDict()`、`clone()` はありません。中身を直接書き換える手段が無いためです。
- `addListener()` は、コレクションを作りません。メモリ版では、無ければ空のコレクションができます。
- 保存できない値（`DateTime` などのオブジェクト、文字列でないキー、対になっていないサロゲート）は、失敗になります。

## Python版との違い

- クエリの結果と、書くファイルの中身の意味は同じです。ただし、言語による違いは、メモリ版どうしと同じだけあります。
  正規表現の `\w` や `$`、エラーメッセージの細かい書き方です。
- 使えるのは1つの isolate からです。Python版のように複数のスレッドから呼ぶ代わりに、呼び出しが順番に並びます。
- `dtdb` コマンドと MCP サーバーはありません。必要なら、アプリを閉じてから、Python版で同じフォルダを開いてください。
- `history()` は、少しずつではなく、まとめて返します。長い履歴では `limit` を指定してください。
  以前の版が保存した、今は使えない値を含むクエリは、`query` が `null`、`error` が理由になります。再実行する前に確かめてください。
- 名前は Dart の書き方（`executeQuery`）です。

## 速度

`benchmark/benchmark.dart` の結果です（10万件。GitHub の自動テストの Windows Server 2025、CPU は2つ）。単位はミリ秒です。

| 処理 | Windows、メモリ版 | Windows、保存版 |
|---|---:|---:|
| 検索（全体の約1%に当たる条件） | 17.3 | 61.2 |
| 1件を探す | 10.1 | 14.1 |
| 1件を探す（索引あり） | － | 0.10 |
| 1件を更新 | 3.2 | 9.8 |
| 1件を更新（索引あり） | － | 3.1 |
| 1件を追加 | 0.002 | 2.4 |
| 1件を追加、重複を調べる | 14.7 | 49.9 |
| 1件を追加、重複を調べる（索引あり） | － | 0.21 |
| 検索して並べ替え、50件 | 10.6 | 31.4 |
| 全件を並べ替え、50件 | 338 | 338 |
| 全件を集計 | 97.1 | 152 |
| 10万件を追加（1万件ずつ） | 353 | 1354 |
| 開く | － | 2.5 |

「保存版」は、画面とは別の isolate で動かしたときの値です。よく探す項目には索引を付けてください。
1件ずつの追加は、確定のたびにディスクへ書き切るのを待つので、約2ミリ秒かかります。

## 苦手なこと

- **全件に触れる処理は、件数に比例して時間がかかります。** 索引の無い検索、全件の並べ替え、集計です。その間も画面は動きますが、
  後に呼んだクエリは順番を待ちます。
- **一度に渡すデータや、受け取る結果が大きいと、その受け渡しの分だけ画面側の時間を使います。** 数万件を追加するときは、
  1000件くらいずつに分けてください。検索には `limit` を付けてください。
- 1回の確定ごとに書き切りを待つので、書き込みの回数はディスクの速さで決まります。まとめられる変更は、1回の `add` か
  トランザクションにすると速くなります。
- Windows では、他のプログラムが開いているファイルは消せません。ウイルス対策ソフトなどが使っている間は少し待ってやり直し、
  それでも消せないものは、次の整理か、次に開いたときに消します。`purgeHistory()` だけは、消せなかったことを例外で知らせます。
- macOS と iOS では、確定のたびに、ディスクの中の一時的な記憶より先まで書き切ります（`F_FULLFSYNC`）。電源断でも変更が残りますが、
  1回の確定にかかる時間は長くなることがあります。

## 変更点

[CHANGELOG.md](../CHANGELOG.md) にあります。前の版から更新するときの注意は [docs/UPDATING.md](../docs/UPDATING.md) を参照してください。

## 開発

```sh
dart pub get
dart test                                       # delta_trace_db の公開テストも、ディスク保存版の上で実行する
dart run test/random_queries.dart 1 60          # メモリ版との比較（種、秒数）
dart run test/power_loss.dart 1 60              # 電源断の模擬
dart compile exe test/kill_processes.dart -o kill.exe && ./kill.exe 1 60   # 強制終了
dart compile exe test/cross/driver.dart -o driver.exe
python test/cross/cross.py extra alternate driver.exe 1 60                 # Python版と同じファイルを交互に使う
dart compile exe benchmark/benchmark.dart -o bench.exe && ./bench.exe 100000 async
```

Windows、macOS、Linux での試験は、GitHub の Actions の「tests」で行います（[docs/DEVELOPMENT.md](../docs/DEVELOPMENT.md)）。
手元の Windows では、リポジトリの直下の `check_windows.bat` をダブルクリックすると、試験をして `check_result.txt` に結果を書きます。
Flutter の Windows 向けの開発環境（Visual Studio の C++ の部品と、Windows の開発者モード）が必要です。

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
