import asyncio
import json
import os
import time
from pathlib import Path
import random
import re
import string
import sys

import aiohttp
import discord

try:
    import colorama
    from colorama import Fore, Style

    try:
        colorama.just_fix_windows_console()  # enables ANSI on Windows terminals
    except AttributeError:
        colorama.init()
    COLORAMA_OK = True
except ImportError:
    COLORAMA_OK = False

    class _NoColor:
        def __getattr__(self, _name: str) -> str:
            return ""

    Fore = _NoColor()
    Style = _NoColor()

HITS_WEBHOOK = os.environ.get("HITS_WEBHOOK", "").strip()

BATCH_SIZE = 5            # Number of guns.lol/<handle> URLs per Discord message per bot
SEND_INTERVAL = 4       # Seconds to wait between sends per bot
MAX_BATCHES = 0           # Batches per bot before stopping (0 = unlimited); drives the [sent/total] counter
OUT_FILE = Path.home() / "Downloads" / "guns_available.txt"
CONFIG_FILE = Path.home() / ".guns_checker_config.json"

# ------------------- display settings -------------------
SHOW_BANNER = True       # ASCII banner on startup
SHOW_TAKEN = False       # False = console shows only AVAILABLE hits (taken still counted)
SHOW_BATCH_STATS = True  # batch stats after every batch a bot sends
LIVE_STATS_LINE = True   # True = one stats line rewritten in place; False = new line per batch
BEEP_ON_HIT = True       # terminal bell when a handle turns out to be available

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
VALID_HANDLE_MODES = ("3", "4", "5", "both")
VALID_WORD_MODES = ("words", "nouns", "adjectives")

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
WORD_CLEAN_RE = re.compile(r"^[a-z]{3,16}$")

checked_handles: dict[int, set[str]] = {3: set(), 4: set(), 5: set()}
checked_words: set[str] = set()
word_queue: list[str] = []

state_lock = asyncio.Lock()
file_lock = asyncio.Lock()
background_tasks: set[asyncio.Task] = set()


# ------------------- stats & console output -------------------
stats = {
    "started": None,
    "total_batches": 0,
    "batches_sent": 0,
    "names_sent": 0,
    "names_checked": 0,
    "available": 0,
    "taken": 0,
}
stats_lock = asyncio.Lock()

BANNER_ART = """\
 ██████╗ ██╗   ██╗███╗   ██╗███████╗   ██╗      ██████╗ ██╗
██╔════╝ ██║   ██║████╗  ██║██╔════╝   ██║     ██╔═══██╗██║
██║  ███╗██║   ██║██╔██╗ ██║███████╗   ██║     ██║   ██║██║
██║   ██║██║   ██║██║╚██╗██║╚════██║   ██║     ██║   ██║██║
╚██████╔╝╚██████╔╝██║ ╚████║███████║██╗███████╗╚██████╔╝███████╗
 ╚═════╝  ╚═════╝ ╚═╝  ╚═══╝╚══════╝╚═╝╚══════╝ ╚═════╝ ╚══════╝"""


def _stamp() -> str:
    return time.strftime("%H:%M:%S")


# --- live single-line stats: rewrites the same console line in place ---
_CLEAR_LINE = "\r\x1b[2K"  # carriage return + erase entire line
_live_stats_text: str = ""
_live_stats_active: bool = False


def _render_stats_line() -> str:
    total = stats["total_batches"] or "?"
    return (
        f"{Fore.MAGENTA}[{stats['batches_sent']}/{total}]{Style.RESET_ALL} | "
        f"checked {stats['names_checked']} | "
        f"hits {Fore.GREEN}{Style.BRIGHT}{stats['available']}{Style.RESET_ALL}"
    )


def _write_live_line(text: str):
    global _live_stats_text, _live_stats_active
    if not LIVE_STATS_LINE:
        return
    sys.stdout.write(_CLEAR_LINE + text)
    sys.stdout.flush()
    _live_stats_text = text
    _live_stats_active = True


def _end_live_line():
    """Close the live stats line so following output starts on a fresh line."""
    global _live_stats_text, _live_stats_active
    if _live_stats_active:
        sys.stdout.write("\n")
        sys.stdout.flush()
    _live_stats_text = ""
    _live_stats_active = False


def emit(line: str):
    """Print a normal log line without destroying the live stats line."""
    if LIVE_STATS_LINE and _live_stats_active:
        sys.stdout.write(_CLEAR_LINE + line + "\n" + _live_stats_text)
        sys.stdout.flush()
    else:
        print(line)


