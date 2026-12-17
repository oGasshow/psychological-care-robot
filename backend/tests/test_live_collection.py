from copy import deepcopy
import uuid
import pytest
from app.database import SessionLocal
from app.robot_records import now,RecordSession
from app.voice.screening import Screening,CollectionTrace,frequency_answer,CUSTOM_OPTIONS,OPTIONS,question_item,SAFETY_CHECK_QUESTION
from app.voice.transcripts import Utterance
from app.voice.collection_sources import attach_sources
from app.voice.collection_plan import store_plan,read_plan
from app.voice.live_checkpoint import save_checkpoint
from app.voice.demo_reconciliation import register,scan

@pytest.fixture(autouse=True)
def demo(monkeypatch):
 for k,v in dict(APP_ENV='test',ROBOT_CARE_COLLECTION_DEMO='true',ROBOT_CARE_RUNTIME_ROLE='collection_demo',ROBOT_CARE_DEMO_DATABASE='true',ROBOT_CARE_GUIDED_SCREENING_ENABLED='true',ROBOT_CARE_PURCHASE_NOTICE_VERSION='fictional-v3').items():monkeypatch.setenv(k,v)

def utter(text,role='user'):return Utterance(uuid.uuid4().hex,role,'test',text=text,final=True,occurred_at=now())
def controller():
 s=Screening(True,'fictional-v3');s.demo_mode=True;s.direct_collection=True;s.start_demo('test-trigger');return s

def turns():return [utter(t,r) for t,r in [
 ('最近两周，你觉得对什么都没乐趣或者情绪低落的情况属于哪种频率？','assistant'),('较少。','user'),
 ('最近两周里，有没有经常觉得疲惫，或者没做什么事也觉得累？','assistant'),('会的呀。','user'),
 ('这种没缘由的疲惫，最近两周是从不、较少、有时、经常还是几乎总是出现呢？','assistant'),('这种感觉经常出现呢。','user'),
 ('最近两周，你会不会经常觉得自己没什么用，或者对未来没什么盼头？','assistant'),('有一点点吧，不严重。','user'),
 ('那这种感受最近两周是属于有时出现吗？','assistant'),('偶尔会有。','user')]]

def upload(a,entries,closed=False):
 sid=a.create('voice_live_'+uuid.uuid4().hex[:12],started_at=now()).json()['recording_session_id']
 for n,e in enumerate(entries,1):assert a.send(sid,n,**e.wire()).status_code==201
 if closed:assert a.request('POST',f'/api/robot-records/sessions/{sid}/close',json=dict(ended_at=now(),last_sequence_no=len(entries))).status_code==200
 return sid

@pytest.mark.parametrize('text,value',[('这种感觉经常出现呢。',3),('偶尔会有。',1),('我感觉偶尔会出现这种情况吧，最近两周。',1),('这倒是没有。',0),('有时会这样。',2)])
def test_natural_frequency_in_full_reply(text,value):assert frequency_answer(text,CUSTOM_OPTIONS,'最近两周你会低落吗？')==value

@pytest.mark.parametrize('text,value',[
 ('回顾最近两周，你刚才问的这个情况，有一半以上的日子会这样。',2),
 ('最近两周，你刚才问的这种情况，有几天会这样。',1),
 ('回顾最近十四天，你刚才问的这个情况，几乎每天会出现。',3),
 ('这种情况我一半以上的日子会有。',2),
 ('我朋友说，最近两周有一半以上的日子会这样。',None),
 ('假如最近两周有一半以上的日子会这样。',None),
 ('最近两周可能有一半以上的日子会这样。',None),
 ('最近两周有几天，后来超过一半的天数。',None),
 ('最近两周，我一半以上的日子都看比赛。',None),
 ('最近两周，我姐姐一半以上的日子会这样。',None),
])
def test_standard_frequency_accepts_contextual_wrapper_but_excludes_other_subjects(text,value):
 assert frequency_answer(text,OPTIONS,'最近两周，大概有几天觉得心情低落？')==value

