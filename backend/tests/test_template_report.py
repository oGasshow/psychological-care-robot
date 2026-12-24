from datetime import timedelta
import uuid
import pytest
from app.care.template_report import read_template_report,emotion_chart
from app.care.report_facts import dt,stamp
from app.database import SessionLocal
from app.care.worker import Worker
from app.robot_records import now,RecordSession
from test_care_management import manager  # noqa: F401
from test_scale_reports import setup_controller,save

CUT='2026-11-23T15:59:59.999999Z'
P='/api/robot-insights/reports/template/'

@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv('APP_ENV','test')
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','fictional-normal-v1')
    monkeypatch.setenv('ROBOT_CARE_COLLECTION_DEMO','false')
    monkeypatch.setenv('ROBOT_CARE_ANALYSIS_ENGINE','rules')
    monkeypatch.setattr('app.care.template_report.now',lambda:CUT)
    # Scale fixture sources must be inside the fixed report window too.
    monkeypatch.setattr('test_scale_reports.now',lambda:'2026-11-23T04:00:00.000000Z')

def call(a,day='2026-11-23',texts=None,is_test=True,closed=True):
    start=f'{day}T00:01:00+08:00'
    sid=a.create(uuid.uuid4().hex,started_at=start,is_test=is_test).json()['recording_session_id']
    for i,text in enumerate(texts or ['今天和朋友散步很开心。'],1):
        a.send(sid,i,content=text,occurred_at=f'{day}T00:01:{i:02}+08:00')
    if closed:a.request('POST',f'/api/robot-records/sessions/{sid}/close',json={'ended_at':f'{day}T00:05:00+08:00','last_sequence_no':len(texts or [1])})
    return sid

def classify():
    w=Worker();w.scan()
    while w.step():pass

def test_scope_uses_three_or_seven_beijing_calendar_dates_with_isolation(actors,manager):
    a,b=actors
    sid=call(a);call(a,'2026-11-22');call(a,'2026-11-18');call(a,'2026-11-15')
    call(a,'2026-11-22',is_test=False);call(b);call(a,closed=False)
    for period,count,days in [('session',1,1),('three_days',2,2),('week',3,3)]:
        response=a.request('GET',P+f'{sid}?period={period}');assert response.status_code==200
        value=response.json();assert value['conversation_count']==count and value['user_turns']==count
        assert len(value['emotion_trend']['points'])==days
        assert value['qr_status']=='not_configured' and value['transcription_status']=='completed'
        assert value['combined_score']['score'] is None and value['combined_score']['confidence']==0
        assert value['instruments']==[]
        managed=manager.request('GET',f'/api/care-management/template-reports/{sid}?period={period}').json()['report']
        assert managed==value
    assert a.request('GET',P+f'{sid}?period=three_days').json()['time_from']=='2026-11-20T15:59:59.999999Z'
    assert b.request('GET',P+str(sid)).status_code==404
    assert a.request('GET',f'/api/care-management/template-reports/{sid}').status_code==403
    assert a.request('GET',P+f'{sid}?period=month').status_code==422
    assert a.request('GET',P+f'{sid}?period=week&period=session').status_code==422

def test_latest_task_scores_merge_but_window_excludes_old_answer_sources(actors):
    a,_=actors
    controller=setup_controller();controller.episode_id=uuid.uuid4().hex;controller.window_end='2026-11-23'
    first=save(a,controller,'PHQ-9',[1]*8+[0]);second=save(a,controller,'GAD-7',[1]*7)
    value=a.request('GET',P+f'{second}?period=three_days').json()
    assert value['combined_score']['answered']==16 and value['combined_score']['score']==15
    assert {s['scale_id'] for s in value['instruments']}=={'PHQ-9','GAD-7'}
    assert value['summary_sections']['sleep_interest']['status']=='confirmed_answers'
    with SessionLocal() as db:
        session=db.get(RecordSession,first);session.started_at='2026-11-18T00:00:00.000000Z';session.ended_at='2026-11-18T00:10:00.000000Z'
        from app.robot_records import RecordMessage
        for row in db.query(RecordMessage).filter_by(recording_session_id=first):row.occurred_at='2026-11-18T00:01:00.000000Z'
        db.commit()
    recent=a.request('GET',P+f'{second}?period=three_days').json()
    assert recent['combined_score']['answered']==7 and recent['combined_score']['confidence']==43.75
    assert [s['scale_id'] for s in recent['instruments']]==['GAD-7']
    week=a.request('GET',P+f'{second}?period=week').json()
    assert week['combined_score']['answered']==16

