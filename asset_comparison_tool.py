"""Asset comparison tool (GUI).

Define a Basket and a Benchmark portfolio of Yahoo Finance tickers or ISINs
with weights, choose a base currency and an optional start date. The tool
downloads max history (dividend-adjusted), converts everything to the base
currency (ECB reference rates, Yahoo FX only where the ECB has none) and plots the normalized total-return comparison of the two
portfolios (with each one's end value tagged at the right edge), their
30-day rolling realized volatility, their drawdown (with max drawdown)
and their yearly return difference. The chart is shown in a window and
also saved as asset_comparison.png.

ISINs that Yahoo Finance doesn't list (e.g. Swiss pension-plan funds) are
loaded from Morningstar. If such a fund is only priced monthly, all assets
are compared on month-end values.
"""

import difflib
import io
import queue
import re
import threading
import tkinter as tk
import traceback
import unicodedata
from tkinter import messagebox, scrolledtext, ttk

import matplotlib
matplotlib.use("TkAgg")

import matplotlib.ticker as mticker
import pandas as pd
import requests
import yfinance as yf
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure
from matplotlib.transforms import Affine2D

N_ROWS = 10


# --------------------------------------------------------------------------
# Data layer
# --------------------------------------------------------------------------

def to_date_index(s):
    idx = s.index
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    out = s.copy()
    out.index = idx.normalize()
    return out


_fx_cache = {}     # (src, target) -> (rate series, source description)
_ecb_cache = {}    # currency -> units per 1 EUR, or None if the ECB has no rate


def ecb_rate(ccy):
    """ECB reference rate: units of `ccy` per 1 EUR (daily fixing, 14:15 CET, since 1999)."""
    if ccy == "EUR":
        return None
    if ccy not in _ecb_cache:
        s = None
        try:
            r = requests.get(
                f"https://data-api.ecb.europa.eu/service/data/EXR/D.{ccy}.EUR.SP00.A",
                params={"format": "csvdata"}, timeout=30,
            )
            if r.status_code == 200 and r.text.strip():
                df = pd.read_csv(io.StringIO(r.text))
                s = pd.Series(pd.to_numeric(df["OBS_VALUE"], errors="coerce").values,
                              index=pd.to_datetime(df["TIME_PERIOD"])).dropna().sort_index()
                s = s[s > 0]
                # discontinued series (e.g. TWD, ARS since 2020) are still served
                if s.empty or s.index[-1] < pd.Timestamp.now() - pd.Timedelta(days=14):
                    s = None
        except (requests.RequestException, KeyError, ValueError):
            s = None
        _ecb_cache[ccy] = s
    return _ecb_cache[ccy]


def ecb_cross(src, target):
    """Units of `target` per 1 `src` from ECB reference rates, or None."""
    eur_src, eur_tgt = ecb_rate(src), ecb_rate(target)
    if (src != "EUR" and eur_src is None) or (target != "EUR" and eur_tgt is None):
        return None
    if src == "EUR":
        return eur_tgt
    if target == "EUR":
        return 1 / eur_src
    return (eur_tgt / eur_src).dropna()


def yahoo_fx(src, target):
    fx = yf.Ticker(f"{src}{target}=X").history(period="max", auto_adjust=True)["Close"]
    return to_date_index(fx[fx > 0]) if not fx.empty else None


