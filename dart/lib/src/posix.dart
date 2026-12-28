/// Windows 以外で使う、dart:io に無い OS の機能。
library;

export 'posix_stub.dart' if (dart.library.ffi) 'posix_ffi.dart';
