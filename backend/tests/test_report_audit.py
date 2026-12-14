from types import SimpleNamespace
import uuid
import pytest
from app.database import SessionLocal
from app.models import UserReportProfile
from app.schemas import ProfileUpdate
from app.user_profiles import replace_profile
from app.care.template_report import emotion_chart
from app.care.report_advice import advice
from app.care import report_advice
from test_template_report import call,classify,CUT,P
from test_care_management import manager  # noqa: F401

CONTACT={'emergency_contact_name':'虚构紧急联系人','emergency_contact_phone':'010-00000000','emergency_contact_authorized':True}

@pytest.fixture(autouse=True)
def freeze_report_clock(monkeypatch):monkeypatch.setattr('app.care.template_report.now',lambda:CUT)


def test_contact_required_for_new_registration_and_legacy_owner_can_complete_profile(actors):
    a,b=actors
    assert a.client.post('/api/auth/register',json={'username':'missing_contact','password':'fictional-only'}).status_code==422
    assert not a.request('GET','/api/auth/me').json()['emergency_contact_complete']
    result=a.request('PUT','/api/auth/profile',json=dict(full_name='虚构补填用户',age=28,gender='male',user_id=b.uid,**CONTACT))
    assert result.status_code==200
    value=a.request('GET','/api/auth/me').json()
    assert value['emergency_contact_complete'] and value['report_profile']['full_name']=='虚构补填用户'
    assert b.request('GET','/api/auth/me').json()['report_profile']['full_name'] is None
    assert a.request('PUT','/api/auth/profile',json={}).status_code==422
    assert a.request('GET','/api/auth/me').json()['emergency_contact_complete']


def test_rolling72_includes_multiple_calls_same_day_and_keeps_empty_session_gap(actors):
    a,_=actors
    first=call(a,'2026-11-21',texts=['我很开心。'])
    gap=call(a,'2026-11-21',texts=['没有可分析的词语甲乙丙。'])
    last=call(a,'2026-11-23',texts=['我很难过。'])
    classify()
    value=a.request('GET',P+f'{last}?period=three_days').json()
    points=value['emotion_trend']['points']
    assert [p['session_id'] for p in points]==[first,gap,last]
    assert [p['score'] for p in points]==[100,None,0]
    assert value['time_from']=='2026-11-20T15:59:59.999999Z'
    assert value['emotion_trend']['mode']=='sessions'


@pytest.mark.parametrize('text',[
    '我睡得很好，但朋友最近失眠。','昨天我朋友说他失眠。','妈妈说她失眠。',
    '如果我失眠怎么办？','电影里的人说“我失眠”。','我没有失眠。','我以前失眠，但现在睡得很好。'])
def test_context_filter_does_not_flag_others_negation_hypotheses_or_past_sleep(actors,text):
    a,_=actors;sid=call(a,texts=[text]);value=a.request('GET',P+str(sid)).json()
    assert not next(s for s in value['signals'] if s['key']=='sleep')['confirmed']
    if '朋友' in text:assert '朋友' not in value['summary_sections']['sleep_interest']['text']


def test_explicit_safety_expression_creates_manual_contact_alert_during_open_session(actors,manager):
    a,b=actors
    assert a.request('PUT','/api/auth/profile',json=CONTACT).status_code==200
    sid=call(a,texts=['我不想活了。'],closed=False)
    path='/api/care-management/safety-alerts?is_test=true'
    response=manager.request('GET',path);assert response.status_code==200
    item=response.json()['items'][0]
    assert item['session_id']==sid and item['contact_name']==CONTACT['emergency_contact_name']
    assert not item['notification_sent'] and not item['is_complete']
    assert a.request('GET',path).status_code==403
    assert b.request('POST',f'/api/care-management/safety-alerts/{sid}/acknowledge',json={'source_hash':item['source_hash']}).status_code==403
    result=manager.request('POST',f'/api/care-management/safety-alerts/{sid}/acknowledge',json={'source_hash':item['source_hash']})
    assert result.status_code==200 and result.json()['status']=='followed_up' and not result.json()['notification_sent']
    assert manager.request('GET',path).json()['pending_count']==0
    # Same source is idempotent; a new explicit message needs new follow-up.
    assert manager.request('POST',f'/api/care-management/safety-alerts/{sid}/acknowledge',json={'source_hash':item['source_hash']}).status_code==200
    a.send(sid,2,content='我现在想伤害自己。',occurred_at='2026-11-23T00:02:00Z')
    assert manager.request('GET',path).json()['pending_count']==1
    assert manager.request('POST',f'/api/care-management/safety-alerts/{sid}/acknowledge',json={'source_hash':item['source_hash']}).status_code==409


