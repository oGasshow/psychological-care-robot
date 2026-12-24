'use client';
import type { SessionRecord } from '@/lib/care-types';
import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';
import CareShell, { ErrorBox } from '@/components/care-shell';
import DeleteSessionButton from '@/components/care-delete-session';
import { conversationIndex, conversationTime, type ArchivedConversation } from '@/lib/care-conversations';

export default function HistoryPage() {
  const [items,setItems]=useState<ArchivedConversation[]>([]);
  const [active,setActive]=useState<SessionRecord>();
  const [incomplete,setIncomplete]=useState<SessionRecord[]>([]);
  const [shown,setShown]=useState(50);
  const [busy,setBusy]=useState(true);
  const [error,setError]=useState<unknown>(null);
  const [notice,setNotice]=useState('');
  const request=useRef<AbortController|null>(null);
  const load=useCallback(async()=>{
    request.current?.abort();
    const current=new AbortController();
    request.current=current;
    setBusy(true);
    setError(null);
    try {
      const index=await conversationIndex('robot-records/sessions?limit=100',current.signal);
      if(current.signal.aborted)return;
      setItems(index.archives);
      setActive(index.open);
      setIncomplete(index.incomplete);
    }catch(e){if(!current.signal.aborted)setError(e);}
    finally{if(!current.signal.aborted)setBusy(false);}
  },[]);
  useEffect(()=>{
    const timer=window.setTimeout(()=>void load(),0);
    return ()=>{window.clearTimeout(timer);request.current?.abort();};
  },[load]);
  function removed(){
    setNotice('已删除所选对话。');
    void load();
  }
  return <CareShell title="我的对话" subtitle="本轮语音可以多次暂存，结束对话或退出登录后归档为一段完整对话。">
    <div className="care-workspace-toolbar">
      {!active&&<Link className="care-btn" href="/robot-care/voice">进入语音陪伴</Link>}
      <button className="care-btn secondary" disabled={busy} onClick={() => load()}>刷新记录</button>
      {busy && <span role="status">正在读取对话…</span>}
    </div>
    <ErrorBox error={error}/>
    {notice && <p role="status" className="care-notice">{notice}</p>}
    {active&&<section className="care-card care-notice" data-testid="open-conversation">
      <h2>当前登录对话进行中（已暂存 {active.received_record_count} 条记录）</h2>
      <p>本轮可多次暂存，点击语音页的“结束对话并查看报告”或右上角的“退出登录”后归档并生成报告。</p>
      <div className="care-actions">
        <Link className="care-btn" href="/robot-care/voice">继续语音陪伴</Link>
        <Link className="care-btn secondary" href={'/robot-care/sessions/'+active.recording_session_id}>查看已暂存原话</Link>
      </div>
    </section>}
    <h2>已归档对话</h2>
    <div className="care-session-grid" data-testid="history-list" aria-label="我的对话列表" aria-busy={busy}>
      {!busy && !items.length && !error && !active && !incomplete.length && <section className="care-card care-workspace-empty">
        <h2>从第一次对话开始</h2>
        <p>和语音助手聊聊近况，结束对话或退出登录后可以在这里查看完整对话。</p>
        <Link className="care-btn" href="/robot-care/voice">开始第一次对话</Link>
      </section>}
      {!busy&&active&&!items.length&&<p>暂无已归档的完整对话。</p>}
      {items.slice(0,shown).map(s => <article className="care-card care-session-card" key={s.recording_session_id}>
        <div className="care-session-heading"><span className="care-session-icon" aria-hidden="true"><svg width="23" height="23" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><path d="M20 11.5a8 8 0 0 1-8 8 9 9 0 0 1-4-.9L4 20l1.4-4a8 8 0 1 1 14.6-4.5Z"/><path d="M8 10h8M8 14h5"/></svg></span><span className="care-badge">已归档</span></div>
        <h2>第 {s.ordinal} 次对话</h2>
        {s.is_test&&<span className="care-badge test">模拟数据演示</span>}
        <dl className="care-session-facts">
          <div><dt>开始时间</dt><dd>{conversationTime(s.started_at)}</dd></div>
          <div><dt>结束时间</dt><dd>{conversationTime(s.ended_at)}</dd></div>
          <div><dt>对话记录条数</dt><dd>{s.received_record_count} 条</dd></div>
        </dl>
        <div className="care-actions">
          <Link className="care-btn secondary" href={'/robot-care/sessions/'+s.recording_session_id}>查看对话与摘要</Link>
          <DeleteSessionButton id={s.recording_session_id} startedAt={s.started_at} onDeleted={removed}/>
        </div>
      </article>)}
    </div>
    {items.length>shown&&<button className="care-btn secondary" onClick={()=>setShown(n=>n+50)}>加载下一页</button>}
    {incomplete.length>0&&<section className="care-card">
      <h2>已结段，记录待收齐</h2>
      {incomplete.map(s=><p key={s.recording_session_id}>
        <Link href={'/robot-care/sessions/'+s.recording_session_id}>{conversationTime(s.started_at)} · 查看已保存记录</Link>
      </p>)}
    </section>}
  </CareShell>;
}
