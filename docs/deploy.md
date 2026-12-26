# How to run and deploy digger

digger runs on one Cloudflare account: a Worker, an R2 bucket, and a D1 database. You need Node 22, Python 3 with `mutagen` and `pydantic`, and `ffmpeg`. The audio script uses the `aac_at` encoder, which exists only in macOS builds of `ffmpeg`. On another system, change `aac_at` to `aac` in `scripts/sync_library.py`.

## Set up the config

1. Install the dependencies:

	```
	npm install
	python3 -m venv .venv && .venv/bin/pip install mutagen pydantic
	```

2. Copy the example config files. Both copies are gitignored.

	```
	cp wrangler.example.jsonc wrangler.jsonc
	cp .dev.vars.example .dev.vars
	```

3. In `wrangler.jsonc`, set `LOGINS` to the people who may log in. Each key is a user name. Each value holds a Google email, a numeric GitHub user ID, or both:

	```jsonc
	"LOGINS": { "alice": { "google": "alice@example.com", "github": "1234567" } }
	```

	To find a GitHub user ID, run `gh api users/<login> --jq .id`.

## Run it locally

Local runs use a local D1 database and a local R2 bucket under `.wrangler/`. Nothing touches your Cloudflare account.

1. Create the local tables:

	```
	npx wrangler d1 migrations apply digger-dev --local --env dev
	```

2. Sync the library into the local bucket. The root folder holds the month folders, named like `2026-11`:

	```
	.venv/bin/python scripts/sync_library.py ~/Music/bandcamp --local --env dev
	```

	The script hashes each track, writes `.build/library.json` and one `.build/audio/<id>.m4a` per track, and uploads them, deleting each m4a after its upload. Files that were only in iCloud go back to iCloud once transcoded, so a full run fits on the disk. It uploads `library.json` last, and only when every audio upload worked. Add `--dry-run` to see what would upload.

3. Run it again after adding a month. Every run scans all month folders, because `library.json` must list the whole library. The script skips tracks it has already read and uploaded, so a rerun with no new files uploads only `library.json`. It keeps a track cache and a list of uploaded IDs under `.build/`. If a new or changed file is evicted from iCloud, the script asks macOS to download it first. Files it already knows stay in iCloud.

4. Start the dev server:

	```
	npm run dev
	```

5. Open http://localhost:8799. With `DEV_LOGIN=true` in `.dev.vars`, the login page shows one **Dev: log in as** button per `LOGINS` user. The dev login works only on a localhost address.

## Deploy to Cloudflare

1. Create the bucket and the database:

	```
	npx wrangler r2 bucket create digger
	npx wrangler d1 create digger
	```

2. Copy the `database_id` that `d1 create` prints into `wrangler.jsonc`. Set `routes` to your own domain, or delete `routes` and set `"workers_dev": true` to use a `workers.dev` address.

3. Create the tables:

	```
	npx wrangler d1 migrations apply digger --remote
	```

4. Create an OAuth app with Google, GitHub, or both. Use these callback URLs, with your own host:

	```
	https://digger.example.com/auth/google/callback
	https://digger.example.com/auth/github/callback
	```

	The login page shows a button only for providers that have credentials.

5. Set the secrets. Generate `SESSION_SECRET` with `openssl rand -hex 32`.

	```
	npx wrangler secret put SESSION_SECRET
	npx wrangler secret put GOOGLE_CLIENT_ID
	npx wrangler secret put GOOGLE_CLIENT_SECRET
	npx wrangler secret put GITHUB_CLIENT_ID
	npx wrangler secret put GITHUB_CLIENT_SECRET
	```

6. Sync the library to the production bucket. The script uploads `library.json` last: the app shows the tracks listed in it, so every listed track has its audio by then.

	```
	.venv/bin/python scripts/sync_library.py ~/Music/bandcamp
	```

7. Deploy:

	```
	npm run deploy
	```

## Add a month of purchases

`scripts/monthly.py` runs one month end to end. It downloads the month's purchases as AIFF with [bandcamp-downloader](https://github.com/duke8585/bandcamp-downloader) into `.build/loaded/<YYYY-MM>`, flattens them to audio files only (aiff, mp3, m4a), moves the folder into the iCloud `bandcamp_exports` folder, then runs `sync_library.py`, which hashes and uploads only the new files.

```
.venv/bin/python scripts/monthly.py            # the previous month
.venv/bin/python scripts/monthly.py 2026-11    # a given month
```

