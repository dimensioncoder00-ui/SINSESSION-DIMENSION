# Standalone Telegram Session Manager

A private Telegram bot for managing local Telethon sessions. This release does not connect to any web management service. It retains the local session-manager code, including phone/code/2FA and QR login; Telethon and Pyrogram file/string imports; bot-token sessions; guarded ZIP import; session cloning, checks and exports; account, profile, chat, message and device management; 2FA and automation; subscriptions, administrator grants and broadcasts. See `SinSessionBot/USER_GUIDE.md` for the interface.

## Setup

Requires Python 3.11 or later, internet access, a Telegram bot token from BotFather, a Telegram API ID and hash from https://my.telegram.org, and your numeric Telegram user ID. Use a new bot and your own credentials. From this directory:

```sh
python3 -m venv .venv
.venv/bin/pip install -r SinSessionBot/requirements.txt
cp SinSessionBot/.env.example SinSessionBot/.env
chmod 600 SinSessionBot/.env
```

Edit `SinSessionBot/.env` and set `BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `ADMIN_USER_IDS` (one or more numeric IDs separated by commas). No administrator is preconfigured; startup fails without one. Other users must be granted access by an administrator. Optionally set `MEMBERSHIP_CHANNEL` to a public channel username such as `@YourChannel`; the bot must be able to check membership. Leave it empty to disable the membership check. Environment variables override this file. The parent directory's `.env` is not read.

Start from this directory:

```sh
.venv/bin/python -m SinSessionBot.main
```

Message your bot privately with `/start`. The bot uses long polling; startup removes an existing webhook for that bot. Do not run another polling instance with the same token.

## Security

Session files and exported strings provide account access. Keep the machine, bot, backups and all exports private; use only accounts you own or are authorized to manage. Runtime data is created in `SinSessionBot/data/` and `SinSessionBot/sessions/`; the log is `data/sessionbot.log`. The optional automatic 2FA password is stored in recoverable form in the local SQLite database; protect it as a secret. Do not publish `.env`, session files, the database, logs, or backups. Restrict access to your Telegram bot and host. Telegram-provided errors and logs may contain sensitive information: review before sharing. Deleting a local session is not the same as logging out the Telegram authorization.

Optional path overrides are `BOT_DATABASE`, `BOT_SESSIONS_ROOT`, and `BOT_EMOJI_CONFIG`, relative to `SinSessionBot/` unless absolute. Customize `SinSessionBot/emoji_config.json` with Telegram custom emoji IDs or leave it empty for plain emoji. Dates are shown in IST.

## Offline tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use temporary files and mocks and do not exercise real Telegram login or account actions. No live bot is started by the test command.