def test_quoted_or_denied_danger_does_not_create_explicit_contact_alert(actors,manager):
    a,_=actors
    for t in ['我没有想过自杀。','我朋友说他不想活了。','如果我说我不想活了你会怎么办？']:
        call(a,texts=[t])
    assert manager.request('GET','/api/care-management/safety-alerts?is_test=true').json()['pending_count']==0


def test_source_correction_and_deletion_remove_stale_alerts(actors,manager):
    a,_=actors;sid=call(a,texts=['我不想活了。'])
    item=manager.request('GET','/api/care-management/safety-alerts?is_test=true').json()['items'][0]
    record=a.messages(sid).json()['items'][0]['record_id']
    a.request('POST',f'/api/robot-insights/messages/{record}/corrections',json={'request_id':'fix-risk','base_revision':0,'content':'我没有想过自杀。'})
    assert manager.request('GET','/api/care-management/safety-alerts?is_test=true').json()['pending_count']==0
    assert manager.request('POST',f'/api/care-management/safety-alerts/{sid}/acknowledge',json={'source_hash':item['source_hash']}).status_code==409
    other=call(a,texts=['我不想活了。']);a.request('DELETE',f'/api/robot-records/sessions/{other}')
    assert manager.request('GET','/api/care-management/safety-alerts?is_test=true').json()['pending_count']==0


def test_central_only_permits_new_audited_contact_action_not_other_management_writes(actors,manager,monkeypatch):
    a,_=actors;sid=call(a,texts=['我不想活了。'])
    item=manager.request('GET','/api/care-management/safety-alerts?is_test=true').json()['items'][0]
    monkeypatch.setenv('ROBOT_CARE_DEPLOYMENT_ROLE','central')
    assert manager.request('POST',f'/api/care-management/safety-alerts/{sid}/acknowledge',json={'source_hash':item['source_hash']}).status_code==200
    assert manager.request('POST',f'/api/care-management/users/{a.uid}/followup',json={}).status_code==403
    assert manager.request('PUT','/api/auth/profile',json=CONTACT).status_code==403


def test_advice_matches_sleep_and_fluctuation_with_incomplete_information():
    signals = [
        {'key': 'sleep', 'confirmed': True, 'label': '睡眠困扰'},
        {'key': 'fatigue', 'confirmed': False},
        {'key': 'fluctuation', 'confirmed': True},
    ]
    assert advice({'score_kind': 'estimated'}, signals, {}, {}, False) == [
        '建议持续关注用户的睡眠困扰、情绪波动，'
        '适当提供规律作息与睡眠调节建议、情绪关怀与倾听安抚支持。'
        '当前评估信息尚不完整，可通过后续交互进一步完善。'
        '本评估结果仅作为心理健康关怀与辅助参考，不作为临床诊断依据。'
    ]


def test_advice_deduplicates_signals_and_describes_complete_information():
    signals = [{'key': key, 'confirmed': True} for key in ('self_criticism', 'sleep', 'sleep')]
    assert advice({'score_kind': 'complete'}, signals, {}, {}, False) == [
        '建议持续关注用户的自我否定、睡眠困扰，'
        '适当提供正向肯定与心理疏导建议、规律作息与睡眠调节建议。'
        '当前本轮评估信息已基本完整，可结合后续日常交互持续跟进。'
        '本评估结果仅作为心理健康关怀与辅助参考，不作为临床诊断依据。'
    ]


