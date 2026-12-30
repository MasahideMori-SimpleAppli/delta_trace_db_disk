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
