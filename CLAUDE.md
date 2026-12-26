# digger

A private phone web app for listening to and tagging a DJ library. Read `README.md` for what it does, `docs/data.md` for the data model, and `docs/deploy.md` for setup.

Shared baseline and working style: `~/devel/house-style/STYLE-GUIDE.md` (Tier 2 personal app; `mcp-server` waived in `.house-style.json`).

## Layout

- `worker/index.ts`: the Worker. Routes `GET /me` (`{ user, provider, repoUrl }`, `Cache-Control: no-store`), `/api/library` (R2 `library.json`), `GET` and `POST /api/tags` (D1), `/audio/<id>` (R2 with range requests), then static assets (with `X-Frame-Options` and CSP on HTML).
- `worker/auth.ts`, `worker/session.ts`: Google and GitHub login, allowlist from `LOGINS`, HMAC-signed cookies `digger_session` (carrying user + login provider, accepting legacy cookies without provider) and `digger_oauth_state`. Copied from the worg project. Keep the two in step when fixing a bug in either.
- `public/`: the app. Plain HTML, CSS, and ES modules with no build step. `app.js` holds all client state.
- `migrations/`: D1 schema. One table, `tags`.
- `scripts/sync_library.py`: hashes, transcodes, and uploads the library from the month folders to R2, then uploads `library.json` last. It writes `.build/library.json` and `.build/audio/`, and deletes each m4a once it is uploaded. `--env dev` and `--local` pick the bucket.
- `scripts/monthly.py`: one month end to end. Downloads purchases with the bandcamp-downloader checkout (by path), flattens to audio files, moves the folder into iCloud, then runs `sync_library.py`.
- `scripts/write_tags.py`: writes D1 tags into the files' Comments field, matched via `library.json` and verified by audio hash. `--dry-run` prints the diff.
- `scripts/sync_playlists.py`: mirrors D1 tags into Rekordbox `master.db` as playlists in a `digger` folder, under a lock, with Rekordbox closed, after a backup, checked after the commit. Tests in `tests/`.
- `scripts/icons.mjs`: renders the PNG icons from `public/icon.svg`.
- `fixtures/tags-poc.json`: 12 real tagged tracks with their current Comments, for testing the Comments write-back.

## Commands

- `npm run dev`: local server on http://localhost:8799 with the dev login.
- `npm run check` / `npm run typecheck`: `tsc` over `worker/`.
- `npm test`: runs the Node worker/auth test suite (`tests/worker.test.mjs`). Rekordbox playlist sync tests (`tests/test_sync_playlists.py`) run separately with pytest in `.venv`.
- `npm run deploy`: deploys prod. `npm run deploy:dev`: deploys the dev Worker.
- `npm run icons`: re-renders the PNG icons.

Prod is the live app on the phone. Deploy straight to prod unless the change is an experiment, which goes to dev only.

## Rules that the code depends on

- A track ID is the first 16 hex characters of the SHA-256 of the decoded audio (`ffmpeg -map 0:a -f hash`). Never hash the file bytes: the Comments write-back changes them and the ID must survive it.
- A tag save carries `updated_at`. The upsert applies only when the new value is at least as new, and a stale save gets `409`. The client treats `409` as done. Keep both sides of that contract.
- A Comments token matches `(^|\s)#[a-z0-9]+(?::[a-z0-9]+)?(?=\s|$)`. The write-back replaces tokens and keeps all other text in the field.
- `mood` has two values only, `warm` and `cold`. Other moods are free tags.
- Every path needs a session except the ones in `PUBLIC_PATHS` in `worker/auth.ts`. Add new icons or manifest files there, or the iOS home screen cannot fetch them.
- `wrangler.jsonc` and `.dev.vars` are gitignored because they hold real emails, resource IDs, and the session secret. Change `wrangler.example.jsonc` when the config shape changes. Set optional `REPO_URL` in `vars` to show the GitHub source icon in the top bar (exposed via `GET /me`).

## Testing in a browser

Test layout changes in WebKit at phone width (390 px and 320 px), because the app is used as an iOS home screen app. WebKit drops `Secure` cookies on plain http, so the dev login does not stick. Get a cookie from `POST /auth/dev` with `user=<name>` and add it to the browser context yourself.

iOS shows some Unicode symbols as emoji. Use inline SVG for icons, not characters such as `⏮`.
