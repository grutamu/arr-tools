"""Clear Sonarr/Radarr downloads that are stuck waiting for a manual import.

Every cycle reads each arr's queue, picks out completed downloads that are
blocked from importing, and decides what to do with each one:

  import  done through the arr's own ManualImport command, so history,
          renaming and the queue entry are all handled by the arr
  flag    posted to Discord with buttons for a human to act on (bot.py)
  defer   left alone until the next cycle (the LLM was unreachable)

Clear cases are settled by rules. Only the leftovers go to the LLM, and it can
only choose among files and episodes the arr itself offered -- see
validate_llm_decision for the gate.

This module has no Discord code. run_cycle returns what changed, and the
helpers at the bottom back each button; bot.py does the posting and clicking.
"""

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("arr-triage")

STUCK_STATES = {"importPending", "importBlocked"}
STUCK_STATUSES = {"warning", "error"}

# Sonarr: "...release was matched to series by ID. Automatic import is not
# possible." Radarr words it the same way with "movie". The grab history has
# already tied the download to the right series/movie; the arr only refuses
# because the release title doesn't parse to that title (e.g. a romanized
# foreign name), so these are safe to import when the candidates line up.
MATCHED_BY_ID = re.compile(r"matched to (series|movie) by ID", re.IGNORECASE)

# The existing file is as good or better. Importing would downgrade or churn,
# so these are flagged and never imported automatically, by rule or by the
# LLM. Only a human's "Import anyway" click imports one.
NOT_AN_UPGRADE = re.compile(
    r"not an? (custom format )?upgrade|equal or higher (preference|quality)",
    re.IGNORECASE,
)

LLM_TIMEOUT_SECONDS = 180
COMMAND_POLL_SECONDS = 3
COMMAND_TIMEOUT_SECONDS = 180

# Discord allows 25 options in a select menu.
MAX_EPISODE_OPTIONS = 25

# Bumped when the state layout changes, so items reported under the old
# layout are reported again rather than silently assumed handled.
STATE_VERSION = 2

ArrError = (urllib.error.URLError, TimeoutError, ConnectionError)


@dataclass
class Instance:
    name: str  # container name, used in reports
    kind: str  # "sonarr" or "radarr"
    url: str
    api_key: str


@dataclass
class Config:
    instances: list[Instance]
    llm_url: str
    llm_model: str
    is_dry_run: bool
    confidence_min: float
    interval_seconds: int
    state_dir: Path


@dataclass
class Download:
    """One download client job, which may cover several queue records."""

    instance: Instance
    download_id: str
    title: str
    messages: list[str]
    media_id: int | None  # seriesId or movieId from the grab
    grabbed_episode_ids: set[int] = field(default_factory=set)
    season_numbers: set[int] = field(default_factory=set)
    queue_ids: list[int] = field(default_factory=list)


@dataclass
class Decision:
    action: str  # "import" | "flag" | "defer"
    reason: str
    source: str  # "rule" | "llm"
    files: list[dict] = field(default_factory=list)  # ManualImport file payloads
    confidence: float | None = None
    # An LLM import that passed every check except confidence. Not imported
    # automatically, but offered to the human as "Import as suggested".
    suggestion: list[dict] = field(default_factory=list)


@dataclass
class CycleResult:
    imported: list[dict] = field(default_factory=list)  # items, for one summary
    flagged: list[dict] = field(default_factory=list)  # items to post with buttons
    gone: list[dict] = field(default_factory=list)  # posted items that left the queue


# --------------------------------------------------------------------------
# HTTP

