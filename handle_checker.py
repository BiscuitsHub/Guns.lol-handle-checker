import asyncio
import json
import os
from pathlib import Path
import random
import re
import string

import aiohttp
import discord

HITS_WEBHOOK = os.environ.get("HITS_WEBHOOK", "").strip()

BATCH_SIZE = 5            # Number of guns.lol/<handle> URLs per Discord message per bot
SEND_INTERVAL = 2.5       # Seconds to wait between sends per bot
MAX_BATCHES = 0           # 0 = run until stopped (Ctrl+C), per bot
OUT_FILE = Path.home() / "Downloads" / "guns_available.txt"
CONFIG_FILE = Path.home() / ".guns_checker_config.json"

# Placeholder for extra/custom Datamuse seed words (edit as desired)
SEED_WORDS_PLACEHOLDER: list[str] = [
    # "shadow", "velvet", "ember",
]

DEFAULT_SEED_WORDS: list[str] = [
    "beautiful",
    "quiet",
    "noise",
    "hell",
    "heaven",
    "angel",
    "nature",
]

CHARS = string.ascii_lowercase + string.digits
VALID_CHAR_MODES = ("2", "3", "4", "both")
VALID_WORD_LENGTHS = ("3", "4", "both")
VALID_WORD_TYPES = ("random", "adjectives", "nouns")

BANNED_OR_TAKEN_PHRASES = (
    "create feature-rich, customizable and modern link-in-bio pages with guns.lol",
    "viewbotting",
)

# Word-boundary pattern so "ban", "banned", "banning", "bans" match cleanly
BAN_WORD_RE = re.compile(r"\bbann?(?:ed|ing|s)?\b", re.IGNORECASE)
CLAIM_WORD_RE = re.compile(r"\bclaim\b", re.IGNORECASE)

GENERIC_MARKERS = (
    "guns.lol: everything you want, right here",
    "guns.lol is your go-to for modern, feature-rich link-in-bio pages",
)

URL_RE = re.compile(r"https://guns\.lol/([a-z0-9]{2,32})")
WORD_CLEAN_RE = re.compile(r"^[a-z]{3,4}$")

checked_chars: dict[int, set[str]] = {2: set(), 3: set(), 4: set()}
checked_words: dict[int, set[str]] = {3: set(), 4: set()}
word_queues: dict[int, list[str]] = {3: [], 4: []}

state_lock = asyncio.Lock()
file_lock = asyncio.Lock()
background_tasks: set[asyncio.Task] = set()


def get_default_seeds() -> list[str]:
    merged: list[str] = []
    for w in DEFAULT_SEED_WORDS + SEED_WORDS_PLACEHOLDER:
        cleaned = re.sub(r"[^a-z]", "", w.strip().lower())
        if cleaned and cleaned not in merged:
            merged.append(cleaned)
    return merged


def contains_ban_or_taken(text: str) -> bool:
    lowered = text.lower()
    if any(phrase in lowered for phrase in BANNED_OR_TAKEN_PHRASES):
        return True
    return bool(BAN_WORD_RE.search(text))


def contains_claim(text: str) -> bool:
    return bool(CLAIM_WORD_RE.search(text))


def load_saved_config() -> dict | None:
    if not CONFIG_FILE.exists():
        return None
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    channel_id = data.get("channel_id")
    tokens = data.get("tokens")
    target_kind = data.get("target_kind", "chars")
    char_mode = data.get("char_mode", "both")
    word_length = data.get("word_length", "both")
    word_type = data.get("word_type", "random")
    seed_words = data.get("seed_words", get_default_seeds())
    webhook_url = data.get("webhook_url", "")

    if not isinstance(channel_id, int) or channel_id <= 0:
        return None
    if not isinstance(tokens, list) or not tokens or not all(isinstance(t, str) and t.strip() for t in tokens):
        return None
    if target_kind not in ("chars", "words"):
        target_kind = "chars"
    if char_mode not in VALID_CHAR_MODES:
        char_mode = "both"
    if word_length not in VALID_WORD_LENGTHS:
        word_length = "both"
    if word_type not in VALID_WORD_TYPES:
        word_type = "random"
    if not isinstance(seed_words, list) or not seed_words:
        seed_words = get_default_seeds()
    else:
        seed_words = [re.sub(r"[^a-z]", "", str(w).strip().lower()) for w in seed_words]
        seed_words = [w for w in seed_words if w] or get_default_seeds()
    if not isinstance(webhook_url, str):
        webhook_url = ""

    return {
        "channel_id": channel_id,
        "tokens": [t.strip() for t in tokens],
        "target_kind": target_kind,
        "char_mode": char_mode,
        "word_length": word_length,
        "word_type": word_type,
        "seed_words": seed_words,
        "webhook_url": webhook_url.strip(),
    }


