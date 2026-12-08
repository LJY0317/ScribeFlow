#!/usr/bin/env python3
"""Credential-free Linux smoke test for the reviewed official CLI artifact."""

import os
import subprocess
import tempfile
from pathlib import Path

from scribeflow.cloud_transfer import _install_cli


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="scribeflow-cli-smoke-") as directory:
        root = Path(directory)
        cli = root / "gwscli"
        _install_cli(cli)
        env = {"HOME": directory, "XDG_CONFIG_HOME": str(root / ".config"),
               "PATH": os.defpath, "LANG": "C.UTF-8", "GWSCLI_TELEMETRY_ENABLED": "0"}
        # No auth setup, user data, existing login or token is involved.
        version = subprocess.run([str(cli), "version"], env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, check=True, timeout=15)
        print(version.stdout.decode("utf-8").strip())
        help_result = subprocess.run([str(cli), "drive", "download_file_content", "--help"],
                                     env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                     check=True, timeout=20)
        output = help_result.stdout.decode("utf-8") + help_result.stderr.decode("utf-8")
        if not all(flag in output for flag in ("--fileId", "--destinationPath")):
            raise RuntimeError("The official CLI download interface changed")
        auth_help = subprocess.run([str(cli), "auth", "--help"], env=env, stdin=subprocess.DEVNULL,
                                   capture_output=True, check=True, timeout=20)
        if not all(word in auth_help.stdout.decode("utf-8") for word in ("login", "status", "setup")):
            raise RuntimeError("The official CLI native authorization interface changed")
        print("Reviewed official CLI artifact and command interface verified; no OAuth or model calls.")


if __name__ == "__main__":
    main()
