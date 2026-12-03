"""A stand-in for the `container` / `podman` CLI, for testing zebra-work.sh (#336).

Every call is appended to ``$FAKE_RT_STATE/calls.jsonl``; networks, volumes, images and running
containers are kept in ``$FAKE_RT_STATE/state.json`` so existence checks behave. Tagging
``<prefix>-app:previous`` as ``:current`` (a rollback) writes 200 to the health file the fake
curl reads.
"""

import json
import os
import sys
from pathlib import Path

STATE_DIR = Path(os.environ["FAKE_RT_STATE"])
STATE = STATE_DIR / "state.json"


def load() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"networks": [], "volumes": [], "images": [], "running": {}}


def main(argv: list[str]) -> int:
    state = load()
    with (STATE_DIR / "calls.jsonl").open("a") as f:
        f.write(json.dumps(argv) + "\n")
    code = run(argv, state)
    STATE.write_text(json.dumps(state))
    return code


def flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]


def run(argv: list[str], state: dict) -> int:  # noqa: PLR0911, PLR0912 - a CLI dispatcher
    head = argv[:2]
    if head == ["system", "status"]:
        return 0
    if head == ["network", "inspect"]:
        return 0 if argv[2] in state["networks"] else 1
    if head == ["network", "create"]:
        state["networks"].append(argv[-1])
        return 0
    if head == ["network", "rm"]:
        state["networks"].remove(argv[2])
        return 0
    if head == ["volume", "inspect"]:
        return 0 if argv[2] in state["volumes"] else 1
    if head == ["volume", "create"]:
        state["volumes"].append(argv[2])
        return 0
    if head == ["volume", "rm"]:
        state["volumes"].remove(argv[2])
        return 0
    if head == ["image", "inspect"]:
        if argv[2] in state["images"]:
            print(json.dumps([{"Id": "sha256:" + argv[2]}]))
            return 0
        return 1
    if head in (["image", "pull"],):
        state["images"].append(argv[2])
        return 0
    if head == ["image", "tag"]:
        src, dst = argv[2], argv[3]
        if src not in state["images"]:
            return 1
        state["images"].append(dst)
        if src.endswith("-app:previous") and dst.endswith("-app:current"):
            (STATE_DIR / "health").write_text("200")
        return 0
    if head == ["image", "rm"]:
        state["images"] = [i for i in state["images"] if i != argv[2]]
        return 0
    if argv[0] == "build":
        state["images"].extend(flag_values(argv, "-t"))
        return 0
    if argv[0] == "inspect":
        name = argv[1]
        if name not in state["running"]:
            return 1
        nets = state["running"][name]
        networks = [
            {"network": n, "ipv4Address": f"192.168.{65 + i}.{10 + len(name)}/24"}
            for i, n in enumerate(nets)
        ]
        print(json.dumps([{"status": {"state": "running", "networks": networks}}], indent=2))
        return 0
    if argv[0] == "run":
        if "-d" in argv:
            state["running"][flag_values(argv, "--name")[0]] = flag_values(argv, "--network")
        elif "tar" in argv:
            sys.stdout.write("fake-tarball")
        return 0
    if argv[0] == "exec":
        if "-i" in argv:
            sys.stdin.read()
        if "pg_dump" in argv:
            sys.stdout.write("fake-dump")
        return 0
    if argv[0] in ("stop", "rm"):
        name = argv[-1]
        state["running"].pop(name, None)
        return 0
    if argv[0] == "logs":
        return 0
    print(f"fake runtime: unknown command {argv}", file=sys.stderr)
    return 99


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
