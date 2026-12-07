# Run a campaign

Use TRex to generate network traffic, fio to exercise Ceph-backed volumes, or
both to measure storage performance under network load. Only one run can be
active on a cloud-stress installation.

## Check access

Use an OpenStack project where you can create the test resources and a Juju
account with admin access to the OpenStack model. Connect the installed snap
to your Juju client:

```sh
sudo snap connect cloud-stress:dot-local-share-juju
```

Check that the cloud is ready for your workloads:

```sh
cloud-stress check
```

This checks the cloud without starting a run or validating your YAML.
If no suitable default flavor is found, `check` reports
the minimum size for each affected workload. `run start` needs a suitable
flavor, selected automatically or with `--flavor`.

The default Juju model is `openstack`; use `--juju-model`
on both `check` and `run start` to select another. See
[Security and permissions](security-reference.md) for credential requirements.

## Configure the workload

Copy the example to a file you can edit:

```sh
cp /snap/cloud-stress/current/share/cloud-stress/config.yaml ~/stress.yaml
```

The example creates **four VMs and four 100 GiB data volumes**. fio writes
each volume in full before measurement. Review `placement.vms`,
`placement.exclude_hosts`, and `workloads.fio.volume_size_gib` before starting.
Remove `fio` or `trex` if you need only one workload.

Guests need access to an Ubuntu package mirror. The default management network
is `ubuntu-net`. If it is missing or unsuitable, pass `--network NAME_OR_ID`
to both `check` and `run start` to select an IPv4 overlay network.
TRex also needs a VLAN provider network and Snap Store access wherever its snap
must be installed. See [Configuration](configuration.md) for placement, traffic
profiles, and overrides such as `--flavor`.

## Start and follow the run

```sh
cloud-stress run start --config ~/stress.yaml
```

The command validates your configuration, starts the run, and prints its ID and
progress. **Ctrl+C stops following the run; the workloads continue.** To check
progress from another terminal, use `cloud-stress run status`.

## Export the report

Once the report is available, export the latest run to a standalone HTML file:

```sh
cloud-stress run status --html ~/report.html
```

For an earlier run, use `cloud-stress run list` to find its ID and pass that ID
to `run status`. Use `--json` for machine-readable output. See [Results](results.md)
for units, comparisons, and coverage.

## Stop a run or retry cleanup

```sh
cloud-stress run stop
```

This stops the active run or retries an unfinished cleanup. By default,
cloud-stress collects results before removing the cloud resources it created.
If collection fails, retry with `run stop`. Use `--abandon-evidence` only if
you accept losing the results that could not be collected.

If you started with `--retain`, the cloud resources remain after the workloads
stop. To remove them, replace `RUN_ID` with the ID from `run list`:

```sh
cloud-stress run stop --clean RUN_ID
```

To reclaim **local disk space** after cleanup, use `cloud-stress run delete RUN_ID`.
This deletes the saved results, not cloud resources. It requires the full run ID
and can be run only by the run owner or root.
