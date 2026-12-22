# Collator Monitor (Polkadot + Kusama ecosystem)

Tracks whether your collators/nodes are visible on the official [Polkadot Telemetry](https://telemetry.polkadot.io/) — without needing access to the nodes themselves. Works for **any chain in the telemetry registry**: Polkadot Bulletin, Kusama People, Polkadot Asset Hub, the relays themselves, and 150+ more.

Two data sources, one dashboard:

1. **Telemetry** — connects to `wss://feed.telemetry.polkadot.io/feed`, discovers all chains from the live registry and subscribes to every chain that has configured nodes (one WSS connection per chain, in parallel). Matches by **libp2p PeerID** (recommended — stable across restarts) or **telemetry display name** (exact case-insensitive, unambiguous-substring fallback). Answers: *is my node running and visible?*
2. **On-chain** — reads `Session.Validators`, `CollatorSelection.Candidates` and `CollatorSelection.Invulnerables` via `state_getStorage` on public RPC endpoints (no `state_call` needed). Matches your **SS58 address** in any format — Kusama- and Polkadot-style both decode to the same 32-byte account, so either prefix works on any chain. Answers: *is my collator in the active set / still a candidate?*

Runs as a GitHub Actions cron every 2 hours.

**Privacy**: Node PeerIDs are stored in GitHub Secrets, not in the repo. The public `status.json` only shows truncated PeerIDs (`12D3KooW…MRnr`).

## How it works

```
GitHub Actions (every 2 hours)
  └─ scripts/check.mjs
       ├─ reads  NODES_CONFIG secret           (your nodes - private)
       ├─ opens  WSS to feed.telemetry.polkadot.io/feed
       ├─ harvests the chain registry (AddedChain messages — no hardcoded genesis hashes)
       ├─ resolves each configured chain by label (exact or unique substring)
       ├─ opens one parallel listen session per chain (5 min)
       ├─ matches nodes by PeerID or display name
       ├─ detects offline transitions (alerts on first missed check by default)
       ├─ sends  Telegram alert on transition
       ├─ scans finalized blocks since last run for incoming transfers (native + USDT) — alerts per deposit
       └─ writes status.json              (PeerIDs truncated, committed to repo)

GitHub Pages
  └─ index.html fetches status.json every 5 min and renders the dashboard
```

A node counts as **offline** only if it does not appear in its chain's feed at the end of the listen window. If a chain's feed (or the whole telemetry server) is unreachable, affected nodes are marked `error` and offline counting pauses — a broken telemetry server never causes false "offline" alerts.

| Status | Meaning |
|--------|---------|
| `online` | Present in the telemetry feed with fresh blocks |
| `stale` | Present but flagged stale (no fresh telemetry for ~2 min) |
| `offline` | Not in the feed — alerts on the first missed check |
| `error` | Chain feed unreachable / chain unknown — offline counting paused |

> **Telemetry carries no addresses** (the GRANDPA authority-set messages are not emitted by the current backend — verified against Polkadot, Kusama and the system parachains), so address monitoring goes on-chain instead: the checker reads the active/candidate sets directly from the chain's storage over public RPC. PeerID remains the right identity for telemetry; display names are operator-chosen and not enforced unique.

**On-chain semantics** (per watched address):

| `chainStatus` | Meaning | Alert |
|---------------|---------|-------|
| `active` | In `Session.Validators` — currently authoring blocks | — |
| `standby` | Candidate/invulnerable, not in this session's active set (normal rotation) | — |
| `missing` | Not in validators, candidates or invulnerables — kicked/unbonded | after N consecutive checks |
| (RPC error) | Endpoint unreachable | no alert (offline counting paused) |

Relay chains (Polkadot/Kusama): the set is era-based and huge (600/700), so addresses there are display-only — `active`/`standby`, no missing-alerts. System parachains: `missing` means your bond left the candidate list — that alerts.

**Incoming transfers (deposits)** — every run also scans the finalized blocks since the previous run (`chains.<label>.lastScannedBlock` in status.json; first run: last 50 blocks) for transfers *to* each watched address: `balances.Transfer` (native KSM/DOT) and, on Asset Hub, `assets.Transferred`/`assets.Issued` for USDT (asset 1984 — override per chain with `"depositAssets": { "Polkadot Asset Hub": [1984] }` in config.json). All hits of one node in one run become a single Telegram message:

```
Deposit received

ExtraCoin (Polkadot Asset Hub)
12EXTrrfo9LTbK7ToB5XekXJysjoWCg3SyqgAMaFpXyXHQUF
USDT 1,500 from 14QKFrBmnhP5xoH1t7nC2q7mssgj671AhzThsGewVj3Ea8Xt (block 23852214)
DOT 0.1 from 1cG9zmMQZLHgDqnbBG13Pt2Df6PHmBNqG8EYUXQn9EdWa9j (block 23852545)
```

Reward payouts are not `Transfer` events and stay silent. The scan reads raw `System.Events` bytes and matches the pallet/variant index bytes (verified against chain metadata spec 2006000: Balances = 10, Assets = 50); after a runtime upgrade that reorders pallets it keeps running but matches nothing — `depositScan.nativePatterns` in status.json holds the raw pattern count per window (0 across hundreds of blocks on a busy chain = index changed). Knobs: `DEPOSIT_SCAN_FIRST` (50), `DEPOSIT_SCAN_MAX` (2000), `DEPOSIT_SCAN_BUDGET_MS` (150000), `TELEGRAM_DRY_RUN=1` (print alerts instead of sending). Detection latency = cron interval (2 h at `7 */2 * * *`).

## Dashboard

- **Watched collators** — one card per configured node. The colored left edge shows the relay (purple = Polkadot, orange = Kusama, grey = other) and a vertical label with the chain name, relay prefix stripped: a Polkadot Bulletin card says **bulletin**, Kusama People says **people**, a relay itself says **polkadot**/**kusama**. Each card shows best/finalized block, peers, TtPB, average upload/download, state cache size, client version, uptime, consecutive-offline count and a best-block history sparkline.
- **All nodes on telemetry** — per chain: every node currently visible on telemetry, with block lag vs. chain best, one "Show all N nodes" toggle per chain. Hover a truncated PeerID to see the full one — the easiest way to find PeerIDs of nodes you want to watch.
- Cards sort offline/stale/error first, then by chain. The banner at the top lists offline nodes; if the telemetry feed itself is down, it says so and offline detection pauses.

## Adding nodes

Add entries to the `NODES_CONFIG` secret (or `config.json`). Any chain visible on [telemetry.polkadot.io](https://telemetry.polkadot.io/) works — the chain registry is discovered live every run, so new chains are picked up automatically. Polkadot- and Kusama-side chains are equally supported.

**Where to get the PeerID:**

| Source | How |
|--------|-----|
| On the node itself | `journalctl -u <service> -b \| grep "Local node identity"` (or docker logs) |
| Telemetry dashboard | Chain section → "Show all nodes" → hover the truncated PeerID for the full one |
| status.json | `chains.<label>.nodesTable[].peerId` (full value; only the watched-node section truncates) |

**Chain label resolution**: `chain` is matched against the live telemetry registry — exact label first (e.g. `"Polkadot Bulletin"`), then unique substring (`"people kusama"`, `"asset hub"`). A raw genesis hash (`0x…`, 64 hex chars) also works. Ambiguous substrings (e.g. just `"people"` when several People chains exist) fail loudly with `error` instead of silently matching the wrong chain.

**Name matching** (`name` instead of `peerId`): exact case-insensitive display-name match, falling back to substring if exactly one node matches. Ambiguity → `error`. Names are operator-chosen; PeerID is safer.

## Quick start

### 1. Fork this repo

### 2. Add GitHub Secrets

Go to **Settings → Secrets and variables → Actions** and add these repository secrets:

| Secret | Required | Example value |
|--------|----------|---------------|
| `NODES_CONFIG` | **Yes** | See below |
| `TELEGRAM_BOT_TOKEN` | Optional | `123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11` |
| `TELEGRAM_CHAT_ID` | Optional (but required if token is set) | `123456789` or `123456789,987654321` |

#### `NODES_CONFIG` format

```json
{
  "nodes": [
    {
      "chain": "Polkadot Bulletin",
      "peerId": "12D3KooWMc7ZJ6JGiehG1H45JL69QTPivEBnzm8LihkEEFjYMRnr",
      "label": "ExtraCoin"
    },
    {
      "chain": "Kusama People",
      "name": "ExtraCoin",
      "label": "ExtraCoin (People)"
    },
    {
      "chain": "Polkadot Asset Hub",
      "address": "15oF4uVJwmo4TdGW7VfQxNLavjCXviqxT9S1MgbjMNHr6Sp5",
      "label": "My AH collator (by address)"
    }
  ],
  "consecutiveOfflineChecksBeforeAlert": 2
}
```

- `chain` — telemetry chain label (exact, unique substring, or genesis hash)
- `peerId` — recommended for telemetry, stable across node restarts
- `name` — alternative telemetry matcher: exact case-insensitive display name; falls back to substring if exactly one node matches
- `address` — SS58 address (any prefix — Kusama `C…`/`F…`/`G…`/`H…` and Polkadot `1…`/`5…` styles both work; decoded and matched by the raw account). Can be combined with `peerId`/`name` in one entry for full visibility, or used alone
- `label` — what the dashboard card shows
- `consecutiveOfflineChecksBeforeAlert` — default 1: alert fires on the first missed check, so max latency = one schedule interval (2 h). Raise it to damp single-run hiccups (e.g. telemetry restarts).

#### Getting Telegram credentials

1. **Create bot**: Message [@BotFather](https://t.me/botfather) → `/newbot` → follow prompts → copy the token
2. **Set bot profile pic** (optional): `/setuserpic` → upload `telegramBotProfilePic.png` from this repo
3. **Get your chat ID**: send any message to your bot, then open `https://api.telegram.org/botYOUR_TOKEN/getUpdates` and look for `"chat":{"id":123456789`

### 3. Enable GitHub Pages

**Settings → Pages** → Source: **Deploy from a branch** → Branch: `main`, folder: `/ (root)`

Dashboard: `https://YOUR_USERNAME.github.io/bulletin-collator-monitor/`

### 4. Trigger first run

**Actions → Collator monitor → Run workflow**

## GitHub Actions usage

The scheduled workflow runs **every 2 hours** (12 runs/day, ~6 min each ≈ 72 min of Actions time per day — far below any free-tier limit). One run covers **all** configured chains and nodes: the checker opens one telemetry session per chain in parallel, so adding more nodes/chains does not add runs or minutes.

- To change the cadence: edit `.github/workflows/monitor.yml` (`schedule → cron`, currently `7 */2 * * *` — minute 7 avoids the top-of-hour rush on shared runners).
- `status.json` commits use `[skip ci]`, so they never trigger additional runs.
- Alert latency = schedule × `consecutiveOfflineChecksBeforeAlert` (default 1 × 2 h = 2 h).

## Stable release notifier

GitHub's own "Releases" watch cannot exclude pre-releases, and several chain repos publish runtime-only or crates-only releases as ordinary releases. A second workflow (`.github/workflows/release-notifier.yml`, every 15 minutes) therefore polls the GitHub API itself:

- `release-sources.json` lists the repos to watch and, per repo, the asset name(s) that make a release a *node binary release* (regex per asset).
- A release alerts only if it is `prerelease=false`, `draft=false`, carries a matching asset and is newer than the per-repo watermark in `release-notifier-state.json`. Pre-releases, runtime-only WASM releases and crates-only patches stay silent.
- Releases younger than 10 minutes are ignored (assets may still be uploading); asset-less stable releases hold the watermark for 6 hours before being skipped.
- Telegram failure or GitHub API error: the run fails, you get a failure ping with the run URL, nothing is marked as sent and the next run retries.
- The first run seeds the watermarks silently. **Actions → Release notifier → Run workflow** with `test_message` checked sends a Telegram test message and then runs the normal check.

To avoid double notifications, set the GitHub watch of the listed repos to **Participate and @mentions** (repo → **Watch** → **Participate and @mentions**). Cost: 96 short runs per day, roughly 30 minutes of Actions time.

## Files

| File | Purpose |
|------|---------|
| `config.json` | Template only. Real config comes from `NODES_CONFIG` secret. |
| `status.json` | Auto-updated by CI. PeerIDs are truncated for privacy. |
| `index.html` | Dashboard. Fetches `status.json` every 5 min. |
| `scripts/check.mjs` | Node.js checker. Runs in GitHub Actions. No dependencies. |
| `rpcUrls` (config) | Per-chain RPC endpoints. Defaults: Polkadot, Kusama, both Asset Hubs, both People, both Coretime chains. Bulletin has no public RPC — telemetry-only there. |
| `.github/workflows/monitor.yml` | Cron schedule + git-push logic. |
| `scripts/release_notifier.py` | Stable-release poller: asset-aware per-repo check, Telegram alert, watermark state. |
| `release-sources.json` | Repos and asset patterns watched by the release notifier. |
| `release-notifier-state.json` | Auto-updated by CI. Per-repo watermark of the last processed release. |
| `.github/workflows/release-notifier.yml` | Release notifier cron (every 15 min) + git-push logic. |

## Local development

```bash
node scripts/check.mjs        # full run: registry discovery + 5 min listen windows
DISCOVER_MS=8000 LISTEN_MS=20000 node scripts/check.mjs   # short test run
NODES_CONFIG="$(cat my-nodes.json)" node scripts/check.mjs # test with your own config
npx serve . -p 3000           # serve the dashboard locally
```

No `npm install` needed — the checker uses only Node.js built-ins (Node 22+ has native `WebSocket`; the workflow pins Node 22).
