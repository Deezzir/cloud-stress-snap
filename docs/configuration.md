# Configuration

Each run uses one YAML file. [`config.yaml`](../config.yaml) shows the default
workload settings. `run start` rejects unknown keys and invalid values.
For launch instructions, see [Run a campaign](campaigns.md).

## Top level

| Key | Required | Meaning |
| --- | --- | --- |
| `duration` | yes | Total measured time: `90s`, `30m`, `2h`, `1h30m`. At most 24h. |
| `placement` | yes | Where the VMs run. |
| `workloads` | yes | Enabled workloads; at least one of `trex` and `fio`. |

Include a workload to enable it (`fio: {}` uses the defaults); omit its section
to disable it. If both are enabled, they run concurrently. A `profiles` list
replaces all defaults for that workload and must contain at least one profile.

## `placement`

| Key | Default | Meaning |
| --- | --- | --- |
| `vms` | - | Total VM count, placed automatically. |
| `hosts` | - | Exact VM count per Nova hypervisor, by short or full name. |
| `architectures` | `[amd64]` | Hypervisor architectures to use. `[]` removes the filter. |
| `exclude_hosts` | `[]` | Hypervisors to exclude, by exact short or full Nova name. |

Use exactly one of `vms` and `hosts`. Counts are positive integers.

VMs need a host of known architecture and a matching Ubuntu image. TRex senders
require amd64. Host exclusions apply to VM placement, focus hosts, and explicit
host senders. For example:

```yaml
placement:
  vms: 20
  architectures: [amd64]
  exclude_hosts: [node-a, node-b.example.com]
```

`vms` spreads the fleet across eligible hosts within their reported capacity.
In `fan-in` and `fan-out`, the focus host gets its specified share first,
rounded up and leaving at least one VM elsewhere. `hosts` sets exact counts
instead. VM-to-VM traffic requires at least two VMs on different hypervisors.
The run fails if Nova places a VM on a different host than planned.

## `workloads.trex`

| Key | Default | Meaning |
| --- | --- | --- |
| `mode` | `fan-in` | Traffic layout; see the table below. |
| `focus_host` | chosen | Hypervisor the traffic fans in to or out of; rejected with `many-to-many`, `split-vms` or `host-to-vm`. |
| `focus_percent` | `50` | Integer percentage, 1-99, of `placement.vms` on the focus host: receivers in `fan-in`, senders in `fan-out`. Ignored with `placement.hosts`, `many-to-many` or `split-vms`; rejected with `host-to-vm`. |
| `processes` | `1` | TRex processes per sender, 1–64. |
| `no_watchdog` | `false` | Sets the `trex-generator` snap option `no-watchdog`, which adds `--no-watchdog` to TRex, when the run installs the snap. |
| `host_senders` | `{}` | Required for `host-to-vm`: discovered host names mapped to source settings. |
| `udp_payload_bytes` | `18` | UDP payload size, 2-1400 bytes. |
| `udp_dst_port` | `33434` | UDP destination port. |
| `udp_src_ports` | `[1024, 65535]` | Range of UDP source ports. |
| `profiles` | one profile at 100,000 packets/s per sender | List of `{pps_per_sender: <rate>}`. Each rate is a positive integer. |

| Mode | Senders | Receivers |
| --- | --- | --- |
| `fan-in` | VMs on other hypervisors | VMs on the focus host |
| `fan-out` | VMs on the focus host | VMs on other hypervisors |
| `many-to-many` | Every VM | Every other VM, including VMs on the same host |
| `host-to-vm` | Explicit physical hosts | Every placed VM on other hypervisors |
| `split-vms` | Half the fleet, alternated across placement | The other half, on other hypervisors |

`pps_per_sender` is the total for one sender, shared equally among its assigned
receivers and processes. Adding a process does not increase the target rate.
The source port range must contain at least one port per process.

VM sender modes need an amd64 fleet on the provider network. The guest flavor
needs at least 3 vCPUs and 4 GiB RAM per process, plus 20 GB disk per VM. The same flavor
applies to receivers. Packets including IP and UDP headers must fit the provider
network and guest interface MTUs.

