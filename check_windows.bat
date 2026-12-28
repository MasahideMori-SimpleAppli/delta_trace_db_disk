@echo off
rem Windows PC check of the Dart version. Double-click this file.
rem Flutter for Windows desktop must be installed. The result is saved in check_result.txt.
setlocal
cd /d "%~dp0"
where flutter >nul 2>nul
if errorlevel 1 (
  echo Flutter was not found. Install Flutter for Windows desktop, and add it to PATH.
  pause
  exit /b 1
)
set OUT=%~dp0check_result.txt
echo delta_trace_db_disk check > "%OUT%"
ver >> "%OUT%"
echo 1/3 Tests of the package (a few minutes)
cd dart
call flutter pub get >> "%OUT%" 2>&1
call dart test >> "%OUT%" 2>&1
if errorlevel 1 (echo RESULT package: FAILED >> "%OUT%") else (echo RESULT package: OK >> "%OUT%")
cd ..\flutter_example
echo 2/3 Tests in the desktop application. A window opens and closes by itself.
call flutter pub get >> "%OUT%" 2>&1
call flutter test integration_test/app_test.dart -d windows >> "%OUT%" 2>&1
if errorlevel 1 (echo RESULT application: FAILED >> "%OUT%") else (echo RESULT application: OK >> "%OUT%")
cd ..\dart
echo 3/3 Benchmark
call dart compile exe benchmark/benchmark.dart -o bench.exe >> "%OUT%" 2>&1
bench.exe 100000 memory >> "%OUT%" 2>&1
bench.exe 100000 async >> "%OUT%" 2>&1
del bench.exe
cd ..
echo.
findstr /C:"RESULT" "%OUT%"
echo Details: check_result.txt
pause
