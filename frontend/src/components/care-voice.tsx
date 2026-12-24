'use client';
import type {VoiceConfig,VoiceEvent,AudioDelta} from '@/lib/care-types';

import {useCallback,useEffect,useEffectEvent,useLayoutEffect,useRef,useState} from 'react';
import {useRouter} from 'next/navigation';
import {saveOnNavigation,waitForVoiceSave} from './care-voice-save';
import {useCareAccount} from './care-account';
import {EndConversation,useFinalizing} from './care-finalize';
import CareShell,{ErrorBox} from '@/components/care-shell';
import {api,Data,date} from '@/lib/care-api';

type Line={message_id:string;role:string;text:string;final:boolean;interrupted?:boolean;occurred_at?:string};
type ActiveSession = {recording_session_id:number|null; messages:Line[]; saving:boolean};
type AnalysisProgress={automatic_status?:string|null;phase_message:string;progress_pct:number};
const names:Record<string,string> = {
  idle:'准备就绪', connecting:'正在连接', listening:'正在倾听', playing:'助手正在回复',
  paused:'对话已暂停', ending:'正在暂存', ended:'可以继续对话', error:'连接已断开',
};
// A navigation can happen during the microphone permission prompt, before
// the server has created the open session. Keep only a tab-local start intent.
let interruptedStart:string|null=null;
const savedMessage = '本轮对话已保存，可点击“继续对话”恢复收音。';

// CareShell provides the finalizer to its children.
function TriggerScaleButton({disabled,onClick}:{disabled:boolean;onClick:()=>void}){
  const finalizing=useFinalizing();
  return <button type="button" className="care-btn secondary voice-trigger-scale"
    disabled={disabled||finalizing} onClick={onClick}>量表评估</button>;
}

