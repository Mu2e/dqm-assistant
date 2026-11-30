"""DQM plots as PNG images, for agents: Genesis shows them as figures, the askmu2e Slack bot
gives them to a vision model and posts them in the thread.

Everything is drawn with DQM's own renderer (dqm.plot: PlotSpec -> to_png_bytes, the code
behind the DQM web display), so a plot an agent shows looks like the one a shifter knows.
This module only decides *what* goes on a plot: the run's histogram, the golden reference
overlaid and normalised to the same area, the methods' verdicts in the caption, and for
metrics a timeline with the limits band. It needs nothing from MCP, so it can move to
mu2e-dqm (dqm.plot) or the DQM MCP unchanged.

Each function returns (caption, png bytes). The caption is plain text that says what is
drawn, so a model that cannot see images (gpt-oss) still knows what it is posting.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

MAX_PANELS = 6
MIN_SCALE_ENTRIES = 1000          # below this a golden histogram is drawn unscaled (see vision)


def _short(item: str) -> str:
    return item.rsplit("/", 1)[-1]


def _ref_label(ref) -> str:
    if ref is None:
        return ""
    if ref.files:
        m = re.search(r"\.(\d{6})_(\d{6})", ref.files[0])
        where = f"run {int(m.group(1))} subrun {int(m.group(2))}" if m else ref.files[0]
        return f"golden {where}"
    return f"reference run{'s' if len(ref.runs) > 1 else ''} {', '.join(map(str, ref.runs))}"


def _entries(h) -> float:
    return float(h.values().sum()) if h is not None else 0.0


def _verdicts(svc, run: int, subsystem: str, item: str) -> List[str]:
    """'ks BAD', 'hydra GOOD', ... from the stored findings, if the run was assessed."""
    fs = svc.store.findings(subsystem, run) if svc.is_current(subsystem, run, "findings") else None
    return [f"{f.method} {f.flag}" for f in (fs or []) if f.item == item]


def _png(specs, width: float = 9.0, height_each: float = 3.0, dpi: int = 100) -> bytes:
    """Render through dqm.plot's grid renderer even for one panel: it scales the ROOT style's
    type to the panel, where to_png_bytes keeps 26 pt labels sized for a 10x10 inch canvas."""
    import matplotlib.pyplot as plt
    from io import BytesIO
    from dqm.plot import to_matplotlib_grid

    fig, _ = to_matplotlib_grid(specs, width=width, height_each=height_each, dpi=dpi, shared_x=False)
    buf = BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=dpi, bbox_inches="tight")
    finally:
        plt.close(fig)
    return buf.getvalue()


def _hist_spec(svc, run: int, item: str, subsystem: str, reference: bool, logy: bool):
    """(PlotSpec, caption lines) for one histogram of one run, golden overlaid."""
    from dqm.plot import PlotSpec

    ctx = svc.context(run, subsystem, items=[item])
    h = ctx.hist(item)
    if h is None:
        raise ValueError(f"{item} is not in the DQM files of run {run} "
                         "(list_histograms shows what is)")
    spec = PlotSpec(title=f"{_short(item)}, run {run}", xlabel=_short(item), logy=logy)
    spec.add_hist(h, label=f"run {run}")
    n = _entries(h)
    lines = [f"{item}, run {run} ({n:.0f} entries, all subruns summed)."]
    ref = ctx.reference if reference else None
    if ref is not None:
        r = ctx.reference_hist(item)
        nref = _entries(r)
        if r is None or not nref:
            lines.append(f"No {_ref_label(ref)} histogram for this item, so none is overlaid.")
        elif nref < MIN_SCALE_ENTRIES:
            spec.add_hist(r, label=f"{_ref_label(ref)} ({nref:.0f} entries, not scaled)",
                          color="gray", style="fill", alpha=0.4)
            lines.append(f"Grey: {_ref_label(ref)}, {nref:.0f} entries, drawn as is (too few "
                         "entries to scale).")
        else:
            spec.add_hist(r, label=f"{_ref_label(ref)} (scaled to same area)", color="gray",
                          style="fill", alpha=0.4, scale=n / nref)
            lines.append(f"Grey: {_ref_label(ref)} ({ref.key}), scaled to the same number of "
                         "entries, so only the shapes are compared.")
    elif reference:
        lines.append("No reference applies to this run, so none is overlaid.")
    v = _verdicts(svc, run, subsystem, item)
    if v:
        lines.append("Stored verdicts: " + ", ".join(v) + ".")
    return spec, lines


def histogram_png(svc, run: int, item: str, subsystem: str = "CRV", reference: bool = True,
                  logy: bool = False) -> Tuple[str, bytes]:
    from dqm.plot import to_png_bytes

    ctx = svc.context(run, subsystem, items=[item])
    h = ctx.hist(item)
    if h is not None and h.ndim == 2:
        return _hist2d_png(svc, ctx, run, item, subsystem, reference)
    spec, lines = _hist_spec(svc, run, item, subsystem, reference, logy)
    return " ".join(lines), _png([spec], height_each=4.5)


def _hist2d_png(svc, ctx, run: int, item: str, subsystem: str, reference: bool) -> Tuple[str, bytes]:
    """A 2D histogram (dqm.plot draws 1D only): the run and the golden side by side as colour
    maps on one colour scale, the golden scaled to the run's entries (or averaged, like the run,
    for mean items)."""
    import matplotlib.pyplot as plt
    import numpy as np
    from io import BytesIO
    from dqm.plot.static import _apply_style, ensure_config_dir

    ensure_config_dir()
    _apply_style("root")
    h = ctx.hist(item)
    ref = ctx.reference if reference else None
    r = ctx.reference_hist(item) if ref is not None else None
    mean = svc.hists(svc.subsystems[subsystem]).is_mean(item)
    n, nref = _entries(h), _entries(r)
    panels = [(h.values(), f"run {run}")]
    lines = [f"{item}, run {run}: 2D histogram, {'averaged' if mean else 'summed'} over subruns."]
    if r is not None and nref:
        scale = 1.0 if mean or nref < MIN_SCALE_ENTRIES else n / nref
        panels.append((r.values() * scale, _ref_label(ref) + ("" if scale == 1.0 else " (scaled)")))
        lines.append(f"Right: {_ref_label(ref)} ({ref.key})"
                     + ("" if scale == 1.0 else ", scaled to the run's entries") + ", same colour scale.")
    elif reference:
        lines.append("No reference histogram for this item.")
    vmax = max(float(np.nanmax(v)) for v, _ in panels) or 1.0
    ex, ey = h.axes[0].edges, h.axes[1].edges
    fig, axes = plt.subplots(1, len(panels), figsize=(6.0 * len(panels), 4.8), dpi=100, squeeze=False)
    for ax, (v, title) in zip(axes[0], panels):
        m = ax.pcolormesh(ex, ey, v.T, vmin=0, vmax=vmax, cmap="viridis")
        ax.set_title(f"{_short(item)}, {title}", fontsize=11)
        ax.set_xlabel(h.axes[0].label or "x", fontsize=10)
        ax.set_ylabel(h.axes[1].label or "y", fontsize=10)
        ax.tick_params(labelsize=9)
    fig.colorbar(m, ax=axes[0].tolist(), shrink=0.9)
    buf = BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=100, bbox_inches="tight")
    finally:
        plt.close(fig)
    v = _verdicts(svc, run, subsystem, item)
    if v:
        lines.append("Stored verdicts: " + ", ".join(v) + ".")
    return " ".join(lines), buf.getvalue()


def run_png(svc, run: int, subsystem: str = "CRV", items: Optional[Sequence[str]] = None,
            include_artefacts: bool = False) -> Tuple[str, bytes]:
    """The flagged histograms of a run's report, one panel each, golden overlaid. By default
    only groups that count (new / persistent / reference_artefact), not method artefacts."""
    import matplotlib.pyplot as plt
    from io import BytesIO
    from dqm.plot import to_matplotlib_grid

    rep = svc.assess_run(run, subsystem)
    hist_items = set(svc.hists(svc.subsystems[subsystem]).list_items(run))
    if items is None:
        keep = {"new", "persistent", "reference_artefact"} | ({"method_artefact"} if include_artefacts else set())
        items = []
        for g in rep["groups"]:
            if g["cls"] in keep:
                items += [i for i in (g.get("items") or [g.get("name") or g["key"]]) if i in hist_items]
        items = list(dict.fromkeys(items))
    if not items:
        raise ValueError(f"run {run} ({rep['verdict']}): no flagged histograms to show"
                         + ("" if include_artefacts else "; include_artefacts=true adds the "
                            "method-artefact ones"))
    shown, dropped = list(items)[:MAX_PANELS], list(items)[MAX_PANELS:]
    specs, captions = [], []
    cls = {i: g["cls"] for g in rep["groups"] for i in (g.get("items") or [g.get("name") or g["key"]])}
    for item in shown:
        spec, lines = _hist_spec(svc, run, item, subsystem, True, False)
        spec.title = f"{_short(item)} [{cls.get(item, '?')}]"
        specs.append(spec)
        captions.append(f"{_short(item)} [{cls.get(item, '?')}]: " + " ".join(lines[1:]))
    png = _png(specs, width=8.0)
    head = (f"Run {run}, verdict {rep['verdict']}: {len(shown)} flagged histogram(s), run as a blue line, "
            "golden reference in grey scaled to the same area.")
    if dropped:
        head += f" Not drawn (max {MAX_PANELS} panels): {', '.join(map(_short, dropped))}."
    return head + " " + " | ".join(captions), png


def metric_png(svc, metric: str, run_min: int, run_max: int,
               subsystem: str = "CRV") -> Tuple[str, bytes]:
    """Timeline of one DQM metric (dqm.numbers) over a run range, per subrun, with the limits
    band in force at run_max if one is declared, and the assessed runs' verdicts marked."""
    from dqm.plot import PlotSpec, to_png_bytes

    sub = svc.subsystems[subsystem]
    if not svc.reader:
        raise RuntimeError("no DQM database reader")
    vals = svc.reader.values_for_source(sub.sid)
    group, _, name = metric.rpartition("/")
    hit = vals[(vals.namex == name) & ((vals.subgroup == group) if group else True)]
    if hit.empty:
        known = ", ".join(sorted(f"{s}/{n}" for s, n in zip(vals.subgroup, vals.namex)))
        raise ValueError(f"no metric {metric!r} for this source; known: {known}")
    if len(hit) > 1:
        raise ValueError(f"{metric!r} is ambiguous: "
                         + ", ".join(f"{s}/{n}" for s, n in zip(hit.subgroup, hit.namex)))
    vid, label = int(hit.vid.iloc[0]), f"{hit.subgroup.iloc[0]}/{hit.namex.iloc[0]}"
    m = svc.reader.metrics(sid=sub.sid, vid=vid, run_min=run_min, run_max=run_max, limit=None,
                           newest_first=False)
    if m.empty:
        raise ValueError(f"no {label} values for runs {run_min}-{run_max}")
    # valuex = sigma = -1 is a "not computed" sentinel, not a measurement: not drawn, but counted
    sentinel = (m.valuex == -1) & (m.sigma == -1) if "sigma" in m else (m.valuex != m.valuex)
    n_sentinel, m = int(sentinel.sum()), m[~sentinel]
    if m.empty:
        raise ValueError(f"{label}: all {n_sentinel} values in runs {run_min}-{run_max} are -1 "
                         "(not computed)")
    # run mode, as the DQM display: run r at x = r, its subruns spread over [r, r + 1)
    x = m.start_run.astype(float) + m.start_subrun.astype(float) / 1e6
    spec = PlotSpec(title=f"{label}, runs {run_min}-{run_max}", xlabel="run (subruns within)",
                    ylabel=hit.namex.iloc[0])
    yerr = m.sigma.clip(lower=0).to_numpy() if "sigma" in m else None   # negative sigma = none given
    spec.add_series(x.to_numpy(), m.valuex.to_numpy(), yerr=yerr, label=f"{label} per subrun")
    lines = [f"{label} for sid {sub.sid}, {len(m)} subrun values in runs "
             f"{int(m.start_run.min())}-{int(m.start_run.max())}: median {m.valuex.median():.3g}, "
             f"min {m.valuex.min():.3g}, max {m.valuex.max():.3g}."]
    if n_sentinel:
        lines.append(f"{n_sentinel} more subruns have value -1 with sigma -1 (not computed); "
                     "they are not drawn.")
    try:
        lim = svc.reader.limits_in_force(sub.sid, vid=vid, run=run_max)
        row = lim.get(vid) if isinstance(lim, dict) else None
        if row is not None:
            lo, hi = float(getattr(row, "llimit")), float(getattr(row, "ulimit"))
            spec.add_band(lo, hi, label="limits")
            below, above = m[m.valuex < lo], m[m.valuex > hi]
            def runs_of(df):
                rs = sorted(set(int(r) for r in df.start_run))
                return ", ".join(map(str, rs[:8])) + (f" and {len(rs) - 8} more" if len(rs) > 8 else "")
            lines.append(f"Dashed lines: limits {lo:g} to {hi:g} from dqm.limits, in force at run "
                         f"{run_max}. {len(m) - len(below) - len(above)} subruns inside, "
                         f"{len(below)} below" + (f" (runs {runs_of(below)})" if len(below) else "")
                         + f", {len(above)} above" + (f" (runs {runs_of(above)})" if len(above) else "")
                         + ".")
    except Exception:
        pass
    flagged = []
    for r in sorted(set(int(v) for v in m.start_run)):
        rep = svc.store.report(subsystem, r)
        if rep and rep["verdict"] != "GOOD":
            flagged.append(f"{r} {rep['verdict']}")
    if flagged:
        lines.append("Assessed runs not GOOD in this range: " + ", ".join(flagged) + ".")
    runs = sorted(set(int(v) for v in m.start_run))
    if len(runs) <= 6:
        ticks = runs
    else:                                   # the run nearest each of 6 evenly spaced positions
        lo, hi = runs[0], runs[-1]
        ticks = sorted({min(runs, key=lambda r: abs(r - (lo + i * (hi - lo) / 5))) for i in range(6)})
    spec.xticks = (ticks, [str(r) for r in ticks])
    return " ".join(lines), _png([spec], width=10.0, height_each=4.0)
