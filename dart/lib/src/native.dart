/// dart:io に無い、OS の機能。
library;

export 'native_stub.dart' if (dart.library.ffi) 'native_ffi.dart';