def fx_to_target(src, target):
    """Units of `target` per 1 `src`, daily.

    Uses ECB reference rates (cross via EUR). Yahoo's FX history has bad
    ticks and records some big moves a day late (e.g. the SNB decisions of
    2011-09-06 and 2015-01-15), so it only fills in before the ECB data
    starts (1999) and for currencies the ECB doesn't publish.
    """
    if src == target or not src or src in ("NONE", "None"):
        return None
    key = (src, target)
    if key not in _fx_cache:
        ecb = ecb_cross(src, target)
        yahoo = None
        if ecb is None or ecb.index[0] > pd.Timestamp("1999-01-05"):
            try:
                yahoo = yahoo_fx(src, target)
            except Exception:
                yahoo = None
        if ecb is None and yahoo is None:
            raise ValueError(f"No FX data for {src}->{target} (ECB or Yahoo {src}{target}=X)")
        if ecb is None:
            _fx_cache[key] = (yahoo, f"Yahoo {src}{target}=X")
        elif yahoo is None or yahoo.index[0] >= ecb.index[0]:
            _fx_cache[key] = (ecb, "ECB")
        else:
            early = yahoo[yahoo.index < ecb.index[0]]
            _fx_cache[key] = (pd.concat([early, ecb]),
                              f"Yahoo until {early.index[-1].date()}, then ECB")
    return _fx_cache[key]


def convert(close, currency, target):
    """Convert a price series into `target`; returns (series, FX source)."""
    res = fx_to_target(currency, target)
    if res is None:
        return close, "no conversion"
    fx, source = res
    return (close * fx.reindex(close.index, method="ffill")).dropna(), source


ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


def resolve_isin(isin, log=print):
    """Resolve an ISIN to a Yahoo Finance ticker via Yahoo's search API."""
    try:
        quotes = yf.Search(isin, max_results=10).quotes
    except Exception:
        r = requests.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params={"q": isin}, headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        r.raise_for_status()
        quotes = r.json().get("quotes", [])
    symbols = [q["symbol"] for q in quotes if q.get("symbol")]
    if not symbols:
        raise ValueError(f"Yahoo Finance knows no listing for ISIN {isin}")
    if len(symbols) > 1:
        log(f"  {isin}: several listings found ({', '.join(symbols)}), using {symbols[0]}")
    return symbols[0]


