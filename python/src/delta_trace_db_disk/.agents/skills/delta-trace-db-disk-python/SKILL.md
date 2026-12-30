---
name: delta-trace-db-disk-python
description: Use this skill when Python code uses delta_trace_db_disk (DeltaTraceDiskDatabase, HistoryQuery, UndoQuery, LocalServer) or the dtdb command, the disk-based version of DeltaTraceDB. It only points to the skill of delta-trace-db, which has the instructions.
---

# delta-trace-db-disk (Python)

The instructions for this package are in the skill of `delta-trace-db`, which is always installed together with this package.

- If the skill `delta-trace-db-python` is available, use it and read its `references/disk.md`.
- Otherwise, find the package folder with the Python of the project:
  `python -c "import delta_trace_db; print(delta_trace_db.__path__[0])"`.
  In that folder, read `.agents/skills/delta-trace-db-python/SKILL.md` and `.agents/skills/delta-trace-db-python/references/disk.md`.
