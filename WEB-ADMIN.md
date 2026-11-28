# Studio administration

Open your Studio instance (replace `studio.example.com` with your public address). The initial username is `admin`; the existing private Studio password is preserved. Change it under Your account. Only administrators create accounts; visitors cannot register. Administrator, editor and viewer accounts share the production workspace. Disabling an account, changing its role or resetting its password revokes its sessions. Passwords use salted scrypt; persistent login limits cover IP, username and global attempts.

## Subscription connections

Connections launches the official provider CLI sign-in on the host. Open its provider-owned link in your browser and complete any verification requested in Studio. Claude uses its Claude subscription; ChatGPT uses Codex device authentication; Antigravity uses its subscription sign-in. No paid AI API key is needed. Login sessions expire after ten minutes. Refresh status after authorizing. Production roles selects each role's provider, model and installed instruction skills. The fallback checkbox permits the existing backup subscription.

## YouTube and Google Drive

In Google Cloud, enable the YouTube Data API and, if importing Drive PDFs, Google Drive API. Configure your OAuth consent screen and create a **Web application** OAuth client. Register this exact authorized redirect URI:

`https://studio.example.com/oauth/google/callback`

Upload that client JSON using Connections → OAuth setup, choose YouTube/Drive permissions, then Connect Google. Authorize the channel owner's Google account; choose the intended channel if Google presents a channel picker. A Desktop client JSON cannot be used for this web callback. Refresh channel verification before selecting the destination. Studio checks channel identity again before uploading.

Google grants and Facebook Page tokens are encrypted in `state/studio/platform.sqlite3`. Back up `.secrets/studio-vault.key` privately together with this database; both are required to recover connections. Official AI CLI credentials remain in the host user's private CLI configuration.

## Posting pipelines and schedule

Create a pipeline with a source book or selected episodes, verified YouTube channel and/or Facebook Page, IANA time zone, posting days and local time. Keep it a draft until its destinations are ready. Choose administrator approval or automatic scheduling after the quality gate. Save and enable explicitly.

The producer builds prepared episode scripts. Upload and adapt PDF page ranges in Book library first. A pipeline does not invent chapter boundaries or silently adapt an entire unreviewed PDF. New passing builds carry a frozen posting policy and open directly in Studio for review. Their review and scheduled publishing do not depend on Telegram being available. Automatic approval requires a successful audit scoring at least 8.5 and an unchanged, enabled policy. Old reviews and failed cuts are excluded. Manual public scheduling requires typing `PUBLISH` in the episode review. The scheduler reserves the next eligible slot at least two hours ahead. Posting pipelines shows reserved publishing times; episode details show platform delivery receipts.

Editing or pausing a policy invalidates pending uploads under its old policy. Rebuild and review again to adopt the new settings. Videos already scheduled by YouTube/Facebook remain scheduled there. A blocked delivery can be retried after fixing its connection; uncertain deliveries need platform inspection to avoid duplicates.

## Skills and audio libraries

Skills & libraries can create/edit Markdown instructions or install a public GitHub repository at a recorded commit. Confirm its license and optionally specify the Markdown path. Repositories are downloaded as data; their scripts and package installers are not executed. Assign skills per production role; remove assignments before deleting skills.

Audio libraries need a `catalog.json` containing an `assets` array with a unique `id`, relative audio `path`, `kind` (`sfx`, `music`, `transition` or `stinger`) and `license` object for every entry. The license object includes `id`, and `attribution` when `attribution_required` is true. Optional `duration` is seconds; `tags` is a string list. Missing assets, Git LFS pointers and paths outside the package are rejected. Select a validated library here or retain the built-in library.

### Recommended sound sources

- **Openverse** is built in as a runtime fallback for a missing cue. It searches only for commercially usable, modifiable CC0/PDM/CC-BY recordings and records attribution in the episode credits.
- **Real SFX** and **Earshot** are supported as administrator-installed local packs. Download them from their official source, keep the supplied `LICENSE`/`README` beside the files, and place each pack under `sfx-packs/<pack-name>/`. The sound director indexes WAV/OGG/MP3/FLAC files automatically; it does not run package scripts.
- If a pack has no usable license file, Git LFS pointer, or audio outside its package directory, Studio rejects it. This prevents an unverified library from entering a published episode.

Headroom's official instruction skill is installed in the development agent at `~/.codex/skills/headroom`. Its offline local compression smoke test retained the fatal error while reducing a synthetic log from 20,031 to 95 tokens. This is a measured example, not a promised production saving. Source book text and creative direction are not automatically compressed.
