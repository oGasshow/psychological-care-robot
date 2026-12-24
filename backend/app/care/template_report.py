"""Read-only, source-bound data for the nine-part user PDF report."""
from datetime import timedelta,timezone
from hashlib import sha256
import json,re
from ..models import User
from ..robot_records import RecordMessage,RecordSession,owned,summary,now
from ..voice.screening import ITEMS,OPTIONS
from .service import CareError,effective,exclusion
from .reports import trends_data
from .report_facts import dt,stamp
from .composite_score import for_sessions
from .safety_notice import dialogue_danger_notice
from .report_context import own_clauses

VERSION='user-report-template-20261123-v2'
BJ=timezone(timedelta(hours=8))
PERIODS={'session':'本次对话','three_days':'近72小时','week':'近168小时'}
VALUES={'negative':0,'neutral':50,'positive':100}
DOMAINS={
    'emotion_life':('情绪与生活状态',r'心情|情绪|压力|烦|难过|开心|高兴|低落|生活|孤独|盼头|家人|朋友|散步|疲倦|疲惫|精力|力气'),
    'sleep_interest':('睡眠／兴趣变化',r'睡|失眠|早醒|兴趣|兴致|乐趣|喜欢|爱好|提不起'),
    'daily_function':('日常功能影响',r'工作|学习|上课|作业|上班|请假|迟到|照顾|自理|做饭|洗漱|家务|无法出门|不能出门|社交'),
}
# The section and PHQ item travel with the matcher. Only the public flag and
# record IDs leave this module, never the internal evidence or safety excerpts.
SIGNALS=[
    ('sleep','睡眠困扰','sleep_interest',3,
     r'睡不着|失眠|早醒|睡(?:得)?不(?:太|大|怎么|够|踏实|安稳)?好|睡(?:得)?不(?:踏实|安稳|醒)|'
     r'睡眠(?:不好|不佳|很差|差|不足|中断|质量差|困扰)|难(?:以)?入睡|入睡困难|很难睡着|'
     r'翻来覆去.{0,6}睡|(?:半夜|夜里)(?:总|老|经常|容易)?醒'),
    ('interest','兴趣下降','sleep_interest',1,
     r'提不起(?:什么)?(?:兴趣|兴致|劲)|没(?:有|什么)?(?:兴趣|兴致|乐趣)|缺(?:少|乏)(?:兴趣|乐趣)|'
     r'什么都不想(?:做|干)|做什么都没(?:意思|劲)|觉得没(?:什么)?意思'),
    ('fatigue','疲倦无力','emotion_life',4,
     r'总是很累|浑身没劲|一点力气也没有|(?:经常|一直|最近|特别|好|很|太)(?:疲倦|疲惫|乏力)|'
     r'(?:感觉|觉得|特别|一直|总是)很累|(?:没什么|没有|没)(?:力气|精力)|缺乏精力|精疲力竭|筋疲力尽'),
    ('fluctuation','情绪波动','emotion_life',None,
     r'情绪起伏(?:很大|大)|情绪(?:反复)?波动|情绪忽好忽坏|情绪(?:不稳定?|失控|崩溃|上来)|'
     r'控制不住.{0,6}(?:脾气|情绪|发脾气|想哭)|心里堵得慌|喘不过气'),
    ('self_criticism','自我否定','emotion_life',6,
     r'觉得自己(?:很)?没用|觉得自己一无是处|(?:我|自己)(?:很|真|太)没用|什么都做不好|自责|'
     r'责怪自己|否定自己|讨厌自己|看不起自己|觉得自己(?:很差|很糟糕|让人失望)'),
    ('withdrawal','社交退缩','daily_function',None,
     r'不想和.{0,4}(?:来往|沟通|交流|说话)|不愿和.{0,4}(?:交流|来往|沟通)|(?:刻意)?回避社交|'
     r'不想(?:参加.{0,6}活动|出门见人)|(?:只想|就想)一个人待着|(?:大家|同学)都?孤立我|被.{0,4}孤立'),
]
NEGATED=re.compile(r'没有(?!兴趣|兴致|乐趣|力气|精力)|并不|并非|从未|不再|不是|否认|(?:不|没|无)\s*$')


