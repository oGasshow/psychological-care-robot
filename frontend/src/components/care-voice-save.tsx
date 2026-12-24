'use client';
import {useSyncExternalStore} from 'react';

// The outgoing page releases its microphone immediately. Only the save receipt
// travels across routes, never transcripts, credentials or microphone handles.
const listeners=new Set<()=>void>();
let percent:number|null=null;
let generation=0;
let pending=Promise.resolve();
function subscribe(listener:()=>void){
  listeners.add(listener);
  return ()=>{listeners.delete(listener);};
}
function publish(value:number|null){
  percent=value;
  for(const notify of listeners)notify();
}

export function waitForVoiceSave(){return pending;}

export function saveOnNavigation(ws:WebSocket){
  const id=++generation;
  const update=(value:number|null)=>{if(id===generation)publish(value);};
  update(0);
  pending=new Promise<void>(resolve=>{
    let done=false;
    const started=Date.now();
    const stage=setTimeout(()=>update(65),420);
    const timeout=setTimeout(()=>finish(false),45000);
    function finish(ok:boolean){
      if(done)return;
      done=true;
      clearTimeout(timeout);
      clearTimeout(stage);
      ws.onmessage=null;
      ws.onclose=null;
      ws.close();
      resolve();
      setTimeout(()=>{
        update(ok?100:-1);
        setTimeout(()=>update(null),ok?1200:4500);
      },Math.max(0,900-(Date.now()-started)));
    }
    ws.onmessage=event=>{
      try{
        const data=JSON.parse(event.data);
        if(data.in_place)return;
        if(data.type==='records.saved')finish(true);
        if(data.type==='records.error'||data.type==='records.pending')finish(false);
      }catch{finish(false);}
    };
    ws.onerror=()=>finish(false);
    ws.onclose=()=>finish(false);
    ws.send(JSON.stringify({type:'finish'}));
    setTimeout(()=>{if(!done)update(20);},130);
  });
}

export function VoiceSaveBanner(){
  const value=useSyncExternalStore(subscribe,()=>percent,()=>null);
  if(value===null)return null;
  return <div className="voice-save-banner care-no-print" role="status">
    {value<0?'暂未确认对话保存，请返回语音陪伴查看。':<>
      <span>{value===100?'对话已自动保存':'正在自动保存当前对话…'} {value}%</span>
      <progress className="voice-save-progress" aria-label="当前对话自动保存进度" value={value} max={100}/>
    </>}
  </div>;
}
