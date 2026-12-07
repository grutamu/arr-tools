# arr-triage

Clears Sonarr/Radarr downloads that finished but are stuck waiting for a
manual import, and posts to Discord what it did and what still needs a human.
Every 30 minutes it reads the queues of `sonarr`, `radarr` and `radarr-4k`.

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
triage.py        the whole worker, stdlib only
test_triage.py   python3 -m unittest test_triage   (from this directory)
.env.tpl         arr keys (shared with recyclarr) + the Discord webhook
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

## Modes

`MODE=dry-run` (the default in compose) runs the full pipeline and reports
"Would import" without touching anything. Change it to `MODE=act` and redeploy
once the audit log looks right.

## Reporting and state

- Each item is reported **once per outcome**. A flagged item stays quiet until
  its status messages change, and the LLM is not asked about it again. An
  item that leaves the queue is forgotten, so a re-grab gets reported fresh.
- `/docker-data/arr-triage/audit.jsonl` gets one line per decision: the
  messages, the action, the source (rule/llm), the confidence, the reason and
  the files.
- `/docker-data/arr-triage/state.json` is the dedup state. Delete it to get
  everything reported again.
- Logs go to Loki like every other container (`{container="arr-triage"}`).

## Setup

Before the first deploy, create the 1Password item `docker/arr-triage` with a
field `DISCORD_WEBHOOK_URL`. `op run` refuses to start the stack while the
reference is missing. The arr keys reuse `docker/recyclarr`.

To run one cycle by hand:

```bash
ssh docker01 'docker exec arr-triage python -u /app/triage.py --once'
```

## Not handled (yet)

- Queue items with no series/movie at all ("Unknown Series"). These are
  flagged; picking the series is a bigger decision than this worker makes.
- Removing or blocklisting downloads. Flags only; you remove them.
- Phase 2: hand flagged items to a Hermes `media` profile instead of only
  posting them.
