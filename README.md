<div align="center">

<img src="src/epic_status/static/icon.svg" alt="" width="96" height="96">

# epic-status

**The live status of Epic Cash nodes, Epicbox relays and mining pools.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](.python-version)

[Run from source](#run-from-source) · [Deployment](#deployment) · [Security](SECURITY.md) ·
[Documentation](https://docs.btlabs.uk)

Source: [GitHub](https://github.com/BTLabsUK/epic-status)

</div>

epic-status checks public Epic Cash nodes, Epicbox relays and mining pools on mainnet and
floonet, and shows which are up, in sync and on the same chain. It offers a JSON API
(`/api/v1/status.json`), a quick check for anyone's host and, optionally, a mirror as a Tor
onion service. BT Labs runs it at <https://status.btlabs.uk>; anyone can host their own.

![The status board: chain verdict, tip height, and the public nodes table](docs/screenshot.png)

> **Status: in production.** It has run status.btlabs.uk since 2026. The configuration and the
> API may still change.

## Host your own

With no configuration beyond the steps in [Run from source](#run-from-source), the page is a
neutral "Epic Cash Status": no credit line, no Donate page, no onion row, and the default
targets in `config/targets.toml`. To make it yours:

1. Copy `config/site.example.toml` to `config/site.toml`, edit it and set
   `EPIC_STATUS_SITE_FILE=./config/site.toml`. It holds the site name, URL, footer credit,
   contact address and links, the onion address and the Donate page. Every key is optional.
   Plain keys go before the `[[links]]` and `[[donate]]` tables.
2. To monitor more servers than the defaults, put them in a second file in the same format as
   `config/targets.toml` and set `EPIC_STATUS_TARGETS_EXTRA` to it. Rows in both files with
   the same slug are refused.
3. Set `EPIC_STATUS_SITE_URL`, `EPIC_STATUS_PROBER_ID` and, to link your fork,
   `EPIC_STATUS_SOURCE_URL`. A setting in the environment wins over the same key in the site
   file.

What is optional:

| Part | Without it | To turn it on |
|---|---|---|
| Tor mirror | No onion row in the footer | `onion_url` in the site file, plus [DEPLOY.md](DEPLOY.md) |
| Donate page | `/donate` answers 404, no footer link | `[[donate]]` entries |
| Signed Epicbox address | The Donate page shows the address from the file | `[signed_public]` and `live = true` on an entry |
| Rates API | `/market` shows no price | Run the collector, see [docs/rates.md](docs/rates.md) |
| Rates signing | The collector writes plain JSON and the Market page says so | A key from `epic-status rates keygen` |

The signing key and the keyring are yours alone. A wallet that pins another operator's key
accepts only that operator's files, so a host that signs nothing is fine for readers and for
wallets that do not pin. The footer's "Source" link defaults to this repository.

## Run from source

Requirements: Linux, [uv](https://docs.astral.sh/uv/) and Python 3.12 (see `.python-version`),
and outbound HTTPS/WSS to the hosts you monitor.

```sh
git clone https://github.com/BTLabsUK/epic-status.git && cd epic-status
uv sync
cp .env.example .env
uv run epic-status serve
```

Open <http://127.0.0.1:13431>. Every setting is an `EPIC_STATUS_*` variable, listed with its
default in `.env.example`; set at least `EPIC_STATUS_SITE_URL` and `EPIC_STATUS_PROBER_ID` (a
name for where it runs, such as `yourname-nyc`). Keep `.env` out of git. `config/targets.toml`
lists what to monitor and ships with the known public hosts. To probe one host without starting
the service: `uv run epic-status check node.epiccash.com:3413`.

## Epicmail relays

[Epicmail](https://github.com/BTLabsUK/epicmail) is an Epicbox relay that speaks the same
websocket protocol and adds transaction cancel (protocol 3.1.0), mux/1 and an HTTPS pull
API. The board marks the relays that run it and reads more about them:

- **Detection.** A relay is Epicmail when its `/.well-known/epicbox.json` says
  `"software": "epicmail"`. Nothing needs configuring; a relay submitted as an Epicbox
  relay gets the badge the same way. The document is read when a relay is first seen,
  when its websocket `GetVersion` answer changes, and otherwise once a week (every six
  hours for a relay already known to be Epicmail). The classic relay answers that path
  with its status page, which is why it stays rare.
- **Health.** For an Epicmail relay, `/status.json` is read every two minutes (`/ready`
  when it is missing) for one fact: whether it can take mail (message store OK, not
  restarting). A relay that completes the handshake but reports its store failing or a
  restart in progress is shown as degraded. The traffic counts in that document
  (sockets, mailboxes, waiting messages, forward queue) are not read or published.
- **The websocket handshake stays the check of record** for every relay, Epicmail or
  not, so uptime figures mean the same thing for all of them.
- **API.** Each relay in `/api/v1/status.json` gains `software` (`"epicmail"`, another
  self-described name, or `null`) and `epicmail` (the details above, or `null`).
  `/api/v1/epicbox.json` gains an `epicmail` list: the hosts in `epicbox` that run it.
  No existing field changed.

Cadences are `EPIC_STATUS_CADENCE__EPICMAIL_STATUS_S`, `EPIC_STATUS_CADENCE__EPICMAIL_INFO_S`,
`EPIC_STATUS_CADENCE__RELAY_DETECT_S` and `EPIC_STATUS_CADENCE__EPICMAIL_TIMEOUT_S`. By hand:
`uv run epic-status check --kind epicbox epicbox.example.org` prints what the board would see.

## Configuration extras

### Connect your own Epic node (optional)

Only the node's foreign API (`/v2/foreign`) is used. Never give it your owner API or
`api_secret`. Add the node to `config/targets.toml` by its public URL, even if it runs
on the same machine:

```toml
[[node]]
slug = "node.example.org"
display_host = "node.example.org"
endpoint = "https://node.example.org"
operator = "Your name"
ours = true
```

### Notify the operator of new submissions (optional)

Set `EPIC_STATUS_NOTIFY_URL` and `EPIC_STATUS_NOTIFY_TOKEN` to have a bot DM you one line
(kind, host, time, link to `/admin`) for each new submission. The token is a scoped bearer
token for a `POST` endpoint that accepts `{"kind", "host", "received", "link"}`; keep it in
an `EnvironmentFile` outside git. If the endpoint is down the submission still succeeds and
the notice is retried a few times over about six minutes, then dropped and logged.

### Server icons (optional)

Each node, relay or pool can have an icon, which wallets draw in their server pickers.
All of its settings are in `config/icons.toml`: accepted types (PNG, JPEG, WebP; SVG is
refused), the upload size and pixel limits, the output sizes (128 and 256 px), the
storage directory (`data/icons/`, outside any web root) and how long rejected files are
kept, and the upload rate limits.

Every upload is decoded and redrawn as square PNGs with no metadata; the uploaded bytes
are never stored or served. Icons sent with a public request (the form's optional
**Icon** field, or `-F icon=@logo.png` on `POST /api/v1/submit`) wait as *pending*
until approved at `/admin`, under **Icons waiting**, separately from the request.

At `/admin` each monitored target has an **Icon** area: the icon on the wallet's light and
dark tiles, **Upload** (published at once), **From URL** (fetched into a preview, then
**Use this icon** or **Discard**) and **Remove icon**. A URL fetch is https only, checks
every hop's address (no private, loopback, link-local or this server's own addresses),
follows at most 3 redirects by hand, streams with the same 1 MB cap, gives up after 10 s
and sends no cookies or credentials. Behind the same login and CSRF token:

| Route | Body (multipart) | Does |
|---|---|---|
| `POST /admin/api/icon` | `csrf`, `target_id`, `icon` | Set the icon; returns JSON with what status.json now publishes |
| `POST /admin/icon` | the same | The same, for the plain form |
| `POST /admin/icon/fetch` | `csrf`, `target_id`, `url` (form) | Fetch an image into a preview |
| `POST /admin/icon/review` | `csrf`, `icon_id`, `decision=approve\|reject` | Decide a pending icon or a fetched preview |
| `POST /admin/icon/remove` | `csrf`, `target_id` | Take the icon down |
| `GET /admin/icons/<hash>-<size>.png` | | Preview any stored icon, pending included |

From a shell on the host: `uv run epic-status icon-set node node.example.org logo.png`
and `uv run epic-status icon-remove node node.example.org`.

The board shows each server's icon in a tile beside its host name, and a larger one in
its detail panel; a server with none gets two initials, by the same rule as the wallet
(from the operator's name, else from the host). Approved icons appear in `/api/v1/status.json` as `icon` on each target — `url` (the
largest), `urls` by size, `hash` and `updated_at`, or `null` for none — and are served
from `GET /api/v1/icons/<hash>-<size>.png` as `image/png` with `nosniff` and a one-year
immutable cache. Set `EPIC_STATUS_ONION_URL` and requests arriving over the onion get
icon URLs on the onion address. Back up `data/icons/` with `data/status.db`.


## Deployment

Run it under systemd behind nginx, bound to loopback. `ops/` holds the files:

- `ops/systemd/epic-status.service`: the service.
- `ops/nginx/`: the site, a rate-limit zone file and the onion backend.
- `ops/tor/torrc` and `ops/systemd/epic-status-tor.service`: Tor for the onion mirror.

Paths in these files (`/opt/epic-status`, `/opt/epic-status-tor`), the user and the
`server_name` are examples: edit them for your machine. Back up `data/status.db` and
`data/icons/`. Step by step: [DEPLOY.md](DEPLOY.md).

## Project structure

| Path | What it holds |
|---|---|
| `src/epic_status/` | The service: probes, poller, scoring, API, admin, rendering, CLI |
| `src/epic_status/templates/`, `static/` | HTML templates, CSS, JS, flags and fonts |
| `config/` | `targets.toml` (what is monitored), `icons.toml` (icon limits), `rates.toml`, `site.example.toml` (branding and Donate page, copy and edit) |
| `ops/` | nginx, systemd and Tor files for deployment |
| `tests/` | The pytest suite |
| `docs/` | The README screenshot |
| `PRODUCT.md`, `DESIGN.md` | What the page is for and how it looks |

## Testing

```sh
uv sync --extra dev
uv run pytest -q
```

## Security

Report vulnerabilities to **support@btlabs.uk** not as a
public issue. See [SECURITY.md](SECURITY.md).

## Contributing

Pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first; it is short. This
project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Licence

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

## Documentation

<https://docs.btlabs.uk>

---

<div align="center">Made by BT Labs</div>