def _signal_match(pattern,clause):
    if re.search(r'以前|曾经|去年|之前',clause) and not re.search(r'现在仍|最近仍|现在还',clause):
        return None
    for match in re.finditer(pattern,clause):
        # “没有兴趣” is a symptom, but “没有兴趣下降” denies the symptom.
        if re.match(r'没(?:有)?(?:兴趣下降|精力不足|力气不足)',clause[match.start():]):
            continue
        prefix=clause[max(0,match.start()-8):match.start()]
        if not NEGATED.search(prefix):
            return match
    return None


def risk_signals(phq,sentences,danger):
    signals=[]
    evidence={key:[] for key in DOMAINS}
    for key,label,domain,item,pattern in SIGNALS:
        refs=set()
        latest=None
        for index,(message,clause) in enumerate(sentences):
            match=_signal_match(pattern,clause)
            if match:
                refs.add(message['record_id'])
                latest=(index,match.span())
        answer=phq.get(item,0) if item else 0
        if latest or answer>0:
            evidence[domain].append((latest,item,answer))
        signals.append(dict(key=key,label=label,confirmed=bool(refs) or answer>0,source_record_ids=sorted(refs)))
    signals.append(dict(key='safety',label='自伤相关表达（需单独核实）',
        confirmed=bool(danger['count']) or phq.get(9,0)>0,source_record_ids=[s['record_id'] for s in danger['sources']]))
    return signals,evidence


def _excerpts(clause,spans):
    # Keep the actual supporting words visible even in a long, unpunctuated turn.
    end=-1
    for offset,stop in sorted(spans):
        if stop<=end:continue
        start=max(0,offset-60) if len(clause)>110 else 0
        end=start+110
        text=('…' if start else '')+clause[start:end]+('…' if len(clause)>end else '')
        yield '用户自述：“'+text+'”'


PHQ_FALLBACK={
    'emotion_life':((2,'低落或缺少盼头'),),
    'sleep_interest':((3,'睡眠相关困扰'),(1,'兴趣或乐趣降低')),
}


def dialogue_sections(sentences,phq,evidence):
    sections={}
    for domain,(title,pattern) in DOMAINS.items():
        selected={}
        answers=[]
        for hit,item,value in evidence[domain]:
            if hit is not None:
                index,span=hit
                # Multiple signals may be supported by a single clause.
                selected.setdefault(index,[]).append(span)
            else:
                answers.append(f'{ITEMS["PHQ-9"][item-1]}（{OPTIONS[value]}）')
        # Keep up to two quotes for general context, without dropping evidence
        # when three different checked signals belong to the same section.
        for index in reversed(range(len(sentences))):
            if len(selected)>=2:break
            if index not in selected and re.search(pattern,sentences[index][1]):
                selected[index]=[(0,0)]
        quotes=[]
        refs=[]
        for index in sorted(selected):
            message,clause=sentences[index]
            refs.append(message['record_id'])
            quotes.extend(_excerpts(clause,selected[index]))
        parts=quotes.copy()
        if answers:
            parts.append('已确认问答：'+'、'.join(answers))
        if not parts:
            # Preserve the previous neutral and low-mood fallback when there
            # is no quoted material or positive screening evidence.
            items=PHQ_FALLBACK.get(domain,())
            readings=[f'{label}：近两周自述“{OPTIONS[phq[i]]}”' for i,label in items if i in phq]
            if readings:parts.append('；'.join(readings)+'。依据为本范围内已确认问答。')
        sections[domain]=dict(title=title,status='recorded' if quotes else 'confirmed_answers' if parts else 'not_mentioned',
            text='；'.join(parts) if parts else '本报告范围内未提供足够相关信息。',
            source_record_ids=list(dict.fromkeys(refs)))
    return sections


