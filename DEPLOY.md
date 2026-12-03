# Self-hosting Epic Status

This guide runs the board on one Linux machine: a systemd service on loopback, nginx in front
for TLS and rate limits, and optionally a Tor onion mirror. The files in `ops/` are templates.
Every path, user, host name and address in them is an example: replace them for your machine.

## Requirements

- Linux with systemd, nginx and a certificate for your host name.
- Python 3.12 and [uv](https://docs.astral.sh/uv/).
- Optional: Tor, for an onion mirror.

## Install

```sh
sudo useradd --system --home /opt/epic-status --shell /usr/sbin/nologin epic-status
sudo git clone https://github.com/BTLabsUK/epic-status /opt/epic-status
cd /opt/epic-status
sudo -u epic-status uv sync --frozen
sudo install -d -o epic-status -g epic-status /opt/epic-status/data
```

Copy `.env.example` values you need into the unit's `Environment=` lines (see the README for
every `EPIC_STATUS_*` setting). Keep secrets, such as the admin password hash, in an
`EnvironmentFile=` that only root can read, never in the unit file.

## Service

```sh
sudo install -m 0644 ops/systemd/epic-status.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now epic-status
```

The service listens on `127.0.0.1` only. The submit endpoint accepts unauthenticated writes
by design, so the loopback bind and the nginx rate limits are the access control. Do not
bind it to a public address.

## nginx

Install the rate-limit zones first, then the site, and read the output of `nginx -t` before
you reload:

```sh
sudo install -m 0644 ops/nginx/status-ratelimit.conf /etc/nginx/conf.d/
sudo install -m 0644 ops/nginx/status.example.org.conf /etc/nginx/sites-available/epic-status
sudo ln -sfn /etc/nginx/sites-available/epic-status /etc/nginx/sites-enabled/epic-status
sudo nginx -t && sudo systemctl reload nginx
```

Edit `server_name`, the certificate paths and the upstream port first. The zone file goes in
`conf.d/` because `limit_req_zone` is only valid in the `http` context.

## Tor onion mirror (optional)

1. Install `ops/nginx/status-onion.conf` into `conf.d/`; it listens on a loopback port.
2. Install `ops/tor/torrc` and `ops/systemd/epic-status-tor.service`, enable the unit.
3. Read the onion address from the `hostname` file in the `HiddenServiceDir` and set
   `EPIC_STATUS_ONION_URL`.

## Rates collector (optional)

`ops/systemd/epic-rates.service` and `epic-rates.timer` run the collector once a minute.
See [docs/rates.md](docs/rates.md) for the settings and the signing key.

## Updating

```sh
cd /opt/epic-status
sudo -u epic-status tar --exclude=.venv -czf ../epic-status-backup.tgz -C .. epic-status   # data/ is inside
sudo -u epic-status git fetch origin && sudo -u epic-status git merge --ff-only origin/main
sudo -u epic-status uv sync --frozen        # only when pyproject.toml or uv.lock changed
sudo systemctl restart epic-status
systemctl is-active epic-status
curl -s http://127.0.0.1:13431/api/v1/status.json | head -c 300
```

The unit runs `uv run --no-sync`, so it never installs anything by itself: run `uv sync` as
part of an update.

## Rollback

`git reset --hard <previous commit>` (the old `HEAD` is in `git reflog`), `uv sync --frozen`
if the lock changed, then restart the service. The database is not migrated backwards:
restore `data/status.db` from your backup only if a release changed its schema.