def refresh_stats_line():
    """Redraw the live stats line with the current counters (no-op if not shown)."""
    if LIVE_STATS_LINE and _live_stats_active:
        _write_live_line(_render_stats_line())


def log_info(msg: str):
    emit(f"{Style.DIM}{_stamp()}{Style.RESET_ALL} {Fore.CYAN}[INFO]{Style.RESET_ALL} {msg}")


def log_warn(msg: str):
    emit(f"{Style.DIM}{_stamp()}{Style.RESET_ALL} {Fore.YELLOW}[WARN]{Style.RESET_ALL} {msg}")


def log_err(msg: str):
    emit(f"{Style.DIM}{_stamp()}{Style.RESET_ALL} {Fore.RED}[ERR]{Style.RESET_ALL} {msg}")


def log_bot(idx: int, msg: str, kind: str = "info"):
    color, tag = {
        "info": (Fore.CYAN, ""),
        "warn": (Fore.YELLOW, " WARN"),
        "err": (Fore.RED, " ERR"),
    }[kind]
    emit(f"{Style.DIM}{_stamp()}{Style.RESET_ALL} {color}[BOT #{idx}{tag}]{Style.RESET_ALL} {msg}")


def log_taken(name: str):
    if not SHOW_TAKEN:
        return
    emit(
        f"{Style.DIM}{_stamp()}{Style.RESET_ALL} "
        f"{Fore.RED}[TAKEN]{Style.RESET_ALL} {Style.DIM}{name}{Style.RESET_ALL}"
    )


async def log_hit(name: str, url: str):
    async with stats_lock:
        stats["available"] += 1
        hit_no = stats["available"]
    bell = "\a" if BEEP_ON_HIT else ""
    emit(
        f"{bell}{Style.DIM}{_stamp()}{Style.RESET_ALL} "
        f"{Fore.GREEN}{Style.BRIGHT}[HIT #{hit_no}]{Style.RESET_ALL} "
        f"{Fore.WHITE}{Style.BRIGHT}{name}{Style.RESET_ALL} "
        f"{Style.DIM}->{Style.RESET_ALL} {Fore.CYAN}{url}{Style.RESET_ALL}"
    )
    refresh_stats_line()


async def log_batch_line(bot_index: int, batch_no: int, sent: int, label: str):
    async with stats_lock:
        snap = dict(stats)
    if LIVE_STATS_LINE:
        # rewrite the same console line instead of stacking a new one per batch
        _write_live_line(_render_stats_line())
        return
    emit(
        f"{Style.DIM}{_stamp()}{Style.RESET_ALL} "
        f"{Fore.MAGENTA}[BATCH]{Style.RESET_ALL} "
        f"[{snap['batches_sent']}/{snap['total_batches'] or '?'}] "
        f"bot #{bot_index} batch #{batch_no} [{label}] - sent {sent} | "
        f"checked {snap['names_checked']} | "
        f"hits {Fore.GREEN}{Style.BRIGHT}{snap['available']}{Style.RESET_ALL}"
    )


def print_banner():
    if not SHOW_BANNER:
        return
    row_colors = (
        Fore.RED,
        Fore.LIGHTRED_EX,
        Fore.LIGHTRED_EX,
        Fore.LIGHTYELLOW_EX,
        Fore.LIGHTYELLOW_EX,
        Fore.YELLOW,
    )
    print()
    for row, color in zip(BANNER_ART.splitlines(), row_colors):
        print(f"{Style.BRIGHT}{color}{row}{Style.RESET_ALL}")
    print()
    print(f"{'':>20}{Style.BRIGHT}available handle checker{Style.RESET_ALL}")
    print(f"{'':>20}{Style.DIM}random handles + datamuse | hits ping @everyone{Style.RESET_ALL}")
    print(f"{Style.DIM}{'-' * 64}{Style.RESET_ALL}")


