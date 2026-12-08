"""Run-owned OpenStack resources, created after a journaled intent."""

import base64
import ipaddress
import re
import time
from _thread import LockType
from collections import deque
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import closing
from threading import Lock
from typing import Any

import yaml
from keystoneauth1.exceptions import Unauthorized
from openstack import exceptions
from openstack.connection import Connection
from openstack.network.v2.subnet import Subnet

from campaign.model import state as run_state
from campaign.model.profiles import fio_participant
from campaign.model.state import ResourceEntry, RunState
from campaign.model.target import HostTarget, Target
from constants import BUILD_TIMEOUT_S, CLOUD_RESOURCE_WORKERS
from probe.models import VmPlan


class PreparationError(Exception):
    """A required capability is missing; no load was applied."""


def name(state: RunState, kind: str, vm: str | None = None) -> str:
    """Deterministic, run-owned resource name."""
    return (
        f"cloud-stress-{state.id}-{vm}-{kind}"
        if vm
        else f"cloud-stress-{state.id}-{kind}"
    )


def _create(
    state: RunState, kind: str, create: Callable[[str], Any], vm: str | None = None
) -> Any:
    resource_name = name(state, kind, vm)
    run_state.record(state.id, kind, resource_name, "intent", where="openstack")
    try:
        resource = create(resource_name)
    except exceptions.HttpException as error:
        # A 4xx answer means nothing was created; anything else is ambiguous and
        # stays outstanding so cleanup can look it up by its run-owned name.
        status = error.status_code or 0
        action: run_state.Action = "rejected" if 400 <= status < 500 else "failed"
        run_state.record(
            state.id,
            kind,
            resource_name,
            action,
            where="openstack",
            detail=" ".join(str(error).split())[:300],
        )
        raise
    run_state.record(
        state.id, kind, resource_name, "created", id=resource.id, where="openstack"
    )
    return resource


def metadata_address(conn: Connection, network_id: str) -> str:
    """IPv4 address of the network's OVN metadata port, the guests' SSH source."""
    for port in conn.network.ports(
        network_id=network_id, device_owner="network:distributed"
    ):
        for item in port.fixed_ips:
            if ":" not in item["ip_address"]:
                return str(item["ip_address"])
    raise PreparationError(
        "the management network has no OVN metadata port with an IPv4 address"
    )


def check_quota(
    conn: Connection,
    count: int,
    vcpus: int,
    ram_mb: int,
    volume_gb: int,
    volume_count: int | None = None,
) -> list[str]:
    """Report quota that would block the run's servers or volumes.

    volume_count defaults to count; it differs when not every VM has a volume.
    """
    volumes = count if volume_count is None else volume_count
    problems = []
    compute = conn.compute.get_limits().absolute
    if compute.instances_used + count > compute.instances >= 0:
        problems.append(
            f"Instance quota: {count:,} needed, "
            f"{compute.instances - compute.instances_used:,} available"
        )
    if compute.total_cores_used + count * vcpus > compute.total_cores >= 0:
        problems.append(
            f"vCPU quota: {count * vcpus:,} needed, "
            f"{compute.total_cores - compute.total_cores_used:,} available"
        )
    if compute.total_ram_used + count * ram_mb > compute.total_ram >= 0:
        problems.append(
            f"RAM quota: {count * ram_mb:,} MiB needed, "
            f"{compute.total_ram - compute.total_ram_used:,} MiB available"
        )
    if volume_gb:
        volume = conn.block_storage.get_limits().absolute
        used, limit = volume.total_gigabytes_used, volume.max_total_volume_gigabytes
        if used + volumes * volume_gb > limit >= 0:
            problems.append(
                f"Volume quota: {volumes * volume_gb:,} GiB needed, "
                f"{limit - used:,} GiB available"
            )
        used, limit = volume.total_volumes_used, volume.max_total_volumes
        if used + volumes > limit >= 0:
            problems.append(
                f"Volume count quota: {volumes:,} needed, {limit - used:,} available"
            )
    return problems


def _port_identity(port: Any, version: int | None) -> tuple[str, str]:
    """Require the reserved MAC and an address of the planned IP family."""
    mac = str(port.mac_address or "").lower()
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise PreparationError(f"port {port.id} has no valid MAC address")
    for item in port.fixed_ips:
        address = ipaddress.ip_address(item["ip_address"])
        if address.version == version:
            return mac, str(address)
    raise PreparationError(f"port {port.id} has no IPv{version} address")