def emotion_chart(data,messages,period,start,end,sessions=None):
    groups=[g for g in data['emotion_groups'] if g['points']]
    latest=max(groups,key=lambda g:max(p['occurred_at'] for p in g['points']),default=None)
    valid={p['record_id']:p for p in latest['points']} if latest else {}
    if period=='session':
        points=[dict(key=str(i),label=str(i),occurred_at=m['occurred_at'],
            score=VALUES[valid[m['record_id']]['emotion_label']] if m['record_id'] in valid else None,
            count=int(m['record_id'] in valid)) for i,m in enumerate(messages,1)]
        axis='用户发言顺序'
    else:
        points=[]
        ordered=sorted(sessions or [],key=lambda s:(s.started_at,s.id))
        record_sessions={m['record_id']:m['recording_session_id'] for m in messages}
        for i,session in enumerate(ordered,1):
            values=[VALUES[p['emotion_label']] for rid,p in valid.items() if record_sessions.get(rid)==session.id]
            points.append(dict(key=str(session.id),label=str(i),session_id=session.id,occurred_at=session.started_at,
                ended_at=session.ended_at,score=round(sum(values)/len(values),1) if values else None,count=len(values)))
        axis='会话段（按开始时间排列）'
    return dict(mode='conversation' if period=='session' else 'sessions',x_label=axis,points=points,
        valid_count=sum(p['count'] for p in points),excluded_engine_groups=max(0,len(groups)-1),
        engine_kind=latest['engine_kind'] if latest else None,engine_version=latest['engine_version'] if latest else None,
        status='available' if any(p['score'] is not None for p in points) else 'no_valid_classification')


def read_template_report(db,uid,sid,period='session',*,as_of=None):
    if period not in PERIODS:raise CareError(422,'validation_error')
    anchor=owned(db,sid,uid)
    if not summary(db,anchor)['is_complete']:raise CareError(409,'report_session_incomplete')
    generated=as_of or now()
    if period=='session':
        sessions=[anchor];start,end=anchor.started_at,anchor.ended_at
        data=trends_data(db,uid,selected=[sid],include_assessments=False)
    else:
        start=stamp(dt(generated)-timedelta(hours=72 if period=='three_days' else 168));end=generated
        candidates=db.query(RecordSession).filter(
            RecordSession.user_id==uid,RecordSession.is_test==anchor.is_test,RecordSession.state=='closed',
            RecordSession.started_at>=start,RecordSession.started_at<end,RecordSession.ended_at<=end).order_by(RecordSession.started_at,RecordSession.id).all()
        sessions=[s for s in candidates if summary(db,s)['is_complete']]
        data=trends_data(db,uid,selected=[s.id for s in sessions],time_from=start,time_to=end,include_assessments=False)
    return _build_template_report(db,uid,period,generated,sessions,data,start,end,is_test=bool(anchor.is_test))


def read_template_range_report(db,uid,period,*,is_test=False,as_of=None):
    if period not in ('three_days','week'):raise CareError(422,'validation_error')
    generated=as_of or now()
    start=stamp(dt(generated)-timedelta(hours=72 if period=='three_days' else 168));end=generated
    candidates=db.query(RecordSession).filter(
        RecordSession.user_id==uid,RecordSession.is_test==is_test,RecordSession.state=='closed',
        RecordSession.started_at>=start,RecordSession.started_at<=end,RecordSession.ended_at<=end
    ).order_by(RecordSession.started_at,RecordSession.id).all()
    sessions=[s for s in candidates if summary(db,s)['is_complete']]
    # This endpoint uses a closed time interval; the legacy reader retains its
    # existing half-open query behavior for old callers.
    data=trends_data(db,uid,selected=[s.id for s in sessions],time_from=start,
        time_to=stamp(dt(end)+timedelta(microseconds=1)),include_assessments=False)
    return _build_template_report(db,uid,period,generated,sessions,data,start,end,is_test=is_test)


def _session_scale_hint(db, uid, session):
    from ..voice.collection_plan import CollectionPlan, key
    from ..voice.collection_sources import answer_records
    from ..voice.screening import CollectionTrace

    trace = db.get(CollectionTrace, session.id)
    urgent = trace and trace.owner == uid and trace.payload.get('stage') == 'urgent'
    plan = db.get(CollectionPlan, key(uid, session.is_test))
    count = 0
    if plan and plan.owner == uid:
        for answer in plan.payload.get('answers', {}).values():
            if not answer or not answer.get('evidence_ids'):
                continue
            records, valid = answer_records(db, uid, session.is_test, answer)
            if valid and records:
                count += 1
    reason = '本次对话优先提供安全关怀，已暂停量表采集' if urgent else '本次对话未新增可确认的量表作答'
    if count:
        return f'{reason}；当前账号跨会话任务已累计保存 {count} 项作答，切换“近三天”或“近七天”可查看累计量表评分。'
    return reason + '。' if urgent else None


