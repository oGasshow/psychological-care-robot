'use client';
import type {Page,MessageRecord,EffectiveMessage,SessionSummary,AnalysisEntry,AnalysisReference,AnalysisPage,ExcludedRecord,SupportPolicy,DeliveryReceipt} from '@/lib/care-types';

import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { useCallback, useEffect, useState } from 'react';
import CareShell, { ErrorBox } from '@/components/care-shell';
import DeleteSessionButton from '@/components/care-delete-session';
import DangerNotice from '@/components/care-danger-notice';
import { api, date, insights, label, list, playbackLabel } from '@/lib/care-api';

function Correction({ message, onSaved }: { message: MessageRecord; onSaved: () => void }) {
  const [open, setOpen] = useState(false);
  const [effective, setEffective] = useState<EffectiveMessage | null>(null);
  const [content, setContent] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  async function read() {
    setBusy(true); setError(null);
    try { const data = await insights<EffectiveMessage>(`messages/${message.record_id}/effective`); setEffective(data); setContent(data.effective_content); setOpen(true); } catch(e) { setError(e); } finally { setBusy(false); }
  }
  async function save() {
    if (!effective || !content.trim()) return;
    setBusy(true); setError(null);
    try {
      await insights(`messages/${message.record_id}/corrections`, { method:'POST', body:JSON.stringify({ request_id:`web_${crypto.randomUUID()}`, base_revision:effective.input_revision, content }) });
      await read(); onSaved();
    } catch(e) { setError(e); } finally { setBusy(false); }
  }
  return <><button className="care-btn secondary" disabled={busy} onClick={read}>查看有效稿 / 更正转录</button><ErrorBox error={error}/>{open && effective && <div className="care-correction"><h3>原始转录 / 更正稿</h3><p className="care-meta">原记录 #{message.record_id} · 当前输入 revision {effective.input_revision} · 更正时间 {date(effective.corrected_at)}</p><p>原始转录（保持不变）</p><div className="care-text" data-testid={`original-${message.record_id}`}>{effective.original_content}</div><p>生效更正稿</p><div className="care-text" data-testid={`effective-${message.record_id}`}>{effective.effective_content}</div><label htmlFor={`correction-${message.record_id}`}>新的更正文字</label><textarea id={`correction-${message.record_id}`} value={content} maxLength={8000} onChange={e => setContent(e.target.value)}/><p className="care-meta">提交将递增输入版本，使旧分析及策略过期，并排入新的分析任务。</p><div className="care-actions"><button className="care-btn" disabled={busy || !content.trim()} onClick={save}>提交更正</button><button className="care-btn secondary" onClick={() => setOpen(false)}>收起</button></div></div>}</>;
}

export default function SessionPage() {
  const { id } = useParams<{id:string}>();
  const router = useRouter();
  const [items,setItems] = useState<MessageRecord[]>([]);
  const [summary,setSummary] = useState<SessionSummary | null>(null);
  const [analyses,setAnalyses] = useState<AnalysisEntry[]>([]);
  const [excluded,setExcluded] = useState<ExcludedRecord[]>([]);
  const [cursor,setCursor] = useState<string | null>(null);
  const [analysisCursor,setAnalysisCursor] = useState<string | null>(null);
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState<unknown>(null);
  const load = useCallback(async (next?:string) => {
    setBusy(true); setError(null);
    try {
      const [page,s,a] = await Promise.all([api<Page<MessageRecord>>(`robot-records/sessions/${id}/messages?limit=50${next ? `&cursor=${encodeURIComponent(next)}` : ''}`), insights<SessionSummary>(`sessions/${id}/summary`), insights<AnalysisPage>(`sessions/${id}/analyses?limit=50`)]);
      setItems(old => next ? [...old,...list(page.items)] : list(page.items)); setCursor(page.next_cursor); setSummary(s); setAnalyses(list(a.items)); setExcluded(list(a.excluded_records)); setAnalysisCursor(a.next_cursor);
    } catch(e) { setError(e); } finally {setBusy(false);}
  }, [id]);
  useEffect(() => { const timer = window.setTimeout(() => { void load(); }, 0); return () => window.clearTimeout(timer); }, [load]);
  const pendingAnalysis=Number(summary?.analysis_counts?.pending||0)+Number(summary?.analysis_counts?.running||0)+Number(summary?.analysis_counts?.retry_wait||0);
  useEffect(()=>{
    if(!pendingAnalysis)return;
    let active=true;
    const timer=window.setInterval(()=>{void Promise.all([insights<SessionSummary>(`sessions/${id}/summary`),insights<AnalysisPage>(`sessions/${id}/analyses?limit=50`)]).then(([s,a])=>{
      if(!active)return;setSummary(s);setAnalyses(old=>{const merged=new Map(old.map(v=>[v.task_id,v]));for(const row of list(a.items))merged.set(row.task_id,row);return [...merged.values()].sort((x,y)=>x.task_id-y.task_id);});
    }).catch(e=>{if(active)setError(e);});},3000);
    return()=>{active=false;window.clearInterval(timer);};
  },[id,pendingAnalysis]);
  async function moreAnalyses() {
    if (!analysisCursor) return;
    setBusy(true); setError(null);
    try {const a=await insights<AnalysisPage>(`sessions/${id}/analyses?limit=50&cursor=${encodeURIComponent(analysisCursor)}`); setAnalyses(old=>[...old,...list(a.items)]); setAnalysisCursor(a.next_cursor);} catch(e){setError(e);} finally{setBusy(false);}
  }
  async function analyze(recordId:number) {
    setBusy(true); setError(null);
    try {await insights('analysis-jobs',{method:'POST',body:JSON.stringify({record_id:recordId})}); await load();} catch(e) {setError(e);} finally {setBusy(false);}
  }
  return <CareShell title={`陪伴会话 #${id}`} subtitle="发生时间与分析时间分别呈现；播放中断或未知不代表完整听到。">
    <div className="care-actions"><Link className="care-btn secondary" href="/robot-care">返回历史</Link><button className="care-btn secondary" disabled={busy} onClick={()=>load()}>刷新记录与分析</button>{summary?.state==='closed'&&summary.is_complete&&<Link className="care-btn" href={`/robot-care/report?session=${id}`}>生成本会话报告</Link>}{summary?.state==='closed' && <DeleteSessionButton id={id} onDeleted={()=>router.replace('/robot-care')}/>} {busy && <span role="status">正在读取…</span>}</div><ErrorBox error={error}/>
    {summary?.state==='open'&&<p className="care-notice" role="status">当前对话尚未结束，点击语音页的“结束对话并查看报告”或“退出登录”后归档并生成报告。</p>}
    {summary && <section className="care-card" data-testid="session-summary"><h2>会话摘要</h2><DangerNotice data={summary.danger_notice}/><span className="care-badge">{label(summary.state)}</span><span className="care-badge">{summary.is_complete ? '记录已收齐' : '尚未收齐，摘要不完整'}</span><div className="care-grid">{['positive','neutral','negative'].map(k=><div className="care-stat" key={k}>{label(k)}用户记录<strong>{summary.emotion_counts?.[k] ?? 0}</strong></div>)}</div><p>独立状态：{Object.entries(summary.analysis_counts || {}).map(([k,v])=><span className="care-badge" key={k}>{label(k)} {String(v)}</span>)}</p><p className="care-meta">数据截至 {date(summary.data_as_of)}。计数只取当前输入版本的有效分类，不将未知或失败补为中性。</p></section>}
    <section className="care-card"><h2>原始对话记录</h2><p className="care-meta">每条用户发言分别显示表达情绪，标签随后台分析结果更新。陪伴回复不计入用户情绪统计。</p>{items.map(m=><article className="care-message" key={m.record_id} data-testid={`message-${m.record_id}`}><header><strong>#{m.sequence_no} · {m.role === 'user' ? '用户' : '陪伴回复'}</strong><span className="care-badge">{label(m.text_status)}</span><span className="care-badge">{playbackLabel(m.playback_status)}</span>{m.role==='user'&&<EmotionBadge message={m} analysis={list(summary?.source_references).find(a=>a.record_id===m.record_id)}/>} {m.role==='user'&&list(summary?.danger_notice?.sources).some(s=>s.record_id===m.record_id)&&<span className="care-badge negative" role="alert" data-testid={`danger-${m.record_id}`}>重要风险提示：明确危险表达 · 需人工关注</span>}{m.is_test && <span className="care-badge test">模拟数据演示</span>}</header><p className="care-meta">原始发生：{date(m.occurred_at)} · 记录 ID {m.record_id} · 轮次 {m.turn_id || '未提供'}</p><div className="care-text">{m.content || '（空文本）'}</div>{m.role==='user' && m.text_status==='completed' && <><Correction message={m} onSaved={()=>load()}/><button style={{marginLeft:12}} className="care-btn secondary" disabled={busy} onClick={()=>analyze(m.record_id)}>触发 / 查询分析任务</button></>}</article>)}{!items.length&&!busy&&<p className="care-empty">暂无已保存记录。</p>}{cursor&&<div className="care-actions"><button className="care-btn secondary" disabled={busy} onClick={()=>load(cursor)}>加载下一页对话</button></div>}</section>
    <section className="care-card"><h2>分析结果与来源版本</h2><div className="care-table-wrap"><table><thead><tr><th>来源记录 / revision</th><th>状态 / 情绪</th><th>规则与配置</th><th>安全信号 / 策略</th></tr></thead><tbody>{analyses.map((entry,i)=>{const a=entry.result||entry; return <tr key={entry.task_id || entry.job_id || i}><td>#{entry.target_record_id || a.target_record_id}<br/>revision {entry.input_revision ?? a.input_revision}<br/><span className="care-meta">分析于 {date(a.analyzed_at)}</span></td><td><span className="care-badge">{label(entry.status || a.classification_status)}</span>{a.emotion_label && <span className={`care-badge ${a.emotion_label}`}>{label(a.emotion_label)}</span>}{a.classification_status==='unable_to_determine'&&<span>无法判断</span>}{(a.is_current===false || entry.is_current===false)&&<p>已过期，不计统计</p>}<p className="care-meta">{a.reason_code || entry.error_code || ''}</p></td><td>{a.engine_kind || entry.engine_kind} / {a.engine_version || entry.engine_version}<br/>{a.config_version || entry.config_version}<p className="care-meta">规则：{list(a.matched_rule_ids).length ? list(a.matched_rule_ids).join(', ') : '无 / 未分析'}</p></td><td>{label(a.safety_signal)}{a.support_policy_id && <Policy policyId={a.support_policy_id}/>}</td></tr>;})}</tbody></table></div>{!analyses.length&&<p className="care-empty">尚无分析任务；等待 worker 扫描或手动触发。</p>}{analysisCursor&&<button className="care-btn secondary" disabled={busy} onClick={moreAnalyses}>加载下一页分析</button>}{excluded.length>0&&<details><summary>排除记录与原因（{excluded.length}）</summary>{excluded.map((e,i)=><p key={i}>记录 #{e.record_id || e.target_record_id}：{e.reason_code || e.exclusion_reason}</p>)}</details>}</section>
  </CareShell>;
}

function EmotionBadge({message,analysis}:{message:MessageRecord;analysis?:AnalysisReference}){
  const emotion=analysis?.classification_status==='classified'?analysis.emotion_label:null;
  const text=message.text_status!=='completed'?'未完成，不分类':emotion?`表达情绪：${label(emotion)}`:analysis?.classification_status==='unable_to_determine'?'表达情绪：无法判断':analysis?.analysis_state==='failed'?'表达情绪：分析失败':analysis?.analysis_state==='running'?'表达情绪：分析中':analysis?.analysis_state==='retry_wait'?'表达情绪：等待重试':'表达情绪：待分析';
  return <span data-testid={`emotion-${message.record_id}`} className={`care-badge ${emotion||''}`}>{text}</span>;
}

function Policy({policyId}:{policyId:number}) {
  const [policy,setPolicy]=useState<SupportPolicy|null>(null); const [error,setError]=useState<unknown>(null); const [receipt,setReceipt]=useState<DeliveryReceipt|null>(null);
  async function read(){try{setPolicy(await insights<SupportPolicy>(`policies/${policyId}`));}catch(e){setError(e);}}
  async function simulate(){try{setReceipt(await insights<DeliveryReceipt>('strategy-deliveries/simulate',{method:'POST',body:JSON.stringify({policy_id:policyId,request_id:`web_${crypto.randomUUID()}`})}));}catch(e){setError(e);}}
  return <><p><button className="care-btn secondary" onClick={read}>查看策略 #{policyId}</button></p><ErrorBox error={error}/>{policy&&<><p className="care-text">{policy.content || policy.text || policy.support_text || policy.response_text}</p><p className="care-meta">模板 {policy.template_version} · {policy.policy_kind} · 审核 {policy.review_state} · 真实接收未连接</p>{policy.simulator_enabled && <button className="care-btn secondary" onClick={simulate}>交本地模拟器核对</button>}</>}{receipt&&<p>{label(receipt.delivery_status)} · consumer_kind={receipt.consumer_kind} · 真实生效未连接</p>}</>;
}
