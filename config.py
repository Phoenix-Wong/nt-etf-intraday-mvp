from datetime import timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8))
CUM_THRESHOLD, PULSE_THRESHOLD, SPREAD_THRESHOLD, SCORE_THRESHOLD = 1.6, 2.5, 1.25, 20
INDICES = dict(CSI300='沪深300', SSE50='上证50', CSI500='中证500',
               CSI1000='中证1000', CHINEXT='创业板指', STAR50='科创50')
CONTROLS = {'STAR50': '588000', 'CHINEXT': '159949'}
POOL = {}
for code, name, group, ratio in [
    ('510300','华泰柏瑞沪深300ETF','CSI300',82.8),
    ('510310','易方达沪深300ETF','CSI300',85.3),
    ('510330','华夏沪深300ETF','CSI300',88.6),
    ('159919','嘉实沪深300ETF','CSI300',87.3),
    ('510050','华夏上证50ETF','SSE50',86.1),
    ('510500','南方中证500ETF','CSI500',75.6),
    ('512100','南方中证1000ETF','CSI1000',86.4),
    ('159845','华夏中证1000ETF','CSI1000',86.2),
    ('560010','广发中证1000ETF','CSI1000',91.9),
    ('159629','富国中证1000ETF','CSI1000',85.7),
    ('159915','易方达创业板ETF','CHINEXT',54.0),
    ('588080','易方达科创板50ETF','STAR50',42.0),
    ('588000','华夏科创50ETF','STAR50',None),
    ('512050','华夏中证A500ETF','MARKET',None),
    ('159949','华安创业板50ETF','CHINEXT',None),
]:
    POOL[code] = dict(code=code, name=name, index=group, baseline_nt_ratio=ratio,
                      exchange='SZSE' if code.startswith('1') else 'SSE',
                      is_control=ratio is None)
