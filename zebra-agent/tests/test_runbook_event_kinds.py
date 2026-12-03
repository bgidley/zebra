"""The work-Mac runbook names the real relay event kinds (#339)."""

from pathlib import Path

from zebra_agent.commons.kinds import (
    DEVICE_CERT_KIND,
    DEVICE_REVOKE_KIND,
    RECEIPT_KIND,
    SKILL_KIND,
)

RUNBOOK = Path(__file__).parents[2] / "specs" / "commons-sync-relay-runbook.md"


def test_runbook_relay_check_names_the_real_kinds():
    text = RUNBOOK.read_text()
    for name, kind in [
        ("SKILL", SKILL_KIND),
        ("DEVICE_CERT", DEVICE_CERT_KIND),
        ("DEVICE_REVOKE", DEVICE_REVOKE_KIND),
        ("RECEIPT", RECEIPT_KIND),
    ]:
        assert f"`{name}` ({kind})" in text or f"`{name}`\n      ({kind})" in text, name
