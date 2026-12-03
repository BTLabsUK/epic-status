"""Currency metadata for `currencies.json`: codes, kinds, digits, symbols, flags, names.

`build` reads the SIX ISO 4217 list one (XML), CLDR JSON (supplemental currencyData and
the currency names of en, de, pl, ru, th, zh) and the curated files in `data/`, and
returns the trimmed extract committed as `data/currencies.json`. The collector reads only
that extract, so it needs no network for metadata. `epic-status rates build-meta`
downloads the inputs (or takes a directory holding them) and rewrites the extract.
"""

from __future__ import annotations

import json
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

DATA = Path(__file__).parent / "data"
EXTRACT = DATA / "currencies.json"
LANGS = ("en", "de", "pl", "ru", "th", "zh")
CLDR_VERSION = "49.0.0"
SIX_URL = "https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml"
CLDR_CORE = f"https://raw.githubusercontent.com/unicode-org/cldr-json/{CLDR_VERSION}/cldr-json/cldr-core/supplemental/currencyData.json"
CLDR_NAMES = f"https://raw.githubusercontent.com/unicode-org/cldr-json/{CLDR_VERSION}/cldr-json/cldr-numbers-full/main/{{lang}}/currencies.json"

#: ISO codes that are not a currency anyone holds: funds codes, test and settlement units.
NOT_SERVED = {
    "BOV", "CHE", "CHW", "CLF", "COU", "MXV", "USN", "UYI", "UYW",
    "XAD", "XBA", "XBB", "XBC", "XBD", "XPD", "XPT", "XSU", "XTS", "XUA", "XXX",
}
METALS = {"XAU", "XAG"}


def input_files(src: Path) -> dict[str, Path]:
    files = {"six": src / "list-one.xml", "cldr": src / "currencyData.json"}
    files.update({f"names_{lang}": src / f"cur-{lang}.json" for lang in LANGS})
    return files


def input_urls() -> dict[str, str]:
    urls = {"six": SIX_URL, "cldr": CLDR_CORE}
    urls.update({f"names_{lang}": CLDR_NAMES.format(lang=lang) for lang in LANGS})
    return urls


def _toml(name: str) -> dict[str, Any]:
    with (DATA / name).open("rb") as fh:
        return tomllib.load(fh)


def build(six_xml: bytes, cldr_core: dict[str, Any], names: dict[str, dict[str, Any]]) -> dict[str, Any]:
    root = ET.fromstring(six_xml)
    published = root.get("Pblshd", "")
    table = root.find("CcyTbl")
    if table is None:
        raise ValueError("list one: no CcyTbl")
    iso: dict[str, int | None] = {}
    for ntry in table.findall("CcyNtry"):
        code = ntry.findtext("Ccy")
        if code:
            minor = ntry.findtext("CcyMnrUnts") or ""
            iso[code] = int(minor) if minor.isdigit() else None
    cd = cldr_core["supplemental"]["currencyData"]
    fractions = cd["fractions"]
    default_digits = int(fractions["DEFAULT"]["_digits"])
    territories: dict[str, list[str]] = {}
    for terr, lst in cd["region"].items():
        if len(terr) != 2 or not terr.isalpha() or terr in ("EU", "EA", "ZZ"):
            continue
        for d in lst:
            for code, attrs in d.items():
                if "_to" in attrs or attrs.get("_tender") == "false":
                    continue
                territories.setdefault(code, []).append(terr.lower())
    loc = {lang: names[lang]["main"][lang]["numbers"]["currencies"] for lang in LANGS}
    flags_cfg = _toml("flags.toml")
    no_flag = set(flags_cfg.get("none", []))
    flags = flags_cfg.get("flags", {})
    popular = {code: i + 1 for i, code in enumerate(_toml("popular.toml")["rank"])}
    curated = _toml("crypto.toml")

    out: list[dict[str, Any]] = []
    unresolved = []
    for code in sorted(iso):
        if code in NOT_SERVED:
            continue
        en = loc["en"].get(code, {})
        entry: dict[str, Any] = {"code": code.lower()}
        if code in METALS:
            entry.update(kind="metal", digits=curated["metal"][code]["digits"], flag=None)
        else:
            frac = fractions.get(code, {})
            entry.update(kind="fiat", digits=int(frac.get("_digits", default_digits)))
            countries = sorted(set(territories.get(code, [])))
            if code in no_flag:
                entry["flag"] = None
            elif code in flags:
                entry["flag"] = flags[code]
            elif len(countries) == 1:
                entry["flag"] = countries[0]
            else:
                entry["flag"] = None
                unresolved.append(code)
            entry["countries"] = countries
        entry["symbol"] = en.get("symbol", code)
        entry["narrow"] = en.get("symbol-alt-narrow", entry["symbol"])
        entry["names"] = {lang: loc[lang].get(code, {}).get("displayName") or en.get("displayName") or code
                          for lang in LANGS}
        if code in popular:
            entry["popular"] = popular[code]
        if entry["flag"] is None:
            del entry["flag"]
        out.append(entry)
    if unresolved:
        raise ValueError(f"flags.toml: no flag for multi-territory {', '.join(unresolved)}")
    for code, c in curated["crypto"].items():
        entry = {"code": code.lower(), "kind": "crypto", "digits": c["digits"], "symbol": c["symbol"],
                 "narrow": c["symbol"], "flag": f"crypto-{code.lower()}", "names": {k: c["names"][k] for k in LANGS}}
        if code in popular:
            entry["popular"] = popular[code]
        out.append(entry)
    out.sort(key=lambda e: e["code"])
    return {"iso4217": published, "cldr": CLDR_VERSION, "currencies": out}


def build_from_dir(src: Path) -> dict[str, Any]:
    files = input_files(src)
    return build(
        files["six"].read_bytes(),
        json.loads(files["cldr"].read_text("utf-8")),
        {lang: json.loads(files[f"names_{lang}"].read_text("utf-8")) for lang in LANGS},
    )


def write_extract(data: dict[str, Any], path: Path = EXTRACT) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", "utf-8")


def load_extract(path: Path = EXTRACT) -> list[dict[str, Any]]:
    data: dict[str, Any] = json.loads(path.read_text("utf-8"))
    currencies: list[dict[str, Any]] = data["currencies"]
    return currencies
