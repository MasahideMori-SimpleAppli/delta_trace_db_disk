# 前の版からの更新

0.7.0 の次の版は 0.11.3 です。0.7.0 までは、公開する前の版です。変更点の一覧は [CHANGELOG.md](../CHANGELOG.md) にあります。

## Python版

前の版で作ったデータベースは、そのまま開けます。`restore_to` は、当時の中身をそのまま復元します。

### 0.11.4 から

`delta-trace-db` 0.12.0 が要ります。ファイル形式は変わらず、検索、`HistoryQuery`、取り消し、`restore_to` も、そのまま使えます。

以前の版が受け付けた、型の違う値（`"returnData": "false"` など）を含むクエリは、`history()` では復元できません。その確定の `query` は `None` になり、
`HistoryEntry.error` に理由が入ります。`history()` のクエリを再実行しているときは、`error` を確かめてください。Dart版も同じです。

### 0.7.0 から

`search_text` と `HistoryQuery` の `text` は、1000文字までになりました。超えると、クエリが失敗します。

### 0.6.0 から

`delta-trace-db` 0.11.3 が要ります。ファイル形式は変わりません。

`max_result_bytes` の大きさは、小数を Dart版の書き方で数えます（`1e16` は `10000000000000000.0`、`1e-07` は `1e-7`）。
とても大きい、またはとても小さい小数を含む要素では、返る件数が変わることがあります。

### 0.5.0 から

`delta-trace-db` 0.11.1 に合わせました。ファイル形式は変わらず、記録済みの `patch` や `upsert` の履歴も、検索と取り消しができます。
直した不具合は [CHANGELOG.md](../CHANGELOG.md) にあります。

**使う側で直すところ**

| 0.5.0 | 0.6.0 |
|---|---|
| `ExtraQuery.patch(...)` | `RawQueryBuilder.patch(...).build()`。`patch_one`、`upsert`、`search_text` も同じ |
| `from delta_trace_db_disk import FieldUpdate` | `from delta_trace_db import FieldUpdate`。`EnumFieldUpdateType` も同じ |
| `ExtraQueryResult` | `QueryResult`。`scores` もここにある |
| `q.extra_type` | `q.type`（`EnumQueryType.patch` など） |

- **権限の設定を見直してください。** `patch`、`patchOne`、`upsert`、`searchText` は、それぞれの権限が要るようになりました。
  0.5.0 では、`update`、`add`、`search` の権限で使えました。足さないと `Operation not permitted.` になります。
- JSON のクエリの値が間違っているときは、`QueryFormatError`（`ValueError` の一種）になり、どこがどう間違いかを知らせます。
  今まで無視されていた間違いも、エラーになることがあります。`HistoryQuery` と `UndoQuery` の真偽値も、文字列の `"false"` は受け付けません。
- 結果の JSON に、`warnings`、`isTruncated`、`nextOffset`、`scores` が増えます。

0.5.0 に戻して開くこともできます。要素を1つも渡さない `upsert` を記録した場合だけ、0.5.0 の `history()` が、その確定で例外になります。

### 0.4.0 から

クエリの書き方は変わりません。`search_text` は、送り仮名と末尾の長音が違うものも返すので、結果が増えることがあります。

0.4.0 以前に戻して開くときは、次の点に注意してください。

- 4 KB 以上の要素の一部だけを `patch` で変えると、ファイル形式が版4になり、0.4.0 以前では `UnsupportedFormatError` になります。
  それまでは、0.4.0 でも同じ中身で開けます。
- `log-*.dtx` と `data-*.dtt` は、検索と取り消しを速くするためのファイルです。無くても動き、必要になれば作り直します。0.4.0 以前は、これらを使いません。
- 前の版で書いた履歴の目次は、整理のたびに少しずつ（1回に 256 MB まで）作ります。それまでは、古い変更の取り消しは前と同じ速さです。

### 0.3.0 から

機能が増えただけで、今までのクエリの結果は変わりません。記録済みの変更も、検索と取り消しができます。

0.3.0 に戻して開くときは、次の点に注意してください。

- 消した要素を戻す取り消しと、作り直したコレクションの取り消しを使うと、ファイル形式が版3になり、0.3.0 では `UnsupportedFormatError` になります。
  それまでは、0.3.0 でも同じ中身で開けます。
- `patch` か `upsert` を使った後は、0.3.0 で開くと、中身と復元は正しいですが、`history()` がその確定で例外になります。

### 0.2.0 から

