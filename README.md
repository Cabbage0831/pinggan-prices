# pinggan-prices

Nightly food prices for the Pinggan app, built from
[OpenDOSM PriceCatcher](https://open.dosm.gov.my/data-catalogue/pricecatcher) data
(CC BY 4.0, © Department of Statistics Malaysia).

The job downloads the last two months of PriceCatcher prices, drops bad rows and
outliers, and publishes 30-day price statistics for the items in `items.csv`.

## Output

| File | What it holds |
|---|---|
| `manifest.json` | Window dates, row count, and each file's size and SHA-256 |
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
download fails, DOSM's schema changes, or the cleaned row count falls by more
than 30% since the last run.

## Items

`items.csv` lists the PriceCatcher item codes the app uses. It's generated from
the app's food-to-item map; change it there.