def http_json(method: str, url: str, headers: dict, body=None, timeout: float = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "Accept": "application/json", **headers,
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


class ArrClient:
    def __init__(self, instance: Instance):
        self.instance = instance

    def _call(self, method: str, path: str, body=None):
        return http_json(method, f"{self.instance.url}/api/v3/{path}",
                         {"X-Api-Key": self.instance.api_key}, body)

    def queue(self) -> list[dict]:
        unknown = "includeUnknownSeriesItems" if self.instance.kind == "sonarr" \
            else "includeUnknownMovieItems"
        return self._call("GET", f"queue?pageSize=1000&{unknown}=true")["records"]

    def manual_import_candidates(self, download_id: str) -> list[dict]:
        return self._call("GET", f"manualimport?downloadId={download_id}"
                                 "&filterExistingFiles=true")

    def episodes(self, series_id: int) -> list[dict]:
        return self._call("GET", f"episode?seriesId={series_id}")

    def media_title(self, media_id: int) -> str:
        path = "series" if self.instance.kind == "sonarr" else "movie"
        media = self._call("GET", f"{path}/{media_id}")
        year = media.get("year")
        return f"{media['title']} ({year})" if year else media["title"]

    def remove_from_queue(self, queue_id: int, blocklist: bool) -> None:
        """Remove from the download client too, so the files don't linger."""
        self._call("DELETE", f"queue/{queue_id}?removeFromClient=true"
                             f"&blocklist={str(blocklist).lower()}")

    def manual_import(self, files: list[dict]) -> dict:
        """Run ManualImport and wait for it, returning the finished command."""
        command = self._call("POST", "command", {
            "name": "ManualImport", "importMode": "auto", "files": files,
        })
        deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
        while command["status"] not in ("completed", "failed", "aborted"):
            if time.monotonic() > deadline:
                raise TimeoutError(f"ManualImport command {command['id']} still "
                                   f"{command['status']} after {COMMAND_TIMEOUT_SECONDS}s")
            time.sleep(COMMAND_POLL_SECONDS)
            command = self._call("GET", f"command/{command['id']}")
        return command


def import_failure(command: dict) -> str | None:
    """None if the ManualImport command succeeded, else why it didn't."""
    if command.get("result") == "successful":
        return None
    return (f"Import command ended {command['status']}/{command.get('result')}: "
            f"{command.get('message', '')}")


# --------------------------------------------------------------------------
# Selecting stuck downloads

def stuck_downloads(instance: Instance, records: list[dict]) -> list[Download]:
    """Group the queue's stuck, completed records by download client job.

    A season pack shows up as one queue record per episode, all sharing a
    downloadId, and has to be imported as one unit.
    """
    downloads: dict[str, Download] = {}
    media_key = "seriesId" if instance.kind == "sonarr" else "movieId"
    for record in records:
        if record.get("status") != "completed":
            continue
        if record.get("trackedDownloadState") not in STUCK_STATES:
            continue
        if record.get("trackedDownloadStatus") not in STUCK_STATUSES:
            continue
        download_id = record["downloadId"]
        download = downloads.setdefault(download_id, Download(
            instance=instance, download_id=download_id, title=record["title"],
            messages=[], media_id=record.get(media_key),
        ))
        download.queue_ids.append(record["id"])
        for status in record.get("statusMessages", []):
            for message in status.get("messages", []):
                if message not in download.messages:
                    download.messages.append(message)
        if record.get("errorMessage") and record["errorMessage"] not in download.messages:
            download.messages.append(record["errorMessage"])
        if record.get("episodeId"):
            download.grabbed_episode_ids.add(record["episodeId"])
        if record.get("seasonNumber") is not None:
            download.season_numbers.add(record["seasonNumber"])
    return list(downloads.values())


# --------------------------------------------------------------------------
# Rules

def import_payload(kind: str, candidate: dict, media_id: int,
                   episode_ids: list[int], download_id: str) -> dict:
    """The ManualImport file entry, carrying over what the arr parsed."""
    payload = {
        "path": candidate["path"],
        "folderName": candidate.get("folderName"),
        "quality": candidate["quality"],
        "languages": candidate.get("languages", []),
        "releaseGroup": candidate.get("releaseGroup"),
        "indexerFlags": candidate.get("indexerFlags", 0),
        "downloadId": download_id,
    }
    if kind == "sonarr":
        payload |= {"seriesId": media_id, "episodeIds": episode_ids,
                    "releaseType": candidate.get("releaseType")}
    else:
        payload["movieId"] = media_id
    return payload


def candidate_media_id(kind: str, candidate: dict) -> int | None:
    media = candidate.get("series" if kind == "sonarr" else "movie") or {}
    return media.get("id")


def is_not_an_upgrade(messages: list[str]) -> bool:
    return any(NOT_AN_UPGRADE.search(m) for m in messages)


def is_hard_blocked(candidate: dict) -> bool:
    return is_not_an_upgrade([r["reason"] for r in candidate.get("rejections", [])])


def decide_by_rule(download: Download, candidates: list[dict]) -> Decision | None:
    """Settle the download without the LLM, or return None to escalate."""
    kind = download.instance.kind

    if is_not_an_upgrade(download.messages):
        return Decision("flag", "Not an upgrade over the existing file: "
                        + "; ".join(download.messages), "rule")

    if download.media_id is None:
        return Decision("flag", "No series/movie linked to this grab, so there is "
                        "nothing safe to import it into", "rule")

    if not candidates:
        return Decision("flag", "The arr found no importable files in the download "
                        "folder", "rule")

    if not any(MATCHED_BY_ID.search(m) for m in download.messages):
        return None

    files = []
    for candidate in candidates:
        if candidate.get("rejections"):
            return None
        if candidate_media_id(kind, candidate) != download.media_id:
            return None
        episode_ids = [e["id"] for e in candidate.get("episodes", [])]
        if kind == "sonarr":
            # Must parse to episodes, and only ones the grab was for.
            if not episode_ids or not set(episode_ids) <= download.grabbed_episode_ids:
                return None
        files.append(import_payload(kind, candidate, download.media_id,
                                    episode_ids, download.download_id))

    if kind == "radarr" and len(files) != 1:
        return None

    return Decision("import", "Matched by ID via grab history; every file resolves "
                    "to the grabbed episodes with no rejections", "rule", files)


# --------------------------------------------------------------------------
# LLM

LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["import", "flag"]},
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "episode_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["path", "episode_ids"],
            },
        },
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["action", "files", "confidence", "reason"],
}

