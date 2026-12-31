(function(root,factory){
 const api=factory()
 if(typeof module==='object'&&module.exports)module.exports=api
 root.MonitorNotifications=api
})(typeof globalThis!=='undefined'?globalThis:this,function(){
 'use strict'

 function pulseSlot(time){
  const [h=0,m=0,sec=0]=String(time||'').split(':').map(Number)
  const minute=h*60+m+sec/60
  return Math.ceil(Math.max(1,Math.min(120,minute-570)+Math.max(0,Math.min(120,minute-780)))/5)
 }

 function createNotificationController(options={}){
  const maxItems=options.maxItems??4
  const autoCloseMs=options.autoCloseMs??60000
  let enabled=options.enabled!==false
  let seenAlertId=null
  let pulseDate=''
  let resyncBaseline=false
  const seenPulses=new Set()
  let summarySeenInit=false
  let seenSummaryKey=''
  let readSummaryKey=''
  let notifiedSummaryDate=''
  let lastTradeDate=''
  let seq=0
  let items=[]

  function hasAlertItems(){
   return items.some(item=>item.kind==='alert')
  }

  function pushItem(entry){
   items=[entry,...items]
   while(items.length>maxItems)items.pop()
  }

  function clearAll(){
   const had=items.length>0
   items=[]
   return {changed:had,resetAlertTimer:false,cancelAlertTimer:true}
  }

  function dismiss(id){
   const before=items.length
   items=items.filter(item=>item.id!==id)
   const changed=items.length!==before
   return {changed,resetAlertTimer:false,cancelAlertTimer:changed&&!hasAlertItems()}
  }

  function expireAlertBatch(){
   const before=items.length
   items=items.filter(item=>item.kind!=='alert')
   return {changed:items.length!==before,resetAlertTimer:false,cancelAlertTimer:true}
  }

  function setEnabled(next){
   enabled=!!next
   if(!enabled){
    const cleared=clearAll()
    return {...cleared,enabled,needsPoll:false}
   }
   resyncBaseline=true
   return {changed:false,resetAlertTimer:false,cancelAlertTimer:false,enabled,needsPoll:true}
  }

  function pushDemoAlert(sample){
   const entry={
    id:++seq,
    kind:'alert',
    pulse:true,
    demo:true,
    data:{...sample,trade_date:sample.trade_date||pulseDate||'2026-01-07'},
   }
   pushItem(entry)
   return {changed:true,resetAlertTimer:true,cancelAlertTimer:false,item:entry}
  }

  function markSummaryRead(data){
   if(data&&data.is_final&&data.trade_date){
    const key=data.trade_date+'@'+(data.generated_at||'')
    readSummaryKey=key
    if(lastTradeDate===data.trade_date){
     seenSummaryKey=key
     notifiedSummaryDate=data.trade_date
    }
   }
   return {summaryDotVisible:false}
  }

  function ingestSnapshot(s){
   let changed=false
   let addedAlert=false
   let summaryDotVisible=null
   const tradeDate=s&&s.trade_date||''
   if(tradeDate)lastTradeDate=tradeDate

   let dayChanged=false
   if(tradeDate&&pulseDate!==tradeDate){
    if(pulseDate){
     dayChanged=true
     if(items.length){
      items=[]
      changed=true
     }
    }
    pulseDate=tradeDate
    seenPulses.clear()
   }

   if(!s||!tradeDate){
    return {
     changed,
     resetAlertTimer:false,
     cancelAlertTimer:changed&&!hasAlertItems(),
     summaryDotVisible:dayChanged?false:summaryDotVisible,
    }
   }

   // 1. 异常脉冲与方向预警判定（仅实时非过期快照触发）
   if(s.updated_at&&s.stale!==true){
    const alerts=Array.isArray(s.alerts)?s.alerts:[]
    const previous=seenAlertId??0
    const maxId=alerts.length?Math.max(...alerts.map(r=>r.id)):previous
    const rollback=maxId<previous
    if(rollback)seenPulses.clear()
    const notify=enabled&&seenAlertId!==null&&!resyncBaseline&&!rollback
    seenAlertId=maxId
    resyncBaseline=false

    const pulses=new Map(),rows=new Map()
    const threshold=s.thresholds&&Number.isFinite(s.thresholds.pulse)?s.thresholds.pulse:Infinity
    for(const [scope,list] of [['index',s.indices||[]],['etf',s.etfs||[]]]){
     for(const r of list){
      if(r.is_control||!r.eligible||r.stale)continue
      const targetValue=scope==='index'?'index:'+r.code:r.code
      rows.set(targetValue,r)
      if(Number.isFinite(r.pulse_5m_multiple)&&r.pulse_5m_multiple>=threshold){
       const trigger_time=r.quote_time||s.quote_time||s.updated_at.slice(11)
       const slotKey=Number.isFinite(r.slot_mm)&&r.slot_mm>0?Math.round(r.slot_mm/5):pulseSlot(trigger_time)
       const key=targetValue+'@'+slotKey
       if(seenPulses.has(key))continue
       seenPulses.add(key)
       if(notify)pulses.set(targetValue,{...r,targetValue,trade_date:tradeDate,trigger_time,pulse:true})
      }
     }
    }

    if(notify){
     const events=[]
     for(const alert of alerts){
      if(alert.id<=previous||alert.trade_date!==tradeDate)continue
      if(alert.scope_type!=='index'&&alert.scope_type!=='etf')continue
      const targetValue=alert.scope_type==='index'?'index:'+alert.scope_key:alert.scope_key
      const row=rows.get(targetValue)
      if(!row)continue
      const current=alert.trigger_time===row.quote_time?pulses.get(targetValue):null
      if(current)pulses.delete(targetValue)
      events.push({
       ...current,...alert,targetValue,
       name:row.name||alert.scope_key,code:alert.scope_key,
       pulse:!!current,
       pulse_5m_multiple:current?.pulse_5m_multiple??alert.pulse_5m_multiple,
      })
     }
     events.push(...pulses.values())
     events.sort((a,b)=>(a.trigger_time||'').localeCompare(b.trigger_time||'')||(a.id||0)-(b.id||0))
     for(const event of events.slice(-maxItems)){
      pushItem({id:++seq,kind:'alert',pulse:!!event.pulse,demo:false,data:event})
      changed=true
      addedAlert=true
     }
    }
   }

   // 2. 每日收盘总结终版提醒判定（断流历史补算归档时同样提醒）
   const meta=s.latest_summary
   const key=meta&&meta.is_final?(meta.trade_date+'@'+(meta.generated_at||'')):''
   const isTodayFinal=!!(meta&&meta.is_final&&meta.trade_date===tradeDate)
   if(!summarySeenInit){
    summarySeenInit=true
    seenSummaryKey=key
    if(isTodayFinal)notifiedSummaryDate=meta.trade_date
    summaryDotVisible=isTodayFinal&&key!==readSummaryKey
   }else if(key&&key!==seenSummaryKey){
    seenSummaryKey=key
    if(isTodayFinal){
     summaryDotVisible=key!==readSummaryKey
     if(enabled&&notifiedSummaryDate!==meta.trade_date){
      notifiedSummaryDate=meta.trade_date
      pushItem({id:++seq,kind:'summary',pulse:false,demo:false,data:meta})
      changed=true
     }
    }else if(dayChanged){
     summaryDotVisible=false
    }
   }else if(dayChanged&&!isTodayFinal){
    summaryDotVisible=false
   }

   return {
    changed,
    resetAlertTimer:addedAlert,
    cancelAlertTimer:!addedAlert&&changed&&!hasAlertItems(),
    summaryDotVisible,
   }
  }

  return {
   autoCloseMs,
   maxItems,
   ingestSnapshot,
   pushDemoAlert,
   setEnabled,
   markSummaryRead,
   dismiss,
   expireAlertBatch,
   clearAll,
   getItems:()=>items.slice(),
   getState:()=>({
    enabled,seenAlertId,pulseDate,resyncBaseline,
    seenSummaryKey,readSummaryKey,notifiedSummaryDate,
    count:items.length,
    alertCount:items.filter(i=>i.kind==='alert').length,
   }),
  }
 }

 return {pulseSlot,createNotificationController}
})
