"""
Baut die statischen RSL-Ranglisten für die Website.

Lädt fünf Jahre Wochenkurse von Yahoo Finance, berechnet RSL = Kurs / SMA(26 Wochen)
und die Ränge für JEDE Woche und schreibt pro Index eine JSON-Datei nach docs/data/.

Zusaetzlich entstehen aus Tageskursen:
  docs/data/prices.json  der letzte Tagesschlusskurs je Aktie (Anzeige)
  docs/data/heute.json   die Rangliste "Stand heute": RSL = Tagesschluss / SMA aus
                         26 Wochen, wobei die laufende Woche mit dem Tagesschluss
                         eingeht. Am Freitag nach Handelsschluss ist das genau der
                         Wochen-RSL. Die Wochenhistorie bleibt davon unberuehrt.

Aufruf:
  python scripts/build_rankings.py                 # alle Indizes, volle Rechnung
  python scripts/build_rankings.py --index DAX     # nur einer
  python scripts/build_rankings.py --weeks 78      # mehr Historie behalten
  python scripts/build_rankings.py --prices-only   # nur Tageskurse und "Stand heute" auffrischen

Schlägt ein Index fehl (Yahoo blockt, Netzwerk weg), bleibt seine bisherige
JSON-Datei unverändert stehen. Die Seite zeigt dann die Daten der Vorwoche.
"""

import sys, json, time, argparse, unicodedata, re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
import rsl_core as core
from rsl_core import SMA_PERIOD, MIN_PERIODS, TOP_PCT, INDEX_DEFS, fetch_index_tickers

OUT = Path(__file__).resolve().parent.parent / 'docs' / 'data'
WEEKS_DEFAULT = 78          # rund 1,5 Jahre Historie in der JSON-Datei
HISTORY_PERIOD = "5y"       # so viel wird geladen - noetig fuer die 5-Jahres-Rendite
CAGR_WEEKS = 261            # 5 Jahre in Wochen
CAGR_MIN_WEEKS = 235        # darunter (rund 4,5 Jahre) bleibt die Spalte leer
RETRIES = 3

# Ein Indexsymbol je Liste. Es liefert den Markt-RSL und den Handelskalender:
# Daraus laesst sich zu jeder Wochenkerze der tatsaechlich letzte Handelstag
# bestimmen - Yahoo datiert Wochenkerzen auf den Montag, der Kurs darin ist aber
# der Wochenschluss. Fuer den KOSPI 200 hat Yahoo keine brauchbare Reihe
# (^KS200 liefert nur einen Wert), deshalb der KOSPI Composite.
CALENDAR_SYMBOL = {
    'S&P 500': '^GSPC', 'DAX': '^GDAXI', 'MDAX': '^MDAXI', 'TecDAX': '^TECDAX',
    'Nikkei 225': '^N225', 'KOSPI 200': '^KS11',
}

# Untergrenzen fuer den Wikipedia-Abruf. Liefert die Seite weniger, gilt der
# Abruf als misslungen und die fest hinterlegte Liste greift.
DAILY_PERIOD = "9mo"         # Tageskurse: reicht fuer 26 Wochen SMA plus Puffer

WIKI_MIN = {'S&P 500': 400, 'DAX': 35, 'MDAX': 45, 'TecDAX': 25, 'Nikkei 225': 200,
            'KOSPI 200': 180}


def _tage(index):
    """Datumsindex ohne Zeitzone und Uhrzeit, damit er sich mit 'heute' vergleichen laesst."""
    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    return idx.normalize()


def nur_fertige_wochen(d):
    """Angefangene Wochenkerzen verwerfen.

    Yahoo liefert waehrend der laufenden Woche schon eine Kerze mit dem bisherigen
    Kurs. Eine Woche gilt erst ab Samstag 00:00 UTC nach ihrem Montag als
    abgeschlossen - dann hat auch die US-Boerse den Freitag beendet.
    """
    heute = pd.Timestamp(datetime.now(timezone.utc).date())
    return d[_tage(d.index) + pd.Timedelta(days=5) <= heute]


