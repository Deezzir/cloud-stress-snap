# Security and permissions

cloud-stress uses the OpenStack and Juju credentials of the user running it.
Snap confinement limits access to local files; cloud permissions depend on
those accounts.

## Snap connections

Use `snap connections cloud-stress` to see which permissions the snap has.

| Connection | What it allows |
| --- | --- |
| `network` | Connections to deployment APIs. |
| `network-bind` | Local communication with the run service. |
| `shared-memory` | Shared memory private to this snap. |
| `home` | Non-hidden files in your home directory, such as CA certificates. |
| `dot-local-share-juju` | Juju client configuration and credentials in `~/.local/share/juju`. |

The Juju connection is manual. See [Run a campaign](campaigns.md#check-access).

## Credentials

- **OpenStack:** use `OS_*` environment variables or a `clouds.yaml` file in
  the current directory. To use another file under your home directory, set
  `OS_CLIENT_CONFIG_FILE`. Set `OS_CLOUD` to select among multiple clouds.
  TLS verification is required; passwords and application credentials require HTTPS.
- **Juju:** the account needs admin access to the OpenStack model for host
  and Ceph operations.
- **MAAS:** inventory is optional. To include it, the Juju user must own the
  model's cloud credential. An HTTP MAAS endpoint transmits the API key
  unencrypted.

## Resources and host access

`check` reads cloud and host inventory. `run start` creates servers, network
ports, and a security group in the selected project. fio adds a new data volume
per VM. By default the run removes its resources after collecting results.

Runs use privileged access to collect measurements on the participating
hypervisors and Ceph. Guest SSH access is restricted to the management network's
metadata address. Receivers allow test traffic on the configured UDP port from
the run's senders.

TRex sender VMs need the `trex-generator` snap with `network-control`,
`hardware-observe`, `process-control`, and `system-observe`. In `host-to-vm`
mode the run also uses TRex on the specified hypervisors. It preserves existing
installations and removes those it installed during cleanup. The unauthenticated
TRex control ports on these hosts are restricted to local access during use.

## Sharing output

Text, JSON, HTML reports, and raw output can identify projects, hosts, network
addresses, and resources. Review them before sharing. Do not include credentials
or client configuration in bug reports. [Report vulnerabilities privately](../SECURITY.md).
