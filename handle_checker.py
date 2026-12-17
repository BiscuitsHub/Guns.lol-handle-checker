import asyncio
import os
from pathlib import Path
import random
import re
import string
import time

import aiohttp
import discord

TOKEN = os.environ.get("DISCORD_TOKEN", "YOUR_DISCORD_BOT_TOKEN")
CHANNEL_ID = YOUR_CHANNEL_ID           # for bot to send handles and reading embeds
HITS_WEBHOOK = os.environ.get("HITS_WEBHOOK", "").strip()

SEND_INTERVAL = 0.35      # Lower for faster posting; raise if you see 429s / backoff
EMBED_CHECK_STEP = 0.4    # How often fallback fetch checks if on_message_edit hasn't fired yet
MAX_EMBED_WAIT = 6.0      # Cap per-message embed wait so a non-unfurling link doesn't stall forever
MAX_CHECKS = 0            # 0 = run until stopped (Ctrl+C)
OUT_FILE = Path.home() / "Downloads" / "guns_available.txt"

CHARS = string.ascii_lowercase + string.digits

BANNED_OR_TAKEN_PHRASES = (
    "create feature-rich, customizable and modern link-in-bio pages with guns.lol",
    "viewbotting",
)

# Word-boundary pattern so "ban", "banned", "banning", "bans" match without hitting random substrings
BAN_WORD_RE = re.compile(r"\bbann?(?:ed|ing|s)?\b", re.IGNORECASE)

GENERIC_MARKERS = (
    "guns.lol: everything you want, right here",
    "guns.lol is your go-to for modern, feature-rich link-in-bio pages",
)

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

checked: set[str] = set()
watchers: dict[int, dict] = {}
background_tasks: set[asyncio.Task] = set()
file_lock = asyncio.Lock()


def contains_ban_or_taken(text: str) -> bool:
    lowered = text.lower()
    if any(phrase in lowered for phrase in BANNED_OR_TAKEN_PHRASES):
        return True
    return bool(BAN_WORD_RE.search(text))


def prompt_webhook() -> str:
    if HITS_WEBHOOK:
        return HITS_WEBHOOK
    while True:
        url = input("Enter your hits Discord webhook URL: ").strip()
        if url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
            return url
        print("Invalid Discord webhook URL. Must start with https://discord.com/api/webhooks/")


def next_3c() -> str | None:
    total = len(CHARS) ** 3
    if len(checked) >= total:
        return None
    while True:
        candidate = "".join(random.choices(CHARS, k=3))
        if candidate not in checked:
            checked.add(candidate)
            return candidate


def classify_embeds(embeds: list[discord.Embed]) -> str:
    """
    Returns:
      "available" -> generic guns.lol embed (needs aiohttp check)
      "taken"     -> custom/profile embed or known taken/banned marker
      "none"      -> no embed present yet
    """
    if not embeds:
        return "none"

    for emb in embeds:
        text = f"{emb.title or ''} {emb.description or ''}"
        if contains_ban_or_taken(text):
            return "taken"
        if any(marker in text.lower() for marker in GENERIC_MARKERS):
            return "available"

    return "taken"


async def check_page_with_aiohttp(http_session: aiohttp.ClientSession, url: str) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    try:
        async with http_session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
            if resp.status == 404:
                return "available"
            body = await resp.text(errors="ignore")
            if contains_ban_or_taken(body):
                return "taken"
            return "available"
    except aiohttp.ClientError:
        return "available"