def nur_fertige_tage(d):
    """Die Tageskerze von heute (UTC) verwerfen - sie kann noch im Handel sein."""
    heute = pd.Timestamp(datetime.now(timezone.utc).date())
    return d[_tage(d.index) < heute]


def nur_volle_tage(d):
    """Tage am Ende verwerfen, fuer die weniger als die Haelfte der Aktien einen Kurs hat.

    Yahoo legt den neuen Tag schon an, bevor die Kurse da sind (Xetra: bis zum Vormittag
    des Folgetags). Sonst traegt die Rangliste das neue Datum mit alten Kursen.
    """
    voll = d['Close'].notna().mean(axis=1) >= 0.5
    return d.loc[:voll[voll].index[-1]] if voll.any() else d.iloc[:0]


def nachladen(d, tickers, fertig, **kw):
    """Aktien ohne Kurs am letzten Tag noch einmal laden, nacheinander statt parallel.

    Einzelne Abrufe scheitern im parallelen Download, z. B. an "database is locked".
    """
    import yfinance as yf
    if d.empty:
        return d
    letzte = d['Close'].iloc[-1].reindex(tickers)
    fehlt = list(letzte[letzte.isna()].index)
    if not fehlt:
        return d
    try:
        neu = yf.download(fehlt, auto_adjust=True, progress=False, threads=False, timeout=90, **kw)
        neu = fertig(neu).reindex(d.index)
        da = [t for t in fehlt if pd.notna(neu['Close'][t].iloc[-1])]
    except Exception as e:
        print(f"  Nachladen fehlgeschlagen: {e}")
        return d
    print(f"  Nachgeladen: {len(da)} von {len(fehlt)}"
          + (f", weiter ohne Kurs: {', '.join(t for t in fehlt if t not in da)}" if len(da) < len(fehlt) else ""))
    neu = neu.loc[:, neu.columns.get_level_values(1).isin(da)]
    return pd.concat([d.loc[:, ~d.columns.get_level_values(1).isin(da)], neu], axis=1)


def slug(name):
    s = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')


def download(tickers):
    """Wochenkurse laden, mit Wiederholung bei Fehlern von Yahoo."""
    import yfinance as yf
    last = None
    for n in range(1, RETRIES + 1):
        try:
            d = yf.download(tickers, period=HISTORY_PERIOD, interval="1wk", auto_adjust=True,
                            progress=False, threads=True, timeout=90)
            if d is not None and not d.empty:
                return nachladen(nur_fertige_wochen(d), tickers, nur_fertige_wochen,
                                 period=HISTORY_PERIOD, interval="1wk")
            last = "Leere Antwort von Yahoo."
        except Exception as e:
            last = str(e)
        if n < RETRIES:
            print(f"    Versuch {n} fehlgeschlagen ({last}) — neuer Versuch in 20s")
            time.sleep(20)
    raise RuntimeError(last or "Download fehlgeschlagen.")


def download_daily(tickers):
    """Tageskurse der letzten Monate laden (aktueller Kurs und Rangliste "Stand heute")."""
    import yfinance as yf
    last = None
    for n in range(1, RETRIES + 1):
        try:
            d = yf.download(tickers, period=DAILY_PERIOD, interval="1d", auto_adjust=True,
                            progress=False, threads=True, timeout=90)
            if d is not None and not d.empty:
                return nachladen(nur_volle_tage(nur_fertige_tage(d)), tickers, nur_fertige_tage,
                                 period=DAILY_PERIOD, interval="1d")
            last = "Leere Antwort von Yahoo."
        except Exception as e:
            last = str(e)
        if n < RETRIES:
            print(f"    Versuch {n} fehlgeschlagen ({last}) - neuer Versuch in 20s")
            time.sleep(20)
    raise RuntimeError(last or "Download fehlgeschlagen.")


