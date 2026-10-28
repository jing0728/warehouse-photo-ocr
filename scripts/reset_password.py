"""Reset a warehouse account password from this machine.

The new password is typed interactively and echoed nowhere: it never appears in
argv, in the shell history, in the process list or in this project's logs. Only
the resulting PBKDF2 hash and a fresh salt are stored, exactly as the sign-up
path writes them.

    .\\.venv\\Scripts\\python.exe scripts\\reset_password.py            # list accounts
    .\\.venv\\Scripts\\python.exe scripts\\reset_password.py xxx1125    # reset one
"""
from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from core import Store  # noqa: E402

DATA = Path(os.environ.get("WAREHOUSE_OCR_DATA", ROOT / "data"))
MINIMUM_LENGTH = 8


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    database = DATA / "warehouse_ocr.sqlite3"
    if not database.exists():
        raise SystemExit(f"no database at {database} (set WAREHOUSE_OCR_DATA if it lives elsewhere)")
    store = Store(database)
    accounts = store.list_users()

    if len(sys.argv) < 2:
        print(f"usage: python {Path(__file__).name} <username>\n")
        if not accounts:
            print("No accounts exist. Open the web UI: it will offer to create the first admin.")
        else:
            print("Accounts in this database:")
            for account in accounts:
                state = "active" if account["active"] else "disabled"
                print(f"  {account['username']:<24} {account['role']:<10} {state}")
        raise SystemExit(1)

    username = sys.argv[1].strip().lower()
    if not any(account["username"] == username for account in accounts):
        known = ", ".join(account["username"] for account in accounts) or "(none)"
        raise SystemExit(f"no such account: {username}\nknown accounts: {known}")

    # Catches the genuinely head-less case (a service, pythonw, any process
    # with no console at all), where getpass would otherwise fall through to a
    # stdin that nothing ever writes to.
    #
    # It does NOT catch every non-interactive run on Windows. getpass reads the
    # console directly via msvcrt, and a redirect applied by an MSYS shell
    # ("... < /dev/null" under Git Bash) is invisible to it: the process keeps
    # its console handle and sys.stdin.isatty() still reports True, so the
    # prompt simply waits for a keystroke that never comes. Run this in a real
    # terminal; there is no reliable guard against that case here.
    if not sys.stdin.isatty():
        raise SystemExit(
            "this script needs an interactive terminal: it prompts for the password\n"
            "without echoing it. Run it directly in PowerShell or cmd, not through a\n"
            "pipe, a redirect or a task runner."
        )

    # getpass reads straight from the terminal without echoing. A password
    # passed as an argument instead would be visible in the process list and
    # persisted to shell history.
    print(f"Resetting the password for {username}.")
    print(f"Type the new password (at least {MINIMUM_LENGTH} characters). Nothing is shown as you type.")
    try:
        first = getpass.getpass("New password: ")
        second = getpass.getpass("Repeat it:    ")
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("\naborted, password unchanged")

    if first != second:
        raise SystemExit("the two entries differ, password unchanged")
    if len(first) < MINIMUM_LENGTH:
        raise SystemExit(f"too short: at least {MINIMUM_LENGTH} characters, password unchanged")

    result = store.set_password(username, first)
    print(
        f"\nDone. {result['username']} ({result['role']}) can sign in with the new password."
        f"\n{result['sessions_invalidated']} existing session(s) were signed out."
    )


if __name__ == "__main__":
    main()
