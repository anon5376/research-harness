# GPT Pro jobs in ChatGPT, through an MCP tunnel

Give a `gpt-chat` job to GPT Pro without copying the brief around. You still open ChatGPT and pick the model
yourself. GPT Pro then reads the job and the repo through `rh mcp`, and on plans that allow it, hands its answer
straight back.

```
ChatGPT (GPT Pro) ──MCP──▶ OpenAI tunnel ◀──polls── tunnel-client (this Mac) ──stdio──▶ rh mcp ──▶ ledger + repo
```

No public port is opened. `tunnel-client` makes outbound HTTPS calls to OpenAI, starts `rh mcp` as a child process,
and serves its health check on a random loopback port only.
([OpenAI: Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels))

## What GPT Pro can do

| tool | what it does | kind |
|---|---|---|
| `list_jobs` | GPT Pro jobs waiting for an answer (first 200) | read |
| `get_job` | one waiting job's model, input paths and up to 200,000 characters of its prompt | read |
| `list_files` | the repo's files as committed at `HEAD`, up to 2,000 paths per call | read |
| `read_file` | one committed UTF-8 file, in 200,000-character pages | read |
| `submit_reply` | saves the answer and marks the job `done` without an acceptance check | write |

The server reads regular files from Git at `HEAD`, including any sensitive files tracked there. It skips symlinks and submodules. Review that commit before connecting the plugin.

**Plans:** on ChatGPT Pro, custom MCP servers get read tools only, so `submit_reply` isn't offered. GPT Pro writes
the answer in the chat and you paste it back with `rh chat reply <job> <file>` (or the app's reply box). On
Business, Enterprise and Edu it works, and ChatGPT asks before running it.
([OpenAI help](https://help.openai.com/en/articles/12584461))

## Setup (once)

1. **Install tunnel-client.** Get `tunnel-client-runtime-<version>-darwin-arm64.zip` from
   [openai/tunnel-client releases](https://github.com/openai/tunnel-client/releases/latest), check it against
   `SHA256SUMS.txt`, and put the `tunnel-client-runtime` binary at `~/.local/bin/tunnel-client`.
2. **Create a tunnel** at [Platform → Settings → Tunnels](https://platform.openai.com/settings/organization/tunnels).
   That needs Tunnels **Read** and **Manage** on your Platform organization. Associate the tunnel with your ChatGPT
   workspace as well as the Platform organization, or ChatGPT won't list it. Then run:
   ```bash
   bin/rh config set mcp.tunnel_id tunnel_<the rest of its id>
   ```
3. **Create a Restricted API key** at [Platform → API keys](https://platform.openai.com/settings/organization/api-keys)
   with only **Tunnels: Read** and **Tunnels: Use**. Leave model endpoints disabled for this key.
   Copy it, then save it alone in a file only you can read. The `umask` makes a new file private before the key is
   written, and the `mv` replaces any older key file rather than writing into it with its old permissions:
   ```bash
   H="${RH_HOME:-$HOME/.research-harness}"; (umask 077 && mkdir -p "$H/secrets" && pbpaste > "$H/secrets/.key.new" && mv -f "$H/secrets/.key.new" "$H/secrets/openai-tunnel.key")
   ```
4. **Start the tunnel** and leave it running:
   ```bash
   bin/rh mcp --tunnel
   ```
   The harness passes the key by file reference, removes inherited tunnel settings including `OPENAI_API_KEY`,
   and sets the OpenAI endpoint and raw HTTP logging flag explicitly.
   The log is `tunnel.log` in your harness home.
5. **Add it in ChatGPT:** [Plugins](https://chatgpt.com/plugins) → **+** → **Add custom MCP server** → name it
   `research-harness` → Connection **Tunnel** → pick your tunnel → Authentication **No authentication** → tick
   **I understand and want to continue** → **Create as a plugin**. Then find it under your plugins and
   **install** it. Picking the tunnel here needs Tunnels **Read** and **Use**.

## Use

In a new ChatGPT chat, pick GPT Pro, type `@research-harness` and ask: *take job `<id>`*, or *what jobs are
waiting?* GPT Pro reads the brief, opens the files it needs and writes the answer. On Pro, paste the answer back
with `rh chat reply`.

## Limits worth knowing

- The harness refuses files over 8 MiB and incoming MCP messages over 4 MiB. A submitted answer can contain up to 1,000,000 characters within that message limit.
- Anyone with plugin access can read the files and waiting briefs it exposes. With write tools enabled, they can also submit replies. Keep the plugin private to you.
