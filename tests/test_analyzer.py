from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import re
import shutil
import subprocess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from datetime import datetime, timedelta
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import analyzer as a
import db
import server
import fetcher
import summary as sm
from config import POOL, TZ


class AlgorithmTests(unittest.TestCase):
    def setUp(self):
        self.base = {m:(m*10,50,20) for m in a.SLOTS}

    def test_interpolation(self):
        for hm,mm in [('09:00',1),('09:31',1),('09:36',6),('11:30',120),
                      ('12:30',120),('13:00',120),('13:01',121),('15:00',240),('16:00',240)]:
            with self.subTest(hm=hm):
                self.assertEqual(a.minute(hm),mm)
                self.assertEqual(a.interpolate(self.base,a.minute(hm)),mm*10)
        self.assertIsNone(a.interpolate({},1))

    def test_complete_days_only(self):
        days = {str(i):dict.fromkeys(a.SLOTS,i) for i in range(10,32)}
        days['30'].pop(5)
        days['31'][5] = 1000000
        base = a.baseline(days,'31')
        self.assertEqual(base[10],(39,19.5,20))
        self.assertEqual(a.baseline(days,'32')[10],(41,20.5,20))

    def test_pulse(self):
        self.assertEqual(a.pulse(30,{},self.base,1),3)
        self.assertEqual(a.pulse(100,{5:100},self.base,5),2)
        self.assertEqual(a.pulse(130,{5:100,10:30},self.base,6),3)
        self.assertIsNone(a.pulse(130,{},self.base,6))

    def test_controls(self):
        values = {'588000':2,'159949':4,'512050':1}
        self.assertEqual(a.spread('STAR50',4,values),2)
        self.assertEqual(a.spread('CHINEXT',4,values),1)
        self.assertEqual(a.spread('CSI300',3,values),1.5)
        self.assertIsNone(a.spread('STAR50',3,{'588000':0}))

    def test_signals(self):
        for m,p,gap,score,label in [(1.6,1,1.25,20,'LIKELY_BUY'),(1,2.5,1.3,-20,'LIKELY_SELL'),
            (3,4,1.24,90,'MARKET_WIDE'),(2,1,2,19,'HIGH_CHURN'),(1,1,2,80,'NORMAL'),
            (2,1,None,70,'UNKNOWN')]:
            self.assertEqual(a.classify(m,p,gap,score),label)

    def test_direction(self):
        q = dict(active_buy_pct=75,ob_imbalance_pct=-100,price=2,high=3,low=1,open=2,pct_chg=0)
        self.assertAlmostEqual(a.direction_score(q),10/0.6)
        self.assertEqual(a.direction_score(dict(q,iopv_prem_pct=.5)),50)
        self.assertEqual(a.direction_score({'iopv_prem_pct':-.4}),-100)
        self.assertIsNone(a.direction_score({}))

    def test_core_aggregation(self):
        quotes = {c:dict(cum_amt=50 if i['is_control'] else 100,iopv_prem_pct=.1) for c,i in POOL.items()}
        quotes['510300'].update(cum_amt=300,iopv_prem_pct=.2,active_buy_pct=60)
        quotes['510310']['active_buy_pct'] = 40
        rows,groups = a.analyze(quotes,dict.fromkeys(POOL,self.base),{},5)
        self.assertEqual((len(rows),len(groups)),(15,6))
        self.assertEqual(groups[0]['cum_multiple'],3)
        self.assertAlmostEqual(groups[0]['iopv_prem_pct'],.15)
        buy_score = (40*100 + 25*40)/65
        sell_score = (40*50 - 25*40)/65
        self.assertAlmostEqual(groups[0]['direction_score'],(3*buy_score + sell_score + 2*50)/6)
        self.assertEqual(groups[0]['anomaly_count'],4)
        self.assertEqual(groups[0]['active_buy_pct'],55)
        self.assertEqual(groups[0]['sample_days'],20)
        self.assertEqual(groups[-1]['cum_amt'],100)
        self.assertEqual(rows[-1]['signal_label'],'CONTROL')


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        path = patch.object(db,'PATH',Path(tmp.name)/'monitor.db')
        path.start()
        self.addCleanup(path.stop)
        db.init()

    def test_wal_roundtrip_and_cooldown(self):
        base = {'510300':{5:(100,100,20)}}
        day = '2026-01-05'
        db.save_base(base,day)
        self.assertEqual(db.load_base(day),base)
        row = dict(code='510300',price=4,cum_amt=200,iopv_prem_pct=.1,signal_label='LIKELY_BUY',
                   cum_multiple=2,excess_amt_yi=.000001,direction_score=50,summary='测试')
        for hm in ('09:35:00','09:39:59','09:40:00'):
            db.record(day,hm,[row],[dict(row,code='CSI300')])
        self.assertEqual(len(db.alerts()),4)
        self.assertTrue(all(r['pulse_5m_multiple'] is None for r in db.alerts()))
        db.record(day,'09:40:10',[dict(row,signal_label='LIKELY_SELL')],[])
        self.assertEqual(len(db.alerts()),5)
        with db.connect() as con:
            self.assertEqual(con.execute('PRAGMA journal_mode').fetchone()[0],'wal')
        self.assertEqual(len(db.premiums(day)),4)

    def test_alert_pulse_migration(self):
        with db.connect() as con:
            con.execute('DROP TABLE intraday_alerts')
            con.execute('''CREATE TABLE intraday_alerts(
                id INTEGER PRIMARY KEY,trade_date TEXT,trigger_time TEXT,scope_type TEXT,scope_key TEXT,
                signal_label TEXT,cum_multiple REAL,excess_amt_yi REAL,iopv_prem_pct REAL,
                direction_score REAL,summary TEXT)''')
            con.execute("INSERT INTO intraday_alerts(summary) VALUES('已有记录')")
        db.init()
        db.init()
        row = dict(code='510300',signal_label='LIKELY_BUY',cum_multiple=2,excess_amt_yi=1,
                   iopv_prem_pct=.1,direction_score=45,summary='新记录',pulse_5m_multiple=3.25)
        db.record(DAY,'10:20:15',[row],[dict(row,code='CSI300',pulse_5m_multiple=4.5)])
        by_scope = {r['scope_type']:r for r in db.alerts()}
        self.assertEqual(by_scope['index']['pulse_5m_multiple'],4.5)
        self.assertEqual(by_scope['etf']['pulse_5m_multiple'],3.25)
        old = by_scope[None]
        self.assertEqual((old['summary'],old['pulse_5m_multiple']),('已有记录',None))

    def test_curve_partial_and_future(self):
        base = {m:(m*10,50,20) for m in a.SLOTS}
        rows,_ = a.analyze({'510300':dict(cum_amt=125,iopv_prem_pct=.02)},{'510300':base},{},6)
        snap = dict(trade_date='2026-01-05',quote_time='09:36:00',etfs=rows)
        state = (snap,{'510300':base},{'510300':{5:100,10:20}},6)
        pts = server.curve('510300',state)['points']
        self.assertEqual(pts[2]['bar_amt'],25)
        self.assertEqual(pts[2]['base_cum_amt'],60)
        self.assertEqual(pts[2]['iopv_prem_pct'],.02)
        self.assertIsNone(pts[3]['cum_amt'])
        self.assertEqual(pts[-1]['time'],'15:00')