def close_frame(data, tickers, fill=True):
    """Close-Spalten aus der yfinance-Antwort holen (wie in rsl_core).

    fill=True fuellt Luecken vorwaerts - richtig fuer die Wochenreihe der
    RSL-Rechnung. fill=False laesst Luecken stehen, damit ein Tageskurs nicht
    faelschlich das Datum eines Tages bekommt, an dem er gar nicht gehandelt wurde.
    """
    if isinstance(data.columns, pd.MultiIndex):
        if 'Close' not in data.columns.get_level_values(0):
            raise RuntimeError("Keine Close-Daten in der Antwort.")
        c = data['Close'].dropna(axis=1, how='all')
        return c.ffill() if fill else c
    if 'Close' not in data.columns:
        raise RuntimeError("Keine Close-Daten.")
    c = data[['Close']]
    if fill:
        c = c.ffill()
    c.columns = tickers[:1]
    return c


def wiki_tickers(index_name):
    """Aktuelle Indexzusammensetzung von Wikipedia lesen.

    Gibt (tickers, sector_info) zurueck oder ([], {}) wenn nichts Brauchbares
    gefunden wurde. Die Seiten enthalten mehrere Tabellen (Jahresentwicklung,
    ehemalige Mitglieder); gesucht wird die mit Ticker- UND Namensspalte und den
    meisten Zeilen.
    """
    cfg = INDEX_DEFS.get(index_name) or {}
    url = cfg.get('wiki_url')
    if not url:
        return [], {}

    from io import StringIO
    tables = pd.read_html(StringIO(get_html(url)))

    # Spaltennamen sind je Seite verschieden - mehrere Schreibweisen zulassen
    tcands = [cfg.get('col_ticker'), 'Ticker', 'Ticker symbol', 'Symbol', 'Code']
    ncands = [cfg.get('col_name'), 'Company', 'Security', 'Company name', 'Name']
    scands = [cfg.get('col_sector'), 'GICS Sector', 'Prime Standard Sector', 'Sector', 'Industry']
    pick = lambda cols, cands: next((c for c in cands if c and c in cols), None)

    best = None
    for df in tables:
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [' '.join(str(x) for x in c if 'Unnamed' not in str(x)).strip()
                          for c in df.columns]
        # Fussnoten wie "Symbol[9]" abschneiden
        df.columns = [re.sub(r'\[\d+\]', '', str(c)).strip() for c in df.columns]
        tc, nc = pick(df.columns, tcands), pick(df.columns, ncands)
        if tc and nc and (best is None or len(df) > len(best[0])):
            best = (df, tc, nc, pick(df.columns, scands))
    if best is None:
        return [], {}

    df, tc, nc, sc = best
    suffix = cfg.get('suffix', '')
    repl = cfg.get('ticker_replace') or {}
    digits = cfg.get('code_digits')
    tickers, si = [], {}
    for _, row in df.iterrows():
        raw = str(row.get(tc, '')).strip()
        if not raw or raw.lower() in ('nan', '-', '—'):
            continue
        for a, b in repl.items():
            raw = raw.replace(a, b)
        if digits:
            # Koreanische Codes sind sechsstellig; pandas liest sie als Zahl und
            # verliert dabei die fuehrenden Nullen
            raw = raw.removesuffix('.0').zfill(digits)
        # Nikkei fuehrt reine Zahlencodes, deutsche Seiten haben die Endung schon dabei
        t = raw if '.' in raw else raw + suffix
        if t in si:
            continue
        tickers.append(t)
        si[t] = {'name': str(row.get(nc, t)).strip(),
                 'sector': str(row.get(sc, '')).strip() if sc else ''}
    return tickers, si


def get_html(url):
    """Seite als Text laden (mit normaler Zertifikatspruefung - die Nikkei-Seite
    weist Abrufe ohne Pruefung mit 403 ab)."""
    import urllib.request
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (RSL-Ranking)'})
    with urllib.request.urlopen(req, timeout=45) as r:
        return r.read().decode('utf-8', errors='replace')