def print_config_summary(cfg: dict):
    if cfg["source_type"] == "handles":
        detail = f"random handles ({cfg['handle_mode']})"
    else:
        seeds_preview = ", ".join(cfg["seed_words"][:5])
        if len(cfg["seed_words"]) > 5:
            seeds_preview += "..."
        detail = f"datamuse ({cfg['word_mode']}, seeds: {seeds_preview})"

    webhook_state = "set" if (cfg.get("webhook_url") or HITS_WEBHOOK) else "prompt after login"
    rows = [
        ("Mode", detail, ""),
        ("Channel ID", str(cfg["channel_id"]), ""),
        ("Bot tokens", str(len(cfg["tokens"])), ""),
        ("Batch size", f"{BATCH_SIZE} every {SEND_INTERVAL}s", ""),
        ("Webhook", webhook_state, ""),
        ("Output file", str(OUT_FILE), Fore.CYAN),
    ]
    print(f"{Style.DIM}{'-' * 64}{Style.RESET_ALL}")
    for label, value, color in rows:
        print(f"  {Fore.CYAN}{label:<11}{Style.RESET_ALL} {color}{value}{Style.RESET_ALL}")
    print(f"{Style.DIM}{'-' * 64}{Style.RESET_ALL}")


def print_session_summary():
    _end_live_line()
    if stats["started"] is None:
        return
    elapsed = max(0, int(time.time() - stats["started"]))
    hh, rem = divmod(elapsed, 3600)
    mm, ss = divmod(rem, 60)
    checked = stats["names_checked"]
    hits = stats["available"]
    taken = stats["taken"]
    rate = f"{hits / checked * 100:.1f}%" if checked else "-"
    saved_to = OUT_FILE.name

    W = 47

    def row(label: str, value: str, color: str = "") -> str:
        value = str(value)
        if len(value) > 29:
            value = "..." + value[-26:]
        padded = f"{value:>29}"
        if color:
            padded = f"{color}{padded}{Style.RESET_ALL}"
        return f"{Fore.CYAN}║{Style.RESET_ALL} {label:<16}{padded} {Fore.CYAN}║{Style.RESET_ALL}"

    print()
    print(f"{Fore.CYAN}╔{'═' * W}╗{Style.RESET_ALL}")
    print(f"{Fore.CYAN}║{Style.RESET_ALL}{Style.BRIGHT}{'SESSION SUMMARY'.center(W)}{Style.RESET_ALL}{Fore.CYAN}║{Style.RESET_ALL}")
    print(f"{Fore.CYAN}╠{'═' * W}╣{Style.RESET_ALL}")
    for label, value, color in (
        ("Runtime", f"{hh:02d}:{mm:02d}:{ss:02d}", ""),
        ("Batches sent", f"{stats['batches_sent']}/{stats['total_batches'] or '?'}  ({stats['names_sent']} handles)", ""),
        ("Names checked", str(checked), ""),
        ("Available hits", str(hits), f"{Fore.GREEN}{Style.BRIGHT}"),
        ("Taken", str(taken), ""),
        ("Hit rate", rate, Fore.YELLOW),
        ("Saved to", saved_to, Fore.CYAN),
    ):
        print(row(label, value, color))
    print(f"{Fore.CYAN}╚{'═' * W}╝{Style.RESET_ALL}")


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
    source_type = data.get("source_type", "handles")
    handle_mode = data.get("handle_mode", "both")
    word_mode = data.get("word_mode", "words")
    seed_words = data.get("seed_words", get_default_seeds())
    webhook_url = data.get("webhook_url", "")

    if not isinstance(channel_id, int) or channel_id <= 0:
        return None
    if not isinstance(tokens, list) or not tokens or not all(isinstance(t, str) and t.strip() for t in tokens):
        return None
    if source_type not in ("handles", "datamuse"):
        source_type = "handles"
    if handle_mode not in VALID_HANDLE_MODES:
        handle_mode = "both"
    if word_mode not in VALID_WORD_MODES:
        word_mode = "words"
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
        "source_type": source_type,
        "handle_mode": handle_mode,
        "word_mode": word_mode,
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
        log_warn(f"could not save config to {CONFIG_FILE}: {exc}")


def mask_token(token: str) -> str:
    if len(token) <= 10:
        return "***"
    return f"{token[:6]}...{token[-4:]}"


def prompt_setup_choice(saved: dict) -> bool:
    tokens_preview = ", ".join(mask_token(t) for t in saved["tokens"])
    webhook_preview = "set" if saved.get("webhook_url") or HITS_WEBHOOK else "prompt after login"
    if saved["source_type"] == "datamuse":
        seeds_preview = ", ".join(saved["seed_words"][:5])
        if len(saved["seed_words"]) > 5:
            seeds_preview += "..."
        mode_summary = f"datamuse ({saved['word_mode']}, seeds: {seeds_preview})"
    else:
        mode_summary = f"random handles ({saved['handle_mode']})"

    print("\nSaved setup found:")
    print(f"  Channel ID : {saved['channel_id']}")
    print(f"  Tokens     : {len(saved['tokens'])} ({tokens_preview})")
    print(f"  Mode       : {mode_summary}")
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


