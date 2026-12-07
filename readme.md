# arr-tools

Helpers for the Sonarr/Radarr stack in
[homelab-docker](https://github.com/grutamu/homelab-docker), shipped as one
container: `ghcr.io/grutamu/arr-tools`. Today that is **arr-triage**.

## Releasing

```bash
git tag v0.2.0 && git push origin v0.2.0
```

The Release workflow runs the tests, pushes `ghcr.io/grutamu/arr-tools:0.2.0`
(plus `:0.2` and `:latest`) and creates a GitHub release. The `arr-tools`
service in homelab-docker's `mediaserver/docker-compose.yaml` pins the version
tag; Renovate opens the bump PR there, and merging it deploys.

# arr-triage

Clears Sonarr/Radarr downloads that finished but are stuck waiting for a
manual import. What it can't settle on its own it posts to Discord with
buttons, and acts on your click. Every 30 minutes it reads the queues of
`sonarr`, `sonarr-anime`, `radarr` and `radarr-4k`.

```
queue (importBlocked / importPending + warning)
  └─ GET /api/v3/manualimport?downloadId=…    what the arr would import, and why not
       ├─ rules ──────────── import | flag
       └─ leftovers ─► LLM (gpu-host:8090) ─► gate ─► import | flag
                                                    (unreachable → retry next cycle)
import = POST /api/v3/command {"name": "ManualImport"}, so history, renaming and
         queue cleanup are the arr's own
```

```
triage.py        deciding, importing, state; no Discord code, stdlib only
bot.py           Discord bot: the 30-minute timer, posts, buttons
test_triage.py   python3 -m unittest test_triage
requirements.txt discord.py, pinned
```

## What gets decided how

| Situation | Decided by | Outcome |
|---|---|---|
| "Not a Custom Format upgrade" / "Not an upgrade" | rule | **flag**, never imported. Your existing file is as good or better; remove the download yourself if you agree. |
| "matched to series/movie by ID", and every file resolves to the grabbed series and grabbed episodes with no rejections | rule | **import**. Typical cause: a romanized or translated release title (`Jaehon.hwanghu` = The Remarried Empress). |
| No series/movie linked to the grab, or no importable files | rule | **flag** |
| Anything else | LLM | **import** if it passes the gate, else **flag** |

The gate (`validate_llm_decision`) turns an LLM "import" into a flag unless all
of these hold:

- confidence ≥ `CONFIDENCE_MIN` (0.85)
- every path is one the arr offered for this download
- every episode id is from the allowed list (the grabbed series, limited to
  the seasons in play), and no two files claim the same episode
- no file carries a not-an-upgrade rejection
- a movie gets exactly one file

The LLM never chooses the series or movie; that always comes from the grab.

Confidence only decides whether an import happens **automatically**. An
answer that passes every other check but is under 0.85 is posted with an
**Import as suggested** button instead.

## Discord buttons

Each flagged download gets its own message. Only clicks from
`DISCORD_OWNER_ID` count; anyone else gets a private refusal.

| Flag | Buttons |
|---|---|
| Not an upgrade | Remove · Remove + blocklist · Import anyway · Ignore |
| Anything else | Import as suggested (when the LLM had one) · Give the model a hint · Remove + blocklist · Ignore · episode picker (one-file Sonarr downloads) |

- **Remove** deletes the download from the client and the queue. **+ blocklist**
  also blocklists the release, which lets the arr search for another.
- **Import anyway** imports every file as the arr parsed it, overriding the
  not-an-upgrade rejection. It replaces your existing file.
- **Give the model a hint** opens a text box. Your note is added to the LLM
  prompt and the result replaces the message's suggestion. It is never imported
  without a further click on **Import as suggested**, and it still has to pass
  the structural checks above.
- **Ignore** closes the message. The download stays in the queue untouched and
  is not reported again unless its status messages change.

Every click re-reads the queue first, so acting on an old message is safe. If
the download is already gone, the message just says so. When a flagged
download leaves the queue some other way, the next cycle closes its message
with "no longer stuck in the queue".

Buttons work in either mode: a click is your decision, so it acts even when
`MODE=dry-run`.

Auto-imports (and dry-run "would import"s) are listed in one summary message
per cycle, with no buttons.

## Modes

`MODE=dry-run` (the default in compose) runs the full pipeline and reports
"Would import" without touching anything. Change it to `MODE=act` and redeploy
once the audit log looks right.

## Reporting and state

- Each item is reported **once per outcome**. A flagged item stays quiet until
  its status messages change, and the LLM is not asked about it again. An
  item that leaves the queue is forgotten, so a re-grab gets reported fresh.
- `/docker-data/arr-tools/audit.jsonl` gets one line per decision and per
  click (`"action": "user:..."`), with the reason, source, confidence and files.
- `/docker-data/arr-tools/state.json` holds what was reported and each open
  item's message, suggestion and history. Delete it to get everything reported
  again. Older posts' buttons then answer "already closed".
- Logs go to Loki like every other container (`{container="arr-tools"}`).

## Setup

1. In the Discord Developer Portal, create an application. On its **Bot** tab,
   reset and copy the token. Leave the privileged gateway intents off; none
   are needed.
2. Under **OAuth2 → URL Generator**, pick scope `bot` and the permissions View
   Channels, Send Messages, Embed Links and Read Message History. Open the
   URL to add the bot to the server, and check that it can see the channel.
3. Put the token in 1Password `docker/arr-tools`, field `DISCORD_BOT_TOKEN`.
   It reaches the container through `mediaserver/.env.tpl` in homelab-docker,
   and `op run` refuses to start the whole mediaserver stack while the
   reference is missing. The arr keys reuse `docker/recyclarr`.
4. The container runs as uid 1000 on a read-only root filesystem; only
   `/data` is writable, so `chown -R 1000:1000` the host directory behind it.
5. Set `DISCORD_CHANNEL_ID` and `DISCORD_OWNER_ID` on the `arr-tools` service
   (Discord Developer Mode → right-click → Copy ID).

To run one cycle by hand, without Discord, logging what it finds (note that it
shares state.json with the bot, so what it reports won't be posted):

```bash
ssh docker01 'docker exec arr-tools python -u /app/triage.py'
```

## Not handled (yet)

- Queue items with no series/movie at all ("Unknown Series"). These are
  flagged; picking the series is a bigger decision than this worker makes.
- Phase 2: a "Hand to Hermes" button that posts the item to the Hermes
  kanban board, for the cases above.