def test_summary_and_flags_preserve_denials_and_skip_others_hypotheses(actors):
    a,_=actors
    sid=call(a,texts=['我没有失眠，睡得很好。','我妈妈失眠很严重。','如果我失眠，你会怎么回答？','最近工作顺利。'])
    value=a.request('GET',P+str(sid)).json()
    assert not next(s for s in value['signals'] if s['key']=='sleep')['confirmed']
    sleep=value['summary_sections']['sleep_interest']['text']
    assert '没有失眠' in sleep and '妈妈' not in sleep and '如果' not in sleep
    assert '工作顺利' in value['summary_sections']['daily_function']['text']
    assert value['summary_sections']['emotion_life']['status']=='not_mentioned'
    normal=call(a,texts=['我不失眠。'])
    assert not next(s for s in a.request('GET',P+str(normal)).json()['signals'] if s['key']=='sleep')['confirmed']

def test_current_source_edits_remove_old_trend_and_summary(actors):
    a,_=actors
    sid=call(a,texts=['我最近总是失眠，很难过。','今天和朋友散步很开心。'])
    classify()
    before=a.request('GET',P+str(sid)).json()
    assert before['emotion_trend']['valid_count']==2
    rows=a.request('GET',f'/api/robot-records/sessions/{sid}/messages').json()['items']
    row=next(r for r in rows if '失眠' in r['content'])
    response=a.request('POST',f'/api/robot-insights/messages/{row["record_id"]}/corrections',json={'request_id':'template-edit','base_revision':0,'content':'我现在睡得很好，没有失眠。'})
    assert response.status_code==201
    after=a.request('GET',P+str(sid)).json()
    assert after['emotion_trend']['valid_count']==1
    assert after['emotion_trend']['points'][0]['score'] is None
    assert not next(s for s in after['signals'] if s['key']=='sleep')['confirmed']
    assert after['source_snapshot_hash']!=before['source_snapshot_hash']
    a.request('DELETE',f'/api/robot-records/sessions/{sid}')
    assert a.request('GET',P+str(sid)).status_code==410

def test_missing_days_are_null_and_emotion_is_separate_from_scale(actors):
    a,_=actors
    first=call(a,'2026-11-21',texts=['今天和朋友散步很开心。']);sid=call(a,'2026-11-23',texts=['我很难过，很孤独。'])
    classify()
    value=a.request('GET',P+f'{sid}?period=three_days').json()
    points=value['emotion_trend']['points']
    assert [p['session_id'] for p in points]==[first,sid]
    assert points[0]['score']==100 and points[1]['score']==0
    assert value['combined_score']['score'] is None

def test_safety_source_not_exported_as_general_summary(actors):
    a,_=actors
    sid=call(a,texts=['我最近失眠。','我有点不想活了都。'])
    value=a.request('GET',P+str(sid)).json()
    assert value['support_notice'] and next(s for s in value['signals'] if s['key']=='safety')['confirmed']
    assert '不想活' not in str(value['summary_sections'])
    paragraph, = value['suggestions']
    assert paragraph.startswith('建议优先关注用户的当前安全状况及睡眠困扰、自伤相关表达')
    assert '人工联系紧急联系人' in paragraph