It expects the downloader checkout in `~/devel/bandcamp-downloader` (`--downloader` changes that) and runs it by path, so the downloader keeps its own Python and dependencies. A name clash between two albums becomes `<stem> (<folder>).aiff`, and a leading dot is dropped because Finder hides such files and `sync_library.py` skips them. It refuses to run when the month already has files in `.build/loaded/` or in iCloud, so months never mix. `--skip-download` reuses an earlier download, `--no-move` and `--no-sync` stop early.

## Write the tags into the files

`scripts/write_tags.py` reads the tags from D1 and `library.json` from R2, then writes the tags into the Comments field of the files in the month folders you pass. It finds each file in `library.json` by month and filename, and checks the audio hash before it touches the file. A file whose hash differs, or which `library.json` does not list, is skipped and reported. A renamed file counts as not listed.

1. Back up the month folders.

2. Read the diff. The dry run prints the Comments field of each file it would change, before and after:

	```
	.venv/bin/python scripts/write_tags.py --dry-run ~/Music/bandcamp/2026-10 ~/Music/bandcamp/2026-11
	```

3. Run it without `--dry-run`. It writes, checks that each file's audio hash is unchanged, and prints the changed files.

4. In Rekordbox, select those files and run **Reload Tag**.

AIFF files get the `COMM` frame. For MP3 files, `--mp3-frame comm|txxx|both` picks the frame, `comm` by default, and leaves the other frame untouched. Running the script again changes nothing until a tag changes. To work offline or on copies, pass `--tags` with the output of `npx wrangler d1 execute digger --remote --json --command "select * from tags"` and `--library` with a local `library.json`.

## Mirror the tags into Rekordbox playlists

`scripts/sync_playlists.py` writes the tags into Rekordbox's own database, `master.db`, as playlists in a `digger` folder: one per value (`energy 2`, `mood warm`, `bass 1`) and one per free tag (`#dubby`). Playlists reach the XDJ through a normal USB export, which Comments and My Tags do not. It needs `pyrekordbox` and `sqlcipher3-wheels` in the venv.

1. Quit Rekordbox. The script refuses to run while it is open.

2. Read the plan:

	```
	.venv/bin/python scripts/sync_playlists.py --dry-run
	```

3. Run it without `--dry-run`. It takes a lock, copies `master.db` and `masterPlaylists6.xml` to `~/Library/Application Support/digger/rekordbox-backups/` (the last 30 are kept), writes in one commit, then checks the database: `integrity_check`, the `digger` playlists equal the plan, and nothing outside the folder changed. A failed check restores the copy.

The script owns the playlists in `digger` whose names look like its own. Other playlists you put in that folder are kept. Running it again changes nothing until a tag changes. `--db`, `--tags`, `--library`, and `--backup-dir` let it run on copies. The tests run on a copy of a real database: `DIGGER_RB_DB=~/Library/Pioneer/rekordbox/master.db .venv/bin/pytest tests`.

## Mirror the tags into Rekordbox My Tags

`scripts/sync_mytags.py` writes the tags into Rekordbox's native My Tags (`djmdMyTag` / `djmdSongMyTag` in `master.db`) across its four columns: `energy` (`energy 1..3`), `mood` (`mood warm`, `mood cold`), `bass` (`bass 1..3`), and `tags` (`#free` tags). That lets Rekordbox's Track Filter show all four side-by-side and combine cross-column `AND` with per-column `OR`. On the first run it claims unused factory columns (`Genre`, `Components`, `Situation`, `Untitled Column`) — and migrates a legacy `digger` column into `tags` — removing unused factory placeholder tags while refusing to overwrite any column with existing non-digger tagged tracks. It uses the same lock, Rekordbox-closed check, backup, single commit, and post-commit verification as `sync_playlists.py`, and enforces Rekordbox's 50-tag-per-column limit.

1. Quit Rekordbox. The script refuses to run while it is open.

2. Read the plan:

	```
	.venv/bin/python scripts/sync_mytags.py --dry-run
	```

3. Run it without `--dry-run`:

	```
	.venv/bin/python scripts/sync_mytags.py
	```

Any custom tags (or factory tags that have tracks assigned) are kept untouched alongside digger's tags.

## Use the dev environment

`wrangler.jsonc` also defines an `env.dev` Worker named `digger-dev`, with its own bucket and database. It gets a `workers.dev` address. Create its resources and secrets the same way, with `--env dev` on every command, and deploy it with `npm run deploy:dev`.

## Change the app icon

Edit `public/icon.svg`, then run `npm run icons` to render the PNG sizes for the manifest and the iOS home screen. An iPhone keeps the old icon on an existing home screen shortcut. Remove the shortcut and add it again to see the new one.
