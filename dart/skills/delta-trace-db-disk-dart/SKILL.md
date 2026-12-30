---
name: delta-trace-db-disk-dart
description: Use this skill when Dart or Flutter code uses delta_trace_db_disk (DeltaTraceDiskDatabase, HistoryQuery, UndoQuery), the disk-based version of DeltaTraceDB. It points to the skill of delta_trace_db, which has the instructions, and adds one rule about what to write in cause.
---

# delta_trace_db_disk (Dart)

The instructions for this package are in the skill of `delta_trace_db`, which is always installed together with this package.

- If the skill `delta-trace-db-dart` is available, use it and read its `references/disk.md`.
- Otherwise, find `rootUri` of `delta_trace_db` in `.dart_tool/package_config.json` (a relative path is relative to `.dart_tool/`).
  In that folder, read `skills/delta-trace-db-dart/SKILL.md` and `skills/delta-trace-db-dart/references/disk.md`.

One rule that is not in that skill:

- Do not write confidential information of a collection in the `cause` of an `UndoQuery`. If the undone commit changed two or
  more collections, the `cause` is shown in the history of each of them, also to users who are only permitted to read one.
  The same applies to `copyCollection` and `merge`: their `cause` is shown in the history of the new collection, also to users
  who are not permitted to read the source collections.
