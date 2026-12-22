#!/bin/bash
# GPU benchmark window for quants and the MoE expert cache. Runs as dev.
#   window_bench.sh wait   blocks until every quant download is verified
#   window_bench.sh run    needs sidekick.service stopped; benchmarks, then reloads the live model
set -u
Q=/home/dev/.swarm/quant; W=/home/dev/.swarm/wt/bench-main; OUT=/home/dev/agent/.amp/in/bench/quant
LOG=$Q/logs/window.log; mkdir -p "$OUT"
QUANTS="IQ4_XS Q3_K_M IQ3_XXS"
say() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$LOG"; }

if [ "${1:-}" = wait ]; then
    for q in $QUANTS; do
        until [ -f "$Q/quants/google_gemma-4-26B-A4B-it-$q.gguf.ok" ]; do
            grep -q "BAD sha.*$q" "$Q/logs/fetch.log" 2>/dev/null && { say "download of $q failed its checksum"; break; }
            sleep 60
        done
    done
    # The import watcher holds port 11436 until its last import finishes.
    while pgrep -f "import_watch[.]sh" >/dev/null; do sleep 30; done
    say "downloads and imports done"; exit 0
fi

# The caller stops sidekick.service and ollama.service first; the gateway won't unload the live model.
used=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -1)
say "GPU memory in use before benchmarks: ${used} MiB"
if [ "$used" -gt 1024 ]; then say "GPU is not free; is ollama.service still running? Stopping."; exit 1; fi

private() { OLLAMA_HOST=127.0.0.1:11436 OLLAMA_MODELS=$Q/ollama-models OLLAMA_KEEP_ALIVE=-1 "$@"; }
private /opt/ollama/bin/ollama serve >> "$Q/logs/private-ollama.log" 2>&1 &
serve=$!
sleep 8

for q in $QUANTS; do
    f=$Q/quants/google_gemma-4-26B-A4B-it-$q.gguf
    [ -f "$f.ok" ] || { say "skip $q: not downloaded"; continue; }
    name="gemma4q:${q,,}"
    private /opt/ollama/bin/ollama list | grep -q "^$name" || bash "$Q/scripts/import_quant.sh" "$f" "$name" >> "$LOG" 2>&1
    say "benchmark $name"
    (cd "$W" && OLLAMA_URL=http://127.0.0.1:11436 MODEL="$name" bash scripts/e2e.sh --tz America/Denver \
        --report "tests/e2e/quant-$q.json" > "$OUT/quant-$q.log" 2>&1; mv "tests/e2e/quant-$q.json" "$OUT/" 2>/dev/null)
    say "$q: $(grep '^SCORE' "$OUT/quant-$q.log")"
    private /opt/ollama/bin/ollama stop "$name" 2>/dev/null
done
kill "$serve"; wait "$serve" 2>/dev/null

# Flash attention with an 8-bit KV cache against the default, same quant, nothing else running.
speed() {
    python3 -I - "$1" "$2" >> "$LOG" 2>&1 <<'EOF'
import json, sys, time, urllib.request
corpus = json.load(open("/home/dev/agent/tests/e2e/corpus/inbox.json"))
rates = []
for m in corpus[:10]:
    body = {"model": sys.argv[1], "stream": False, "think": False, "keep_alive": -1,
            "messages": [{"role": "system", "content": "Summarize the email in one sentence, then give a category: urgent, needs_reply, fyi or low."},
                         {"role": "user", "content": (m.get("subject", "") + "\n" + str(m.get("body", "")))[:1500]}],
            "options": {"num_predict": 120, "temperature": 0, "num_ctx": 16384}}
    r = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:11436/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=600))
    rates.append((r["prompt_eval_count"] / (r["prompt_eval_duration"] / 1e9), r["eval_count"] / (r["eval_duration"] / 1e9)))
pp = sorted(x[0] for x in rates[1:])[len(rates) // 2 - 1]; tg = sorted(x[1] for x in rates[1:])[len(rates) // 2 - 1]
print(time.strftime("%H:%M:%S"), f"{sys.argv[2]}: prompt {pp:.1f} tok/s, generation {tg:.1f} tok/s (medians of 9 after a warm-up)")
EOF
}
if [ -f "$Q/quants/google_gemma-4-26B-A4B-it-IQ4_XS.gguf.ok" ]; then
    for fa in 0 1; do
        if [ "$fa" = 1 ]; then kv=q8_0; else kv=f16; fi
        OLLAMA_FLASH_ATTENTION=$fa OLLAMA_KV_CACHE_TYPE=$kv private /opt/ollama/bin/ollama serve >> "$Q/logs/private-ollama.log" 2>&1 &
        serve=$!; sleep 8
        speed gemma4q:iq4_xs "IQ4_XS flash_attention=$fa kv=$kv"
        kill "$serve"; wait "$serve" 2>/dev/null
    done
fi

# MoE expert cache: raw speed of IQ4_XS with experts on the CPU, with and without a VRAM cache of hot experts.
srv=$Q/llama.cpp/build-cuda/bin/llama-server
f=$Q/quants/google_gemma-4-26B-A4B-it-IQ4_XS.gguf
if [ -x "$srv" ] && [ -f "$f.ok" ]; then
    for cache in 0 512 1024; do
        extra=(); [ "$cache" -gt 0 ] && extra=(--moe-cache-mib "$cache")
        LLAMA_MOE_CACHE_TRACE=$OUT/route-$cache.mct "$srv" -m "$f" -ngl 99 -cmoe "${extra[@]}" -c 8192 -t 8 \
            --host 127.0.0.1 --port 8090 > "$OUT/llama-server-$cache.log" 2>&1 &
        pid=$!
        for i in $(seq 1 120); do curl -s -m 2 127.0.0.1:8090/health | grep -q ok && break; sleep 2; done
        python3 -I - "$cache" >> "$LOG" 2>&1 <<'EOF'
import json, sys, time, urllib.request
corpus = json.load(open("/home/dev/agent/tests/e2e/corpus/inbox.json"))
rates = []
for m in corpus[:10]:
    body = {"messages": [{"role": "system", "content": "Summarize the email in one sentence, then give a category: urgent, needs_reply, fyi or low."},
                         {"role": "user", "content": (m.get("subject", "") + "\n" + str(m.get("body", "")))[:1500]}],
            "max_tokens": 120, "temperature": 0}
    r = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8090/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=600))
    t = r.get("timings", {})
    rates.append((t.get("prompt_per_second", 0), t.get("predicted_per_second", 0)))
pp = sorted(x[0] for x in rates)[len(rates) // 2]; tg = sorted(x[1] for x in rates)[len(rates) // 2]
print(time.strftime("%H:%M:%S"), f"moe-cache {sys.argv[1]} MiB: prompt {pp:.1f} tok/s, generation {tg:.1f} tok/s (medians of 10)")
EOF
        kill "$pid"; wait "$pid" 2>/dev/null
    done
else
    say "skip expert cache: CUDA llama-server or IQ4_XS missing"
fi

say "window done"
