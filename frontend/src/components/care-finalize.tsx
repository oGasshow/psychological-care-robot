'use client';

import {createContext, useContext, useEffect, useRef, useState} from 'react';
import {api} from '@/lib/care-api';
import type {Page,SessionRecord} from '@/lib/care-types';

type Progress = {phase:string; progress_pct:number; phase_message:string};
type Receipt = {recording_session_id:number|null; sega_queued:boolean; sega_status:string};
type ViewReport = (sid:number)=>void;
type Target = {view?:ViewReport; expectedSid?:number|null; isTest?:boolean};
type Action = Target & {token:string; sid?:number; startedAt:number};
const FinalizeContext = createContext<{busy:boolean; begin:(target?:Target)=>void} | null>(null);

export function useFinalizing(){
  return useContext(FinalizeContext)?.busy??false;
}

async function recoverClosedSession(action:Action,signal:AbortSignal){
  const options={signal:AbortSignal.any([signal,AbortSignal.timeout(15000)])};
  const matches=(row:SessionRecord)=>row.state==='closed'&&row.is_complete&&
    row.external_session_id.startsWith('voice_')&&(action.isTest===undefined||row.is_test===action.isTest);
  // The active ID is authoritative even if the workstation clock is skewed.
  if(action.expectedSid){
    const row=await api<SessionRecord>('robot-records/sessions/'+action.expectedSid,options);
    return row.recording_session_id===action.expectedSid&&matches(row)?row.recording_session_id:null;
  }
  // A connection may have failed before the browser received its first ID.
  // Only consider this account's voice archives from the original attempt.
  const page=await api<Page<SessionRecord>>('robot-records/sessions?limit=20',options);
  const cutoff=action.startedAt-5000;
  return page.items.filter(row=>matches(row)&&row.ended_at&&Date.parse(row.ended_at)>=cutoff)
    .sort((a,b)=>Date.parse(b.ended_at!)-Date.parse(a.ended_at!)||b.recording_session_id-a.recording_session_id)
    [0]?.recording_session_id??null;
}

export function Logout(){
  const finalizer=useContext(FinalizeContext)!;
  return <button className="care-btn secondary" disabled={finalizer.busy} onClick={()=>finalizer.begin()}>退出登录</button>;
}

export function EndConversation({disabled,view,expectedSid,isTest}:Target & {disabled:boolean; view:ViewReport}){
  const finalizer=useContext(FinalizeContext)!;
  return <button className="care-btn voice-end" disabled={disabled||finalizer.busy}
    onClick={()=>finalizer.begin({view,expectedSid,isTest})}>结束对话并查看报告</button>;
}

export function ConversationFinalizer({children}:{children:React.ReactNode}){
  const [progress,setProgress]=useState<Progress|null>(null);
  const [problem,setProblem]=useState('');
  const [action,setAction]=useState<Action|null>(null);
  const request=useRef<AbortController|null>(null);
  useEffect(()=>()=>request.current?.abort(),[]);

  function dismiss(){
    request.current?.abort();
    request.current=null;
    setAction(null);
    setProgress(null);
    setProblem('');
  }

  function complete(current:Action){
    dismiss();
    if(localStorage.getItem('access_token')!==current.token)return;
    sessionStorage.removeItem('care-report-scope');
    if(current.view){
      if(current.sid)current.view(current.sid);
    }else{
      localStorage.removeItem('access_token');
      window.location.replace('/login');
    }
  }

  async function run(current:Action,retrying=false){
    if(request.current||localStorage.getItem('access_token')!==current.token)return;
    const controller=new AbortController();
    request.current=controller;
    const {signal}=controller;
    const stale=()=>signal.aborted||localStorage.getItem('access_token')!==current.token;
    setAction(current);
    setProblem('');
    setProgress({phase:'saving',progress_pct:5,phase_message:'正在保存本轮对话…'});
    try{
      // Keep the socket open while the server drains ASR and saves its last checkpoint.
      window.dispatchEvent(new Event('care-voice-stop'));
      const receipt=await api<Receipt>('robot-voice/session/finalize',{
        method:'POST',keepalive:true,signal:AbortSignal.any([signal,AbortSignal.timeout(125000)]),
      });
      if(stale())return;
      let sid=receipt.recording_session_id;
      if(!sid&&!current.view)return complete(current);
      if(!sid&&retrying){
        sid=await recoverClosedSession(current,signal);
        if(stale())return;
      }
      if(!sid){
        setProblem(retrying?'暂未查到本轮完整记录，请稍后重试或返回语音陪伴。':'没有可归档的对话，请开始对话后再生成报告。');
        return;
      }
      if(!current.view&&!receipt.sega_queued&&receipt.sega_status!=='awaiting_sentiment')return complete(current);
      const saved={...current,sid};
      setAction(saved);
      setProgress({phase:'queued',progress_pct:15,phase_message:'对话已保存，正在准备分析…'});
      const deadline=Date.now()+35*60*1000;
      while(!stale()&&Date.now()<deadline){
        await new Promise(resolve=>setTimeout(resolve,1300));
        if(stale())return;
        const status=await api<Progress>('robot-voice/sega/sessions/'+sid+(current.view?'?include_report=true':''),
          {signal:AbortSignal.any([signal,AbortSignal.timeout(15000)])});
        if(stale())return;
        setProgress(status);
        if(status.phase==='report_partial')return;
        if(status.progress_pct===100){
          await new Promise(resolve=>setTimeout(resolve,600));
          if(!stale())complete(saved);
          return;
        }
      }
      if(!stale())setProblem('分析仍在后台运行，可以先离开。');
    }catch{
      if(!stale())setProblem('暂时无法确认保存或分析进度，请检查网络连接。');
    }finally{
      if(request.current===controller)request.current=null;
    }
  }

  function begin(target:Target={}){
    const token=localStorage.getItem('access_token');
    if(token&&!action)void run({...target,token,startedAt:Date.now()});
  }

  return <FinalizeContext.Provider value={{busy:!!action,begin}}>
    <div inert={!!action} style={{display:'contents'}}>{children}</div>
    {action&&progress&&<div className="voice-logout-overlay" role="dialog" aria-modal="true" aria-labelledby="voice-finalize-title">
      <section className="care-card">
        <h2 id="voice-finalize-title">{action.view?'正在结束对话并生成报告':'正在退出登录'}</h2>
        <p role="status">{progress.phase_message}</p>
        <progress className="voice-save-progress" aria-label="本轮对话处理进度" value={progress.progress_pct} max={100}/>
        <p>{progress.progress_pct}%</p>
        {problem&&<p role="alert">{problem}</p>}
        {problem&&!action.sid&&<>
          <button className="care-btn" onClick={()=>void run(action,true)}>重试保存</button>
          {action.view
            ? <button className="voice-logout-link" onClick={dismiss}>返回语音陪伴</button>
            : <button className="voice-logout-link" onClick={()=>complete(action)}>直接退出，下次登录时重试结段</button>}
        </>}
        {((Boolean(problem)&&Boolean(action.sid))||progress.phase==='report_partial')&&(
          <button className="voice-logout-link" onClick={()=>complete(action)}>
            {action.view?'查看当前报告':'直接退出登录'}
          </button>
        )}
      </section>
    </div>}
  </FinalizeContext.Provider>;
}
