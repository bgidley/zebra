#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3>=1.35", "aws-bedrock-token-generator>=1.1.0"]
# ///
"""Host-side Bedrock token bridge for the work Zebra (WZ6, #340).

Runs on the Mac (launchd, every 30 minutes and at login), never in the sandbox. It turns the
owner's AWS SSO session into a short-lived, Bedrock-only credential and writes it atomically to
the bridge folder, which the sandbox mounts read-only. The sandbox never sees ``~/.aws``.

Modes:
    key (default)  mint a short-term Bedrock API key (``aws-bedrock-token-generator``, at most
                   12 h, and never valid past the SSO credentials it is signed with). Written as
                   ``{"token": ..., "expires_at": ...}``.
    session        write ``aws configure export-credentials --profile X --format process``
                   output. A full-scope short-term session: weaker isolation (see the runbook).

When the SSO session has expired nothing is written and the old file is left alone (Zebra then
sees its expiry); the job logs ``run `aws sso login --profile X``` and exits 1.

Host dependencies: ``uv`` (resolves boto3 and aws-bedrock-token-generator on first run) and, for
``--mode session``, the AWS CLI v2 on PATH. See ``specs/work-zebra-mac-runbook.md``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger("bedrock-token")

DEFAULT_OUT = "~/Library/Application Support/ZebraWork/bridge/bedrock-token"
MAX_KEY_LIFETIME = timedelta(hours=12)
EXIT_OK = 0
EXIT_SESSION_EXPIRED = 1


class SessionExpired(Exception):
    """The SSO session (or its credentials) cannot be used; the user must log in again."""


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def login_hint(profile: str) -> str:
    return f"run `aws sso login --profile {profile}`"


def write_atomic(path: Path, text: str) -> None:
    """Write *text* to *path* via a 0600 temp file in the same directory and a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".bedrock-token.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def mint_key(profile: str, region: str) -> tuple[str, datetime | None]:
    """Mint a Bedrock API key from the SSO profile: ``(key, credentials expiry or None)``.

    Raises ``SessionExpired`` when the profile's SSO credentials cannot be fetched.
    """
    import boto3
    from aws_bedrock_token_generator import provide_token
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        session = boto3.Session(profile_name=profile)
        credentials = session.get_credentials()
        if credentials is None:
            raise SessionExpired("no credentials for the profile")
        credentials.get_frozen_credentials()  # forces the SSO fetch / refresh

        class _Provider:  # the generator only calls .load()
            def load(self):
                return credentials

        key = provide_token(
            region=region, aws_credentials_provider=_Provider(), expiry=MAX_KEY_LIFETIME
        )
    except (BotoCoreError, ClientError, RuntimeError) as e:
        raise SessionExpired(f"{type(e).__name__}: {e}") from None
    expiry = getattr(credentials, "_expiry_time", None)  # botocore's refreshable credentials
    return key, expiry


def export_process(profile: str) -> str:
    """The text of ``aws configure export-credentials --profile X --format process``."""
    try:
        done = subprocess.run(
            ["aws", "configure", "export-credentials", "--profile", profile, "--format", "process"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SessionExpired(f"could not run the AWS CLI: {e}") from None
    if done.returncode != 0:
        raise SessionExpired(done.stderr.strip() or f"aws exited {done.returncode}")
    return done.stdout


def key_document(key: str, creds_expiry: datetime | None, now: datetime) -> tuple[str, datetime]:
    """The file text for a key and its expiry: 12 h, capped at the credentials' own expiry."""
    expires = now + MAX_KEY_LIFETIME
    if creds_expiry is not None:
        if creds_expiry.tzinfo is None:
            creds_expiry = creds_expiry.replace(tzinfo=UTC)
        expires = min(expires, creds_expiry)
    if expires <= now:
        raise SessionExpired("the SSO credentials have already expired")
    return json.dumps({"token": key, "expires_at": _iso(expires)}) + "\n", expires


def session_document(raw: str, now: datetime) -> tuple[str, datetime | None]:
    """Validate ``export-credentials`` process output; return it as the file text."""
    try:
        data = json.loads(raw)
        if not (data.get("AccessKeyId") and data.get("SecretAccessKey")):
            raise ValueError("no AccessKeyId / SecretAccessKey")
        expires = None
        if data.get("Expiration"):
            expires = datetime.fromisoformat(str(data["Expiration"]).replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
    except (ValueError, AttributeError) as e:
        raise SessionExpired(f"unusable export-credentials output: {e}") from None
    if expires is not None and expires <= now:
        raise SessionExpired("the exported session has already expired")
    return json.dumps(data) + "\n", expires


def run(
    mode: str,
    profile: str,
    region: str,
    out: Path,
    *,
    mint: Callable[[str, str], tuple[str, datetime | None]] = mint_key,
    export: Callable[[str], str] = export_process,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """One bridge run. Returns the exit code; writes *out* only on success."""
    try:
        started = now()
        if mode == "session":
            text, expires = session_document(export(profile), started)
        else:
            key, creds_expiry = mint(profile, region)
            text, expires = key_document(key, creds_expiry, started)
    except SessionExpired as e:
        logger.error("AWS session expired (%s): %s", e, login_hint(profile))
        return EXIT_SESSION_EXPIRED
    write_atomic(out, text)
    logger.info(
        "wrote %s token to %s, expires %s", mode, out, _iso(expires) if expires else "unknown"
    )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a Bedrock credential for the work Zebra.")
    parser.add_argument("--mode", choices=["key", "session"], default="key")
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"))
    parser.add_argument(
        "--region", default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    )
    parser.add_argument("--out", default=DEFAULT_OUT, help="token file (default: %(default)s)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if not args.profile:
        parser.error("--profile (or AWS_PROFILE) is required")
    if args.mode == "key" and not args.region:
        parser.error("--region (or AWS_REGION) is required for --mode key")
    return run(args.mode, args.profile, args.region or "", Path(args.out).expanduser())


if __name__ == "__main__":
    sys.exit(main())
