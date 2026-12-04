"""Send an opaque Matzpen signal to a single Slack incoming webhook.

This is a smoke-test entry point and a reusable notifier, not a listener.
Configure MATZPEN_SLACK_WEBHOOK_URL on the server via its secret settings.
Run python3 scripts/signal_dot_slack.py --test only for the approved test channel.
No WhatsApp payload, sender, recipient or identifier is accepted or sent.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
from urllib.parse import urlsplit

HOST = "hooks.slack.com"
WEBHOOK_PATH = re.compile(r"/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+")
SIGNAL = "מצפן: יש הודעות חדשות"
TEST_SIGNAL = "מצפן: בדיקת טריגר"


class SignalError(Exception):
    """An error safe to display, without credentials or response content."""


def send_signal(url: str, *, test: bool = False) -> None:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise SignalError("Invalid Slack incoming webhook URL.") from None
    if (
        parts.scheme != "https"
        or parts.netloc != HOST
        or not WEBHOOK_PATH.fullmatch(parts.path)
        or parts.query
        or parts.fragment
    ):
        raise SignalError("Invalid Slack incoming webhook URL.")
    message = TEST_SIGNAL if test else SIGNAL
    body = json.dumps({"text": message}, ensure_ascii=False).encode("utf-8")
    connection = http.client.HTTPSConnection(HOST, timeout=5)
    try:
        connection.request(
            "POST", parts.path, body=body, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        if response.status != 200 or response.read(16).strip() != b"ok":
            raise SignalError(f"Slack did not accept the signal (HTTP {response.status}).")
    except (OSError, http.client.HTTPException):
        raise SignalError("Could not confirm the Slack signal; do not retry blindly.") from None
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", required=True)
    parser.parse_args()
    try:
        send_signal(os.environ.get("MATZPEN_SLACK_WEBHOOK_URL", ""), test=True)
    except SignalError as exc:
        parser.exit(1, f"{exc}\n")
    print("Slack accepted the test signal. Check separately that the Dot ran.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
