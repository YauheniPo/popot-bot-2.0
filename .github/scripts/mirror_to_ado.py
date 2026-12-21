#!/usr/bin/env python3
"""Push main to the Azure DevOps mirror with one concurrent-update retry."""

from __future__ import annotations

import subprocess
import time

MIRROR_URL = "https://dev.azure.com/YauheniPo/popot-bot-2.0/_git/popot-bot-2.0"
ADO_USERNAME = "YauheniPo"
ADO_PAT_ENV = "ADO_PAT"
CREDENTIAL_HELPER = (
    "credential.https://dev.azure.com.helper="
    f'!f() {{ echo "username={ADO_USERNAME}"; echo "password=${ADO_PAT_ENV}"; }}; f'
)
CONCURRENT_UPDATE_ERROR = "TF401028:"
RETRY_DELAY_SECONDS = 2
PUSH_TIMEOUT_SECONDS = 120
TIMEOUT_EXIT_CODE = 124
TIMEOUT_MESSAGE = "Azure DevOps mirror push timed out.\n"


def push_command() -> list[str]:
    """Return the Git command that pushes main with the scoped ADO helper."""
    return [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        CREDENTIAL_HELPER,
        "push",
        MIRROR_URL,
        "main",
    ]


def push_main() -> subprocess.CompletedProcess[str]:
    """Push main to ADO and capture combined output for retry decisions."""
    command = push_command()
    try:
        return subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
            timeout=PUSH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, TIMEOUT_EXIT_CODE, stdout=TIMEOUT_MESSAGE)


def main() -> int:
    """Push main, retrying once when Azure reports a concurrent update."""
    first = push_main()
    print(first.stdout, end="", flush=True)
    if first.returncode == 0:
        return 0
    if CONCURRENT_UPDATE_ERROR not in first.stdout:
        return first.returncode
    print("Azure main changed during push. Retrying once in 2 seconds.", flush=True)
    time.sleep(RETRY_DELAY_SECONDS)
    retry = push_main()
    print(retry.stdout, end="", flush=True)
    return retry.returncode


if __name__ == "__main__":
    raise SystemExit(main())