def _data_subnet(
    conn: Connection, network_id: str | None, version: int | None
) -> Subnet:
    """The provider network's single subnet of the planned IP family."""
    if version not in (4, 6):
        raise PreparationError(f"the data network has no valid IP family: {version}")
    subnets = sorted(
        conn.network.subnets(network_id=network_id, ip_version=version),
        key=lambda subnet: str(subnet.id),
    )
    if not subnets:
        raise PreparationError(f"the data network has no IPv{version} subnet")
    if len(subnets) > 1:
        raise PreparationError(
            f"the data network has several IPv{version} subnets: "
            + ", ".join(str(subnet.id) for subnet in subnets)
        )
    return subnets[0]


def _check_data_capacity(conn: Connection, state: RunState, subnet: Subnet) -> None:
    """Fail before any create when the data subnet visibly lacks the run's ports.

    Neutron's counts are a snapshot, not a reservation. The API is admin-only by
    default, so an unavailable answer is recorded and the run proceeds.
    """
    plan = state.plan
    needed = len(plan.vms) + len(plan.host_senders)
    record = {"subnet": str(subnet.id), "needed": needed}
    # SLAAC and DHCPv6-stateless addresses derive from the MAC, not the pool.
    auto_address_modes = ("slaac", "dhcpv6-stateless")
    if (
        subnet.ipv6_address_mode in auto_address_modes
        or subnet.ipv6_ra_mode in auto_address_modes
    ):
        run_state.event(
            state.id, "data-capacity", **record, unchecked="IPv6 auto-addressing"
        )
        return
    try:
        availability = conn.network.get_network_ip_availability(plan.network_id or "")
    except (exceptions.ForbiddenException, exceptions.NotFoundException) as error:
        run_state.event(
            state.id,
            "data-capacity",
            **record,
            unchecked=f"IP availability unavailable: HTTP {error.status_code}",
        )
        return
    counts: dict[str, Any] = next(
        (
            item
            for item in availability.subnet_ip_availability or []
            if item.get("subnet_id") == subnet.id
        ),
        {},
    )
    total, used = counts.get("total_ips"), counts.get("used_ips")
    if not isinstance(total, int) or not isinstance(used, int):
        run_state.event(
            state.id, "data-capacity", **record, unchecked="subnet not reported"
        )
        return
    available = max(total - used, 0)
    run_state.event(state.id, "data-capacity", **record, available=available)
    if available < needed:
        raise PreparationError(
            f"Data IP capacity: {needed:,} TRex ports needed, {available:,} "
            f"addresses available in IPv{plan.ip_version} subnet {subnet.id} "
            f"of data network {plan.network or plan.network_id}"
        )


def _parallel_create[T, R](
    items: Iterable[T], create: Callable[[T], R], sleep: Callable[[float], None]
) -> Generator[R]:
    """Yield results in item order with a bounded number of creates in flight.

    On failure or cancellation stop submitting, but finish and yield work
    already in flight before raising the first error.
    """
    running: deque[Future[R]] = deque()
    failure: BaseException | None = None
    with ThreadPoolExecutor(max_workers=CLOUD_RESOURCE_WORKERS) as pool:
        for item in items:
            if len(running) == CLOUD_RESOURCE_WORKERS:
                failure = running[0].exception()
                if failure is not None:
                    break
                yield running.popleft().result()
            try:
                sleep(0)
            except Exception as cancelled:
                failure = cancelled
                break
            running.append(pool.submit(create, item))
        while running:
            future = running.popleft()
            error = future.exception()
            if error is None:
                yield future.result()
            elif failure is None:
                failure = error
    if failure is not None:
        raise failure


