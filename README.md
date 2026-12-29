# delta_trace_db_disk

(ja) 日本語の説明は、下の[日本語](#日本語)にあります。

A disk-based version of DeltaTraceDB, for servers (Python) and for desktop applications (Dart). It executes the same queries as
[delta_trace_db](https://pypi.org/project/delta-trace-db/).

- `python/`: the Python package ([PyPI](https://pypi.org/project/delta-trace-db-disk/)). See [python/README.md](python/README.md).
- `dart/`: the Dart package ([pub.dev](https://pub.dev/packages/delta_trace_db_disk)), for Flutter Desktop and command line tools. See [dart/README.md](dart/README.md).
  Both packages work on Windows, macOS and Linux, and read and write the same files.
- `flutter_example/`: a small Flutter application for Windows that uses the Dart package.
- `encryption_example/`: an example in Dart that encrypts a database with AES-GCM. The one for Python is `python/example/encryption.py`.
- `docs/FORMAT.md`: the file format (Japanese). It does not depend on a language.
- `format_data/`: sample databases and their expected contents, with small example readers in Python and Dart.
- `check.py`: runs the tests of both packages on Windows, macOS or Linux.
- `docs/UPDATING.md`: notes on updating from older versions (Japanese).
- `docs/DEVELOPMENT.md`: notes for people who change the packages (Japanese).

The version number is the same as that of the supported `delta_trace_db`. Updates of only this package have a suffix, such as
`0.11.3.post1` (Python) and `0.11.3+1` (Dart).

[CHANGELOG.md](CHANGELOG.md) lists the changes (Japanese).

## 日本語

DeltaTraceDB のディスク保存版です。サーバー（Python）と、デスクトップのアプリ（Dart）で使え、`delta_trace_db` と同じクエリを実行します。

- `python/`: Python のパッケージ（[PyPI](https://pypi.org/project/delta-trace-db-disk/)）。使い方は [python/README_JA.md](python/README_JA.md)
- `dart/`: Dart のパッケージ（[pub.dev](https://pub.dev/packages/delta_trace_db_disk)）。Flutter Desktop とコマンドのプログラム用。使い方は [dart/README_JA.md](dart/README_JA.md)。
  どちらも Windows、macOS、Linux で使え、同じファイルを読み書きします
- `flutter_example/`: Dart のパッケージを使う、Windows 用の小さな Flutter アプリ
- `encryption_example/`: データベースを AES-GCM で暗号化する、Dart の見本。Python の見本は `python/example/encryption.py`
- `check.py`: Python版と Dart版の試験をまとめて行うもの。Windows、macOS、Linux で動きます
- `check_windows.bat`: Windows の PC で、Dart版と見本のアプリの試験をまとめて行うもの
- `docs/FORMAT.md`: ファイル形式の仕様書。言語に依存しません
- `format_data/`: 見本のデータベースと、読めるべき中身。Python と Dart の小さな読み取り例もあります
- `docs/UPDATING.md`: 前の版から更新するときの注意
- `docs/DEVELOPMENT.md`: パッケージを変更する人のための説明

版の番号は、対応する `delta_trace_db` と同じです。このパッケージだけの更新には、Python版は `0.11.3.post1`、Dart版は `0.11.3+1` のように枝番を付けます。変更点は [CHANGELOG.md](CHANGELOG.md) にあります。

## Support

This package is developed and maintained by me personally as an open-source project.  
For bug reports and feature requests, please use GitHub Issues.

If you need **paid support, consulting, or custom development**  
(e.g. priority support, design advice, or implementation help),
please contact my company:

**SimpleAppli Inc.**  
https://simpleappli.com/en/index_en.html

## License

This software is released under the Apache-2.0 License, see LICENSE file.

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

## Trademarks

- “Dart” and “Flutter” are trademarks of Google LLC.  
  *This package is not developed or endorsed by Google LLC.*

- “Python” is a trademark of the Python Software Foundation.  
  *This package is not affiliated with the Python Software Foundation.*

- GitHub and the GitHub logo are trademarks of GitHub, Inc.  
  *This package is not affiliated with GitHub, Inc.*
