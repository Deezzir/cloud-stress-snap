"""Run-owned files and processes on Juju machines and units, through `juju exec`."""

import base64
import gzip
import json
import re
import shlex
from datetime import datetime
from functools import cache
from importlib.resources import files

import jubilant

from constants import EXEC_TIMEOUT_S, MAX_FETCH_BYTES, TREX_SNAP

Command = str | tuple[str, ...]


@cache
def _script(package: str, filename: str) -> str:
    return files(package).joinpath(filename).read_text()


def script_command(package: str, filename: str, *args: str) -> str:
    """Invoke a bundled script with arguments, without interpolating its source."""
    command = (
        ("python3", "-c", _script(package, filename))
        if filename.endswith(".py")
        else ("bash", "-c", _script(package, filename), filename)
    )
    return shlex.join((*command, *args))


def transport_command(filename: str, *args: str) -> str:
    """Build a command from the transport's remote scripts."""
    return script_command("campaign.transport", f"files/{filename}.sh", *args)


def sh(
    juju: jubilant.Juju, where: str, script: Command, wait: int = EXEC_TIMEOUT_S
) -> str:
    """Run a shell script as root on a machine or unit and return stdout."""
    command = (
        shlex.join(script)
        if isinstance(script, tuple)
        else shlex.join(("bash", "-c", script))
    )
    if "/" in where:
        return juju.exec(command, wait=wait, unit=where).stdout
    # `juju exec --machine` runs as the ubuntu user; units run as root.
    return juju.exec(f"sudo -n {command}", wait=wait, machine=where).stdout


def push(juju: jubilant.Juju, where: str, path: str, content: str) -> None:
    """Write a small file on the remote side, creating its directory."""
    data = base64.b64encode(gzip.compress(content.encode())).decode()
    sh(
        juju,
        where,
        transport_command("files", "push_file", path, data),
    )


def fetch(juju: jubilant.Juju, where: str, path: str) -> str | None:
    """Read a remote file, or None when it does not exist."""
    out = sh(
        juju,
        where,
        transport_command("files", "fetch_file", path, str(MAX_FETCH_BYTES)),
        wait=300,
    ).strip()
    return (
        gzip.decompress(base64.b64decode(out)).decode(errors="replace") if out else None
    )


def unit_command(
    unit: str,
    max_runtime_s: int,
    command: str,
    rc_path: str | None = None,
    *,
    core_dump: bool = False,
) -> str:
    """Build a transient systemd unit command bounded by max_runtime_s.

    snapd moves a snap app into its own cgroup scope, out of the unit's reach, so
    `timeout` bounds the command too and forwards the unit's stop signal to it.
    """
    return (
        shlex.join(
            (
                "systemd-run",
                "--unit",
                unit,
                "--collect",
                "--property",
                f"RuntimeMaxSec={max_runtime_s + 30}",
                "--property",
                "KillMode=control-group",
                *(("--property", "LimitCORE=infinity") if core_dump else ()),
            )
        )
        + " "
        + transport_command(
            "units", "run_unit", str(max_runtime_s), rc_path or "", command
        ).replace("$", "$$")
    )


def stop_unit(
    juju: jubilant.Juju,
    where: str,
    unit: str,
    run_dir: str | None,
    *,
    process_path: str | None = None,
) -> None:
    """Stop a run-owned transient unit and confirm it is gone or inactive.

    With run_dir, also stop any process that escaped the unit and still names
    that directory, such as a snap app in its own cgroup scope.
    """
    # The bracket keeps the pattern from matching its own command line.
    patterns = []
    if run_dir:
        patterns.append(f"[{run_dir[0]}]{re.escape(run_dir[1:])}/")
    if process_path:
        if not re.fullmatch(
            r"/var/snap/trex-generator/common/cloud-stress-[0-9a-f-]+/"
            r"(?:flood\.py|process-\d+/trex_cfg\.yaml)",
            process_path,
        ):
            raise ValueError(f"refusing to reap processes for {process_path}")
        patterns.append(f"[/]{re.escape(process_path[1:])}( |$)")
    sh(juju, where, transport_command("units", "stop_unit", unit, *patterns))


def remove_dir(juju: jubilant.Juju, where: str, path: str, run_id: str) -> None:
    """Remove only an exact run-owned directory."""
    if path not in (
        f"/var/lib/cloud-stress/{run_id}",
        f"/var/snap/{TREX_SNAP}/common/cloud-stress-{run_id}",
    ) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", run_id):
        raise ValueError(f"refusing to remove {path}")
    sh(
        juju,
        where,
        transport_command("files", "remove_dir", path, run_id),
    )


def remove_rpc_guard(juju: jubilant.Juju, where: str, table: str) -> None:
    """Delete the exact run-owned RPC table, or accept its confirmed absence."""
    if not re.fullmatch(r"cloud_stress_[0-9a-f]{32}_rpc", table):
        raise ValueError(f"refusing to remove nftables table {table}")
    tables = sh(juju, where, ("nft", "list", "tables")).splitlines()
    if f"table inet {table}" in tables:
        sh(juju, where, ("nft", "delete", "table", "inet", table))


def trex_install_date(response: str) -> datetime | None:
    """Distinguish a confirmed absence from an unknown installation identity."""
    name = TREX_SNAP
    result = json.loads(response)
    if (
        result.get("status-code") == 404
        and result.get("type") == "error"
        and result["result"].get("kind") == "snap-not-found"
        and result["result"].get("value") == name
    ):
        return None
    if result.get("status-code") != 200 or result.get("type") != "sync":
        raise RuntimeError(f"cannot inspect {name}: snapd lookup failed")
    snap = result["result"]
    installed_at = snap.get("install-date")
    if snap.get("name") != name or not installed_at:
        raise RuntimeError(f"preserved {name}: cannot verify install ownership")
    return datetime.fromisoformat(installed_at)


def remove_owned_snap(
    juju: jubilant.Juju,
    where: str,
    name: str,
    intent: datetime | None,
    created: datetime | None,
    identity: str | None,
) -> None:
    """Purge only the installation observed in the producer's install window."""
    if name != TREX_SNAP:
        raise ValueError(f"unexpected snap: {name}")
    installed = trex_install_date(
        sh(juju, where, ("snap", "debug", "api", f"/v2/snaps/{name}"))
    )
    if installed is None:
        return
    if not intent or not created:
        raise RuntimeError(f"preserved {name}: cannot verify install ownership")
    if identity is not None and identity != installed.isoformat():
        raise RuntimeError(f"preserved {name}: installation identity changed")
    if not intent <= installed <= created:
        raise RuntimeError(f"preserved {name}: install date outside run install window")
    sh(juju, where, ("snap", "remove", "--purge", name), wait=300)