def test_advice_keeps_all_confirmed_focus_points_but_caps_measures():
    keys = ('sleep', 'interest', 'fatigue', 'fluctuation', 'self_criticism', 'withdrawal')
    signals = [{'key': key, 'confirmed': True} for key in keys]
    paragraph, = advice({}, signals, {}, {}, False)
    assert paragraph.startswith('建议持续关注用户的睡眠困扰、兴趣下降、疲倦无力、情绪波动、自我否定、社交退缩，')
    assert '适当提供规律作息与睡眠调节建议、情绪关怀与日常活动陪伴、适度休息与减压放松建议。' in paragraph
    assert '温和陪伴与亲友沟通支持' not in paragraph


def test_advice_without_confirmed_signals_stays_positive_despite_chart_or_score():
    signals = [{'key': 'sleep', 'confirmed': False}]
    paragraph, = advice(
        {'score_kind': 'complete', 'score': 25}, signals, {'points': [{'score': 100}, {'score': 0}]},
        {'daily_function': {'status': 'recorded'}}, False,
    )
    assert paragraph.startswith('当前对话未见明显风险信号。建议继续保持规律作息')
    assert '积极体验' in paragraph and '睡眠调节' not in paragraph
    assert '消极表达' not in paragraph and '不作为临床诊断依据' in paragraph


@pytest.mark.parametrize('safety_checked,support,other', [
    (True, True, 'sleep'), (True, False, 'withdrawal'), (False, True, None),
])
def test_safety_advice_stays_first_despite_low_score_and_positive_chart(safety_checked, support, other):
    signals = [{'key': 'safety', 'confirmed': safety_checked, 'label': '自伤相关表达（需单独核实）'}]
    if other:
        signals.append({'key': other, 'confirmed': True})
    paragraph, = advice({'score_kind': 'estimated', 'score': 0}, signals, {'points': [{'score': 100}]}, {}, support)
    focus = {'sleep': '自伤相关表达、睡眠困扰', 'withdrawal': '自伤相关表达、社交退缩', None: '自伤相关表达'}[other]
    assert paragraph.startswith(f'建议优先关注用户的当前安全状况及{focus}')
    assert '尽快核实情况并人工联系紧急联系人' in paragraph
    assert '专业心理与医疗支持' in paragraph and '当前评估信息尚不完整' in paragraph


def test_advice_uses_displayed_labels_and_strips_parenthetical_notes():
    signals = [{'key': 'interest', 'label': '兴趣下降（来源说明）', 'confirmed': True},
               {'key': 'sleep', 'label': '睡眠困扰', 'confirmed': True},
               {'key': 'safety', 'label': '自伤相关表达（需单独核实）', 'confirmed': True}]
    paragraph, = advice({}, signals, {}, {}, True)
    assert paragraph.startswith('建议优先关注用户的当前安全状况及兴趣下降、睡眠困扰、自伤相关表达，')
    assert '来源说明' not in paragraph and '需单独核实' not in paragraph
    assert report_advice.checked_signals([{'key': 'interest', 'label': '自定义兴趣信号', 'confirmed': True}]) == {
        'interest': '自定义兴趣信号',
    }


@pytest.fixture
def mock_advice_provider(monkeypatch):
    monkeypatch.setenv('APP_ENV', 'development')
    monkeypatch.setenv('ROBOT_CARE_REPORT_ADVICE_LLM', 'true')
    monkeypatch.setattr(report_advice, 'model_configuration',
                        lambda: {'provider': 'doubao_realtime', 'model': 'mock', 'timeout': 15})


def advice_dto(*keys):
    signals = [{'key': key, 'confirmed': True} for key in keys]
    sections = {'daily_function': {'text': '用户自述：“我叫虚构姓名，在示例地址工作，联系电话13800000000。”',
                                  'source_record_ids': [123456]}}
    combined = {'score_kind': 'estimated'}
    return {'signals': signals, 'summary_sections': sections, 'combined_score': combined, 'support_notice': False,
            'emotion_trend': {'points': [{'score': 30}]}, 'user_turns': 1, 'source_snapshot_hash': 'a' * 64,
            'suggestions': advice(combined, signals, {}, sections, False)}


