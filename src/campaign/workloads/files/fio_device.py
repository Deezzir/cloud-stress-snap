"""Identify a guest disk by Cinder ID and report its geometry and use."""

import json
import stat
import subprocess
import sys
from pathlib import Path


def _output(*args: str) -> str:
    return subprocess.check_output(args, text=True)


def _probe(volume_id: str) -> dict[str, object]:
    link = Path(f"/dev/disk/by-id/virtio-{volume_id[:20]}")
    if link.exists():
        device = link.resolve(strict=True)
    else:
        # Other disk buses need a unique match on the full Cinder serial.
        devices = json.loads(_output("lsblk", "-dJpo", "NAME,TYPE,SERIAL"))
        matches = [
            Path(disk["name"])
            for disk in devices["blockdevices"]
            if disk["type"] == "disk" and disk["serial"] == volume_id
        ]
        if len(matches) > 1:
            return {"status": "ambiguous"}
        if not matches:
            return {"status": "missing"}
        device = matches[0]

    try:
        is_block = stat.S_ISBLK(device.stat().st_mode)
    except FileNotFoundError:
        is_block = False
    if not is_block:
        return {"status": "missing"}

    name = str(device)
    size_bytes = int(_output("blockdev", "--getsize64", name))
    sector_bytes = int(_output("blockdev", "--getss", name))
    device_count = len(_output("lsblk", "-nr", "-o", "NAME", name).splitlines())
    # The root filesystem's device and its backing devices.
    root_number = _output("findmnt", "-nro", "MAJ:MIN", "/").strip()
    root_devices = _output("lsblk", "-nrso", "PATH", f"/dev/block/{root_number}")
    mountpoints = _output("lsblk", "-nro", "MOUNTPOINTS", name)
    holders = Path("/sys/class/block", device.name, "holders")
    swaps = Path("/proc/swaps").read_text().splitlines()
    return {
        "status": "found",
        "device": name,
        "size_bytes": size_bytes,
        "sector_bytes": sector_bytes,
        "device_count": device_count,
        "root_devices": root_devices.split(),
        "mountpoints": [line for line in mountpoints.splitlines() if line.strip()],
        "holders": [holder.name for holder in holders.iterdir()],
        "active_swap": any(line.split(maxsplit=1)[:1] == [name] for line in swaps),
    }


if __name__ == "__main__":
    print(json.dumps(_probe(sys.argv[1])))