### Direct host sources

In `host-to-vm` mode, list the amd64 senders under `host_senders` by short or
full hypervisor name. Omit `focus_host` and `focus_percent`. Sources need
nftables and a provider VLAN with a known MTU. Receiver VMs need at least
2 vCPUs, 4 GiB RAM, and 20 GB disk.

| Key | Meaning |
| --- | --- |
| `backend` | `af_packet` or `dpdk`. |
| `interface` | AF_PACKET: defaults to the healthy discovered provider link; an override must match it. DPDK: required full PCI BDF of a dedicated operator-prepared NIC/VF. |
| `cpus` | Optional CPU IDs, three per process in master, receive, traffic order. AF_PACKET accepts available IDs from 0 to 119. Selecting CPUs does not reserve them. |

DPDK requires one process, a dedicated VFIO device, at least 512 MiB of
unreserved hugepages, and the `vfio` and `hugepages-control` snap connections.
See the TRex snap's
[native device requirements](https://github.com/Deezzir/trex-snap/blob/main/docs/native.md).

```yaml
duration: 2m
placement:
  hosts:
    node-b: 2
workloads:
  trex:
    mode: host-to-vm
    host_senders:
      node-a:
        backend: af_packet
```

### Split VM traffic from storage

`split-vms` requires `workloads.fio` and an even `placement` total of at least
two VMs. VMs alternate sender and receiver globally across the placed fleet,
so each hypervisor normally carries both roles. Every sender connects to every
receiver on another hypervisor, with its rate shared among them. Senders carry
no fio volume; fio runs only on receivers.

## `workloads.fio`

| Key | Default | Meaning |
| --- | --- | --- |
| `volume_size_gib` | `100` | Size of each VM's data volume. |
| `numjobs` | `1` | fio jobs per VM, 1-64. |
| `profiles` | four profiles | List of fio profiles. |

A profile has:

| Key | Meaning |
| --- | --- |
| `name` | Unique name: letters, digits, `.`, `_` and `-`. |
| `rw` | `randread`, `randwrite`, `randrw`, `read`, `write` or `rw`. |
| `bs` | Block size in bytes, or with `k` or `M`, such as `4k` or `1M`. It must fit in each job's region and be a multiple of the volume's sector size. |
| `iodepth` | Queue depth per job. |
| `rwmixread` | Read percentage, only with `randrw` or `rw`. |

The default profiles are 4k random read and random write at queue depth 4, and
1M random read and random write at queue depth 64.

## Timing

Each workload divides `duration` equally among its own profiles, in order.
When the duration does not divide evenly, earlier profiles get one second
more. Each profile needs at least 10 seconds. Preparation, volume prefill, the
10-second warm-up, and cleanup are outside `duration`.

## Resource overrides

Networks, images, flavor and volume type are discovered. Override them on the
command line:

| Option | Selects |
| --- | --- |
| `--provider-network` | VLAN provider network for TRex traffic. |
| `--ip-version` | `4` or `6` on the provider network. |
| `--network` | IPv4 overlay network for guest access, by name or ID. Defaults to `ubuntu-net`. Also available on `check`. |
| `--image` | Guest image, used for every VM. |
| `--flavor` | Guest flavor by name or ID. Automatic selection uses public flavors. You can select a private flavor available to your project. Size and placement requirements still apply. |
| `--volume-type` | Ceph-backed Cinder volume type. |

## Examples

fio only, exactly 10 VMs on one hypervisor:

```yaml
duration: 20m
placement:
  hosts:
    node-a: 10
workloads:
  fio: {}
```

TRex with 4 senders on `node-a` fanning out to 36 receivers elsewhere, at two rates:

```yaml
duration: 10m
placement:
  vms: 40
workloads:
  trex:
    mode: fan-out
    focus_host: node-a
    focus_percent: 10
    profiles:
      - pps_per_sender: 50000
      - pps_per_sender: 100000
```
