"""Self-contained HTML report with tables and offline interactive graphs."""

import base64
import html as html_lib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from plotly.offline import get_plotlyjs

from campaign.model.profiles import format_duration
from campaign.model.state import run_dir
from campaign.report import plots
from campaign.report.build import _jsonl
from campaign.report.text import (
    SOURCE_HEADERS,
    STORAGE_HEADERS,
    _dict,
    _fleet_lines,
    _fmt,
    _list,
    _source_rows,
    _spread,
    _storage_rows,
    _timeline_lines,
    _window,
)

Row = dict[str, object]

STYLE = """
:root { color-scheme: light; font-family: system-ui, sans-serif; color: #172b3a;
  background: #f3f5f7; line-height: 1.5; }
* { box-sizing: border-box; }
body { margin: 0; }
main { max-width: 1160px; margin: auto; padding: 32px 24px 56px; }
h1, h2, h3, p { margin: 0; }
h1 { font-size: 1.8rem; letter-spacing: -.03em; }
h2 { font-size: 1.25rem; }
h3 { font-size: 1rem; }
a { color: #075b91; text-underline-offset: 3px; }
header, section { display: grid; gap: 16px; }
header { padding-bottom: 24px; }
section { margin-top: 24px; padding: 24px; background: white;
  border: 1px solid #dce2e7; border-radius: 10px; scroll-margin-top: 16px; }
section > * { min-width: 0; }
nav, .badges { display: flex; flex-wrap: wrap; gap: 8px 20px; }
.note, footer { color: #526473; }
.run-id { font-size: .9rem; overflow-wrap: anywhere; }
.badge { display: inline-block; padding: 4px 10px; border-radius: 5px;
  background: #e8eef3; font-size: .85rem; font-weight: 600; }
.good { background: #e0f2e8; color: #175537; }
.attention { background: #fff0d6; color: #744300; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 16px; margin: 0; }
dt { color: #526473; font-size: .85rem; }
dd { margin: 4px 0 0; font-weight: 600; overflow-wrap: anywhere; }
.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: .875rem;
  font-variant-numeric: tabular-nums; }
caption { text-align: left; font-weight: 600; padding-bottom: 12px; }
th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid #e3e8ed; }
th { background: #f1f5f8; font-weight: 600; }
td { white-space: nowrap; }
.wrap-cells td { white-space: normal; }
tbody tr:nth-child(even) { background: #fafbfd; }
.note { font-size: .875rem; }
figure { margin: 0; padding-top: 16px; border-top: 1px solid #e3e8ed;
  overflow-x: auto; }
figure img { display: block; width: 100%; min-width: 720px; height: auto; }
.plot-controls { display: flex; flex-wrap: wrap; align-items: center;
  gap: 8px; padding-top: 12px; font-size: .875rem; }
.plot-controls label { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.plot-controls input, .plot-controls button { font: inherit; padding: 6px 10px;
  border: 1px solid #b7c4ce; border-radius: 5px; background: white; color: inherit; }
.plot-controls input { width: 250px; max-width: 100%; }
.plot-controls button { cursor: pointer; background: #f1f5f8; }
.plot-controls :focus-visible { outline: 2px solid #075b91; outline-offset: 2px; }
.plot-count { color: #526473; }
.interactive-figure { overflow: visible; }
details { border-top: 1px solid #e3e8ed; padding-top: 16px; }
summary { cursor: pointer; font-weight: 600; }
details[open] > summary { margin-bottom: 16px; }
ul { margin: 0; padding-left: 24px; }
li { padding: 3px 0; overflow-wrap: anywhere; }
.gap-list { max-height: 320px; overflow-y: auto; }
pre { margin: 0; padding: 16px; overflow: auto; background: #f3f5f7;
  font-size: .8rem; line-height: 1.6; }
code { font-family: ui-monospace, monospace; }
footer { margin-top: 24px; font-size: .85rem; overflow-wrap: anywhere; }
@media (max-width: 640px) {
  main { padding: 20px 12px; }
  section { padding: 16px; }
  h1 { font-size: 1.5rem; }
  .facts { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media print {
  :root { background: white; }
  main { max-width: none; padding: 0; }
  nav, .plot-controls, .modebar { display: none; }
  section { border: 0; padding: 16px 0; }
  figure, tr { break-inside: avoid; }
  .table-scroll { overflow: visible; }
  td { white-space: normal; }
  figure img { min-width: 0; }
}
"""