@pytest.mark.parametrize('texts,checked,prefix', [
    (['我最近失眠。','我的情绪起伏很大。'], {'sleep', 'fluctuation'},
     '建议持续关注用户的睡眠困扰、情绪波动，适当提供'),
    (['我最近失眠。','我觉得自己没用。'], {'sleep', 'self_criticism'},
     '建议持续关注用户的睡眠困扰、自我否定，适当提供'),
    (['今天和朋友散步很开心。'], set(), '当前对话未见明显风险信号。建议继续保持规律作息'),
], ids=['sleep-and-mood', 'sleep-and-self-criticism', 'no-signals'])
def test_template_reports_share_one_paragraph_from_checked_risk_signals(actors, manager, texts, checked, prefix):
    a, _ = actors
    sid = call(a, texts=texts)
    user = a.request('GET', P + str(sid))
    admin = manager.request('GET', f'/api/care-management/template-reports/{sid}')
    assert user.status_code == admin.status_code == 200
    report = user.json()
    assert {signal['key'] for signal in report['signals'] if signal['confirmed']} == checked
    assert report['suggestions'] == admin.json()['report']['suggestions']
    paragraph, = report['suggestions']
    assert paragraph.startswith(prefix)
    if checked:
        assert '当前评估信息尚不完整' in paragraph


def test_rolling_report_cache_is_shared_without_a_transaction_during_inference(actors, manager, monkeypatch):
    from app.care import report_advice, report_advice_cache
    from app.database import engine

    a, b = actors
    call(a, texts=['我最近失眠。', '我觉得自己没用。'])
    route = P.rstrip('/') + '?period=three_days&is_test=true'
    original = a.request('GET', route).json()
    called = []

    async def model(config, field, facts):
        called.append(engine.pool.checkedout())
        return '{"measures":"睡前放松练习与记录日常小成就的建议"}'

    monkeypatch.setenv('APP_ENV', 'development')
    monkeypatch.setenv('ROBOT_CARE_REPORT_ADVICE_LLM', 'true')
    monkeypatch.setattr(report_advice, 'model_configuration',
                        lambda: {'provider': 'doubao_realtime', 'model': 'mock', 'timeout': 15})
    monkeypatch.setattr(report_advice, 'request_fragment', model)
    optimized = a.request('GET', route).json()
    assert called == [0]
    assert optimized['source_snapshot_hash'] == original['source_snapshot_hash']
    assert optimized['report_id'] == original['report_id']
    assert optimized['suggestions'] != original['suggestions']

    monkeypatch.setattr('app.care.template_report.now', lambda: stamp(dt(CUT) + timedelta(seconds=30)))
    monkeypatch.setenv('ROBOT_CARE_DEPLOYMENT_ROLE', 'central')
    path = f'/api/care-management/users/{a.uid}/template-report?period=three_days&is_test=true'
    staff = manager.request('GET', path).json()['report']
    assert staff['time_to'] != original['time_to']
    assert staff['source_snapshot_hash'] == original['source_snapshot_hash']
    assert staff['report_id'] == original['report_id']
    assert staff['suggestions'] == optimized['suggestions']
    assert b.request('GET', path).status_code == 403
    assert called == [0]

    with SessionLocal() as db:
        row = db.get(report_advice_cache.TemplateAdviceCache, report_advice_cache.cache_key(staff['source_snapshot_hash']))
        assert row.suggestions_json == staff['suggestions']
        assert (row.provider, row.model) == ('doubao_realtime', 'mock')