DAY = '2026-01-07'


def stamp(hm):
    return datetime.fromisoformat(DAY+'T'+hm).replace(tzinfo=TZ)


def quote(hm,amount=100):
    return dict(ts=stamp(hm),price=4,cum_amt=amount,iopv_prem_pct=.2)


def bar(hm,value):
    return f'{DAY} {hm},1,1,1,1,1,{value},0,0'


class FeedTests(unittest.TestCase):
    def test_unclosed_bar_cannot_create_next_pulse(self):
        lines = [bar('09:35',10)]
        bars = fetcher.parse_bars(lines,stamp('09:34:59')).get(DAY,{})
        self.assertEqual(bars,{})
        base = {10:(100,50,20)}
        self.assertIsNone(a.pulse(130,bars,base,6))
        closed = fetcher.parse_bars([bar('09:35',100)],stamp('09:35:02'))
        self.assertEqual(a.pulse(130,closed[DAY],base,6),3)

    def test_history_bad_rows_are_isolated(self):
        lines = [None,'bad',bar('09:30',4),bar('12:00',5),bar('15:01',6),bar('09:36',7),
                 bar('09:35',0),bar('09:40','NaN'),bar('09:45','inf'),bar('09:50',-1),
                 bar('10:00',8).replace(DAY,'2026-02-31'),bar('10:05',9)]
        self.assertEqual(fetcher.parse_bars(lines,stamp('15:30')), {DAY:{5:0,35:9}})
        for bad in (None,-1,float('inf'),float('nan')):
            days = {DAY:dict.fromkeys(a.SLOTS,1)}
            days[DAY][10] = bad
            self.assertEqual(a.baseline(days,'2026-01-08'),{})

    def test_merge_preserves_amount_clock_and_window(self):
        for early,late,merge in [('09:34:59','09:35:01',False),('09:35:00','09:35:01',False),
                                 ('09:36:00','09:36:16',False),('09:36:00','09:36:15',True)]:
            em = dict(quote(early),iopv=4)
            qq = dict(quote(late),active_buy_pct=51)
            with patch.object(fetcher,'east_quotes',return_value={'510300':em}), \
                 patch.object(fetcher,'tencent',return_value={'510300':qq}):
                rows,health = fetcher.realtime()
                self.assertEqual(bool(rows['510300'].get('iopv')),merge)
                self.assertEqual(health['eastmoney'],int(merge))
                self.assertEqual(rows['510300']['ts'],stamp(early if merge else late))
                em['cum_amt'] = None
                self.assertEqual(fetcher.realtime()[0]['510300']['ts'],stamp(late))

    def test_east_bad_rows_and_string_epoch(self):
        row = dict(f12='510300',f124=str(int(stamp('10:00').timestamp())),f2=4,f6=100,f441=4.01)
        with patch.object(fetcher,'east',return_value={'diff':[None,{},dict(row,f124='1e90'),
                 dict(row,f12='999999'),dict(row,f12=[]),row]}):
            result = fetcher.east_quotes()
        self.assertEqual(list(result),['510300'])
        self.assertEqual(result['510300']['ts'],stamp('10:00'))
        self.assertEqual(result['510300']['iopv'],4.01)

    def test_shares_require_adjacent_pair(self):
        def payload(day,v,w):
            return json.dumps({'result':[None,dict(STAT_DATE=day,SEC_CODE='510300',TOT_VOL=v),
                                        dict(STAT_DATE=day,SEC_CODE='510310',TOT_VOL=w)]})
        replies = [payload('2026-01-06','bad',15),payload('2026-01-05',10,12),
                   payload('2026-01-02',8,11)]
        with patch.object(fetcher,'request',side_effect=replies) as get:
            data = fetcher.shares(stamp('10:00').date())
        self.assertEqual(get.call_count,2)
        self.assertEqual(data,[dict(code='510310',trade_date='2026-01-06',previous_date='2026-01-05',
                                    shares=150000,delta_shares=30000)])
        with patch.object(fetcher,'request',side_effect=[replies[0],TimeoutError(),replies[2]]):
            self.assertEqual(fetcher.shares(stamp('10:00').date()),[])

    def test_shutdown_interrupts_retries(self):
        with patch.object(fetcher,'stop_event') as stop, patch.object(fetcher,'request',side_effect=OSError) as get:
            stop.wait.return_value = True
            with self.assertRaises(InterruptedError):
                fetcher.east('test')
            self.assertEqual(get.call_count,1)

    def test_ui_uses_config_and_escapes_text(self):
        page = (ROOT/'static/index.html').read_text()
        self.assertIn('r.cum_multiple>=s.thresholds.cum',page)
        for text in ('r.name','r.summary','r.scope_key','r.code','r.signal_label','p.time'):
            self.assertIn('esc('+text+')',page)
        for text in ('当日累计成交额（亿）','20 日同时点中位数（亿）','高于中位数（超额）',
                     '下方面板：IOPV 折溢价率','成交额（亿元）','红柱=溢价'):
            self.assertIn(text,page)

    def test_popup_contract(self):
        page = (ROOT/'static/index.html').read_text()
        for token in ('id="popups"','id="popupToggle"','id="popupTest"','模拟演练','查看分时',
                      'monitorAlerts(s)','seenAlertId','seenPulses','Number.isFinite(r.pulse_5m_multiple)',
                      'r.pulse_5m_multiple>=s.thresholds.pulse','scrollIntoView','Escape'):
            self.assertIn(token,page)
        card = page.split('card.innerHTML=`',1)[1].split('`',1)[0]
        for expr in ('r.name','r.code',"(r.trade_date||'').slice(5)",'r.trigger_time','r.summary','mult(r.pulse_5m_multiple)',
                     'mult(r.cum_multiple)',"fmt(r.excess_amt_yi,2,'',true)",
                     "fmt(r.iopv_prem_pct,3,'%',true)","fmt(r.direction_score,1,'',true)"):
            self.assertIn('esc('+expr+')',card)
        self.assertIn('esc(labels[r.signal_label])',page)
        for expr in re.findall(r'\$\{([^}]+)\}',card):
            if expr.startswith(('demo?', 'pulse?')):
                self.assertRegex(expr,"^[a-z]+\\?'[^']*':'[^']*'$")
            elif expr!='badge(r)':
                self.assertRegex(expr,r'^esc\(.*\)$')


