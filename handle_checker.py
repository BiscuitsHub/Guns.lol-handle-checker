import asyncio
import os
from pathlib import Path
import random
import re
import string

import aiohttp
import discord

CHANNEL_ID = 1582772128267370647
HITS_WEBHOOK = os.environ.get("HITS_WEBHOOK", "").strip()

BATCH_SIZE = 5            # Number of guns.lol/<3c> URLs per Discord message per bot
SEND_INTERVAL = 2.0       # Seconds to wait between sends per bot
MAX_BATCHES = 0           # 0 = run until stopped (Ctrl+C), per bot
OUT_FILE = Path.home() / "Downloads" / "guns_available.txt"

CHARS = string.ascii_lowercase + string.digits

BANNED_OR_TAKEN_PHRASES = (
    "create feature-rich, customizable and modern link-in-bio pages with guns.lol",
    "viewbotting",
)

# Word-boundary pattern so "ban", "banned", "banning", "bans" match cleanly
BAN_WORD_RE = re.compile(r"\bbann?(?:ed|ing|s)?\b", re.IGNORECASE)

GENERIC_MARKERS = (
    "guns.lol: everything you want, right here",
    "guns.lol is your go-to for modern, feature-rich link-in-bio pages",
)

URL_RE = re.compile(r"https://guns\.lol/([a-z0-9]{3})")

checked: set[str] = set()
checked_lock = asyncio.Lock()
file_lock = asyncio.Lock()
background_tasks: set[asyncio.Task] = set()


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


def prompt_tokens() -> list[str]:
    while True:
        raw = input("How many bot tokens are you putting? ").strip()
        try:
            count = int(raw)
        except ValueError:
            print("Enter a whole number greater than 0.")
            continue
        if count >= 1:
            break
        print("Enter at least 1 token.")

    tokens: list[str] = []
    env_fallback = os.environ.get("DISCORD_TOKEN", "").strip()
    for i in range(1, count + 1):
        while True:
            prompt = f"Enter token {i} of {count}"
            if i == 1 and env_fallback and env_fallback != "YOUR_DISCORD_BOT_TOKEN":
                prompt += " (or press Enter for DISCORD_TOKEN)"
            token = input(f"{prompt}: ").strip()
            if not token and i == 1 and env_fallback and env_fallback != "YOUR_DISCORD_BOT_TOKEN":
                token = env_fallback
            if token:
                tokens.append(token)
                break
            print("Token cannot be empty.")
    return tokens


async def next_3c() -> str | None:
    total = len(CHARS) ** 3
    async with checked_lock:
        if len(checked) >= total:
            return None
        while True:
            candidate = "".join(random.choices(CHARS, k=3))
            if candidate not in checked:
                checked.add(candidate)
                return candidate


async def next_batch(count: int = BATCH_SIZE) -> list[str]:
    batch: list[str] = []
    for _ in range(count):
        name = await next_3c()
        if name is None:
            break
        batch.append(name)
    return batch


def classify_embed(emb: discord.Embed) -> str:
    text = f"{emb.title or ''} {emb.description or ''} {emb.url or ''}"
    if contains_ban_or_taken(text):
        return "taken"
    if any(marker in text.lower() for marker in GENERIC_MARKERS):
        return "available"
    return "taken"


def extract_embed_matches(embeds: list[discord.Embed], names: list[str]) -> dict[str, str]:
    name_set = set(names)
    matched: dict[str, str] = {}

    for emb in embeds:
        text = f"{emb.title or ''} {emb.description or ''} {emb.url or ''}"
        url_match = URL_RE.search(emb.url or "") or URL_RE.search(text)
        if not url_match:
            continue
        name = url_match.group(1)
        if name not in name_set:
            continue
        status = classify_embed(emb)
        if matched.get(name) != "taken":
            matched[name] = status

    return matched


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
        return "taken"


