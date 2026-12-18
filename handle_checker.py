import asyncio
import os
from pathlib import Path
import random
import re
import string

import aiohttp
import discord

TOKEN = os.environ.get("DISCORD_TOKEN", "YOUR_DISCORD_BOT_TOKEN")
CHANNEL_ID = CHANNEL_ID_HERE
HITS_WEBHOOK = os.environ.get("HITS_WEBHOOK", "").strip()

BATCH_SIZE = 5            # Number of guns.lol/<3c> URLs per Discord message
SEND_INTERVAL = 2.0       # Seconds to wait between sends
MAX_BATCHES = 0           # 0 = run until stopped (Ctrl+C)
OUT_FILE = Path.home() / "Downloads" / "guns_available.txt"

CHARS = string.ascii_lowercase + string.digits

BANNED_OR_TAKEN_PHRASES = (
"create feature-rich, customizable and modern link-in-bio pages with guns.lol",
"viewbotting",
)

Word-boundary pattern so "ban", "banned", "banning", "bans" match cleanly

BAN_WORD_RE = re.compile(r"\bbann?(?:ed|ing|s)?\b", re.IGNORECASE)

GENERIC_MARKERS = (
"guns.lol: everything you want, right here",
"guns.lol is your go-to for modern, feature-rich link-in-bio pages",
)

URL_RE = re.compile(r"https://guns\.lol/\(\[a\-z0\-9\){3})")

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

checked: set[str] = set()
pending_batches: dict[int, dict] = {}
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

def next_batch(count: int = BATCH_SIZE) -> list[str]:
batch: list[str] = []
for _ in range(count):
name = next_3c()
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

async def send_test_webhook(http_session: aiohttp.ClientSession, webhook_url: str):
payload = {
"content": "Webhook test — 3c checker started!",
"embeds": [{
"title": "TEST EMBED - guns.lol 3c Checker",
"description": "Webhook connected. Confirmed available 3cs ping @everyone.",
"color": 0x5865F2,
"fields": [
{"name": "PC Copy (example)", "value": "xyz", "inline": True},
{"name": "Mobile Copy (example)", "value": "\nxyz\n", "inline": True},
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
"description": f"Username {name} is available!",
"url": url,
"color": 0x57F287,
"fields": [
{"name": "PC Copy", "value": f"{name}", "inline": True},
{"name": "Mobile Copy", "value": f"\n{name}\n", "inline": True},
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

async def process_message_embeds(msg: discord.Message):
state = pending_batches.get(msg.id)
if not state or not hasattr(client, "ctx_ready"):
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
            client.out_file,  
            client.http_session,  
            client.webhook_url,  
        )  
    )  

if len(state["seen"]) >= len(state["names"]):  
    pending_batches.pop(msg.id, None)

@client.event
async def on_message_edit(before: discord.Message, after: discord.Message):
await process_message_embeds(after)

@client.event
async def on_ready():
if getattr(client, "loop_started", False):
print(f"[INFO] Gateway ready again as {client.user} (send loop already running)")
return
client.loop_started = True

print(f"Logged in as {client.user} | Target channel: {CHANNEL_ID} | Batch size: {BATCH_SIZE}")  
channel = client.get_channel(CHANNEL_ID) or await client.fetch_channel(CHANNEL_ID)  
OUT_FILE.parent.mkdir(parents=True, exist_ok=True)  

batches = 0  
async with aiohttp.ClientSession() as http_session:  
    await send_test_webhook(http_session, client.webhook_url)  

    with open(OUT_FILE, "a", encoding="utf-8") as out_file:  
        client.out_file = out_file  
        client.http_session = http_session  
        client.ctx_ready = True  

        while not client.is_closed():  
            if MAX_BATCHES and batches >= MAX_BATCHES:  
                break  

            names = next_batch(BATCH_SIZE)  
            if not names:  
                print("Checked all possible 3c combinations.")  
                break  

            content = "\n".join(f"https://guns.lol/{name}" for name in names)  
            try:  
                msg = await asyncio.wait_for(channel.send(content), timeout=15.0)  
                batches += 1  
                pending_batches[msg.id] = {"names": names, "seen": {}}  
                if msg.embeds:  
                    await process_message_embeds(msg)  
            except asyncio.TimeoutError:  
                print(f"[WARN] Timed out sending batch #{batches + 1} — refreshing channel...")  
                try:  
                    channel = await client.fetch_channel(CHANNEL_ID)  
                except discord.HTTPException:  
                    pass  
            except discord.HTTPException as exc:  
                print(f"[ERROR] Sending batch: {exc}")  

            await asyncio.sleep(SEND_INTERVAL)  

        if background_tasks:  
            await asyncio.gather(*list(background_tasks), return_exceptions=True)  

await client.close()

if name == "main":
if not TOKEN or TOKEN == "YOUR_DISCORD_BOT_TOKEN":
raise SystemExit("Set DISCORD_TOKEN or replace YOUR_DISCORD_BOT_TOKEN before running.")
client.webhook_url = prompt_webhook()
client.run(TOKEN)

Remove the useless comments
