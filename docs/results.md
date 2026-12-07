# Results

`cloud-stress run status` shows the latest run. `--html` exports a standalone
report with interactive charts. `--json` returns the report when available,
or the current run state while the report is pending.

## Measurements

| Measurement | How to read it |
| --- | --- |
| Network | The target is packets per second **per sender**. TX is what the senders transmitted; RX is what reached the receiving VMs' network stacks. Neither proves application delivery. |
| UDP payload (Gbit/s) | Aggregate test traffic, excluding headers. Use these TX and RX rates to compare sent and received traffic. Raw TX bytes include Ethernet headers; raw RX bytes count IP traffic. |
| fio bandwidth and IOPS | Bandwidth is data transferred per second; IOPS is completed operations per second. The storage summary gives the minimum, median and maximum **per job**. The phase table gives **fleet totals**. |
| fio latency (ms) | p99 is the time within which 99% of operations completed; p99.9 covers 99.9%. Fleet percentiles combine operations across all jobs, so they can differ from the median job's p99. |

## Storage during network traffic

In a combined run, each TRex phase has a measurement window. It excludes the
first and last 30 seconds, or one eighth at each end if the phase is shorter
than four minutes. Storage figures are available when the window falls within
one fio profile.

A **pulse** is a higher traffic target between two phases with the same lower
target. All three phases must have the same length and use the same fio profile.
The report compares the pulse with the mean of the two neighboring measurements.
For example, if fleet writes reach 100 GiB/s before the pulse, 90 during it,
and 100 after it, the change is **−10%**. If the pulse falls between its two
neighbors, the throughput result is inconclusive.

**Bandwidth coverage** is the time for which every job reported bandwidth. A
pulse comparison uses matching times within all three windows. Missing time is
excluded, so a figure based on 150 of 180 seconds does not describe the whole
window. IOPS uses its own coverage. Fleet latency requires observations from
every job.

A network rate needs a counter reading at each end of the window, or two
readings no more than three seconds apart that bracket that end, for every
participant on that side. A counter reset makes the rate unavailable. The
report omits a pulse comparison if it cannot verify sender timing and traffic,
or if measured TX did not exceed both neighboring phases.

## Saved output

Each run has a directory under `/var/snap/cloud-stress/common/runs/`, named
after its run ID.

| Output | Contents |
| --- | --- |
| `report.json` | Configuration, placement, timeline, measurements, and reported gaps |
| `graphs/` and `metrics/` | Charts and time series for the workloads, hosts, and Ceph |
| `raw/` and `events.jsonl` | Original measurements and the run event history |

Run outcome codes are `0` for completed, `20` for failed, interrupted, or
incomplete cleanup, and `30` for cancelled. Check cleanup status separately:
a completed run can intentionally retain resources.
