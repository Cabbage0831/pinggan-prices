# pinggan-prices

Nightly food prices for the Pinggan app, built from
[OpenDOSM PriceCatcher](https://open.dosm.gov.my/data-catalogue/pricecatcher) data
(CC BY 4.0, © Department of Statistics Malaysia).

The job downloads the last two or three months of PriceCatcher prices, drops bad rows and
outliers, and publishes 30-day price statistics for the items in `items.csv`.

## Output

| File | What it holds |
|---|---|
| `manifest.json` | Window dates (`window.to` is the newest price date), row count, and each file's size and SHA-256 |
| `national.json` | Median, min, max and count per item, all of Malaysia |
| `<state>.json` | Per item: state, district (≥ 3 prices) and shop (last 7 days) statistics, plus the shops' names for the favourite-shop picker |

Prices are in RM per PriceCatcher unit (see `items.csv` and DOSM's item lookup).

## Run it

```
pip install -r requirements.txt
python -m pricejob.build --out site
python -m unittest discover -s tests -t .
```

The job exits with an error, leaving the last good files untouched, when a
lookup or an earlier month's price file fails to download (the current month's
may not exist yet), DOSM's schema changes, the newest price is more than 7 days old, or the cleaned row count falls by more than 30%
since the last run. On GitHub a failed run also opens (or comments on) an issue
labelled `price-job`.

GitHub turns off scheduled workflows in a public repo after
[60 days without repository activity](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows).
So when the newest commit is more than 30 days old, the nightly run commits the
date to `.github/last-keep-alive`. This runs even when the price build fails.

## Items

`items.csv` lists the PriceCatcher item codes the app uses. It's generated from
the app's food-to-item map; change it there.
