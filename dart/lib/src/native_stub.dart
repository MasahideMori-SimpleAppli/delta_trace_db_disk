/// dart:ffi の無い環境（Web）でも、このパッケージを読み込めるようにするためのもの。
void syncDirectory(String path) => throw UnsupportedError("syncDirectory");

bool syncDevice(String path) => throw UnsupportedError("syncDevice");

/// 取れなければ null
Object? lockFile(String path) => throw UnsupportedError("lockFile");

void unlockFile(Object lock) => throw UnsupportedError("unlockFile");

Object? lockFileWindows(String path) =>
    throw UnsupportedError("lockFileWindows");

void unlockFileWindows(Object lock) =>
    throw UnsupportedError("unlockFileWindows");
