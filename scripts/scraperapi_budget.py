"""Write-ahead credit reservations. No secrets or target URLs in the ledger."""

import json
import os
import subprocess
import time
from pathlib import Path


MONTHLY_CAP = 900
# A rolling window covers every monthly billing cycle without assuming reset day.
# Include time for the last in-flight request to finish before expiring its entry.
WINDOW_SECONDS = 31 * 86400 + 180
LEDGER = Path(".github/scraperapi-budget.json")


def active_reservations(text, now):
    records = json.loads(text)
    if not isinstance(records, list):
        raise ValueError("invalid credit ledger")
    active = []
    for entry in records:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ValueError("invalid credit record")
        timestamp, credits = entry
        if (type(timestamp) is not int or timestamp <= 0 or timestamp > now
                or type(credits) is not int or credits <= 0):
            raise ValueError("invalid credit record")
        if now - timestamp < WINDOW_SECONDS:
            active.append(entry)
    return active


def _publish(path):
    """A non-fast-forward or any failed write must stop the paid request."""
    env = os.environ.copy()
    env.pop("SCRAPERAPI_KEY", None)
    for command in (
        ["git", "commit", "--only", "-m", "Reserve Visa Bulletin recovery credits",
         "--", str(path)],
        ["git", "push", "origin", "HEAD:refs/heads/main"],
    ):
        subprocess.run(command, check=True, timeout=45, env=env, capture_output=True)


def reserve(cost, *, publish, path=LEDGER):
    """Commit the maximum charge before sending. Never assume failed attempts are free."""
    import fcntl  # Linux/macOS; unsupported platforms can still use the free routes.

    if type(cost) is not int or cost <= 0:
        raise ValueError("invalid reservation amount")
    if publish and (os.getenv("GITHUB_ACTIONS") != "true" or
                    os.getenv("GITHUB_REF") != "refs/heads/main"):
        raise ValueError("only the main refresh may publish credit reservations")
    if not publish:
        # Local runs have an independent ignored ledger; never modify the checkout.
        path = Path(".cache/scraperapi-local.json")
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = int(time.time())
        # A missing tracked file is a failure, never an implicit budget reset.
        text = path.read_text() if publish or path.exists() else "[]"
        records = active_reservations(text, now)
        if sum(credits for _, credits in records) + cost > MONTHLY_CAP:
            return False
        records.append([now, cost])
        temp = path.with_suffix(".tmp")
        temp.write_text("[\n" + ",\n".join("  " + json.dumps(item) for item in records) + "\n]\n")
        temp.replace(path)
        if publish:
            _publish(path)
        return True