def save_config(cfg: dict):
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        try:
            os.chmod(CONFIG_FILE, 0o600)
        except OSError:
            pass
    except OSError as exc:
        print(f"[WARN] Could not save config to {CONFIG_FILE}: {exc}")


def mask_token(token: str) -> str:
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def prompt_setup_choice(saved: dict) -> bool:
    tokens_preview = ", ".join(mask_token(t) for t in saved["tokens"])
    webhook_preview = "set" if saved.get("webhook_url") or HITS_WEBHOOK else "prompt after login"
    if saved["target_kind"] == "words":
        target_summary = (
            f"words ({saved['word_length']}-char {saved['word_type']}, "
            f"seeds: {', '.join(saved['seed_words'][:5])}{'...' if len(saved['seed_words']) > 5 else ''})"
        )
    else:
        target_summary = f"chars ({saved['char_mode']})"

    print("\nSaved setup found:")
    print(f"  Channel ID : {saved['channel_id']}")
    print(f"  Tokens     : {len(saved['tokens'])} ({tokens_preview})")
    print(f"  Target     : {target_summary}")
    print(f"  Webhook    : {webhook_preview}")

    while True:
        choice = input("[1] use current setup  [2] make a new one: ").strip().lower()
        if choice in ("1", "use", "current", "use current setup", "y", "yes"):
            return True
        if choice in ("2", "new", "make a new one", "n", "no"):
            return False
        print("Enter 1 (use current setup) or 2 (make a new one).")


def prompt_channel_id() -> int:
    env_channel = os.environ.get("CHANNEL_ID", "").strip()
    while True:
        prompt = "Enter target Discord channel ID"
        if env_channel:
            prompt += f" (or press Enter for {env_channel})"
        raw = input(f"{prompt}: ").strip()
        if not raw and env_channel:
            raw = env_channel
        try:
            channel_id = int(raw)
        except ValueError:
            print("Enter a valid numeric Discord channel ID.")
            continue
        if channel_id > 0:
            return channel_id
        print("Channel ID must be greater than 0.")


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


def prompt_target_kind() -> str:
    while True:
        choice = input("Check characters or Datamuse words (chars/words)? ").strip().lower()
        if choice in ("c", "char", "chars", "characters", "1"):
            return "chars"
        if choice in ("w", "word", "words", "datamuse", "2"):
            return "words"
        print("Enter chars or words.")


def prompt_char_mode() -> str:
    while True:
        choice = input("Character mix: 2, 3, 4, or both (2/3/4/both)? ").strip().lower()
        if choice in ("2", "2c", "2-char", "2char"):
            return "2"
        if choice in ("3", "3c", "3-char", "3char"):
            return "3"
        if choice in ("4", "4c", "4-char", "4char"):
            return "4"
        if choice in ("both", "b", "all"):
            return "both"
        print("Enter 2, 3, 4, or both.")


def prompt_word_length() -> str:
    while True:
        choice = input("Word length: 3 character words, 4 character words, or both (3/4/both)? ").strip().lower()
        if choice in ("3", "3w", "3-letter", "3 char", "3 character"):
            return "3"
        if choice in ("4", "4w", "4-letter", "4 char", "4 character"):
            return "4"
        if choice in ("both", "b", "34", "43"):
            return "both"
        print("Enter 3, 4, or both.")


def prompt_word_type() -> str:
    while True:
        choice = input("Word pool: random words, adjectives, or nouns (random/adjectives/nouns)? ").strip().lower()
        if choice in ("r", "rand", "random", "1"):
            return "random"
        if choice in ("a", "adj", "adjective", "adjectives", "2"):
            return "adjectives"
        if choice in ("n", "noun", "nouns", "3"):
            return "nouns"
        print("Enter random, adjectives, or nouns.")


def prompt_seed_words(saved_seeds: list[str] | None = None) -> list[str]:
    defaults = saved_seeds or get_default_seeds()
    print(f"Default/saved seeds: {', '.join(defaults)}")
    raw = input(
        "Enter custom seed words separated by '-', ',' or spaces (or press Enter to keep defaults): "
    ).strip()
    if not raw:
        return defaults
    parts = re.split(r"[\s,;-]+", raw.lower())
    seeds = [re.sub(r"[^a-z]", "", p) for p in parts]
    seeds = [s for s in seeds if s]
    return seeds if seeds else defaults