SCRIPT = """
document.querySelectorAll(".interactive-figure").forEach(figure => {
  const plot = figure.querySelector(".plotly-graph-div");
  const input = figure.querySelector("input");
  const count = figure.querySelector(".plot-count");
  const updateCount = () => {
    const visible = plot.data.filter(t => t.visible !== false &&
      t.visible !== "legendonly").length;
    count.textContent = `${visible} / ${plot.data.length} series shown`;
  };
  let pending;
  const update = (hide = false) => {
    clearTimeout(pending);
    const terms = input.value.toLowerCase().split(",")
      .map(s => s.trim()).filter(Boolean);
    const matches = plot.data.map(t => !terms.length ||
      terms.some(term => t.name.toLowerCase().includes(term)));
    Plotly.restyle(plot, {
      visible: matches.map(match => match ? (hide ? "legendonly" : true) : false),
      showlegend: matches
    });
  };
  input.addEventListener("input", () => {
    clearTimeout(pending);
    pending = setTimeout(() => update(), 150);
  });
  figure.querySelectorAll("button").forEach(button => {
    button.addEventListener("click", () => {
      input.value = "";
      update(button.dataset.action === "hide");
    });
  });
  plot.on("plotly_restyle", updateCount);
  updateCount();
});
"""


def _e(value: object) -> str:
    """Format and escape a value at the HTML boundary."""
    return html_lib.escape(_fmt(value) if value is not None else "—")