async def send_test_webhook(http_session: aiohttp.ClientSession, webhook_url: str, bot_index: int):
    payload = {
        "content": f"Webhook test — Bot #{bot_index} 3c checker started!",
        "embeds": [{
            "title": "TEST EMBED - guns.lol 3c Checker",
            "description": f"Bot #{bot_index} connected. Confirmed available 3cs ping `@everyone`.",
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
                print(f"[TEST] Bot #{bot_index} webhook test embed sent successfully.")
            else:
                print(f"[TEST WARN] Bot #{bot_index} webhook test returned HTTP {resp.status}")
    except aiohttp.ClientError as exc:
        print(f"[TEST ERR] Bot #{bot_index} webhook test failed -> {exc}")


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


def track_task(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


async def report_name(
    name: str,
    embed_status: str | None,
    out_file,
    http_session: aiohttp.ClientSession,
    webhook_url: str,
):
    url = f"https://guns.lol/{name}"
    if embed_status == "taken":
        print(f"[TAKEN] {name}")
        return

    status = await check_page_with_aiohttp(http_session, url)
    if status == "available":
        async with file_lock:
            out_file.write(f"{name}\n")
            out_file.flush()
        print(f"[AVAILABLE] {name}")
        await send_hit_webhook(http_session, webhook_url, name, url)
    else:
        print(f"[TAKEN] {name}")


class CheckerBot(discord.Client):
    def __init__(
        self,
        bot_index: int,
        ready_event: asyncio.Event,
        webhook_gate: asyncio.Event,
        out_file,
        http_session: aiohttp.ClientSession,
    ):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.bot_index = bot_index
        self.ready_event = ready_event
        self.webhook_gate = webhook_gate
        self.webhook_url: str = ""
        self.out_file = out_file
        self.http_session = http_session
        self.pending_batches: dict[int, dict] = {}
        self.loop_started = False

    async def process_message_embeds(self, msg: discord.Message):
        state = self.pending_batches.get(msg.id)
        if not state or not self.webhook_url:
            return

        matched = extract_embed_matches(msg.embeds, state["names"])
        newly_seen = [name for name, status in matched.items() if name not in state["seen"]]
        if not newly_seen:
            return

        for name in newly_seen:
            state["seen"][name] = matched[name]
            track_task(
                report_name(
                    name,
                    matched[name],
                    self.out_file,
                    self.http_session,
                    self.webhook_url,
                )
            )

        if len(state["seen"]) >= len(state["names"]):
            self.pending_batches.pop(msg.id, None)

    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        await self.process_message_embeds(after)

    async def on_ready(self):
        if self.loop_started:
            print(f"[INFO] Bot #{self.bot_index} reconnected as {self.user}")
            return
        self.loop_started = True

        print(f"[BOT #{self.bot_index}] Logged in as {self.user}")
        self.ready_event.set()

        await self.webhook_gate.wait()

        channel = self.get_channel(CHANNEL_ID) or await self.fetch_channel(CHANNEL_ID)
        await send_test_webhook(self.http_session, self.webhook_url, self.bot_index)

        batches = 0
        while not self.is_closed():
            if MAX_BATCHES and batches >= MAX_BATCHES:
                break

            names = await next_batch(BATCH_SIZE)
            if not names:
                print(f"[BOT #{self.bot_index}] Checked all possible 3c combinations.")
                break

            content = "\n".join(f"https://guns.lol/{name}" for name in names)
            try:
                msg = await asyncio.wait_for(channel.send(content), timeout=15.0)
                batches += 1
                self.pending_batches[msg.id] = {"names": names, "seen": {}}
                if msg.embeds:
                    await self.process_message_embeds(msg)
            except asyncio.TimeoutError:
                print(f"[BOT #{self.bot_index} WARN] Timed out sending batch #{batches + 1} — refreshing channel...")
                try:
                    channel = await self.fetch_channel(CHANNEL_ID)
                except discord.HTTPException:
                    pass
            except discord.HTTPException as exc:
                print(f"[BOT #{self.bot_index} ERROR] Sending batch: {exc}")

            await asyncio.sleep(SEND_INTERVAL)

        await self.close()


async def run_all_bots(tokens: list[str]):
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ready_events = [asyncio.Event() for _ in tokens]
    webhook_gate = asyncio.Event()

    async with aiohttp.ClientSession() as http_session:
        with open(OUT_FILE, "a", encoding="utf-8") as out_file:
            bots = [
                CheckerBot(
                    bot_index=idx + 1,
                    ready_event=ready_events[idx],
                    webhook_gate=webhook_gate,
                    out_file=out_file,
                    http_session=http_session,
                )
                for idx in range(len(tokens))
            ]

            bot_tasks = [
                asyncio.create_task(bot.start(token))
                for bot, token in zip(bots, tokens)
            ]

            try:
                print(f"Logging in {len(bots)} bots...")
                await asyncio.gather(*(ev.wait() for ev in ready_events))

                webhook_url = await asyncio.to_thread(prompt_webhook)
                for bot in bots:
                    bot.webhook_url = webhook_url
                webhook_gate.set()

                await asyncio.gather(*bot_tasks)
            finally:
                for task in bot_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*bot_tasks, return_exceptions=True)

            if background_tasks:
                await asyncio.gather(*list(background_tasks), return_exceptions=True)


if __name__ == "__main__":
    tokens = prompt_tokens()
    try:
        asyncio.run(run_all_bots(tokens))
    except KeyboardInterrupt:
        print("\nStopped.")