SYSTEM_PROMPT = """\
You review media downloads that Sonarr or Radarr refused to import automatically.
Decide whether the files can be safely imported, and into which episodes.

Rules:
- Choose only file paths and episode ids from the lists you are given.
- Import a file only when you are confident it is the grabbed show or movie and
  you know exactly which episode(s) it contains. Release names are often
  romanized or translated titles, scene abbreviations, or use absolute
  episode numbering.
- Never import samples, trailers, extras, or anything you cannot identify.
- For a movie, import at most one file.
- If anything is ambiguous, choose "flag" and explain what a human should check.
- A hint from the user, when present, is the owner's knowledge of the media.
  Use it, but still only choose from the lists you are given.
- "confidence" is 0.0 to 1.0. "reason" is one or two sentences.
Respond with JSON only."""


def allowed_episodes(download: Download, candidates: list[dict],
                     episodes: list[dict]) -> list[dict]:
    """The episodes the LLM may choose from: the seasons in play, not the whole show."""
    seasons = set(download.season_numbers)
    for candidate in candidates:
        if candidate.get("seasonNumber") is not None:
            seasons.add(candidate["seasonNumber"])
    if not seasons:
        return episodes
    return [e for e in episodes if e["seasonNumber"] in seasons]


def episode_label(episode: dict) -> str:
    label = f"S{episode['seasonNumber']:02}E{episode['episodeNumber']:02}"
    if episode.get("title"):
        label += f" {episode['title']}"
    return label


