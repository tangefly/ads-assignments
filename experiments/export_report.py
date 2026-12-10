"""Export the raw suite results to the numbers and plots used in the report."""

from __future__ import annotations

import json
import math
import statistics
from pathlib import Path
from typing import Any, Sequence


def percentile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    weight = position - lower
    return float(ordered[lower] * (1 - weight) + ordered[upper] * weight)


def med(values: Sequence[float | int]) -> float:
    return statistics.median(float(value) for value in values)


def fmt(value: float, digits: int = 0) -> str:
    if value is None:
        return "--"
    if digits == 0:
        return f"{value:.0f}"
    return f"{value:.{digits}f}"


def load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise SystemExit(f"missing {path}; run the suite first")
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    runs = load(root / "results" / "raw.jsonl")
    generated = root / "report" / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []

    e1 = [run for run in runs if run.get("experiment") == "e1"]
    if e1:
        ok = [run for run in e1 if run.get("ok")]
        makespan = [run["batch"]["makespan_ms"] for run in ok]
        throughput = [run["batch"]["throughput_units_s"] for run in ok]
        lines.append(
            "E1 baseline: runs=%d passed=%d makespan_med=%sms "
            "throughput_med=%s units/s"
            % (
                len(e1),
                len(ok),
                fmt(med(makespan)),
                fmt(med(throughput), 1),
            )
        )

    e2 = [run for run in runs if run.get("experiment") == "e2"]
    e2_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for run in e2:
        if not run.get("ok"):
            continue
        params = run["parameters"]
        e2_groups.setdefault(
            (params["mode"], params["kill_after"]), []
        ).append(run)
    if e2_groups:
        lines.append("E2 crash recovery")
        for (mode, kill), group in sorted(e2_groups.items()):
            redo = med([run["target"]["redo_units"] for run in group])
            takeover = med(
                [run["target"]["T_takeover_ms"] for run in group]
            )
            target = med(
                [run["target"]["T_target_complete_ms"] for run in group]
            )
            post = med(
                [run["target"]["T_post_fault_ms"] for run in group]
            )
            lines.append(
                "  %-10s k=%-2d n=%d R=%s T_takeover=%sms "
                "T_target=%sms T_post=%sms"
                % (mode, kill, len(group), fmt(redo), fmt(takeover),
                   fmt(target), fmt(post))
            )

    e3 = [run for run in runs if run.get("experiment") == "e3"]
    e3_groups: dict[int, list[dict[str, Any]]] = {}
    for run in e3:
        if not run.get("ok"):
            continue
        e3_groups.setdefault(run["parameters"]["ttl_ms"], []).append(run)
    if e3_groups:
        lines.append("E3 lease sweep")
        for ttl, group in sorted(e3_groups.items()):
            takeover = med(
                [run["target"]["T_takeover_ms"] for run in group]
            )
            resume = med([run["target"]["T_resume_ms"] for run in group])
            redo = med([run["target"]["redo_units"] for run in group])
            lines.append(
                "  ttl=%-4d n=%d T_takeover=%sms T_resume=%sms R=%s"
                % (ttl, len(group), fmt(takeover), fmt(resume), fmt(redo))
            )

    e4 = [run for run in runs if run.get("experiment") == "e4"]
    if e4:
        ok = [run for run in e4 if run.get("ok")]
        lines.append(
            "E4 pause: runs=%d passed=%d takeover_med=%sms "
            "stale_rejects=%s complete=%s exit3=%d"
            % (
                len(e4),
                len(ok),
                fmt(med([run["target"]["takeover_delay_ms"] for run in ok])),
                sorted({run["target"]["stale_rejects"] for run in ok}),
                sorted({run["target"]["complete_events"] for run in ok}),
                sum(
                    1
                    for run in ok
                    if run["target"]["agent_a_after_resume"]["returncode"] == 3
                ),
            )
        )

    e5 = [run for run in runs if run.get("experiment") == "e5"]
    if e5:
        ok = [run for run in e5 if run.get("ok")]
        lines.append(
            "E5 board restart: runs=%d passed=%d prefix_ok=%d "
            "R=%s takeover_med=%sms downtime_med=%sms"
            % (
                len(e5),
                len(ok),
                sum(1 for run in ok if run["target"]["prefix_ok"]),
                [run["target"]["redo_units"] for run in ok],
                fmt(med([run["target"]["T_takeover_ms"] for run in ok])),
                fmt(med([run["target"]["downtime_ms"] for run in ok])),
            )
        )

    summary_text = "\n".join(lines) + "\n"
    (root / "results" / "summary.txt").write_text(
        summary_text, encoding="utf-8"
    )
    print(summary_text)

    if e2_groups:
        coords = {"checkpoint": [], "restart": []}
        for (mode, kill), group in sorted(e2_groups.items()):
            coords[mode].append(
                (
                    med([
                        run["target"]["last_done_at_takeover"]
                        for run in group
                    ]),
                    med([run["target"]["redo_units"] for run in group]),
                )
            )
        plot = [
            r"\begin{tikzpicture}",
            r"\begin{axis}[",
            r"  width=\columnwidth, height=4.2cm,",
            r"  xlabel={接管时已确认前缀 $k$}, ylabel={额外执行单元数 $R$},",
            r"  xmin=0, xmax=50, ymin=0,",
            r"  legend pos=north west,",
            r"  legend style={font=\scriptsize},",
            r"  tick label style={font=\scriptsize},",
            r"  label style={font=\scriptsize},",
            r"]",
        ]
        for mode, label in (
            ("checkpoint", "checkpoint"),
            ("restart", "restart"),
        ):
            points = " ".join(
                f"({x},{y:.1f})" for x, y in coords[mode]
            )
            style = "mark=*,thick" if mode == "checkpoint" else "mark=square*,thick"
            plot.append(
                rf"\addplot[{style}] coordinates {{{points}}};"
            )
            plot.append(rf"\addlegendentry{{{label}}}")
        plot.extend([r"\end{axis}", r"\end{tikzpicture}"])
        (generated / "e2_redo.tex").write_text(
            "\n".join(plot) + "\n", encoding="utf-8"
        )

        rows = []
        for mode, label in (
            ("checkpoint", "checkpoint"),
            ("restart", "restart"),
        ):
            for kill in sorted({key[1] for key in e2_groups if key[0] == mode}):
                group = e2_groups[(mode, kill)]
                rows.append(
                    "%s & %s & %s & %s & %s \\\\"
                    % (
                        label,
                        fmt(med([
                            run["target"]["last_done_at_takeover"]
                            for run in group
                        ])),
                        fmt(med([run["target"]["redo_units"] for run in group])),
                        fmt(med([run["target"]["T_takeover_ms"] for run in group])),
                        fmt(med([run["target"]["T_target_complete_ms"] for run in group])),
                    )
                )
        (generated / "e2_rows.tex").write_text(
            "\n".join(rows) + "\n", encoding="utf-8"
        )

    if e3_groups:
        coords = []
        lower = []
        upper = []
        for ttl, group in sorted(e3_groups.items()):
            takeover = med(
                [run["target"]["T_takeover_ms"] for run in group]
            )
            coords.append((ttl, takeover))
            lower.append((ttl, 2.0 * ttl / 3.0))
            upper.append((ttl, float(ttl)))
        plot = [
            r"\begin{tikzpicture}",
            r"\begin{axis}[",
            r"  width=\columnwidth, height=4.2cm,",
            r"  xlabel={租约长度 TTL/ms}, ylabel={接管时延/ms},",
            r"  xmin=800, xmax=5200, ymin=500,",
            r"  legend pos=north west,",
            r"  legend style={font=\scriptsize},",
            r"  tick label style={font=\scriptsize},",
            r"  label style={font=\scriptsize},",
            r"]",
            r"\addplot[dashed,gray] coordinates {"
            + " ".join(f"({x},{y:.0f})" for x, y in lower)
            + r"};",
            r"\addlegendentry{$2$TTL$/3$}",
            r"\addplot[dashed,gray] coordinates {"
            + " ".join(f"({x},{y:.0f})" for x, y in upper)
            + r"};",
            r"\addlegendentry{TTL}",
            r"\addplot[mark=*,thick] coordinates {"
            + " ".join(f"({x},{y:.0f})" for x, y in coords)
            + r"};",
            r"\addlegendentry{实测}",
            r"\end{axis}",
            r"\end{tikzpicture}",
        ]
        (generated / "e3_takeover.tex").write_text(
            "\n".join(plot) + "\n", encoding="utf-8"
        )

        rows = []
        for ttl, group in sorted(e3_groups.items()):
            rows.append(
                "%d & %s & %s & %d/%d \\\\"
                % (
                    ttl,
                    fmt(med([run["target"]["T_takeover_ms"] for run in group])),
                    fmt(med([run["target"]["T_resume_ms"] for run in group])),
                    sum(1 for run in group if run.get("ok")),
                    len(group),
                )
            )
        (generated / "e3_rows.tex").write_text(
            "\n".join(rows) + "\n", encoding="utf-8"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
