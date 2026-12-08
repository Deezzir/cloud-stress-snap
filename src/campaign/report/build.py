"""Run result: report.json, metric series and graphs, built from the run bundle.

Everything is computed from the bundle, so a partial bundle still produces a
result with its gaps listed rather than an error. Missing samples stay missing
and are never counted as zero. Workload summaries are per participant or fio
job; fleet totals per TRex phase add participants or jobs only over the same
instants.
"""

import json
import operator
from bisect import bisect_left
from pathlib import Path
from statistics import median
from typing import NamedTuple, cast

from campaign.model.profiles import Window, fio_participant
from campaign.model.state import RunState, events, now, outstanding, run_dir
from campaign.model.target import HostTarget, Target
from campaign.report import plots
from campaign.workloads import collect, fio
from constants import (
    FIO_DIRECTIONS,
    FIO_LOG_MS,
    MAX_CLOCK_OFFSET_S,
    MAX_REPORT_FILE_BYTES,
    SAMPLE_INTERVAL_S,
)

Row = dict[str, object]
Samples = list[tuple[float, float]]
DIRECTIONS = tuple(FIO_DIRECTIONS.values())
# Seconds left out at each end of a TRex phase; shorter phases lose an eighth.
PHASE_TRIM_S = 30.0
# Widest counter sample spacing to interpolate a fleet total's endpoint across.
COUNTER_BRACKET_S = 3.0


def _interior(window: Window) -> tuple[float, float]:
    """Phase seconds compared between workloads, without its transitions."""
    trim = min(PHASE_TRIM_S, window.length_s / 8)
    return window.start_s + trim, window.start_s + window.length_s - trim


