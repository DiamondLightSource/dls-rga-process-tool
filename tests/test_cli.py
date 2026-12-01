import subprocess
import sys

from dls_rga_process_tool import __version__


def test_cli_version():
    cmd = [sys.executable, "-m", "dls_rga_process_tool", "--version"]
    assert subprocess.check_output(cmd).decode().strip() == __version__