def build_llm_prompt(download: Download, media_title: str, candidates: list[dict],
                     episodes: list[dict], hint: str = "") -> str:
    kind = download.instance.kind
    lines = [
        f"App: {kind}",
        f"Release: {download.title}",
        f"Grabbed for: {media_title}",
        "Why the app refused to import:",
        *[f"  - {m}" for m in download.messages],
        "",
        "Candidate files:",
    ]
    for candidate in candidates:
        matched = ", ".join(
            f"id={e['id']} S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
            for e in candidate.get("episodes", [])) or "none"
        rejections = "; ".join(r["reason"] for r in candidate.get("rejections", [])) or "none"
        lines += [
            f"  - path: {candidate['path']}",
            f"    size_mb: {candidate.get('size', 0) // 1_000_000}",
            f"    app_matched_episodes: {matched}",
            f"    rejections: {rejections}",
        ]
    if kind == "sonarr":
        grabbed = ", ".join(str(i) for i in sorted(download.grabbed_episode_ids)) or "unknown"
        lines += ["", f"Episode ids this download was grabbed for: {grabbed}",
                  "Episodes you may choose from:"]
        lines += [f"  - id={e['id']} S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
                  f" abs={e.get('absoluteEpisodeNumber', '-')} \"{e.get('title', '')}\""
                  for e in episodes]
    if hint:
        lines += ["", f"Hint from the user: {hint}"]
    return "\n".join(lines)


def ask_llm(config: Config, prompt: str) -> dict:
    body = {
        "model": config.llm_model,
        "temperature": 0.2,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": prompt}],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "decision", "schema": LLM_SCHEMA}},
        "chat_template_kwargs": {"enable_thinking": False},
    }
    response = http_json("POST", f"{config.llm_url}/chat/completions",
                         {"Authorization": "Bearer none"}, body, LLM_TIMEOUT_SECONDS)
    content = response["choices"][0]["message"]["content"]
    # Belt and braces in case a reasoning block leaks into content.
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    return json.loads(content)


def validate_llm_decision(raw: dict, download: Download, candidates: list[dict],
                          episodes: list[dict], confidence_min: float) -> Decision:
    """Turn the LLM's answer into a Decision, downgrading to flag if it fails the gate.

    The structural checks (paths, episodes, no not-an-upgrade file) are absolute.
    Confidence only decides whether the import happens automatically: below the
    minimum, a structurally valid answer becomes a suggestion a human can approve.
    """
    kind = download.instance.kind
    confidence = float(raw.get("confidence", 0))
    reason = str(raw.get("reason", "")).strip() or "no reason given"

    def flag(why: str) -> Decision:
        return Decision("flag", f"{why} (LLM said: {reason})", "llm", confidence=confidence)

    if raw.get("action") != "import":
        return Decision("flag", reason, "llm", confidence=confidence)

    by_path = {c["path"]: c for c in candidates}
    allowed_ids = {e["id"] for e in episodes}
    chosen = raw.get("files") or []
    if not chosen:
        return flag("LLM chose import but named no files")
    if kind == "radarr" and len(chosen) != 1:
        return flag(f"LLM chose {len(chosen)} files for a movie")

    files, seen_episodes = [], set()
    for entry in chosen:
        candidate = by_path.get(entry.get("path"))
        if candidate is None:
            return flag(f"LLM named a path the app did not offer: {entry.get('path')}")
        if is_hard_blocked(candidate):
            return flag("LLM tried to import a file that is not an upgrade")
        episode_ids = [int(i) for i in entry.get("episode_ids", [])]
        if kind == "sonarr":
            if not episode_ids:
                return flag(f"LLM gave no episodes for {candidate['relativePath']}")
            if not set(episode_ids) <= allowed_ids:
                return flag("LLM chose episode ids outside the allowed list")
            if seen_episodes & set(episode_ids):
                return flag("LLM mapped two files to the same episode")
            seen_episodes |= set(episode_ids)
        files.append(import_payload(kind, candidate, download.media_id,
                                    episode_ids, download.download_id))

    if confidence < confidence_min:
        return Decision("flag", f"LLM suggests importing at confidence {confidence:.2f}, "
                        f"below the {confidence_min:.2f} auto-import gate: {reason}",
                        "llm", confidence=confidence, suggestion=files)
    return Decision("import", reason, "llm", files, confidence)


