# How digger handles your data

digger keeps two kinds of data apart. Audio is large, changes rarely, and only flows from the laptop to the phone. Tags are tiny, change all the time, and flow from the phone back to the laptop. Each kind gets its own store and its own direction, so neither side can overwrite the other.

## Where each thing lives

| Data | Where | Written by | Read by |
| --- | --- | --- | --- |
| Original AIFF and MP3 files | the DJ library folder on the laptop | Bandcamp downloads | Rekordbox, the upload script |
| Streaming copies, `audio/<id>.m4a` | Cloudflare R2 | the upload script | the phone |
| Track list, `library.json` | Cloudflare R2 | the upload script | the phone |
| Tags, table `tags` | Cloudflare D1 | the phone | the phone, the sync |
| Tags as Comments tokens | inside each original file | the sync | Rekordbox |

The original files never leave the laptop. The cloud holds only the compressed copies and the tags.

## Only Bandcamp purchases are in scope

The library has one folder per month, named like `2026-11`. digger reads AIFF and MP3 files from those folders and nothing else. Apple Music references, Music.app media, and sample WAVs stay out, because they are not records you play out.

## A track's ID comes from its sound

Each track's ID is the first 16 hex characters of a SHA-256 hash over the decoded audio stream:

```
ffmpeg -i track.aiff -map 0:a -f hash -hash sha256 -
```

The hash covers the sound and ignores the metadata. Writing tags into the Comments field changes the file but leaves the ID the same, so a track keeps its tags after the sync touches it. Renaming or moving the file also keeps the ID. Two files with identical audio share one ID, and one set of tags.

## Audio is converted once, for streaming

The upload script converts each track to AAC at 128 kbit/s with `ffmpeg` and moves the index to the front of the file (`+faststart`). The phone can then start playing before the download finishes, and the Worker answers range requests so seeking works on iOS.

At 128 kbit/s the whole library is about 13.2 GB. R2 charges about $0.015 per GB and month after the first 10 GB, so storage costs about 5 cents a month. R2 does not charge for traffic out.

## The tag model is small on purpose

Every track has at most one value on each scale and any number of free tags:

| Field | Values | Shown as |
| --- | --- | --- |
| `energy` | 1, 2, 3 | low, mid, high |
| `mood` | `warm`, `cold` | warm, cold |
| `bassweight` | 1, 2, 3 | light, medium, heavy |
| `free` | lowercase letters and digits | `#dubby` |

Three scales are enough to sort a set by feel without turning tagging into homework. Mood has two values only. A tag like "dark" is a free tag, not a third mood, so the scale stays a quick yes-or-no call.

## How tags become Rekordbox Comments

The sync is not built yet. This section describes the format it writes, which the app already previews below the track list.

The sync writes the tags into the Comments field as tokens that Rekordbox can search for:

```
#energy:2 #mood:cold #bassweight:3 #dubby #hypnotic
```

Each token is `#` plus a word, with an optional `:value`. The sync replaces the old tokens and keeps everything else in the field. A Bandcamp link or a personal note in Comments survives every sync. If a file has a scale token that digger does not know, such as `#energy:5`, the sync leaves it in place and reports it.

After the sync, select the tracks in Rekordbox and run **Reload Tag** to read the new Comments.

## Two phones editing the same track

Every tag change carries the time it was made, in `updated_at`. The database keeps a change only if it is at least as new as the stored one:

```sql
on conflict (id) do update set ...
where excluded.updated_at >= tags.updated_at
```

A late change from a phone that was offline loses to a newer one. The server answers it with `409`, and the phone drops it. While offline, the phone keeps the latest change for each track in local storage and sends them when the network returns.

## Who can see the data

The app sits behind a login. Only people listed in the `LOGINS` setting can sign in, with Google or GitHub. A session is a signed cookie that lasts 90 days and renews once a day while you use the app. Everything except the login page and the app icons needs that cookie, including the audio.

All data stays in one Cloudflare account. The app loads no third-party scripts and collects no analytics.