def prompt_webhook(fallback_webhook: str = "") -> str:
    if HITS_WEBHOOK:
        return HITS_WEBHOOK
    if fallback_webhook.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
        return fallback_webhook
    while True:
        url = input("Enter your hits Discord webhook URL: ").strip()
        if url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
            return url
        print("Invalid Discord webhook URL. Must start with https://discord.com/api/webhooks/")


def next_char_handle(length: int) -> str | None:
    seen = checked_chars[length]
    total = len(CHARS) ** length
    if len(seen) >= total:
        return None
    while True:
        candidate = "".join(random.choices(CHARS, k=length))
        if candidate not in seen:
            seen.add(candidate)
            return candidate


async def fetch_datamuse_words(
    http_session: aiohttp.ClientSession,
    length: int,
    word_type: str,
    seeds: list[str],
) -> list[str]:
    pattern = "?" * length
    letter = random.choice(string.ascii_lowercase)
    params_list: list[dict[str, str]] = []

    if word_type == "random":
        params_list.append({"sp": f"{letter}{pattern[1:]}", "max": "1000"})
        if seeds:
            params_list.append({"rel_trg": random.choice(seeds), "max": "500"})
    else:
        pos = "adj" if word_type == "adjectives" else "n"
        params_list.append({"sp": f"{letter}{pattern[1:]}", "md": "p", "max": "1000"})
        if seeds:
            params_list.append({"topics": random.choice(seeds), "md": "p", "max": "500"})

    collected: list[str] = []
    seen_local: set[str] = set()

    for params in params_list:
        try:
            async with http_session.get(
                "https://api.datamuse.com/words",
                params=params,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    continue
                items = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            continue

        if not isinstance(items, list):
            continue

        for item in items:
            if not isinstance(item, dict):
                continue
            word = str(item.get("word", "")).strip().lower()
            if len(word) != length or not WORD_CLEAN_RE.match(word):
                continue
            if word_type in ("adjectives", "nouns"):
                tags = item.get("tags") or []
                required_tag = "adj" if word_type == "adjectives" else "n"
                if required_tag not in tags:
                    continue
            if word not in seen_local:
                seen_local.add(word)
                collected.append(word)

    random.shuffle(collected)
    return collected


async def ensure_word_queue(
    http_session: aiohttp.ClientSession,
    length: int,
    word_type: str,
    seeds: list[str],
    min_needed: int,
):
    if len(word_queues[length]) >= min_needed:
        return
    for _ in range(3):
        fetched = await fetch_datamuse_words(http_session, length, word_type, seeds)
        for w in fetched:
            if w not in checked_words[length] and w not in word_queues[length]:
                word_queues[length].append(w)
        if len(word_queues[length]) >= min_needed:
            break


async def next_scheduled_batch(
    cfg: dict,
    batch_index: int,
    http_session: aiohttp.ClientSession,
) -> tuple[str, list[str]]:
    async with state_lock:
        if cfg["target_kind"] == "chars":
            mode = cfg["char_mode"]
            if mode == "both":
                order = [3, 4, 2]
                lengths = [order[batch_index % len(order)]] + [x for x in order if x != order[batch_index % len(order)]]
            else:
                lengths = [int(mode)]

            for length in lengths:
                batch: list[str] = []
                for _ in range(BATCH_SIZE):
                    cand = next_char_handle(length)
                    if cand is None:
                        break
                    batch.append(cand)
                if batch:
                    return f"{length}c", batch
            return "chars", []

        # Datamuse words mode
        word_length = cfg["word_length"]
        word_type = cfg["word_type"]
        seeds = cfg["seed_words"]

        if word_length == "both":
            primary = 4 if batch_index % 2 == 0 else 3
            secondary = 3 if primary == 4 else 4
            order = [primary, secondary]
        else:
            order = [int(word_length)]

        for length in order:
            await ensure_word_queue(http_session, length, word_type, seeds, BATCH_SIZE)
            batch: list[str] = []
            while word_queues[length] and len(batch) < BATCH_SIZE:
                word = word_queues[length].pop(0)
                if word not in checked_words[length]:
                    checked_words[length].add(word)
                    batch.append(word)
            if batch:
                return f"{length}w-{word_type}", batch

        return "words", []


def classify_embed(emb: discord.Embed) -> str:
    text = f"{emb.title or ''} {emb.description or ''} {emb.url or ''}"
    if contains_ban_or_taken(text):
        return "taken"
    if any(marker in text.lower() for marker in GENERIC_MARKERS):
        return "candidate"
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
            body = await resp.text(errors="ignore")
            if contains_ban_or_taken(body):
                return "taken"
            if contains_claim(body):
                return "available"
            return "taken"
    except aiohttp.ClientError:
        return "taken"


async def send_test_webhook(http_session: aiohttp.ClientSession, webhook_url: str, bot_index: int, cfg: dict):
    desc = (
        f"Bot #{bot_index} connected ({cfg['target_kind']}: "
        f"{cfg['word_length']}-char {cfg['word_type'] if cfg['target_kind'] == 'words' else cfg['char_mode']})."
    )
    payload = {
        "content": f"Webhook test — Bot #{bot_index} checker started!",
        "embeds": [{
            "title": "TEST EMBED - guns.lol Checker",
            "description": desc,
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
            "title": f"AVAILABLE - {len(name)}C (guns.lol)",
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
        cfg: dict,
        ready_event: asyncio.Event,
        webhook_gate: asyncio.Event,
        out_file,
        http_session: aiohttp.ClientSession,
    ):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.bot_index = bot_index
        self.cfg = cfg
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

        channel = self.get_channel(self.cfg["channel_id"]) or await self.fetch_channel(self.cfg["channel_id"])
        await send_test_webhook(self.http_session, self.webhook_url, self.bot_index, self.cfg)

        batches = 0
        while not self.is_closed():
            if MAX_BATCHES and batches >= MAX_BATCHES:
                break

            label, names = await next_scheduled_batch(self.cfg, batches, self.http_session)
            if not names:
                print(f"[BOT #{self.bot_index}] Exhausted candidates for {label}.")
                break

            content = "\n".join(f"https://guns.lol/{name}" for name in names)
            try:
                msg = await asyncio.wait_for(channel.send(content), timeout=15.0)
                batches += 1
                self.pending_batches[msg.id] = {"names": names, "label": label, "seen": {}}
                if msg.embeds:
                    await self.process_message_embeds(msg)
            except asyncio.TimeoutError:
                print(f"[BOT #{self.bot_index} WARN] Timed out sending batch #{batches + 1} — refreshing channel...")
                try:
                    channel = await self.fetch_channel(self.cfg["channel_id"])
                except discord.HTTPException:
                    pass
            except discord.HTTPException as exc:
                print(f"[BOT #{self.bot_index} ERROR] Sending batch: {exc}")

            await asyncio.sleep(SEND_INTERVAL)

        await self.close()


async def run_all_bots(cfg: dict, is_new_setup: bool):
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tokens = cfg["tokens"]
    ready_events = [asyncio.Event() for _ in tokens]
    webhook_gate = asyncio.Event()

    async with aiohttp.ClientSession() as http_session:
        with open(OUT_FILE, "a", encoding="utf-8") as out_file:
            bots = [
                CheckerBot(
                    bot_index=idx + 1,
                    cfg=cfg,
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

                fallback_webhook = "" if is_new_setup else cfg.get("webhook_url", "")
                webhook_url = await asyncio.to_thread(prompt_webhook, fallback_webhook)
                cfg["webhook_url"] = webhook_url
                save_config(cfg)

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
    saved = load_saved_config()
    if saved and prompt_setup_choice(saved):
        cfg = dict(saved)
        is_new_setup = False
    else:
        channel_id = prompt_channel_id()
        tokens = prompt_tokens()
        target_kind = prompt_target_kind()

        char_mode = "both"
        word_length = "both"
        word_type = "random"
        seed_words = get_default_seeds()

        if target_kind == "chars":
            char_mode = prompt_char_mode()
        else:
            word_length = prompt_word_length()
            word_type = prompt_word_type()
            seed_words = prompt_seed_words(saved["seed_words"] if saved else None)

        cfg = {
            "channel_id": channel_id,
            "tokens": tokens,
            "target_kind": target_kind,
            "char_mode": char_mode,
            "word_length": word_length,
            "word_type": word_type,
            "seed_words": seed_words,
            "webhook_url": "",
        }
        is_new_setup = True

    try:
        asyncio.run(run_all_bots(cfg, is_new_setup))
    except KeyboardInterrupt:
        print("\nStopped.")