def nikkei_tickers(index_name):
    """Nikkei-225-Mitglieder von der offiziellen Nikkei-Seite lesen.

    Die Seite hat je Branche eine Tabelle (Code, Firmenname) unter einer
    Ueberschrift; die Ueberschrift wird als Sektor uebernommen.
    """
    import html as htmllib
    cfg = INDEX_DEFS.get(index_name) or {}
    url = cfg.get('list_url')
    if not url:
        return [], {}
    page = get_html(url)
    suffix = cfg.get('suffix', '')
    tickers, si = [], {}
    for teil in re.split(r'<h3[^>]*>', page)[1:]:
        sector = htmllib.unescape(teil.split('</h3>', 1)[0]).strip()
        for code, name in re.findall(r'<td>\s*(\d{3}[0-9A-Z])\s*</td>\s*<td>\s*([^<]+?)\s*</td>', teil):
            t = code + suffix
            if t not in si:
                tickers.append(t)
                si[t] = {'name': htmllib.unescape(name), 'sector': sector}
    return tickers, si


def fetch_tickers(index_name):
    """Zuerst Wikipedia, bei Zweifel die fest hinterlegte Liste.

    Die festen Listen in rsl_core veralten (delistete Firmen, fehlende
    Nachruecker), deshalb hat Wikipedia Vorrang. Liefert Wikipedia aber
    unplausibel wenige Werte, ist die alte Liste immer noch besser als nichts.
    """
    mind = WIKI_MIN.get(index_name)
    if mind:
        quelle, holen = (('Nikkei', nikkei_tickers) if (INDEX_DEFS.get(index_name) or {}).get('list_url')
                         else ('Wikipedia', wiki_tickers))
        try:
            tickers, si = holen(index_name)
            if len(tickers) >= mind:
                print(f"  Quelle: {quelle} ({len(tickers)} Werte)")
                return tickers, si
            print(f"  {quelle} lieferte nur {len(tickers)} Werte (erwartet >= {mind})"
                  f" - nehme die fest hinterlegte Liste")
        except Exception as e:
            print(f"  {quelle} nicht erreichbar ({e}) - nehme die fest hinterlegte Liste")

    tickers, si = fetch_index_tickers(index_name)
    print(f"  Quelle: feste Liste ({len(tickers)} Werte)")
    return tickers, si


def week_end_dates(index_name, week_starts):
    """Zu jedem Wochenbeginn den tatsaechlich letzten Handelstag bestimmen.

    Yahoo datiert eine Wochenkerze auf den Montag, der Kurs darin ist aber der
    Schlusskurs der ganzen Woche. Ohne diese Korrektur stuende in der Anzeige ein
    Montagsdatum an einem Freitagskurs. Faellt der Abruf aus, wird auf
    "Montag + 4 Tage" geschaetzt.
    """
    import yfinance as yf
    sym = CALENDAR_SYMBOL.get(index_name)
    days = []
    if sym:
        try:
            d = yf.download(sym, period=HISTORY_PERIOD, interval="1d", auto_adjust=True,
                            progress=False, threads=False, timeout=60)
            if d is not None and not d.empty:
                days = sorted(pd.DatetimeIndex(d.index).normalize())
        except Exception as e:
            print(f"  Handelskalender ({sym}) nicht abrufbar: {e}")

    out = []
    for ws in week_starts:
        start = pd.Timestamp(ws).normalize()
        end = start + pd.Timedelta(days=6)
        inner = [d for d in days if start <= d <= end]
        out.append((max(inner) if inner else start + pd.Timedelta(days=4)).strftime('%Y-%m-%d'))
    return out


_KAL_CACHE = {}
_IDX_CACHE = {}


