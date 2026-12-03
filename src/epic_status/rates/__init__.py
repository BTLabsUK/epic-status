"""BT Labs rates: EPIC's price in every currency, collected here and served as signed files.

One run (`epic-status rates collect`, a oneshot on a 60 s timer) reads the exchanges and
the FX sources, works out EPIC/USD (`aggregate`), merges the FX rates (`fx`), stores what
it saw (`store`) and writes the files under `/api/v1/rates/` (`publish`). docs/rates.md
has the contract, the sources and the algorithm.
"""
