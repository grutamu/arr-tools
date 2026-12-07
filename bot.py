"""Discord front end for arr-triage: runs the triage cycle on a timer, posts
each flagged download with buttons, and carries out the clicks.

It holds a gateway connection (outbound only), so nothing needs to reach this
container from the internet. Buttons are DynamicItems keyed by the item's ref,
which is why they keep working across restarts: the ref is in the custom_id and
the item is in state.json.
"""

import asyncio
import logging
import os
import re
import sys

import discord

import triage

log = logging.getLogger("arr-triage")

ACTION_LABELS = {
    "import_suggestion": ("Import as suggested", discord.ButtonStyle.success),
    "import_anyway": ("Import anyway", discord.ButtonStyle.danger),
    "hint": ("Give the model a hint", discord.ButtonStyle.primary),
    "remove": ("Remove", discord.ButtonStyle.secondary),
    "remove_blocklist": ("Remove + blocklist", discord.ButtonStyle.secondary),
    "ignore": ("Ignore", discord.ButtonStyle.secondary),
}

COLOR_NOT_UPGRADE = discord.Color.orange()
COLOR_NEEDS_YOU = discord.Color.red()
COLOR_DONE = discord.Color.green()
COLOR_CLOSED = discord.Color.light_grey()

ActionError = (*triage.ArrError, ValueError, RuntimeError)


# --------------------------------------------------------------------------
# Rendering

def render(item: dict, note: str = "") -> tuple[discord.Embed, discord.ui.View | None]:
    if item["status"] == "done":
        color = COLOR_DONE
    elif item["status"] != "open" or note:
        color = COLOR_CLOSED
    else:
        color = COLOR_NOT_UPGRADE if item["is_not_upgrade"] else COLOR_NEEDS_YOU

    embed = discord.Embed(title=item["title"][:256], description=item["reason"][:4000],
                          color=color)
    source = item["source"]
    if item["confidence"] is not None:
        source += f" ({item['confidence']:.2f})"
    embed.add_field(name="App", value=item["instance"])
    embed.add_field(name="Decided by", value=source)
    if item["suggestion"]:
        files = "\n".join(f["path"].rsplit("/", 1)[-1] for f in item["suggestion"])
        embed.add_field(name="Suggested import", value=files[:1024], inline=False)
    if item["history"]:
        embed.add_field(name="Activity", value="\n".join(item["history"][-5:])[:1024],
                        inline=False)
    if note:
        embed.add_field(name="Closed", value=note, inline=False)
    embed.set_footer(text=item["ref"])

    actions = [] if note else triage.available_actions(item)
    if not actions:
        return embed, None
    view = discord.ui.View(timeout=None)
    for action in actions:
        if action == "pick":
            view.add_item(EpisodePicker(item["ref"], item["episode_options"]))
        else:
            view.add_item(ActionButton(action, item["ref"]))
    return embed, view


# --------------------------------------------------------------------------
# Components

class ActionButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"triage:(?P<action>[a-z_]+):(?P<ref>[0-9a-f]{12})"):
    def __init__(self, action: str, ref: str):
        label, style = ACTION_LABELS.get(action, (action, discord.ButtonStyle.secondary))
        super().__init__(discord.ui.Button(label=label, style=style,
                                           custom_id=f"triage:{action}:{ref}"))
        self.action, self.ref = action, ref

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["action"], match["ref"])

    async def callback(self, interaction: discord.Interaction):
        if self.action == "hint":
            if await reject_if_unauthorized(interaction, self.ref):
                return
            await interaction.response.send_modal(HintModal(self.ref))
            return
        await run_action(interaction, self.action, self.ref)


class EpisodePicker(discord.ui.DynamicItem[discord.ui.Select],
                    template=r"triage-pick:(?P<ref>[0-9a-f]{12})"):
    def __init__(self, ref: str, options: list[dict] | None = None):
        select = discord.ui.Select(
            custom_id=f"triage-pick:{ref}", placeholder="Import as episode…",
            options=[discord.SelectOption(label=o["label"][:100], value=str(o["id"]))
                     for o in options or []] or [discord.SelectOption(label="-", value="0")])
        super().__init__(select)
        self.ref = ref

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(match["ref"])

    async def callback(self, interaction: discord.Interaction):
        await run_action(interaction, "pick", self.ref, interaction.data["values"][0])