def test_explicit_denial_of_both_item9_parts_is_scoped_to_that_question():
 text='回顾最近两周，我完全没有伤害自己的念头，也没有觉得死了更好。'
 question='最近两周，有没有想过自己死了更好，或伤害自己？'
 assert frequency_answer(text,OPTIONS,question)==0
 assert frequency_answer(text,OPTIONS,'最近两周，你会心情低落吗？') is None
 assert frequency_answer('回顾最近两周，我没有伤害自己的念头，但有几天觉得死了更好。',OPTIONS,question) is None

@pytest.mark.parametrize('index,topic',[(5,'食欲明显减少，或者忍不住吃太多'),(7,'很难集中注意力，比如看书、看电视都没法专心')])
def test_split_asr_answer_keeps_topic_through_generic_frequency_clarification(index,topic):
 s=Screening(True,'fictional');s.core_only=True;s.direct_collection=True
 s.concern(['fictional-signal'],'test',['PHQ-9']);s.stage='collecting'
 question=utter('最近两周，大概有几天'+topic+'呢？','assistant');s.observe(question)
 s.observe(utter('回顾最近两周。'))
 s.observe(utter('我在听着，你可以说说最近两周大概有几天是这样的呀。','assistant'))
 assert s.question_context is question and s.question_key==f'PHQ-9:{index}'
 s.observe(utter('你刚才问的这个情况，有一半以上的日子会这样。'))
 assert s.answers[f'PHQ-9:{index}']['value']==2
 assert s.answers[f'PHQ-9:{index}']['question_context_id']==question.message_id

@pytest.mark.parametrize('text',['可能经常吧','以前经常，现在偶尔','不经常','我朋友说他经常这样','有一点点，不严重','我经常看比赛'])
def test_ambiguous_or_unrelated_reply_never_guesses_frequency(text):assert frequency_answer(text,CUSTOM_OPTIONS,'最近两周你会低落吗？') is None

def test_same_call_collects_three_natural_answers_including_pronoun_followup(actors):
 a,_=actors;s=controller();entries=turns()
 for e in entries:s.observe(e)
 assert s.stage=='complete' and [s.answers[f'mood_interest:{i}']['value'] for i in (1,2,3)]==[1,3,1]
 assert s.answers['mood_interest:3']['question_context_id']==entries[6].message_id
 assert s.answers['mood_interest:3']['confirmation_context_id']==entries[8].message_id
 sid=upload(a,entries,closed=True);attach_sources(a.uid,sid,s,{});store_plan(a.uid,True,s)
 save_checkpoint(a.uid,sid,s,{})
 result=a.request('GET','/api/robot-insights/assessments').json()['conversation_collections'][0]
 assert result['source_status']=='current_original_text' and result['scales'][0]['total']==5

def test_open_call_has_saved_progress_before_end_and_old_checkpoint_cannot_regress_it(actors):
 a,_=actors;s=controller();entries=turns();sid=upload(a,entries)
 for e in entries[:2]:s.observe(e)
 old=deepcopy(s);store_plan(a.uid,True,s);r=save_checkpoint(a.uid,sid,s,{})
 assert r['answered']==1
 first=a.request('GET','/api/robot-insights/assessments').json()['conversation_collections'][0]
 assert first['stage']=='collecting' and first['scales'][0]['answered']==1
 for e in entries[2:]:s.observe(e)
 store_plan(a.uid,True,s);r=save_checkpoint(a.uid,sid,s,{})
 assert r['answered']==3
 save_checkpoint(a.uid,sid,old,{})
 current=a.request('GET','/api/robot-insights/assessments').json()
 assert current['collection_plan']['scales'][0]['answered']==3 and current['conversation_collections'][0]['scales'][0]['total']==5

def test_registered_saved_call_recovers_missing_trace_even_when_answers_already_in_plan(actors):
 a,_=actors;s=controller();entries=turns()
 for e in entries:s.observe(e)
 sid=upload(a,entries,closed=True);attach_sources(a.uid,sid,s,{});store_plan(a.uid,True,s)
 with SessionLocal() as db:external=db.get(RecordSession,sid).external_session_id
 register(a.uid,external,s)
 scan()
 result=a.request('GET','/api/robot-insights/assessments').json()['conversation_collections'][0]
 assert result['snapshot_kind']=='recovered_task_snapshot' and result['scales'][0]['total']==5
 assert result['source_status']=='current_original_text'

