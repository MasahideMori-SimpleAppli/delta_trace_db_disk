---
name: delta-trace-db-disk-python
description: Use this skill when Python code uses delta_trace_db_disk (DeltaTraceDiskDatabase, HistoryQuery, UndoQuery, LocalServer) or the dtdb command, the disk-based version of DeltaTraceDB. It points to the skill of delta-trace-db, which has the instructions, and adds one rule about what to write in cause.
---

# delta-trace-db-disk (Python)

The instructions for this package are in the skill of `delta-trace-db`, which is always installed together with this package.

- If the skill `delta-trace-db-python` is available, use it and read its `references/disk.md`.
- Otherwise, find the package folder with the Python of the project:
  `python -c "import delta_trace_db; print(delta_trace_db.__path__[0])"`.
  In that folder, read `.agents/skills/delta-trace-db-python/SKILL.md` and `.agents/skills/delta-trace-db-python/references/disk.md`.

One rule that is not in that skill:

- Do not write confidential information of a collection in the `cause` of an `UndoQuery`. If the undone commit changed two or
  more collections, the `cause` is shown in the history of each of them, also to users who are only permitted to read one.
  The same applies to `copyCollection` and `merge`: their `cause` is shown in the history of the new collection, also to users
  who are not permitted to read the source collections.