def _num(value: object) -> float | None:
    """Return a value as float when it is numeric, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _text(bundle: Path, rel: str, gaps: list[str]) -> str | None:
    """Read a bundle file unless it is missing or too large to load."""
    path = bundle / rel
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_REPORT_FILE_BYTES:
        gaps.append(f"{rel}: larger than 64 MiB, not read")
        return None
    return path.read_text(errors="replace")


def _jsonl(bundle: Path, rel: str, gaps: list[str]) -> list[Row]:
    """Read JSON-object lines, recording malformed ones as a gap."""
    rows: list[Row] = []
    bad = 0
    for line in (_text(bundle, rel, gaps) or "").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            item = None
        if isinstance(item, dict):
            rows.append(item)
        else:
            bad += 1
    if bad:
        gaps.append(f"{bad} malformed lines in {rel}")
    return rows


def _samples(rows: list[Row], key: str) -> Samples:
    """(time, value) of one numeric key, in time order."""
    return sorted(
        (t, v)
        for r in rows
        if (t := _num(r.get("t"))) is not None and (v := _num(r.get(key))) is not None
    )


def _timeline(evts: list[Row]) -> tuple[float, float, float] | None:
    """Warm-up start, measured start and end, if the run reached measurement."""
    item = next((e for e in evts if e.get("event") == "timeline"), None)
    if not item:
        return None
    warm, start, end = (
        _num(item.get(k)) for k in ("warmup_start", "measured_start", "measured_end")
    )
    if warm is None or start is None or end is None:
        return None
    return warm, start, end


def _rate_inside(
    samples: Samples, a: float, b: float, resets: set[float] | None = None
) -> Row | None:
    """Rate of a counter between its first and last sample inside [a, b].

    None when there are fewer than two samples or the counter went backwards.
    """
    inside = [p for p in samples if a <= p[0] <= b]
    if len(inside) < 2 or inside[-1][0] <= inside[0][0]:
        return None
    if any(c1 < c0 for (_, c0), (_, c1) in zip(inside, inside[1:], strict=False)):
        return None
    (t0, c0), (t1, c1) = inside[0], inside[-1]
    if resets and any(t0 < t <= t1 for t in resets):
        return None
    return {"rate": (c1 - c0) / (t1 - t0), "from": t0, "to": t1}


def _delta(
    samples: Samples, a: float, b: float, resets: set[float] | None = None
) -> float | None:
    """Counter increase from a to b, interpolated at both ends.

    None unless each end lies between samples at most COUNTER_BRACKET_S apart
    and the counter neither went backwards nor reset in between.
    """
    times = [t for t, _ in samples]

    def at(x: float) -> tuple[int, int, float] | None:
        j = bisect_left(times, x)
        if j < len(times) and times[j] == x:
            return j, j, samples[j][1]
        if j == 0 or j == len(times) or times[j] - times[j - 1] > COUNTER_BRACKET_S:
            return None
        (t0, c0), (t1, c1) = samples[j - 1], samples[j]
        return j - 1, j, c0 + (c1 - c0) * (x - t0) / (t1 - t0)

    low, high = at(a), at(b)
    if low is None or high is None:
        return None
    span = samples[low[0] : high[1] + 1]
    if any(c1 < c0 for (_, c0), (_, c1) in zip(span, span[1:], strict=False)):
        return None
    if resets and any(span[0][0] < t <= span[-1][0] for t in resets):
        return None
    return high[2] - low[2]


def _spread(rates: dict[str, Row | None], start: float, key: str = "vms") -> Row:
    """Per-participant rates and their range, each over its own sample span."""
    found = {vm: cast(dict[str, float], r) for vm, r in rates.items() if r}
    values = sorted(r["rate"] for r in found.values())
    return {
        "reporting": len(found),
        "of": len(rates),
        "pps_min": round(values[0], 1) if values else None,
        "pps_median": round(median(values), 1) if values else None,
        "pps_max": round(values[-1], 1) if values else None,
        key: {
            vm: {
                "pps": round(r["rate"], 1),
                "from_s": round(r["from"] - start, 3),
                "to_s": round(r["to"] - start, 3),
            }
            for vm, r in found.items()
        },
    }


def _network(
    state: RunState,
    bundle: Path,
    start: float,
    evts: list[Row],
    receiver_rows: dict[str, list[Row]],
    gaps: list[str],
    metrics: dict[str, list[Row]],
) -> Row:
    """TRex requested and transmitted traffic, and packets counted at receivers."""
    trex = state.config.workloads.trex
    assert trex
    senders: list[Target | HostTarget] = [
        *[t for t in state.targets if t.role in ("sender", "peer")],
        *state.host_senders,
    ]
    receivers = [t for t in state.targets if t.role in ("receiver", "peer")]
    connections = state.plan.connections
    sent: dict[str, Samples] = {}
    received: dict[str, Samples] = {}
    rx_resets: dict[str, set[float]] = {}
    step_starts: dict[int, dict[str, float]] = {}
    for vm in senders:
        rows = _jsonl(bundle, f"raw/{vm.name}/trex/flood.jsonl", gaps)
        if not rows:
            gaps.append(f"{vm.name}: no TRex samples")
        stats = [r for r in rows if "event" not in r]
        sent[vm.name] = _samples(stats, "opackets")
        for row in rows:
            step, t = row.get("step"), _num(row.get("t"))
            if row.get("event") == "step" and isinstance(step, int) and t is not None:
                step_starts.setdefault(step, {})[vm.name] = t
        metrics[f"network-{vm.name}"] = _counter_rows(
            vm.name, sent[vm.name], _samples(stats, "obytes"), "tx", start, gaps
        )
    for vm in receivers:
        rows = receiver_rows.pop(vm.name, [])
        mine = [c.sender for c in connections if c.receiver == vm.name]
        keys = ["t", *(f"nft.from_{s}.{k}" for s in mine for k in ("packets", "bytes"))]
        complete = sorted(
            (r for r in rows if all(_num(r.get(k)) is not None for k in keys)),
            key=lambda r: cast(float, r["t"]),
        )
        if len(complete) < len(rows):
            gaps.append(
                f"{vm.name}: {len(rows) - len(complete)} of {len(rows)} samples "
                "without every receive counter"
            )
        if not complete:
            gaps.append(f"{vm.name}: no receive counter samples")
        # An increasing fleet total can hide a reset in one sender's counter.
        rx_resets[vm.name] = {
            cast(float, row["t"])
            for prev, row in zip(complete, complete[1:], strict=False)
            if any(cast(float, row[k]) < cast(float, prev[k]) for k in keys[1:])
        }
        packets, octets = (
            [
                (
                    cast(float, r["t"]),
                    sum(cast(float, r[f"nft.from_{s}.{unit}"]) for s in mine),
                )
                for r in complete
            ]
            for unit in ("packets", "bytes")
        )
        received[vm.name] = packets
        rows = _counter_rows(
            vm.name, packets, octets, "rx", start, gaps, rx_resets[vm.name]
        )
        metrics[f"network-{vm.name}"] = sorted(
            metrics.get(f"network-{vm.name}", []) + rows,
            key=lambda r: float(str(r["t"])),
        )

    profiles = []
    payload_bits = trex.udp_payload_bytes * 8
    for window in state.schedule.trex:
        a = start + window.start_s
        b = a + window.length_s
        lo, hi = (start + t for t in _interior(window))
        interior: Row = {"from_s": round(lo - start, 3), "to_s": round(hi - start, 3)}
        for side, counts, resets in (
            ("tx", {s.name: sent[s.name] for s in senders}, {}),
            ("rx", {r.name: received[r.name] for r in receivers}, rx_resets),
        ):
            deltas = [_delta(c, lo, hi, resets.get(vm)) for vm, c in counts.items()]
            found = [d for d in deltas if d is not None]
            pps = (
                sum(found) / (hi - lo) if found and len(found) == len(deltas) else None
            )
            interior[side] = {
                "reporting": len(found),
                "of": len(deltas),
                "pps": round(pps, 1) if pps is not None else None,
                "payload_gbps": (
                    round(pps * payload_bits / 1e9, 4) if pps is not None else None
                ),
            }
        pps = trex.profiles[window.profile].pps_per_sender
        interior["requested_payload_gbps"] = round(
            pps * len(senders) * payload_bits / 1e9, 4
        )
        profiles.append(
            {
                "profile": window.profile,
                "pps_per_sender": pps,
                "start_s": window.start_s,
                "end_s": window.start_s + window.length_s,
                "tx": _spread(
                    {s.name: _rate_inside(sent[s.name], a, b) for s in senders},
                    start,
                    "sources" if state.host_senders else "vms",
                ),
                "rx": _spread(
                    {
                        r.name: _rate_inside(received[r.name], a, b, rx_resets[r.name])
                        for r in receivers
                    },
                    start,
                ),
                "interior": interior,
            }
        )
    actual = {
        str(step): {
            "first": round(min(times.values()) - start, 3),
            "last": round(max(times.values()) - start, 3),
            "senders": len(times),
        }
        for step, times in sorted(step_starts.items())
    }
    loads: dict[str, float] = {}
    for c in connections:
        pps = trex.profiles[0].pps_per_sender
        loads[c.receiver] = loads.get(c.receiver, 0.0) + pps * c.share
    receipt = next((e for e in evts if e.get("event") == "receipt"), None)
    baselines = {
        side: {
            vm: round(first[0] - start, 3)
            for vm, samples in counts.items()
            if (first := next((p for p in samples if p[0] >= start), None))
        }
        for side, counts in (("tx", sent), ("rx", received))
    }
    counted: Row = (
        {"count_baselines_by_direction_s": baselines}
        if trex.mode == "many-to-many"
        else {"count_baselines_s": baselines["tx"] | baselines["rx"]}
    )
    return {
        "mode": trex.mode,
        "processes_per_sender": trex.processes,
        "focus": state.plan.focus,
        "senders": len(senders),
        "sender_kind": "host" if state.host_senders else "vm",
        "receivers": len(receivers),
        "connections": [c.model_dump() for c in connections],
        "receiver_load_first_profile_pps": loads,
        "profiles": profiles,
        **counted,
        "step_starts": actual,
        "receipt": receipt,
    }


def _counter_rows(
    vm: str,
    packets: Samples,
    octets: Samples,
    side: str,
    start: float,
    gaps: list[str],
    reset_times: set[float] | None = None,
) -> list[Row]:
    """Packet counts and packet and byte rates from one VM's counter samples.

    Counts are packets since the VM's first sample at or after the measured
    start; that sample's time is the count's baseline.
    """
    by_time = dict(octets)
    baseline = next(((t, c) for t, c in packets if t >= start), None)
    rows: list[Row] = []
    if baseline:
        rows.append({"t": round(baseline[0] - start, 3), f"{side}_packets": 0})
    resets = 0
    for (t0, c0), (t1, c1) in zip(packets, packets[1:], strict=False):
        if t1 <= t0:
            continue
        if c1 < c0 or (reset_times and t1 in reset_times):
            resets += 1
            if baseline and t1 > baseline[0]:
                baseline = None
            continue
        row: Row = {
            "t": round(t1 - start, 3),
            "interval_s": round(t1 - t0, 3),
            f"{side}_pps": round((c1 - c0) / (t1 - t0), 1),
        }
        if baseline and t1 > baseline[0]:
            row[f"{side}_packets"] = c1 - baseline[1]
        if t0 in by_time and t1 in by_time and by_time[t1] >= by_time[t0]:
            row[f"{side}_bytes_per_s"] = round(
                (by_time[t1] - by_time[t0]) / (t1 - t0), 1
            )
        rows.append(row)
    rows.sort(key=lambda r: float(str(r["t"])))
    if resets:
        gaps.append(f"{vm}: {side} packet counter went backwards {resets} times")
    return rows


class Interval(NamedTuple):
    """One fio log entry with a conservative plotted span, in epoch seconds."""

    start: float
    end: float
    direction: str
    value: object


def _intervals_from(
    entries: list[tuple[float, str, object]], job_start: float | None
) -> list[Interval]:
    """Turn fio log entries into intervals of at most FIO_LOG_MS each.

    fio can delay entries or skip windows without new IO, so timestamp spacing
    alone cannot establish lost entries. An entry is shown over
    at most one log period, starting no earlier than the job or the previous
    entry of its direction; longer spacing stays a break in the plot.
    """
    period = FIO_LOG_MS / 1000
    found: list[Interval] = []
    previous: dict[str, float] = {}
    for end, direction, value in sorted(entries, key=lambda e: e[0]):
        begin = previous.get(direction, job_start)
        if begin is None or end - begin > period:
            begin = end - period
        found.append(Interval(begin, end, direction, value))
        previous[direction] = end
    return found


def _fio_run(
    bundle: Path, vm: str, run: str, numjobs: int, start: float, gaps: list[str]
) -> tuple[Row, list[Row]]:
    """One VM's fio run: its timing, and each job's result and interval logs."""
    base = f"raw/{vm}/fio/{run}"
    info: Row = {"vm": vm}
    try:
        times = json.loads(_text(bundle, f"{base}.times", gaps) or "")
    except ValueError:
        times = {}
        gaps.append(f"{base}.times: missing or unreadable")
    for key in ("start", "end"):
        if (value := _num(times.get(key))) is not None:
            info[f"{key}_s"] = round(value - start, 3)
    for key in ("stopped_at_deadline", "exit_code", "problem"):
        if key in times:
            info[key] = times[key]
    if "problem" in times:
        gaps.append(f"{base}: {times['problem']}")
    try:
        results = fio.results(_text(bundle, f"{base}.json", gaps) or "")
    except (ValueError, KeyError, TypeError):
        results = []
        gaps.append(f"{base}.json: no readable fio result")
    jobs = []
    for number in range(1, numjobs + 1):
        result = results[number - 1] if number <= len(results) else None
        job: Row = {"vm": vm, "job": number, "result": result}
        if result and result.get("error"):
            gaps.append(f"{base} job {number}: fio error {result['error']}")
        job_start = _num(result.get("start")) if result else None
        for kind in ("iops", "bw", "clat_hist"):
            text = _text(bundle, f"{base}_{kind}.{number}.log", gaps)
            if text is None:
                gaps.append(f"{base}: no {kind} log for job {number}")
                continue
            try:
                entries = (
                    fio.parse_hist(text) if kind == "clat_hist" else fio.parse_log(text)
                )
            except (ValueError, IndexError):
                gaps.append(f"{base}: unreadable {kind} log for job {number}")
                continue
            if not entries:
                gaps.append(f"{base}: empty {kind} log for job {number}")
                continue
            job[kind] = _intervals_from([(t, d, v) for t, d, v in entries], job_start)
        jobs.append(job)
    return info, jobs


def _range(values: list[float | None]) -> Row | None:
    """Minimum, median and maximum of per-job values."""
    found = sorted(v for v in values if v is not None)
    if not found:
        return None
    return {
        "min": round(found[0], 3),
        "median": round(median(found), 3),
        "max": round(found[-1], 3),
    }


def _job_result(job: Row, start: float) -> Row:
    """One job's result, with absolute timing only when fio reports its start."""
    result = job["result"]
    if not isinstance(result, dict):
        return {"vm": job["vm"], "job": job["job"], "result": None}
    begin = _num(result.get("start"))
    return {
        "vm": job["vm"],
        "job": job["job"],
        "error": result.get("error"),
        "runtime_s": result["runtime_s"],
        "start_s": round(begin - start, 3) if begin is not None else None,
        "end_s": (
            round(begin + float(str(result["runtime_s"])) - start, 3)
            if begin is not None
            else None
        ),
        **{d: result[d] for d in DIRECTIONS if d in result},
    }


