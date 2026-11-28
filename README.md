# Page to Pilot

A self-hosted pipeline that adapts book stories into animated English episodes, with a role-based
web **Studio** console, AI quality gates, and approval-based scheduling to YouTube and Facebook.

The pipeline writes and translates scripts with your existing AI subscriptions (Antigravity, Claude,
ChatGPT/Codex), voices them with local speech synthesis, aligns subtitles, plans and mixes sound,
renders animated video, audits each cut against a configurable threshold, and publishes only after
explicit review approval — via Telegram or directly in Studio.

> "Beyond the Pages" is the content brand produced with this software; this repository is the engine.

## Screenshots

Demo workspace with sample data (a fictional book, *The Lighthouse Keeper*) — no production data.

<p align="center">
  <img src="docs/screenshots/02-dashboard.png" width="49%" alt="Operations dashboard">
  <img src="docs/screenshots/03-channel.png" width="49%" alt="Channel workspace overview">
  <img src="docs/screenshots/04-series.png" width="49%" alt="Series and book library">
  <img src="docs/screenshots/05-pipelines.png" width="49%" alt="Posting pipelines">
  <img src="docs/screenshots/06-roles.png" width="49%" alt="Production roles">
  <img src="docs/screenshots/07-settings.png" width="49%" alt="AI and direction settings">
</p>

<p align="center">
  <img src="docs/screenshots/01-login.png" width="49%" alt="Sign in to Studio">
</p>

## Features

- **Studio web console** (`frontend/` + `autopipeline/dashboard.py`): upload a searchable PDF
  (up to 50 MB / 1,500 pages), inspect extracted text, choose source pages, and draft episodes.
- **Provider connections**: log in with Claude, ChatGPT/Codex or Antigravity subscriptions directly
  from Studio — no paid AI API key required. Assign providers, models and instruction skills per
  production role (writer, reviewer, sound).
- **Google integration**: OAuth Web client setup for Drive PDFs and YouTube uploads, with channel
  identity re-verified before every upload.
- **Role-based accounts**: administrator / editor / viewer; salted scrypt hashes, session expiry,
  login throttles, CSRF validation, secure cookies and bounded uploads.
- **Posted pipelines**: frozen destinations + posting days/time, `PUBLISH`-level manual scheduling or
  automatic scheduling after a passing audit, immutable delivery queue checked by media hash; failed
  or ambiguous uploads are never retried blindly.
- **AI quality gate**: automated audits score each cut (minimum 8.5/10 by default); failures trigger
  bounded fixes; cuts below the threshold or with an unavailable audit stay on `audit_hold` and are
  never sent or enqueued.
- **Sound**: bundled CC0/PDM/CC-BY library plus administrator-installed packs (Real SFX, Earshot),
  Openverse runtime fallback with attribution recorded in episode credits.
- **Skills & libraries**: install public GitHub repos as instructions at a recorded commit; repo
  scripts are never executed.

## Production and approval

1. The selected writer follows `production/ADAPT_PROMPT.md` and `production/DIRECTION.md`.
2. CPU speech synthesis, word alignment, audio checks, sound planning, mixing and animation build the
   cut. See `production/SOUND_PROMPT.md` for the sound-director instructions.
3. The selected reviewer audits contact sheets, voice QA and the sound plan. It cannot listen to
   audio; the owner must review the actual sound and motion.
4. Passing cuts carrying a posting policy open directly in Studio for review and approval. Legacy
   cuts retain their original Telegram review flow. Accepting a cut releases the next story without
   authorizing publishing.
5. The immutable queue verifies the media hash and schedules YouTube and Facebook independently.
   Verified destinations and posting times are frozen into each new policy-based review; editing or
   pausing a policy blocks pending uploads under the old policy.

## Repository layout

```
autopipeline/        Python package: adapt, voices, align, audio, render orchestration, queue,
                     publish (YouTube/Facebook), Studio API/control/store/auth, Telegram bot
frontend/            Next.js Studio web console (tailwindcss + daisyUI)
renderer/            Animation renderer assets / templates
production/          ADAPT_PROMPT.md, DIRECTION.md, SOUND_PROMPT.md (instructions the writers follow)
deploy/              systemd unit, run scripts, Docker Compose for the Studio stack, Traefik routes
scripts/             operational helpers (tg_send, emotion A/B)
tests/               unittest suite
```

## Quick start

```sh
# 1. Configure private credentials (.secrets/config.json, mode 600)
python -m autopipeline.cli configure --root "$PWD"

# 2. Target identifiers come from the environment (never committed)
export BTP_CHANNEL_ID="UChxxxxxxxxxxxxxxxxxxxxxxx"   # YouTube channel
export BTP_PAGE_ID="101234567890123"                # Facebook Page
export BTP_META_APP_ID="123456789012345"            # Meta developer app
export BTP_PUBLIC_URL="https://studio.example.com"  # public Studio address
export BTP_BOT_USERNAME="my_review_bot"             # Telegram bot handle (optional)

# 3. Run pipeline workers
python -m autopipeline.cli worker --root "$PWD"      # review + publishing queue
python -m autopipeline.producer --root "$PWD"        # build one episode per invocation

# 4. Web Studio (see deploy/studio-setup.txt for the containerized deployment)
python -m autopipeline.dashboard --root "$PWD" --port 8787
```

Private identifiers are never in the source tree: put `owner_id`, `bot_token`, `page_token` and
`facebook_api_page_id` in `.secrets/config.json` (already git-ignored), and set the `BTP_*`
variables above in the environment, your systemd unit, or shell profile. See `WEB-ADMIN.md` for
account setup, Google OAuth callback registration and posting pipelines.

## Development

```sh
python -m unittest discover -s tests -v
python -m compileall -q autopipeline tests
node --check autopipeline/studio.js
node --check autopipeline/platform.js
bash -n deploy/run-studio.sh
```

Dependencies are in `pyproject.toml`; speech/animation runtimes live in their own isolated
environments. Private configuration, uploaded books, models, queue state and generated media are
excluded from Git via `.gitignore`. Do not replace a queued file or alter queue records to bypass
approval.

## License

Apache 2.0. See [LICENSE](LICENSE). Code in this repository only — the licensed audio packs and the
produced stories/episodes remain the property of their respective owners.