def _table(
    title: str,
    headers: list[str],
    rows: list[list[object]],
    *,
    caption: bool = True,
    wrap: bool = False,
) -> str:
    """Scrollable, semantic table; every cell is plain text."""
    if not rows:
        return '<p class="note">No measurements available.</p>'
    head = "".join(f'<th scope="col">{_e(h)}</th>' for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{_e(v)}</td>" for v in row) + "</tr>" for row in rows
    )
    label = f"<caption>{_e(title)}</caption>" if caption else ""
    style = ' class="wrap-cells"' if wrap else ""
    return (
        '<div class="table-scroll" tabindex="0" role="region" '
        f'aria-label="{_e(title)}"><table{style}>{label}'
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _placement(fleet: Row) -> str:
    """VM nodes from saved observations, with planned-only fallbacks labelled."""
    hosts = {str(h.get("name")): h.get("hypervisor") for h in _list(fleet.get("hosts"))}
    rows: list[list[object]] = []
    for vm in sorted(_list(fleet.get("vms")), key=lambda v: str(v.get("name") or "")):
        node = vm.get("hypervisor_hostname") or vm.get("binding_host")
        if not node:
            planned = hosts.get(str(vm.get("host"))) or vm.get("host")
            node = f"{planned} (planned)" if planned else None
        rows.append([vm.get("name"), node])
    if not rows:
        return '<p class="note">No VM placement recorded.</p>'
    return _table("VM placement", ["VM", "Node"], rows, caption=False, wrap=True) + (
        '<p class="note">“Planned” means the VM’s actual host was not recorded.</p>'
    )


def _num(value: object, digits: int, sign: bool = False) -> str | None:
    """A fixed-precision number, or None when missing."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    return f"{value:{'+' if sign else ''},.{digits}f}"


def _pair(a: object, b: object, digits: int) -> str:
    return f"{_num(a, digits) or '—'} / {_num(b, digits) or '—'}"


def _pct(value: object) -> str | None:
    found = _num(value, 2, sign=True)
    return f"{found}%" if found else None


def _of(value: object, span: str | None) -> str | None:
    found = _num(value, 1)
    return f"{found} of {span}" if found and span else found


def _seconds(phase: Row) -> float | None:
    a, b = phase.get("from_s"), phase.get("to_s")
    if isinstance(a, int | float) and isinstance(b, int | float):
        return b - a
    return None


def _arrow(values: Row, digits: int) -> str:
    return " → ".join(
        _num(values.get(k), digits) or "—" for k in ("left", "active", "right")
    )


POSITIONS = {
    "below both": "below both lows",
    "above both": "above both lows",
    "between": "between lows; inconclusive",
}


def _phases(result: Row) -> str:
    """Fleet storage during each TRex phase, and each pulse against its lows."""
    found = _dict(result.get("phases"))
    phases = _list(found.get("phases"))
    rows: list[list[object]] = []
    pulses: list[list[object]] = []
    for p in phases:
        tx, rx = _dict(p.get("tx")), _dict(p.get("rx"))
        traffic = _pair(tx.get("payload_gbps"), rx.get("payload_gbps"), 3)
        span = _num(_seconds(p), 0)
        storage = _dict(p.get("storage"))
        for d, v in storage.items() or [("—", {})]:
            v = _dict(v)
            rows.append(
                [
                    p.get("phase"),
                    f"{_fmt(p.get('from_s'))}-{_fmt(p.get('to_s'))}s",
                    p.get("pps_per_sender"),
                    traffic,
                    f"{_fmt(tx.get('reporting'))}/{_fmt(tx.get('of'))} · "
                    f"{_fmt(rx.get('reporting'))}/{_fmt(rx.get('of'))}",
                    d,
                    _num(v.get("bw_gib_s"), 2)
                    or v.get("bw_gib_s_reason")
                    or p.get("storage_reason"),
                    _num(v.get("iops"), 0) or v.get("iops_reason"),
                    v.get("hist_reason") or _pair(v.get("p99_ms"), v.get("p999_ms"), 0),
                    _of(v.get("bw_gib_s_common_s"), span),
                ]
            )
        comparison = _dict(p.get("comparison"))
        if not comparison:
            continue
        label = (
            f"{p.get('phase')} (lows {comparison.get('left_phase')}, "
            f"{comparison.get('right_phase')})"
        )
        directions = {d: _dict(v) for d, v in comparison.items() if isinstance(v, dict)}
        if not directions:
            pulses.append(
                [
                    label,
                    traffic,
                    "—",
                    None,
                    None,
                    comparison.get("reason"),
                    None,
                    None,
                    None,
                ]
            )
        for d, v in directions.items():
            bw, iops = _dict(v.get("bw_gib_s")), _dict(v.get("iops"))
            pulses.append(
                [
                    label,
                    traffic,
                    d,
                    _arrow(bw, 2) if "left" in bw else None,
                    _pct(bw.get("change_pct")),
                    POSITIONS.get(str(bw.get("position"))) or bw.get("reason"),
                    _pct(iops.get("change_pct")),
                    _of(bw.get("common_s"), span),
                    _arrow(_dict(v.get("p999_ms")), 0),
                ]
            )
    if not phases:
        return '<p class="note">No TRex phases recorded.</p>'
    comparisons = (
        _table(
            "Storage during traffic pulses",
            [
                "Pulse phase",
                "UDP payload TX / RX (Gbit/s)",
                "Direction",
                "Fleet GiB/s: low → pulse → low",
                "Change vs mean of lows",
                "Pulse vs lows",
                "Fleet IOPS change",
                "Bandwidth coverage (s)",
                "Fleet p99.9 ms: low → pulse → low",
            ],
            pulses,
        )
        if pulses
        else '<p class="note">No matching low-traffic phases surround a pulse.</p>'
    )
    return (
        '<p class="note">Each pulse is compared with the lower-traffic phases '
        "immediately before and after it. Bandwidth coverage shows how much time "
        "all jobs measured in common.</p>"
        + comparisons
        + _table(
            "Fleet storage and traffic per TRex phase",
            [
                "Phase",
                "Measurement window",
                "Requested pps/sender",
                "UDP payload TX / RX (Gbit/s)",
                "Senders · receivers",
                "Direction",
                "Fleet GiB/s",
                "Fleet IOPS",
                "Fleet p99 / p99.9 (ms)",
                "Bandwidth coverage (s)",
            ],
            rows,
        )
        + "<details><summary>How this is calculated</summary>"
        "<p>Each window excludes the start and end of the phase. TX and RX count "
        "UDP payload sent and received, excluding headers. Fleet latency percentiles "
        "combine operations from all jobs.</p><p>The pulse change is relative to the "
        "mean of the two low phases. Bandwidth and IOPS each use matching times "
        "in all three windows; missing time is excluded.</p></details>"
    )


def _network(result: Row) -> str:
    network = _dict(result.get("network"))
    unit = "participant" if network.get("mode") == "host-to-vm" else "VM"
    rows: list[list[object]] = []
    for item in _list(network.get("profiles")):
        for side in ("tx", "rx"):
            values = _dict(item.get(side))
            rates = {k: values.get(f"pps_{k}") for k in ("min", "median", "max")}
            rows.append(
                [
                    int(str(item["profile"])) + 1,
                    _window(item),
                    item.get("pps_per_sender"),
                    side.upper(),
                    f"{_fmt(values.get('reporting'))}/{_fmt(values.get('of'))}",
                    _spread(rates),
                ]
            )
    return (
        f'<p class="note">{_e(network.get("mode"))} · '
        + (f"Focus: {_e(network.get('focus'))} · " if network.get("focus") else "")
        + f"{_e(network.get('senders'))} senders / "
        f"{_e(network.get('receivers'))} receivers</p>"
        + _table(
            f"Per-{unit} packet rates",
            ["Profile", "Window", "Target pps/sender", "Direction", f"{unit}s", "PPS"],
            rows,
        )
        + f'<p class="note">PPS: minimum / median / maximum per {unit}. '
        f"{unit}s: reporting / expected. TX counts TRex frame bytes; "
        "RX counts IP bytes, "
        "so their byte rates are not directly comparable.</p>"
    )


def _storage(result: Row) -> str:
    return (
        _table(
            "Per-job fio results",
            STORAGE_HEADERS,
            _storage_rows(_dict(result.get("storage"))),
        )
        + '<p class="note">Values: minimum / median / maximum across jobs, '
        "each over its own runtime. Jobs: reporting / expected. "
        "Missing results are shown as —. Graphs use each job’s logged intervals; "
        "p99 is not a pooled fleet percentile.</p>"
    )


def _figures(result: Row, bundle: Path, group: str, charts: dict[str, str]) -> str:
    figures = []
    for graph in _list(result.get("graphs")):
        name = str(graph.get("file", ""))
        category = next(
            (g for g in ("network", "storage") if name.startswith(f"{g}-")),
            "infrastructure",
        )
        if category != group:
            continue
        title = _e(graph.get("title"))
        path = bundle / "graphs" / name
        if path.is_file():
            data = base64.b64encode(path.read_bytes()).decode()
            image = f'<img alt="{title}" src="data:image/png;base64,{data}">'
        else:
            image = f'<p class="note">{title}: graph file unavailable.</p>'
        caption = f"<figcaption><h3>{title}</h3></figcaption>"
        figures.append(
            f'<figure class="interactive-figure" aria-label="{title}">{caption}'
            '<div class="plot-controls">'
            '<label>Filter series <input type="search" '
            'placeholder="e.g. vm001, vm002" aria-label="Filter series"></label>'
            '<button type="button" data-action="show">Show all</button>'
            '<button type="button" data-action="hide">Hide all</button>'
            '<span class="plot-count" role="status"></span></div>'
            f"{charts[name]}<noscript>{image}</noscript></figure>"
            if name in charts
            else f'<figure tabindex="0" aria-label="{title}">{caption}{image}</figure>'
        )
    return "".join(figures) or '<p class="note">No time-series graphs available.</p>'


def render_html(run_id: str) -> str | None:
    """The run's HTML report, if the run has a result."""
    bundle = run_dir(run_id)
    result_file = bundle / "report.json"
    if not result_file.is_file():
        return None
    result = json.loads(result_file.read_text())
    run = _dict(result.get("run"))
    fleet = _dict(result.get("fleet"))
    timeline = _dict(result.get("timeline"))
    gaps = list(dict.fromkeys(str(g) for g in result.get("gaps") or []))
    metrics = {
        path.stem: _jsonl(bundle, f"metrics/{path.name}", gaps)
        for path in sorted((bundle / "metrics").glob("*.jsonl"))
    }
    charts = {
        name: fig.to_html(
            full_html=False,
            include_plotlyjs=False,
            div_id=f"plot-{Path(name).stem}",
            default_height="520px",
            config={
                "responsive": True,
                "displaylogo": False,
                "displayModeBar": True,
                "modeBarButtonsToRemove": ["select2d", "lasso2d"],
            },
        )
        for name, fig in plots.interactive(result, metrics).items()
    }
    errors = list(
        dict.fromkeys(
            str(e)
            for e in [
                *cast(list[object], run.get("causes") or []),
                *(result.get("errors") or []),
            ]
        )
    )
    duration = run.get("duration_s")
    start = timeline.get("measured_start")
    when = (
        datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        if isinstance(start, int | float)
        else "Not started"
    )
    facts = [
        ("Exit code", run.get("code")),
        ("Cleanup", run.get("finalization")),
        (
            "Planned measurement",
            format_duration(duration) if isinstance(duration, int) else None,
        ),
        (
            "Participants",
            len(_list(fleet.get("vms"))) + len(_list(fleet.get("host_senders"))),
        ),
        ("Scheduled start", when),
    ]
    fact_html = "".join(
        f"<div><dt>{_e(k)}</dt><dd>{_e(v)}</dd></div>" for k, v in facts
    )
    outcome = "good" if run.get("code") == 0 else "attention"
    sections = []
    if "phases" in result:
        sections.append(("phases", "Storage during TRex phases", _phases(result)))
    workloads = _dict(_dict(result.get("config")).get("workloads"))
    for name, title, summary in (
        ("network", "Network", _network),
        ("storage", "Storage", _storage),
    ):
        enabled = workloads.get("trex" if name == "network" else "fio") is not None
        if name in result or enabled:
            sections.append(
                (name, title, summary(result) + _figures(result, bundle, name, charts))
            )
    sections.append(
        (
            "infrastructure",
            "Hosts & Ceph",
            '<p class="note">Time is relative to the scheduled measurement start. '
            "Dashed markers show profile changes. Each drop line is an individual "
            "counter; counters are not added together.</p>"
            + _figures(result, bundle, "infrastructure", charts),
        )
    )
    sections.append(("placement", "VM placement", _placement(fleet)))
    if sources := _source_rows(fleet):
        table = _table(
            "Host source identities", SOURCE_HEADERS, sources, caption=False, wrap=True
        )
        sections.append(("host-sources", "Host sources", table))
    notices = ""
    if errors:
        notices += (
            "<h3>Execution errors</h3><ul>"
            + "".join(f"<li>{_e(e)}</li>" for e in errors)
            + "</ul>"
        )
    cleanup = _list(result.get("cleanup"))
    if cleanup:
        retained = run.get("finalization") == "retained"
        notices += (
            "<h3>Resources retained</h3>" if retained else "<h3>Cleanup pending</h3>"
        ) + _table(
            "Outstanding resources",
            ["Kind", "Name", "Action", "Location"],
            [[r.get(k) for k in ("kind", "name", "action", "where")] for r in cleanup],
        )
        notices += (
            '<p class="note">Clean up: <code>cloud-stress run stop '
            f"{'--clean ' if retained else ''}"
            f"{_e(run.get('id'))}</code></p>"
        )
    if gaps:
        notices += (
            f"<details><summary>Show all {len(gaps)} data gaps</summary>"
            '<ul class="gap-list">'
            + "".join(f"<li>{_e(g)}</li>" for g in gaps)
            + "</ul></details>"
        )
    if notices:
        sections.insert(0, ("coverage", "Data coverage", notices))
    fleet_details = "\n".join([*_fleet_lines(result), *_timeline_lines(result)]).strip()
    details = (
        "<details><summary>Fleet & timing</summary><pre>"
        + html_lib.escape(fleet_details)
        + "</pre></details>"
        if fleet_details
        else ""
    )
    sections.append(
        (
            "details",
            "Run details",
            details
            + "<details><summary>Resolved configuration</summary><pre>"
            + html_lib.escape(json.dumps(result.get("config"), indent=2))
            + "</pre></details>",
        )
    )
    nav = "".join(f'<a href="#{name}">{title}</a>' for name, title, _ in sections)
    body = "".join(
        f'<section id="{name}"><h2>{title}</h2>{content}</section>'
        for name, title, content in sections
    )
    guidance = (
        "<details><summary>Chart controls</summary>"
        '<p class="note">Hover for values; drag to zoom; double-click the plot '
        "to reset. Click a legend entry to hide it, or double-click to isolate it. "
        "Filter by VM, job, host or counter; commas match multiple names.</p></details>"
        if charts
        else ""
    )
    if any(g.get("file") not in charts for g in _list(result.get("graphs"))):
        guidance += (
            '<p class="note">Static graphs are used where metric series are '
            "unavailable.</p>"
        )
    coverage = (
        f'<a class="badge attention" href="#coverage">{len(gaps)} data gaps</a>'
        if gaps
        else ""
    )
    script = f"<script>{SCRIPT}</script>" if charts else ""
    library = f"<script>{get_plotlyjs()}</script>" if charts else ""
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Run {_e(run.get('id'))} · Cloud stress</title><style>{STYLE}</style>"
        f"</head><body>{library}<main><header>"
        "<h1>Cloud stress report</h1>"
        f'<p class="run-id"><code>{_e(run.get("id"))}</code></p>'
        f'<div class="badges"><span class="badge {outcome}">'
        f"{_e(run.get('execution'))}</span>"
        f"{coverage}</div>"
        f'<dl class="facts">{fact_html}</dl>'
        f'<nav aria-label="Report sections">{nav}</nav>'
        f"{guidance}</header>{body}<footer>Raw outputs, metric series and graphs: "
        f"<code>runs/{_e(run.get('id'))}/</code></footer></main>{script}</body></html>\n"
    )
