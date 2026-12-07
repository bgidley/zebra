"""Linux/podman rehearsal of the work Zebra sandbox, end to end (#336).

Gated: ``ZEBRA_WORK_REHEARSAL=1`` with rootless Podman and internet access (it builds the app
and egress images and reaches example.com through the egress proxy). Not run in CI: it takes
minutes and needs the image build cache. Everything it creates has a random ``zwt<hex>`` prefix
and a free port, and ``uninstall --purge`` removes it at the end (also on failure).

    ZEBRA_WORK_REHEARSAL=1 uv run pytest tests/work_sandbox/test_rehearsal.py -v -s
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import urllib.request
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).parents[2]
SCRIPT = REPO / "deploy" / "mac-container" / "zebra-work.sh"

pytestmark = pytest.mark.skipif(
    os.environ.get("ZEBRA_WORK_REHEARSAL") != "1" or shutil.which("podman") is None,
    reason="set ZEBRA_WORK_REHEARSAL=1 with podman available to run the sandbox rehearsal",
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _podman(*args: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["podman", *args], capture_output=True, text=True, check=check, **kw)


@pytest.fixture(scope="module")
def work(tmp_path_factory):
    prefix = f"zwt{uuid.uuid4().hex[:6]}"
    port = _free_port()
    home = tmp_path_factory.mktemp("zebra-work")
    (home / "work.env").write_text(
        (REPO / "deploy" / "mac-container" / "work.env.example")
        .read_text()
        .replace(
            "ZEBRA_EGRESS_ALLOW=bedrock-runtime.eu-west-1.amazonaws.com",
            "ZEBRA_EGRESS_ALLOW=example.com",
        )
    )
    env = {
        **os.environ,
        "ZEBRA_WORK_RUNTIME": "podman",
        "ZEBRA_WORK_PREFIX": prefix,
        "ZEBRA_WORK_PORT": str(port),
        "ZEBRA_WORK_HOME": str(home),
        "ZEBRA_WORK_SRC": str(REPO),
        "ZEBRA_WORK_HEALTH_TIMEOUT": "120",
    }

    def run(*args: str, check: bool = True, **extra: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=1800,
        )
        print(result.stdout[-3000:], result.stderr[-3000:])
        if check:
            assert result.returncode == 0, result.stderr[-3000:]
        return result

    def py(container: str, code: str) -> str:
        return _podman("exec", f"{prefix}-{container}", "python", "-c", code).stdout

    yield run, py, prefix, port, home
    run("uninstall", "--purge", check=False)
    _podman("image", "rm", f"{prefix}-broken:1", check=False)


def _health(port: int) -> int:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health/", timeout=10) as r:
        return r.status


def test_1_up_is_healthy_and_idempotent(work):
    run, _, prefix, port, _ = work

    run("up")
    run("up")

    assert _health(port) == 200
    ports = _podman("port", f"{prefix}-web").stdout
    assert f"127.0.0.1:{port}" in ports and "0.0.0.0" not in ports


def test_2_app_role_cannot_run_ddl(work):
    _, _, prefix, _, _ = work
    code = (
        "from django.db import connection\nc = connection.cursor()\n"
        "c.execute('select current_user'); print('user', c.fetchone()[0])\n"
        "try:\n    c.execute('CREATE TABLE zebra_ddl_probe (i int)'); print('ALLOWED')\n"
        "except Exception as e:\n    print('refused', e)\n"
    )
    out = _podman(
        "exec", f"{prefix}-web", "python", "zebra-agent-web/manage.py", "shell", "-c", code
    ).stdout

    assert "user zebra_app" in out
    assert "refused permission denied" in out and "ALLOWED" not in out


def test_3_no_route_out_except_egress(work):
    _, py, prefix, _, _ = work
    direct = py(
        "web",
        "import socket\ntry:\n socket.create_connection(('93.184.215.14', 443), timeout=5)"
        "\n print('reachable')\nexcept OSError as e:\n print('unreachable', e)\n",
    )
    tunnel = py(
        "web",
        "import socket\n"
        "for t in ('example.com:443', 'example.org:443'):\n"
        f" s = socket.create_connection(('{prefix}-egress', 3128), timeout=20)\n"
        " s.sendall(f'CONNECT {t} HTTP/1.1\\r\\nHost: {t}\\r\\n\\r\\n'.encode())\n"
        " print(t, s.recv(64).split()[1].decode())\n",
    )

    assert direct.startswith("unreachable")
    assert "example.com:443 200" in tunnel
    assert "example.org:443 403" in tunnel


def test_4_only_the_bridge_is_mounted_read_only(work):
    _, _, prefix, _, home = work
    for name in ("web", "daemon"):
        mounts = _podman(
            "inspect",
            f"{prefix}-{name}",
            "--format",
            "{{range .Mounts}}{{.Type}}|{{.Source}}|{{.Destination}}|{{.RW}}\n{{end}}",
        ).stdout.split()
        binds = [m for m in mounts if m.startswith("bind|")]
        assert sorted(binds) == sorted(
            [
                f"bind|{home}/bridge|/bridge|false",
                f"bind|{home}/data/library|/root/.zebra/workflows|true",
                f"bind|{home}/data/commons-keys|/root/.zebra-agent/commons-keys|true",
            ]
        ), mounts
        readonly = _podman(
            "inspect", f"{prefix}-{name}", "--format", "{{.HostConfig.ReadonlyRootfs}}"
        ).stdout.strip()
        assert readonly == "true"


def test_5_failed_upgrade_rolls_back(work, tmp_path):
    run, _, prefix, port, _ = work
    before = _podman("image", "inspect", f"{prefix}-app:current", "--format", "{{.Id}}").stdout
    (tmp_path / "Containerfile").write_text(
        f'FROM localhost/{prefix}-app:current\nENTRYPOINT ["sh", "-c", "exit 1"]\n'
    )
    _podman("build", "-q", "-t", f"{prefix}-broken:1", str(tmp_path))

    try:
        result = run(
            "upgrade", "--image", f"{prefix}-broken:1", check=False, ZEBRA_WORK_HEALTH_TIMEOUT="30"
        )
    finally:
        _podman("image", "rm", f"{prefix}-broken:1", check=False)

    assert result.returncode != 0 and "rolled back" in result.stderr
    after = _podman("image", "inspect", f"{prefix}-app:current", "--format", "{{.Id}}").stdout
    assert after == before
    assert _health(port) == 200


def test_6_backup_and_restore(work, tmp_path):
    run, _, prefix, port, _ = work
    count = ["exec", f"{prefix}-pg", "psql", "-U", "postgres", "-d", "zebra", "-tAc"]
    sql = "select count(*) from django_migrations"
    before = _podman(*count, sql).stdout.strip()

    run("backup", str(tmp_path / "b"))
    run("restore", str(tmp_path / "b"))

    assert _podman(*count, sql).stdout.strip() == before
    assert _health(port) == 200


def test_7_uninstall_purge_leaves_nothing(work):
    run, _, prefix, _, _ = work

    run("uninstall")
    assert f"{prefix}-pgdata" in _podman("volume", "ls", "--format", "{{.Name}}").stdout
    run("uninstall", "--purge")

    assert prefix not in _podman("ps", "-a", "--format", "{{.Names}}").stdout
    assert prefix not in _podman("volume", "ls", "--format", "{{.Name}}").stdout
    assert prefix not in _podman("network", "ls", "--format", "{{.Name}}").stdout
    assert prefix not in _podman("image", "ls", "--format", "{{.Repository}}").stdout