class HintModal(discord.ui.Modal, title="Hint for the model"):
    hint = discord.ui.TextInput(
        label="What should the model know?", style=discord.TextStyle.paragraph,
        max_length=500, placeholder="e.g. this is S01E05 / uses absolute numbering / "
                                    "it's the 2019 series")

    def __init__(self, ref: str):
        super().__init__()
        self.ref = ref

    async def on_submit(self, interaction: discord.Interaction):
        await run_action(interaction, "hint", self.ref, str(self.hint.value))


# --------------------------------------------------------------------------
# Handling clicks

async def reject_if_unauthorized(interaction: discord.Interaction, ref: str) -> bool:
    bot: TriageBot = interaction.client
    if interaction.user.id != bot.owner_user_id:
        await interaction.response.send_message("Only the owner can act on these.",
                                                ephemeral=True)
        return True
    item = bot.store.item(ref)
    if item is None or item["status"] != "open":
        await interaction.response.send_message("This item is already closed.",
                                                ephemeral=True)
        return True
    return False


async def run_action(interaction: discord.Interaction, action: str, ref: str,
                     value: str = "") -> None:
    if await reject_if_unauthorized(interaction, ref):
        return
    bot: TriageBot = interaction.client
    await interaction.response.defer()
    try:
        result = await asyncio.to_thread(bot.perform, ref, action, value)
    except ActionError as e:
        log.warning("%s on %s failed: %s", action, ref, e)
        result = f"⚠️ {ACTION_LABELS.get(action, (action,))[0]} failed: {e}"
        bot.note_history(ref, result)
    item = bot.store.item(ref)
    if item is None:
        await interaction.edit_original_response(content=result, embed=None, view=None)
        return
    embed, view = render(item)
    await interaction.edit_original_response(embed=embed, view=view)


# --------------------------------------------------------------------------
# Bot

