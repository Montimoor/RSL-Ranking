"""Selbsttest fuer nur_volle_tage und nachladen: python scripts/test_tageskurse.py"""
from unittest.mock import patch

import pandas as pd

from build_rankings import nachladen, nur_volle_tage

TAGE = pd.to_datetime(['2026-12-17', '2026-12-18', '2026-12-21'])


def kurse(**spalten):
    d = pd.DataFrame(spalten, index=TAGE, dtype=float)
    d.columns = pd.MultiIndex.from_product([['Close'], d.columns])
    return d


# Xetra am Dienstagmorgen: der Montag ist angelegt, aber leer
d = nur_volle_tage(kurse(A=[1, 2, None], B=[1, 2, None], C=[1, 2, 3]))
assert d.index[-1] == TAGE[1]
# Fehlt nur eine Minderheit, bleibt der Tag stehen
d = nur_volle_tage(kurse(A=[1, 2, None], B=[1, 2, 3], C=[1, 2, 3]))
assert d.index[-1] == TAGE[2]

# A haengt hinterher, X fehlt ganz, W ist bei Yahoo nicht zu bekommen
d = kurse(A=[1, 2, None], B=[1, 2, 3], X=[None] * 3, W=[None] * 3)
with patch('yfinance.download', return_value=kurse(A=[1, 2, 9], X=[4, 5, 6], W=[None] * 3)) as laden:
    e = nachladen(d, ['A', 'B', 'X', 'W'], lambda x: x, period='9mo', interval='1d')
assert laden.call_args[0][0] == ['A', 'X', 'W']
assert e['Close'].iloc[-1][['A', 'B', 'X']].tolist() == [9, 3, 6]
assert e['Close']['W'].isna().all() and e.columns.is_unique

# Scheitert auch das Nachladen, bleiben die vorhandenen Kurse
with patch('yfinance.download', side_effect=RuntimeError('Test')):
    assert nachladen(d, ['A', 'B', 'X', 'W'], lambda x: x).equals(d)
print("ok")
