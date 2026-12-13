import asyncio
import base64
import subprocess
import json
from urllib.parse import urlencode
import getpass
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

import discord
from discord import app_commands

hosted = os.getenv("HOSTED_WORKER") == "1"
if hosted and not (os.getenv("DISCORD_TOKEN") and os.getenv("BLOB_READ_WRITE_TOKEN")):
    raise SystemExit("Configure DISCORD_TOKEN and private Blob storage in Production, then redeploy.")


def snapshot(operation, *args, data=None):
    process = subprocess.run(
        ["node", str(Path(__file__).with_name("snapshot.mjs")), operation, *args],
        input=data, stdout=subprocess.PIPE, check=True, timeout=15,
    )
    return json.loads(process.stdout)


db = sqlite3.connect(":memory:" if hosted else os.environ["RULES_DB"])
etag = ""
if hosted:
    stored = snapshot("read")
    if stored:
        etag = stored["etag"]
        db.deserialize(base64.b64decode(stored["data"]))

db.execute("CREATE TABLE IF NOT EXISTS rules (guild TEXT PRIMARY KEY, target TEXT, trigger TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS dashboard_versions (guild TEXT PRIMARY KEY, version INTEGER NOT NULL)")
db.execute("CREATE TABLE IF NOT EXISTS modes (guild TEXT PRIMARY KEY, continuous INTEGER NOT NULL)")


def is_continuous(guild):
    row = db.execute("SELECT continuous FROM modes WHERE guild=?", (str(guild),)).fetchone()
    return bool(row[0]) if row else False


DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "https://disconnect-bot-death16.vercel.app").rstrip("/")


def version(guild):
    row = db.execute("SELECT version FROM dashboard_versions WHERE guild=?", (guild,)).fetchone()
    return row[0] if row else 0


def save(guild, trigger, targets, continuous=False):
    global etag, db
    for attempt in range(5):
        if hosted:
            stored = snapshot("read")
            if stored:
                fresh = sqlite3.connect(":memory:")
                fresh.deserialize(base64.b64decode(stored["data"]))
                fresh.execute("CREATE TABLE IF NOT EXISTS rules (guild TEXT PRIMARY KEY, target TEXT, trigger TEXT)")
                fresh.execute("CREATE TABLE IF NOT EXISTS dashboard_versions (guild TEXT PRIMARY KEY, version INTEGER NOT NULL)")
                fresh.execute("CREATE TABLE IF NOT EXISTS modes (guild TEXT PRIMARY KEY, continuous INTEGER NOT NULL)")
                fresh.commit()
                db.close()
                db = fresh
                etag = stored["etag"]
        db.execute("CREATE TABLE IF NOT EXISTS modes (guild TEXT PRIMARY KEY, continuous INTEGER NOT NULL)")
        try:
            with db:
                db.execute("INSERT OR REPLACE INTO dashboard_versions VALUES (?, ?)", (guild, version(guild) + 1))
                if targets:
                    db.execute("INSERT OR REPLACE INTO rules VALUES (?, ?, ?)", (guild, ",".join(targets), trigger))
                    db.execute("INSERT OR REPLACE INTO modes VALUES (?, ?)", (guild, int(continuous)))
                else:
                    db.execute("DELETE FROM rules WHERE guild=?", (guild,))
                    db.execute("DELETE FROM modes WHERE guild=?", (guild,))
                if hosted:
                    etag = snapshot("write", etag, data=db.serialize())["etag"]
            return
        except subprocess.CalledProcessError:
            if attempt == 4:
                raise
            time.sleep(0.25 * (attempt + 1))


intents = discord.Intents.none()
intents.guilds = True
intents.voice_states = True


class VoiceBot(discord.Client):
    async def setup_hook(self):
        await commands.sync()


bot = VoiceBot(intents=intents)
commands = app_commands.CommandTree(bot)


def valid_id(value):
    return re.fullmatch(r"[1-9][0-9]{14,19}", value) and int(value) < 2**64


