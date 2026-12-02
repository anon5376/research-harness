<div align="center">

# research-harness

**hand your research and coding jobs to AI agents, then actually check what came back.**

[![release](https://img.shields.io/github/v/release/anon5376/research-harness?style=flat-square&color=3b5bdb&label=release)](https://github.com/anon5376/research-harness/releases/latest)
![python](https://img.shields.io/badge/python-3.11%2B-3b5bdb?style=flat-square)
![deps](https://img.shields.io/badge/dependencies-none-3b5bdb?style=flat-square)
![platforms](https://img.shields.io/badge/macOS%20·%20Linux%20·%20Windows-1f2433?style=flat-square)

<img src="docs/img/new-job.png" alt="The New job screen: a composer under the research-harness title" width="860">

</div>

---

## what's this

I run a lot of agents: Codex in the cloud, Claude and Devin on my Mac, GPT Pro in the browser. Keeping track of who did what, and whether it actually worked, got messy fast. So I built this.

The harness records a receipt when a job ends. Local jobs need a successful command. Cloud jobs validate the collected diff and `RESULT.json`. On either route, an optional `accept` check must pass locally for the job to be done. Saving a GPT Pro reply marks its job done.

The browser app and CLI use Python's standard library and share a SQLite database. Desktop packaging adds PyInstaller and pywebview.

## get it

**Mac app:** check [releases](https://github.com/anon5376/research-harness/releases/latest) for a `.dmg`. If available, mount it and copy the app to Applications.

See the [desktop build checks and limits](docs/releases/v1.0.0.md#desktop-packages) for signing, smoke coverage and bundled files.

**From source** (any OS, Python 3.11+):

```bash
git clone https://github.com/anon5376/research-harness
cd research-harness
bin/rh serve    # opens the app on 127.0.0.1, token-protected
```

On Windows, run `python -I bin/rh serve` (and `python -I bin/rh ...` for every command below).

## what it does

- **local coding jobs.** Pick Codex, Claude or Devin. The harness runs it in a temporary clone and saves its answer and any `changes.patch` it produces.
- **`/swarm`.** Type `/swarm` before a brief to queue runs for several models. The judge reviews finished work and can pick or combine changes. The default models are Devin SWE-2 Max and Flash High.
- **cloud jobs.** Collect the patch through the Codex CLI or hand it in with `rh cloud harvest`. `rh land` can commit a done job's collected changes to a local `cloud/<job>` branch.
- **GPT Pro chats.** For questions that need GPT Pro on the web. No API: copy the prompt, ask ChatGPT, paste the reply back. Or let GPT Pro read the job and your committed code itself through OpenAI's MCP tunnel with `rh mcp --tunnel`; on the Pro plan you still paste its answer back ([setup](docs/gpt-pro-mcp.md)).
- **one supervisor, one ledger.** The supervisor schedules jobs and applies stops and pauses. The ledger records jobs, events and receipts. `rh status` summarizes current and recent work.
- **clear endings.** Finished jobs have a receipt and one of these states: `done`, `failed`, `blocked`, `capacity`, `truncated`, `aborted`, `no_result` or `cancelled`.
- **an inbox for you.** `rh inbox` shows operator steps, refusals and decisions the harness recorded.
- **it improves itself.** `rh improve` queues one agent job per round. A patch goes on a local `improve/<job>` branch after it passes the tests and privacy scan.

<div align="center">
<img src="docs/img/swarm.png" alt="A finished swarm: two runs, SWE-2 Max and SWE-2 Flash, with the judge's pick marked Kept and its reasoning below" width="860">
<br><sub>a swarm after the judge picked its run</sub>
</div>

## commands and costs

Job preflight looks for operator-only actions such as pushing, publishing or purchasing in the brief, local command and acceptance check. It puts matches in the inbox. The matcher checks text, so commands and agents still run with the permissions available to them.

Hooks in `$RH_HOME/hooks.toml` run configured commands on your machine. API models on the Chat page and the default Fusion model for `rh improve` can incur charges. Codex cloud jobs send the brief and use the configured repository and cloud account capacity.

## cli cheat sheet

```bash
bin/rh serve                     # open the dashboard and start its supervisor loop
bin/rh job add jobs/probe.toml   # add a job (a TOML contract); preflight checks it on the next tick
bin/rh job show <job>             # job, receipt and first 200 events
bin/rh status                    # current and recent jobs, stops, unavailable routes and inbox
bin/rh inbox                     # stuff only you can do
bin/rh job cancel <job> --reason TEXT   # record cancellation for an unstarted or stalled job
bin/rh job kill <job> --reason TEXT     # request local termination and record cancellation
bin/rh supervise                 # the check loop on its own, one per $RH_HOME
bin/rh land <job>                # commit a done cloud job's diff on branch cloud/<job> (never pushes)
bin/rh chat reply <job> <file>   # paste ChatGPT's reply into a GPT Pro job
bin/rh mcp --tunnel              # let GPT Pro in ChatGPT read jobs and committed files (docs/gpt-pro-mcp.md)
bin/rh improve                   # let an agent improve this repo, kept on local branches
bin/rh lease run --what build -- make   # heavy local steps take turns
bin/rh doctor                    # report health, even when some setup is missing
```

End a still-running task separately after `job cancel`. A `job kill` receipt records the attempt. Check the process separately if you need to confirm it exited.

A cloud job with an acceptance check looks like this:

```toml
id = "lit-scan-01"
kind = "codex-cloud"
brief = """Collect the five most cited reviews on the topic into runs/lit-scan-01/reviews.md."""
needs = ["net"]                 # checked against caps.toml before launch
accept = "test -s runs/lit-scan-01/reviews.md"   # runs on your machine
[model]
requested = "gpt-6.1-sol"       # has to be allowed by policy.toml
speed = "standard"
```

<details>
<summary><b>the nerdy details</b></summary>

<br>

- **Supervisor.** One check loop per `$RH_HOME`: either `rh supervise` or the app's own loop while `rh serve` runs, whichever holds `supervisor.lock`. If the app holds it, `rh supervise` exits with an error. If `rh supervise` holds it, the app says so and takes over within 5 s of it stopping. A stop belongs to whoever set it, and only that owner lifts it.
- **Cloud pacing.** The supervisor's own cloud launches stay at least 60 s apart and at most 20 an hour (`min_gap_s` and `max_per_hour` under `[cloud]`). Tasks attached with `rh cloud attach` count toward both. A manual `rh cloud handoff` skips them, and so does launching from the web composer.
- **Waking up.** Under `rh supervise`, a ledger write from another process or `touch "$RH_HOME/wake"` ends the wait early. In the app, the loop checks faster after dashboard actions or while local work is active.
- **Timeouts.** A polled job still running past its timeout can become `stalled` without a receipt. The supervisor keeps polling it. Paused jobs skip the stall check.
- **Goals.** `rh goal add` expands a goal into role-based jobs. The goal's acceptance card goes on the last job.
- **Codex cloud.** Cloud jobs launch with `codex cloud exec`, which only works with an environment the codex CLI lists. Until it lists `cloud.env_id`, cloud jobs wait and the inbox says so. By hand: `rh cloud handoff <job>`, `rh cloud prompt <job>`, then `rh cloud attach` and `rh cloud harvest`.
- **Devin API.** With `devin.org_id` and `DEVIN_API_KEY` set, `rh doctor` probes the Devin v3 API. Devin coding jobs use the local coding agent.
- **Windows.** The lock is a file handle that blocks write and delete sharing. Load and memory pressure are approximated, so the lease's numbers are close to the POSIX ones but not identical.

</details>

## skills

`skills/` has agent skills that work without the harness. Copy a folder into your agent's skills directory.

| skill | what it's for |
|---|---|
| `codex-cloud-loop` | Codex cloud tasks as workers, from environment setup to an accepted patch |
| `claude-worker-loop` | Claude Code workers, from brief to accepted result |
| `unlazy` | acceptance gates for long unattended builds |

## where it's at

- Run `python -I tests/run.py` to check your source checkout. [CI](.github/workflows/ci.yml) runs the suite on macOS, Linux and Windows.
- Read the [v1.0.0 release draft](docs/releases/v1.0.0.md) and [desktop plan](briefs/M7-desktop-plan.md).
- No licence file yet.
- Want the why and the architecture? [DESIGN.md](DESIGN.md).
