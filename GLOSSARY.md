# National Team Broad-Base ETF Intraday Monitor

Intraday abnormal volume, directional order-book inference, and post-close review for A-share broad-base ETFs.

## Language

**Core Pool**:
The twelve broad-base ETFs tracked across six major indices as primary targets for abnormal volume and directional signal detection.
_Avoid_: Target list, main ETFs

**Control Group**:
The three broad-market ETFs (`588000`, `512050`, `159949`) excluded from core aggregation and alerts, used as the market-wide reference for computing **Control Spread**.
_Avoid_: Benchmark group, reference ETFs

**Closed 5m Bar**:
A completed 5-minute turnover bar aligned to one of the 48 official A-share continuous trading slots (`09:35` through `15:00`), confirmed only after its slot clock has elapsed.
_Avoid_: Historical candle, cached bar

**Baseline**:
The rolling 20-complete-day median of cumulative turnover and per-slot 5-minute turnover for an ETF or index, excluding the current trading date.
_Avoid_: Average volume, history stats

**5m Pulse**:
The ratio of turnover accumulated inside the current (or a completed) 5-minute slot to the time-proportioned **Baseline** single-bar median for that slot.
_Avoid_: Spike, burst ratio

**Control Spread**:
The ratio of a **Core Pool** ETF or index's cumulative turnover multiple to its matched **Control Group** multiple, distinguishing targeted volume from market-wide turnover expansion.
_Avoid_: Scissors gap, relative ratio

**Direction Score**:
A weighted `[-100, +100]` intraday buy/sell bias derived from IOPV premium/discount, active buy ratio, five-level order-book imbalance, and intraday price position.
_Avoid_: Sentiment score, flow score

**Intraday Alert**:
A persisted directional anomaly (`LIKELY_BUY`, `LIKELY_SELL`, or `HIGH_CHURN`) recorded for a **Core Pool** ETF or index with 5-minute per-scope cooldown deduplication.
_Avoid_: Warning log, popup event

**Daily Summary**:
A structured end-of-day review (or non-persisted intraday preview) covering core KPIs, four-session turnover rhythm, six-index breakdown, top movers, key **Intraday Alerts**, and **T+1 Share Verification**.
_Avoid_: EOD report, recap blob

**T+1 Share Verification**:
The next-day reconciliation of official SSE ETF share changes against the prior trading day's **Daily Summary** directional inference (`confirmed`, `diverged`, or `neutral`).
_Avoid_: Share check, flow audit
