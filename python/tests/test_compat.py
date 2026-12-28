# coding: utf-8
import os
import subprocess
import sys


def test_existing_tests_pass_on_the_disk_version():
    here = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", os.path.join(here, "compat")],
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stdout[-3000:]
