"""The host-side Bedrock token bridge (WZ6, #340), against the real WZ1 token reader.

The script runs on the Mac; here its commands are injected. What it writes is parsed by
``zebra_tasks.llm.bedrock`` itself, and a rotated file is used by the next ``BedrockLLM`` call
without a restart.
"""

import importlib.util
import io
import json
import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from botocore.awsrequest import AWSResponse
from urllib3 import HTTPResponse
from zebra_tasks.llm import bedrock
from zebra_tasks.llm.base import LLMProviderAuthError, Message

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "mac-container"
    / "bedrock-token"
    / "bedrock_token.py"
)
spec = importlib.util.spec_from_file_location("bedrock_token_script", SCRIPT)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

NOW = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("ZEBRA_BEDROCK_", "ZEBRA_NOTIFY_", "ZEBRA_SMTP_", "AWS_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    bedrock.reset_clients()
    yield
    bedrock.reset_clients()


def _now():
    return NOW


def _process_output(expiry=NOW + timedelta(hours=1), key="AKIAEXAMPLE") -> str:
    return json.dumps(
        {
            "Version": 1,
            "AccessKeyId": key,
            "SecretAccessKey": "secret",
            "SessionToken": "session-token",
            "Expiration": expiry.isoformat(),
        }
    )


def _no_mint(profile, region):
    raise AssertionError("mint must not be called")


def _no_export(profile):
    raise AssertionError("export must not be called")


def _read_credentials(path: Path):
    return bedrock.parse_token_file(path.read_text())


# --- writing ----------------------------------------------------------------------------


def test_key_mode_writes_format_2_with_0600_and_the_real_reader_parses_it(tmp_path):
    out = tmp_path / "bridge" / "bedrock-token"  # the folder does not exist yet
    code = bridge.run(
        "key", "work", "eu-west-1", out, mint=lambda p, r: ("bedrock-api-key-abc", None), now=_now
    )
    assert code == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert json.loads(out.read_text()) == {
        "token": "bedrock-api-key-abc",
        "expires_at": "2026-11-27T21:00:00Z",  # 12 h
    }
    credentials = _read_credentials(out)
    assert credentials.token == "bedrock-api-key-abc"
    assert credentials.expires_at == NOW + timedelta(hours=12)


def test_key_never_outlives_the_sso_credentials(tmp_path):
    out = tmp_path / "bedrock-token"
    soon = NOW + timedelta(hours=3)
    bridge.run("key", "work", "eu-west-1", out, mint=lambda p, r: ("k", soon), now=_now)
    assert _read_credentials(out).expires_at == soon


def test_key_mode_passes_profile_and_region_to_the_minter(tmp_path):
    seen = []

    def mint(profile, region):
        seen.append((profile, region))
        return "k", None

    bridge.run("key", "work-profile", "us-east-1", tmp_path / "t", mint=mint, now=_now)
    assert seen == [("work-profile", "us-east-1")]


def test_session_mode_round_trips_through_the_real_reader(tmp_path):
    out = tmp_path / "bedrock-token"
    code = bridge.run(
        "session", "work", "", out, export=lambda p: _process_output(), now=_now, mint=_no_mint
    )
    assert code == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    credentials = _read_credentials(out)
    assert credentials.access_key_id == "AKIAEXAMPLE"
    assert credentials.secret_access_key == "secret"
    assert credentials.session_token == "session-token"
    assert credentials.expires_at == NOW + timedelta(hours=1)


def test_write_is_atomic_and_leaves_no_temp_files(tmp_path, monkeypatch):
    out = tmp_path / "bedrock-token"
    out.write_text("old")
    renamed = []
    real_replace = os.replace

    def replace(src, dst):
        # at rename time the new content is complete and already 0600
        assert Path(src).parent == out.parent
        assert Path(src).read_text() == "new\n"
        assert stat.S_IMODE(os.stat(src).st_mode) == 0o600
        assert out.read_text() == "old"  # readers still see the old file
        renamed.append(dst)
        real_replace(src, dst)

    monkeypatch.setattr(bridge.os, "replace", replace)
    bridge.write_atomic(out, "new\n")
    assert renamed == [out]
    assert out.read_text() == "new\n"
    assert os.listdir(tmp_path) == ["bedrock-token"]


def test_failed_write_keeps_the_old_file_and_cleans_up(tmp_path, monkeypatch):
    out = tmp_path / "bedrock-token"
    out.write_text("old")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(bridge.os, "replace", boom)
    with pytest.raises(OSError):
        bridge.write_atomic(out, "new")
    assert out.read_text() == "old"
    assert os.listdir(tmp_path) == ["bedrock-token"]


def test_an_existing_loose_file_is_replaced_with_0600(tmp_path):
    out = tmp_path / "bedrock-token"
    out.write_text("old")
    out.chmod(0o644)
    bridge.write_atomic(out, "new")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


# --- expired SSO ------------------------------------------------------------------------


def test_expired_sso_in_key_mode_writes_nothing_and_says_what_to_run(tmp_path, caplog):
    out = tmp_path / "bedrock-token"
    out.write_text("previous")

    def mint(profile, region):
        raise bridge.SessionExpired("Token has expired and refresh failed")

    with caplog.at_level(logging.ERROR, logger="bedrock-token"):
        code = bridge.run("key", "work", "eu-west-1", out, mint=mint, now=_now)
    assert code == 1
    assert out.read_text() == "previous"
    assert os.listdir(tmp_path) == ["bedrock-token"]
    assert "run `aws sso login --profile work`" in caplog.text


def test_expired_sso_in_session_mode_writes_nothing(tmp_path, caplog):
    out = tmp_path / "bedrock-token"

    def export(profile):
        raise bridge.SessionExpired("Error loading SSO Token")

    with caplog.at_level(logging.ERROR, logger="bedrock-token"):
        code = bridge.run("session", "work", "", out, export=export, now=_now)
    assert code == 1
    assert not out.exists()
    assert "run `aws sso login --profile work`" in caplog.text


@pytest.mark.parametrize(
    "raw",
    ["", "not json", json.dumps({"Version": 1}), _process_output(expiry=NOW - timedelta(hours=1))],
)
def test_unusable_or_expired_export_writes_nothing(tmp_path, raw):
    out = tmp_path / "bedrock-token"
    code = bridge.run("session", "work", "", out, export=lambda p: raw, now=_now)
    assert code == 1
    assert not out.exists()


def test_credentials_already_expired_write_nothing(tmp_path):
    out = tmp_path / "bedrock-token"
    code = bridge.run(
        "key", "work", "r", out, mint=lambda p, r: ("k", NOW - timedelta(minutes=1)), now=_now
    )
    assert code == 1
    assert not out.exists()


def test_the_old_file_then_fails_in_zebra_with_the_login_message(tmp_path, monkeypatch):
    """What Zebra sees when the bridge stops refreshing: the expiry, and what to run."""
    out = tmp_path / "bedrock-token"
    past = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out.write_text(json.dumps({"token": "old", "expires_at": past}))
    monkeypatch.setenv("ZEBRA_BEDROCK_TOKEN_FILE", str(out))
    monkeypatch.setenv("ZEBRA_BEDROCK_SSO_PROFILE", "work")
    with pytest.raises(LLMProviderAuthError, match="aws sso login --profile work"):
        bedrock.get_client()


def test_main_exit_codes(tmp_path, monkeypatch):
    out = tmp_path / "t"
    monkeypatch.delenv("AWS_REGION")
    monkeypatch.setattr(
        bridge, "export_process", lambda profile: (_ for _ in ()).throw(bridge.SessionExpired("x"))
    )
    assert bridge.main(["--mode", "session", "--profile", "p", "--out", str(out)]) == 1
    with pytest.raises(SystemExit):  # no profile
        bridge.main(["--mode", "session", "--out", str(out)])
    with pytest.raises(SystemExit):  # key mode needs a region
        bridge.main(["--profile", "p", "--out", str(out)])


# --- rotation without a restart ---------------------------------------------------------


@pytest.fixture
def captured(monkeypatch):
    """Every Converse request's ``Authorization`` header; the HTTP call is answered locally."""
    seen: list[str] = []
    real_make_client = bedrock.make_client

    def respond(request, **_kwargs):
        auth = request.headers["Authorization"]
        seen.append(auth.decode() if isinstance(auth, bytes) else auth)
        body = json.dumps(
            {
                "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }
        ).encode()
        raw = HTTPResponse(
            body=io.BytesIO(body),
            status=200,
            headers={"content-type": "application/json"},
            preload_content=False,
        )
        return AWSResponse(request.url, 200, {"content-type": "application/json"}, raw)

    def make_client(region, credentials):
        client = real_make_client(region, credentials)
        client.meta.events.register("before-send.bedrock-runtime", respond)
        return client

    monkeypatch.setattr(bedrock, "make_client", make_client)
    return seen


async def test_rotated_key_is_used_by_the_next_call_without_restart(
    tmp_path, monkeypatch, captured
):
    out = tmp_path / "bridge" / "bedrock-token"
    monkeypatch.setenv("ZEBRA_BEDROCK_TOKEN_FILE", str(out))
    llm = bedrock.BedrockLLM("low")  # one provider object across both calls

    bridge.run("key", "work", "eu-west-1", out, mint=lambda p, r: ("key-one", None))
    await llm.complete([Message.user("hi")])
    os.utime(out, ns=(1_000_000_000, 1_000_000_000))  # mtime granularity must not matter

    bridge.run("key", "work", "eu-west-1", out, mint=lambda p, r: ("key-two", None))
    os.utime(out, ns=(2_000_000_000, 2_000_000_000))
    await llm.complete([Message.user("hi again")])

    assert captured == ["Bearer key-one", "Bearer key-two"]


async def test_switching_to_session_mode_is_picked_up_too(tmp_path, monkeypatch, captured):
    out = tmp_path / "bedrock-token"
    monkeypatch.setenv("ZEBRA_BEDROCK_TOKEN_FILE", str(out))
    llm = bedrock.BedrockLLM("low")

    bridge.run("key", "work", "eu-west-1", out, mint=lambda p, r: ("key-one", None))
    await llm.complete([Message.user("hi")])
    os.utime(out, ns=(1_000_000_000, 1_000_000_000))

    expiry = datetime.now(UTC) + timedelta(hours=1)
    bridge.run("session", "work", "", out, export=lambda p: _process_output(expiry))
    os.utime(out, ns=(2_000_000_000, 2_000_000_000))
    await llm.complete([Message.user("hi again")])

    assert captured[0] == "Bearer key-one"
    assert captured[1].startswith("AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/")  # SigV4 now


async def test_a_call_after_the_key_expires_fails_with_the_login_message(
    tmp_path, monkeypatch, captured
):
    out = tmp_path / "bedrock-token"
    monkeypatch.setenv("ZEBRA_BEDROCK_TOKEN_FILE", str(out))
    monkeypatch.setenv("ZEBRA_BEDROCK_SSO_PROFILE", "work")
    llm = bedrock.BedrockLLM("low")
    bridge.run("key", "work", "eu-west-1", out, mint=lambda p, r: ("k", None))
    await llm.complete([Message.user("hi")])

    # time passes and the bridge could not refresh: the file's expiry is now in the past
    past = (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out.write_text(json.dumps({"token": "k", "expires_at": past}))
    os.utime(out, ns=(5_000_000_000, 5_000_000_000))
    with pytest.raises(LLMProviderAuthError, match="aws sso login --profile work"):
        await llm.complete([Message.user("hi")])
    assert captured == ["Bearer k"]
