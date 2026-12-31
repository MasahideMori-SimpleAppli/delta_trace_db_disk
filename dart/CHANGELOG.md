## 0.12.0

* Updated `delta_trace_db` to 0.12.0. It has breaking changes: for example, values of a wrong kind and conditions nested more than 100 levels in queries in JSON are now refused. See its changelog. The file format has not changed.
* Added `HistoryEntry.error`. If a query or a cause saved by an earlier version has a value that is now refused, `history()` no longer stops there: `query` or `cause` is null and `error` says why. Check it before executing the queries again.
* Fixed `patch` storing data nested one level deeper than the limit.
* Strings are now compared in the order of Unicode code points, as in the Python version. Indexes are now also used for `>`, `<`, `>=` and `<=` with strings that contain emoji and similar characters.

## 0.11.4+3

* Fixed security problems in permission checks for `UndoQuery` and `HistoryQuery`: unauthorized callers can no longer obtain conflict item data or causes from restricted collections, drop collections or change serial numbers without the required permissions, or read cross-collection `cause` and source collection metadata. Undoing the commit that created a collection now needs the `removeCollection` permission if the undo removes the collection. The file format has not changed.
* Hardened reading of crafted database files (bounded zlib decompression for `.dtx` log indexes, bounds checks on `MANIFEST`, log frames, blocks, and encoded headers, and handling of unexpected `log-*` filenames) and added a JSON nesting depth limit to prevent crashes and out-of-memory errors.
* Fixed `searchHistory` (`itemNode`) crashes and double-applied edits on multi-operation transactions (creating and updating in one transaction, or patching and deleting/patching a large item in one transaction), and fixed `patch(returnData: true)` sharing nested objects with cached copied collections.
* Fixed `DeltaTraceDiskDatabase.close()` canceling earlier queued maintenance operations (`createSavepoint`, `purgeHistory`, `compact`), fixed a `ReceivePort` leak if compaction isolate spawning fails, preserved `IOException` and `OutOfMemoryError` in `merge`, validated the year range in `formatTime`, and aligned `UndoQuery.fromDict` with an empty `cause` map.
* Fixed an error of `searchHistory` with an extremely large `limit`, and fixed a damaged log index being treated as an empty history from the second read.
* Documented, also in the Agent Skill, that the `cause` of an `UndoQuery` is shown in the history of every collection that the undone commit changed, and that the `cause` of `copyCollection` and `merge` is also shown to users who are not permitted to read the source collections.

## 0.11.4+2

* Fixed a security problem: the check for symbolic links in 0.11.4+1 was incomplete, and a crafted log number could still be used to overwrite files outside the directory. A database whose directory contains any symbolic link is now refused with `DiskDatabaseException`, and the file numbers are also checked. The file format has not changed.

## 0.11.4+1

* Fixed a security problem: copying or backing up a maliciously crafted database could overwrite files outside its directory. The names of the data files are now checked, and a database with invalid names is refused with `CorruptedException`. The file format has not changed.
* Fixed a security problem: opening a maliciously crafted database that contains symbolic links could overwrite files outside its directory. A database whose files are symbolic links is now refused with `DiskDatabaseException`. The directory itself can still be a symbolic link.

## 0.11.4

* Updated delta_trace_db to 0.11.4. The features and the file format have not changed.
* Added a small Agent Skill that points to the skill of delta_trace_db, which has the instructions for this package.
* Added a link to the Python version and the command to install the Agent Skill to the README.

## 0.11.3+1

* Added `encode` and `decode` to `DeltaTraceDiskDatabase.open`. They convert all files, for example to encrypt them. An example with AES-GCM is in [encryption_example](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/encryption_example/lib/aes_gcm.dart). The file format of databases without them does not change.
* `verify` now also finds damage at the beginning of older log files.
* Improved the documentation.

## 0.11.3

* The first version on pub.dev. It requires delta_trace_db 0.11.3.
* The changes of the earlier versions are in the [changelog of the repository](https://github.com/MasahideMori-SimpleAppli/delta_trace_db_disk/blob/main/CHANGELOG.md) (Japanese).
