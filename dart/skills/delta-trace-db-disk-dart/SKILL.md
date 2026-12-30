---
name: delta-trace-db-disk-dart
description: Use this skill when Dart or Flutter code uses delta_trace_db_disk (DeltaTraceDiskDatabase, HistoryQuery, UndoQuery), the disk-based version of DeltaTraceDB. It only points to the skill of delta_trace_db, which has the instructions.
---

# delta_trace_db_disk (Dart)

The instructions for this package are in the skill of `delta_trace_db`, which is always installed together with this package.

- If the skill `delta-trace-db-dart` is available, use it and read its `references/disk.md`.
- Otherwise, find `rootUri` of `delta_trace_db` in `.dart_tool/package_config.json` (a relative path is relative to `.dart_tool/`).
  In that folder, read `skills/delta-trace-db-dart/SKILL.md` and `skills/delta-trace-db-dart/references/disk.md`.