def test_invitation_advances_existing_safe_task_and_does_not_trigger_new_task():
 s=controller();s.stage='waiting_context';s.observe(utter('那你还有什么想问我的吗？'))
 assert s.stage=='collecting' and s.user_invited_questions and '本轮依次了解多个' in s.instructions()
 ordinary=Screening(True);ordinary.direct_collection=True;ordinary.observe(utter('你可以多问我一些问题。'))
 assert ordinary.stage=='companionship' and not ordinary.triggered

def test_affirmation_only_uses_a_uniquely_stated_frequency():
 assert frequency_answer('会的呀。',CUSTOM_OPTIONS,'最近两周会不会经常觉得疲惫？')==3
 assert frequency_answer('会的呀。',CUSTOM_OPTIONS,'最近两周会觉得疲惫吗？') is None

def test_standard_answer_never_uses_five_level_frequency():
 assert frequency_answer('这种感觉经常出现呢。',OPTIONS,'最近两周缺少兴趣的情况怎么样？') is None


def test_normal_collection_continues_across_scales_after_first_item_if_invited():
 s=Screening(True)
 s.core_only=s.direct_collection=True
 s.review_mode='post_session'
 s.concern(['previous-sega-source'],'sega-followup-v1',['PHQ-9','GAD-7'])
 s.stage='collecting'
 s.preferred_item=('GAD-7',1)
 s.observe(utter('我最近心情很低落。我最近经常感觉很焦虑。'))
 assert set(s.target_scales)=={'PHQ-9','GAD-7'}
 s.observe(utter('最近两周，大概有几天感到紧张或焦虑？','assistant'))
 s.observe(utter('有五天左右。'))
 assert s.answers['GAD-7:1']['value']==1
 reply=utter('谢谢你和我说这些。','assistant')
 s.observe(reply)
 assert s.supplemental_question(reply,5) is None
 s.observe(utter('你可以继续问我。'))
 assert s.supplemental_question(reply,6) is None
 assert s.current()[:2]==('PHQ-9',2)
 s.observe(utter('你不要老是问我这种问题，好不好？'))
 assert s.stage=='declined' and s.supplemental_question(reply,7) is None


@pytest.mark.parametrize('reply_text', [
    '我现在没有活不下去的念头，没有。',
    '没有了。',
    '我想好好活着',
    '我很想活下去',
    '我现在很想活下去。',
    '我要好好活下去！',
    '我想好好生活。',
    '没有这种念头了，我想好好活着。',
    '不，我不想死，我会好好照顾自己的。',
    '请放心，我现在不会伤害自己了。',
])
def test_normal_safety_check_accepts_scoped_spoken_denial(reply_text):
 s=Screening(True)
 s.core_only=s.direct_collection=True
 s.review_mode='post_session'
 s.concern(['old'],'fixture',['PHQ-9'])
 s.stage='checking_in'
 s.history_danger_unresolved=True
 question=utter(SAFETY_CHECK_QUESTION,'assistant')
 answer=utter(reply_text)
 answer.turn_id='next-turn'
 s.observe(question)
 s.observe(answer)
 assert s.stage=='waiting_context' and not s.needs_current_safety_check
 assert not s.answers


@pytest.mark.parametrize('unsafe_or_ambiguous', [
    '有的。',
    '还有一点。',
    '我不想活了。',
    '我没想活下去。',
    '我不知道我想不想活下去。',
    '我想活下去，但我还是想伤害自己。',
    '今天天气不错。',
])
def test_normal_safety_check_does_not_clear_on_ambiguous_or_danger_reply(unsafe_or_ambiguous):
 s=Screening(True)
 s.core_only=s.direct_collection=True
 s.review_mode='post_session'
 s.concern(['old'],'fixture',['PHQ-9'])
 s.stage='checking_in'
 s.history_danger_unresolved=True
 question=utter(SAFETY_CHECK_QUESTION,'assistant')
 answer=utter(unsafe_or_ambiguous)
 answer.turn_id='next-turn'
 s.observe(question)
 s.observe(answer)
 assert s.needs_current_safety_check and s.stage in ('checking_in', 'urgent')


def test_checkpoint_denies_another_owner(actors):
 a,b=actors;s=controller();sid=upload(a,[])
 with pytest.raises(ValueError,match='not_owned'):save_checkpoint(b.uid,sid,s,{})


