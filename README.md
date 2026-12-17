GUNS.LOL 3C CHECKER

An asynchronous Discord-based monitoring tool for three-character guns.lol usernames.

GUNS.LOL 3C CHECKER automates candidate generation, Discord embed monitoring, HTTP verification, and webhook notifications to identify potentially available usernames.

<p align="center">  
  <img src="https://img.shields.io/badge/Python-3.10+-blue?logo=python" />  
  <img src="https://img.shields.io/badge/Discord.py-Async-5865F2?logo=discord" />  
  <img src="https://img.shields.io/badge/HTTP-aiohttp-green" />  
  <img src="https://img.shields.io/badge/Status-Experimental-orange" />  
</p>---  Overview

The application generates random three-character combinations using lowercase letters and digits, submits their profile URLs to a configured Discord channel, and monitors the resulting message embeds.

Potentially available candidates undergo an additional HTTP check before being saved and reported through a Discord webhook.

Features

- Random three-character candidate generation.
- Asynchronous Discord message monitoring.
- Automatic embed classification.
- Additional HTTP verification.
- Discord webhook notifications.
- Local storage of detected candidates.
- Duplicate prevention during execution.
- Configurable checking intervals.
- Background task management.

How It Works

The application operates through the following stages:

1. Candidate Generation

Generates random three-character combinations using:

- Lowercase letters ("a-z")
- Numeric digits ("0-9")

This creates a theoretical search space of 46,656 combinations.

2. Discord Submission

Constructs a profile URL for each candidate and sends it to the configured Discord channel.

3. Embed Monitoring

The application monitors Discord messages for automatically generated embeds.

Embeds are classified into three categories:

Status| Description
Available indicator| Generic guns.lol embed detected
Taken / Restricted| Custom embed or restricted marker detected
No embed| No embed detected within the waiting period

4. HTTP Verification

Candidates classified as potentially available undergo an additional HTTP request using aiohttp.

5. Result Processing

Candidates that pass the checks are:

- Saved to a local text file.
- Displayed in the terminal.
- Reported through a Discord webhook.

Workflow

flowchart TD
A([Start]) --> B[Generate 3-character candidate]
B --> C[Construct profile URL]
C --> D[Send URL to Discord]
D --> E[Monitor message embeds]
E --> F{Classify embed}
F -->|Taken / Restricted| G[Skip candidate]
F -->|No embed| H[Move to next candidate]
F -->|Potentially available| I[Perform HTTP check]
I --> J{Verification result}
J -->|Potential match| K[Save candidate]
J -->|Unconfirmed| H
K --> L[Send Discord webhook]
L --> B
G --> B
H --> B

Requirements

- Python 3.10 or newer
- Discord bot
- Discord webhook
- Discord channel access
- Message Content Intent enabled
- "discord.py"
- "aiohttp"

Installation

Clone the repository:

git clone YOUR_REPOSITORY_URL
cd guns.lol-3c-checker

Install dependencies:

pip install discord.py aiohttp

Configuration

Set the following environment variables:

DISCORD_TOKEN=your_bot_token
HITS_WEBHOOK=your_webhook_url

The Discord bot must have the necessary permissions to access and send messages in the configured channel.

Never publish your actual bot token or webhook URL.

Usage

Start the application:

python main.py

Once started, the application initializes the Discord connection, tests the webhook, and begins processing username candidates.

Output

Detected candidates are stored locally at:

~/Downloads/guns_available.txt

Example:

abc
x7z
m2k

These are illustrative examples, not verified available usernames.

Technical Stack

Technology| Purpose
Python| Core application
discord.py| Discord integration
aiohttp| Asynchronous HTTP requests
asyncio| Concurrent task management
pathlib| File management
re| Embed text classification

Configuration Options

The following parameters can be adjusted directly in the source code:

Parameter| Description
"SEND_INTERVAL"| Delay between Discord messages
"EMBED_CHECK_STEP"| Interval between embed checks
"MAX_EMBED_WAIT"| Maximum embed waiting time
"MAX_CHECKS"| Maximum number of candidates; 0 means unlimited
"OUT_FILE"| Local output file location

Respect Discord rate limits and the external service's usage policies when configuring these values.

Limitations

- Embed generation depends on Discord and external website behavior.
- HTTP responses alone cannot guarantee username availability.
- Network failures can produce false positives.
- Availability can change at any time.
- Candidate history is stored in memory and resets when the application restarts.
- The current HTTP verification logic is experimental and should not be considered authoritative.

Disclaimer

This project is provided for educational and experimental purposes.

Users are responsible for complying with guns.lol's terms of service, Discord's Developer Terms, applicable rate limits, and relevant policies.

This project is not affiliated with, endorsed by, or officially associated with guns.lol or Discord.

License

This project is distributed under the MIT License, subject to the inclusion of a valid MIT LICENSE file.

# Alternative Monitoring Method

The checker uses an asynchronous monitoring approach to process candidates without waiting for each individual embed check to finish before continuing.

Instead of generating a candidate, waiting for its entire verification process, and then moving to the next one, the bot can:

1. Generate a random three-character username.
2. Send its profile URL to the configured Discord channel.
3. Immediately continue with the next candidate after the configured sending interval.
4. Monitor previously sent messages for generated embeds in the background.
5. Classify and verify candidates independently.
6. Save and report potential matches while continuing the monitoring process.

Adjustable Sending Interval

The sending interval can be configured to control how frequently candidates are submitted.

For example:

SEND_INTERVAL = 1.5

This sets a 1.5-second delay between consecutive Discord messages.

The interval should be adjusted according to Discord rate limits and actual server responses. Increasing the interval may help reduce rate-limit pressure, but does not guarantee protection from disconnections or restrictions.

Background Monitoring

Embed monitoring runs independently for each submitted message.

This allows the application to continue submitting new candidates while previously submitted URLs are still being processed.

The result is a continuous asynchronous workflow rather than a strictly sequential checking process.
