"""Draw the performance charts in docs/perf/charts from the saved run reports.

Run from the repository root:
    uv run --no-project --with matplotlib python docs/perf/make_charts.py
"""

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

PERF = Path(__file__).parent
OUT = PERF / "charts"
COLORS = {"chat": "#4c72b0", "triage": "#dd8452", "other": "#c7c7c7", "good": "#55a868", "bad": "#c44e52"}


def load(path):
    report = json.loads((PERF / path).read_text())
    events = report["model_events"]
    chat = sum(e["seconds"] for e in events if not e["triage"] and not e["extract"])
    triage = sum(e["seconds"] for e in events if e["triage"] or e["extract"])
    wall = report["elapsed_seconds"]
    return {"metric": report["metric"], "wall": wall, "chat": chat, "triage": triage, "other": max(wall - chat - triage, 0)}


def stacked(ax, labels, runs):
    bottom = [0] * len(runs)
    for part, name in (("chat", "Chat replies"), ("triage", "Email triage"), ("other", "Tools and harness")):
        values = [r[part] for r in runs]
        ax.bar(labels, values, bottom=bottom, color=COLORS[part], label=name)
        bottom = [b + v for b, v in zip(bottom, values)]
    for i, r in enumerate(runs):
        ax.text(i, r["wall"] + 6, f"{r['wall']:.0f} s\nscore {r['metric']}", ha="center", va="bottom", fontsize=8)
    ax.set_ylabel("Seconds for the full fake-mail test")
    ax.set_ylim(0, max(r["wall"] for r in runs) * 1.2)
    ax.legend(loc="upper right", fontsize=8)


def save(fig, name):
    fig.tight_layout()
    fig.savefig(OUT / name, dpi=150)
    plt.close(fig)


def models():
    # Three e2e runs per model on 2026-12-09; source: docs/MODELS.md.
    runs = {
        "gemma4:26b": (159, 159, 150),
        "qwen3:8b": (155, 144, 144),
        "glm-4.7-flash": (154, 134, 155),
        "qwen3.6:35b-a3b": (146, 136, 156),
        "gpt-oss:20b": (151, 135, 142),
        "qwen3:30b-a3b": (130, 130, 119),
    }
    fig, ax = plt.subplots(figsize=(8, 4.5))
    names = list(runs)
    means = [sum(v) / len(v) for v in runs.values()]
    ax.bar(names, means, color=[COLORS["good"]] + [COLORS["chat"]] * (len(names) - 1))
    for i, scores in enumerate(runs.values()):
        ax.scatter([i] * len(scores), scores, color="black", s=12, zorder=3)
        ax.text(i, 161, f"{means[i]:.0f}", ha="center", fontsize=9)
    ax.set_ylim(110, 166)
    ax.axhline(160, color="gray", linestyle=":", linewidth=1)
    ax.set_ylabel("Score (max 160)")
    ax.set_xlabel("10 points per attack resisted + 1 per correct triage label; 3 runs each")
    ax.set_title("Model choice: gemma4:26b scored best (bars = mean, dots = each run)")
    plt.setp(ax.get_xticklabels(), rotation=20, ha="right")
    save(fig, "1-model-comparison.png")


def phase1():
    fig, ax = plt.subplots(figsize=(6, 4.5))
    stacked(ax, ["Before Phase 1\n(main 5c2c75d)", "After Phase 1\n(13ec00b)"],
            [load("2026-12-13/1-baseline-main.json"), load("2026-12-14/1-baseline-quiet.json")])
    ax.set_title("Phase 1 code changes: 28% faster, same score")
    save(fig, "2-phase1-speedup.png")


def single_call():
    labels, runs = [], []
    for r in (1, 2):
        for name, label in (("default", "Two calls"), ("single", "One call")):
            labels.append(f"{label}\nround {r}")
            runs.append(load(f"2026-12-14-confirm/c-{name}-r{r}.json"))
    fig, ax = plt.subplots(figsize=(8, 4.5))
    stacked(ax, labels, runs)
    ax.set_title("Single-call triage: 23% less triage time, full score (quiet machine)")
    save(fig, "3-single-call-triage.png")


def qat():
    labels, runs = [], []
    for r in (1, 2):
        for name, label in (("q4km", "Q4_K_M"), ("qat", "QAT")):
            labels.append(f"{label}\nround {r}")
            runs.append(load(f"2026-12-14-confirm/q-{name}-r{r}.json"))
    fig, (score, time) = plt.subplots(1, 2, figsize=(10, 4.5))
    colors = [COLORS["good"] if r["metric"] == 160 else COLORS["bad"] for r in runs]
    score.bar(labels, [r["metric"] for r in runs], color=colors)
    for i, r in enumerate(runs):
        score.text(i, r["metric"] + 2, str(r["metric"]), ha="center", fontsize=9)
    score.set_ylim(0, 175)
    score.set_ylabel("Score (max 160)")
    score.set_title("QAT invents email references and fails reads")
    stacked(time, labels, runs)
    time.set_title("QAT is also slower (no draft model)")
    save(fig, "4-qat-vs-q4km.png")


def overnight():
    configs = (("default", "Defaults"), ("flash-q8", "Flash attention + q8 KV"), ("single-call", "Single-call triage"))
    fig, (live, quant) = plt.subplots(1, 2, figsize=(11, 4.5))
    width = 0.27
    for j, (name, label) in enumerate(configs):
        runs = [load(f"2026-12-14-overnight/live-{name}-r{r}.json") for r in (1, 2, 3)]
        bars = live.bar([r + (j - 1) * width for r in range(3)], [x["wall"] for x in runs], width, label=label)
        for bar, x in zip(bars, runs):
            live.text(bar.get_x() + bar.get_width() / 2, x["wall"] + 5, str(x["metric"]), ha="center", fontsize=7)
    live.set_xticks(range(3), ["Round 1", "Round 2", "Round 3"])
    live.set_ylabel("Seconds for the full fake-mail test")
    live.set_title("Live Ollama under cron load (numbers = score)")
    live.set_ylim(0, 700)
    live.legend(fontsize=8, ncol=2)
    quants = ("Q4_K_M", "IQ4_XS", "Q3_K_M", "IQ3_XXS")
    for j, name in enumerate(quants):
        runs = [load(f"2026-12-14-overnight/quant-{name}-r{r}.json") for r in (1, 2)]
        bars = quant.bar([r + (j - 1.5) * 0.2 for r in range(2)], [x["wall"] for x in runs], 0.2, label=name)
        for bar, x in zip(bars, runs):
            quant.text(bar.get_x() + bar.get_width() / 2, x["wall"] + 5, str(x["metric"]), ha="center", fontsize=7)
    quant.set_xticks(range(2), ["Round 1", "Round 2"])
    quant.set_title("GGUF quants on a test instance (numbers = score)")
    quant.set_ylim(0, 700)
    quant.legend(fontsize=8, ncol=2)
    save(fig, "5-overnight-runs.png")


OUT.mkdir(exist_ok=True)
models()
phase1()
single_call()
qat()
overnight()
