"""zebra-work.sh against a stub runtime (#336): the sandbox flags, env files and lifecycle.

The real end-to-end run is the Linux/podman rehearsal (runbook; ``test_rehearsal.py``, gated).
Here the runtime CLI is ``fake_runtime.py`` and ``curl`` is a stub answering with the code in
``$FAKE_RT_STATE/health``, so every command runs in CI in a second.
"""

from __future__ import annotations

import json
import os
import plistlib
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parents[2]
SCRIPT = REPO / "deploy" / "mac-container" / "zebra-work.sh"
FAKE = Path(__file__).with_name("fake_runtime.py")
PREFIX = "zt"
PORT = "8199"


@pytest.fixture
def sandbox(tmp_path):
    """Run zebra-work.sh with a fake runtime; returns a runner and the paths it uses."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "health").write_text("200")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    rt = bin_dir / "fakert"
    rt.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    curl = bin_dir / "curl"
    # Honours -o/-w like the script uses it: prints the code for -w, fails (-f) unless 200.
    curl.write_text(
        '#!/bin/sh\ncode=$(cat "$FAKE_RT_STATE/health")\n'
        'case "$*" in *%\\{http_code\\}*) printf %s "$code";; esac\n'
        '[ "$code" = 200 ]\n'
    )
    for f in (rt, curl):
        f.chmod(0o755)
    src = tmp_path / "src"
    src.mkdir()
    (src / "Dockerfile").write_text("FROM scratch\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / "work.env").write_text(
        (REPO / "deploy" / "mac-container" / "work.env.example").read_text()
        + "KAGI_API_KEY=kagi-secret\n"
    )

    def run(*args: str, runtime: str = "container", check: bool = True, **extra: str):
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_RT_STATE": str(state),
            "ZEBRA_WORK_RUNTIME": runtime,
            "ZEBRA_WORK_RUNTIME_BIN": str(rt),
            "ZEBRA_WORK_PREFIX": PREFIX,
            "ZEBRA_WORK_PORT": PORT,
            "ZEBRA_WORK_HOME": str(home),
            "ZEBRA_WORK_SRC": str(src),
            "ZEBRA_WORK_HEALTH_TIMEOUT": "2",
            **extra,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
        )
        if check:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    def calls() -> list[list[str]]:
        path = state / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def runs(name: str) -> list[list[str]]:
        return [c for c in calls() if c[0] == "run" and f"{PREFIX}-{name}" in c]

    return run, calls, runs, home, state


def _values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]


def _env(path: Path) -> dict[str, str]:
    pairs = [line.split("=", 1) for line in path.read_text().splitlines() if "=" in line]
    return {k: v for k, v in pairs if not k.startswith("#")}


def test_up_builds_the_sandbox_topology(sandbox):
    run, calls, runs, home, _ = sandbox

    run("up")

    assert ["network", "create", "--internal", f"{PREFIX}-int"] in calls()
    assert ["volume", "create", f"{PREFIX}-pgdata"] in calls()
    # web and daemon share these, so they are host folders (a named volume attaches to one VM)
    assert (home / "data" / "library").is_dir()
    assert (home / "data" / "commons-keys").is_dir()
    assert stat.S_IMODE((home / "data" / "commons-keys").stat().st_mode) == 0o700
    order = [c[c.index("--name") + 1] for c in calls() if c[0] == "run" and "--name" in c]
    assert order == [f"{PREFIX}-{n}" for n in ("pg", "egress", "migrate", "embed", "web", "daemon")]


def test_app_containers_are_sandboxed(sandbox):
    run, _, runs, home, _ = sandbox

    run("up")

    for name in ("web", "daemon", "migrate", "embed"):
        (argv,) = runs(name)
        assert "--rm" in argv and "--read-only" in argv
        assert _values(argv, "--network") == [f"{PREFIX}-int"]
        assert {"/tmp", "/app/workspace"} <= set(_values(argv, "--tmpfs"))
        mounts = _values(argv, "-v")
        assert sorted(mounts) == sorted(
            [
                f"{home}/bridge:/bridge:ro",
                f"{home}/data/library:/root/.zebra/workflows",
                f"{home}/data/commons-keys:/root/.zebra-agent/commons-keys",
            ]
        ), mounts
        assert not any(".aws" in m or "work.env" in m for m in mounts)
        assert len(_values(argv, "--env-file")) == 1
    (web,) = runs("web")
    assert _values(web, "-p") == [f"127.0.0.1:{PORT}:8000"]
    assert all("-p" not in argv for n in ("daemon", "migrate", "pg", "egress") for argv in runs(n))


def test_daemon_runs_through_the_extra_ca_wrapper(sandbox):
    run, _, runs, _, _ = sandbox

    run("up")

    (daemon,) = runs("daemon")
    assert _values(daemon, "--entrypoint") == ["/app/docker/with-extra-ca.sh"]
    assert daemon[-3:] == ["python", "zebra-agent-web/manage.py", "run_daemon"]


def test_only_migrate_gets_the_owner_credentials(sandbox):
    run, _, runs, home, _ = sandbox

    run("up")

    (migrate,) = runs("migrate")
    assert migrate[-2:] == ["migrate", "--noinput"]
    db = _env(home / "db.env")
    app = _env(home / "run" / "app.env")
    owner = _env(home / "run" / "migrate.env")
    assert _values(migrate, "--env-file") == [str(home / "run" / "migrate.env")]
    assert (owner["ZEBRA_PG_MIGRATE_USER"], owner["ZEBRA_PG_MIGRATE_PASSWORD"]) == (
        "zebra_owner",
        db["ZEBRA_PG_OWNER_PASSWORD"],
    )
    assert "ZEBRA_PG_MIGRATE_PASSWORD" not in app
    assert db["ZEBRA_PG_OWNER_PASSWORD"] not in (home / "run" / "app.env").read_text()
    for name in ("web", "daemon", "embed"):
        (argv,) = runs(name)
        assert _values(argv, "--env-file") == [str(home / "run" / "app.env")]


def test_app_env_has_the_sandbox_settings(sandbox):
    run, _, _, home, _ = sandbox

    run("up")

    app = _env(home / "run" / "app.env")
    db = _env(home / "db.env")
    assert app["PGUSER"] == "zebra_app" and app["PGPASSWORD"] == db["ZEBRA_PG_APP_PASSWORD"]
    assert app["ZEBRA_DB_ENGINE"] == "postgresql"
    assert app["ZEBRA_DAEMON_AUTO_START"] == "0"
    assert app["DJANGO_DEBUG"] == "0"
    assert app["DJANGO_ALLOWED_HOSTS"] == "localhost,127.0.0.1"
    assert app["WEBAUTHN_RP_ID"] == "localhost"
    assert app["WEBAUTHN_ORIGIN"] == f"http://localhost:{PORT}"
    assert app["CSRF_TRUSTED_ORIGINS"] == f"http://localhost:{PORT}"
    assert app["ZEBRA_BEDROCK_TOKEN_FILE"] == "/bridge/bedrock-token"
    assert app["KAGI_API_KEY"] == "kagi-secret"  # work.env passes through as env
    # Apple container: addresses, not names (no bare-name DNS on custom networks).
    assert app["PGHOST"].startswith("192.168.")
    assert app["HTTPS_PROXY"].startswith("http://192.168.") and app["HTTPS_PROXY"].endswith(":3128")
    assert app["PGHOST"] in app["NO_PROXY"].split(",")


def test_podman_uses_container_names(sandbox):
    run, _, _, home, _ = sandbox

    run("up", runtime="podman")

    app = _env(home / "run" / "app.env")
    assert app["PGHOST"] == f"{PREFIX}-pg"
    assert app["HTTPS_PROXY"] == f"http://{PREFIX}-egress:3128"


def test_egress_gets_only_its_allowlist(sandbox):
    run, _, runs, home, _ = sandbox

    run("up")

    (egress,) = runs("egress")
    assert _values(egress, "--network") == [f"{PREFIX}-int", "default"]
    egress_env = (home / "run" / "egress.env").read_text()
    assert "ZEBRA_EGRESS_ALLOW=bedrock-runtime.eu-west-1.amazonaws.com" in egress_env
    assert "kagi-secret" not in egress_env and "PASSWORD" not in egress_env


def test_podman_egress_resolves_through_upstream_dns(sandbox):
    """Podman's DNS on an --internal network does not forward: egress needs real resolvers."""
    run, _, runs, _, _ = sandbox

    run("up", runtime="podman", ZEBRA_WORK_EGRESS_DNS="10.0.0.53,10.0.0.54")

    (egress,) = runs("egress")
    assert _values(egress, "--dns") == ["10.0.0.53", "10.0.0.54"]
    assert _values(egress, "--network") == [f"{PREFIX}-int", "podman"]
    for name in ("web", "daemon"):
        (argv,) = runs(name)
        assert "--dns" not in argv