@unittest.skipUnless(shutil.which('node'),'连续快照测试需要本机 Node.js')
class PopupTests(unittest.TestCase):
    def run_snapshots(self,scenario):
        page = (ROOT/'static/index.html').read_text()
        script = page.split('<script>',1)[1].split('setInterval(',1)[0]
        # 运行页面自身的渲染、弹窗和轮询代码，仅替换浏览器环境和分时请求。
        dom = """
        const assert=require('node:assert/strict')
        const elements={}
        const timers=new Map();let timerId=0
        const setTimeout=(fn,ms)=>{const id=++timerId;timers.set(id,{fn,ms});return id}
        const clearTimeout=id=>{timers.delete(id)}
        function fireTimers(){for(const [id,t] of [...timers]){timers.delete(id);t.fn()}}
        const document={
          getElementById(id){return elements[id]??={options:[],setAttribute(){}}},
          createElement(){
            const node={innerHTML:'',_q:{},remove(){const i=cardNodes.indexOf(node);if(i>=0){cards.splice(i,1);cardNodes.splice(i,1)}},
              querySelector(sel){return node._q[sel]??={}}}
            return node
          },
          querySelector(){return {getContext(){}}},querySelectorAll(){return []},addEventListener(){}
        }
        class ResizeObserver{observe(){}}
        const cards=[],cardNodes=[]
        elements.popupList={
          prepend(card){cards.unshift(card.innerHTML);cardNodes.unshift(card)},replaceChildren(){cards.length=0;cardNodes.length=0},
          get childElementCount(){return cards.length},get lastElementChild(){return cardNodes[cardNodes.length-1]}
        }
        """
        fixtures = """
        loadCurve=async()=>{}
        const day='2026-01-07',time='09:35:01'
        const row={code:'510300',name:'ETF',eligible:true,quote_time:time,signal_label:'MARKET_WIDE',
                   pulse_5m_multiple:3.75,summary:'当前脉冲'}
        const alert=(id,extra={})=>({id,trade_date:day,trigger_time:time,scope_type:'etf',scope_key:row.code,
                    signal_label:'LIKELY_BUY',summary:'方向预警',pulse_5m_multiple:1.25,...extra})
        const snapshot=(extra={})=>({trade_date:day,updated_at:day+' '+time,interval:15,
                    thresholds:{pulse:2.5},indices:[],etfs:[row],alerts:[],data_sources_health:{},...extra})
        const feed=extra=>monitorAlerts(snapshot(extra))
        """
        code = dom+script+fixtures+'\n(async()=>{\n'+scenario+'\n})().catch(e=>{console.error(e);process.exitCode=1})'
        result = subprocess.run(['node'],input=code,text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_baseline_and_exact_merge(self):
        self.run_snapshots("""
        feed({stale:true,alerts:[alert(4)]})
        feed({updated_at:null})
        assert.equal(seenAlertId,null)
        feed({alerts:[alert(5)],etfs:[{...row,quote_time:'09:35:00'}]})
        feed({alerts:[alert(5)],etfs:[{...row,quote_time:'09:35:00'}]})
        assert.equal(cards.length,0)
        feed({alerts:[alert(6),alert(5)]})
        feed({alerts:[alert(6)]})
        assert.equal(cards.length,1)
        for(const text of ['01-07 09:35:01','5m 脉冲异常','3.75×','疑似增持','方向预警'])
          assert.ok(cards[0].includes(text),text)
        """)

    def test_separate_times_and_new_day(self):
        self.run_snapshots("""
        feed({etfs:[]})
        feed({alerts:[alert(1,{trigger_time:'09:35:00'})]})
        assert.equal(cards.length,2)
        assert.match(cards[0],/09:35:01.*3.75×.*当前脉冲/s)
        assert.doesNotMatch(cards[0],/疑似增持|方向预警/)
        assert.match(cards[1],/09:35:00.*1.25×.*方向预警/s)
        assert.doesNotMatch(cards[1],/5m 脉冲异常|3.75×/)
        feed({trade_date:'2026-01-08',alerts:[alert(2)]})
        assert.equal(cards.length,1)
        assert.match(cards[0],/01-08 09:35:01/)
        assert.doesNotMatch(cards[0],/方向预警/)
        """)

    def test_invalid_rows_and_legacy_dates(self):
        self.run_snapshots("""
        const quiet={...row,pulse_5m_multiple:1}
        render(snapshot({alerts:[alert(1,{trade_date:null}),alert(2,{trade_date:''})]}))
        assert.ok($('alerts').innerHTML.includes('方向预警'))
        feed({etfs:[]})
        let id=0
        for(const etfs of [[],[{...row,stale:true}],[{...row,is_control:true}],[{...row,eligible:false}]]){
          feed({etfs,alerts:[alert(++id)]})
          assert.equal(seenAlertId,id)
          feed({etfs:[quiet],alerts:[alert(id)]})
        }
        feed({etfs:[quiet],alerts:[alert(++id,{trade_date:null}),alert(++id,{scope_type:'index'})]})
        assert.equal(seenAlertId,id)
        assert.equal(cards.length,0)
        feed({etfs:[quiet],alerts:[alert(++id)]})
        assert.equal(cards.length,1)
        """)

    def test_reenable_and_out_of_order_poll(self):
        self.run_snapshots("""
        feed({etfs:[],alerts:[alert(1)]})
        const toggle=$('popupToggle').onclick
        toggle()
        const waiting=[]
        api=()=>new Promise(resolve=>waiting.push(resolve))
        const old=poll()
        const fresh=toggle()
        assert.equal(waiting.length,2)
        waiting[0](snapshot({alerts:[alert(2)]}))
        await old
        assert.equal(seenAlertId,1)
        waiting[1](snapshot({alerts:[alert(3)]}))
        await fresh
        assert.equal(seenAlertId,3)
        feed({alerts:[alert(3)]})
        assert.equal(cards.length,0)
        feed({alerts:[alert(4)]})
        assert.equal(cards.length,1)
        toggle()
        const retry=toggle()
        waiting[2](snapshot({stale:true}))
        await retry
        feed({alerts:[alert(5)]})
        assert.equal(cards.length,0)
        feed({alerts:[alert(6)]})
        assert.equal(cards.length,1)
        """)

    def test_id_rollback_rebuilds_baseline(self):
        self.run_snapshots("""
        feed({alerts:[alert(80)],etfs:[]})
        feed({alerts:[],etfs:[]})
        assert.equal(seenAlertId,80)
        feed({alerts:[alert(2),alert(1)]})
        assert.equal(seenAlertId,2)
        feed({alerts:[alert(2)]})
        assert.equal(cards.length,0)
        feed({alerts:[alert(3)]})
        assert.equal(cards.length,1)
        assert.doesNotMatch(cards[0],/5m 脉冲异常/)
        """)

    def test_summary_notice_and_render_safety(self):
        self.run_snapshots("""
        const meta=(extra={})=>({trade_date:day,generated_at:day+' 15:01:00',is_final:true,
          completeness:'complete',headline:'今日复盘完成',t1_verified_at:null,...extra})
        // 首屏尚无当日终版
        monitorSummary(snapshot({latest_summary:null}))
        assert.equal(cards.length,0)
        // 首次生成当日终版 -> 弹一次轻提醒并点亮红点
        monitorSummary(snapshot({latest_summary:meta({headline:'初版<img src=x>'})}))
        assert.equal(cards.length,1)
        assert.ok(cards[0].includes('今日收盘总结已生成'))
        assert.ok(cards[0].includes('&lt;img src=x&gt;'))
        assert.ok(!cards[0].includes('<img'))
        assert.equal($('summaryDot').hidden,false)
        // 同日 15:05 补齐 48 柱升级 -> 绝不重复弹窗
        monitorSummary(snapshot({latest_summary:meta({generated_at:day+' 15:05:00',headline:'升级48柱'})}))
        assert.equal(cards.length,1)
        renderSummary({
          trade_date:day,generated_at:day+' 15:05:00',quote_time:'15:00:00',is_final:true,
          completeness:{status:'complete',label:'完整<b>标签</b>',bars_full_count:12,core_total:12,snapshot_count:20,baseline_days:20},
          headline:'<script>alert(1)</script>放量',
          overview:{core_amt_yi:100,core_base_amt_yi:60,core_multiple:1.67,core_excess_amt_yi:40,control_median_multiple:1.1,overall_spread:1.52,overall_direction_score:35,alert_count:2,buy_alert_count:2,sell_alert_count:0,churn_alert_count:0},
          sessions:[{key:'open_1h',label:'早盘',range:'09:30-10:30',status:'complete',amt_yi:20,base_amt_yi:10,excess_amt_yi:10,multiple:2}],
          indices:[{code:'CSI300',name:'沪深300',cum_amt_yi:40,cum_multiple:1.8,excess_amt_yi:18,control_spread:1.5,max_pulse_5m:3.2,max_pulse_time:'14:35',direction_score:40,iopv_prem_pct:0.05,signal_label:'LIKELY_BUY'}],
          rankings:{top_excess:[],top_pulse:[]},controls:[],highlights:[],
          t1_verification:{status:'pending',verdict:'pending',verdict_label:'待复核',verdict_text:'待更新',items:[]}
        })
        assert.ok($('summaryBody').innerHTML.includes('&lt;script&gt;alert(1)&lt;/script&gt;'))
        assert.ok(!$('summaryBody').innerHTML.includes('<script>'))
        assert.equal($('summaryDot').hidden,true)
        // 查看完终版后再次收到同版本快照，红点不再亮起
        monitorSummary(snapshot({latest_summary:meta({generated_at:day+' 15:05:00'})}))
        assert.equal($('summaryDot').hidden,true)
        // 盘中看历史日期后点「刷新复盘」返回盘中预览，下拉框应自动切回 __live__
        $('summaryDate').value='2026-01-06'
        api=async(path)=>path==='summaries'?{items:[{trade_date:'2026-01-06',is_final:true}]}:{
          trade_date:day,generated_at:day+' 10:15:00',quote_time:'10:15:00',is_final:false,
          completeness:{status:'intraday_preview',label:'盘中预览'},headline:'预览',
          overview:{},sessions:[],indices:[],rankings:{top_excess:[],top_pulse:[]},controls:[],highlights:[],
          t1_verification:{status:'pending',verdict:'pending',verdict_label:'待复核',verdict_text:'',items:[]}
        }
        await $('summaryGen').onclick()
        assert.equal($('summaryDate').value,'__live__')
        """)

    def test_popup_auto_close_after_one_minute(self):
        self.run_snapshots("""
        feed({etfs:[],alerts:[]})
        feed({etfs:[row],alerts:[]})
        assert.equal(cards.length,1)
        assert.match(cards[0],/5m 脉冲异常/)
        assert.equal(timers.size,1)
        assert.equal([...timers.values()][0].ms,60000)
        fireTimers()
        assert.equal(cards.length,0)
        assert.equal(timers.size,0)
        feed({etfs:[{...row,quote_time:'09:40:01'}],alerts:[]})
        assert.equal(cards.length,1)
        assert.equal(timers.size,1)
        cardNodes[0].querySelector('.close').onclick()
        assert.equal(cards.length,0)
        assert.equal(timers.size,0)
        const sample={name:'示例ETF',code:'510300',targetValue:'510300',trade_date:day,trigger_time:time,
          signal_label:'LIKELY_BUY',pulse_5m_multiple:3.28,cum_multiple:1.85,excess_amt_yi:2.36,
          iopv_prem_pct:.052,direction_score:32.6,summary:'演练'}
        for(let i=0;i<5;i++)showPopup(sample,true,true)
        assert.equal(cards.length,4)
        // 多个脉冲弹窗共用同一个 60 秒计时器，到点整批关闭
        assert.equal(timers.size,1)
        assert.equal([...timers.values()][0].ms,60000)
        fireTimers()
        assert.equal(cards.length,0)
        assert.equal(timers.size,0)
        // 新弹窗出现会重新计时，所有脉冲弹窗一起关闭
        showPopup(sample,true,true)
        showPopup(sample,true,true)
        assert.equal(cards.length,2)
        assert.equal(timers.size,1)
        fireTimers()
        assert.equal(cards.length,0)
        clearPopups()
        assert.equal(cards.length,0)
        assert.equal(timers.size,0)
        const meta={trade_date:day,generated_at:day+' 15:01:00',is_final:true,
          completeness:'complete',headline:'今日复盘完成',t1_verified_at:null}
        monitorSummary(snapshot({latest_summary:null}))
        monitorSummary(snapshot({latest_summary:meta}))
        assert.equal(cards.length,1)
        assert.ok(cards[0].includes('今日收盘总结已生成'))
        assert.equal(timers.size,0)
        clearPopups()
        """)


class DockerTests(unittest.TestCase):
    def test_healthcheck_port(self):
        line = next(line for line in (ROOT/'Dockerfile').read_text().splitlines()
                    if line.startswith('HEALTHCHECK '))
        command = json.loads(line.split(' CMD ',1)[1])
        self.assertEqual(command[:2],['python3','-c'])
        self.assertRegex(command[2],r"""os\.environ\.get\(['"]MONITOR_PORT['"],\s*['"]8765['"]\)""")
        self.assertIn('http://127.0.0.1:{port}/healthz',command[2])

    def test_runtime_files_excluded(self):
        patterns = set((ROOT/'.dockerignore').read_text().splitlines())
        self.assertTrue({'data/','**/monitor.db*','**/history.json','**/history.tmp'} <= patterns)


class ServerTests(unittest.TestCase):
    @patch('sys.stderr')
    def test_blank_host(self,stderr):
        for blank in ('','  \t'):
            with self.subTest(host=blank), patch.dict(os.environ,{'MONITOR_HOST':blank},clear=True):
                self.assertEqual(server.parse_args([]).host,'127.0.0.1')
                self.assertEqual(server.parse_args(['--host','0.0.0.0']).host,'0.0.0.0')
                with self.assertRaises(SystemExit):
                    server.parse_args(['--host',blank])
                self.assertIn('host 不能为空',stderr.write.call_args.args[0])

    def test_numeric_limits(self):
        with patch.dict(os.environ,{'MONITOR_PORT':'65535','MONITOR_INTERVAL':'86400'},clear=True):
            args = server.parse_args([])
            self.assertEqual((args.port,args.interval),(65535,86400))
            args = server.parse_args(['--port','1','--interval','1'])
            self.assertEqual((args.port,args.interval),(1,1))

    def test_healthz_without_monitor(self):
        with server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler) as http:
            http.timeout = 3
            worker = threading.Thread(target=http.handle_request)
            worker.start()
            try:
                with urlopen(f'http://127.0.0.1:{http.server_port}/healthz',timeout=3) as res:
                    self.assertEqual(res.status,200)
                    self.assertEqual(res.headers.get_content_type(),'application/json')
                    self.assertEqual(json.load(res),{'status':'ok'})
            finally:
                worker.join()

    def test_env_defaults_and_cli_priority(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(vars(server.parse_args([])),dict(host='127.0.0.1',port=8765,
                                                              interval=15,no_browser=False))
            os.environ.update(MONITOR_HOST='0.0.0.0',MONITOR_PORT='18765',MONITOR_INTERVAL='30')
            for value in ('1','TRUE','YeS'):
                os.environ['MONITOR_NO_BROWSER'] = value
                self.assertEqual(vars(server.parse_args([])),dict(host='0.0.0.0',port=18765,
                                                                  interval=30,no_browser=True))
            os.environ.update(MONITOR_NO_BROWSER='false',MONITOR_PORT='invalid',MONITOR_INTERVAL='invalid')
            args = server.parse_args(['--host','localhost','--port','9999','--interval','8','--no-browser'])
            self.assertEqual(vars(args),dict(host='localhost',port=9999,interval=8,no_browser=True))

    @patch('sys.stderr')
    def test_invalid_numeric_options(self,stderr):
        for name,overflow in [('port','65536'),('interval','86401')]:
            for value in ('0','-2','1.5','bad',overflow,'9'*40):
                with self.subTest(name=name,value=value), patch.dict(os.environ,{},clear=True):
                    with self.assertRaises(SystemExit):
                        server.parse_args(['--'+name,value])
                    os.environ['MONITOR_'+name.upper()] = value
                    with self.assertRaises(SystemExit):
                        server.parse_args([])


class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        for obj,key,value in [(db,'PATH',Path(tmp.name)/'monitor.db'),
                              (server,'CACHE',Path(tmp.name)/'history.json')]:
            p = patch.object(obj,key,value)
            p.start()
            self.addCleanup(p.stop)
        db.init()
        self.base = {m:(m*10,50,20) for m in a.SLOTS}
        db.save_base(dict.fromkeys(POOL,self.base),DAY)
        self.m = server.Monitor(15)

    def update(self,hm,quotes,history=None):
        with patch.object(server,'now',return_value=stamp(hm)), \
             patch.object(fetcher,'histories',return_value=history or {}), \
             patch.object(fetcher,'realtime',return_value=(quotes,{})), \
             patch.object(self.m,'schedule_shares'):
            self.m.update(False)
        json.dumps(self.m.state[0],allow_nan=False)
        return self.m.state[0]

    def test_own_clocks_staleness_and_snapshot_storage(self):
        quotes = {c:quote('09:36:00',60 if i['is_control'] else 120) for c,i in POOL.items()}
        quotes['510310'] = quote('09:35:00')
        quotes['510330'] = quote('09:34:29',5000)
        s = self.update('09:36:00',quotes,{'510300':{DAY:{5:100}}})
        r1,r2,r3 = s['etfs'][:3]
        self.assertEqual((r1['base_cum_amt'],r2['base_cum_amt']),(60,50))
        self.assertEqual((r1['pulse_5m_multiple'],r2['pulse_5m_multiple']),(2,2))
        self.assertTrue(r3['stale'])
        self.assertIsNone(r3['direction_score'])
        self.assertEqual(s['indices'][0]['anomaly_count'],3)
        self.assertEqual(s['indices'][0]['signal_label'],'UNKNOWN')
        self.assertFalse(any(r['scope_key'] in ('510330','CSI300') for r in s['alerts']))
        times = {r['code']:r['ts_hm'] for r in db.premiums(DAY)}
        self.assertEqual(times['510310'],'09:35:00')
        self.assertNotIn('510330',times)
        self.assertEqual(next(r for r in s['alerts'] if r['scope_key']=='510310')['trigger_time'],'09:35:00')
        self.assertEqual(next(r for r in s['alerts'] if r['scope_key']=='510310')['pulse_5m_multiple'],2)
        point = server.curve('510310',self.m.state)['points'][1]
        self.assertEqual(point['time'],'09:35:00')

    def test_first_cache_write_creates_directory(self):
        with patch.object(server,'CACHE',server.CACHE.parent/'new'/'data'/'history.json'):
            self.update('09:36:01',{'510300':quote('09:36:01')})
            self.assertEqual(json.loads(server.CACHE.read_text())['version'],2)

    def test_auction_lunch_and_unconfirmed_close(self):
        for local,hm in [('09:29:30','09:29:30'),('12:01:00','11:30:00'),
                         ('12:10:00','12:10:00'),('15:02:00','14:59:59')]:
            quotes = {c:quote(hm,100 if i['is_control'] else 10000) for c,i in POOL.items()}
            s = self.update(local,quotes)
            self.assertEqual(s['quote_time'],hm)
            self.assertEqual(s['etfs'][0]['signal_label'],'UNKNOWN')
            self.assertFalse(db.alerts())
            with db.connect() as con:
                self.assertEqual(con.execute('SELECT count(*) FROM intraday_snapshots').fetchone()[0],0)
        s = self.update('15:02:00',{'510300':quote('15:00:04')})
        self.assertEqual(db.premiums(DAY)[0]['ts_hm'],'15:00:04')

    def test_cache_and_db_invalid_values(self):
        raw = {'version':2,'closed':{'510300':{DAY:{'5':100,'10':float('nan'),'15':-1,'20':None,
                                                        '25':float('inf'),'30':0,'999':1}}}}
        server.CACHE.write_text(json.dumps(raw))
        with patch.object(server,'now',return_value=stamp('12:00')):
            self.assertEqual(server.load_history(),{'510300':{DAY:{5:100,30:0}}})
        with db.connect() as con:
            for k,bad in zip([5,10,15,20],[float('nan'),-1,None,float('inf')]):
                con.execute('UPDATE baseline_5m SET median_bar_amt=? WHERE slot_mm=?',(bad,k))
        self.assertEqual(len(db.load_base(DAY)['510300']),44)
        s = self.update('10:00',{'510300':quote('10:00')})
        self.assertIsNone(s['etfs'][0]['base_cum_amt'])
        json.dumps(server.curve('510300',self.m.state),allow_nan=False)

    def test_crossing_during_history_fetch_and_immutable_state(self):
        self.update('09:34:59',{'510300':quote('09:34:59')},{'510300':{DAY:{5:10}}})
        s = self.update('09:36:00',{'510300':quote('09:36:00',130)})
        self.assertIsNone(s['etfs'][0]['pulse_5m_multiple'])
        self.update('09:36:01',{'510300':quote('09:36:01')},{'510300':{DAY:{5:100}}})
        old = self.m.state
        self.m.history['510300'][DAY].update({5:101,10:45})
        self.assertEqual(old[2]['510300'],{5:100})

    def test_outage_without_first_symbol_and_historical_fallback(self):
        s = self.update('09:37:00',{}, {'510310':{DAY:{5:90,10:1000}}})
        self.assertEqual(s['quote_time'],'09:35:00')
        self.assertEqual(s['etfs'][1]['cum_amt'],90)
        self.update('09:37:01',{'510310':quote('09:37:01')})
        s = self.update('09:37:02',{})
        self.assertTrue(s['stale'])
        self.assertEqual(s['quote_time'],'09:37:01')
        self.assertEqual(s['etfs'][1]['price'],4)

    def test_t1_retry_and_restart(self):
        day = stamp('10:00').date()
        items = [dict(code='510300',trade_date='2026-01-06',previous_date='2026-01-05',
                      shares=10000,delta_shares=200)]
        with patch.object(fetcher,'shares',side_effect=[[],items]) as get, \
             patch.object(server.time,'monotonic',return_value=100) as tick:
            self.m.schedule_shares(day,{})
            self.m.t1_thread.join()
            self.assertEqual(self.m.t1_status,'failed_retry')
            self.m.schedule_shares(day,{})
            self.assertEqual(get.call_count,1)
            tick.return_value = 401
            self.m.schedule_shares(day,{})
            self.m.t1_thread.join()
            self.assertEqual(self.m.t1_status,'ok')
        restored = server.Monitor(15)
        self.assertEqual(restored.t1['previous_date'],'2026-01-05')
        self.assertEqual(restored.t1['delta_shares'],200)

    def test_rebuild_independent_cooldown_and_mutex(self):
        with patch.object(server.time,'monotonic',return_value=10) as tick:
            self.assertTrue(self.m.trigger(True))
            self.assertFalse(self.m.trigger(True))
            self.assertTrue(self.m.trigger(False))
            self.m.force = False
            self.assertFalse(self.m.trigger(True))
            tick.return_value = 26
            self.m.rebuilding = True
            self.assertFalse(self.m.trigger(True))
            self.m.rebuilding = False
            self.assertTrue(self.m.trigger(True))


class SummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        for obj,key,value in [(db,'PATH',Path(tmp.name)/'monitor.db'),
                              (server,'CACHE',Path(tmp.name)/'history.json')]:
            p = patch.object(obj,key,value)
            p.start()
            self.addCleanup(p.stop)
        db.init()
        self.base = {m:(m*1e7,5e7,20) for m in a.SLOTS}
        self.bases = dict.fromkeys(POOL,self.base)

    def test_sessions_pulses_t1_and_markdown(self):
        bars = {}
        for code,info in POOL.items():
            bars[code] = {slot:(5e7 if info['is_control'] else 8e7) for slot in a.SLOTS}
        # 在尾盘 14:35（slot=215）制造 510300 脉冲峰值 5x
        bars['510300'][215] = 2.5e8
        quotes = {}
        for code,info in POOL.items():
            total_amt = sum(bars[code].values())
            quotes[code] = dict(cum_amt=total_amt,minute=240,quote_time='15:00:00',
                                price=4.0,pct_chg=0.5,iopv_prem_pct=0.08,
                                active_buy_pct=65.0,ob_imbalance_pct=30.0,
                                eligible=True,official=True,stale=False)
        rows,groups = a.analyze(quotes,self.bases,bars,240)
        alerts = [dict(id=1,trade_date=DAY,trigger_time='14:35:00',scope_type='index',
                       scope_key='CSI300',signal_label='LIKELY_BUY',cum_multiple=1.7,
                       excess_amt_yi=12.0,pulse_5m_multiple=2.9,summary='沪深300 尾盘放量')]
        item = sm.build_summary(DAY,rows,groups,self.bases,bars,[],alerts,
                                is_final=True,generated_at=DAY+' 15:01:00',quote_time='15:00:00')
        json.dumps(item,allow_nan=False)
        self.assertTrue(item['is_final'])
        self.assertEqual(item['completeness']['status'],'partial_bars')
        self.assertEqual(item['completeness']['bars_full_count'],12)
        self.assertTrue(all(s['status']=='complete' for s in item['sessions']))
        self.assertEqual(item['overview']['peak_session']['key'],'close_1h')
        self.assertEqual(item['rankings']['top_pulse'][0]['code'],'510300')
        self.assertEqual(item['rankings']['top_pulse'][0]['max_pulse_5m'],5.0)
        self.assertEqual(item['rankings']['top_pulse'][0]['max_pulse_time'],'14:35')
        self.assertEqual(item['t1_verification']['verdict'],'pending')

        # 盘中预览：10:02 时午盘前/午后/尾盘应为 pending 且值为 None
        part_bars = {c:{5:6e7,10:6e7,15:6e7,20:6e7,25:6e7,30:6e7} for c in POOL}
        part_quotes = {c:dict(cum_amt=3.8e8,minute=32,quote_time='10:02:00',eligible=True,stale=False) for c in POOL}
        p_rows,p_groups = a.analyze(part_quotes,self.bases,part_bars,32)
        preview = sm.build_summary(DAY,p_rows,p_groups,self.bases,part_bars,[],[],
                                   is_final=False,generated_at=DAY+' 10:02:05',quote_time='10:02:00')
        self.assertEqual(preview['completeness']['status'],'intraday_preview')
        self.assertEqual(preview['sessions'][0]['status'],'partial')
        self.assertIsNotNone(preview['sessions'][0]['multiple'])
        for pending_s in preview['sessions'][1:]:
            self.assertEqual(pending_s['status'],'pending')
            self.assertIsNone(pending_s['multiple'])

        # T+1 核验：错日期不回填，对照组不计入，同向 confirmed / 反向 diverged
        wrong_day = [dict(trade_date='2026-01-06',previous_date='2026-01-05',code='510300',shares=100,delta_shares=5e8,est_flow_yi=20.0)]
        self.assertEqual(sm.apply_t1_verification(item,wrong_day,'2026-01-08 09:00:00')['t1_verification']['status'],'pending')
        buy_t1 = [
            dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=1000,delta_shares=2e8,est_flow_yi=8.0),
            dict(trade_date=DAY,previous_date='2026-01-06',code='588000',shares=1000,delta_shares=-9e8,est_flow_yi=-10.0),
        ]
        confirmed = sm.apply_t1_verification(item,buy_t1,'2026-01-08 09:05:00')
        self.assertEqual(confirmed['t1_verification']['verdict'],'confirmed')
        self.assertEqual(confirmed['t1_verification']['count'],1)
        self.assertAlmostEqual(confirmed['t1_verification']['delta_shares_yi'],2.0)

        sell_t1 = [dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=1000,delta_shares=-3e8,est_flow_yi=-12.0)]
        diverged = sm.apply_t1_verification(item,sell_t1,'2026-01-08 09:05:00')
        self.assertEqual(diverged['t1_verification']['verdict'],'diverged')

        db.save_summary(confirmed)
        loaded = db.load_summary(DAY)
        self.assertEqual(loaded['t1_verification']['verdict'],'confirmed')
        listed = db.list_summaries(10)
        self.assertEqual(len(listed),1)
        self.assertEqual(listed[0]['trade_date'],DAY)
        self.assertTrue(listed[0]['is_final'])

        md = sm.render_markdown(confirmed)
        for token in (f'# 国家队宽基 ETF 收盘总结（{DAY}）','## 二、四时段资金节奏','## 三、六大宽基复盘',
                      '510300','14:35','与盘中推断一致'):
            self.assertIn(token,md)

    def test_monitor_close_auto_save_t1_backfill_and_http_api(self):
        db.save_base(self.bases,DAY)
        m = server.Monitor(15)
        full_bars = {c:{DAY:{slot:(5e7 if i['is_control'] else 9e7) for slot in a.SLOTS}} for c,i in POOL.items()}

        # 盘中更新不写入终版总结
        mid_quotes = {c:dict(ts=stamp('10:05:00'),price=4.0,cum_amt=6e8,iopv_prem_pct=0.05) for c in POOL}
        with patch.object(server,'now',return_value=stamp('10:05:00')), \
             patch.object(fetcher,'histories',return_value={}), \
             patch.object(fetcher,'realtime',return_value=(mid_quotes,{})), \
             patch.object(m,'schedule_shares'):
            m.update(False)
        self.assertIsNone(db.load_summary(DAY))

        # 15:02 收到 15:00:04 收盘定格快照，自动落库终版总结
        close_quotes = {c:dict(ts=stamp('15:00:04'),price=4.0,
                               cum_amt=sum(full_bars[c][DAY].values()),
                               iopv_prem_pct=0.06,active_buy_pct=62.0) for c in POOL}
        with patch.object(server,'now',return_value=stamp('15:02:00')), \
             patch.object(fetcher,'histories',return_value=full_bars), \
             patch.object(fetcher,'realtime',return_value=(close_quotes,{})), \
             patch.object(m,'schedule_shares'):
            m.update(False)
        saved = db.load_summary(DAY)
        self.assertIsNotNone(saved)
        self.assertTrue(saved['is_final'])
        self.assertEqual(saved['completeness']['status'],'complete')
        self.assertEqual(m.get_latest_summary_meta()['trade_date'],DAY)

        # 次日 T+1 份额复核自动回填至当日收盘总结
        t1_rows = [dict(code='510300',trade_date=DAY,previous_date='2026-01-06',shares=1000000,delta_shares=50000000)]
        with patch.object(fetcher,'shares',return_value=t1_rows), \
             patch.object(server,'now',return_value=datetime.fromisoformat('2026-01-08T09:10:00').replace(tzinfo=TZ)):
            m.check_shares(datetime.fromisoformat('2026-01-08').date(),{'510300':{'prev_close':4.0}})
        verified = db.load_summary(DAY)
        self.assertEqual(verified['t1_verification']['status'],'verified')
        self.assertIsNotNone(m.get_latest_summary_meta()['t1_verified_at'])

        # HTTP API 契约验证
        with server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler) as http:
            http.monitor = m
            http.timeout = 0.1
            done = threading.Event()
            def serve():
                while not done.is_set():
                    http.handle_request()
            th = threading.Thread(target=serve,daemon=True)
            th.start()
            base_url = f'http://127.0.0.1:{http.server_port}'
            try:
                with urlopen(base_url+'/api/summaries',timeout=3) as res:
                    data = json.load(res)
                    self.assertEqual(len(data['items']),1)
                    self.assertEqual(data['items'][0]['trade_date'],DAY)
                with urlopen(f'{base_url}/api/summary?date={DAY}&format=md&download=1',timeout=3) as res:
                    self.assertEqual(res.headers.get_content_type(),'text/markdown')
                    self.assertIn(f'etf-summary-{DAY}.md',res.headers.get('Content-Disposition',''))
                    self.assertIn(DAY,res.read().decode('utf-8'))
                for bad_url in ('/api/summary?date=bad',f'/api/summary?date={DAY}&format=xml'):
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(base_url+bad_url,timeout=3)
                    self.assertEqual(ctx.exception.code,400)
                    ctx.exception.close()
                req = Request(base_url+'/api/summary/generate',data=b'',method='POST',
                              headers={'Sec-Fetch-Site':'cross-site'})
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req,timeout=3)
                self.assertEqual(ctx.exception.code,403)
                ctx.exception.close()
                req_ok = Request(base_url+'/api/summary/generate',data=b'',method='POST')
                with patch.object(server,'now',return_value=stamp('15:05:00')):
                    with urlopen(req_ok,timeout=3) as res:
                        self.assertEqual(res.status,200)
                        body = json.load(res)
                        self.assertEqual(body['trade_date'],DAY)
                        self.assertTrue(body['is_final'])
            finally:
                done.set()
                th.join(3)

    def test_partial_close_slot240_upgrade_and_stale_protection(self):
        db.save_base(self.bases,DAY)
        m = server.Monitor(15)
        bars_47 = {c:{DAY:{slot:(5e7 if i['is_control'] else 8e7) for slot in range(5,240,5)}} for c,i in POOL.items()}
        bars_48 = {c:{DAY:{**bars_47[c][DAY],240:(5e7 if i['is_control'] else 8e7)}} for c,i in POOL.items()}

        # 15:00:05 仅 1 只 ETF 到达 15:00:01，其余仍在 14:59:59 -> 不应提前落库残缺终版
        partial_quotes = {c:dict(ts=stamp('14:59:59'),price=4.0,cum_amt=3.5e9) for c in POOL}
        partial_quotes['588000'] = dict(ts=stamp('15:00:01'),price=1.2,cum_amt=2.4e9)
        with patch.object(server,'now',return_value=stamp('15:00:05')), \
             patch.object(fetcher,'histories',return_value=bars_47), \
             patch.object(fetcher,'realtime',return_value=(partial_quotes,{})), \
             patch.object(m,'schedule_shares'):
            m.update(False)
        self.assertIsNone(db.load_summary(DAY))

        # 15:00:20 全部 15 只到达 15:00:03，此时缺 slot 240 -> 先落库并把全部缺 240 标的加入 missing
        all_close_quotes = {c:dict(ts=stamp('15:00:03'),price=4.0,cum_amt=sum(bars_48[c][DAY].values()),
                                   iopv_prem_pct=0.05,active_buy_pct=60.0) for c in POOL}
        with patch.object(server,'now',return_value=stamp('15:00:20')), \
             patch.object(fetcher,'histories',return_value=bars_47), \
             patch.object(fetcher,'realtime',return_value=(all_close_quotes,{})), \
             patch.object(m,'schedule_shares'):
            m.update(False)
        first = db.load_summary(DAY)
        self.assertIsNotNone(first)
        self.assertEqual(first['completeness']['bars_full_count'],0)
        self.assertTrue(set(sm.CORE_CODES) <= m.missing)

        # 15:00:40 补齐 slot 240 -> 自动升级为 12/12 满 48 柱完整版
        with patch.object(server,'now',return_value=stamp('15:00:40')), \
             patch.object(fetcher,'histories',return_value=bars_48), \
             patch.object(fetcher,'realtime',return_value=(all_close_quotes,{})), \
             patch.object(m,'schedule_shares'):
            m.update(False)
        upgraded = db.load_summary(DAY)
        self.assertEqual(upgraded['completeness']['bars_full_count'],12)
        self.assertEqual(upgraded['completeness']['status'],'complete')

        # 次日盘前滞后状态调用 generate_summary -> 绝不覆盖已有完整终版
        stale_snap = dict(m.state[0],stale=True)
        m.state = (stale_snap,m.state[1],m.state[2],m.state[3])
        with patch.object(server,'now',return_value=datetime.fromisoformat('2026-01-08T09:15:00').replace(tzinfo=TZ)):
            returned = m.generate_summary()
        self.assertEqual(returned['generated_at'],upgraded['generated_at'])
        self.assertEqual(db.load_summary(DAY)['completeness']['status'],'complete')

    def test_cold_hist_spread_single_etf_pulse_and_t1_conflict(self):
        # 正常倍量下仅单只小基出现 3x 脉冲不应把核心 12 只整体误判为 MARKET_WIDE
        bars = {c:{slot:5e7 for slot in a.SLOTS} for c in POOL}
        bars['560010'][100] = 1.5e8
        quotes = {c:dict(cum_amt=sum(bars[c].values()),minute=240,quote_time='15:00:00',
                         eligible=False,official=False,stale=False) for c in POOL}
        rows,groups = a.analyze(quotes,self.bases,bars,240)
        cold = sm.build_summary(DAY,rows,groups,self.bases,bars,[],[],
                                is_final=True,generated_at=DAY+' 15:10:00',quote_time='15:00:00')
        json.dumps(cold,allow_nan=False)
        self.assertEqual(cold['overview']['dominant_signal'],'NORMAL')
        # 冷启动历史补算时六大宽基仍应算出有效剪刀差
        self.assertTrue(all(g['control_spread'] is not None for g in cold['indices']))

        # T+1 主方向优先：dominant_signal=LIKELY_SELL 但某宽基为 LIKELY_BUY 时仍按 sell 核验
        conflict = dict(cold)
        conflict['overview'] = dict(cold['overview'],dominant_signal='LIKELY_SELL')
        conflict['indices'] = [dict(cold['indices'][0],signal_label='LIKELY_BUY'),*cold['indices'][1:]]
        t1_sell = [dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=100,delta_shares=-1e8,est_flow_yi=-4.0)]
        t1_buy = [dict(trade_date=DAY,previous_date='2026-01-06',code='510300',shares=100,delta_shares=1e8,est_flow_yi=4.0)]
        self.assertEqual(sm.apply_t1_verification(conflict,t1_sell,'2026-01-08 09:00:00')['t1_verification']['verdict'],'confirmed')
        self.assertEqual(sm.apply_t1_verification(conflict,t1_buy,'2026-01-08 09:00:00')['t1_verification']['verdict'],'diverged')

        # 极端空值/NaN/Inf 安全
        bad_rows,bad_groups = a.analyze({}, {}, {}, 0)
        bad_rows[0]['cum_amt'] = float('nan')
        bad_rows[0]['sample_days'] = None
        safe = sm.build_summary(DAY,bad_rows,bad_groups,{},{},[],[],is_final=False,generated_at=DAY+' 09:30:00')
        json.dumps(safe,allow_nan=False)


if __name__=='__main__':
    unittest.main()
