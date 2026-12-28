# coding: utf-8
"""
このフォルダは delta_trace_db 0.10.1 の公開テストの複製。
import される DeltaTraceDatabase をディスク版に差し替え、テストは書き換えずに実行する。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import delta_trace_db
import delta_trace_db.db.delta_trace_db_core as core
from adapter import DiskAsMemory

delta_trace_db.DeltaTraceDatabase = core.DeltaTraceDatabase = DiskAsMemory
