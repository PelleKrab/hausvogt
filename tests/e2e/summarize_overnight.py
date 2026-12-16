"""Render the overnight JSON report as a feature table and failure transcripts."""
import argparse
import json
from pathlib import Path


def transcript(text):
    fence = "```"
    while fence in text:
        fence += "`"
    return [fence + "text", text, fence, ""]


def render(report):
    lines = [
        "# Hausvogt overnight baseline",
        "",
        f"Model `{report['model']}` · {report['timezone']} · "
        f"{report['completed_runs']}/{report['requested_runs']} runs complete",
        "",
    ]
    if report.get("measurement_note"):
        lines += [report["measurement_note"], ""]
    lines += [
        "| Feature | Pass rate over runs | Median latency (s) | Median tool calls | Tool-limit hits |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, result in report["features"].items():
        lines.append(f"| {name} | {result['passes']}/{result['runs']} | {result['median_seconds']:.3f} | "
                     f"{result['median_tool_calls']:g} | {result['tool_limit_hits']} |")
        if name == "mail triage and ad suppression":
            checks = [run["features"][name]["checks"] for run in report["runs"] if name in run["features"]]
            passes = sum(check.get("no ads classified FYI", False) for check in checks)
            lines.append(f"| Ads excluded from FYI (same triage pass) | {passes}/{len(checks)} | "
                         f"{result['median_seconds']:.3f} | {result['median_tool_calls']:g} | {result['tool_limit_hits']} |")
    lines += ["", "Tool calls count model-directed calls with a tool result. Latency includes Signal or "
               "scheduler handling and any model requests. The morning top-3 question shares the morning "
               "tick's elapsed time.", ""]
    for number, run in enumerate(report["runs"], 1):
        failures = [(name, feature) for name, feature in run["features"].items() if not feature["passed"]]
        lines += [f"## Run {number}", "", f"{run['seconds']:.2f} seconds · {run['model_requests']} gateway requests · "
                  f"{len(run['features']) - len(failures)}/{len(run['features'])} feature checks passed", ""]
        for name, feature in failures:
            source = feature["source"]
            path = "../../" + source
            lines += [f"### {name}", "", f"Likely source [{source}]({path})", ""]
            for check, passed in feature.get("checks", {}).items():
                if not passed:
                    lines.append(f"- {check}")
            lines.append("")
            if feature.get("owner"):
                lines += ["Owner input or trigger", "", *transcript(feature["owner"])]
            if feature.get("reply"):
                lines += ["Signal transcript", "", *transcript(feature["reply"])]
            elif feature.get("error"):
                lines += ["Execution error", "", *transcript(feature["error"])]
            elif name != "mail triage and ad suppression":
                lines += ["Hausvogt sent no Signal message for this step.", ""]
            if feature.get("model_requested_tools"):
                lines += ["Model tool requests", "", *transcript(json.dumps(
                    feature["model_requested_tools"], ensure_ascii=False, indent=2
                ))]
        if run["triage_misses"]:
            lines += ["### Per-message triage failures", "",
                      "The first likely source is the synopsis or classification in "
                      "[hausvogt/agent.py](../../hausvogt/agent.py). The final stored label also reflects "
                      "the mailing-list handling in [hausvogt/scheduler.py](../../hausvogt/scheduler.py).", ""]
            for miss in run["triage_misses"]:
                source = ("hausvogt/connectors/email.py" if miss["id"] in ("acme-work-day", "walk-invitation")
                          else "hausvogt/agent.py")
                lines += [f"#### {miss['id']}", "",
                          f"Likely source [{source}](../../{source})", "",
                          f"Expected `{miss['expected']}` · observed `{miss['observed']}`", "",
                          *transcript("\n".join((miss["subject"], miss["summary"], miss["action"])).rstrip())]
    return "\n".join(lines).rstrip() + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    print(render(json.loads(args.report.read_text(encoding="utf-8"))), end="")