def provision(
    conn: Connection,
    state: RunState,
    public_keys: dict[str, str],
    host_key: tuple[str, str],
    sleep: Callable[[float], None],
) -> list[Target]:
    """Create the run's security group and VMs with their ports and volumes.

    A bounded number of VMs and attachments are submitted at once; servers and
    volumes build in parallel in the cloud and are awaited together.
    """
    plan, config = state.plan, state.config
    trex, fio = config.workloads.trex, config.workloads.fio
    source = metadata_address(conn, plan.mgmt_network_id or "")
    data_subnet_id = ""
    if trex:
        data_subnet = _data_subnet(conn, plan.network_id, plan.ip_version)
        _check_data_capacity(conn, state, data_subnet)
        data_subnet_id = data_subnet.id
    volume_type = None if plan.volume_type_implicit else plan.volume_type
    volume_args = {"volume_type": volume_type} if volume_type else {}
    # Workers share these proxies; the SDK creates them lazily on first access.
    network, compute = conn.network, conn.compute
    storage = conn.block_storage if fio else None
    group = _create(
        state,
        "security-group",
        lambda n: network.create_security_group(
            name=n, description="cloud-stress run-owned"
        ),
    )
    network.create_security_group_rule(
        security_group_id=group.id,
        direction="ingress",
        ethertype="IPv4",
        protocol="tcp",
        port_range_min=22,
        port_range_max=22,
        remote_ip_prefix=f"{source}/32",
    )
    if trex:
        network.create_security_group_rule(
            security_group_id=group.id,
            direction="ingress",
            ethertype=f"IPv{plan.ip_version or 6}",
            protocol="udp",
            port_range_min=trex.udp_dst_port,
            port_range_max=trex.udp_dst_port,
            remote_group_id=group.id,
        )

    def data_port(participant: str) -> Any:
        return _create(
            state,
            "port",
            lambda n: network.create_port(
                name=n,
                network_id=plan.network_id,
                fixed_ips=[{"subnet_id": data_subnet_id}],
                security_group_ids=[group.id],
                is_port_security_enabled=True,
            ),
            participant,
        )

    for sender in plan.host_senders:
        port = data_port(sender.name)
        mac, address = _port_identity(port, plan.ip_version)
        host = next(h for h in plan.hosts if h.name == sender.host)
        source_target = HostTarget(
            **sender.model_dump(),
            machine=host.machine,
            port_id=port.id,
            mac=mac,
            address=address,
        )
        state.host_senders.append(source_target)
        run_state.save(state)
        if port.device_id or port.binding_host_id:
            raise PreparationError(f"source port {port.id} is unexpectedly attached")
        assert trex
        # An unbound source port need not appear in Neutron's remote-group set.
        network.create_security_group_rule(
            security_group_id=group.id,
            direction="ingress",
            ethertype=f"IPv{plan.ip_version}",
            protocol="udp",
            port_range_min=trex.udp_dst_port,
            port_range_max=trex.udp_dst_port,
            remote_ip_prefix=f"{address}/{32 if plan.ip_version == 4 else 128}",
        )
    private, public = host_key
    guest_config = {
        "ssh_keys": {"ed25519_private": private, "ed25519_public": public},
        "package_update": True,
        "packages": (["fio"] if fio else []) + (["nftables"] if trex else []),
    }
    hypervisors = {host.name: host.hypervisor for host in plan.hosts}
    targets, servers, volumes = state.targets, {}, {}

    def create_vm(vm: VmPlan) -> tuple[Target, str | None]:
        user_data = "#cloud-config\n" + yaml.safe_dump(
            {**guest_config, "ssh_authorized_keys": [public_keys[vm.host]]}
        )
        mgmt_port = _create(
            state,
            "mgmt-port",
            lambda n: network.create_port(
                name=n, network_id=plan.mgmt_network_id, security_group_ids=[group.id]
            ),
            vm.name,
        )
        networks = [{"port": mgmt_port.id}]
        target = Target(
            name=vm.name,
            host=vm.host,
            role=vm.role,
            server_id="",
            mgmt_port_id=mgmt_port.id,
            mgmt_address=next(
                a["ip_address"]
                for a in mgmt_port.fixed_ips
                if ":" not in a["ip_address"]
            ),
            security_groups=[group.id],
        )
        if trex:
            port = data_port(vm.name)
            target.port_id = port.id
            target.mac, target.address = _port_identity(port, plan.ip_version)
            networks.append({"port": port.id})
        volume_id = None
        if fio and fio_participant(vm.role, trex):
            assert storage is not None
            volume_id = _create(
                state,
                "volume",
                lambda n: storage.create_volume(
                    name=n, size=fio.volume_size_gib, **volume_args
                ),
                vm.name,
            ).id
        target.server_id = _create(
            state,
            "server",
            lambda n: compute.create_server(
                name=n,
                image_id=vm.image_id,
                flavor_id=plan.flavor_id,
                networks=networks,
                config_drive=True,
                user_data=base64.b64encode(user_data.encode()).decode(),
                hypervisor_hostname=hypervisors[vm.host],
            ),
            vm.name,
        ).id
        return target, volume_id

    # Closing settles in-flight creates even if saving a result fails.
    with closing(_parallel_create(plan.vms, create_vm, sleep)) as created:
        for target, volume_id in created:
            targets.append(target)
            servers[target.name] = target.server_id
            if volume_id is not None:
                volumes[target.name] = volume_id
            run_state.save(state)

    built = _wait_all(
        servers,
        compute.get_server,
        "ACTIVE",
        "guest",
        sleep,
    )
    for target in targets:
        landed = built[target.name].hypervisor_hostname
        if landed != hypervisors[target.host]:
            raise PreparationError(
                f"{target.name} landed on {landed}, not {hypervisors[target.host]}"
            )
        target.hypervisor_hostname = landed
    if volumes:
        assert storage is not None
        ready = _wait_all(
            volumes,
            storage.get_volume,
            "available",
            "data volume",
            sleep,
        )
        for vm_name, volume in ready.items():
            if volume_type and volume.volume_type != volume_type:
                raise PreparationError(
                    f"the {vm_name} volume was created as {volume.volume_type}, "
                    f"not {volume_type}"
                )

        def attach(vm_name: str) -> None:
            _create(
                state,
                "attachment",
                lambda _: compute.create_volume_attachment(
                    servers[vm_name],
                    volume_id=volumes[vm_name],
                ),
                vm_name,
            )

        for _ in _parallel_create(ready, attach, sleep):
            pass
        attached = _wait_all(
            volumes,
            storage.get_volume,
            "in-use",
            "volume attachment",
            sleep,
        )
        by_name = {t.name: t for t in targets}
        for vm_name, volume in attached.items():
            target = by_name[vm_name]
            target.volume_id = volume.id
            target.volume_type = volume.volume_type
            target.volume_size_gb = volume.size
            target.volume_backend = volume.host
    for target in targets:
        if not target.port_id:
            continue
        observed = network.get_port(target.port_id)
        target.binding_host = observed.binding_host_id
        target.security_groups = list(observed.security_group_ids)
        bound = observed.binding_host_id or ""
        # Neutron may record the short name, which identifies only a unique host.
        if bound != hypervisors[target.host] and not (
            "." not in bound
            and bound == target.host == _short(hypervisors[target.host])
        ):
            raise PreparationError(
                f"the {target.name} port is bound to {observed.binding_host_id}"
            )
        if target.security_groups != [group.id]:
            raise PreparationError(
                f"the {target.name} port has security groups the run does not own"
            )
        if observed.is_port_security_enabled is False:
            raise PreparationError(f"the {target.name} port has port security disabled")
    return targets