# --------------------------------------------------------------------------
# State

def fingerprint(download: Download) -> str:
    return hashlib.sha256("\n".join(sorted(download.messages)).encode()).hexdigest()[:16]


def item_ref(key: str) -> str:
    """A short, stable id for a download, small enough for a Discord custom_id."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


class Store:
    """state.json, shared by the cycle thread and the Discord button handlers.

    seen   key -> "<mode>:<action>:<fingerprint>", so each outcome is reported once
    items  ref -> a flagged download as posted to Discord, with what its buttons need
    """

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        data = json.loads(path.read_text()) if path.exists() else {}
        if data.get("version") != STATE_VERSION:
            data = {"version": STATE_VERSION, "seen": {}, "items": {}}
        self.data = data

    def save(self) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
            tmp.replace(self.path)

    def item(self, ref: str) -> dict | None:
        with self.lock:
            return self.data["items"].get(ref)

    def update_item(self, ref: str, **changes) -> dict | None:
        with self.lock:
            item = self.data["items"].get(ref)
            if item is not None:
                item.update(changes)
                self.save()
            return item


def append_audit(path: Path, entry: dict) -> None:
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
    with path.open("a") as f:
        f.write(json.dumps(entry) + "\n")


# --------------------------------------------------------------------------
# Cycle

def make_item(download: Download, decision: Decision, episode_options: list[dict],
              candidate_count: int) -> dict:
    """What a flagged download's Discord message and buttons need, as plain JSON."""
    key = f"{download.instance.name}:{download.download_id}"
    return {
        "ref": item_ref(key),
        "key": key,
        "instance": download.instance.name,
        "kind": download.instance.kind,
        "download_id": download.download_id,
        "title": download.title,
        "media_id": download.media_id,
        "messages": download.messages,
        "reason": decision.reason,
        "source": decision.source,
        "confidence": decision.confidence,
        "is_not_upgrade": is_not_an_upgrade(download.messages),
        "suggestion": decision.suggestion,
        "episode_options": [{"id": e["id"], "label": episode_label(e)}
                            for e in episode_options[:MAX_EPISODE_OPTIONS]],
        "candidate_count": candidate_count,
        "status": "open",  # open | ignored | done
        "message_id": None,
        "history": [],
    }


def available_actions(item: dict) -> list[str]:
    """The buttons a flagged item gets, in display order."""
    if item["status"] != "open":
        return []
    if item["is_not_upgrade"]:
        return ["remove", "remove_blocklist", "import_anyway", "ignore"]
    actions = []
    if item["suggestion"]:
        actions.append("import_suggestion")
    if item["media_id"] is not None and item["candidate_count"] > 0:
        actions.append("hint")
    actions += ["remove_blocklist", "ignore"]
    # The episode picker is a select menu on its own row, not a button.
    if item["kind"] == "sonarr" and item["candidate_count"] == 1 and item["episode_options"]:
        actions.append("pick")
    return actions


def gather(arr: ArrClient, download: Download) -> tuple[list[dict], list[dict]]:
    """The arr's import candidates and, for Sonarr, the episodes in play."""
    candidates = arr.manual_import_candidates(download.download_id)
    episodes = []
    if download.instance.kind == "sonarr" and download.media_id is not None:
        episodes = allowed_episodes(download, candidates, arr.episodes(download.media_id))
    return candidates, episodes


