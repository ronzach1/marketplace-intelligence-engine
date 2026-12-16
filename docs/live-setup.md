# Configure live scans

The offline demo has no dependencies beyond Python 3.12. Live marketplace scans additionally use PowerShell 7.4 or later for the supplier transport. Check eligibility and request limits for your own vendor accounts before enabling live operations. The client reads offers, inventory and demand and requests pricing simulations. Google publication is an explicit, independent option.

## 1. Supply your own catalog inputs and credentials

1. Create a private operator directory outside your checkout. Copy `app/config.example.json` there as `scanner.json`. Paths in the config resolve relative to that file. Provide your own `panel_csv`, and supply `own_seller_names` to exclude your own offers from the competing retail price.
2. The first data row in `panel_csv` must be an authorized probe. It needs `product_id`, `product_name` and `keybin_product_id`, including the correct Steam delivery and edition title. The optional seed gzip contains a JSON object with an `entries` array. A complete scan can build the structural cache from an empty or missing seed. Archived evidence, promotion windows and cached bulk demand are optional. Use current official fee terms and your own legally acquired data.
3. Set `KEYBIN_API_TOKEN`, `G2A_CLIENT_ID` and `G2A_CLIENT_SECRET` in your own process environment. Linux managed jobs can use a systemd `marketplace.json` encrypted credential with those same fields. On Windows, an existing user-selected credential loader can be supplied with `--credential-loader`; the application captures its JSON stdout in memory.
4. Use the approved Keybin documentation available to your account to create a **local** request-contract JSON. Set the top-level `token_header` plus `product` and `catalog` objects, each with a relative `path` and a `query` string with no leading question mark. Supply `{id}` in the product template and `{page}` in the catalog template once each. Use the documented stock and listings projection for the page/lookup. The parser enforces the fixed Keybin HTTPS origin and read-only GET. Set `keybin_contract` to that local file in your scanner config. The repository intentionally omits the account-gated request templates and retrieved vendor records.

Official documentation and eligibility information [G2A seller API](https://www.g2a.com/integration-api/documentation/import/) · [Keybin API access](https://keybin.net/digital-codes-api/)

## 2. Validate and scan

```sh
python -B app/scanner.py check --config /path/to/scanner.json
python -B app/scanner.py validate-live --live --config /path/to/scanner.json --state-dir /path/to/probe-state
python -B app/scanner.py full-scan --all --live --config /path/to/scanner.json --state-dir /path/to/scan-state
```

Run a bounded validation before a complete scan. Use the same state and equivalent config when resuming an interrupted complete scan. The scanner checks the content fingerprints of input files before continuing a checkpoint. `quick-refresh`, `promotion-scan` and bounded `full-scan` reuse the same ledger. `reference_catalog.py --state-dir PATH refresh --config FILE --live` can update the independent G2A catalog when a usable cached ranking is absent. Add `--force-live` only when you intend to make a new request.

## 3. Opt in to Google Sheets

Install the optional libraries with `python -m pip install -r app/requirements-sheets.txt`. Use an explicit credential file via `GOOGLE_APPLICATION_CREDENTIALS`, a systemd `google.json` encrypted credential, or Windows desktop OAuth via `setup-sheets --live --google-client FILE`. A service account needs access to a workbook you control. Desktop OAuth stores its refresh grant in a user-bound DPAPI file and uses the Drive per-file scope.

Set your own destination in private `spreadsheet_id` config or `MARKETPLACE_SPREADSHEET_ID`. Run `verify-sheets --live` to check the existing tabs. To enable publication for a scan, add `--publish` alongside `--live`. The scanner writes the two managed tabs as one snapshot and verifies its marker on both. Use `retry-publication --live` for a saved pending snapshot. Retry publication never constructs a marketplace client. Review [Google API terms](https://developers.google.com/terms) and [Workspace developer policy](https://developers.google.com/workspace/workspace-api-user-data-developer-policy) for the application and its use of Google user data.