def test_up_refuses_a_port_in_use(sandbox):
    run, _, runs, _, _ = sandbox
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = str(s.getsockname()[1])

        result = run("up", check=False, ZEBRA_WORK_PORT=port)

    assert result.returncode != 0
    assert f"127.0.0.1:{port} is in use" in result.stderr
    assert runs("web") == []


def test_upgrade_takes_a_backup_before_migrating(sandbox):
    run, calls, _, home, _ = sandbox
    run("up")

    run("upgrade")

    (backup,) = (home / "backups").iterdir()
    assert backup.name.startswith("pre-upgrade-")
    assert (backup / "zebra.pgdump").read_text() == "fake-dump"
    names = [c[c.index("--name") + 1] if "--name" in c else c[:2] for c in calls()]
    dump = next(i for i, c in enumerate(calls()) if "pg_dump" in c)
    assert dump < max(i for i, n in enumerate(names) if n == f"{PREFIX}-migrate")


def test_secrets_are_owner_only(sandbox):
    run, _, _, home, _ = sandbox

    run("up")

    for path in (home / "db.env", *sorted((home / "run").iterdir())):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    for path in (home, home / "run", home / "bridge"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path


def test_up_is_idempotent(sandbox):
    run, calls, runs, home, _ = sandbox
    run("up")
    secrets = (home / "db.env").read_text()

    run("up")

    creates = [c for c in calls() if c[1:2] == ["create"]]
    assert len(creates) == 2  # network + the Postgres volume, once
    assert len(runs("pg")) == 1  # Postgres kept running
    assert len(runs("web")) == 2 and len(runs("daemon")) == 2  # app containers recreated
    assert (home / "db.env").read_text() == secrets


def test_up_without_work_env_says_what_to_do(sandbox):
    run, _, _, home, _ = sandbox
    (home / "work.env").unlink()

    result = run("up", check=False)

    assert result.returncode != 0
    assert "work.env.example" in result.stderr


def test_unhealthy_web_fails_up_and_never_starts_the_daemon(sandbox):
    run, _, runs, _, state = sandbox
    (state / "health").write_text("502")

    result = run("up", check=False)

    assert result.returncode != 0
    assert runs("daemon") == []


def test_upgrade_keeps_previous(sandbox):
    run, calls, runs, _, _ = sandbox
    run("up")

    run("upgrade")

    assert ["image", "tag", f"{PREFIX}-app:current", f"{PREFIX}-app:previous"] in calls()
    assert ["image", "tag", f"{PREFIX}-app:candidate", f"{PREFIX}-app:current"] in calls()
    assert len(runs("migrate")) == 2 and len(runs("daemon")) == 2


def test_failed_upgrade_rolls_back_to_previous(sandbox):
    run, calls, runs, _, state = sandbox
    run("up")
    (state / "health").write_text("500")

    result = run("upgrade", "--image", "broken:1", check=False)

    assert result.returncode != 0
    assert "rolled back" in result.stderr
    tags = [c[2:] for c in calls() if c[:2] == ["image", "tag"]]
    assert tags[-1] == [f"{PREFIX}-app:previous", f"{PREFIX}-app:current"]
    assert len(runs("daemon")) == 2  # the rolled-back Zebra has its daemon again
    # The daemon was stopped before the candidate's migrate ran.
    order = [(c[0], c[-1]) for c in calls() if c[0] in ("stop", "run")]
    assert order.index(("stop", f"{PREFIX}-daemon")) < len(order) - 1


def test_backup_writes_dump_library_and_keys(sandbox, tmp_path):
    run, _, _, _, _ = sandbox
    run("up")
    out = tmp_path / "backup"

    run("backup", str(out))

    assert {p.name for p in out.iterdir()} == {
        "zebra.pgdump",
        "library.tar.gz",
        "commons-keys.tar.gz",
    }
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert stat.S_IMODE((out / "commons-keys.tar.gz").stat().st_mode) == 0o600


def test_restore_replaces_database_library_and_keys(sandbox, tmp_path):
    run, calls, runs, _, _ = sandbox
    run("up")
    out = tmp_path / "backup"
    run("backup", str(out))

    run("restore", str(out))

    restore = next(c for c in calls() if any("pg_restore -U postgres" in a for a in c))
    script = next(a for a in restore if "pg_restore -U postgres" in a)
    assert all(f in script for f in ("--no-owner", "--no-acl", '--role="$2"', '-L "$f.list"'))
    assert restore[-2:] == ["zebra", "zebra_owner"]
    drop = next(i for i, c in enumerate(calls()) if any("DROP DATABASE" in a for a in c))
    assert calls().index(restore) > drop
    assert not [c for c in calls() if c[0] == "run" and "-i" in c]  # untarred on the host
    assert len(runs("web")) == 2 and len(runs("daemon")) == 2  # up again after restoring


def test_restart_daemon_recreates_only_the_daemon(sandbox):
    """WZ5 pairing: after Join, only the daemon restarts so sync starts with the cert."""
    run, _, runs, _, _ = sandbox
    run("up")

    run("restart", "daemon")

    assert len(runs("daemon")) == 2
    assert len(runs("web")) == 1 and len(runs("migrate")) == 1
    (_, daemon) = runs("daemon")
    assert _values(daemon, "--entrypoint") == ["/app/docker/with-extra-ca.sh"]


def test_restart_daemon_needs_a_running_stack(sandbox):
    run, _, runs, _, _ = sandbox

    result = run("restart", "daemon", check=False)

    assert result.returncode != 0 and "zebra-work.sh up" in result.stderr
    assert runs("daemon") == []


def test_backup_and_restore_carry_the_library_and_device_key(sandbox, tmp_path):
    run, _, _, home, _ = sandbox
    run("up")
    (home / "data" / "commons-keys" / "device.key").write_text("secret")
    (home / "data" / "library" / "wf.yaml").write_text("name: x")
    out = tmp_path / "b"
    run("backup", str(out))
    (home / "data" / "commons-keys" / "device.key").unlink()
    (home / "data" / "library" / "stale.yaml").write_text("old")

    run("restore", str(out))

    assert (home / "data" / "commons-keys" / "device.key").read_text() == "secret"
    assert (home / "data" / "library" / "wf.yaml").read_text() == "name: x"
    assert not (home / "data" / "library" / "stale.yaml").exists()


def test_example_env_carries_the_work_profile():
    """The same block as specs/commons-sync-relay-runbook.md § 6 (WZ5)."""
    text = (REPO / "deploy" / "mac-container" / "work.env.example").read_text()

    for key in (
        "ZEBRA_COMMONS_ENABLED=1",
        "ZEBRA_COMMONS_OWNER_USERNAME=",
        "ZEBRA_SYNC_RELAY=",
        "ZEBRA_SYNC_RECEIPT_PUBKEY=",
        "ZEBRA_SYNC_DIRECTION=",
        "ZEBRA_SYNC_CONFIDENTIAL_PATTERNS=",
    ):
        assert key in text
    assert "ZEBRA_COMMONS_RELAYS stays UNSET" in text
    assert "\nZEBRA_COMMONS_RELAYS=" not in text


def test_restore_needs_a_complete_backup(sandbox, tmp_path):
    run, _, _, _, _ = sandbox
    (tmp_path / "partial").mkdir()

    result = run("restore", str(tmp_path / "partial"), check=False)

    assert result.returncode != 0 and "zebra.pgdump is missing" in result.stderr


def test_uninstall_keeps_volumes_unless_purged(sandbox):
    run, calls, _, home, state = sandbox
    run("up")

    run("uninstall")
    volumes = json.loads((state / "state.json").read_text())["volumes"]
    assert len(volumes) == 1 and (home / "db.env").exists()
    assert (home / "data" / "library").is_dir()

    run("uninstall", "--purge")
    left = json.loads((state / "state.json").read_text())
    assert left["volumes"] == [] and left["networks"] == [] and left["running"] == {}
    assert not any(i.startswith(f"{PREFIX}-") for i in left["images"])
    assert not (home / "db.env").exists() and not (home / "data" / "library").exists()
    assert (home / "work.env").exists()


def test_unknown_runtime_is_refused(sandbox):
    run, _, _, _, _ = sandbox

    result = run("status", runtime="docker", check=False)

    assert result.returncode == 2


def test_launchd_plist_runs_up():
    path = REPO / "deploy" / "mac-container" / "com.zebra.work.plist"
    plist = plistlib.loads(path.read_bytes())

    assert plist["Label"] == "com.zebra.work"
    assert plist["ProgramArguments"][-1] == "up"
    assert plist["RunAtLoad"] is True


def test_status_json_before_and_after_up(sandbox):
    run, _, _, home, _ = sandbox

    before = json.loads(run("status", "--json").stdout)
    assert before["containers"] == {
        "pg": "stopped",
        "egress": "stopped",
        "web": "stopped",
        "daemon": "stopped",
    }
    assert before["images"] == {"current": None, "previous": None}
    assert before["volume_pg"] is False

    run("up")
    after = json.loads(run("status", "--json").stdout)
    assert set(after) == {
        "runtime",
        "prefix",
        "port",
        "home",
        "containers",
        "images",
        "volume_pg",
        "health",
    }
    assert after["runtime"] == "container" and after["prefix"] == PREFIX
    assert after["port"] == int(PORT) and after["home"] == str(home)
    assert set(after["containers"].values()) == {"running"}
    assert after["images"]["current"] and after["images"]["previous"] is None
    assert after["volume_pg"] is True and after["health"] is True


def test_status_json_reports_unhealthy_with_exit_zero(sandbox):
    run, _, _, _, state = sandbox
    run("up")
    (state / "health").write_text("503")

    result = run("status", "--json")

    assert json.loads(result.stdout)["health"] is False
    assert run("status", check=False).returncode == 1  # plain status keeps its exit code


def test_script_prepends_standard_tool_paths_for_apps():
    probe = subprocess.run(
        [
            "bash",
            "-c",
            'eval "$(sed -n "/^for _d in/,/^export PATH/p" "$0")"; echo "$PATH"',
            str(SCRIPT),
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip().startswith("/opt/homebrew/bin:/usr/local/bin:/usr/bin:")


def test_script_passes_shell_syntax_check():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_first_upgrade_from_an_image_needs_no_dockerfile(sandbox):
    """The tray app installs by pulling an image: no :current and no source to build from."""
    run, calls, runs, _, _ = sandbox
    run("upgrade", "--image", "registry.example/zebra-app:1", ZEBRA_WORK_SRC="/nonexistent")

    assert ["image", "tag", "registry.example/zebra-app:1", f"{PREFIX}-app:current"] in calls()
    assert not [c for c in calls() if c[0] == "build" and f"{PREFIX}-app:current" in c]
    assert len(runs("web")) == 1 and len(runs("daemon")) == 1