def prompt_source_type() -> str:
    while True:
        choice = input("Choose [1] random handles (3, 4, 5) or [2] datamuse (words/nouns/adjectives): ").strip().lower()
        if choice in ("1", "handles", "handle", "random", "r"):
            return "handles"
        if choice in ("2", "datamuse", "words", "word", "d"):
            return "datamuse"
        print("Enter 1 (handles) or 2 (datamuse).")


def prompt_handle_mode() -> str:
    while True:
        choice = input("Random handle length: 3, 4, 5, or both (3/4/5/both)? ").strip().lower()
        if choice in ("3", "3c", "3-char", "3char"):
            return "3"
        if choice in ("4", "4c", "4-char", "4char"):
            return "4"
        if choice in ("5", "5c", "5-char", "5char"):
            return "5"
        if choice in ("both", "b", "mix", "all"):
            return "both"
        print("Enter 3, 4, 5, or both.")


def prompt_word_mode() -> str:
    while True:
        choice = input("Datamuse type: words, nouns, or adjectives (words/nouns/adjectives)? ").strip().lower()
        if choice in ("w", "word", "words", "1"):
            return "words"
        if choice in ("n", "noun", "nouns", "2"):
            return "nouns"
        if choice in ("a", "adj", "adjective", "adjectives", "3"):
            return "adjectives"
        print("Enter words, nouns, or adjectives.")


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


def next_random_handle(length: int) -> str | None:
    seen = checked_handles[length]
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
    word_mode: str,
    seeds: list[str],
) -> list[str]:
    letter = random.choice(string.ascii_lowercase)
    params_list: list[dict[str, str]] = []

    if word_mode == "words":
        params_list.append({"sp": f"{letter}*", "max": "1000"})
        if seeds:
            params_list.append({"rel_trg": random.choice(seeds), "max": "500"})
    else:
        params_list.append({"sp": f"{letter}*", "md": "p", "max": "1000"})
        if seeds:
            params_list.append({"topics": random.choice(seeds), "md": "p", "max": "500"})

    required_tag = "adj" if word_mode == "adjectives" else ("n" if word_mode == "nouns" else "")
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
            if not WORD_CLEAN_RE.match(word):
                continue
            if required_tag:
                tags = item.get("tags") or []
                if required_tag not in tags:
                    continue
            if word not in seen_local:
                seen_local.add(word)
                collected.append(word)

    random.shuffle(collected)
    return collected


async def ensure_word_queue(
    http_session: aiohttp.ClientSession,
    word_mode: str,
    seeds: list[str],
    min_needed: int,
):
    if len(word_queue) >= min_needed:
        return
    for _ in range(3):
        fetched = await fetch_datamuse_words(http_session, word_mode, seeds)
        for w in fetched:
            if w not in checked_words and w not in word_queue:
                word_queue.append(w)
        if len(word_queue) >= min_needed:
            break


