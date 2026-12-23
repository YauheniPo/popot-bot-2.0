#!/usr/bin/env python3
"""Push main to the Azure DevOps mirror with one concurrent-update retry."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time

MIRROR_URL = "https://dev.azure.com/YauheniPo/popot-bot-2.0/_git/popot-bot-2.0"
ADO_USERNAME_ENV = "ADO_USERNAME"
ADO_USERNAME_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
CONCURRENT_UPDATE_ERROR = "TF401028:"
RETRY_DELAY_SECONDS = 2
PUSH_TIMEOUT_SECONDS = 120
TIMEOUT_EXIT_CODE = 124
CONFIGURATION_EXIT_CODE = 2
TIMEOUT_MESSAGE = "Azure DevOps mirror push timed out.\n"


def validate_ado_username(username: str) -> str:
    """Validate a GitHub account login before using it in the credential helper."""
    if not ADO_USERNAME_PATTERN.fullmatch(username):
        raise ValueError(f"{ADO_USERNAME_ENV} must be a valid GitHub account login")
    return username


def ado_username() -> str:
    """Return the validated GitHub account login configured for the ADO mirror."""
    return validate_ado_username(os.environ.get(ADO_USERNAME_ENV, ""))


def credential_helper(username: str) -> str:
    """Return the repository-scoped Git credential helper for an ADO account."""
    safe_username = validate_ado_username(username)
    return (
        "credential.https://dev.azure.com.helper="
        f'!f() {{ echo "username={safe_username}"; echo "password=$ADO_PAT"; }}; f'
    )


def push_command(username: str) -> list[str]:
    """Return the Git command that pushes main with the scoped ADO helper."""
    return [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        credential_helper(username),
        "push",
        MIRROR_URL,
        "main",
    ]


def push_main(username: str) -> subprocess.CompletedProcess[str]:
    """Push main to ADO and capture combined output for retry decisions."""
    command = push_command(username)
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
    try:
        username = ado_username()
    except ValueError as error:
        print(error, file=sys.stderr, flush=True)
        return CONFIGURATION_EXIT_CODE
    first = push_main(username)
    print(first.stdout, end="", flush=True)
    if first.returncode == 0:
        return 0
    if CONCURRENT_UPDATE_ERROR not in first.stdout:
        return first.returncode
    print("Azure main changed during push. Retrying once in 2 seconds.", flush=True)
    time.sleep(RETRY_DELAY_SECONDS)
    retry = push_main(username)
    print(retry.stdout, end="", flush=True)
    return retry.returncode


if __name__ == "__main__":
    raise SystemExit(main())