def isin_from_onvista(long_name, short_name):
    """Look up the ISIN by fund/company name via onvista's public search.

    Only returns an ISIN when exactly one candidate remains after matching,
    so an ambiguous match (e.g. Acc vs Dist share class) yields None rather
    than a possibly wrong ISIN.
    """
    def norm(s):
        s = unicodedata.normalize("NFKD", s)
        return "".join(ch for ch in s.lower() if ch.isalnum())

    target = norm(long_name)
    hints = f"{long_name} {short_name}".lower()
    words = long_name.split()
    # onvista's search finds nothing for overly long queries, so fall back
    # to shorter prefixes of the name
    queries = []
    for q in (" ".join(words[:6]), " ".join(words[:2]), words[0]):
        if q and q not in queries:
            queries.append(q)

    for q in queries:
        r = requests.get(
            "https://api.onvista.de/api/v1/instruments/query",
            params={"limit": 20, "searchValue": q},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        r.raise_for_status()
        scores, names = {}, {}
        receipts = {"adr", "cdr", "gdr"}
        hint_tokens = set("".join(ch if ch.isalnum() else " " for ch in hints).split())
        for c in r.json().get("list", []):
            if c.get("entityType") not in ("STOCK", "FUND") or not c.get("isin"):
                continue
            cname = c.get("name", "")
            n = norm(cname)
            if not n:
                continue
            # skip depositary receipts (ADR/CDR/GDR) unless the asset is one
            ctokens = set("".join(ch if ch.isalnum() else " " for ch in cname.lower()).split())
            if ctokens & receipts and not (hint_tokens & receipts):
                continue
            # prefix match in either direction tolerates abbreviations like
            # "USD Acc." vs "USD Accumulation"; the fuzzy ratio additionally
            # tolerates typos and reordered words in onvista's names
            if n.startswith(target) or target.startswith(n):
                score = 1.0
            else:
                score = difflib.SequenceMatcher(None, target, n).ratio()
            if score >= 0.75 and score > scores.get(c["isin"], 0):
                scores[c["isin"]] = score
                names[c["isin"]] = c["name"]
        cands = list(scores)
        if len(cands) > 1:
            # try to pick the share class using hints from the Yahoo names
            if "acc" in hints:
                cands = [i for i in cands if "acc" in names[i].lower()] or cands
            elif "dis" in hints:
                cands = [i for i in cands if "dis" in names[i].lower()] or cands
        cands.sort(key=lambda i: scores[i], reverse=True)
        if len(cands) == 1:
            return cands[0]
        # accept an ambiguous result only if the best match is clearly ahead
        if len(cands) > 1 and scores[cands[0]] - scores[cands[1]] >= 0.05:
            return cands[0]
    return None


def get_meta(tk_, ticker, known_isin=None):
    long_name = short_name = None
    try:
        info = tk_.info
        long_name = info.get("longName")
        short_name = info.get("shortName")
    except Exception:
        pass
    name = long_name or short_name
    isin = known_isin
    if isin is None and name:
        # onvista first: yfinance's Ticker.isin scrapes businessinsider.com,
        # which often stalls for ~30s per ticker before timing out
        try:
            isin = isin_from_onvista(name, short_name or "")
        except Exception:
            pass
    if isin is None:
        try:
            isin = tk_.isin
            if isin in (None, "", "-"):
                isin = None
        except Exception:
            pass
    return {"name": name or ticker, "isin": isin}


def asset_label(t, meta):
    m = meta.get(t, {})
    parts = [t]
    if m.get("isin") and m["isin"] != t:
        parts.append(m["isin"])
    return f"{m.get('name', t)} ({', '.join(parts)})"


# public API behind Morningstar's fund widgets; the path segment is the
# widget's access token, not a personal key
MS_API = "https://lt.morningstar.com/api/rest.svc"
MS_TOKEN = "klr5zyak8x"


def morningstar_lookup(isin):
    """Find a security on Morningstar by ISIN; returns its screener row or None."""
    r = requests.get(
        f"{MS_API}/{MS_TOKEN}/security/screener",
        params={"page": 1, "pageSize": 10, "outputType": "json", "version": 1,
                "languageId": "en-GB", "term": isin,
                "securityDataPoints": "SecId|Name|isin|PriceCurrency|Universe"},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
    )
    r.raise_for_status()
    rows = [row for row in r.json().get("rows", []) if row.get("isin") == isin]
    return rows[0] if rows else None


def morningstar_series(kind, sec, **params):
    r = requests.get(
        f"{MS_API}/{kind}/{MS_TOKEN}",
        params={"id": f"{sec['SecId']}]2]0]{sec['Universe']}",
                "currencyId": sec["PriceCurrency"], "idtype": "Morningstar",
                "frequency": "daily", "startDate": "1900-01-01",
                "outputType": "COMPACTJSON", **params},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    return pd.Series([v for _, v in data], dtype=float,
                     index=pd.to_datetime([ts for ts, _ in data], unit="ms"))


def load_morningstar(isin, sec, target, log):
    nav = morningstar_series("timeseries_price", sec, priceType="")
    if nav.empty:
        raise ValueError(f"No price data for {isin} on Morningstar")
    cumret = morningstar_series("timeseries_cumulativereturn", sec)
    if cumret.empty:
        log(f"  WARNING: {isin}: no total-return data, using NAV (distributions not included)")
        close = nav
    else:
        # the cumulative total return is a calendar-daily, forward-filled
        # series; keep only the days the fund actually published a NAV
        close = (1 + cumret / 100).reindex(nav.index, method="ffill").dropna()
    currency = sec["PriceCurrency"]
    close, fx_src = convert(close, currency, target)
    meta = {"name": sec["Name"], "isin": isin}
    log(f"  {isin}: {meta['name']} (Morningstar)")
    log(f"  {isin}: {close.index[0].date()} to {close.index[-1].date()} "
        f"({len(close)} prices, {currency}->{target}, FX: {fx_src})")
    return close, meta


def load_asset(ticker, target, known_isin, log):
    tk_ = yf.Ticker(ticker)
    hist = tk_.history(period="max", auto_adjust=True)
    if hist.empty:
        raise ValueError(f"No price data for {ticker}")
    close = to_date_index(hist["Close"])
    currency = tk_.fast_info["currency"]
    close, fx_src = convert(close, currency, target)
    meta = get_meta(tk_, ticker, known_isin)
    log(f"  {ticker}: {meta['name']} (ISIN: {meta['isin'] or 'n/a'})")
    log(f"  {ticker}: {close.index[0].date()} to {close.index[-1].date()} "
        f"({len(close)} days, {currency}->{target}, FX: {fx_src})")
    return close, meta


def load_entry(entry, target, log):
    """Download a ticker or ISIN; returns (key, close, meta)."""
    if not ISIN_RE.match(entry):
        log(f"Downloading {entry} ...")
        return (entry, *load_asset(entry, target, None, log))
    try:
        t = resolve_isin(entry, log)
    except ValueError:
        sec = morningstar_lookup(entry)
        if sec is None:
            raise ValueError(f"Neither Yahoo Finance nor Morningstar know ISIN {entry}")
        log(f"Downloading {entry} from Morningstar (not on Yahoo Finance) ...")
        return (entry, *load_morningstar(entry, sec, target, log))
    log(f"  ISIN {entry} -> ticker {t}")
    log(f"Downloading {t} ...")
    return (t, *load_asset(t, target, entry, log))


def build_result(portfolios, target, start, log):
    """portfolios: {name: [(ticker_or_isin, weight_percent), ...]}

    Returns (df, weights, metas) where df holds one total-return series per
    portfolio, normalized to 100 at the start of the common date range.
    """
    prices, metas, weights, keys = {}, {}, {}, {}
    for pname, rows in portfolios.items():
        w = {}
        for entry, weight in rows:
            if entry not in keys:
                t, close, meta = load_entry(entry, target, log)
                keys[entry] = t
                prices[t], metas[t] = close, meta
            t = keys[entry]
            w[t] = w.get(t, 0.0) + weight
        weights[pname] = w

    # a fund priced only monthly shares almost no days with daily-priced
    # assets, so then compare all assets on month-end values
    monthly = [t for t, s in prices.items()
               if s.index.to_series().diff().median() > pd.Timedelta(days=3)]
    if monthly:
        log(f"  {', '.join(monthly)}: priced only monthly, comparing month-end values")
        prices = {t: s.resample("ME").last() for t, s in prices.items()}
    df = pd.DataFrame(prices).dropna()
    if df.empty:
        raise ValueError("No overlapping date range between all assets.")
    if start is not None:
        df = df.loc[df.index >= start]
        if len(df) < 2:
            raise ValueError(f"No overlapping data on or after {start.date()}.")

    # buy-and-hold portfolios: initial weights at the first day of the
    # comparison period, no rebalancing
    norm = df / df.iloc[0]
    series = {}
    for pname, w in weights.items():
        total = sum(w.values())
        series[pname] = sum(norm[t] * (wt / total) for t, wt in w.items()) * 100
    out = pd.DataFrame(series)
    log(f"Comparison period: {out.index[0].date()} to {out.index[-1].date()}")
    return out, weights, metas


# --------------------------------------------------------------------------
# Chart
# --------------------------------------------------------------------------

def portfolio_label(pname, w, metas, cagr):
    total = sum(w.values())
    lines = [f"{pname}  —  CAGR: {cagr:.2%}"]
    for t, wt in w.items():
        lines.append(f"      {wt / total:6.1%}  {asset_label(t, metas)}")
    return "\n".join(lines)


def tag_end_values(ax, df, colors, target, fontsize=9):
    """Mark each line's last point and show its value in a tag just right of
    the plot area, at the line's height and framed in the line's color.

    The tags are positioned at draw time, so they follow zooming and window
    resizing; tags that would overlap are pushed apart vertically. A tag is
    hidden while its line's end is zoomed out of view.
    """
    cols = list(df.columns)
    last = df.iloc[-1]
    pad = 0.3  # box padding, in fontsize units

    def tag_ys(renderer):
        ys = [ax.get_yaxis_transform().transform((0, last[c]))[1] for c in cols]
        height = renderer.points_to_pixels(fontsize * (1.2 + 2 * pad) + 3)
        order = sorted(range(len(ys)), key=ys.__getitem__)
        placed = list(ys)
        for lo, hi in zip(order, order[1:]):
            placed[hi] = max(placed[hi], placed[lo] + height)
        # center the spread-out tags on the line ends
        shift = sum(p - y for p, y in zip(placed, ys)) / len(ys)
        return [p - shift for p in placed]

    def tag_position(i):
        def transform(renderer):
            x = ax.bbox.x1 + renderer.points_to_pixels(fontsize * pad + 4)
            return Affine2D().translate(x, tag_ys(renderer)[i])
        return transform

    for i, c in enumerate(cols):
        ax.plot(df.index[-1:], df[c].iloc[-1:], "o", color=colors[c], markersize=4)
        ax.annotate(f"{target} {last[c]:,.2f}", xy=(df.index[-1], last[c]),
                    xytext=(0, 0), textcoords=tag_position(i),
                    ha="left", va="center", fontsize=fontsize,
                    bbox=dict(boxstyle=f"round,pad={pad}", fc="white",
                              ec=colors[c], lw=1.5))


def make_figure(df, weights, metas, target):
    cols = list(df.columns)
    years = (df.index[-1] - df.index[0]).days / 365.25
    cagrs = {c: (df[c].iloc[-1] / df[c].iloc[0]) ** (1 / years) - 1 for c in cols}

    # realized volatility, annualized: over 30 trading days, or over 12
    # months when a monthly-priced fund forced month-end data
    monthly = len(df) / years < 100
    window, periods, vol_span = (12, 12, "12-Month") if monthly else (30, 252, "30-Day")
    vol = df.pct_change().rolling(window).std() * (periods ** 0.5) * 100
    drawdown = (df / df.cummax() - 1) * 100

    yearly_diff = None
    if len(cols) == 2:
        yearly = df.resample("YE").last().pct_change().dropna()
        yearly.index = yearly.index.year
        if len(yearly) >= 2:
            yearly_diff = yearly[cols[0]] - yearly[cols[1]]

    two = yearly_diff is not None
    ratios = [2.4, 1, 1] + ([1] if two else [])
    fig = Figure(figsize=(12.5, 12.5) if two else (12.5, 10), dpi=100)
    gs = fig.add_gridspec(len(ratios), 1, height_ratios=ratios)
    ax1 = fig.add_subplot(gs[0])
    ax_vol = fig.add_subplot(gs[1], sharex=ax1)
    ax_dd = fig.add_subplot(gs[2], sharex=ax1)
    ax2 = fig.add_subplot(gs[3]) if two else None

    colors = {}
    for c in cols:
        line, = ax1.plot(df.index, df[c],
                         label=portfolio_label(c, weights[c], metas, cagrs[c]),
                         linewidth=1.5)
        colors[c] = line.get_color()
    ax1.set_title(f"{' vs '.join(cols)} — Total Return Comparison ({target}, normalized to 100"
                  f"{', month-end values' if monthly else ''})", fontsize=13)
    ax1.set_ylabel(f"Growth of {target} 100")
    ax1.legend(fontsize=9)
    ax1.grid(True, alpha=0.3)
    ax1.yaxis.set_major_formatter(mticker.FormatStrFormatter(f"{target} %.0f"))
    tag_end_values(ax1, df, colors, target)

    for c in cols:
        ax_vol.plot(vol.index, vol[c], label=c, color=colors[c], linewidth=1.0)
    ax_vol.set_title(f"{vol_span} Rolling Realized Volatility (annualized)", fontsize=13)
    ax_vol.set_ylabel("Volatility (%)")
    ax_vol.legend(fontsize=9)
    ax_vol.grid(True, alpha=0.3)

    for c in cols:
        ax_dd.plot(drawdown.index, drawdown[c],
                   label=f"{c} (max drawdown: {drawdown[c].min():.1f}%)",
                   color=colors[c], linewidth=1.0)
        ax_dd.fill_between(drawdown.index, drawdown[c], 0, color=colors[c], alpha=0.15)
    ax_dd.set_title("Drawdown", fontsize=13)
    ax_dd.set_ylabel("Drawdown (%)")
    ax_dd.legend(fontsize=9, loc="lower left")
    ax_dd.grid(True, alpha=0.3)

    if two:
        colors = ["green" if v >= 0 else "red" for v in yearly_diff.values]
        ax2.bar(yearly_diff.index, yearly_diff.values * 100, color=colors, alpha=0.7)
        ax2.axhline(0, color="black", linewidth=0.8)
        ax2.set_title(f"Yearly Return Difference ({cols[0]} − {cols[1]})", fontsize=13)
        ax2.set_ylabel("Difference (pp)")
        ax2.set_xlabel("Year")
        ax2.grid(True, alpha=0.3, axis="y")
        ax2.xaxis.set_major_locator(mticker.MaxNLocator(integer=True))
        ax2.margins(y=0.15)
        for x, v in zip(yearly_diff.index, yearly_diff.values * 100):
            ax2.text(x, v + (0.15 if v >= 0 else -0.35), f"{v:+.2f}",
                     ha="center", va="bottom" if v >= 0 else "top", fontsize=7)

    fig.tight_layout()
    return fig


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class PortfolioTable(ttk.LabelFrame):
    def __init__(self, master, title):
        super().__init__(master, text=title)
        ttk.Label(self, text="Ticker / ISIN").grid(row=0, column=0, padx=4, pady=(2, 4))
        ttk.Label(self, text="Weight %").grid(row=0, column=1, padx=4, pady=(2, 4))
        self.symbols, self.weights = [], []
        for i in range(N_ROWS):
            s = ttk.Entry(self, width=24)
            w = ttk.Entry(self, width=8, justify="right")
            s.grid(row=i + 1, column=0, padx=4, pady=1)
            w.grid(row=i + 1, column=1, padx=4, pady=1)
            self.symbols.append(s)
            self.weights.append(w)
        ttk.Button(self, text="Equally weight", command=self.equally_weight).grid(
            row=N_ROWS + 1, column=0, columnspan=2, pady=(6, 4))

    def equally_weight(self):
        filled = [i for i, s in enumerate(self.symbols) if s.get().strip()]
        if not filled:
            return
        w = round(100.0 / len(filled), 2)
        for i in range(N_ROWS):
            self.weights[i].delete(0, tk.END)
            if i in filled:
                self.weights[i].insert(0, f"{w:g}")

    def parse(self):
        """Return [(symbol, weight_percent), ...]; raises ValueError."""
        title = self.cget("text")
        rows = []
        for s, w in zip(self.symbols, self.weights):
            sym = s.get().strip().upper()
            if not sym:
                continue
            wtxt = w.get().strip().replace("%", "").replace(",", ".")
            try:
                weight = float(wtxt)
            except ValueError:
                raise ValueError(f"{title}: missing or invalid weight for {sym}.")
            if weight <= 0:
                raise ValueError(f"{title}: weight for {sym} must be positive.")
            rows.append((sym, weight))
        if not rows:
            raise ValueError(f"{title}: please enter at least one asset.")
        total = sum(w for _, w in rows)
        if not 99.0 <= total <= 101.0:
            raise ValueError(f"{title}: weights sum to {total:g}%, "
                             f"they must sum to 100% (99-101 allowed for rounding).")
        return rows


class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Asset Comparison Tool (Yahoo Finance, Morningstar)")

        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=10, pady=(10, 4))
        ttk.Label(top, text="Base currency:").grid(row=0, column=0, sticky="w")
        self.currency = ttk.Entry(top, width=8)
        self.currency.insert(0, "CHF")
        self.currency.grid(row=0, column=1, padx=(4, 24), sticky="w")
        ttk.Label(top, text="Start date (YYYY-MM-DD, 0 = longest possible):").grid(
            row=0, column=2, sticky="w")
        self.start = ttk.Entry(top, width=12)
        self.start.insert(0, "0")
        self.start.grid(row=0, column=3, padx=4, sticky="w")

        tables = ttk.Frame(self.root)
        tables.pack(padx=10, pady=4)
        self.basket = PortfolioTable(tables, "Basket")
        self.benchmark = PortfolioTable(tables, "Benchmark")
        self.basket.grid(row=0, column=0, padx=(0, 12), sticky="n")
        self.benchmark.grid(row=0, column=1, sticky="n")

        self.compare_btn = ttk.Button(self.root, text="Compare", command=self.compare)
        self.compare_btn.pack(pady=6)

        self.log_box = scrolledtext.ScrolledText(self.root, height=10, width=80,
                                                 state="disabled")
        self.log_box.pack(padx=10, pady=(0, 10), fill="both", expand=True)

        self.queue = queue.Queue()
        self.root.after(100, self._poll)

    def log(self, msg):
        self.queue.put(("log", msg))

    def _append_log(self, msg):
        self.log_box.config(state="normal")
        self.log_box.insert(tk.END, msg + "\n")
        self.log_box.see(tk.END)
        self.log_box.config(state="disabled")

    def _clear_log(self):
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", tk.END)
        self.log_box.config(state="disabled")

    def compare(self):
        try:
            target = self.currency.get().strip().upper()
            if len(target) != 3 or not target.isalpha():
                raise ValueError("Please enter a 3-letter base currency (e.g. CHF).")
            raw = self.start.get().strip()
            start = None
            if raw not in ("", "0"):
                try:
                    start = pd.Timestamp(raw).normalize()
                except Exception:
                    raise ValueError("Invalid start date, use YYYY-MM-DD "
                                     "(or 0 for the longest possible period).")
            portfolios = {"Basket": self.basket.parse(),
                          "Benchmark": self.benchmark.parse()}
        except ValueError as e:
            messagebox.showerror("Invalid input", str(e))
            return
        self.compare_btn.config(state="disabled")
        self._clear_log()
        threading.Thread(target=self._worker, args=(portfolios, target, start),
                         daemon=True).start()

    def _worker(self, portfolios, target, start):
        try:
            result = build_result(portfolios, target, start, self.log)
            self.queue.put(("done", (result, target)))
        except Exception as e:
            self.queue.put(("error", str(e) or traceback.format_exc()))

    def _poll(self):
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "error":
                    self._append_log(f"ERROR: {payload}")
                    self.compare_btn.config(state="normal")
                    messagebox.showerror("Error", payload)
                elif kind == "done":
                    (df, weights, metas), target = payload
                    fig = make_figure(df, weights, metas, target)
                    try:
                        fig.savefig("asset_comparison.png", dpi=150)
                        self._append_log("Saved chart to asset_comparison.png")
                    except Exception as e:
                        self._append_log(f"WARNING: could not save PNG: {e}")
                    self._show_result(fig)
                    self.compare_btn.config(state="normal")
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _show_result(self, fig):
        win = tk.Toplevel(self.root)
        win.title("Comparison result")
        canvas = FigureCanvasTkAgg(fig, master=win)
        # refit the margins to the window, so that the end-value tags and the
        # axis labels are not cut off when the window is smaller than the figure
        canvas.mpl_connect("resize_event", lambda event: fig.tight_layout())
        canvas.draw()
        NavigationToolbar2Tk(canvas, win)
        canvas.get_tk_widget().pack(fill="both", expand=True)


def main():
    App().root.mainloop()


if __name__ == "__main__":
    main()
