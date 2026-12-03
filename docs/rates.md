# Rates API

Signed exchange rates for Epic Cash: the EPIC price in USD, in about 150 fiat currencies, two
metals and seven coins, with history for charts. Epic wallets use it in place of CoinGecko.
It is free to use, for anyone. Please credit the sources (list below).

Base address on the hosted instance: `https://status.btlabs.uk/api/v1/rates/`, also on its onion
address at the same path. Any instance that runs the collector serves the same paths; see
[Run your own](#run-your-own).

| File | Signed | Changes | Expires | Cache-Control max-age |
| --- | --- | --- | --- | --- |
| `latest.json` | yes | every minute | 2 days | 60 s |
| `currencies.json` | yes | when the currency list changes, at least every 30 days | 1 year | 3600 s |
| `history/<code>.json` | yes | every 5 minutes | 7 days | 300 s |
| `health.json` | no | every minute | | 60 s |
| `/api/v1/price.json` | no | every minute | | 60 s |

All are static files served by nginx, with an ETag. Revalidate with `If-None-Match` and the
server answers `304`. CORS is open (`Access-Control-Allow-Origin: *`). Requests are not logged.

The page at [/rates](https://status.btlabs.uk/rates) shows the same data: the price, how it was
made, the sources and their health.

## Signatures

`latest.json`, `currencies.json` and `history/<code>.json` are DSSE envelopes signed with
Ed25519, in the format of FORMAT.md v1: `{"payloadType", "payload" (base64),
"signatures": [{"keyid", "sig"}]}`, where the key id is the first 16 hex digits of the SHA-256
of the raw public key. Check the signature, the payload type, `expires_at` and that `serial`
never goes down before you use a file.

| Payload type | File | Size cap |
| --- | --- | --- |
| `application/vnd.btlabs.rates+json` | `latest.json` | 64 KiB |
| `application/vnd.btlabs.currencies+json` | `currencies.json` | 256 KiB |
| `application/vnd.btlabs.rates-history+json` | `history/<code>.json` | 64 KiB |

Keys of the hosted instance (`config/btlabs/rates-keyring.json`):

| Key id | Label | Rank |
| --- | --- | --- |
| `ba9b3e36819ce116` | `btlabs-rates-2026-a` | 1, signs the files |
| `0f5cacaeca7e9ccf` | `btlabs-rates-2026-b` | 2, kept offline to revoke or replace key 1 |

`epic-status rates verify <dir> --keyring <file>` checks a copy of the files the way a wallet
does.

## Payloads

Every signed payload has `schema` (1), `serial` (unix seconds, strictly increasing per file),
`issued_at` and `expires_at` (UTC, `YYYY-MM-DDTHH:MM:SSZ`). Currency codes are lower case.

### `latest.json`

```json
{"schema": 1, "serial": 1796291087, "issued_at": "2026-12-03T09:44:47Z",
 "as_of": "2026-12-03T09:44:47Z", "expires_at": "2026-12-05T09:44:47Z",
 "epic": {"usd": 0.975995, "as_of": "2026-12-03T09:44:47Z", "change_24h": null,
          "volume_usd_24h": 65072.25, "markets": 2, "status": "ok"},
 "fx_date": "2026-12-03",
 "rates": {"aed": 3.58434, "btc": 1.80968e-05, "eur": 0.897437, "usd": 0.975995}}
```

- `rates`: the price of 1 EPIC in each currency, six significant digits.
- `epic.status`: `ok`; `degraded` (one market, or the markets disagree); `stale` (no usable
  market for 30 minutes, the last price is kept). Show a stale price as stale.
- `fx_date`: the reference date of the FX tables. `fx_age_days`, when present, lists the
  currencies whose rate is more than 3 days older. A rate more than 30 days old is left out.

### `currencies.json`

The list of currencies in `rates`, with what a wallet needs to show them: `code`, `kind`
(`fiat`, `metal`, `crypto`), `digits`, `symbol`, `flag` and `countries`.

### `history/<code>.json`

```json
{"schema": 1, "code": "eur", "as_of": "...", "series": {
  "1d": {"start": 1796204700, "step": 300, "v": [null, null, 0.896771]},
  "7d": {...}, "30d": {...}, "1y": {...}, "all": {...}}}
```

The EPIC price in `<code>` over time. `v[i]` is the value at `start + i * step`; `null` is a gap.
Steps: `1d` 5 min, `7d` 1 h, `30d` 4 h, `1y` 1 day, `all` 1 week.

### `health.json`

Plain JSON for monitoring: the EPIC result with each market and why it counts or not, the
majors, FX coverage and every source's last answer and error.

### `/api/v1/price.json`

The older unsigned shape that wallets read before this API, kept for them:

```json
{"schema": 1, "coin": "epic-cash", "source": "btlabs", "updated_at": "...",
 "source_updated_at": "...", "prices": {"usd": 0.975995, "eur": 0.897437, "btc": 1.80968e-05}}
```

## How the numbers are made

Settings are in `config/rates.toml`. The collector runs every minute.

**EPIC.** From the NonKYC EPIC/USDT and EPIC/XMR markets. EPIC/XMR is converted with NonKYC's own
XMR/USDT, and only while that is within 3 % of the majors' XMR/USD. USDT counts as USD within
0.5 %. A market is dropped when its book spread is over 10 %, its 24 h volume under $500, or it
has not traded for 6 hours; with no trade in 15 minutes the mid price is used. With three or more
markets, outliers are dropped and no market weighs more than 60 %. Two markets more than 10 %
apart: the larger one is used and the status is `degraded`. The published price is the
volume-weighted mean, then the median of the last 5 results. A move over 25 % is held until it
lasts 3 runs.

**Coins.** BTC, ETH, LTC, SOL, XMR, USDT and USDC in USD: the median of Coinbase Exchange, Kraken
and Bitstamp. Coinbase has no XMR or USDC, Bitstamp no XMR.

**Fiat and metals.** Frankfurter every 15 minutes, checked against the ECB and NBP tables A and
B. A rate more than 2 % off the central bank uses the central bank. A move over 20 % from one
source waits for the next table. Pegged currencies (BMD, BTN, KYD, FKP, SHP) follow their
anchor. KPW and VED get no rate.

**CoinGecko** is fetched every 10 minutes and shown on the Rates page as a check. It is never
stored as a price or served.

## Credits

- [NonKYC](https://nonkyc.io): EPIC/USDT, EPIC/XMR and XMR/USDT markets
- [Coinbase Exchange](https://exchange.coinbase.com), [Kraken](https://www.kraken.com),
  [Bitstamp](https://www.bitstamp.net): coin prices in USD
- [Frankfurter](https://frankfurter.dev): daily FX rates from central banks
- [European Central Bank](https://www.ecb.europa.eu): euro reference rates
- [Narodowy Bank Polski](https://nbp.pl): tables A and B
- [CoinGecko](https://www.coingecko.com): the EPIC price check
- [Unicode CLDR](https://cldr.unicode.org) and SIX (ISO 4217): currency names, symbols and digits

## Run your own

Rates are optional, and so is signing. The collector needs no key:

- **Unsigned.** With no signing key the collector writes `latest.json`, `currencies.json` and
  `history/<code>.json` as plain JSON holding the payload itself (no envelope), and the Rates
  page says the files are not signed. A wallet that pins a key will not accept them; the
  hosted instance's wallet only talks to the hosted instance.
- **Signed.** Make a key with `epic-status rates keygen`, hand it in as `signing.key`
  (`LoadCredential=`) or `EPIC_STATUS_RATES_KEY`, and list the public keys in a keyring file
  for `epic-status rates verify`.
- **Require a key.** `EPIC_STATUS_RATES_REQUIRE_SIGNING=true` makes the collector refuse to
  publish when no key loads, so a lost credential never turns into silent unsigned output.
- **Names.** The `[rates]` table of the site file (`config/site.example.toml`) sets the
  `source` of `price.json`, the User-Agent sent to the price sources, the keyring and how the
  Rates page names the key. Without it the source is `epic-status`.
- **Price sources.** `config/rates.toml` lists the markets and FX sources. Check each
  provider's terms before you run it publicly, and credit them.

## For operators

- Code: `src/epic_status/rates/`. CLI: `epic-status rates collect | backfill | build-meta |
  keygen | verify | migrate`.
- Service: `ops/systemd/epic-rates.service` (oneshot) and `epic-rates.timer` (every minute).
  It keeps a SQLite store, writes the signed files to a directory that nginx serves as
  `/api/v1/rates/`, and optionally the legacy `price.json`. The signing key (PEM PKCS8
  Ed25519) is handed in with systemd's `LoadCredential=` (`signing.key`) or `EPIC_STATUS_RATES_KEY`
  (a path); it is never logged. `epic-status rates keygen` makes one.
- nginx: `ops/nginx/` serves the files from disk with the `status_rates` zone and the
  Cache-Control map in `status-ratelimit.conf`. Wallets are not throttled: a loose per-address
  limit with a large burst.
- Back-fill once after the first run: `epic-status rates backfill --db <path to the store>`
  (EPIC daily candles, the ECB history and the Frankfurter series; it never overwrites live
  data).
- Health check: `GET /rates/ok` on the board (proxied to the app, not under the static
  `/api/v1/rates/`). It answers `200 ok`, or `503` with one line naming each problem: the EPIC
  price is stale, a source has failed for over an hour, `latest.json` or `health.json` is
  over 10 minutes old, or the rates directory is missing. The thresholds are `[alarms]` in
  `config/rates.toml`. `Cache-Control: no-store`. Point any HTTPS uptime monitor at it; any
  answer other than 2xx is an alarm.
