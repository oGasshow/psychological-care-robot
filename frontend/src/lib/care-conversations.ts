import {api} from './care-api';
import type {Page, SessionRecord} from './care-types';

export type ArchivedConversation = SessionRecord & {ordinal:number};

// API cursors follow insertion IDs. Derive display order from the whole snapshot
// so numbering remains chronological even for imports or an older deep link.
export async function conversationIndex(path:string, signal:AbortSignal) {
  const rows:SessionRecord[]=[];
  let cursor:string|null=null;
  do {
    const suffix=cursor?'&cursor='+encodeURIComponent(cursor):'';
    const page:Page<SessionRecord>=await api<Page<SessionRecord>>(path+suffix,{signal});
    rows.push(...page.items);
    cursor=page.next_cursor;
  } while(cursor);
  rows.sort((a,b)=>a.started_at.localeCompare(b.started_at)||a.recording_session_id-b.recording_session_id);
  const closed=rows.filter(row=>row.state==='closed');
  const archives=closed.filter(row=>row.is_complete).map((row,i)=>({...row,ordinal:i+1})).reverse();
  const open=rows.filter(row=>row.state==='open'&&row.external_session_id.startsWith('voice_')).at(-1);
  return {archives, open, incomplete:closed.filter(row=>!row.is_complete).reverse()};
}

export function preferredConversation(rows:ArchivedConversation[], requested:string|null) {
  const match=requested&&/^[1-9]\d*$/.test(requested)
    ?rows.find(row=>String(row.recording_session_id)===requested):undefined;
  return match??rows[0];
}

const beijing = new Intl.DateTimeFormat('sv-SE',{
  timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',
  hour:'2-digit',minute:'2-digit',hourCycle:'h23',
});

export function conversationTime(value:string|null) {
  if(!value)return '时间未确认';
  const time=new Date(value);
  if(!Number.isFinite(time.getTime()))return '时间未确认';
  return beijing.format(time);
}

export function conversationLabel(row:ArchivedConversation) {
  const start=conversationTime(row.started_at);
  const end=conversationTime(row.ended_at);
  const until=start.slice(0,10)===end.slice(0,10)?end.slice(11):end;
  return '第 '+row.ordinal+' 次对话 · '+start+' 至 '+until+(row.is_test?'（演示记录）':'');
}
