# 🤖 Telegram Deploy Bot

A Telegram bot that hosts your other Python bots: upload a `.py` or `.zip` file and manage it from chat.

[![Deploy on Bot-Hosting](https://bot-hosting.net/assets/deploy-badge.svg)](https://bot-hosting.net/deploy?source=github&url=https://github.com/USERNAME/REPO)

## Features
- Multiple bots, each with its own libraries and logs
- Bots resume after a restart
- Auto-restart on crash
- Start, stop, view logs and delete from Telegram

## Zip projects
- Put `main.py` (or `bot.py`, `app.py`, `run.py`, `start.py`) in the zip. A wrapping folder is removed automatically.
- `requirements.txt` and `.env` inside the zip are used for that bot. If the zip has a `requirements.txt`, installation starts right away.
- When asked for libraries, you can type them or upload a `requirements.txt` file.

## Preinstalled libraries
Libraries listed in `skip_libs.txt` and already installed on the server are not installed again, whatever version is requested.

## Environment variables
| Name | Required | Secret | Description |
| --- | --- | --- | --- |
| `BOT_TOKEN` | Yes | Yes | Token from @BotFather |
| `ADMIN_IDS` | No | No | Your Telegram user ID (comma separated for several). Empty = the bot is public |
| `MAX_BOTS` | No | No | Maximum hosted bots in total. Default 5, 0 = no limit |

## Run
Requires **Python 3.10+**. Entry file: `main.py`

```bash
pip install -r requirements.txt
python main.py
```
To run on your own computer, copy `.env.example` to `.env` and fill it in.

## ⚠️ Security
- **If `ADMIN_IDS` is empty, anyone on Telegram can run code on your server, steal tokens and delete files.**
- Admins can run any code too. Only add people you fully trust.
- Uploaded bots share the same server and can read its files.
- Never commit your `.env` file or the `data` folder.
