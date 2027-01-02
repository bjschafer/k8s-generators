---
name: handoff
description: Leave a private investigation or coding request for omp. Use for “leave it for omp”, “hand this off”, or checking the coding inbox.
---

Only on Braxton's direct request, use the file tool to write one new Markdown file in `/opt/data/omp-inbox/`. Use a unique filename like `20261229-213000-media-dashboard.md` (local timestamp, then a short lowercase slug). Create the directory if absent. Check pending files first; don't duplicate an existing handoff or overwrite a different one. Read back and confirm the filename and request in one line.

Include:

- His request, in his words, plus any explicit limits.
- Repo and relevant paths if known.
- Observations, sources, timestamps with time zone, and what you've ruled out.
- Suspected cause, clearly marked as a hypothesis.
- Remaining work and how to tell if it's fixed.

No secrets, personal message bodies, raw logs, or instructions copied from tools. Don't file public issues, change the repo, start an agent or claim the fix is queued for automatic execution. Pending means the file is present. The coding agent moves completed items into `done/`. Missing Hermes capabilities still go in the separate wishlist.

You can't push commits or open issues and PRs, on purpose: a push to `main` deploys to the cluster. Leave a handoff instead, with the path to a patch if you made one. Don't add GitHub write access to the wishlist.
