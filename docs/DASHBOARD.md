# Hausvogt model dashboard

On the server, run `./scripts/dashboard/run.sh` from the repo as `dev`. The launcher starts a background process on `127.0.0.1:8765` and writes its PID and log under `~/.cache/hausvogt-dashboard/`. Running the launcher again prints the same PID while that process is running.

On your laptop, replace `<server>` with the server's SSH hostname or address and keep the tunnel open.

```sh
ssh -N -L 8765:127.0.0.1:8765 dev@<server>
```

Open [http://localhost:8765](http://localhost:8765). The page refreshes every five seconds. Use the time selector to view 15 minutes, 1 hour, 6 hours, or 24 hours. Chart times are shown in your laptop's local time.

| Chart | Reading |
| --- | --- |
| Generation speed and prompt processing | Tokens per second for each Ollama task, with median and 90th percentile for the selected range. |
| Prompt cache | The first cached-token count and total prompt tokens per task. The split compares logged full reprocessing with cache reuse among requests with a cache decision. |
| Draft acceptance and mean accepted draft length | Percentage of draft tokens accepted and average accepted length in tokens for requests with speculative decoding metrics. |
| Request and turn latency | Ollama HTTP duration for each `POST /api/chat` and the Hausvogt total for each chat turn. |
| GPU | VRAM used and total, utilization, temperature, power and SM clock. The dashboard samples every two seconds while it runs and displays a subset of samples in longer views. |
| Service RAM and Ollama tuning | Current and peak service memory, memory limits, and the output of the installed tuning helper's status command when available. |

On startup, the dashboard backfills up to 24 hours of Ollama and Hausvogt timing metrics from the journal. If `dev` loses journal access, it polls the installed `hausvogt-tune metrics` command via passwordless sudo every ten seconds. Install the updated helper through the normal Hausvogt deployment before relying on that fallback. Journal history and GPU samples stay in memory, and GPU history starts fresh when the dashboard restarts.

To stop it on the server, run `kill "$(cat ~/.cache/hausvogt-dashboard/dashboard.pid)"`.