`delta-trace-db` 0.10.1 の動作に合わせました。クエリの結果が変わる場合があります。
詳しくは [変更履歴](https://pub.dev/packages/delta_trace_db/changelog) を確認してください。

- NaN と無限大を保存できます。書き出しや結果の `to_dict()` では、インメモリ版と同じ `{"$float": "NaN"}` の形になります。
- `datetime_` の条件で、比較値に文字列も使えます。**今まで一致しなかった要素が、`update` や `delete` の対象になることがあります。**
- `start_after` や `end_before` の要素が更新や削除で無くなっていたら、`sort_obj` の項目の値で位置を決めます。`sort_obj` が無ければ失敗です。
- `limit` が負のクエリは失敗になります。`end_before` と `limit=0` の組み合わせは、空の結果になります。
- `merge` で対応する要素が無いとき、`0` や `popped.0[a]` は、空のマップではなく null になります。`[base.a, 0.b]` のような式は失敗です。
- `string_` で比べるときの、小数、リスト、マップの表記が Dart版と同じになりました。
- リスナーの中でリスナーを解除すると、解除したリスナーはその通知から呼ばれません。空のコレクションへの `renameField` と
  `conformToTemplate` は、リスナーを呼びません。

NaN か無限大を保存するまでは、0.2.0 に戻して開くこともできます。保存した後は、0.2.0 では `UnsupportedFormatError` になります。

### 履歴のクエリを再実行するとき

条件などの規則が版によって違うため、前の版が記録したクエリを再実行すると、違う中身になることがあります。
`h.query_version` が `"10"` なら 0.1.0、`"11"` なら 0.2.0 から 0.5.0、`"12"` なら 0.6.0 以降の記録です。
当時の中身が必要なときは、再実行ではなく `restore_to` を使ってください。

### 0.5.0 で速くなったところ

同じデータでの、0.4.0 と 0.5.0 の比較です（`bench/bench_weak_points.py`。単位はミリ秒）。

| 操作 | 0.4.0 | 0.5.0 |
|---|---|---|
| 4000個のリストに1つ加える | 12 | 0.15 |
| その1回で増えるログ | 約300 KB | 約1.1 KB |
| 1万件、30万回の確定: 直前の取り消し | 6500 | 4.5 |
| 　途中の変更の取り消し | 9400 | 3.4 |
| 　最初の頃の変更の取り消し | 14000 | 3.2 |
| 　1つの要素の全ての変更 | 6400 | 460 |
| 　どこにも無い言葉を履歴から探す | 1600 | 1600 |
| 　このときのメモリ | 976 MB | 89 MB |
| 100万件の `search_text`: 珍しい言葉 | 3900 | 83（目印ができるまでは最大4700） |
| 　半分以上の要素にある言葉 | 5400〜5800 | 3400〜4300 |
| 　文章 | 9900 | 4500 |

他の操作の速さは変わりません。前の版で書いた長い履歴は、目次ができるまで前と同じ速さです。

## Dart版

ファイル形式は変わらないので、前の版のデータベースは、そのまま開けます。

### 0.7.0 から

- `searchText` と `HistoryQuery` の `text` は、1000文字までになりました。超えると、クエリが失敗します。
- `Permission([...], denyRegex: true)` にすると、`FieldMatchesRegex` を含むクエリ（`HistoryQuery` の `itemNode` も）を断ります。
  時間のかかる正規表現でサーバーが止まることを防げます。

### 0.6.0 から

`delta_trace_db` 0.11.3 が要ります。使い方は変わりません。

### 0.5.0 から

| 0.5.0 | 0.6.0 |
|---|---|
| `ExtraQuery.patch(...)` | `RawQueryBuilder.patch(...).build()`。`patchOne`、`searchText` も同じ |
| `ExtraQuery.upsert(addData: ...)` | `RawQueryBuilder.upsert(rawAddData: ...).build()` |
| `FieldUpdate`、`EnumFieldUpdateType` | 同じ名前で、`delta_trace_db` のものを使う |
| `ExtraQueryResult` | `QueryResult`。`scores` もここにある |
| `q.extraType` | `q.type`（`EnumQueryType.patch` など） |

- 権限を使っている場合は、`patch`、`patchOne`、`upsert`、`searchText` のそれぞれの権限を足してください。
  0.5.0 では、`update`、`add`、`search` の権限で使えました。
- JSON のクエリの値が間違っているときは、`QueryFormatError`（`ArgumentError` の一種）になり、どこがどう間違いかを知らせます。

直した不具合は [CHANGELOG.md](../CHANGELOG.md) にあります。
