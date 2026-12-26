
#!/usr/bin/env python3
"""Build data/collection.json and download tracklists for each release.

Parses data/collection.md, outputs data/collection.json with basic metadata,
then fetches tracklists from the Discogs API for releases not yet cached
in data/albums/<release_id>[-<part>].json.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
MD_PATH = BASE_DIR / "data" / "collection.md"
COLLECTION_JSON_PATH = BASE_DIR / "data" / "collection.json"
ALBUMS_DIR = BASE_DIR / "data" / "albums"

API_BASE = "https://api.discogs.com"
USER_AGENT = "MyMusicalJourney/1.0"
THROTTLE_SECONDS = 1.0
MAX_429_RETRIES = 3


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def get_token():
    token = os.environ.get("DISCOGS_API_TOKEN", "").strip()
    if not token or token == "DISCOGS_API_TOKEN":
        die(
            "DISCOGS_API_TOKEN is not set. "
            "Export it first, e.g.: `set -a; source .env; set +a`"
        )
    return token


def http_get_json(url, token):
    """GET a Discogs JSON endpoint with rate-limit handling."""
    headers = {
        "Authorization": f"Discogs token={token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }

    attempts = 0
    while True:
        attempts += 1
        req = urllib.request.Request(url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(req) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body)

        except urllib.error.HTTPError as e:
            if e.code == 429 and attempts <= MAX_429_RETRIES:
                retry_after = e.headers.get("Retry-After", "1")

                try:
                    wait = float(retry_after)
                except ValueError:
                    wait = 1.0

                print(
                    f"Rate limited. Sleeping {wait:.1f}s "
                    f"(attempt {attempts}/{MAX_429_RETRIES}).",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue

            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass

            die(f"HTTP {e.code} on {url}\n{body}")

        except urllib.error.URLError as e:
            die(f"Network error on {url}: {e.reason}")


def parse_md():
    """Parse collection.md and return list of records with metadata."""
    text = MD_PATH.read_text(encoding="utf-8")

    records = []

    record_blocks = re.findall(
        r"###\s+(\d+)\.\s+(.+?)\s+—\s+(.+?)\n(.*?)(?=\n###\s|\n## Colophon)",
        text,
        re.DOTALL,
    )

    for num_str, artist, album, block in record_blocks:
        release_m = re.search(
            r"<!--\s*release:(\d+)\s+master:(\d+)"
            r"(?:\s+part:(\d+))?\s*-->",
            block,
        )

        release_id = release_m.group(1) if release_m else ""
        master_id = release_m.group(2) if release_m else ""
        part = release_m.group(3) if release_m else None

        record = {
            "id": num_str,
            "release_id": release_id,
            "master_id": master_id,
            "title": album.strip(),
            "artist": artist.strip(),
        }

        if part is not None:
            record["part"] = int(part)

        records.append(record)

    return records


def build_collection_json(records):
    """Write data/collection.json."""
    COLLECTION_JSON_PATH.write_text(
        json.dumps(records, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {len(records)} records to {COLLECTION_JSON_PATH}")


def fetch_tracklist(release_id, token):
    """Fetch release data from Discogs and return the tracklist."""
    url = f"{API_BASE}/releases/{release_id}"
    return http_get_json(url, token)


def fetch_master_durations(master_id, token):
    """Fetch master release data to get track durations as fallback."""
    if not master_id or master_id == "0":
        return {}

    url = f"{API_BASE}/masters/{master_id}"
    data = http_get_json(url, token)

    durations = {}

    for track in data.get("tracklist", []):
        if track.get("type_") == "track":
            pos = track.get("position", "")
            dur = track.get("duration", "")

            if pos and dur:
                durations[pos] = dur

    return durations


def build_album_json(record, release_data, master_durations):
    """Build the album JSON structure from Discogs release data."""
    tracklist = release_data.get("tracklist", [])

    # Determine if tracks have varying artists
    track_artists = set()

    for track in tracklist:
        if track.get("type_") == "track":
            artists = track.get("artists", [])

            if artists:
                artist_name = ", ".join(
                    a.get("name", "") for a in artists
                )
                track_artists.add(artist_name)

    has_various_artists = len(track_artists) > 1

    # Group tracks by side/position prefix
    sides = {}

    for track in tracklist:
        if track.get("type_") != "track":
            continue

        position = track.get("position", "")

        # Extract side label from position (e.g., "A1" -> "A")
        side_label = ""

        if position:
            match = re.match(r"([A-Za-z]+)", position)

            if match:
                side_label = match.group(1).upper()

        if side_label not in sides:
            sides[side_label] = []

        track_entry = {}

        if has_various_artists:
            artists = track.get("artists", [])

            if artists:
                track_artist = ", ".join(
                    a.get("name", "") for a in artists
                )

                if track_artist:
                    track_entry["artist"] = track_artist

        track_entry["title"] = track.get("title", "")

        duration = track.get("duration", "")

        if not duration and position:
            duration = master_durations.get(position, "")

        track_entry["time"] = duration

        sides[side_label].append(track_entry)

    # Convert to ordered list of side objects
    sides_list = []

    for side_label in sorted(sides.keys()):
        sides_list.append({
            "side_label": side_label,
            "tracks": sides[side_label],
        })

    return {
        "release_id": record["release_id"],
        "master_id": record["master_id"],
        "title": record["title"],
        "artist": record["artist"],
        "sides": sides_list,
    }


def get_album_path(record):
    """Return the cache path, including part number when present."""
    release_id = record["release_id"]
    part = record.get("part")

    suffix = f"-{part}" if part is not None else ""

    return ALBUMS_DIR / f"{release_id}{suffix}.json"


def download_tracklists(records, token):
    """Download tracklists, reusing Discogs data for duplicate parts."""
    ALBUMS_DIR.mkdir(parents=True, exist_ok=True)

    # Cache fetched release/master data during this execution.
    release_cache = {}
    master_cache = {}

    for record in records:
        release_id = record["release_id"]

        if not release_id:
            continue

        album_path = get_album_path(record)

        if album_path.exists():
            print(
                f"Skipping #{record['id']} "
                f"{record['artist']} — {record['title']} "
                f"(already cached)"
            )
            continue

        print(
            f"Processing #{record['id']} "
            f"{record['artist']} — {record['title']}..."
        )

        # Fetch each Discogs release only once.
        if release_id not in release_cache:
            release_cache[release_id] = fetch_tracklist(
                release_id,
                token,
            )
            time.sleep(THROTTLE_SECONDS)

        release_data = release_cache[release_id]

        # Fetch master durations only if needed.
        needs_master = any(
            not t.get("duration", "")
            for t in release_data.get("tracklist", [])
            if t.get("type_") == "track"
        )

        master_id = record["master_id"]
        master_durations = {}

        if needs_master and master_id and master_id != "0":
            if master_id not in master_cache:
                print(
                    f"  Fetching master {master_id} for durations..."
                )

                master_cache[master_id] = fetch_master_durations(
                    master_id,
                    token,
                )

                time.sleep(THROTTLE_SECONDS)

            master_durations = master_cache[master_id]

        album_json = build_album_json(
            record,
            release_data,
            master_durations,
        )

        album_path.write_text(
            json.dumps(album_json, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        print(f"  Saved {album_path}")


def main():
    if not MD_PATH.exists():
        die(f"{MD_PATH} not found.")

    token = get_token()
    records = parse_md()

    build_collection_json(records)
    download_tracklists(records, token)

    print("Done.")


if __name__ == "__main__":
    main()