export default function CareVoice(){
  const router=useRouter();
  const account=useCareAccount();
  const [activeSessionId,setActiveSessionId]=useState<number|null>(null);
  const pausedRef=useRef(false);
  const elapsedBeforePauseMs=useRef(0);
  const dirty=useRef(true);
  const hidden=useRef(false);
  const reconnectOnClose=useRef(false);
  const pendingScaleTriggerRef=useRef(false);
  const reconnectForScale=useRef(false);
  const autosaving=useRef(false);
  const [savingActive,setSavingActive]=useState(false);
  const recovery=useRef<AbortController|null>(null);
  const [checkpoint,setCheckpoint]=useState<{percent:number;message:string}|null>(null);
  const [started,setStarted]=useState(false);
  const [autoResume,setAutoResume]=useState(false);
  const clearProgress=useRef<ReturnType<typeof setTimeout>|null>(null);
  const audioGesture=useRef<AbortController|null>(null);
  const resuming=useRef(false);
  const [config,setConfig]=useState<VoiceConfig|null>(null),[state,setState]=useState('idle'),[error,setError]=useState<unknown>(null);
  const [lines,setLines]=useState<Line[]>([]),[level,setLevel]=useState(0);
  const transcriptList=useRef<HTMLDivElement>(null);
  const followLatest=useRef(true);
  const lastScrollTop=useRef(0);
  const firstTranscript=useRef(true);

  function trackTranscriptScroll(){
    const list=transcriptList.current;
    if(!list)return;
    const nearBottom=list.scrollHeight-list.clientHeight-list.scrollTop<=120;
    // Smooth scrolling can still be far from its target when another delta arrives.
    if(nearBottom||list.scrollTop<lastScrollTop.current)followLatest.current=nearBottom;
    lastScrollTop.current=list.scrollTop;
  }

  useLayoutEffect(()=>{
    const list=transcriptList.current;
    if(!list)return;
    if(!lines.length){
      firstTranscript.current=true;
      followLatest.current=true;
      lastScrollTop.current=0;
      return;
    }
    if(!followLatest.current)return;
    const instant=firstTranscript.current||window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    firstTranscript.current=false;
    list.scrollTo({top:list.scrollHeight,behavior:instant?'instant':'smooth'});
    lastScrollTop.current=list.scrollTop;
  },[lines]);

  const [notice,setNotice]=useState('首次开始时，请允许浏览器使用麦克风。');
  const [remaining,setRemaining]=useState(20);
  const [saving,setSaving]=useState<'idle'|'saving'|'saved'|'pending'>('idle');
  const [restoring,setRestoring]=useState(true);
  const activity=useRef(0);
  const mounted=useRef(false);
  const [voice,setVoice]=useState('');
  const [speed,setSpeed]=useState(0);
  const socket=useRef<WebSocket|null>(null),context=useRef<AudioContext|null>(null),media=useRef<MediaStream|null>(null);
  const capture=useRef<AudioWorkletNode|null>(null),ready=useRef(false),stopping=useRef(false);
  const nodes=useRef(new Map<AudioBufferSourceNode,string>()),audioDone=useRef(new Set<string>()),blocked=useRef(new Set<string>());
  const nextAudio=useRef(0),lastMeter=useRef(0),currentAudio=useRef('');
  const watchdog=useRef<ReturnType<typeof setInterval>|null>(null);
  const finishAfterPlayback=useRef(false);
  const speech=useRef({active:false,lastVoice:0,started:0});

  function send(value:Data){if(socket.current?.readyState===WebSocket.OPEN)socket.current.send(JSON.stringify(value));}
  const clearPlayback=useCallback(()=>{
    for(const [node,id] of nodes.current){blocked.current.add(id);node.onended=null;try{node.stop();}catch{/* Already ended. */}}
    nodes.current.clear();nextAudio.current=0;
    if(currentAudio.current)blocked.current.add(currentAudio.current);
  },[]);
  const releaseAudio=useCallback(()=>{
    if(watchdog.current){clearInterval(watchdog.current);watchdog.current=null;}
    audioGesture.current?.abort();
    ready.current=false;media.current?.getTracks().forEach(t=>t.stop());media.current=null;
    capture.current?.disconnect();capture.current=null;clearPlayback();
    if(context.current){void context.current.close().catch(()=>{});context.current=null;}
  },[clearPlayback]);
  function markActivity(){
    if(pausedRef.current||hidden.current||stopping.current)return;
    dirty.current=true;
    activity.current=Date.now();
    elapsedBeforePauseMs.current=0;
  }
  function setCapture(enabled:boolean){
    capture.current?.port.postMessage('reset');
    media.current?.getAudioTracks().forEach(track=>{track.enabled=enabled;});
    if(!enabled){speech.current.active=false;setLevel(0);}
  }
  function beginSave(){
    if(autosaving.current)return;
    if(clearProgress.current)clearTimeout(clearProgress.current);
    autosaving.current=true;
    setSavingActive(true);
    setCapture(false);
    setCheckpoint({percent:0,message:'正在自动保存对话记录…'});
    setNotice('正在自动保存对话记录…');
  }
  const waitForAnalysis=useCallback(async(sid:number,signal:AbortSignal)=>{
    const deadline=Date.now()+35*60*1000;
    let waiting=false;
    try{
      while(!signal.aborted){
        const info=await api<AnalysisProgress>('robot-voice/sega/sessions/'+sid,{
          signal:AbortSignal.any([signal,AbortSignal.timeout(15000)]),
        });
        if(signal.aborted)return;
        if(!['awaiting_sentiment','pending','running'].includes(info.automatic_status??'')){
          if(waiting){
            setCheckpoint({percent:100,message:info.phase_message||'分析完成'});
            await new Promise(resolve=>setTimeout(resolve,550));
          }
          return;
        }
        if(Date.now()>=deadline)throw Error('分析仍在进行，请稍后继续对话。');
        waiting=true;
        setSavingActive(true);
        setNotice('对话已保存，正在分析，请稍候。');
        setCheckpoint({percent:info.progress_pct,message:info.phase_message});
        await new Promise(resolve=>setTimeout(resolve,900));
      }
    }finally{
      if(!signal.aborted){setSavingActive(false);setCheckpoint(null);}
    }
  },[]);
  const visibilityChanged=useEffectEvent(()=>{
    if(pausedRef.current)return;
    if(document.hidden){
      if(stopping.current)return;
      hidden.current=true;
      if(ready.current){
        clearPlayback();
        finishAfterPlayback.current=false;
        send({type:'mute'});
        if(!autosaving.current){beginSave();send({type:'checkpoint'});}
      }
    }else if(hidden.current){
      hidden.current=false;
      if(autosaving.current)return;
      if(ready.current&&socket.current?.readyState===WebSocket.OPEN){
        setCapture(true);
        send({type:'unmute'});
        setState('listening');
        setNotice('已恢复对话，请继续说。');
        if(context.current?.state==='suspended')void context.current.resume();
      }else if(!restoring&&(started||activeSessionId!==null)){
        if(!socket.current||socket.current.readyState>=WebSocket.CLOSING){
          if(socket.current)reconnectOnClose.current=true;
          else setAutoResume(true);
        }else if(stopping.current)reconnectOnClose.current=true;
      }
    }
  });
  const restart=useEffectEvent(async()=>{
    if(document.hidden){hidden.current=true;return;}
    if(state==='idle'||reconnectForScale.current||pendingScaleTriggerRef.current){await start(true);return;}
    // On return from a background disconnect the server may still be draining.
    // Re-read the same open stream and its missing final transcript before resuming.
    pausedRef.current=true;
    stopping.current=false;
    await resume();
  });
  useEffect(()=>{
    if(!restoring&&autoResume&&config?.enabled){
      const timer=setTimeout(()=>{setAutoResume(false);void restart();},0);
      return ()=>clearTimeout(timer);
    }
  },[autoResume,restoring,config?.enabled]);
  useEffect(()=>{
    mounted.current=true;
    const abort=new AbortController();
    const restore=async()=>{
      const options={signal:abort.signal};
      const cfg=await api<VoiceConfig>('robot-voice/config',options);
      if(abort.signal.aborted)return;
      setConfig(cfg);
      setVoice(cfg.default_voice||'');
      setSpeed(cfg.default_speed??0);
      setRemaining(cfg.silence_seconds??20);
      await waitForVoiceSave();
      if(abort.signal.aborted)return;
      // A fast navigation back may race the previous socket's final ASR drain.
      for(let attempt=0;attempt<20;attempt++){
        const current=await api<ActiveSession>('robot-voice/session/active',options);
        if(abort.signal.aborted)return;
        setActiveSessionId(current.recording_session_id);
        setLines(current.messages);
        if(!current.saving){
          setSaving('idle');
          const pendingStart=interruptedStart===account;
          interruptedStart=null;
          if(current.recording_session_id!==null||pendingStart){
            setStarted(true);
            if(current.recording_session_id!==null){
              await waitForAnalysis(current.recording_session_id,abort.signal);
              if(abort.signal.aborted)return;
            }
            dirty.current=current.recording_session_id===null;
            setNotice('正在恢复本轮对话…');
            setAutoResume(true);
          }
          return;
        }
        setSaving('saving');
        setNotice('正在同步上一段语音…');
        await new Promise(resolve=>setTimeout(resolve,500));
        if(abort.signal.aborted)return;
      }
      setSaving('pending');
      setNotice('另一处语音尚未停止或正在保存，请稍后再开始。');
    };
    void restore().catch(e=>{
      if(!abort.signal.aborted){setError(e);setState('error');}
    })
      .finally(()=>{if(!abort.signal.aborted)setRestoring(false);});
    function saveStream(){
      pendingScaleTriggerRef.current=false;
      reconnectForScale.current=false;
      reconnectOnClose.current=false;
      setAutoResume(false);
      pausedRef.current=false;
      if(!socket.current){
        if(context.current){releaseAudio();setState('idle');}
        return;
      }
      if(stopping.current)return;
      stopping.current=true;
      ready.current=false;
      releaseAudio();
      setLevel(0);
      setState('ending');
      setSaving('saving');
      setNotice('正在自动保存对话记录…');
      if(socket.current.readyState===WebSocket.OPEN)send({type:'finish'});
      else socket.current.close();
    }
    const hide=()=>visibilityChanged();
    document.addEventListener('visibilitychange',hide);
    window.addEventListener('care-voice-stop',saveStream);
    return ()=>{
      mounted.current=false;
      abort.abort();
      recovery.current?.abort();
      document.removeEventListener('visibilitychange',hide);
      window.removeEventListener('care-voice-stop',saveStream);
      const ws=socket.current;
      if(!stopping.current&&context.current&&!ready.current)interruptedStart=account;
      socket.current=null;
      if(clearProgress.current)clearTimeout(clearProgress.current);
      if(ws?.readyState===WebSocket.OPEN&&!stopping.current)saveOnNavigation(ws);
      else ws?.close();
      releaseAudio();
    };
  },[account,releaseAudio,waitForAnalysis]);

  function sendScaleTrigger(){
    pendingScaleTriggerRef.current=false;
    beginSave();
    send({type:'trigger_scale'});
  }

  function triggerScale(){
    if(!canTriggerScale||autosaving.current)return;
    if(nodes.current.size||state==='playing'){
      clearPlayback();
      finishAfterPlayback.current=false;
      send({type:'interrupt'});
    }
    pausedRef.current=false;
    elapsedBeforePauseMs.current=0;
    if(socket.current?.readyState===WebSocket.OPEN&&ready.current){
      if(context.current?.state==='suspended')void context.current.resume();
      sendScaleTrigger();
      return;
    }
    pendingScaleTriggerRef.current=true;
    if(socket.current){
      // onclose owns cleanup while an old connection is still draining.
      reconnectOnClose.current=true;
      setState('connecting');
      socket.current.close();
    }else void start(true);
  }

  function pause(){
    if(pausedRef.current||stopping.current||!ready.current)return;
    if(autosaving.current)return;
    pausedRef.current=true;
    const limit=config?.silence_seconds??20;
    elapsedBeforePauseMs.current=dirty.current?Math.max(0,Date.now()-activity.current):0;
    setRemaining(Math.max(0,limit-Math.floor(elapsedBeforePauseMs.current/1000)));
    setCapture(false);
    finishAfterPlayback.current=false;
    if(nodes.current.size||state==='playing'){
      clearPlayback();
      send({type:'interrupt'});
    }
    send({type:'mute'});
    setState('paused');
    setNotice('已暂停收音，点击“继续对话”可接着聊。');
  }

  async function resume(){
    if(!pausedRef.current||resuming.current)return;
    resuming.current=true;
    try{
      const ws=socket.current;
      if(ws?.readyState===WebSocket.OPEN&&context.current){
        if(context.current.state==='suspended')await context.current.resume();
        if(!mounted.current||!pausedRef.current)return;
        if(socket.current===ws&&ws.readyState===WebSocket.OPEN){
          setCapture(true);
          pausedRef.current=false;
          activity.current=Date.now()-elapsedBeforePauseMs.current;
          send({type:'unmute'});
          setState('listening');
          setNotice('已恢复对话，请继续说。');
          return;
        }
      }
      // An expired connection may still be flushing the last ASR segment.
      socket.current=null;
      releaseAudio();
      setState('connecting');
      setNotice('正在恢复本轮对话…');
      for(let attempt=0;attempt<30;attempt++){
        const current=await api<ActiveSession>('robot-voice/session/active',{signal:AbortSignal.timeout(10000)});
        if(!mounted.current||!pausedRef.current)return;
        if(!current.saving){
          if(!current.recording_session_id){
            setLines([]);
            setActiveSessionId(null);
            setStarted(false);
            pausedRef.current=false;
            setState('idle');
            setNotice('本轮对话已结束，可开始新的对话。');
            return;
          }
          setActiveSessionId(current.recording_session_id);
          setLines(current.messages);
          const request=new AbortController();
          recovery.current=request;
          await waitForAnalysis(current.recording_session_id,request.signal);
          if(request.signal.aborted||!mounted.current||!pausedRef.current)return;
          if(document.hidden){
            hidden.current=true;
            pausedRef.current=false;
            setState('ended');
            return;
          }
          pausedRef.current=false;
          await start(true);
          return;
        }
        await new Promise(resolve=>setTimeout(resolve,500));
      }
      throw Error('上一段语音仍在同步。');
    }catch{
      if(mounted.current&&pausedRef.current){
        setState('paused');
        setNotice('暂时未能恢复，请稍后再次点击“继续对话”。');
      }
    }finally{resuming.current=false;}
  }

  function viewReport(sid:number){
    const ws=socket.current;
    socket.current=null;
    ws?.close();
    releaseAudio();
    pausedRef.current=false;
    stopping.current=false;
    setLines([]);
    setStarted(false);
    setCheckpoint(null);
    setAutoResume(false);
    setActiveSessionId(null);
    setSaving('idle');
    setState('idle');
    setLevel(0);
    setError(null);
    setNotice('点击“开始对话”开启新的对话。');
    router.push('/robot-care/report?period=session&session='+sid);
  }

  function finish(){
    if(pausedRef.current)return;
    if(stopping.current)return;
    stopping.current=true;
    ready.current=false;
    releaseAudio();
    setLevel(0);
    setState('ending');
    setSaving('saving');
    setNotice('正在自动保存对话记录…');
    send({type:'finish'});
  }
  function playAudio(event:AudioDelta){
    const ctx=context.current,id=String(event.message_id||'');if(!ctx||blocked.current.has(id)||stopping.current)return;
    const binary=atob(event.audio);if(binary.length%2)throw Error('返回音频格式不正确。');
    const pcm=new DataView(Uint8Array.from(binary,c=>c.charCodeAt(0)).buffer),buffer=ctx.createBuffer(1,binary.length/2,24000);
    const samples=buffer.getChannelData(0);for(let i=0;i<samples.length;i++)samples[i]=pcm.getInt16(i*2,true)/32768;
    const begin=Math.max(ctx.currentTime+.025,nextAudio.current);
    if(begin-ctx.currentTime>30){clearPlayback();send({type:'interrupt'});setState('listening');return;}
    const node=ctx.createBufferSource();node.buffer=buffer;node.connect(ctx.destination);nodes.current.set(node,id);currentAudio.current=id;
    node.onended=()=>{markActivity();nodes.current.delete(node);if(![...nodes.current.values()].includes(id)&&audioDone.current.has(id)){send({type:'playback',state:'completed',message_id:id});if(!stopping.current)setState('listening');}if(finishAfterPlayback.current&&nodes.current.size===0){finishAfterPlayback.current=false;finish();}};
    node.start(begin);nextAudio.current=begin+buffer.duration;setState('playing');send({type:'playback',state:'playing',message_id:id});
  }
  function receive(event:VoiceEvent){
    if((event.type==='records.saved'||event.type==='screening.saved')&&event.recording_session_id){
      setActiveSessionId(event.recording_session_id);
    }
    if(event.type==='status'&&event.in_place){
      if(!stopping.current)beginSave();
      return;
    }
    if(event.type==='save.progress'){
      if(!stopping.current){
        if(!autosaving.current)beginSave();
        if(event.percent===15||event.percent===45||event.percent===80)setNotice('对话已保存，分析结束后将自动恢复收音。');
        setCheckpoint({percent:event.percent,message:event.message});
      }
      return;
    }
    if((event.type==='records.saved'||event.type==='records.pending'||event.type==='records.error')&&event.in_place){
      if(stopping.current)return;
      const saved=event.type==='records.saved';
      if(saved&&event.reconnect){
        reconnectOnClose.current=true;
        reconnectForScale.current=!!event.manual_scale;
        dirty.current=!!event.dirty;
        elapsedBeforePauseMs.current=0;
        setState('connecting');
        setNotice(event.manual_scale?'已自动保存，正在恢复量表问答…':'分析完成，正在恢复语音连接…');
        return;
      }
      autosaving.current=false;
      setSavingActive(false);
      dirty.current=!saved||!!event.dirty;
      elapsedBeforePauseMs.current=0;
      activity.current=Date.now();
      setRemaining(config?.silence_seconds??20);
      setCheckpoint(old=>saved?(old?.percent===100?old:{percent:100,message:'自动保存完成'}):null);
      clearProgress.current=setTimeout(()=>setCheckpoint(null),1200);
      if(!pausedRef.current&&!hidden.current){
        setCapture(true);
        send({type:'unmute'});
        setState('listening');
      }
      if(!pausedRef.current)setNotice(saved?(event.manual_scale?'已自动保存，请听量表问题。':'已自动保存，请继续说话。'):
        event.message||'暂未确认保存，稍后将自动重试。');
      return;
    }
    if((pausedRef.current||hidden.current||autosaving.current)&&
        ['audio.delta','audio.done','dialogue.finished','playback.clear'].includes(event.type))return;
    if(pausedRef.current&&event.type!=='transcript.delta'&&event.type!=='transcript.final')return;
    if(event.type==='dialogue.finished'){
      if(nodes.current.size>0)finishAfterPlayback.current=true;
      else finish();
    }else if(event.type==='session.ready'){
      if(stopping.current)return;
      ready.current=true;
      if(event.recording_session_id)setActiveSessionId(event.recording_session_id);
      activity.current=Date.now()-elapsedBeforePauseMs.current;
      reconnectForScale.current=false;
      if(pendingScaleTriggerRef.current){
        setState('listening');
        sendScaleTrigger();
        return;
      }
      if(document.hidden){hidden.current=true;setCapture(false);send({type:'mute'});}
      else send({type:'unmute'});
      setState('listening');
      setNotice(event.resumed?'已恢复对话，请继续说。':'我在听。想插话时，直接开口就好。');
    }else if(event.type==='transcript.delta'||event.type==='transcript.final'){
      if(event.text.trim())markActivity();
      if(event.role==='user'&&event.type==='transcript.final')speech.current.active=false;
      setLines(old=>{
        const line={...event,final:event.type==='transcript.final'};
        const index=old.findIndex(v=>v.message_id===line.message_id);
        return index<0?[...old,line]:old.map((v,i)=>i===index?line:v);
      });
    }else if(event.type==='audio.delta'){
      markActivity();
      playAudio(event);
    }else if(event.type==='audio.done'){
      audioDone.current.add(event.message_id);
      if(![...nodes.current.values()].includes(event.message_id))send({type:'playback',state:'completed',message_id:event.message_id});
    }else if(event.type==='playback.clear'){
      finishAfterPlayback.current=false;
      clearPlayback();
      if(!stopping.current)setState('listening');
    }else if(event.type==='records.saved'){
      setSaving('saved');
      setNotice(config?.demo_mode?'演示记录已保存。':savedMessage);
    }else if(event.type==='records.pending'||event.type==='records.error'){
      setSaving('pending');
      setNotice('保存尚未确认，请保持网络连接，系统会自动重试。');
      void api<{pending:number}>('robot-voice/retry-records',{method:'POST'}).then(result=>{
        if(mounted.current&&!result.pending){setSaving('saved');setNotice(savedMessage);}
      }).catch(()=>{if(mounted.current)setNotice('保存尚未确认，请检查连接后再继续。');});
    }else if(event.type==='screening.result_failed'||event.type==='screening.save_pending'){
      setNotice(event.message);
    }else if(event.type==='status'){
      if(hidden.current&&event.state==='time_limit')reconnectOnClose.current=true;
      if(['saving','silence_timeout','time_limit'].includes(event.state)){
        stopping.current=true;
        releaseAudio();
        setLevel(0);
        setState('ending');
        setSaving('saving');
      }
      setNotice(event.message);
    }else if(event.type==='error'){
      setError(new Error(event.message||'连接中断，请稍后重试。'));
      setState('error');
      releaseAudio();
    }
  }

  async function start(reconnecting=false){
    if(socket.current||restoring||context.current)return;
    setStarted(true);
    reconnectOnClose.current=false;
    if(!reconnecting){elapsedBeforePauseMs.current=0;dirty.current=true;}
    autosaving.current=false;
    setSavingActive(false);
    setCheckpoint(null);
    releaseAudio();
    setError(null);
    setSaving('idle');
    stopping.current=false;
    blocked.current.clear();
    audioDone.current.clear();
    currentAudio.current='';
    finishAfterPlayback.current=false;
    speech.current={active:false,lastVoice:0,started:0};
    setState('connecting');
    setRemaining(Math.max(0,(config?.silence_seconds??20)-Math.floor(elapsedBeforePauseMs.current/1000)));
    setNotice('正在准备音频环境…');
    try{
      if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia)throw Error('当前页面无法使用麦克风，请使用本机 localhost 页面或 HTTPS。');
      const token=localStorage.getItem('access_token');if(!token)throw Error('请先登录再开始语音。');
      const ctx=new AudioContext({latencyHint:'interactive'});
      context.current=ctx;
      if(ctx.state==='suspended'){
        const gesture=new AbortController();
        audioGesture.current=gesture;
        const unlock=()=>{void ctx.resume().then(()=>gesture.abort()).catch(()=>{});};
        window.addEventListener('pointerdown',unlock,{signal:gesture.signal});
        window.addEventListener('keydown',unlock,{signal:gesture.signal});
        setNotice('如浏览器限制自动播放，请点击页面或按任意键恢复语音。');
        await ctx.resume();
        gesture.abort();
        if(!mounted.current||context.current!==ctx)return;
      }
      setNotice('正在请求麦克风权限；如果浏览器弹窗询问，请选择允许。');
      const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true},video:false});
      if(!mounted.current||context.current!==ctx){stream.getTracks().forEach(track=>track.stop());return;}
      media.current=stream;
      setNotice('麦克风已就绪，正在初始化音频…');
      await ctx.audioWorklet.addModule('/audio/pcm-capture.js');
      if(!mounted.current||context.current!==ctx)return;
      const node=new AudioWorkletNode(ctx,'pcm-capture',{numberOfInputs:1,numberOfOutputs:1,channelCount:1,processorOptions:{vadRms:config?.vad_rms??1480}});capture.current=node;
      const source=ctx.createMediaStreamSource(stream),silent=ctx.createGain();silent.gain.value=0;source.connect(node);node.connect(silent);silent.connect(ctx.destination);
      setNotice('音频已就绪，正在连接语音服务…');
      const ws=new WebSocket(`${location.protocol==='https:'?'wss:':'ws:'}//${location.host}/api/robot-voice/live`);socket.current=ws;
      ws.onopen=()=>{
        if(socket.current!==ws||stopping.current){ws.close();return;}
        ws.send(JSON.stringify({type:'authenticate',token,device_id:'windows_browser',
          speed,
          ...(pendingScaleTriggerRef.current?{trigger_scale_on_ready:true}:{}),
          ...(reconnecting?{remaining_silence_seconds:Math.max(0,(config?.silence_seconds??20)-elapsedBeforePauseMs.current/1000),
            silence_dirty:dirty.current}:{}),
          ...(voice?{voice}:{})}));
        watchdog.current=setInterval(()=>{
          if(!ready.current||pausedRef.current||hidden.current||autosaving.current||stopping.current)return;
          const limit=config?.silence_seconds??20;
          setRemaining(dirty.current?Math.max(0,limit-Math.floor((Date.now()-activity.current)/1000)):limit);
        },250);
      };
      ws.onmessage=e=>{if(socket.current!==ws)return;try{receive(JSON.parse(e.data));}catch{if(pausedRef.current)return;setError(new Error('收到的语音数据无法处理，请重新开始。'));finish();}};
      ws.onerror=()=>{if(socket.current!==ws||pausedRef.current||hidden.current||reconnectOnClose.current)return;setError(new Error('语音连接未能建立，请检查服务状态后重试。'));setState('error');releaseAudio();};
      ws.onclose=()=>{
        if(socket.current!==ws)return;
        socket.current=null;
        releaseAudio();
        setLevel(0);
        autosaving.current=false;
        setSavingActive(false);
        setCheckpoint(null);
        if(pausedRef.current)return;
        if(hidden.current||document.hidden){
          hidden.current=true;
          setState('ended');
          return;
        }
        if(reconnectOnClose.current){
          reconnectOnClose.current=false;
          setAutoResume(true);
          return;
        }
        setState(old=>old==='error'?'error':'ended');
      };
      node.port.onmessage=e=>{
        if(!ready.current||pausedRef.current||hidden.current||autosaving.current||socket.current!==ws)return;
        const now=Date.now();
        if(now-lastMeter.current>100){lastMeter.current=now;setLevel(old=>e.data.speech?Math.min(100,e.data.level*500):old<3?0:old*.35);}
        if(ws.readyState===WebSocket.OPEN){
          if(ws.bufferedAmount>128000){setError(new Error('网络发送拥堵，本次收音已停止。'));finish();return;}
          ws.send(e.data.pcm);
          if(e.data.speech){markActivity();if(!speech.current.active)speech.current.started=now;speech.current.active=true;speech.current.lastVoice=now;}
          if(speech.current.active&&(now-speech.current.lastVoice>2500||now-speech.current.started>30000)){
            send({type:'commit'});speech.current.active=false;
          }
        }
      };
    }catch(e){releaseAudio();setState('error');setError(e instanceof Error?e:new Error('无法打开麦克风。'));}
  }
  const canStart=!started&&activeSessionId===null&&!restoring&&state==='idle'&&saving==='idle'&&!error;
  const disconnected=started&&(state==='ended'||state==='error');
  const active=state==='listening'||state==='playing';
  const paused=state==='paused';
  const canTriggerScale=!!config?.enabled&&!restoring&&!savingActive&&
    state!=='connecting'&&state!=='ending'&&(started||activeSessionId!==null||active||paused);
  const canEnd=!restoring&&!savingActive&&state!=='connecting'&&state!=='ending'&&
    (activeSessionId!==null||lines.length>0||active||paused);
  return <CareShell title="语音陪伴">
    <div className="voice-layout">
      <section className="care-card voice-console">
        <details className="voice-options">
          <summary>音色与语速</summary>
          <label htmlFor="voice-choice">助手音色</label>
          <select id="voice-choice" value={voice} disabled={!canStart} onChange={event=>setVoice(event.target.value)}>
            {config?.voices?.map(option=><option key={option.id} value={option.id}>{option.name}</option>)}
          </select>
          <label htmlFor="voice-speed">语速 · {Number((1+speed/100).toFixed(2))} 倍</label>
          <input id="voice-speed" type="range" min={-50} max={100} step={1} value={speed} disabled={!canStart}
            onChange={event=>setSpeed(Number(event.target.value))}/>
        </details>
        <div className={`voice-orb ${active?'active':''}`} aria-hidden="true">声</div>
        <h2>{savingActive?'对话处理中':names[state]}</h2>
        <p className="voice-notice" role="status">{notice}</p>
        {!savingActive&&(active||paused)&&<>
          <div className="voice-meter" aria-label="麦克风输入强度"><span style={{width:`${level}%`}}/></div>
          <p className="care-meta">静默自动保存倒计时 · {remaining} 秒{paused?'（已暂停）':''}</p>
        </>}
        {checkpoint&&<div className="voice-checkpoint" role="status">
          <span>{checkpoint.message} · {checkpoint.percent}%</span>
          <progress className="voice-save-progress" aria-label="自动保存进度" value={checkpoint.percent} max={100}/>
        </div>}
        {saving!=='idle'&&<progress className="voice-save-progress" aria-label="对话暂存进度" max={100}
          value={saving==='saved'?100:undefined}/>}
        <div className="voice-controls">
          <button className="care-btn" disabled={!canStart||!config?.enabled}
            onClick={()=>void start()}>开始对话</button>
          <button className="care-btn secondary" disabled={(!active&&!paused&&!disconnected)||savingActive}
            onClick={()=>paused?void resume():disconnected?void start(true):pause()}>{paused||disconnected?'继续对话':'暂停对话'}</button>
          <EndConversation disabled={!canEnd} view={viewReport} expectedSid={activeSessionId} isTest={config?.is_test}/>
          <TriggerScaleButton disabled={!canTriggerScale} onClick={triggerScale}/>
        </div>
        {config&&!config.enabled&&<p className="care-notice">{config.message}</p>}
        <ErrorBox error={error}/>
        <p className="care-meta">静默 {config?.silence_seconds??20} 秒或离开语音页时自动暂存；点击“结束对话并查看报告”或“退出登录”后结束本次对话并生成报告。</p>
      </section>
      <section className="care-card voice-transcripts">
        <div className="voice-transcript-heading"><h2>本轮对话</h2></div>
        <div ref={transcriptList} onScroll={trackTranscriptScroll} aria-live="polite" aria-relevant="additions text" className="voice-lines">
          {lines.map(line=><article className={`voice-line ${line.role}`} key={line.message_id} data-testid={`voice-line-${line.message_id}`}>
            <header><strong>{line.role==='user'?'您':'陪伴助手'}</strong>
              <span>{line.interrupted?'已打断':line.final?'':'识别 / 回复中'}</span></header>
            <p>{line.text}</p>{line.occurred_at&&<time>{date(line.occurred_at)}</time>}
          </article>)}
        </div>
      </section>
    </div>
  </CareShell>;
}