def test_model_advice_inserts_only_valid_measures_and_projects_private_context(mock_advice_provider, monkeypatch):
    async def request(config, field, facts):
        assert field == 'measures' and facts['checked_labels'] == ['睡眠困扰', '自我否定']
        assert facts['summary_sections']['daily_function'] == '提及工作或学习安排。'
        assert facts['emotion_trend'] == '表达偏消极'
        assert all(token not in str(facts) for token in ('虚构姓名', '示例地址', '13800000000', '123456', 'source_record_ids'))
        return '{"measures":"适当提供睡前放松练习与记录日常小成就的建议。"}'
    monkeypatch.setattr(report_advice, 'request_fragment', request)
    paragraphs, provider, model = report_advice.generate_advice(advice_dto('sleep', 'self_criticism'))
    assert paragraphs == [
        '建议持续关注用户的睡眠困扰、自我否定，适当提供睡前放松练习与记录日常小成就的建议。'
        '当前评估信息尚不完整，可通过后续交互进一步完善。' + report_advice.DISCLAIMER
    ]
    assert (provider, model) == ('doubao_realtime', 'mock')


def test_model_positive_advice_strips_duplicate_disclaimer(mock_advice_provider, monkeypatch):
    wording = '愿意留意自己的生活节奏就是值得肯定的尝试，可以继续留一点时间给喜欢的活动。'

    async def request(config, field, facts):
        assert field == 'positive_advice' and facts['checked_labels'] == []
        return '{"positive_advice":"' + wording + report_advice.DISCLAIMER + '"}'
    monkeypatch.setattr(report_advice, 'request_fragment', request)
    paragraphs, _, _ = report_advice.generate_advice(advice_dto())
    assert paragraphs == [wording + report_advice.DISCLAIMER]


@pytest.mark.parametrize('raw', [None, '{"measures":"建议确诊焦虑症后安排进一步调节支持"}',
    '{"measures":"' + '日常支持' * 14 + '"}', '{"measures":"估算18分后提供日常放松调节与陪伴支持"}',
    '{"measures":"适当休息和睡眠调节支持\n结合日常陪伴"}',
    '{"measures":"规律作息和睡前放松练习与日常支持","extra":true}'],
    ids=['timeout', 'diagnosis', 'too-long', 'number', 'newline', 'extra-field'])
def test_advice_provider_failure_returns_rule_paragraph(mock_advice_provider, monkeypatch, raw):
    from app.care import report_advice_cache

    async def request(*args):
        if raw is None:
            raise TimeoutError
        return raw

    def no_write(*args):
        pytest.fail('Invalid model output must not enter the cache')

    monkeypatch.setattr(report_advice, 'request_fragment', request)
    monkeypatch.setattr(report_advice_cache, 'read_cached', lambda key: None)
    monkeypatch.setattr(report_advice_cache, 'store_cached', no_write)
    dto = advice_dto('sleep')
    assert report_advice_cache.resolve_advice(dto, allow_generate=True) is dto


def test_positive_model_cannot_invent_risk_and_safety_never_calls_provider(mock_advice_provider, monkeypatch):
    calls = []

    async def request(config, field, facts):
        calls.append(field)
        return '{"positive_advice":"建议关注突然出现的风险和危险信号，再与亲友保持沟通并安排适当休息。"}'

    monkeypatch.setattr(report_advice, 'request_fragment', request)
    assert report_advice.generate_advice(advice_dto()) is None
    assert report_advice.generate_advice(advice_dto('safety')) is None
    monkeypatch.setenv('ROBOT_CARE_REPORT_ADVICE_LLM', 'false')
    assert report_advice.generate_advice(advice_dto('sleep')) is None
    monkeypatch.setenv('ROBOT_CARE_REPORT_ADVICE_LLM', 'true')
    monkeypatch.setenv('APP_ENV', 'test')
    assert report_advice.generate_advice(advice_dto('sleep')) is None
    assert calls == ['positive_advice']


def test_missing_contact_blocks_voice_before_cloud_connection(actors,monkeypatch):
    a,_=actors;monkeypatch.setenv('ROBOT_CARE_REQUIRE_EMERGENCY_CONTACT','true')
    with a.client.websocket_connect('/api/robot-voice/live') as ws:
        ws.send_json({'type':'authenticate','token':a.token})
        value=ws.receive_json()
        assert value['code']=='emergency_contact_required'
