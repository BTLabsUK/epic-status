"""Everything that makes an instance *this* operator's: name, credit, contact, donation addresses.

One optional TOML file (`EPIC_STATUS_SITE_FILE`). Without it the page is a neutral
"Epic Cash Status" with no credit line, no donate page and no onion row, so anyone can
run an instance and add only what is theirs. Relative paths inside the file (a keyring)
are read from the file's own directory.

`config/site.example.toml` lists every key.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FooterLink(_Strict):
    label: str = Field(min_length=1)
    url: str = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def _http_or_mailto(cls, value: str) -> str:
        if not value.startswith(("https://", "http://", "mailto:", "/")):
            raise ValueError("a link must be http(s), mailto: or a path on this site")
        return value


class DonateAddress(_Strict):
    label: str = Field(min_length=1)
    value: str = Field(min_length=1)
    note: str = ""
    live: bool = False
    """The value is replaced by the address in the signed public file (`[signed_public]`)
    while one is accepted; `value` is what shows before the first fetch and when none
    verifies."""


class SignedPublic(_Strict):
    """A signed file that names the operator's current Epicbox address (a DSSE envelope).

    The address shown on the Donate page follows it, so a rotation needs no redeploy.
    Only keys in `keyring` are ever trusted, and nothing is fetched for trust.
    """

    url: str = Field(min_length=1)
    keyring: Path
    """JSON `{"keys": [{"keyid", "rank", "public_key", "label"}]}`, relative to this file."""
    payload_type: str = Field(min_length=1)
    entry_id: str = Field(min_length=1)
    """The `donations[].id` whose Epicbox address is read."""


class RatesSite(_Strict):
    source_id: str = Field(default="epic-status", min_length=1)
    """The `source` field of the legacy `price.json`."""
    user_agent: str | None = None
    """Sent to the price sources instead of the one in `rates.toml`."""
    key_name: str = "the operator's rates key"
    """How the Market page names the key to check the signed files against."""
    keyring: Path | None = None
    """Public keys `epic-status rates verify` checks the signed files against (same format as
    `[signed_public].keyring`), relative to this file."""


class Site(_Strict):
    name: str | None = None
    """Page title and header. Unset: `EPIC_STATUS_SITE_NAME`, then "Epic Cash Status"."""
    url: str | None = None
    onion_url: str | None = None
    source_url: str | None = None

    show_floonet: bool = True
    """Floonet on the pages: the network switch, `/?chain=floonet`, `/history?chain=floonet`
    and the API page's `chain=floonet` parameter. Off, those pages 302 to mainnet; probing,
    the database and the JSON API are unchanged, so turning it back on is this key alone."""

    credit: str = ""
    """The first part of the footer's last line, e.g. "Run by Example for Epic Cash"."""
    contact_email: str = ""
    links: list[FooterLink] = Field(default_factory=list)
    """Further links on that line, after the Donate link and the contact address."""

    donate_intro: str = ""
    donate: list[DonateAddress] = Field(default_factory=list)
    """Addresses on `/donate`. None: there is no Donate page and no footer link to it."""
    signed_public: SignedPublic | None = None
    rates: RatesSite = Field(default_factory=RatesSite)

    @model_validator(mode="after")
    def _live_needs_a_source(self) -> Site:
        if any(d.live for d in self.donate) and self.signed_public is None:
            raise ValueError("a donate address marked live needs a [signed_public] table")
        return self


def load_site(path: Path | None) -> Site:
    """Read the file. A bad one is a startup failure: a half-branded page is worse than none."""
    if path is None:
        return Site()
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    site = Site.model_validate(raw)
    update: dict[str, object] = {}
    if site.signed_public is not None:
        update["signed_public"] = site.signed_public.model_copy(
            update={"keyring": (path.parent / site.signed_public.keyring).resolve()}
        )
    if site.rates.keyring is not None:
        update["rates"] = site.rates.model_copy(
            update={"keyring": (path.parent / site.rates.keyring).resolve()}
        )
    return site.model_copy(update=update) if update else site
