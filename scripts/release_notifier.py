#!/usr/bin/env python3
"""Notify on new stable node-binary releases of configured GitHub repos.

A release qualifies for a notification when ALL hold:
  draft == false, prerelease == false, tag not matching "tag_exclude",
  at least one asset matching one of the "assets" regexes,
  published_at newer than the per-repo watermark.

Asset-less stable releases (runtime-only WASM, crates-only patches) never
notify. They hold the watermark for PENDING_HOURS (assets may still be
uploading) and are then skipped. Releases younger than MIN_AGE_MINUTES are
left alone entirely.

State file: {"owner/repo": "2026-12-21T09:00:17Z"} (watermark per repo).
Repos missing from the state file are seeded: watermark set, no notification.

Exit codes: 0 ok, 1 on API or Telegram failure. State is still written for
repos whose notifications were delivered, so nothing is re-sent.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.github.com"
MIN_AGE_MINUTES = 10
PENDING_HOURS = 6
PER_PAGE = 30
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fmt_ts(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gh_get(path, token):
    req = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "release-notifier",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def telegram_send(token, chat_id, text):
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token, data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("telegram HTTP %s: %s" % (exc.code, detail))
    if not body.get("ok"):
        raise RuntimeError("telegram returned ok=false: %s" % body)
    return body.get("result", {}).get("message_id")


def asset_match(names, patterns):
    found = []
    for name in names:
        if any(re.search(p, name) for p in patterns):
            found.append(name)
    return found


def format_message(source, rel, assets):
    repo = source["repo"]
    lines = [
        "New stable node release",
        "%s (%s)" % (source.get("label", repo), repo),
        "Tag: %s" % rel["tag_name"],
        "Published: %s" % rel["published_at"],
        "Binaries: %s" % ", ".join(assets),
    ]
    if source.get("note"):
        lines.append("Note: %s" % source["note"])
    lines.append(rel["html_url"])
    return "\n".join(lines)


def evaluate(source, watermark, now, token):
    patterns = source.get("assets", [])
    exclude = source.get("tag_exclude") or None
    releases = gh_get("/repos/%s/releases?per_page=%d" % (source["repo"], PER_PAGE), token)
    messages = []
    new_wm = watermark
    for rel in sorted(releases, key=lambda r: parse_ts(r["published_at"]) if r["published_at"] else EPOCH):
        if rel["draft"] or not rel["published_at"]:
            continue
        pub = parse_ts(rel["published_at"])
        age = now - pub
        if age < timedelta(minutes=MIN_AGE_MINUTES):
            continue
        assets = asset_match([a["name"] for a in rel["assets"]], patterns)
        excluded = bool(exclude and re.search(exclude, rel["tag_name"]))
        qualifies = not rel["prerelease"] and not excluded and bool(assets)
        if watermark is not None and qualifies and pub > watermark:
            messages.append((pub, format_message(source, rel, assets)))
        if rel["prerelease"] or excluded or assets or age >= timedelta(hours=PENDING_HOURS):
            if new_wm is None or pub > new_wm:
                new_wm = pub
    return messages, new_wm


def send_test_message(sources, state, tg_token, tg_chat):
    text = "\n".join([
        "release-notifier: Telegram path OK",
        "Sources: %s" % ", ".join(s["repo"] for s in sources),
        "State: %s" % (", ".join("%s=%s" % (k, v) for k, v in sorted(state.items())) or "not seeded yet"),
    ])
    message_id = telegram_send(tg_token, tg_chat, text)
    print("TEST MESSAGE SENT, message_id=%s" % message_id)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="JSON list of release sources")
    ap.add_argument("--state", required=True, help="JSON state file with per-repo watermarks")
    ap.add_argument("--dry-run", action="store_true", help="print messages, no Telegram, no state write")
    ap.add_argument("--no-telegram", action="store_true", help="print messages and write state, but do not send")
    ap.add_argument("--test-message", action="store_true", help="send a Telegram test message first, then run normally")
    args = ap.parse_args()

    with open(args.config) as f:
        sources = json.load(f)
    state = {}
    if os.path.exists(args.state):
        with open(args.state) as f:
            state = json.load(f)

    gh_token = os.environ.get("GH_TOKEN", "")
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    now = datetime.now(timezone.utc)
    failed = False
    summary = []

    if args.test_message:
        try:
            send_test_message(sources, state, tg_token, tg_chat)
        except Exception as exc:
            print("TEST MESSAGE FAILED: %s" % exc)
            return 1

    for source in sources:
        repo = source["repo"]
        watermark = parse_ts(state[repo]) if state.get(repo) else None
        try:
            messages, new_wm = evaluate(source, watermark, now, gh_token)
        except Exception as exc:
            summary.append("%s: ERROR %s" % (repo, exc))
            failed = True
            continue

        if watermark is None:
            state[repo] = fmt_ts(new_wm) if new_wm else fmt_ts(EPOCH)
            summary.append("%s: seeded, watermark=%s" % (repo, state[repo]))
            continue

        repo_failed = False
        delivered_wm = None
        sending = not (args.dry_run or args.no_telegram)
        for pub, text in messages:
            try:
                message_id = telegram_send(tg_token, tg_chat, text) if sending else None
                print("%s:\n%s\n" % ("SENT message_id=%s" % message_id if sending else "WOULD SEND", text))
                delivered_wm = pub
            except Exception as exc:
                summary.append("%s: TELEGRAM ERROR %s" % (repo, exc))
                repo_failed = True
                failed = True
                break

        if repo_failed:
            final_wm = delivered_wm or watermark
        elif new_wm and new_wm > watermark:
            final_wm = new_wm
        else:
            final_wm = watermark
        state[repo] = fmt_ts(final_wm)
        summary.append("%s: new=%d watermark=%s%s" % (
            repo, len(messages), state[repo], " PARTIAL, retry next run" if repo_failed else ""))

    if args.dry_run:
        print("DRY RUN, state not written. State would be:")
        print(json.dumps(state, indent=2, sort_keys=True))
    else:
        tmp = args.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, args.state)
    print("\n".join(summary))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
