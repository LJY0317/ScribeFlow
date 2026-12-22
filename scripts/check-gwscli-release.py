#!/usr/bin/env python3
"""Verify the reviewed official Linux CLI; optionally keep it for private storage."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import tempfile
import urllib.request
from pathlib import Path


def fetch(path: Path) -> None:
    release = json.loads(Path(__file__).with_name("gwscli-release.json").read_text())
    with urllib.request.urlopen(release["url"], timeout=30) as response:
        if response.geturl() != release["url"]:
            raise SystemExit("Unexpected official CLI download origin")
        data = response.read(release["size"] + 1)
    if len(data) != release["size"] or hashlib.sha256(data).hexdigest() != release["sha256"]:
        raise SystemExit("Google published a different CLI release. Review it and update scripts/gwscli-release.json. "
                         "Existing deployments keep using their stored copy.")
    with path.open("xb") as output:
        output.write(data)
    path.chmod(0o500)


def smoke(cli: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="scribeflow-cli-smoke-") as home:
        # No auth setup, user data, existing login or token is involved.
        env = {"HOME": home, "XDG_CONFIG_HOME": home, "PATH": os.defpath, "LANG": "C.UTF-8",
               "GWSCLI_TELEMETRY_ENABLED": "0"}

        def run(*args):
            result = subprocess.run([str(cli), *args], env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, check=True, timeout=20)
            return (result.stdout + result.stderr).decode("utf-8")

        print(run("version").strip())
        output = run("drive", "download_file_content", "--help")
        if not all(flag in output for flag in ("--fileId", "--destinationPath")):
            raise SystemExit("The official CLI download interface changed")
        # Connection-token support is the one authentication contract used.
        if b"GWSCLI_OAUTH_TOKEN" not in cli.read_bytes():
            raise SystemExit("The official CLI no longer supports connection tokens")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", type=Path, help="keep the verified binary at this new path")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="scribeflow-cli-") as directory:
        path = options.download or Path(directory) / "gwscli"
        fetch(path)
        if platform.system() == "Linux" and platform.machine() == "x86_64":
            smoke(path)
    print("Reviewed official CLI release verified; no OAuth or model calls.")


if __name__ == "__main__":
    main()
