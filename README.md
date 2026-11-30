# Royal Road History reply bot

Replies to YouTube comments on @RoyalRoadHistory every ~10 minutes. Runs on GitHub Actions, so your PC does not need to be on.

- **Simple** comments (greetings, praise, poll answers) are answered automatically.
- **Factual / sensitive** ones are sent to Telegram with ✅ Post / ✏️ Edit / ❌ Skip buttons. Your tap is applied on the next run.
- **Spam / hate** is reported on Telegram, never replied to.

The reply style lives in `prompt.md`. Edit it on GitHub to change the voice.

## Secrets (Settings → Secrets and variables → Actions → Secrets)
| Name | Where it comes from |
|---|---|
| `YT_CLIENT_ID`, `YT_CLIENT_SECRET` | Google Cloud → APIs & Services → Credentials (OAuth client) |
| `YT_REFRESH_TOKEN` | OAuth Playground, signed in as the Royal Road History channel |
| `GEMINI_API_KEY` | aistudio.google.com → Get API key (free tier, no card) |
| `ANTHROPIC_API_KEY` | Optional. Only if you'd rather use paid Claude (used when no Gemini key is set) |
| `TELEGRAM_BOT_TOKEN` | @BotFather → /newbot |
| `TELEGRAM_CHAT_ID` | Message your bot, run the workflow once, and copy the ID from the log |

## Optional variables (same page, Variables tab)
- `DRY_RUN` = `true`: nothing is auto-posted; everything goes to Telegram. Good for the first days.
- `BACKLOG_HOURS` = e.g. `24`: on the very first run, also handle comments from the last N hours (default 0).
- `GEMINI_MODEL`: leave empty to auto-pick the newest Gemini Flash model.
- `CLAUDE_MODEL`: only used with a Claude key; defaults to `claude-sonnet-5-5`.

## Stopping it
Actions tab → "Comment reply bot" → ⋯ → Disable workflow.
