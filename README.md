# asset_comparison

Desktop tool (tkinter GUI) to compare the total return of two weighted
portfolios of stocks, ETFs or funds, a **Basket** and a **Benchmark**, in a
common base currency.

In the window you enter:

1. **Basket** and **Benchmark** — up to 10 Yahoo Finance tickers or ISINs
   each, with weights in percent that add up to 100 (e.g. `VT` 100% vs
   `VTI` 100%). *Equally weight* spreads 100% evenly over the filled rows.
   An ISIN is looked up on Yahoo Finance and its first listing is used.
2. **Base currency** — e.g. `CHF`, `EUR`, `USD` (defaults to CHF)
3. **Start date** (optional) — `YYYY-MM-DD`, or `0` for the longest period
   that all assets have data for

On *Compare* it downloads the maximum available dividend-adjusted price
history, converts every asset into the base currency (see *FX rates* below) and
computes both portfolios as buy-and-hold: the weights apply on the first day
of the comparison period, with no rebalancing. Progress is shown in the log
below the tables. It then plots:

- **Total return comparison** — both portfolios normalized to 100 at the
  start, with each portfolio's CAGR and holdings in the legend and its end
  value tagged at the right edge
- **Rolling realized volatility** — 30-day, annualized
- **Drawdown** — the fall from the running peak, with each portfolio's max
  drawdown in the legend
- **Yearly return difference** (Basket − Benchmark) — green/red bars showing
  which portfolio won each calendar year after the start year, in percentage
  points (shown when there are at least two such years)

The chart opens in a window with zoom and pan, and is also saved as
`asset_comparison.png` in the working directory.

![Example output: VT vs VTI in CHF](asset_comparison.png)

## Installation

```
pip install -r requirements.txt
```

## Usage

```
python asset_comparison_tool.py
```

Prices are dividend-adjusted (`auto_adjust=True`), so the comparison reflects
total return, not just price return. Data quality is limited by what Yahoo
Finance provides.

## FX rates

Currencies are converted with the ECB reference rates (daily fixing at
14:15 CET, crossed via EUR, e.g. USD/CHF = EUR/CHF ÷ EUR/USD). Yahoo's FX
history has bad ticks and records some big moves a day late (the SNB
decisions of 2011-09-06 and 2015-01-15), which distorts drawdowns and
volatility. Yahoo FX is used only before the ECB data starts (1999) and for
currencies the ECB doesn't publish (or no longer publishes, e.g. TWD). The log
shows which source was used for each asset.

## Funds not on Yahoo Finance

ISINs that Yahoo Finance doesn't list (e.g. Swiss pension-plan funds such as
`CH0032831981`, Avadis Vermögensbildung SICAV – Strategie Aktien) are loaded
from Morningstar's public fund API instead, as a total-return series with
distributions reinvested.

Some of these funds publish a price only once a month. If any asset is priced
monthly, all assets are compared on month-end values and the volatility panel
uses a 12-month rolling window instead of 30 days.
