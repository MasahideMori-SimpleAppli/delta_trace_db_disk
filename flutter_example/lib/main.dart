import 'dart:async';

import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:material_ui/material_ui.dart';
import 'package:path_provider/path_provider.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  // 他のアプリと混ざらず、OneDrive の同期の対象にもならないフォルダ
  final dir = await getApplicationSupportDirectory();
  // 起動時に1回だけ開き、アプリ全体で共有する
  final db = await DeltaTraceDiskDatabase.open("${dir.path}/memo_db");
  runApp(MemoApp(db: db));
}

class MemoApp extends StatelessWidget {
  final DeltaTraceDiskDatabase db;

  const MemoApp({super.key, required this.db});

  @override
  Widget build(BuildContext context) => MaterialApp(
    title: "メモ",
    theme: ThemeData(colorSchemeSeed: Colors.teal, fontFamily: "Yu Gothic UI"),
    home: MemoPage(db: db),
  );
}

class MemoPage extends StatefulWidget {
  final DeltaTraceDiskDatabase db;

  const MemoPage({super.key, required this.db});

  @override
  State<MemoPage> createState() => _MemoPageState();
}

class _MemoPageState extends State<MemoPage> {
  static const int _pageSize = 100;

  final TextEditingController _new = TextEditingController();
  final TextEditingController _search = TextEditingController();
  List<Map<String, dynamic>> _items = [];
  int _count = 0;
  int _request = 0; // 古い検索の結果で、新しい結果を上書きしないため
  String? _working;

  DeltaTraceDiskDatabase get _db => widget.db;

  @override
  void initState() {
    super.initState();
    _db.addListener("memos", _reload); // 変更が保存されるたびに呼ばれる
    _reload();
  }

  @override
  void dispose() {
    _db.removeListener("memos", _reload);
    _new.dispose();
    _search.dispose();
    super.dispose();
  }

  Future<void> _reload() async {
    final int request = ++_request;
    final String text = _search.text.trim();
    final r = await _db.executeQuery<Map<String, dynamic>>(
      text.isEmpty
          ? RawQueryBuilder.getAll(
              target: "memos",
              sortObj: SingleSort(field: "id", reversed: true),
              limit: _pageSize,
            ).build()
          : RawQueryBuilder.searchText(
              target: "memos",
              text: text,
              limit: _pageSize,
            ).build(),
    );
    if (!mounted || request != _request) return;
    setState(() {
      _items = r.result;
      _count = r.hitCount;
    });
  }

  /// 変更の理由を残しておくと、後から履歴を調べられる。
  Cause _cause(String what) => Cause(
    who: Actor(EnumActorType.human, "user"),
    when: TemporalTrace(
      nodes: [TimestampNode(timestamp: DateTime.now(), location: "app")],
    ),
    what: what,
    why: "画面での操作",
    from: "memo app",
  );

  Future<void> _run(Object query) async {
    try {
      final r = await _db.executeQueryObject(query);
      if (!r.isSuccess) _show("変更できませんでした");
    } on DiskDatabaseException catch (e) {
      _show("保存できませんでした: ${e.message}");
    }
  }

  void _show(String message) {
    if (!mounted) return;
    ScaffoldMessenger.of(
      context,
    ).showSnackBar(SnackBar(content: Text(message)));
  }

  Future<void> _add() async {
    final String text = _new.text.trim();
    if (text.isEmpty) return;
    _new.clear();
    await _run(
      RawQueryBuilder.add(
        target: "memos",
        rawAddData: [
          {"id": -1, "text": text, "done": false},
        ],
        serialKey: "id",
        cause: _cause("メモの追加"),
      ).build(),
    );
  }

  Future<void> _toggle(Map<String, dynamic> item) => _run(
    RawQueryBuilder.updateOne(
      target: "memos",
      queryNode: FieldEquals("id", item["id"]),
      overrideData: {"done": item["done"] != true},
      cause: _cause("状態の変更"),
    ).build(),
  );

  Future<void> _delete(Map<String, dynamic> item) => _run(
    RawQueryBuilder.deleteOne(
      target: "memos",
      queryNode: FieldEquals("id", item["id"]),
      cause: _cause("メモの削除"),
    ).build(),
  );

  /// まだ取り消していない、最後の変更を元に戻す。
  Future<void> _undo() async {
    final h = await _db.searchHistory(HistoryQuery(target: "memos", limit: 50));
    for (final c in h.commits) {
      if (c["kind"] == "undo" || c["undoneBy"] != null) continue;
      await _run(UndoQuery(c["commitId"], cause: _cause("元に戻す")));
      return;
    }
    _show("元に戻せる変更がありません");
  }

  /// 件数が多くても画面が止まらないことを、進行の表示が回り続けることで確かめる。
  Future<void> _addMany() async {
    setState(() => _working = "10万件を追加しています");
    final w = Stopwatch()..start();
    // 1回に渡す量が多いと、受け渡しに時間がかかるので、分けて渡す
    for (int i = 0; i < 100; i++) {
      await _run(
        RawQueryBuilder.add(
          target: "memos",
          rawAddData: [
            for (int k = 0; k < 1000; k++)
              {"id": -1, "text": "メモ ${i * 1000 + k}", "done": false},
          ],
          serialKey: "id",
        ).build(),
      );
    }
    if (!mounted) return;
    setState(() => _working = null);
    _show("${w.elapsedMilliseconds} ミリ秒で追加しました");
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: Text("メモ（$_count 件）"),
      actions: [
        IconButton(
          tooltip: "元に戻す",
          onPressed: _undo,
          icon: const Icon(Icons.undo),
        ),
        TextButton(
          onPressed: _working == null ? _addMany : null,
          child: const Text("10万件を追加"),
        ),
      ],
      bottom: _working == null
          ? null
          : const PreferredSize(
              preferredSize: Size.fromHeight(4),
              child: LinearProgressIndicator(),
            ),
    ),
    body: Column(
      children: [
        Padding(
          padding: const EdgeInsets.all(12),
          child: Row(
            children: [
              Expanded(
                child: TextField(
                  key: const Key("new"),
                  controller: _new,
                  decoration: InputDecoration(
                    labelText: "新しいメモ",
                    suffixIcon: IconButton(
                      tooltip: "追加",
                      onPressed: _add,
                      icon: const Icon(Icons.add),
                    ),
                  ),
                  onSubmitted: (_) => _add(),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: TextField(
                  key: const Key("search"),
                  controller: _search,
                  decoration: const InputDecoration(labelText: "検索"),
                  onChanged: (_) => _reload(),
                ),
              ),
            ],
          ),
        ),
        if (_working != null) Text(_working!),
        Expanded(
          child: ListView.builder(
            itemCount: _items.length,
            itemBuilder: (context, i) {
              final item = _items[i];
              return ListTile(
                leading: Checkbox(
                  value: item["done"] == true,
                  onChanged: (_) => _toggle(item),
                ),
                title: Text("${item["text"]}"),
                trailing: IconButton(
                  tooltip: "削除",
                  onPressed: () => _delete(item),
                  icon: const Icon(Icons.delete_outline),
                ),
              );
            },
          ),
        ),
      ],
    ),
  );
}