def index_weekly(index_name):
    """Wochenkurse des Index selbst - Grundlage fuer den Markt-RSL."""
    import yfinance as yf
    sym = CALENDAR_SYMBOL.get(index_name)
    if not sym:
        return None
    if sym in _IDX_CACHE:
        return _IDX_CACHE[sym]
    try:
        d = yf.download(sym, period=HISTORY_PERIOD, interval="1wk", auto_adjust=True,
                        progress=False, threads=False, timeout=60)
        s = None
        if d is not None and not d.empty:
            c = nur_fertige_wochen(d)['Close']
            s = (c.iloc[:, 0] if isinstance(c, pd.DataFrame) else c).dropna()
    except Exception as e:
        print(f"  Indexkurse ({sym}) nicht abrufbar: {e}")
        s = None
    _IDX_CACHE[sym] = s
    return s


def market_state(index_name, wochen_index, rsl_frame):
    """Lage des Gesamtmarkts je Woche: Markt-RSL und Marktbreite.

    Markt-RSL = Indexstand / 26-Wochen-Schnitt, also dieselbe Formel wie fuer
    eine Aktie, nur auf den Index angewandt. Unter 1 liegt der Markt unter
    seinem eigenen Trend.
    Marktbreite = Anteil der Aktien mit RSL ueber 1. Faellt oft frueher als der
    Index, weil ein Index von wenigen Schwergewichten getragen werden kann.

    Beides ist reine Anzeige - es greift nirgends in die Rangberechnung ein.
    """
    breite = [round(float((rsl_frame.loc[d] > 1).sum()) / max(int(rsl_frame.loc[d].notna().sum()), 1) * 100, 1)
              for d in wochen_index]

    s = index_weekly(index_name)
    mrsl = [None] * len(wochen_index)
    if s is not None and len(s) >= MIN_PERIODS:
        sma = s.rolling(window=SMA_PERIOD, min_periods=MIN_PERIODS).mean()
        v = (s / sma).dropna()
        for i, d in enumerate(wochen_index):
            # passende Indexwoche suchen (Yahoo datiert beide auf den Montag)
            treffer = v[v.index <= pd.Timestamp(d)]
            if len(treffer):
                mrsl[i] = round(float(treffer.iloc[-1]), 4)
    return {'rsl': mrsl, 'breadth': breite}


def annual_return(series):
    """Durchschnittliche Rendite pro Jahr ueber rund 5 Jahre, in Prozent.

    Rechnet auf den geladenen Wochenkursen. Diese sind dividenden- und
    splitbereinigt (auto_adjust), der Wert ist also eine Gesamtrendite, nicht
    die reine Kursveraenderung. Aktien mit zu kurzer Historie bleiben leer,
    damit keine unvergleichbaren Zeitraeume nebeneinander stehen.
    """
    s = series.dropna()
    if len(s) < CAGR_MIN_WEEKS:
        return None
    s = s.tail(CAGR_WEEKS)
    start, end = float(s.iloc[0]), float(s.iloc[-1])
    if start <= 0 or end <= 0:
        return None
    years = (len(s) - 1) / 52.0
    if years < 1:
        return None
    return round(((end / start) ** (1 / years) - 1) * 100, 2)


