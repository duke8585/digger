# digger

A private phone app for digging through your own record bag. It plays the tracks you bought on Bandcamp, lets you tag each one by energy, mood, and bass weight while you listen, and gets those tags into Rekordbox so they are there when you prepare a set.

![digger icon](public/icon.svg)

## Why it exists

New music arrives every month as a folder of AIFF and MP3 files. Listening to it properly happens away from the laptop: on the train, on a walk, on the sofa. Rekordbox only runs on the laptop, so first impressions got lost or ended up in a notes app that nothing reads.

digger moves the listening and the tagging to the phone. You open the app from the home screen, play the newest month, and tap three buttons per track. The tags travel back to the DJ library on their own.

## What you can do with it

- Play any track in the library on the phone, with pitch control of plus or minus 8 or 16 percent, like a deck.
- Tag a track on three scales and with free tags:
	- energy: low, mid, or high
	- mood: warm or cold
	- bass weight: light, medium, or heavy
	- free tags such as `#dubby` or `#hypnotic`, from a list that grows as you use them
- Hide the tracks you already tagged, so the list shows only what is left to dig through.
- Keep tagging without a connection. Changes wait on the phone and save when the network is back.
- Search by artist, title, album, or month, and fold away months you are done with.
- Check who is signed in, sign out, or inspect library and offline sync status from the top-bar Settings sheet (and optionally jump to the source repository when `REPO_URL` is configured).

## How the data moves

The audio lives in the DJ library on a laptop. The phone streams smaller copies of it from the cloud. The tags move the opposite way, from the phone into the library.

1. A script on the laptop reads each new track, computes its ID, and converts it to a 128 kbit/s AAC copy for streaming.
2. The copies and a `library.json` index go to a Cloudflare R2 bucket.
3. The phone plays the copies and saves tags to a Cloudflare D1 database.
4. A sync on the laptop writes the tags into each file's Comments field as tokens such as `#energy:2 #mood:cold #dubby`.
5. In Rekordbox, **Reload Tag** picks up the new Comments, where you can search and filter on them.

The full story, with the ID scheme, the tag format, conflict handling, and cost, is in [How digger handles your data](docs/data.md).

## The data, in numbers

- The whole library takes about 13.2 GB as 128 kbit/s AAC. Cloudflare R2 storage for that costs about 5 cents a month.
- Each track has one row of tags in D1: three small numbers or words, a list of free tags, and a timestamp.
- Nothing leaves your own Cloudflare account. The app has no analytics and no third-party scripts.
- Only listed people can log in, with Google or GitHub. Everyone else gets the login page and nothing else.

## Status

Working today:

- The phone app: player, tagging, offline queue, login, and home screen install.
- The whole library in R2, uploaded by `scripts/sync_library.py`.
- The sync that writes tags into the files' Comments field, `scripts/write_tags.py`.
- The sync that mirrors tags into Rekordbox playlists for the XDJ, `scripts/sync_playlists.py`.

## Built with

- Cloudflare Workers, for the app and its small API.
- Cloudflare R2, for the audio copies and `library.json`.
- Cloudflare D1, for the tags.
- Plain HTML, CSS, and JavaScript on the phone, installed as a home screen web app. No framework and no build step.
- Python, `ffmpeg`, `mutagen`, and `pydantic` on the laptop.

To run your own copy, see [How to run and deploy digger](docs/deploy.md).