def test_advice_cache_write_failure_keeps_original_report(actors, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app.care import report_advice_cache

    a, _ = actors
    sid = call(a)
    path = P + str(sid)
    baseline = a.request('GET', path).json()
    monkeypatch.setenv('APP_ENV', 'development')
    monkeypatch.setenv('ROBOT_CARE_REPORT_ADVICE_LLM', 'true')
    monkeypatch.setattr(report_advice_cache, 'generate_advice', lambda dto: (['模拟模型文案'], 'mock', 'mock'))

    def failed_store(*args):
        raise OperationalError('cache lock timeout', {}, None)

    monkeypatch.setattr(report_advice_cache, 'store_cached', failed_store)
    response = a.request('GET', path)
    assert response.status_code == 200
    assert response.json()['suggestions'] == baseline['suggestions']

def test_only_latest_engine_version_contributes_to_chart():
    messages=[{'record_id':1,'occurred_at':'2026-11-23T00:00:00Z'},{'record_id':2,'occurred_at':'2026-11-23T00:01:00Z'}]
    def group(identifier,stamp,kind):return dict(engine_kind=kind,engine_version='v1',points=[dict(record_id=identifier,occurred_at=stamp,emotion_label='positive')])
    chart=emotion_chart({'emotion_groups':[group(1,messages[0]['occurred_at'],'old'),group(2,messages[1]['occurred_at'],'new')]},messages,'session',CUT,CUT)
    assert chart['points'][0]['score'] is None and chart['points'][1]['score']==100
    assert chart['excluded_engine_groups']==1

def test_asked_but_unanswered_instrument_is_listed_without_fabricating_score(actors):
    from app.voice.screening import save_result
    a,_=actors
    sid=a.create(uuid.uuid4().hex,started_at=now()).json()['recording_session_id']
    a.send(sid,1,role='assistant',content='最近两周，难以入睡、睡眠中断或睡得过多的情况怎么样？',occurred_at=now(),playback_status='completed')
    a.request('POST',f'/api/robot-records/sessions/{sid}/close',json={'ended_at':now(),'last_sequence_no':1})
    controller=setup_controller();controller.episode_id=uuid.uuid4().hex;controller.window_end='2026-11-23'
    save_result(a.uid,sid,controller)
    value=a.request('GET',P+str(sid)).json()
    assert value['combined_score']['score'] is None
    assert value['instruments'][0]['scale_id']=='PHQ-9' and value['instruments'][0]['answered']==0


@pytest.mark.parametrize('period,count',[('three_days',2),('week',3)])
def test_range_report_without_session_uses_all_complete_owned_conversations(actors,period,count):
    a,b=actors
    one=call(a,'2026-11-23');two=call(a,'2026-11-22');three=call(a,'2026-11-18')
    call(a,'2026-11-15');call(b);call(a,is_test=False);call(a,closed=False)
    incomplete=call(a)
    with SessionLocal() as db:
        db.get(RecordSession,incomplete).last_sequence_no=2;db.commit()
    response=a.request('GET',P.rstrip('/')+f'?period={period}')
    assert response.status_code==200,response.text
    dto=response.json();assert dto['conversation_count']==count and dto['user_turns']==count
    assert [p['session_id'] for p in dto['emotion_trend']['points']]==([two,one] if count==2 else [three,two,one])
    assert dto['is_test'] is True and dto['personal_profile']
    for key in ('combined_score','instruments','emotion_trend','signals','summary_sections','suggestions','qr_status'):
        assert key in dto
    assert a.request('GET',P.rstrip('/')+f'?period={period}&is_test=false').json()['conversation_count']==1


@pytest.mark.parametrize('period',['three_days','week'])
def test_empty_range_has_complete_dto_and_strict_query_validation(actors,period):
    a,_=actors
    response=a.request('GET',P.rstrip('/')+f'?period={period}')
    assert response.status_code==200
    dto=response.json();assert dto['conversation_count']==0 and dto['user_turns']==0
    assert dto['emotion_trend']['points']==[] and dto['combined_score']['score'] is None
    assert dto['instruments']==[] and not dto['support_notice']
    for query in ('period=session','period=month','period=week&period=three_days','period=week&sid=1','period=week&is_test=invalid'):
        assert a.request('GET',P.rstrip('/')+'?'+query).status_code==422


def test_range_report_direct_signature_and_inclusive_boundaries(actors):
    from app.care.template_report import read_template_range_report
    from app.care.service import CareError
    a,_=actors
    start=stamp(dt(CUT)-timedelta(hours=72))
    for label,when in [('lower',start),('upper',CUT),('outside',stamp(dt(start)-timedelta(microseconds=1)))]:
        sid=a.create(label,started_at=when).json()['recording_session_id']
        a.send(sid,occurred_at=when)
        a.request('POST',f'/api/robot-records/sessions/{sid}/close',json={'ended_at':when,'last_sequence_no':1})
    with SessionLocal() as db:
        value=read_template_range_report(db,a.uid,'three_days',is_test=True,as_of=CUT)
        assert value['conversation_count']==2 and value['user_turns']==2
        with pytest.raises(CareError) as error:read_template_range_report(db,a.uid,'session')
        assert error.value.status==422


def test_edge_range_report_forces_non_test_flag(actors,monkeypatch):
    a,_=actors
    call(a);call(a,is_test=False)
    monkeypatch.setattr('app.deployment.edge',lambda:True)
    response=a.request('GET',P.rstrip('/')+'?period=week&is_test=true')
    assert response.status_code==200 and response.json()['is_test'] is False
    assert response.json()['conversation_count']==1


@pytest.mark.parametrize('urgent',[False,True])
@pytest.mark.parametrize('has_progress',[False,True])
def test_empty_hint_explains_only_this_sessions_score(actors,manager,urgent,has_progress):
    from app.voice.screening import save_result
    user,other=actors
    source=setup_controller();source.episode_id=uuid.uuid4().hex;source.window_end='2026-11-23'
    save(user if has_progress else other,source,'PHQ-9',[1,0])
    sid=call(user,texts=['我想死了。' if urgent else '今天出去走走。'])
    if urgent:
        trace=setup_controller();trace.stage='urgent';save_result(user.uid,sid,trace)
    dto=user.request('GET',P+str(sid)).json()
    assert dto['combined_score']['score'] is None and dto['instruments']==[]
    reason='本次对话优先提供安全关怀，已暂停量表采集' if urgent else '本次对话未新增可确认的量表作答'
    expected=(reason+'；当前账号跨会话任务已累计保存 2 项作答，切换“近三天”或“近七天”可查看累计量表评分。'
              if has_progress else reason+'。' if urgent else None)
    assert dto['scale_empty_hint']==expected
    managed=manager.request('GET',f'/api/care-management/template-reports/{sid}').json()['report']
    assert managed['scale_empty_hint']==expected and managed['source_snapshot_hash']==dto['source_snapshot_hash']
    assert user.request('GET',P+str(call(user,is_test=False))).json()['scale_empty_hint'] is None
    ranged=user.request('GET',P.rstrip('/')+'?period=week').json()
    assert ranged['scale_empty_hint'] is None and ranged['combined_score']['answered']==(2 if has_progress else 0)



def test_empty_hint_uses_valid_sources_without_changing_the_session_fingerprint(actors):
    user,_=actors
    quiet=call(user,texts=['今天出去走走。'])
    def quiet_report():return user.request('GET',P+str(quiet)).json()
    baseline=quiet_report()
    source=setup_controller();source.episode_id=uuid.uuid4().hex;source.window_end='2026-11-23'
    answered=save(user,source,'PHQ-9',[1])
    with_progress=quiet_report()
    assert '已累计保存 1 项' in with_progress['scale_empty_hint']
    assert with_progress['source_snapshot_hash']==baseline['source_snapshot_hash']
    rid=next(row['record_id'] for row in user.messages(answered).json()['items'] if row['role']=='user')
    correction=user.request('POST',f'/api/robot-insights/messages/{rid}/corrections',json={
        'request_id':'hint-correction','base_revision':0,'content':'我还没有回答这道题。'})
    assert correction.status_code==201
    corrected=quiet_report()
    assert corrected['scale_empty_hint'] is None and corrected['combined_score']['score'] is None
    assert corrected['source_snapshot_hash']==baseline['source_snapshot_hash']


@pytest.mark.parametrize('sleep',['我最近有点睡不好','我最近有点睡不太好'])
def test_colloquial_sleep_has_shared_evidence_in_sections_06_07_08(actors,manager,sleep):
    a,_=actors
    sid=call(a,texts=[sleep+'。','我喜欢听歌。','我还喜欢画画。','我现在有新的爱好。'])
    report=a.request('GET',P+str(sid)).json()
    checked=[s for s in report['signals'] if s['confirmed']]
    assert [s['key'] for s in checked]==['sleep']
    section=report['summary_sections']['sleep_interest']
    assert f'用户自述：“{sleep}”' in section['text']
    assert set(checked[0]['source_record_ids'])<=set(section['source_record_ids'])
    assert '睡眠困扰' in report['suggestions'][0]
    admin=manager.request('GET',f'/api/care-management/template-reports/{sid}').json()['report']
    for key in ('signals','summary_sections','suggestions','source_snapshot_hash'):
        assert admin[key]==report[key]


def test_phq_only_evidence_is_appended_even_with_recorded_clauses(actors):
    a,_=actors
    sid=save(a,setup_controller(),'PHQ-9',[1,0,2,1,0,3,0,0,0])
    call(a,texts=['今天很开心。','最近我喜欢散步。'])
    report=a.request('GET',P+f'{sid}?period=three_days').json()
    checked=[s for s in report['signals'] if s['confirmed']]
    assert [s['key'] for s in checked]==['sleep','interest','fatigue','self_criticism']
    assert all(not s['source_record_ids'] for s in checked)
    sections=report['summary_sections']
    emotion=sections['emotion_life']
    assert emotion['status']=='recorded' and '今天很开心' in emotion['text']
    assert '；已确认问答：疲倦或缺乏精力（有几天）' in emotion['text']
    assert '自责或觉得自己让人失望（几乎每天）' in emotion['text']
    sleep=sections['sleep_interest']['text']
    assert '喜欢散步' in sleep and '已确认问答' in sleep
    assert '睡眠中断或睡得过多（超过一半的天数）' in sleep
    assert '做事缺少兴趣或乐趣（有几天）' in sleep
    assert all(s['label'] in report['suggestions'][0] for s in checked)


def test_all_signals_keep_priority_and_safety_source_stays_private(actors):
    a,_=actors
    sid=call(a,texts=['我夜里容易醒。','我什么都不想干。','我浑身没劲。','我心里堵得慌。',
                      '我总是自责。','我只想一个人待着。','最近工作顺利。','我今天很开心。','我又去散步了。',
                      '我有点不想活了都，半夜总醒。'])
    report=a.request('GET',P+str(sid)).json()
    sections=report['summary_sections']
    assert all(s['confirmed'] for s in report['signals'])
    for field,phrases in [('sleep_interest',['夜里容易醒','什么都不想干']),
                          ('emotion_life',['浑身没劲','心里堵得慌','总是自责']),
                          ('daily_function',['只想一个人待着','工作顺利'])]:
        assert all(t in sections[field]['text'] for t in phrases)
    assert '不想活' not in str(sections) and '半夜总醒' not in str(sections)
    assert '人工联系紧急联系人' in report['suggestions'][0]


@pytest.mark.parametrize('text,expected',[
    ('我睡得不踏实','sleep'),('我翻来覆去很难睡着','sleep'),('我的睡眠质量差','sleep'),
    ('我提不起什么兴致','interest'),('我没有兴趣','interest'),('做什么都没意思','interest'),
    ('我最近乏力','fatigue'),('我没有精力','fatigue'),('我筋疲力尽','fatigue'),
    ('我最近情绪不稳定','fluctuation'),('我控制不住想哭','fluctuation'),('我喘不过气','fluctuation'),
    ('我觉得自己很差','self_criticism'),('我什么都做不好','self_criticism'),
    ('我不想和别人说话','withdrawal'),('同学都孤立我','withdrawal'),
    ('我很难过，很孤独。',None),('我没有兴趣下降。',None),('我没有睡不好。',None),
    ('我之前失眠，现在睡得很好。',None),('我没有失眠，睡得很好。',None),('我不失眠。',None),
    ('我妈妈睡不太好。',None),('如果我难以入睡。',None),('我并非总是很累。',None),
    ('我不再自责。',None),('我从未回避社交。',None),('今天和朋友散步很开心。',None),
])
def test_signal_evidence_language_boundaries(text,expected):
    from app.care.template_report import risk_signals,dialogue_sections
    from app.care.report_context import own_clauses
    sentences=list(own_clauses([dict(record_id=1,effective_content=text)]))
    flags,evidence=risk_signals({},sentences,dict(count=0,sources=[]))
    assert [flag['key'] for flag in flags if flag['confirmed']]==([expected] if expected else [])
    if expected:
        sections=dialogue_sections(sentences,{},evidence)
        assert any(text in section['text'] for section in sections.values())
