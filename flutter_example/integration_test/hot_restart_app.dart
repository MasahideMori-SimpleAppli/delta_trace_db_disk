import 'package:delta_trace_db/delta_trace_db.dart';
import 'package:delta_trace_db_disk/delta_trace_db_disk.dart';
import 'package:flutter/widgets.dart';
import 'package:path_provider/path_provider.dart';

/// hot restart のたびに、前のものを閉じずにデータベースを開き直すアプリ。
Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final dir = await getApplicationSupportDirectory();
  final w = Stopwatch()..start();
  final db = await DeltaTraceDiskDatabase.open("${dir.path}/hot_restart_db");
  debugPrint("OPENED ${db.commitId} in ${w.elapsedMilliseconds} ms");
  await db.executeQuery(
    RawQueryBuilder.add(
      target: "a",
      rawAddData: [
        {"v": 1},
      ],
    ).build(),
  );
  debugPrint("SAVED ${db.commitId}");
  runApp(const SizedBox());
}