async def next_scheduled_batch(
    cfg: dict,
    batch_index: int,
    http_session: aiohttp.ClientSession,
) -> tuple[str, list[str]]:
    async with state_lock:
        if cfg["source_type"] == "handles":
            mode = cfg["handle_mode"]
            if mode == "both":
                order = [3, 4, 5]
                start = order[batch_index % len(order)]
                lengths = [start] + [x for x in order if x != start]
            else:
                lengths = [int(mode)]

            for length in lengths:
                batch: list[str] = []
                for _ in range(BATCH_SIZE):
                    cand = next_random_handle(length)
                    if cand is None:
                        break
                    batch.append(cand)
                if batch:
                    return f"{length}-handle", batch
            return "handles", []

        word_mode = cfg["word_mode"]
        seeds = cfg["seed_words"]
        await ensure_word_queue(http_session, word_mode, seeds, BATCH_SIZE)
        batch = []
        while word_queue and len(batch) < BATCH_SIZE:
            word = word_queue.pop(0)
            if word not in checked_words:
                checked_words.add(word)
                batch.append(word)
        return word_mode, batch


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
    detail = cfg["handle_mode"] if cfg["source_type"] == "handles" else cfg["word_mode"]
    payload = {
        "content": f"Webhook test — Bot #{bot_index} checker started ({cfg['source_type']}: {detail})!",
        "embeds": [{
            "title": "TEST EMBED - guns.lol Checker",
            "description": f"Bot #{bot_index} connected. Confirmed available handles ping `@everyone`.",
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
                log_bot(bot_index, "webhook test embed sent successfully")
            else:
                log_bot(bot_index, f"webhook test returned HTTP {resp.status}", "warn")
    except aiohttp.ClientError as exc:
        log_bot(bot_index, f"webhook test failed -> {exc}", "err")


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
                log_warn(f"{name} -> HTTP {resp.status}")
    except aiohttp.ClientError as exc:
        log_err(f"{name} -> {exc}")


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
    async with stats_lock:
        stats["names_checked"] += 1

    if embed_status == "taken":
        async with stats_lock:
            stats["taken"] += 1
        log_taken(name)
        refresh_stats_line()
        return

    status = await check_page_with_aiohttp(http_session, url)
    if status == "available":
        async with file_lock:
            out_file.write(f"{name}\n")
            out_file.flush()
        await log_hit(name, url)
        await send_hit_webhook(http_session, webhook_url, name, url)
    else:
        async with stats_lock:
            stats["taken"] += 1
        log_taken(name)
        refresh_stats_line()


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
            log_bot(self.bot_index, f"reconnected as {self.user}")
            return
        self.loop_started = True

        log_bot(self.bot_index, f"logged in as {self.user}")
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
                log_bot(self.bot_index, f"exhausted candidates for {label}.", "warn")
                break

            content = "\n".join(f"https://guns.lol/{name}" for name in names)
            try:
                msg = await asyncio.wait_for(channel.send(content), timeout=15.0)
                batches += 1
                self.pending_batches[msg.id] = {"names": names, "label": label, "seen": {}}
                async with stats_lock:
                    stats["batches_sent"] += 1
                    stats["names_sent"] += len(names)
                if SHOW_BATCH_STATS:
                    await log_batch_line(self.bot_index, batches, len(names), label)
                if msg.embeds:
                    await self.process_message_embeds(msg)
            except asyncio.TimeoutError:
                log_bot(self.bot_index, f"timed out sending batch #{batches + 1} - refreshing channel...", "warn")
                try:
                    channel = await self.fetch_channel(self.cfg["channel_id"])
                except discord.HTTPException:
                    pass
            except discord.HTTPException as exc:
                log_bot(self.bot_index, f"sending batch error: {exc}", "err")

            await asyncio.sleep(SEND_INTERVAL)

        await self.close()


async def run_all_bots(cfg: dict, is_new_setup: bool):
    stats["started"] = time.time()
    # MAX_BATCHES is per bot, so the full plan is MAX_BATCHES * bot count (0 = unlimited -> "?")
    stats["total_batches"] = MAX_BATCHES * len(cfg["tokens"]) if MAX_BATCHES else 0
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
                log_info(f"logging in {len(bots)} bot(s)...")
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
                _end_live_line()
                for task in bot_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*bot_tasks, return_exceptions=True)

            if background_tasks:
                await asyncio.gather(*list(background_tasks), return_exceptions=True)


if __name__ == "__main__":
    print_banner()
    saved = load_saved_config()
    if saved and prompt_setup_choice(saved):
        cfg = dict(saved)
        is_new_setup = False
    else:
        channel_id = prompt_channel_id()
        tokens = prompt_tokens()
        source_type = prompt_source_type()

        handle_mode = "both"
        word_mode = "words"
        seed_words = get_default_seeds()

        if source_type == "handles":
            handle_mode = prompt_handle_mode()
        else:
            word_mode = prompt_word_mode()
            seed_words = prompt_seed_words(saved["seed_words"] if saved else None)

        cfg = {
            "channel_id": channel_id,
            "tokens": tokens,
            "source_type": source_type,
            "handle_mode": handle_mode,
            "word_mode": word_mode,
            "seed_words": seed_words,
            "webhook_url": "",
        }
        is_new_setup = True

    print_config_summary(cfg)

    try:
        asyncio.run(run_all_bots(cfg, is_new_setup))
        print_session_summary()
    except KeyboardInterrupt:
        print()
        print_session_summary()
        print(f"{Style.DIM}Stopped.{Style.RESET_ALL}")