def _ms(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None


METRICS = (("bw", "bw_gib_s", 1 / 1024**2), ("iops", "iops", 1.0))


def _matched(
    jobs: list[Row],
    kind: str,
    direction: str,
    origins: list[float],
    a: float,
    b: float,
) -> Row:
    """Sum of job means from each origin over the instants every log covers.

    Logs are taken relative to each origin. Instants that any log lacks, such
    as logging stalls, are left out for all logs rather than filled.
    """
    logs = [
        [
            (i.start - o, i.end - o, float(cast(float, i.value)))
            for i in cast(list[Interval], job.get(kind, []))
            if i.direction == direction and i.end - o > a and i.start - o < b
        ]
        for o in origins
        for job in jobs
    ]
    reporting = sum(bool(log) for log in logs)
    if reporting < len(logs):
        return {"reason": f"{kind} logs from {reporting} of {len(logs)} job windows"}
    holes = []
    for log in logs:
        x = a
        for begin, end, _ in log:
            if begin > x:
                holes.append((x, begin))
            x = max(x, end)
        if x < b:
            holes.append((x, b))
    keep, x = [], a
    for u, v in sorted(holes):
        if u > x:
            keep.append((x, u))
        x = max(x, v)
    if x < b:
        keep.append((x, b))
    seconds = sum(v - u for u, v in keep)
    if seconds <= 0:
        return {"reason": f"no instant covered by every {kind} log"}
    means = []
    for log in logs:
        total, k = 0.0, 0
        for begin, end, value in log:
            while k < len(keep) and keep[k][1] <= begin:
                k += 1
            j = k
            while j < len(keep) and keep[j][0] < end:
                total += (min(end, keep[j][1]) - max(begin, keep[j][0])) * value
                j += 1
        means.append(total / seconds)
    n = len(jobs)
    return {
        "common_s": round(seconds, 3),
        "sums": [sum(means[k * n : (k + 1) * n]) for k in range(len(origins))],
    }


def _pooled(jobs: list[Row], direction: str, a: float, b: float) -> Row:
    """Fleet latency percentiles of histogram rows wholly inside [a, b].

    A row holds the I/Os completed since the job's previous row. Percentiles
    are withheld unless every job has a row inside.
    """
    total: list[int] = []
    reporting = 0
    for job in jobs:
        previous, found = None, False
        for i in cast(list[Interval], job.get("clat_hist", [])):
            if i.direction != direction:
                continue
            begin = i.start if previous is None else previous
            previous = i.end
            if begin >= a and i.end <= b:
                bins = cast(list[int], i.value)
                total = list(map(operator.add, total, bins)) if total else list(bins)
                found = True
        reporting += found
    if reporting < len(jobs):
        return {
            "p99_ms": None,
            "p999_ms": None,
            "hist_reason": f"histograms from {reporting} of {len(jobs)} jobs",
        }
    return {
        "ios": sum(total),
        "p99_ms": _ms(fio.percentile(total, 0.99)),
        "p999_ms": _ms(fio.percentile(total, 0.999)),
    }


def _change(left: float, active: float, right: float) -> Row:
    """Active against the mean of its two references, and where it lies."""
    reference = (left + right) / 2
    position = (
        "below both"
        if active < min(left, right)
        else "above both"
        if active > max(left, right)
        else "between"
    )
    return {
        "left": round(left, 4),
        "active": round(active, 4),
        "right": round(right, 4),
        "reference": round(reference, 4),
        "change_pct": round(100 * (active / reference - 1), 3) if reference else None,
        "position": position,
    }


def _pulses(state: RunState) -> list[int]:
    """TRex phases between two equal-length phases of one lower requested rate."""
    trex = state.config.workloads.trex
    if not trex:
        return []
    w = state.schedule.trex
    pps = [trex.profiles[x.profile].pps_per_sender for x in w]
    return [
        i
        for i in range(1, len(w) - 1)
        if pps[i - 1] == pps[i + 1] < pps[i]
        and w[i - 1].length_s == w[i].length_s == w[i + 1].length_s
    ]


def _pulse_exposure(network: Row, i: int) -> str | None:
    """Can sender counters and step times confirm the pulse and both lows?"""
    profiles = cast(list[Row], network["profiles"])
    steps = cast(dict[str, Row], network["step_starts"])
    rates = []
    for k in (i - 1, i, i + 1):
        interior = cast(Row, profiles[k]["interior"])
        rate = _num(cast(Row, interior["tx"])["pps"])
        if rate is None:
            return f"phase {k + 1}: TX not measured from every sender"
        step = steps.get(str(k), {})
        if step.get("senders") != network["senders"]:
            return (
                f"phase {k + 1}: step start from {step.get('senders') or 0} of "
                f"{network['senders']} senders"
            )
        if cast(float, step["last"]) > cast(float, interior["from_s"]):
            return f"phase {k + 1}: TRex step started after the interior began"
        rates.append(rate)
    left, active, right = rates
    if active <= max(left, right):
        return f"phase {i + 1}: measured TX did not exceed both neighboring phases"
    return None


def _phases(state: RunState, network: Row, storage: dict[int, Row]) -> Row:
    """Fleet network and storage per TRex phase, and each pulse against its lows."""
    pulses = _pulses(state)
    rows = []
    for i, item in enumerate(cast(list[Row], network["profiles"])):
        found = storage.get(i, {})
        row: Row = {
            "phase": i + 1,
            "pps_per_sender": item["pps_per_sender"],
            "start_s": item["start_s"],
            "end_s": item["end_s"],
            **cast(Row, item["interior"]),
            "storage": found.get("storage"),
        }
        if row["storage"] is None:
            row["storage_reason"] = "interior is not inside one fio profile window"
        if i in pulses:
            comparison: Row = {"left_phase": i, "right_phase": i + 2}
            if "comparison" not in found:
                comparison["reason"] = "phases are not inside one fio profile window"
            elif reason := _pulse_exposure(network, i):
                comparison["reason"] = reason
            elif not found["comparison"]:
                comparison["reason"] = "no fio logs"
            else:
                comparison |= cast(Row, found["comparison"])
            row["comparison"] = comparison
        rows.append(row)
    return {"trim_s": PHASE_TRIM_S, "phases": rows}


def _storage(
    state: RunState,
    bundle: Path,
    start: float,
    gaps: list[str],
    metrics: dict[str, list[Row]],
    phases: dict[int, Row],
) -> Row:
    """Fio results per job, their range per profile, and each job's interval logs.

    Each job reports over its own runtime, so job results are not added up.
    Fleet values for each TRex phase inside a fio profile go to phases.
    """
    config = state.config.workloads.fio
    assert config
    numjobs = config.numjobs
    vms = [
        t.name
        for t in state.targets
        if fio_participant(t.role, state.config.workloads.trex)
    ]
    trex = state.schedule.trex if state.config.workloads.trex else []
    profiles = []
    for window in state.schedule.fio:
        index = window.profile
        profile = config.profiles[index]
        run = f"{index + 1:02d}-{profile.name}"
        per_vm, jobs = [], []
        for vm in vms:
            info, vm_jobs = _fio_run(bundle, vm, run, numjobs, start, gaps)
            per_vm.append(info)
            jobs += vm_jobs
        summary: Row = {
            "profile": index,
            "name": profile.name,
            "settings": profile.model_dump(exclude_none=True),
            "start_s": window.start_s,
            "end_s": window.start_s + window.length_s,
            "jobs_expected": len(jobs),
            "vms": per_vm,
        }
        summary["jobs"] = [_job_result(job, start) for job in jobs]
        for d in DIRECTIONS:
            stats = [
                cast(Row, cast(Row, j["result"])[d])
                for j in jobs
                if isinstance(j["result"], dict)
                and not j["result"].get("error")
                and isinstance(j["result"].get(d), dict)
            ]
            if not stats:
                continue
            summary[d] = {
                "jobs": len(stats),
                "iops": _range([_num(st.get("iops")) for st in stats]),
                "bw_kib_s": _range([_num(st.get("bw_kib_s")) for st in stats]),
                "p99_ms": _range([_num(st.get("p99_ms")) for st in stats]),
            }
            if len(stats) < len(jobs):
                gaps.append(
                    f"fio {run} {d}: results from {len(stats)} of {len(jobs)} jobs"
                )
        profiles.append(summary)
        inside = [
            i
            for i, w in enumerate(trex)
            if window.start_s <= _interior(w)[0]
            and _interior(w)[1] <= window.start_s + window.length_s
        ]
        directions = [
            d
            for d in DIRECTIONS
            if any(
                isinstance(j["result"], dict)
                and d in j["result"]
                or any(
                    i.direction == d
                    for kind in ("bw", "iops", "clat_hist")
                    for i in cast(list[Interval], j.get(kind, []))
                )
                for j in jobs
            )
        ]
        for i in inside:
            a, b = (t - trex[i].start_s for t in _interior(trex[i]))
            origin = start + trex[i].start_s
            fleet: Row = {}
            for d in directions:
                row: Row = {"jobs_expected": len(jobs)}
                for kind, key, scale in METRICS:
                    m = _matched(jobs, kind, d, [origin], a, b)
                    if "reason" in m:
                        row |= {key: None, f"{key}_reason": m["reason"]}
                    else:
                        row[key] = round(cast(list[float], m["sums"])[0] * scale, 4)
                        row[f"{key}_common_s"] = m["common_s"]
                fleet[d] = row | _pooled(jobs, d, origin + a, origin + b)
            phases[i] = {"storage": fleet}
        for i in _pulses(state):
            if i - 1 not in inside or i + 1 not in inside:
                continue
            a, b = (t - trex[i].start_s for t in _interior(trex[i]))
            origins = [start + trex[k].start_s for k in (i - 1, i, i + 1)]
            comparison: Row = {}
            for d in directions:
                pulse: Row = {}
                for kind, key, scale in METRICS:
                    m = _matched(jobs, kind, d, origins, a, b)
                    sums = [x * scale for x in cast(list[float], m.get("sums", []))]
                    pulse[key] = (
                        m
                        if "reason" in m
                        else _change(*sums) | {"common_s": m["common_s"]}
                    )
                for key in ("p99_ms", "p999_ms"):
                    pulse[key] = {
                        side: cast(Row, cast(Row, phases[k]["storage"])[d]).get(key)
                        for side, k in zip(
                            ("left", "active", "right"), (i - 1, i, i + 1), strict=True
                        )
                    }
                comparison[d] = pulse
            phases[i]["comparison"] = comparison
        for job in jobs:
            rows: list[Row] = []
            for kind, unit in (("iops", "iops"), ("bw", "bw_kib_s")):
                rows += [
                    {
                        "t": round(i.end - start, 3),
                        "interval_s": round(i.end - i.start, 3),
                        f"{i.direction}_{unit}": i.value,
                    }
                    for i in cast(list[Interval], job.get(kind, []))
                ]
            rows += [
                {
                    "t": round(i.end - start, 3),
                    "interval_s": round(i.end - i.start, 3),
                    f"{i.direction}_p50_ms": _ms(
                        fio.percentile(cast(list[int], i.value), 0.5)
                    ),
                    f"{i.direction}_p99_ms": _ms(
                        fio.percentile(cast(list[int], i.value), 0.99)
                    ),
                }
                for i in cast(list[Interval], job.get("clat_hist", []))
            ]
            name = f"fio-{job['vm']}-job{job['job']}"
            metrics[name] = sorted(
                metrics.get(name, []) + rows, key=lambda r: float(str(r["t"]))
            )
    return {
        "volume_size_gib": config.volume_size_gib,
        "numjobs": numjobs,
        "profiles": profiles,
    }


def _collectors(
    state: RunState,
    bundle: Path,
    start: float | None,
    end: float | None,
    evts: list[Row],
    gaps: list[str],
    metrics: dict[str, list[Row]],
) -> dict[str, list[Row]]:
    """Normalize host, Ceph and guest samples; list their coverage problems."""
    receivers = {
        f"guest-{t.name}": t.name
        for t in state.targets
        if t.role in ("receiver", "peer")
    }
    receiver_rows = {}
    sources = {f"host-{h.name}": f"raw/host-{h.name}.jsonl" for h in state.plan.hosts}
    if state.config.workloads.fio and state.plan.ceph_mon:
        sources["ceph"] = "raw/ceph.jsonl"
    sources |= {
        f"guest-{t.name}": f"raw/{t.name}/sampler/samples.jsonl" for t in state.targets
    }
    for name, rel in sources.items():
        if start is None and not (bundle / rel).is_file():
            continue
        raw = _jsonl(bundle, rel, gaps)
        if name in receivers and start is not None:
            receiver_rows[receivers[name]] = raw
        try:
            rows = collect.normalize(raw)
        except (KeyError, TypeError) as error:
            rows = []
            gaps.append(f"{name}: unreadable samples ({error})")
        if not rows:
            gaps.append(f"{name}: no samples")
        if any(r.get("gap") for r in rows):
            gaps.append(f"{name}: sample gaps")
        resets = sorted({k for r in rows for k in r if k.endswith(".reset")})
        if resets:
            gaps.append(f"{name}: counter resets ({', '.join(resets)})")
        errors = [str(r[k]) for r in raw for k in r if k.endswith(".error")]
        if errors:
            gaps.append(f"{name}: {len(errors)} failed reads ({errors[-1]})")
        field = "ceph.health" if name == "ceph" else "cpu.busy_pct"
        without = sum(field not in r for r in rows)
        if rows and without:
            gaps.append(f"{name}: {without} of {len(rows)} samples without {field}")
        if start is not None and end is not None and rows:
            for row in rows:
                row["t"] = round(float(str(row["t"])) - start, 3)
            first = float(str(rows[0]["t"])) - float(str(rows[0]["interval_s"]))
            last = float(str(rows[-1]["t"]))
            cadence = SAMPLE_INTERVAL_S[name.split("-")[0]]
            if first > cadence:
                gaps.append(f"{name}: no samples in the first {first:.0f}s")
            if end - start - last > cadence:
                gaps.append(f"{name}: no samples in the last {end - start - last:.0f}s")
        metrics[name] = rows
    for item in evts:
        kind = item.get("event")
        if kind in ("collector-failed", "evidence-lost"):
            gaps.append(f"{kind}: {item.get('name', '')} {item.get('message', '')}")
        elif kind in ("collector", "clock"):
            offset = _num(item.get("clock_offset_s", item.get("offset_s")))
            uncertainty = _num(item.get("uncertainty_s")) or 0.0
            if offset is not None and abs(offset) - uncertainty > MAX_CLOCK_OFFSET_S:
                who = item.get("name") or item.get("vm")
                gaps.append(f"{who}: clock differs by {offset:.1f}s")
    return receiver_rows


def _run(state: RunState, finished: str) -> Row:
    """Run identity and outcome fields from the state."""
    return {
        "id": state.id,
        "workloads": state.config.workloads.enabled,
        "duration_s": state.duration_s,
        "model": state.model,
        "cloud": state.cloud,
        "created": state.created_at.isoformat(),
        "finished": finished,
        "execution": state.execution,
        "finalization": state.finalization,
        "code": state.code,
        "causes": state.causes,
    }


def _fleet(state: RunState, targets: list[Target]) -> Row:
    """Hosts, VMs and resources the run used."""
    plan = state.plan
    return {
        "network": plan.network,
        "vlan": plan.vlan,
        "ip_version": plan.ip_version,
        "mgmt_network": plan.mgmt_network,
        "flavor": plan.flavor,
        "volume_type": plan.volume_type,
        "focus": plan.focus,
        "hosts": [h.model_dump() for h in plan.hosts],
        "vms": [t.model_dump() for t in targets],
        "host_senders": [t.model_dump() for t in state.host_senders],
    }


def build(state: RunState) -> tuple[Row, dict[str, list[Row]]]:
    """Compute the run result and metric series without writing anything."""
    bundle = run_dir(state.id)
    evts = events(state.id)
    gaps: list[str] = []
    metrics: dict[str, list[Row]] = {}
    timeline = _timeline(evts)
    start = timeline[1] if timeline else None
    receiver_rows = _collectors(
        state, bundle, start, timeline[2] if timeline else None, evts, gaps, metrics
    )
    result: Row = {
        "config": state.config.model_dump(),
        "fleet": _fleet(state, state.targets),
        "tools": [
            {k: e.get(k) for k in ("vm", "source", "name", "version") if k in e}
            for e in evts
            if e.get("event") == "tool"
        ],
        "timeline": None,
    }
    if timeline:
        warm, start_t, end = timeline
        late = next(
            (_num(e.get("late_s")) for e in evts if e.get("event") == "dispatched"),
            None,
        )
        if late and late > 0:
            gaps.append(f"workloads were started {late:.0f}s after the warm-up began")
        result["timeline"] = {
            "warmup_start": warm,
            "measured_start": start_t,
            "measured_end": end,
            "warmup_s": state.schedule.warmup_s,
            "trex": [w.model_dump() for w in state.schedule.trex],
            "fio": [w.model_dump() for w in state.schedule.fio],
        }
        if state.config.workloads.trex:
            result["network"] = _network(
                state, bundle, start_t, evts, receiver_rows, gaps, metrics
            )
        if state.config.workloads.fio:
            phase_storage: dict[int, Row] = {}
            result["storage"] = _storage(
                state, bundle, start_t, gaps, metrics, phase_storage
            )
            if "network" in result:
                result["phases"] = _phases(
                    state, cast(Row, result["network"]), phase_storage
                )
    result |= {
        "errors": [str(e.get("message")) for e in evts if e.get("event") == "error"],
        "gaps": gaps,
        "cleanup": [
            {"kind": e.kind, "name": e.name, "action": e.action, "where": e.where}
            for e in outstanding(state.id)
        ],
    }
    return result, metrics


def exit_code(state: RunState) -> int:
    """Process exit code: 0 completed, 30 cancelled, 20 failed or not cleaned up.

    Resources retained on request do not fail the run.
    """
    if state.finalization not in ("complete", "retained") or state.execution in (
        "failed",
        "interrupted",
    ):
        return 20
    return 30 if state.execution == "cancelled" else 0


def write(state: RunState, result: Row, metrics: dict[str, list[Row]]) -> None:
    """Write report.json, headed by the final run state, its metrics and graphs."""
    bundle = run_dir(state.id)
    result = {"run": _run(state, now().isoformat()), **result}
    (bundle / "metrics").mkdir(parents=True, exist_ok=True)
    for name, rows in metrics.items():
        text = "".join(json.dumps(row) + "\n" for row in rows)
        (bundle / "metrics" / f"{name}.jsonl").write_text(text)
    result["graphs"] = plots.render(result, metrics, bundle / "graphs")
    (bundle / "report.json").write_text(json.dumps(result, indent=2))
