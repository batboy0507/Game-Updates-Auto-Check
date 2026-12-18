#!/usr/bin/env python3
"""Post new Steam news for each racing game to its own Discord channel.

Each game has its own Discord webhook, so each one posts under its own name
(and optional avatar), like a separate bot. The first run for a game posts the
single most recent announcement; later runs post anything newer.

Usage:
    python discord_game_updates.py              # check every game and post
    python discord_game_updates.py --dry-run    # print what would be posted, change nothing
    python discord_game_updates.py --only lmu,acc
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

STATE_FILE = Path(__file__).with_name("state.json")
USER_AGENT = "DiscordGameUpdates/1.0 (club news poster)"
STEAM_NEWS_URL = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
STEAM_IMAGE_BASE = "https://clan.cloudflare.steamstatic.com/images"

MAX_NEW_PER_RUN = 5       # per game, so a long gap can't flood the channel
MAX_DESCRIPTION = 1000    # characters of the announcement shown in the embed
PATCH_NOTES_ONLY = False  # True = skip events/sales and post only posts Steam tags as patch notes

# webhook_env = name of the environment variable (GitHub secret) holding that channel's webhook URL.
# To post to more than one server, add WEBHOOK_X_2, WEBHOOK_X_3, ... (e.g. WEBHOOK_LMU_2) for the extra servers.
GAMES = {
    "f1":       {"name": "F1 25",                 "appid": 3059520, "webhook_env": "WEBHOOK_F1",       "username": "F1 Updates",       "color": 0xE10600},
    "lmu":      {"name": "Le Mans Ultimate",      "appid": 2399420, "webhook_env": "WEBHOOK_LMU",      "username": "LMU Updates",      "color": 0x1E5AA8},
    "acc":      {"name": "Assetto Corsa Competizione", "appid": 805550, "webhook_env": "WEBHOOK_ACC", "username": "ACC Updates",      "color": 0xD4A017},
    "ac_evo":   {"name": "Assetto Corsa EVO",     "appid": 3058630, "webhook_env": "WEBHOOK_AC_EVO",   "username": "AC EVO Updates",   "color": 0xFF4A1C},
    "ac_rally": {"name": "Assetto Corsa Rally",   "appid": 3917090, "webhook_env": "WEBHOOK_AC_RALLY", "username": "AC Rally Updates", "color": 0x2E9E5B},
}


def request(url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, resp.read()


def fetch_news(appid):
    params = urllib.parse.urlencode({
        "appid": appid, "count": 10, "maxlength": 0, "format": "json",
        "feeds": "steam_community_announcements",
    })
    _, body = request(f"{STEAM_NEWS_URL}?{params}")
    return json.loads(body)["appnews"]["newsitems"]


def post_webhook(url, payload):
    for attempt in range(4):
        try:
            request(url, payload)
            return
        except urllib.error.HTTPError as err:
            if err.code == 429 and attempt < 3:
                try:
                    wait = float(json.loads(err.read()).get("retry_after", 2))
                except Exception:
                    wait = 2.0
                time.sleep(wait + 0.5)
                continue
            raise


def clean_contents(raw):
    """Turn Steam's BBCode into short Discord markdown. Returns (text, first_image_url or None)."""
    image = None
    match = re.search(r"\[img\](.+?)\[/img\]", raw, re.I | re.S)
    if match:
        candidate = match.group(1).strip().replace("{STEAM_CLAN_IMAGE}", STEAM_IMAGE_BASE)
        if candidate.startswith("http"):
            image = candidate
    text = re.sub(r"\[img\].*?\[/img\]", "", raw, flags=re.I | re.S)
    text = re.sub(r"\[previewyoutube=[^\]]*\]\[/previewyoutube\]", "", text, flags=re.I)
    text = re.sub(r"\[h[1-6]\](.*?)\[/h[1-6]\]", r"\n**\1**\n", text, flags=re.I | re.S)
    text = re.sub(r"\[b\](.*?)\[/b\]", r"**\1**", text, flags=re.I | re.S)
    text = re.sub(r"\[i\](.*?)\[/i\]", r"*\1*", text, flags=re.I | re.S)
    text = re.sub(r"\[\*\]\s*", "\n• ", text)
    text = re.sub(r"\[url=[^\]]*\](.*?)\[/url\]", r"\1", text, flags=re.I | re.S)
    text = re.sub(
        r"\[/?(?:p|list|olist|quote|code|u|strike|spoiler|table|tr|th|td|hr|noparse|url|b|i|h[1-6])(?:=[^\]]*)?\]",
        "", text, flags=re.I)
    text = html.unescape(text)
    text = re.sub(r"\n[ \t]*\n(?=• )", "\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_DESCRIPTION:
        text = text[:MAX_DESCRIPTION].rsplit(None, 1)[0].rstrip() + " …"
    return text, image


def build_payload(key, game, item):
    description, image = clean_contents(item.get("contents", ""))
    embed = {
        "title": item["title"][:256],
        "url": item["url"],
        "description": description,
        "color": game["color"],
        "timestamp": datetime.fromtimestamp(item["date"], tz=timezone.utc).isoformat(),
        "footer": {"text": f"{game['name']} · Steam"},
    }
    if image:
        embed["image"] = {"url": image}
    payload = {"username": game["username"], "embeds": [embed], "allowed_mentions": {"parse": []}}
    avatar = os.environ.get(f"AVATAR_{key.upper()}")
    if avatar:
        payload["avatar_url"] = avatar
    return payload


_news_cache = {}


def get_news(appid):
    if appid not in _news_cache:
        _news_cache[appid] = fetch_news(appid)
    return list(_news_cache[appid])


def webhook_targets(game):
    """Server 1 uses WEBHOOK_X, extra servers use WEBHOOK_X_2, WEBHOOK_X_3, and so on."""
    found = []
    for number in range(1, 10):
        name = game["webhook_env"] if number == 1 else f"{game['webhook_env']}_{number}"
        if os.environ.get(name):
            found.append((number, name))
    return found


def process_target(key, game, state, dry_run, number, env_name):
    label = key if number == 1 else f"{key}#{number}"  # each server keeps its own state
    webhook = os.environ.get(env_name) if env_name else None
    items = get_news(game["appid"])
    if PATCH_NOTES_ONLY:
        items = [i for i in items if "patchnotes" in (i.get("tags") or [])]
    if not items:
        print(f"[{label}] no announcements found")
        return
    items.sort(key=lambda i: i["date"])
    game_state = state.setdefault(label, {})
    last_date = game_state.get("last_date")
    seen = game_state.get("gids", [])
    if last_date is None:
        to_post = items[-1:]  # first run for this server: just the most recent announcement
    else:
        to_post = [i for i in items if i["date"] > last_date and i["gid"] not in seen][:MAX_NEW_PER_RUN]
    if not to_post:
        print(f"[{label}] nothing new")
        return
    for item in to_post:
        payload = build_payload(key, game, item)
        if dry_run:
            print(f"[{label}] would post: {item['title']}")
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            continue
        post_webhook(webhook, payload)
        print(f"[{label}] posted: {item['title']}")
        game_state["last_date"] = item["date"]
        game_state["gids"] = (seen + [item["gid"]])[-20:]
        seen = game_state["gids"]
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print instead of posting; state is not saved")
    parser.add_argument("--only", help="comma-separated game keys, e.g. lmu,acc")
    args = parser.parse_args()

    keys = [k.strip() for k in args.only.split(",")] if args.only else list(GAMES)
    unknown = [k for k in keys if k not in GAMES]
    if unknown:
        sys.exit(f"Unknown game key(s): {', '.join(unknown)}. Choose from: {', '.join(GAMES)}")

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    failed = False
    for key in keys:
        game = GAMES[key]
        targets = webhook_targets(game)
        if not targets:
            if args.dry_run:
                targets = [(1, None)]
            else:
                print(f"[{key}] skipped: {game['webhook_env']} is not set")
                continue
        for number, env_name in targets:
            try:
                process_target(key, game, state, args.dry_run, number, env_name)
            except Exception as err:  # keep going so one broken server doesn't block the rest
                failed = True
                print(f"[{key}] error: {type(err).__name__}: {err}")
            if not args.dry_run:
                STATE_FILE.write_text(json.dumps(state, indent=2))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
