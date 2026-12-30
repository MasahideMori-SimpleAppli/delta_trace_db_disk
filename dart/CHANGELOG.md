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
