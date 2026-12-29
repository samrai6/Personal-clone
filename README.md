# Personal Clone Telegram Bot

A Kannada/English Telegram bot with TMDb movie and web-series lookup, title suggestions, private-message relay, source-to-dump forwarding, owner tools, and optional OpenRouter AI chat.

## Features

- Private movie and web-series search with TMDb details.
- Group title suggestions without exposing full movie details.
- Local title suggestions use bounded MongoDB prefix queries and a short-lived cache.
- PM relay, channel forwarding, source/dump settings, and owner broadcast tools.
- Premium/VIP payment QR and screenshot forwarding to the owner for manual review.
- Premium/VIP access is **not activated by this bot**. After verifying payment, the owner manually activates the plan in the separate file-delivery bot. This repository does not store subscription expiry or grant download access.
- Optional OpenRouter AI chat, controlled in private chat with `/ai on`, `/ai off`, and `/ai status`. AI is OFF by default.

## Setup

1. Create a Telegram bot with @BotFather.
2. Create a TMDb Read Access Token at https://www.themoviedb.org/settings/api.
3. Set the following private environment variables in Render:
   - `BOT_TOKEN`
   - `TMDB_BEARER_TOKEN`
   - `MONGODB_URI`
   - `OPENROUTER_API_KEY` (optional; only needed to enable AI)
   - `OPENROUTER_MODEL` (optional; defaults to `openrouter/free`)
4. Build command: `pip install -r requirements.txt`
5. Start command: `python bot.py`

## AI commands (private chat)

- `/ai on` — Owner only; turns OpenRouter AI on.
- `/ai off` — Owner only; turns AI off.
- `/ai status` — shows current state.
- `/ai your question` — asks OpenRouter when AI is ON.

Keep all API keys out of this repository. The AI setting is stored in the existing database and survives restarts.