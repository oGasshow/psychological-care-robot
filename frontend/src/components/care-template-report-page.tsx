'use client';
import {useCallback,useEffect,useRef,useState} from 'react';
import {ApiError,insights} from '@/lib/care-api';
import {conversationIndex,conversationLabel,preferredConversation,type ArchivedConversation} from '@/lib/care-conversations';
import CareShell,{ErrorBox} from './care-shell';
import {Report,type TemplateReport,type ReportPeriod} from './care-report-template';
export default function SessionReportPage({printMode=false}:{printMode?:boolean}){
  const [sessions,setSessions]=useState<ArchivedConversation[]>([]);
  const [hasOpen,setHasOpen]=useState(false);
  const activePeriod=useRef<ReportPeriod>('session');
  const [value,setValue]=useState<TemplateReport|null>(null),[selected,setSelected]=useState('');
  const [period,setPeriod]=useState<ReportPeriod>('session'),[busy,setBusy]=useState(false),[listing,setListing]=useState(true);
  const [error,setError]=useState<unknown>(null);const active=useRef<AbortController|null>(null);
  const loadReport=useCallback(async(sid:number|null,range:ReportPeriod='session',print=false)=>{
    if(range==='session'&&sid===null)return;
    active.current?.abort();const request=new AbortController();active.current=request;setBusy(true);setError(null);setValue(null);
    try{const path=range==='session'?`reports/template/${sid}?period=session`:`reports/template?period=${range}`;
      const report=await insights<TemplateReport>(path,{signal:request.signal});
      if(request.signal.aborted)return;setValue(report);
      if(print){await document.fonts.ready;await new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve())));if(!request.signal.aborted)window.print();}
    }catch(cause){if(!request.signal.aborted)setError(cause instanceof ApiError&&cause.code==='report_session_incomplete'?new Error('请等对话结束并保存完整后再生成报告。'):cause);}finally{if(!request.signal.aborted)setBusy(false);}
  },[]);
  useEffect(()=>{
    const request=new AbortController();
    const timer=window.setTimeout(async()=>{
      const query=new URLSearchParams(window.location.search);
      const scope=query.get('period');
      // A direct link must never inherit a dashboard range from an earlier visit.
      if(scope==='session'&&query.has('session'))sessionStorage.removeItem('care-report-scope');
      const range:ReportPeriod=scope==='week'||scope==='three_days'?scope:'session';
      activePeriod.current=range;
      setPeriod(range);
      if(range!=='session'){
        window.history.replaceState(null,'',window.location.pathname+'?period='+range+window.location.hash);
        void loadReport(null,range);
      }
      try{
        const index=await conversationIndex('robot-records/sessions?limit=100',request.signal);
        if(request.signal.aborted)return;
        setSessions(index.archives);
        setHasOpen(Boolean(index.open?.received_record_count));
        const row=preferredConversation(index.archives,range==='session'?query.get('session'):null);
        if(row){
          setSelected(String(row.recording_session_id));
          if(activePeriod.current==='session')void loadReport(row.recording_session_id);
        }
      }catch(cause){
        if(!request.signal.aborted)setError(cause);
      }finally{
        if(!request.signal.aborted)setListing(false);
      }
    },0);
    return ()=>{clearTimeout(timer);request.abort();active.current?.abort();};
  },[loadReport]);

  function choose(sid:string,range:ReportPeriod){
    activePeriod.current=range;
    setSelected(sid);
    setPeriod(range);
    const url=new URL(window.location.href);
    url.search='';
    url.searchParams.set('period',range);
    if(range!=='session')void loadReport(null,range);
    else if(sid){url.searchParams.set('session',sid);void loadReport(Number(sid),range);}else{active.current?.abort();setValue(null);setBusy(false);}window.history.replaceState(null,'',url);}
  const canLoad=period!=='session'||Boolean(selected);
  return <CareShell title="用户评估报告" subtitle="选择报告范围，查看并打印或保存 PDF。"><div className="care-actions care-no-print">
    <label htmlFor="report-period">报告范围</label><select id="report-period" value={period} onChange={e=>choose(selected,e.target.value as ReportPeriod)}><option value="session">本次对话</option><option value="three_days">近三天</option><option value="week">近七天</option></select>
    {period==='session'&&sessions.length>0&&<>
      <label htmlFor="report-session">选择对话</label>
      <select id="report-session" value={selected} onChange={e=>choose(e.target.value,period)}>
        {sessions.map(row=><option key={row.recording_session_id} value={row.recording_session_id}>{conversationLabel(row)}</option>)}
      </select>
    </>}
    {canLoad&&!printMode&&<button className="care-btn secondary" disabled={busy} onClick={()=>void loadReport(selected?Number(selected):null,period)}>刷新报告</button>}{canLoad&&<button className="care-btn" disabled={busy} onClick={()=>void loadReport(selected?Number(selected):null,period,true)}>更新并打印 / 保存 PDF</button>}</div>
    {period==='session'&&hasOpen&&<p className="care-notice care-no-print" role="status">
      当前对话尚未结束，点击语音页的“结束对话并查看报告”或“退出登录”后归档并生成报告。{sessions.length>0&&'下方展示已归档的对话报告。'}
    </p>}
    <p className="care-meta care-no-print">近三天／近七天分别回看 72／168 小时，按会话开始时间纳入完整记录，每段会话一个情绪点。演示与非测试记录分开。</p>{(busy||listing)&&<p className="care-no-print" role="status">{busy?'正在生成报告…':'正在读取会话…'}</p>}<ErrorBox error={error}/>{value&&<Report value={value}/>}{period==='session'&&!listing&&!hasOpen&&!sessions.length&&!error&&<p>暂无已结束且记录完整的对话。</p>}
  </CareShell>;
}