def decide(config: Config, arr: ArrClient, download: Download, candidates: list[dict],
           episodes: list[dict], hint: str = "") -> Decision:
    if not hint:
        decision = decide_by_rule(download, candidates)
        if decision is not None:
            return decision

    prompt = build_llm_prompt(download, arr.media_title(download.media_id),
                              candidates, episodes, hint)
    try:
        raw = ask_llm(config, prompt)
    except ArrError as e:
        return Decision("defer", f"LLM unreachable: {e}", "llm")
    except (json.JSONDecodeError, KeyError, IndexError, ValueError) as e:
        return Decision("flag", f"LLM returned an unusable answer: {e}", "llm")
    return validate_llm_decision(raw, download, candidates, episodes,
                                 config.confidence_min)


def run_cycle(config: Config, store: Store) -> CycleResult:
    audit_path = config.state_dir / "audit.jsonl"
    mode = "dry-run" if config.is_dry_run else "act"
    result = CycleResult()
    seen_keys = set()
    seen, items = store.data["seen"], store.data["items"]

    for instance in config.instances:
        arr = ArrClient(instance)
        try:
            records = arr.queue()
        except ArrError as e:
            log.error("%s: could not read queue: %s", instance.name, e)
            # Don't treat its items as gone just because the arr is down.
            seen_keys |= {k for k in seen if k.startswith(f"{instance.name}:")}
            continue

        for download in stuck_downloads(instance, records):
            key = f"{instance.name}:{download.download_id}"
            seen_keys.add(key)
            outcome_prefix = f"{mode}:flag:{fingerprint(download)}"
            if seen.get(key) == outcome_prefix:
                continue  # already flagged and nothing changed; don't re-ask the LLM
            try:
                candidates, episodes = gather(arr, download)
                decision = decide(config, arr, download, candidates, episodes)
            except ArrError as e:
                log.error("%s: %s: %s", instance.name, download.title, e)
                continue

            log.info("%s %s -> %s (%s): %s", instance.name, download.title,
                     decision.action, decision.source, decision.reason)
            if decision.action == "defer":
                continue

            if decision.action == "import" and not config.is_dry_run:
                try:
                    failure = import_failure(arr.manual_import(decision.files))
                except ArrError as e:
                    failure = f"Import failed: {e}"
                if failure:
                    decision = Decision("flag", failure, decision.source)

            # Record and report each item once per outcome, not every cycle it
            # sits in the queue. The mode is part of it so that switching from
            # dry-run to act reports the real import.
            outcome = f"{mode}:{decision.action}:{fingerprint(download)}"
            if seen.get(key) == outcome:
                continue
            with store.lock:
                seen[key] = outcome

            append_audit(audit_path, {
                "instance": instance.name, "download_id": download.download_id,
                "title": download.title, "messages": download.messages,
                "action": decision.action, "source": decision.source,
                "confidence": decision.confidence, "reason": decision.reason,
                "dry_run": config.is_dry_run,
                "files": [f["path"] for f in decision.files],
            })

            if decision.action == "import":
                result.imported.append({"instance": instance.name, "title": download.title,
                                        "reason": decision.reason, "source": decision.source,
                                        "confidence": decision.confidence})
                continue

            # Picking an episode only makes sense for one file in a known series.
            options = episodes if len(candidates) == 1 else []
            item = make_item(download, decision, options, len(candidates))
            with store.lock:
                previous = items.get(item["ref"])
                if previous and previous["status"] == "open" and previous["message_id"]:
                    # Its status messages changed; retire the old post's buttons.
                    result.gone.append(previous | {"gone_reason": "superseded by a newer report"})
                items[item["ref"]] = item
            result.flagged.append(item)

    # Forget downloads that left the queue, so a re-grab is reported again, and
    # tell the bot which posts to close.
    with store.lock:
        for key in [k for k in seen if k not in seen_keys]:
            del seen[key]
        for ref, item in list(items.items()):
            if item["key"] not in seen_keys:
                if item["status"] == "open" and item["message_id"]:
                    result.gone.append(item | {"gone_reason": "no longer stuck in the queue"})
                del items[ref]
        store.save()
    return result


# --------------------------------------------------------------------------
# Button actions. Each re-reads the arr rather than trusting the posted
# snapshot: the download may have moved on since the message went out.

