# Web control platform

- [x] Migrate to named users, password hashes, authorization and persistent login throttles.
- [x] Add browser-managed subscription sign-in and model discovery for Claude, Codex and Antigravity.
- [x] Add reviewed skills/library installation and per-role provider/model/skill assignments.
- [x] Add Google OAuth, destination checks and web publishing approval.
- [x] Add versioned posting pipelines and an approval-aware scheduler.
- [x] Build administration, connections, roles, packages and pipeline views.
- [x] Test permissions, credentials, OAuth state, package paths and scheduling; deploy and verify.

Accounts share this production workspace. Only administrators manage users, connections, installed
packages and publishing policies. Editors manage episodes; viewers read the workspace.
Provider subscriptions remain inside official CLIs. Google uses its supported browser OAuth flow.
Credentials are encrypted; logs and job cards contain references, never secret values.
The existing private password bootstraps `admin`; prior anonymous-owner sessions are revoked.

Validation: 57 automated tests; real HTTPS browser CRUD and responsive checks; live administrator/viewer
isolation, subscription device-auth handoff and logout. Google/YouTube consent remains an account-owner
action through Connections; no Google account or publishing policy is silently enabled.