class TriageBot(discord.Client):
    def __init__(self, config: triage.Config, store: triage.Store, channel_id: int,
                 owner_user_id: int):
        intents = discord.Intents.none()
        intents.guilds = True  # to resolve the channel; no privileged intents
        super().__init__(intents=intents)
        self.config, self.store = config, store
        self.channel_id, self.owner_user_id = channel_id, owner_user_id
        self.audit_path = config.state_dir / "audit.jsonl"
        self.arrs = {i.name: triage.ArrClient(i) for i in config.instances}

    async def setup_hook(self) -> None:
        self.add_dynamic_items(ActionButton, EpisodePicker)
        self.loop.create_task(self.triage_loop())

    async def triage_loop(self) -> None:
        await self.wait_until_ready()
        channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
        log.info("posting to #%s, %s mode, every %ss", channel,
                 "dry-run" if self.config.is_dry_run else "act", self.config.interval_seconds)
        while not self.is_closed():
            try:
                result = await asyncio.to_thread(triage.run_cycle, self.config, self.store)
                await self.publish(channel, result)
            except Exception:
                # Keep the timer alive; one bad cycle shouldn't end triage
                # until someone notices and restarts the container.
                log.exception("triage cycle failed")
            await asyncio.sleep(self.config.interval_seconds)

    async def publish(self, channel, result: triage.CycleResult) -> None:
        if result.imported:
            heading = "Would import" if self.config.is_dry_run else "Auto-imported"
            lines = [f"**{heading}** ({len(result.imported)})"]
            for i in result.imported:
                confidence = f" {i['confidence']:.2f}" if i["confidence"] is not None else ""
                lines.append(f"- `{i['instance']}` {i['title']} [{i['source']}{confidence}]")
            for chunk in split_message("\n".join(lines)):
                await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())

        for item in result.flagged:
            embed, view = render(item)
            try:
                message = await channel.send(embed=embed, view=view)
            except discord.HTTPException:
                log.exception("could not post %s", item["title"])
                with self.store.lock:  # report it again next cycle
                    self.store.data["seen"].pop(item["key"], None)
                    self.store.save()
                continue
            self.store.update_item(item["ref"], message_id=message.id)

        for item in result.gone:
            embed, _ = render(item, note=item["gone_reason"])
            try:
                await channel.get_partial_message(item["message_id"]).edit(embed=embed,
                                                                           view=None)
            except discord.HTTPException as e:
                log.warning("could not close post for %s: %s", item["title"], e)

    def note_history(self, ref: str, line: str) -> None:
        with self.store.lock:
            item = self.store.item(ref)
            if item is not None:
                self.store.update_item(ref, history=item["history"] + [line])

    def perform(self, ref: str, action: str, value: str) -> str:
        """Carry out a click. Runs in a worker thread; returns a summary line."""
        item = self.store.item(ref)
        arr = self.arrs[item["instance"]]
        stamp = discord.utils.format_dt(discord.utils.utcnow(), "t")

        if action == "ignore":
            summary = "Ignored"
            self.finish(ref, "ignored", f"{stamp} {summary}", action)
            return summary

        download = triage.current_download(arr, item)
        if download is None:
            summary = "Already gone from the queue"
            self.finish(ref, "done", f"{stamp} {summary}", action)
            return summary

        if action == "hint":
            return self.rerun_with_hint(ref, item, arr, download, value, stamp)

        if action in ("remove", "remove_blocklist"):
            summary = triage.remove(arr, download, blocklist=action == "remove_blocklist")
        else:
            candidates = arr.manual_import_candidates(download.download_id)
            if action == "import_anyway":
                files = triage.files_as_parsed(download, candidates)
            elif action == "import_suggestion":
                if not triage.suggestion_still_valid(item, candidates):
                    raise ValueError("the suggested files are no longer in the download")
                files = item["suggestion"]
            elif action == "pick":
                files = triage.files_for_pick(item, download, candidates, int(value))
            else:
                raise ValueError(f"unknown action {action}")
            summary = triage.import_files(arr, files)
        self.finish(ref, "done", f"{stamp} {summary}", action)
        return summary

    def rerun_with_hint(self, ref, item, arr, download, hint, stamp) -> str:
        candidates, episodes = triage.gather(arr, download)
        decision = triage.decide(self.config, arr, download, candidates, episodes, hint)
        if decision.action == "defer":
            raise RuntimeError(decision.reason)
        # Even a confident answer waits for a click: the hint changed the input,
        # so the human approves the result rather than it importing on its own.
        suggestion = decision.files if decision.action == "import" else decision.suggestion
        summary = f"{stamp} Hint: “{hint[:200]}”"
        with self.store.lock:
            self.store.update_item(
                ref, reason=f"With your hint: {decision.reason}", source="llm",
                confidence=decision.confidence, suggestion=suggestion,
                history=item["history"] + [summary])
        self.audit(item, "hint", hint=hint, suggestion=[f["path"] for f in suggestion],
                   reason=decision.reason, confidence=decision.confidence)
        return summary

    def finish(self, ref: str, status: str, line: str, action: str) -> None:
        with self.store.lock:
            item = self.store.item(ref)
            self.store.update_item(ref, status=status, history=item["history"] + [line])
        self.audit(item, action, result=line)

    def audit(self, item: dict, action: str, **details) -> None:
        triage.append_audit(self.audit_path, {
            "instance": item["instance"], "download_id": item["download_id"],
            "title": item["title"], "action": f"user:{action}", **details,
        })


def split_message(text: str, limit: int = 2000) -> list[str]:
    chunks, current = [], ""
    for line in text.split("\n"):
        line = line[:limit]
        if current and len(current) + 1 + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = triage.load_config()
    config.state_dir.mkdir(parents=True, exist_ok=True)
    try:
        token = os.environ["DISCORD_BOT_TOKEN"]
        channel_id = int(os.environ["DISCORD_CHANNEL_ID"])
        owner_user_id = int(os.environ["DISCORD_OWNER_ID"])
    except (KeyError, ValueError) as e:
        sys.exit(f"DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID and DISCORD_OWNER_ID must be "
                 f"set (ids as numbers): {e}")
    store = triage.Store(config.state_dir / "state.json")
    TriageBot(config, store, channel_id, owner_user_id).run(token, log_handler=None)


if __name__ == "__main__":
    main()
