# delta_trace_db_disk

(ja) 日本語の説明は、下の[日本語](#日本語)にあります。

A disk-based version of DeltaTraceDB, for servers (Python) and for desktop applications (Dart). It executes the same queries as
[delta_trace_db](https://pypi.org/project/delta-trace-db/).

- `python/`: the Python package. See [python/README.md](python/README.md).
- `dart/`: the Dart package, mainly for Flutter Desktop on Windows. See [dart/README.md](dart/README.md).
  Both packages read and write the same files.
- `flutter_example/`: a small Flutter application for Windows that uses the Dart package.
- `docs/FORMAT.md`: the file format (Japanese). It does not depend on a language.
- `format_data/`: sample databases and their expected contents, shared by all implementations,
  with small readers in Python and Dart written only from the document.

Each language has its own version and its own tag, such as `python-v0.6.0`.

[CHANGELOG.md](CHANGELOG.md) lists the changes (Japanese).

## 日本語

DeltaTraceDB のディスク保存版です。サーバー（Python）と、デスクトップのアプリ（Dart）で使え、`delta_trace_db` と同じクエリを実行します。

- `python/`: Python のパッケージ。使い方は [python/README_JA.md](python/README_JA.md)
- `dart/`: Dart のパッケージ。主に Windows の Flutter Desktop 用。使い方は [dart/README_JA.md](dart/README_JA.md)。Python版と同じファイルを読み書きします
- `flutter_example/`: Dart のパッケージを使う、Windows 用の小さな Flutter アプリ
- `check_windows.bat`: Windows の PC で、Dart版の試験をまとめて行うもの
- `docs/FORMAT.md`: ファイル形式の仕様書。言語に依存しません
- `format_data/`: 見本のデータベースと、読めるべき中身。どの言語の実装でも共通で使います。仕様書だけから書いた、Python と Dart の小さな読み取り例もあります

版の番号とタグは、`python-v0.6.0` のように言語ごとに分けます。変更点は [CHANGELOG.md](CHANGELOG.md) にあります。

## License

Apache License 2.0
