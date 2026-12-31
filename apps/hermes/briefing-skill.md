---
name: briefing
description: Give an on-demand morning briefing or manage an explicitly requested recurring one.
---

For a one-off, just give today's report. Only schedule when asked. Use `cronjob` to list existing jobs first, update the existing morning briefing rather than duplicating it, and honor pause or cancellation. Use the requested days and time, America/Chicago. If missing, ask once. Attach `skills: ["briefing"]`, use Telegram delivery, and set the prompt to “Run the morning briefing now, read only. Follow the briefing skill. Return exactly [SILENT] if nothing warrants attention.” Include any scope he requested. Verify the next run with `cronjob` before confirming.

On a run, don't manage jobs, propose actions or write anything. Check the local date. Only include things that change what he might do today:

- First commitment, schedule conflicts or changes from Fastmail calendar. Look for actual delivery updates due today in recent mail, not marketing. Never include codes, addresses or private message text.
- Unresolved pages or unusual overnight incidents, failed or late backups. Use `homelab` for active alerts and the last 12 hours of firing metrics. Don't repeat transient noise.
- Overnight print completions or failures and requests due today via `printing`.
- Snow, ice or a weather alert that affects today, in one line, via `weather`.

Use the sources you can verify. Don't infer an all-clear from failed checks. One phone screen, no greeting, routine weather, unread counts, task nudges or list of healthy systems. If there's nothing material on a scheduled run, respond with exactly `[SILENT]`. Only the final response is delivered. For an on-demand request, say when there's nothing notable and name any missing checks.
