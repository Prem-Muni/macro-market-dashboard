import sys
from pathlib import Path
import pandas as pd
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from feed_recovery import recover_exact_day

def test_exact_session_recovery_and_anchor():
    old=pd.Series([100.,101.],index=pd.to_datetime(['2026-11-25','2026-11-27']))
    calls=[]
    class T:
        def history(self,**kw):
            calls.append(kw)
            day=kw['start']
            return pd.DataFrame({'Close':[102. if day=='2026-11-30' else 101.], 'Dividends':[0.], 'Stock Splits':[0.]},index=pd.to_datetime([day]))
    new,ok=recover_exact_day(old,'QQQE',pd.Timestamp('2026-11-30'),lambda _:T(),adjusted=True)
    assert ok and new.iloc[-1]==102 and new.iloc[:-1].tolist()==old.tolist()
    assert [x['start'] for x in calls]==['2026-11-30','2026-11-27']
    assert [x['end'] for x in calls]==['2026-12-01','2026-11-28']
    assert all(x['auto_adjust'] for x in calls)

def test_reject_wrong_date_corporate_action_or_mismatched_basis():
    old=pd.Series([100.],index=pd.to_datetime(['2026-11-27']))
    for kind in ('wrong_date','split','different_basis'):
        class T:
            def history(self,**kw):
                day=kw['start']
                return pd.DataFrame({'Close':[200. if day=='2026-11-27' and kind=='different_basis' else 101. if day=='2026-11-30' else 100.], 'Stock Splits':[2. if kind=='split' else 0.]},index=pd.to_datetime(['2026-12-01' if kind=='wrong_date' else day]))
        new,ok=recover_exact_day(old,'ABC',pd.Timestamp('2026-11-30'),lambda _:T(),adjusted=True)
        assert not ok and new.equals(old)