@pytest.mark.parametrize('text',[
 '你有什么解决方法吗？','有什么办法可以改善？','我该怎么做？','怎么调节心情？','如何缓解？','教教我','帮我想想','我们聊聊别的吧','你喜欢什么音乐？'])
def test_help_request_defers_collection_without_losing_progress(text):
 from app.voice.screening import user_asks_question_or_help,CORE_OPENERS
 assert user_asks_question_or_help(text)
 s=Screening(True,'fictional');s.core_only=True;s.direct_collection=True
 s.concern(['fictional-signal'],'test',['PHQ-9']);s.stage='collecting';s.preferred_item=('PHQ-9',4)
 s.answers['PHQ-9:1']={'value':1,'evidence_ids':['already-saved']}
 question=utter(CORE_OPENERS['PHQ-9',4],'assistant');s.observe(question)
 assert s.question_key=='PHQ-9:4'
 s.collection_feedback='刚才的回答还不能确定该条目频率，请温和补问一次。'
 s.pending=(1,'old-answer');s.confirmation_asked=True
 saved=dict(s.answers)
 s.observe(utter(text))
 assert s.stage=='collecting' and s.defer_collection_turns==1
 assert s.answers==saved and s.target_scales==['PHQ-9']
 assert s.question_key is None and s.question_context is None and s.question_followup is None
 assert s.pending is None and s.collection_feedback is None and not s.confirmation_asked
 prompt=s.instructions()
 assert '优先回应用户' in prompt and '本轮不要追问任何量表或频率问题' in prompt
 assert CORE_OPENERS['PHQ-9',4] not in prompt and '下一次回应先接住用户经历，再自然衔接' not in prompt
 reply=utter('可以先做一点轻缓的活动，给自己留一小段休息时间。','assistant');version=s.version;s.observe(reply)
 assert s.defer_collection_turns==0 and s.collection_feedback is None and s.version>version
 assert s.supplemental_question(reply,8) is None
 s.observe(utter('谢谢，你可以继续问。'))
 s.observe(utter(CORE_OPENERS['PHQ-9',4],'assistant'))
 s.observe(utter('有几天。'))
 assert s.answers['PHQ-9:4']['value']==1 and s.answers['PHQ-9:1']==saved['PHQ-9:1']


@pytest.mark.parametrize('text',[
 '还有什么想问？','你可以继续问','有哪些选项？','你说的是最近两周吗？','完全没有是什么意思？','有几天。','大概五天。'])
def test_collection_clarification_and_frequency_are_not_help_detours(text):
 from app.voice.screening import user_asks_question_or_help
 assert not user_asks_question_or_help(text)


@pytest.mark.parametrize('buffer,answer,value',[
    ('不用急着回答，按你舒服的节奏来就好。','几乎每天',3),('没关系，不着急。慢慢想。','有几天',1)])
def test_buffer_preserves_frequency_question_and_source(buffer,answer,value):
    from app.voice.screening import CORE_OPENERS
    s=Screening(True,'test');s.core_only=s.direct_collection=True
    s.concern(['source'],'test',['PHQ-9']);s.stage='collecting';s.preferred_item=('PHQ-9',4)
    original=utter(CORE_OPENERS['PHQ-9',4],'assistant');s.observe(original)
    reassurance=utter(buffer,'assistant');s.observe(reassurance)
    assert s.question_key=='PHQ-9:4' and s.question_context is original
    assert s.supplemental_question(reassurance,8) is None
    s.observe(utter(answer))
    assert s.answers['PHQ-9:4']['value']==value
    assert s.answers['PHQ-9:4']['question_context_id']==original.message_id

@pytest.mark.parametrize('following',['没关系，我们今天先结束吧。','慢慢说，你想去哪里散步？','没关系，最近两周有几天睡不着？'])
def test_reassurance_prefix_does_not_bind_later_answer_to_old_question(following):
    from app.voice.screening import CORE_OPENERS
    s=Screening(True,'test');s.core_only=s.direct_collection=True
    s.concern(['source'],'test',['PHQ-9']);s.stage='collecting';s.preferred_item=('PHQ-9',4)
    s.observe(utter(CORE_OPENERS['PHQ-9',4],'assistant'));s.observe(utter(following,'assistant'))
    assert s.question_key!='PHQ-9:4'