def current_download(arr: ArrClient, item: dict) -> Download | None:
    for download in stuck_downloads(arr.instance, arr.queue()):
        if download.download_id == item["download_id"]:
            return download
    return None


def remove(arr: ArrClient, download: Download, blocklist: bool) -> str:
    for queue_id in download.queue_ids:
        arr.remove_from_queue(queue_id, blocklist)
    return "Removed and blocklisted" if blocklist else "Removed"


def import_files(arr: ArrClient, files: list[dict]) -> str:
    failure = import_failure(arr.manual_import(files))
    if failure:
        raise RuntimeError(failure)
    return f"Imported {len(files)} file(s)"


def files_as_parsed(download: Download, candidates: list[dict]) -> list[dict]:
    """"Import anyway": every candidate as the arr itself parsed it."""
    kind = download.instance.kind
    if kind == "radarr":
        if len(candidates) != 1:
            raise ValueError(f"expected one file for a movie, found {len(candidates)}")
        return [import_payload(kind, candidates[0], download.media_id, [],
                               download.download_id)]
    files = []
    for candidate in candidates:
        episode_ids = [e["id"] for e in candidate.get("episodes", [])]
        if not episode_ids:
            raise ValueError(f"{candidate['relativePath']} doesn't parse to an episode; "
                             "use a hint instead")
        files.append(import_payload(kind, candidate, download.media_id, episode_ids,
                                    download.download_id))
    return files


def files_for_pick(item: dict, download: Download, candidates: list[dict],
                   episode_id: int) -> list[dict]:
    if episode_id not in {o["id"] for o in item["episode_options"]}:
        raise ValueError(f"episode {episode_id} was not one of the offered options")
    if len(candidates) != 1:
        raise ValueError(f"expected one file, found {len(candidates)}")
    return [import_payload("sonarr", candidates[0], download.media_id, [episode_id],
                           download.download_id)]


def suggestion_still_valid(item: dict, candidates: list[dict]) -> bool:
    paths = {c["path"] for c in candidates}
    return bool(item["suggestion"]) and all(f["path"] in paths for f in item["suggestion"])


# --------------------------------------------------------------------------
# Config

def load_config() -> Config:
    instances = []
    for name, kind, env in (("sonarr", "sonarr", "SONARR"),
                            ("sonarr-anime", "sonarr", "SONARR_ANIME"),
                            ("radarr", "radarr", "RADARR"),
                            ("radarr-4k", "radarr", "RADARR_4K")):
        url = os.environ.get(f"{env}_URL")
        if url:
            instances.append(Instance(name, kind, url.rstrip("/"),
                                      os.environ[f"{env}_API_KEY"]))
    if not instances:
        sys.exit("no *_URL configured; set at least SONARR_URL or RADARR_URL")

    mode = os.environ.get("MODE", "dry-run")
    if mode not in ("dry-run", "act"):
        sys.exit(f"MODE must be dry-run or act, got: {mode}")

    return Config(
        instances=instances,
        llm_url=os.environ["LLM_URL"].rstrip("/"),
        llm_model=os.environ.get("LLM_MODEL", "local"),
        is_dry_run=mode == "dry-run",
        confidence_min=float(os.environ.get("CONFIDENCE_MIN", "0.85")),
        interval_seconds=int(os.environ.get("INTERVAL_SECONDS", "1800")),
        state_dir=Path(os.environ.get("STATE_DIR", "/data")),
    )


def main() -> None:
    """Run one cycle without Discord and log what it found (for testing)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config()
    config.state_dir.mkdir(parents=True, exist_ok=True)
    result = run_cycle(config, Store(config.state_dir / "state.json"))
    log.info("imported=%d flagged=%d gone=%d", len(result.imported),
             len(result.flagged), len(result.gone))
    for item in result.flagged:
        log.info("flag %s: %s -> buttons %s", item["title"], item["reason"],
                 available_actions(item))


if __name__ == "__main__":
    main()
