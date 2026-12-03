"""The free-tier VPS ops scripts are part of the deployment product, so their
contract is checked here: shell syntax, shared helper usage, safe defaults and
systemd units that point at real scripts."""
from __future__ import annotations

import subprocess
import shutil
from pathlib import Path

VPS = Path("deploy/vps")
SCRIPTS = [path for path in sorted(VPS.glob("*.sh"))]
HELPER = VPS / "lib.sh"
UNITS = sorted((VPS / "systemd").glob("*.timer"))


def test_the_four_ops_scripts_and_helper_exist():
    names = {path.name for path in SCRIPTS}
    assert {"lib.sh", "backup.sh", "restore.sh", "smoke.sh", "upgrade.sh"} <= names


def test_every_ops_script_runs_unattended_safely():
    for script in SCRIPTS:
        if script.name == "lib.sh":
            continue
        text = script.read_text(encoding="utf-8")
        assert "set -euo pipefail" in text, f"{script.name} must fail loudly and safely"
        assert "lib.sh" in text, f"{script.name} must share the helper"


def _bash_path(path: Path) -> str:
    """Forward slashes, relative to the repo root (WSL bash rejects drive paths;
    native Linux CI needs no translation)."""
    return path.as_posix()


def test_ops_scripts_pass_bash_syntax_check():
    if shutil.which("bash") is None:  # pragma: no cover - POSIX-only check
        import pytest

        pytest.skip("bash is not available on this host")
    for script in SCRIPTS:
        result = subprocess.run(
            ["bash", "-n", _bash_path(script)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, f"{script.name}: {result.stderr.strip()}"


def test_every_ops_script_documents_itself():
    import sys

    if shutil.which("bash") is None:  # pragma: no cover - POSIX-only check
        import pytest

        pytest.skip("bash is not available on this host")
    for script in SCRIPTS:
        if script.name == "lib.sh":
            continue
        result = subprocess.run(
            ["bash", _bash_path(script), "--help"],
            capture_output=True,
            text=True,
            check=False,
            cwd=".",
        )
        assert result.returncode == 0, f"{script.name} --help failed: {result.stderr}"
        assert "Usage:" in result.stdout, f"{script.name} --help must print usage"


def test_backup_writes_private_output_with_retention_and_checksum_in_a_private_dir():
    text = (VPS / "backup.sh").read_text(encoding="utf-8")
    assert "chmod 700" in text, "backup dir must not be world-readable"
    assert "chmod 600" in text, "dump contains tenant data and must be private"
    assert '"$dump.sha256"' in text, "backups need integrity checksums"
    assert "prune_backups" in text, "retention must be bounded"


def test_restore_is_explicit_and_recoverable():
    text = (VPS / "restore.sh").read_text(encoding="utf-8")
    assert 'die "refusing to replace the database without --yes"' in text
    assert "safety" in text, "a pre-restore dump must be taken"
    assert "--single-transaction" in text, "restore must be atomic"
    assert 'dump_postgres "$safety"' in text


def test_upgrade_rolls_back_and_refuses_dirty_trees():
    text = (VPS / "upgrade.sh").read_text(encoding="utf-8")
    assert "last-good-sha" in text, "upgrade must record the known-good commit"
    assert "git -C \"$REPO_ROOT\" pull --ff-only" in text.strip().replace(
        "\\\n  ", " "
    ) or "pull --ff-only" in text
    assert "rolled back to $previous_sha" in text
    assert "status --porcelain" in text, "dirty tree needs an explicit opt-in"


def test_systemd_units_target_the_vps_scripts():
    import pytest

    if not UNITS:  # pragma: no cover - guards accidental removal
        pytest.fail("the VPS deployment is expected to ship systemd timers")
    service_names = {
        unit.stem + ".service" for unit in UNITS
    }
    expected = {"blackbox-backup.service", "blackbox-smoke.service"}
    assert expected <= service_names
    for unit in UNITS:
        text = unit.read_text(encoding="utf-8")
        assert "WantedBy=timers.target" in text
        service = VPS / "systemd" / f"{unit.stem}.service"
        assert service.is_file(), f"{service} must ship with the timer"
        service_text = service.read_text(encoding="utf-8")
        exec_start = [line for line in service_text.splitlines() if line.startswith("ExecStart=")]
        assert exec_start, f"{service.name} needs an ExecStart"
        target = exec_start[0].split("=", 1)[1].split(" ")[0]
        # The unit documents the deployed absolute path (/opt/blackbox); verify the
        # referenced script name exists in the repo rather than on this host.
        assert (VPS / Path(target).name).is_file(), (
            f"{service.name} points at missing {target}"
        )


def test_helper_never_exports_shell_evaluating_values():
    text = HELPER.read_text(encoding="utf-8")
    code_lines = [line for line in text.splitlines() if not line.strip().startswith("#")]
    assert not any("eval " in line for line in code_lines), (
        "the env loader must not evaluate shell code"
    )
    assert "^[A-Za-z_][A-Za-z0-9_]*$" in text, "only plain keys may be exported"