async def send_test_webhook(http_session: aiohttp.ClientSession, webhook_url: str):
    payload = {
        "content": "Webhook test — fast checker started!",
        "embeds": [{
            "title": "TEST EMBED - guns.lol 3c Checker",
            "description": "Webhook connected. Confirmed available 3cs ping `@everyone`.",
            "color": 0x5865F2,
            "fields": [
                {"name": "PC Copy (example)", "value": "`xyz`", "inline": True},
                {"name": "Mobile Copy (example)", "value": "```\nxyz\n```", "inline": True},
                {"name": "Profile Link (example)", "value": "https://guns.lol/xyz", "inline": False},
            ],
        }],
    }
    try:
        async with http_session.post(webhook_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status in (200, 204):
                print("[TEST] Webhook test embed sent successfully.")
            else:
                print(f"[TEST WARN] Webhook test returned HTTP {resp.status}")
    except aiohttp.ClientError as exc:
        print(f"[TEST ERR] Webhook test failed -> {exc}")


async def send_hit_webhook(http_session: aiohttp.ClientSession, webhook_url: str, name: str, url: str):
    payload = {
        "content": f"@everyone {url}",
        "allowed_mentions": {"parse": ["everyone"]},
        "embeds": [{
            "title": "AVAILABLE - 3C (guns.lol)",
            "description": f"Username **{name}** is available!",
            "url": url,
            "color": 0x57F287,
            "fields": [
                {"name": "PC Copy", "value": f"`{name}`", "inline": True},
                {"name": "Mobile Copy", "value": f"```\n{name}\n```", "inline": True},
                {"name": "Profile Link", "value": url, "inline": False},
            ],
        }],
    }
    try:
        async with http_session.post(webhook_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status not in (200, 204):
                print(f"[WEBHOOK WARN] {name} -> HTTP {resp.status}")
    except aiohttp.ClientError as exc:
        print(f"[WEBHOOK ERR]  {name} -> {exc}")


async def finalize_status(
    msg_id: int,
    status: str,
    channel: discord.abc.Messageable,
    out_file,
    http_session: aiohttp.ClientSession,
    webhook_url: str,
):
    entry = watchers.get(msg_id)
    if not entry or entry["resolved"]:
        return
    entry["resolved"] = True
    watchers.pop(msg_id, None)

    fut: asyncio.Future = entry["fut"]
    if not fut.done():
        fut.set_result(status)

    name = entry["name"]
    url = entry["url"]

    if status == "available":
        status = await check_page_with_aiohttp(http_session, url)

    if status == "available":
        async with file_lock:
            out_file.write(f"{name}\n")
            out_file.flush()
        print(f"[AVAILABLE] {url} -> saved + sending webhook")
        await send_hit_webhook(http_session, webhook_url, name, url)
    elif status == "taken":
        print(f"[TAKEN]     {url}")
    else:
        print(f"[NO-EMBED]  {url} -> moving on")


async def watch_message_embed(
    channel: discord.abc.Messageable,
    msg: discord.Message,
    name: str,
    url: str,
    out_file,
    http_session: aiohttp.ClientSession,
    webhook_url: str,
):
    fut = asyncio.get_running_loop().create_future()
    watchers[msg.id] = {
        "name": name,
        "url": url,
        "fut": fut,
        "resolved": False,
    }

    try:
        immediate = classify_embeds(msg.embeds)
        if immediate != "none":
            await finalize_status(msg.id, immediate, channel, out_file, http_session, webhook_url)
            return

        deadline = time.monotonic() + MAX_EMBED_WAIT
        while not client.is_closed() and msg.id in watchers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            try:
                status = await asyncio.wait_for(
                    asyncio.shield(fut),
                    timeout=min(EMBED_CHECK_STEP, remaining),
                )
                await finalize_status(msg.id, status, channel, out_file, http_session, webhook_url)
                return
            except asyncio.TimeoutError:
                pass

            if msg.id not in watchers:
                return

            try:
                refreshed = await channel.fetch_message(msg.id)
                status = classify_embeds(refreshed.embeds)
                if status != "none":
                    await finalize_status(msg.id, status, channel, out_file, http_session, webhook_url)
                    return
            except discord.HTTPException:
                pass

        await finalize_status(msg.id, "none", channel, out_file, http_session, webhook_url)
    finally:
        watchers.pop(msg.id, None)


def track_task(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


@client.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    entry = watchers.get(after.id)
    if not entry or entry["resolved"]:
        return
    status = classify_embeds(after.embeds)
    if status != "none" and hasattr(client, "ctx_ready"):
        track_task(
            finalize_status(
                after.id,
                status,
                client.target_channel,
                client.out_file,
                client.http_session,
                client.webhook_url,
            )
        )


@client.event
async def on_ready():
    print(f"Logged in as {client.user} | Target channel: {CHANNEL_ID}")
    channel = client.get_channel(CHANNEL_ID) or await client.fetch_channel(CHANNEL_ID)
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)

    checks = 0
    async with aiohttp.ClientSession() as http_session:
        await send_test_webhook(http_session, client.webhook_url)

        with open(OUT_FILE, "a", encoding="utf-8") as out_file:
            client.target_channel = channel
            client.out_file = out_file
            client.http_session = http_session
            client.ctx_ready = True

            while not client.is_closed():
                if MAX_CHECKS and checks >= MAX_CHECKS:
                    break

                name = next_3c()
                if name is None:
                    print("Checked all possible 3c combinations.")
                    break

                url = f"https://guns.lol/{name}"
                try:
                    msg = await channel.send(url)
                    checks += 1
                    track_task(
                        watch_message_embed(
                            channel,
                            msg,
                            name,
                            url,
                            out_file,
                            http_session,
                            client.webhook_url,
                        )
                    )
                except discord.HTTPException as exc:
                    print(f"[ERROR] Sending {url}: {exc}")
                    await asyncio.sleep(2.5)

                await asyncio.sleep(SEND_INTERVAL)

            if background_tasks:
                await asyncio.gather(*list(background_tasks), return_exceptions=True)

    await client.close()


if __name__ == "__main__":
    if not TOKEN or TOKEN == "YOUR_DISCORD_BOT_TOKEN":
        raise SystemExit("Set DISCORD_TOKEN or replace YOUR_DISCORD_BOT_TOKEN before running.")
    client.webhook_url = prompt_webhook()
    client.run(TOKEN)