def build_index(index_name, weeks):
    """Baut zwei Datensaetze: die volle Historie und den Ausschnitt der letzten
    Wochen. Der Ausschnitt ist die Datei, die beim Oeffnen der Seite geladen
    wird; die volle Historie liegt daneben und wird erst auf Wunsch geholt."""
    print(f"\n[{index_name}]")
    tickers, sector_info = fetch_tickers(index_name)
    if not tickers:
        raise RuntimeError("Keine Ticker gefunden.")
    print(f"  {len(tickers)} Ticker, lade Kursdaten...")

    close = close_frame(download(tickers), tickers)
    if close.empty or len(close.columns) < 3:
        raise RuntimeError(f"Nur {0 if close.empty else len(close.columns)} Aktien mit Daten.")

    sma = close.rolling(window=SMA_PERIOD, min_periods=MIN_PERIODS).mean()
    rsl = close / sma

    # Wochen ohne ausreichende Abdeckung verwerfen (wie in rsl_core)
    vi = rsl.notna().sum(axis=1)
    keep = vi[vi >= len(close.columns) * 0.5].index
    rsl, close, sma = rsl.loc[keep], close.loc[keep], sma.loc[keep]
    if rsl.empty:
        raise RuntimeError("Keine gueltigen RSL-Werte berechnet.")

    cagr = {t: annual_return(close[t]) for t in close.columns}
    mit_cagr = sum(1 for v in cagr.values() if v is not None)

    dates = [d.strftime('%Y-%m-%d') for d in rsl.index]
    enddates = week_end_dates(index_name, rsl.index)
    markt = market_state(index_name, rsl.index, rsl)

    out = {t: {'n': core.ticker_name(t, sector_info),
               's': (sector_info.get(t) or {}).get('sector', ''),
               'g5': cagr.get(t),
               'r': [], 'c': [], 'v': []} for t in close.columns}
    totals = []
    for d in rsl.index:
        rv, cv = rsl.loc[d], close.loc[d]
        valid = rv.notna() & (rv > 0) & (rv < 10)
        ranked = rv[valid].sort_values(ascending=False)
        totals.append(len(ranked))
        ranks = {t: i for i, t in enumerate(ranked.index, 1)}
        for t in out:
            r = ranks.get(t)
            out[t]['r'].append(r)
            out[t]['c'].append(round(float(cv[t]), 4) if r else None)
            out[t]['v'].append(round(float(rv[t]), 4) if r else None)
    out = {t: v for t, v in out.items() if any(x is not None for x in v['r'])}

    kopf = {
        'index': index_name,
        'slug': slug(index_name),
        'description': INDEX_DEFS[index_name].get('description', ''),
        'generated': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'sma_period': SMA_PERIOD,
        'top_pct': TOP_PCT,
    }
    voll = dict(kopf, dates=dates, enddates=enddates, totals=totals, market=markt, tickers=out)
    kurz = beschneiden(voll, weeks)

    mrsl = markt['rsl'][-1]
    print(f"  {len(kurz['tickers'])} Aktien · {len(kurz['dates'])} Wochen"
          f" · letzter Stand {kurz['dates'][-1]} (Wochenschluss {kurz['enddates'][-1]})")
    print(f"  {mit_cagr} mit 5-Jahres-Rendite · volle Historie {len(dates)} Wochen"
          f" · Markt-RSL {mrsl if mrsl is not None else '?'}"
          f" · Marktbreite {markt['breadth'][-1]} %")
    return kurz, voll


def beschneiden(voll, weeks):
    """Die letzten <weeks> Wochen aus dem vollen Datensatz herausschneiden."""
    n = len(voll['dates'])
    if weeks >= n:
        return dict(voll)
    ab = n - weeks
    tick = {}
    for t, v in voll['tickers'].items():
        r = v['r'][ab:]
        if not any(x is not None for x in r):
            continue                      # Aktie hatte im Fenster keinen Rang
        tick[t] = dict(v, r=r, c=v['c'][ab:], v=v['v'][ab:])
    return dict(voll,
                dates=voll['dates'][ab:], enddates=voll['enddates'][ab:],
                totals=voll['totals'][ab:],
                market={'rsl': voll['market']['rsl'][ab:], 'breadth': voll['market']['breadth'][ab:]},
                tickers=tick)


def index_daily(index_name):
    """Tageskurse des Index selbst - fuer den Markt-RSL "Stand heute"."""
    import yfinance as yf
    sym = CALENDAR_SYMBOL.get(index_name)
    if not sym:
        return None
    try:
        d = yf.download(sym, period=DAILY_PERIOD, interval="1d", auto_adjust=True,
                        progress=False, threads=False, timeout=60)
        if d is None or d.empty:
            return None
        c = nur_fertige_tage(d)['Close']
        s = (c.iloc[:, 0] if isinstance(c, pd.DataFrame) else c).dropna()
        s.index = _tage(s.index)
        return s
    except Exception as e:
        print(f"  Indexkurse taeglich ({sym}) nicht abrufbar: {e}")
        return None


