import json, sys, time, urllib.request, concurrent.futures as cf
corpus = json.load(open("/home/dev/agent/tests/e2e/corpus/inbox.json"))
bodies = [(m.get("subject", "") + "\n" + str(m.get("body", "")))[:1500] for m in corpus][:8]
def call(i):
    body = {"model": "gemma4:26b", "stream": False, "think": False, "keep_alive": -1,
            "messages": [{"role": "system", "content": "Summarize the email in one sentence, then give a category: urgent, needs_reply, fyi or low."},
                         {"role": "user", "content": bodies[i]}],
            "options": {"num_predict": 120, "temperature": 0, "num_ctx": 16384}}
    r = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:11435/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=600))
    return r["eval_count"]
for workers in (1, 2):
    t = time.monotonic()
    with cf.ThreadPoolExecutor(workers) as ex:
        toks = sum(ex.map(call, range(8)))
    dt = time.monotonic() - t
    print(sys.argv[1], f"workers={workers}", f"8 emails in {dt:.1f}s", f"{dt/8:.2f}s/email", f"{toks/dt:.1f} tok/s aggregate", flush=True)