@commands.command(description="Choose who gets disconnected when someone joins their voice channel.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(target_id="Member ID to disconnect", trigger_id="Joining member ID; leave blank for any other member")
async def voice_rule(interaction: discord.Interaction, target_id: str, trigger_id: str | None = None, continuous: bool = False):
    if not valid_id(target_id) or (trigger_id is not None and not valid_id(trigger_id)):
        return await interaction.response.send_message("Paste a numeric Discord user ID in each ID field.", ephemeral=True)
    if target_id == trigger_id:
        return await interaction.response.send_message("Choose two different members.", ephemeral=True)
    save(str(interaction.guild_id), trigger_id, [target_id], continuous)
    who = f"<@{trigger_id}>" if trigger_id else "any other member"
    await interaction.response.send_message(f"Saved. Continuous mode: {continuous}. Trigger: {who}. Target: <@{target_id}>.", ephemeral=True)
    if continuous:
        await enforce_existing(interaction.guild)


@commands.command(description="Turn off automatic voice disconnects for this server.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
async def voice_off(interaction: discord.Interaction):
    save(str(interaction.guild_id), None, [])
    await interaction.response.send_message("Automatic disconnects are off.", ephemeral=True)


@commands.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("Only server administrators can change this rule.", ephemeral=True)
    else:
        logging.error("Slash command failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Command failed. Check the bot console.", ephemeral=True)
        else:
            await interaction.followup.send("Command failed. Please retry.", ephemeral=True)


async def enforce_rule(guild, channel, joining=None):
    rule = db.execute("SELECT target, trigger FROM rules WHERE guild = ?", (str(guild.id),)).fetchone()
    if not rule:
        return
    target_ids, trigger_id = rule
    if not is_continuous(guild.id):
        if joining is None or (trigger_id and str(joining.id) != trigger_id):
            return
    occupants = list(channel.members)
    if trigger_id and not any(str(m.id) == trigger_id for m in occupants):
        return
    for target in occupants:
        if joining is not None and not is_continuous(guild.id) and target.id == joining.id:
            continue
        if str(target.id) not in target_ids.split(","):
            continue
        if not trigger_id and not any(m.id != target.id for m in occupants):
            continue
        if not target.voice or target.voice.channel != channel:
            continue
        if db.execute("SELECT target, trigger FROM rules WHERE guild = ?", (str(guild.id),)).fetchone() != rule:
            return
        if trigger_id and not any(str(m.id) == trigger_id for m in channel.members):
            return
        try:
            await target.move_to(None, reason="Active administrator voice rule")
        except discord.HTTPException as error:
            logging.warning("Disconnect failed for %s in channel %s: %s", target.id, channel.id, error)


@bot.event
async def on_voice_state_update(member, before, after):
    if after.channel is not None and before.channel != after.channel:
        await enforce_rule(member.guild, after.channel, member)


async def enforce_existing(guild):
    for channel in [*guild.voice_channels, *guild.stage_channels]:
        await enforce_rule(guild, channel)


@bot.event
async def on_ready():
    for guild in bot.guilds:
        await enforce_existing(guild)


@commands.command(description="Open the private voice rule dashboard.")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
async def dashboard(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    allowed = {}
    for candidate in bot.guilds:
        try:
            member = interaction.user if candidate.id == interaction.guild_id else await asyncio.wait_for(candidate.fetch_member(interaction.user.id), timeout=3)
        except (discord.HTTPException, asyncio.TimeoutError):
            continue
        if member.guild_permissions.administrator:
            key = str(candidate.id)
            rule = db.execute("SELECT trigger,target FROM rules WHERE guild=?", (key,)).fetchone()
            allowed[key] = {"id": key, "name": candidate.name[:60], "revision": version(key), "continuous": is_continuous(key), "trigger": (rule[0] or "") if rule else "", "targets": rule[1].split(",") if rule else []}
    guild = str(interaction.guild_id)
    if guild not in allowed:
        await interaction.edit_original_response(content="Administrator access could not be verified. Please retry.")
        return
    initial = {"state": "open", **allowed[guild], "servers": [{"id": x["id"], "name": x["name"]} for x in allowed.values()]}
    if len(json.dumps(initial, separators=(",", ":"))) > 1900:
        initial["servers"] = [{"id": guild, "name": interaction.guild.name[:60]}]
    link = DASHBOARD_URL + "/#" + urlencode({"app": interaction.application_id, "session": interaction.token})
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Open private dashboard", url=link))
    await interaction.edit_original_response(content=json.dumps(initial, separators=(",", ":")), view=view)
    # Fetch a fresh copy on each poll; original_response() caches its first result.
    for _ in range(165):
        await asyncio.sleep(5)
        try:
            message = await interaction.followup.fetch_message("@original")
        except discord.NotFound:
            return
        except discord.HTTPException:
            continue
        try:
            edit = json.loads(message.content)
            if edit.get("state") == "select":
                selected = edit.get("guild")
                if selected in allowed:
                    payload = {"state": "open", **allowed[selected], "servers": initial["servers"]}
                    await interaction.edit_original_response(content=json.dumps(payload, separators=(",", ":")), view=view)
                continue
            if edit.get("state") != "pending":
                continue
            guild = edit.get("guild", str(interaction.guild_id))
            if guild not in allowed:
                raise ValueError
            selected_guild = bot.get_guild(int(guild))
            if selected_guild is None:
                raise ValueError
            admin = await selected_guild.fetch_member(interaction.user.id)
            if not admin.guild_permissions.administrator:
                raise ValueError
            revision = allowed[guild]["revision"]
            targets = list(dict.fromkeys(edit["targets"]))
            trigger = edit["trigger"]
            if len(targets) > 75 or any(not valid_id(item) for item in targets):
                raise ValueError
            if targets and (not valid_id(trigger) or trigger in targets):
                raise ValueError
            if version(guild) != revision:
                result = "Rule changed since opening. Run /dashboard again."
            else:
                save(guild, trigger, targets, edit.get("continuous") is True)
                result = "Rule saved." if targets else "Rule disabled."
                if targets and edit.get("continuous") is True:
                    await enforce_existing(selected_guild)
        except (subprocess.SubprocessError, sqlite3.Error):
            logging.exception("Dashboard storage failure")
            result = "Storage temporarily unavailable. Run /dashboard again; change not confirmed."
        except (AttributeError, TypeError, KeyError, ValueError, discord.HTTPException):
            result = "Invalid rule. Open a new dashboard."
        await interaction.edit_original_response(content=json.dumps({"state":"done","message":result}), view=None)
        return
    await interaction.edit_original_response(content='{"state":"done","message":"Session expired. Run /dashboard again."}', view=None)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN") or getpass.getpass("Paste bot token (hidden) and press Enter: ")
    bot.run(token.strip())