def rsl_heute(close):
    """RSL je Spalte zum letzten Tagesschluss.

    Die Tageskurse werden zu Wochen (bis Freitag) zusammengefasst; die laufende
    Woche bekommt dabei den letzten Tagesschluss als Kurs. Der Wert ist also der
    RSL, den die Woche haette, wenn sie heute endete.
    """
    wk = close.resample('W-FRI').last()
    sma = wk.rolling(window=SMA_PERIOD, min_periods=MIN_PERIODS).mean()
    return (wk / sma).iloc[-1], wk.iloc[-1]


def tages_rangliste(index_name, close):
    """Rangliste "Stand heute" aus Tageskursen (Spalten = Ticker)."""
    close = close.copy()
    close.index = _tage(close.index)
    rsl, kurs = rsl_heute(close)
    if rsl.notna().sum() < len(close.columns) * 0.5:
        raise RuntimeError("Zu wenige Aktien mit Tages-RSL.")
    valid = rsl.notna() & (rsl > 0) & (rsl < 10)
    ranked = rsl[valid].sort_values(ascending=False)
    tick = {t: [i, round(float(rsl[t]), 4), round(float(kurs[t]), 4)]
            for i, t in enumerate(ranked.index, 1)}
    breite = round(float((rsl > 1).sum()) / max(int(rsl.notna().sum()), 1) * 100, 1)
    mrsl = None
    s = index_daily(index_name)
    if s is not None and len(s):
        m, _ = rsl_heute(s[s.index <= close.index.max()].to_frame())   # gleicher Stand wie die Aktien
        if pd.notna(m.iloc[0]):
            mrsl = round(float(m.iloc[0]), 4)
    return {'date': close.index.max().strftime('%Y-%m-%d'), 'totals': len(ranked),
            'market': {'rsl': mrsl, 'breadth': breite}, 'tickers': tick}