def _wait_all(
    ids: dict[str, str],
    read: Callable[[str], Any],
    status: str,
    what: str,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """Poll every resource until all are done, within one shared timeout."""
    deadline = time.monotonic() + BUILD_TIMEOUT_S
    finished: dict[str, Any] = {}
    while time.monotonic() < deadline:
        for key, resource_id in ids.items():
            if key in finished:
                continue
            value = read(resource_id)
            if value.status == status:
                finished[key] = value
            elif value.status.lower() == "error":
                raise PreparationError(f"the {key} {what} went into ERROR")
        if len(finished) == len(ids):
            return finished
        sleep(5)
    waiting = sorted(set(ids) - set(finished))
    raise PreparationError(
        f"{len(waiting)} {what}s not ready after {BUILD_TIMEOUT_S}s: "
        + ", ".join(waiting)
    )


def _short(host: str | None) -> str:
    return (host or "").split(".")[0]


DELETE: dict[str, Callable[[Connection, str], None]] = {
    "keypair": lambda conn, id: conn.compute.delete_keypair(id, ignore_missing=True),
    "security-group": lambda conn, id: conn.network.delete_security_group(
        id, ignore_missing=True
    ),
    "port": lambda conn, id: conn.network.delete_port(id, ignore_missing=True),
    "mgmt-port": lambda conn, id: conn.network.delete_port(id, ignore_missing=True),
    "volume": lambda conn, id: conn.block_storage.delete_volume(
        id, ignore_missing=True
    ),
}

FIND: dict[str, Callable[[Connection, str], Any]] = {
    "keypair": lambda conn, n: conn.compute.find_keypair(n),
    "security-group": lambda conn, n: conn.network.find_security_group(n),
    "port": lambda conn, n: conn.network.find_port(n),
    "mgmt-port": lambda conn, n: conn.network.find_port(n),
    "volume": lambda conn, n: conn.block_storage.find_volume(n),
    "server": lambda conn, n: conn.compute.find_server(n),
}


def _cleanup_entry(
    conn: Connection, entry: ResourceEntry, compute_lock: LockType
) -> tuple[run_state.Action, str | None]:
    try:
        if entry.kind == "server":
            # OpenStack initializes the compute proxy lazily on recovery.
            with compute_lock:
                compute = conn.compute
            found = entry.id or getattr(compute.find_server(entry.name), "id", None)
            if found:
                compute.delete_server(found, ignore_missing=True)
                compute.wait_for_delete(compute.get_server(found), wait=BUILD_TIMEOUT_S)
        elif entry.kind == "attachment":
            prefix = entry.name.removesuffix("attachment")
            server = FIND["server"](conn, f"{prefix}server")
            volume = FIND["volume"](conn, f"{prefix}volume")
            if server and volume:
                conn.compute.delete_volume_attachment(
                    server.id, volume.id, ignore_missing=True
                )
            if volume:
                conn.block_storage.wait_for_status(
                    volume, "available", wait=BUILD_TIMEOUT_S
                )
        else:
            # An intent without an ID may still have created the resource;
            # the full run ID in its name makes the lookup run-owned.
            found = entry.id or getattr(FIND[entry.kind](conn, entry.name), "id", None)
            if found:
                if entry.kind == "volume":
                    volume = conn.block_storage.get_volume(found)
                    # Cinder deletes an unattached error volume without force.
                    if volume.attachments or not volume.status.startswith("error"):
                        volume = conn.block_storage.wait_for_status(
                            volume, "available", wait=BUILD_TIMEOUT_S
                        )
                DELETE[entry.kind](conn, found)
                if entry.kind == "volume":
                    conn.block_storage.wait_for_delete(volume, wait=BUILD_TIMEOUT_S)
    except exceptions.NotFoundException:
        pass
    except Exception as error:  # noqa: BLE001 - keep cleaning the rest
        detail = " ".join(str(error).split())[:300]
        login = isinstance(error, Unauthorized) or (
            isinstance(error, exceptions.HttpException) and error.status_code == 401
        )
        return ("requires-login" if login else "failed"), detail
    return "deleted", None


def cleanup(conn: Connection, state: RunState) -> None:
    """Delete outstanding run-owned cloud resources; failures stay in the journal."""
    entries = [
        e for e in reversed(run_state.outstanding(state.id)) if e.where == "openstack"
    ]
    servers = [entry for entry in entries if entry.kind == "server"]
    blocked_servers: set[str] = set()
    compute_lock = Lock()
    if servers:
        with ThreadPoolExecutor(max_workers=CLOUD_RESOURCE_WORKERS) as pool:
            pending = {
                pool.submit(_cleanup_entry, conn, entry, compute_lock): entry
                for entry in servers
            }
            for future in as_completed(pending):
                entry = pending[future]
                action, detail = future.result()
                run_state.transition(state.id, entry, action, detail)
                if action != "deleted":
                    blocked_servers.add(entry.name)

    # Nova detaches volumes on deletion; settle attachments before other resources.
    order = {"attachment": 0, "security-group": 2}
    ports_remaining = False
    for entry in sorted(entries, key=lambda e: order.get(e.kind, 1)):
        if entry.kind == "server":
            continue
        is_port = entry.kind in ("port", "mgmt-port")
        if entry.kind in ("attachment", "volume", "port", "mgmt-port"):
            prefix = entry.name.removesuffix(entry.kind)
            if f"{prefix}server" in blocked_servers:
                ports_remaining |= is_port
                continue
        if entry.kind == "security-group" and ports_remaining:
            continue
        action, detail = _cleanup_entry(conn, entry, compute_lock)
        run_state.transition(state.id, entry, action, detail)
        ports_remaining |= is_port and action != "deleted"