def _build_template_report(db,uid,period,generated,sessions,data,start,end,*,is_test):
    rows=data.pop('records')
    if period == 'session':
        rows.sort(key=lambda row: row.sequence_no)
    messages=[dict(role=r.role,text_status=r.text_status,occurred_at=r.occurred_at,**effective(db,r)) for r in rows if not exclusion(r)]
    combined=for_sessions(db,uid,[s.id for s in sessions],allowed_record_ids={r.id for r in rows},
                          include_session_answers=period == 'session')
    confirmed=combined.pop('confirmed_items',[]);instruments=combined.pop('instruments',[])
    danger=dialogue_danger_notice(db,rows)
    sentences=list(own_clauses(messages,{s['record_id'] for s in danger['sources']}))
    # Only sections 03/04 inherit prior answers. Narrative, safety and emotion
    # evidence must remain local to this conversation.
    local_items=combined.pop('anchor_items',confirmed)
    phq={a['item']:a['value'] for a in local_items if a['scale_id']=='PHQ-9'}
    signals,evidence=risk_signals(phq,sentences,danger)
    sections=dialogue_sections(sentences,phq,evidence)
    support=any(s['key']=='safety' and s['confirmed'] for s in signals)
    transcript_rows=[r for r in rows if r.role=='user']
    transcription=('completed' if transcript_rows and all(r.text_status=='completed' and r.content.strip() for r in transcript_rows)
        else 'failed' if transcript_rows and all(r.text_status=='failed' for r in transcript_rows) else 'needs_review')
    elapsed=0
    for s in sessions:
        a,b=dt(s.started_at),dt(s.ended_at)
        if period!='session':a=max(a,dt(start));b=min(b,dt(end))
        elapsed+=max(0,(b-a).total_seconds())
    overview=(f'本报告纳入 {len(sessions)} 段已结束的完整对话、{len(messages)} 条有效用户发言。' if sessions
        else '本报告范围暂无符合条件的已结束完整对话。')
    if period == 'session':
        overview = f'本报告纳入 1 次完整对话段，共 {len(messages)} 条有效用户发言。'
    from ..user_profiles import report_profile
    chart=emotion_chart(data,messages,period,start,end,sessions)
    from .report_advice import advice
    suggestions=advice(combined,signals,chart,sections,support)
    personal=report_profile(db,uid)
    from .safety_alerts import contact_alert
    alert_score=dict(combined,item9_attention=phq.get(9,0)>0) if period=='session' else combined
    contact=contact_alert(db,uid,[s.id for s in sessions],danger=danger,combined=alert_score,personal=personal)
    dto=dict(template_version=VERSION,username=db.get(User,uid).username,generated_at=generated,
        user_id=uid,personal_profile=personal,
        report_range=period,range_label=PERIODS[period],time_from=start,time_to=end,is_test=bool(is_test),
        conversation_count=len(sessions),user_turns=len(messages),elapsed_seconds=round(elapsed),
        transcription_status=transcription,combined_score=combined,instruments=instruments,
        emotion_trend=chart,signals=signals,summary_sections=sections,
        summary=overview,suggestions=suggestions[:3],support_notice=support,emergency_contact_action=contact,qr_status='not_configured')
    material={k:v for k,v in dto.items() if k not in ('generated_at','suggestions')}
    if period!='session':
        # The moving clock bounds select evidence but are not evidence themselves.
        # Keep the hash stable until the records inside the window actually change.
        material.pop('time_from')
        material.pop('time_to')
    material.update(messages=messages,source_references=data['source_references'],confirmed_items=confirmed,
        selected_sessions=[dict(id=s.id,started_at=s.started_at,ended_at=s.ended_at,last_sequence_no=s.last_sequence_no) for s in sessions])
    digest=sha256(json.dumps(material,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    dto.update(source_snapshot_hash=digest,report_id='R-'+digest[:16].upper())
    # The account-level progress hint is not evidence used to score this report.
    dto['scale_empty_hint'] = _session_scale_hint(db, uid, sessions[0]) if period == 'session' and not instruments else None
    return dto