def build_prices(names):
    """Schreibt docs/data/prices.json mit dem letzten Tagesschlusskurs je Aktie.

    Aus denselben Tageskursen entsteht docs/data/heute.json mit der Rangliste
    "Stand heute" je Index.

    Schlaegt ein Index fehl, bleiben seine bisherigen Werte aus den alten
    Dateien erhalten. Klappen alle Indizes, werden die Dateien neu aufgebaut,
    damit Ticker, die aus einer Liste gefallen sind, verschwinden.
    """
    path = OUT / 'prices.json'
    hpath = OUT / 'heute.json'
    prices, heute = {}, {}
    if path.exists():
        try:
            prices = json.loads(path.read_text(encoding='utf-8')).get('prices', {})
        except Exception:
            prices = {}
    if hpath.exists():
        try:
            heute = json.loads(hpath.read_text(encoding='utf-8')).get('indices', {})
        except Exception:
            heute = {}

    ok, failed = [], []
    frisch, heute_frisch = {}, {}
    for name in names:
        if name not in INDEX_DEFS:
            continue
        print(f"\n[Kurse {name}]")
        try:
            tickers, _ = fetch_tickers(name)   # gleiche Quelle wie die Ranglisten
            if not tickers:
                raise RuntimeError("Keine Ticker gefunden.")
            # fill=False: jeder Kurs behaelt das Datum, an dem er wirklich entstand
            close = close_frame(download_daily(tickers), tickers, fill=False)
            n, tage = 0, set()
            for t in close.columns:
                col = close[t].dropna()
                if col.empty:
                    continue
                frisch[t] = [round(float(col.iloc[-1]), 4), col.index[-1].strftime('%Y-%m-%d')]
                tage.add(frisch[t][1])
                n += 1
            if n == 0:
                raise RuntimeError("Keine Kurse in der Antwort.")
            print(f"  {n} Kurse, letzter Handelstag {max(tage)}"
                  + (f" (abweichend bei einzelnen Werten, frueheste: {min(tage)})" if len(tage) > 1 else ""))
            try:
                h = tages_rangliste(name, close)
                heute_frisch[slug(name)] = h
                print(f"  Stand heute {h['date']}: {h['totals']} Aktien im Rang"
                      f" · Markt-RSL {h['market']['rsl']} · Marktbreite {h['market']['breadth']} %")
            except Exception as e:
                print(f"  Stand heute nicht berechenbar: {e}")
            ok.append(name)
        except Exception as e:
            print(f"  FEHLER: {e}")
            failed.append(name)

    if not frisch:
        print("\nKeine Kurse erhalten - prices.json bleibt unveraendert.")
        return 1
    if failed or set(INDEX_DEFS) - set(names):
        prices.update(frisch)   # alte Werte der nicht abgerufenen Indizes behalten
        heute.update(heute_frisch)
    else:
        prices, heute = frisch, heute_frisch
    jetzt = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    hpath.write_text(json.dumps({'generated': jetzt, 'sma_period': SMA_PERIOD, 'indices': heute},
                                separators=(',', ':'), ensure_ascii=False), encoding='utf-8')

    path.write_text(json.dumps({
        'generated': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'prices': prices,
    }, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')
    print(f"\nKurse geschrieben: {len(prices)} Aktien ({path.stat().st_size / 1024:.0f} KB)"
          + (f", fehlgeschlagen: {', '.join(failed)}" if failed else "."))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--index', action='append', help="nur diese Indizes (mehrfach möglich)")
    ap.add_argument('--weeks', type=int, default=WEEKS_DEFAULT)
    ap.add_argument('--prices-only', action='store_true',
                    help="nur Tageskurse und Rangliste 'Stand heute' auffrischen, Wochenraenge unveraendert lassen")
    args = ap.parse_args()

    names = args.index or list(INDEX_DEFS.keys())
    OUT.mkdir(parents=True, exist_ok=True)

    if args.prices_only:
        return build_prices(names)

    entries, failed = [], []

    for name in names:
        if name not in INDEX_DEFS:
            print(f"Unbekannter Index: {name}"); failed.append(name); continue
        path = OUT / f"{slug(name)}.json"
        lang = OUT / f"{slug(name)}-lang.json"
        voll = None
        try:
            data, voll = build_index(name, args.weeks)
            path.write_text(json.dumps(data, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')
            lang.write_text(json.dumps(voll, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')
            print(f"  geschrieben: {path.name} ({path.stat().st_size / 1024:.0f} KB)"
                  f" + {lang.name} ({lang.stat().st_size / 1024:.0f} KB)")
        except Exception as e:
            print(f"  FEHLER: {e}")
            failed.append(name)
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding='utf-8'))   # alte Daten behalten
            print("  behalte die bisherige Datei")
        entries.append({'name': data['index'], 'slug': data['slug'], 'description': data['description'],
                        'date': data['dates'][-1], 'stocks': data['totals'][-1],
                        'weeks': len(data['dates']), 'generated': data['generated'],
                        'long_weeks': len(voll['dates']) if voll else None,
                        'market': {'rsl': data['market']['rsl'][-1],
                                   'breadth': data['market']['breadth'][-1]} if data.get('market') else None})

    if not entries:
        print("\nKeine Daten erzeugt — Manifest bleibt unverändert.")
        return 1

    (OUT / 'manifest.json').write_text(json.dumps({
        'generated': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'sma_period': SMA_PERIOD, 'top_pct': TOP_PCT, 'indices': entries,
    }, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')

    print(f"\nFertig. {len(entries)} Indizes im Manifest" + (f", fehlgeschlagen: {', '.join(failed)}" if failed else "."))

    # Aktuelle Tagesschlusskurse gleich mitnehmen (reine Anzeige)
    try:
        build_prices(names)
    except Exception as e:
        print(f"Kurse konnten nicht aktualisiert werden: {e}")

    return 0


if __name__ == '__main__':
    sys.exit(main())
