# coding: utf-8
"""
Runs the tests of both packages. It works on Windows, macOS and Linux.

    python check.py [python] [dart] [short] [long] [bench]

Without arguments, it runs everything except bench.

- python: only the Python package. delta-trace-db and pytest must be installed.
- dart: only the Dart package. The dart command must be on PATH.
- short: only the normal tests.
- long: only the longer tests with killed processes, power losses and random queries, and the tests that use the same
  database from both packages.
- bench: only the benchmarks.
"""
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
PYTHON, DART = os.path.join(ROOT, "python"), os.path.join(ROOT, "dart")
ENV = dict(os.environ, PYTHONPATH=os.path.join(PYTHON, "src"), PYTHONUTF8="1")
results = []


def run(name, command, cwd, show=False, **env):
    t = time.monotonic()
    p = subprocess.run(command, cwd=cwd, env={**ENV, **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                       errors="replace")
    seconds = time.monotonic() - t
    results.append((name, p.returncode, seconds))
    text = p.stdout if p.returncode or show else "\n".join(p.stdout.strip().splitlines()[-3:])
    print(f"--- {name}: {'OK' if p.returncode == 0 else 'FAILED'} ({seconds:.0f} s)\n{text}\n", flush=True)


def find_dart():
    dart = shutil.which("dart")
    # Windows の which は、拡張子を大文字にして「dart.EXE」を返す。dart run は、小文字の .exe でないと
    # 「dart.EXE.exe」を探してしまい、ビルドフックのあるパッケージ（webcrypto など）で失敗する
    return dart[:-4] + ".exe" if dart and dart.endswith(".EXE") else dart


def together(jobs):
    ts = [threading.Thread(target=run, args=j[:3], kwargs=j[3] if len(j) > 3 else {}) for j in jobs]
    [t.start() for t in ts], [t.join() for t in ts]


def main(parts):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not parts & {"python", "dart"}:
        parts |= {"python", "dart"}
    if not parts & {"short", "long", "bench"}:
        parts |= {"short", "long"}
    py, dart = "python" in parts, find_dart() if "dart" in parts else None
    if "dart" in parts and dart is None:
        sys.exit("The dart command was not found.")
    print(platform.platform(), platform.machine(), "Python", platform.python_version(), flush=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        pytest = [sys.executable, "-m", "pytest", "-q", "--durations=5", "-rs"]
        exe = lambda name: os.path.join(tmp, name + ".exe")
        if dart:
            run("dart pub get", [dart, "pub", "get"], DART)
        if py and "short" in parts:
            run("python tests", pytest, PYTHON)
        if dart and "short" in parts:
            run("dart tests", [dart, "test", "-r", "failures-only"], DART)
        if dart and parts & {"long", "bench"}:
            for name, path in (("kill", "test/kill_processes.dart"), ("random", "test/random_queries.dart"),
                               ("driver", "test/cross/driver.dart"), ("bench", "benchmark/benchmark.dart")):
                run(f"dart compile {name}", [dart, "compile", "exe", path, "-o", exe(name)], DART)
        if "long" in parts:
            encoded = {"DTDB_TEST_ENCODE": "65536"}  # 変換したファイルでも行う
            seed = str(int(time.time()))
            script = lambda name, *a: [sys.executable, os.path.join("tests", name), seed, *a]
            cross = lambda name, *a: [sys.executable, os.path.join("test", "cross", name), *a]
            if py:
                together([(f"python {x.split('_')[0]} encoded", script(x + ".py", "50"), PYTHON, encoded)
                          for x in ("kill_processes", "power_loss", "random_queries", "random_extra")])
                together([("python kill", script("kill_processes.py", "50"), PYTHON),
                          ("python power loss", script("power_loss.py", "50"), PYTHON),
                          ("python random", script("random_queries.py", "50"), PYTHON),
                          ("python random extra", script("random_extra.py", "50"), PYTHON)])
            if dart:
                together([("dart kill", [exe("kill"), seed, "50"], DART), ("dart random", [exe("random"), seed, "50"], DART)])
                together([(f"dart {k} encoded", [exe(k), seed, "50", "encoded"], DART) for k in ("kill", "random")])
            if py and dart:
                run("cross lock", cross("lock.py", exe("driver")), DART)
                together([(f"cross {k}", cross("cross.py", k, "alternate", exe("driver"), seed, "40"), DART)
                          for k in ("queries", "extra")])
                together([(f"cross {k} encoded", cross("cross.py", k, "alternate", exe("driver"), seed, "40"), DART, encoded)
                          for k in ("queries", "extra")])
        if dart and "long" in parts:
            example = os.path.join(ROOT, "encryption_example")
            run("encryption example, pub get", [dart, "pub", "get"], example)
            run("encryption example", [dart, "run", "bin/encryption_example.dart"], example)
        if "bench" in parts:
            for kind in ("memory", "disk"):
                if py:
                    run(f"python bench {kind}", [sys.executable, os.path.join("bench", "bench.py"), "100000", kind], PYTHON, True)
                if dart:
                    run(f"dart bench {kind}", [exe("bench"), "100000", kind], DART, True)
    print("\n".join(f"{'OK    ' if code == 0 else 'FAILED'} {name} ({s:.0f} s)" for name, code, s in results))
    return int(any(code for _, code, _ in results))


if __name__ == "__main__":
    sys.exit(main(set(sys.argv[1:])))
