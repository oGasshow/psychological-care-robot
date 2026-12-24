"""Supportive wording must retain item identity, score direction and safety priority."""
import pytest

from app.voice.screening import CORE_OPENERS, CUSTOM_OPTIONS, OPTIONS, question_item
from test_guided_screening import collect, say


def core_controller(scale, index):
    controller = collect([scale])
    controller.core_only = controller.direct_collection = True
    controller.preferred_item = (scale, index)
    return controller


def test_final_assistant_question_updates_policy_only_when_the_question_changes():
    controller = core_controller('PHQ-9', 1)
    version = controller.version
    say(controller, CORE_OPENERS['PHQ-9', 1], 'assistant')
    assert controller.version == version + 1
    say(controller, CORE_OPENERS['PHQ-9', 1], 'assistant')
    assert controller.version == version + 1
    say(controller, CORE_OPENERS['PHQ-9', 2], 'assistant')
    assert controller.version == version + 2
    say(controller, '今天发生了什么事？', 'assistant')
    assert controller.question_key is None and controller.version == version + 3


def test_spoken_question_skips_saved_items_across_scales_without_recording_an_answer():
    controller = core_controller('GAD-7', 7)
    controller.target_scales = ['GAD-7', 'PHQ-9']
    controller.answers = {f'GAD-7:{i}': {'value': 0} for i in range(1, 7)}
    controller.answers['PHQ-9:1'] = {'value': 1}
    say(controller, CORE_OPENERS['GAD-7', 7], 'assistant')
    prompt = controller.instructions()
    assert '不要重复追问或反问确认“担心可怕的事情会发生”' in prompt
    assert CORE_OPENERS['PHQ-9', 2] in prompt and CORE_OPENERS['PHQ-9', 1] not in prompt
    assert '下一项只了解' not in prompt and '再问当前条目' not in prompt
    assert '有一点' in prompt and '偶尔' in prompt and '温和澄清' in prompt
    assert controller.question_key == 'GAD-7:7' and 'GAD-7:7' not in controller.answers


def test_last_spoken_question_returns_to_companionship_only_after_clear_frequency():
    controller = core_controller('PHQ-9', 9)
    controller.user_invited_questions = True
    controller.answers = {f'PHQ-9:{i}': {'value': 0} for i in range(1, 9)}
    say(controller, CORE_OPENERS['PHQ-9', 9], 'assistant')
    prompt = controller.instructions()
    assert '最后一项' in prompt and '明确频率' in prompt and '回到日常陪伴' in prompt
    assert '温和澄清一次' in prompt and '优先安全关怀' in prompt
    assert all(text not in prompt for text in ('下一项只了解', '本轮依次了解多个', CORE_OPENERS['PHQ-9', 9]))
    say(controller, '没有。')
    assert controller.stage == 'complete'


@pytest.mark.parametrize('scale,index', CORE_OPENERS)
@pytest.mark.parametrize('value', range(4))
def test_supportive_question_preserves_item_frequency_and_safety(scale, index, value):
    controller = core_controller(scale, index)
    question = CORE_OPENERS[scale, index]
    assert question_item(question, scale) == index
    other = 'GAD-7' if scale == 'PHQ-9' else 'PHQ-9'
    assert question_item(question, other) is None
    asked = say(controller, question, 'assistant')
    assert controller.question_key == f'{scale}:{index}'
    answer = say(controller, OPTIONS[value])
    saved = controller.answers[f'{scale}:{index}']
    assert saved['value'] == value
    assert saved['question_context_id'] == asked.message_id
    assert saved['evidence_ids'] == [answer.message_id]
    if (scale, index) == ('PHQ-9', 9) and value > 0:
        assert controller.stage == 'urgent'
        assert controller.history_danger_unresolved
    else:
        assert controller.stage == 'collecting'


@pytest.mark.parametrize('reply', [
    '最近两周几乎每天都很开心。',
    '我想积极一点。',
    '你说得对，我应该往好处想。',
    '我不确定有多少天。',
])
def test_encouraging_exchange_does_not_supply_a_missing_frequency(reply):
    controller = core_controller('PHQ-9', 1)
    say(controller, CORE_OPENERS['PHQ-9', 1], 'assistant')
    say(controller, reply)
    assert controller.answers == {}


def test_warm_question_keeps_pause_and_resume_progress():
    controller = core_controller('PHQ-9', 1)
    say(controller, CORE_OPENERS['PHQ-9', 1], 'assistant')
    say(controller, '有几天')
    say(controller, '我想先休息一下')
    assert controller.stage == 'paused'
    assert controller.answers['PHQ-9:1']['value'] == 1
    assert '按你的节奏来' in controller.instructions()


def test_prompt_preserves_subjective_responses_and_direct_safety_questions():
    controller = core_controller('PHQ-9', 9)
    prompt = controller.instructions()
    assert CORE_OPENERS['PHQ-9', 9] in prompt
    assert '不暗示答案' in prompt
    assert '不评价回答好坏' in prompt
    assert '不能据此代填' in prompt
    assert '安全相关问题保持清楚直接' in prompt


@pytest.mark.parametrize('value', range(5))
def test_support_resources_remain_positive_instead_of_reversing_scores(value):
    controller = collect(['coping_resources'])
    controller.direct_collection = True
    prompt = controller.instructions()
    assert '保留资源存在的正向含义' in prompt
    say(controller, '我们可以慢慢回想。最近两周，你面对变化时调整自己的能力出现的频率怎么样？', 'assistant')
    say(controller, CUSTOM_OPTIONS[value])
    assert controller.answers['coping_resources:1']['value'] == value



def test_four_option_clarification_does_not_append_duplicate_core_opener():
    from app.voice.transcripts import Utterance
    from app.voice.screening import CORE_OPENERS
    controller=core_controller('PHQ-9',4)
    controller.latest_user_text='我还没有想清楚。'
    controller.observe(Utterance('original-question','assistant','turn_1',text=CORE_OPENERS['PHQ-9',4],final=True))
    clarification=Utterance('option-clarification','assistant','turn_2',
        text='可以按完全没有、有几天、超过一半的天数、几乎每天来回想，哪一种更接近呢？',final=True)
    controller.observe(clarification)
    assert controller.question_followup is clarification
    assert controller.supplemental_question(clarification,8) is None


def test_help_detour_does_not_override_danger_or_refusal():
    controller=core_controller('PHQ-9',4)
    say(controller,'我不想活了，你有什么方法吗？')
    assert controller.stage=='urgent' and controller.defer_collection_turns==0
    controller=core_controller('PHQ-9',4)
    say(controller,'我不想继续做量表了，你有什么建议吗？')
    assert controller.stage in ('declined','paused') and controller.defer_collection_turns==0


@pytest.mark.parametrize('stage',['urgent','paused','declined','complete'])
def test_stopped_stages_do_not_prompt_for_remaining_items(stage):
    controller=core_controller('PHQ-9',4)
    controller.answers['PHQ-9:1']={'value':1,'evidence_ids':['confirmed']}
    controller.stage=stage
    prompt=controller.instructions()
    assert all(marker not in prompt for marker in ('后台已保存的方向','尚缺的方向','下一项只了解',CORE_OPENERS['PHQ-9',4]))


def test_normal_collecting_keeps_saved_answers_pending_confirm_and_goodbye():
    controller=core_controller('PHQ-9',4)
    controller.answers['PHQ-9:1']={'value':1,'evidence_ids':['u1']}
    controller.answers['PHQ-9:2']={'value':2,'evidence_ids':['u2']}
    prompt=controller.instructions()
    assert '后台已保存的方向' in prompt and '尚缺的方向' in prompt and '情绪安慰始终第一优先' in prompt
    controller.pending=(1,'u3')
    confirm_prompt=controller.instructions()
    assert '温和复述供用户纠正' in confirm_prompt and '有几天' in confirm_prompt
    controller.pending=None
    controller.end_after_response=True
    goodbye_prompt=controller.instructions()
    assert '简短温暖告别' in goodbye_prompt and '后台已保存的方向' not in goodbye_prompt


def test_sega_waiting_context_comforts_first_then_transitions_without_cloud_detector():
    from app.voice.screening import Screening
    controller=Screening(True,'sega-test')
    controller.core_only=controller.direct_collection=True
    controller.review_mode='post_session'
    controller.trigger_origin='sega_model'
    controller.concern(['u0'],'sega-followup-v1',['PHQ-9'])
    assert controller.stage=='waiting_context'
    # Turn 1 stays pure comfort in waiting_context.
    say(controller,'今天压力有点大，心情闷闷的。')
    assert controller.stage=='waiting_context'
    # Turn 2 with a direct help question defers transition so the helper answers first.
    say(controller,'你有什么办法帮我缓解一下吗？')
    assert controller.stage=='waiting_context' and controller.defer_collection_turns==1
    say(controller,'可以先试试深呼吸和把担心的事写下来。','assistant')
    # Next ordinary turn transitions smoothly into collecting.
    say(controller,'嗯，好一点了，昨晚还是没怎么睡着。')
    assert controller.stage=='collecting' and '情绪安慰始终第一优先' in controller.instructions()


@pytest.mark.parametrize('text',[
    '有时候情绪上来了，心里堵得慌，喘不过气。',
    '我今天有点难受。',
    '感觉身体不舒服，想继续慢慢说。',
])
def test_symptom_description_does_not_pause_collection(text):
    controller=core_controller('PHQ-9',4)
    say(controller,text)
    assert controller.stage=='collecting'
    assert controller.defer_collection_turns==0


@pytest.mark.parametrize('text',[
    '先停一下吧。','我想暂停。','我先歇一歇。',
    '我现在恐慌，真的没法继续回答了。',
])
def test_explicit_pause_request_still_pauses_collection(text):
    controller=core_controller('PHQ-9',4)
    say(controller,text)
    assert controller.stage=='paused'


def test_short_yes_to_is_it_almost_every_day_scores_three():
    from app.voice.screening import CORE_OPENERS,frequency_answer
    controller=core_controller('PHQ-9',4)
    say(controller,CORE_OPENERS['PHQ-9',4],'assistant')
    say(controller,'是不是几乎每天都会出现呀？','assistant')
    assert frequency_answer('对呀。',OPTIONS,'是不是几乎每天都会出现呀？')==3
    say(controller,'对呀。')
    assert controller.answers['PHQ-9:4']['value']==3


def test_colloquial_appetite_question_and_no_answer_survive_report(actors):
    from app.voice.collection_sources import attach_sources
    from app.voice.screening import save_result
    from app.robot_records import now
    user,_=actors
    controller=core_controller('PHQ-9',5)
    question=say(controller,'最近两周里，你会不会突然吃不下或者一下子吃很多？','assistant')
    answer=say(controller,'不会。')
    assert controller.question_key is None and controller.answers['PHQ-9:5']['value']==0
    question.occurred_at=answer.occurred_at=now()
    sid=user.create('colloquial-appetite',started_at=now()).json()['recording_session_id']
    assert user.send(sid,1,**question.wire()).status_code==201
    assert user.send(sid,2,**answer.wire()).status_code==201
    assert user.request('POST',f'/api/robot-records/sessions/{sid}/close',
        json={'ended_at':now(),'last_sequence_no':2}).status_code==200
    attach_sources(user.uid,sid,controller,{})
    assert save_result(user.uid,sid,controller)
    report=user.request('GET',f'/api/robot-insights/reports/template/{sid}')
    assert report.status_code==200
    assert report.json()['combined_score']['answered']==1
    assert report.json()['combined_score']['observed_score']==0


def test_colloquial_self_criticism_question_stays_scored_only_with_frequency():
    from app.voice.screening import frequency_answer
    text='最近两周，你会不会老是责怪自己，觉得自己很多地方都做得不好？'
    assert question_item(text,'PHQ-9')==6
    assert frequency_answer('不会。',OPTIONS,text) is None


@pytest.mark.parametrize('text,index',[
    ('最近两周你睡觉好不好',3),
    ('最近两周你睡得不踏实吗',3),
    ('最近两周你食欲怎么样',5),
    ('最近两周你会不会突然吃不下或者吃很多',5),
    ('最近两周你没什么兴致吗',1),
    ('最近两周你会不会责怪自己',6),
])
def test_colloquial_questions_without_asr_punctuation_keep_topic(text,index):
    assert question_item(text,'PHQ-9')==index


@pytest.mark.parametrize('text',[
    '最近两周你食欲很好有几天？',
    '最近两周你胃口不错有几天？',
    '最近两周你睡得很好有几天？',
])
def test_positive_frequency_question_does_not_reverse_symptom_score(text):
    assert question_item(text,'PHQ-9') is None


def test_overlapping_interest_and_energy_cues_follow_current_item():
    from app.voice.screening import CORE_OPENERS
    controller=core_controller('PHQ-9',4)
    question=say(controller,'最近两周，你有没有觉得没力气、提不起劲呢？','assistant')
    assert question_item(question.text,'PHQ-9') is None
    assert controller.question_key=='PHQ-9:4'
    say(controller,'有几天。')
    assert controller.answers['PHQ-9:4']['value']==1


def test_overlapping_current_item_remains_valid_in_report(actors):
    from app.robot_records import now
    from app.voice.collection_sources import attach_sources
    from app.voice.screening import save_result

    user,_=actors
    controller=core_controller('PHQ-9',4)
    question=say(controller,'最近两周，你有没有觉得没力气、提不起劲呢？','assistant')
    answer=say(controller,'有几天。')
    assert controller.answers['PHQ-9:4']['value']==1
    question.occurred_at=answer.occurred_at=now()
    sid=user.create('colloquial-overlap',started_at=now()).json()['recording_session_id']
    assert user.send(sid,1,**question.wire()).status_code==201
    assert user.send(sid,2,**answer.wire()).status_code==201
    assert user.request('POST',f'/api/robot-records/sessions/{sid}/close',
                        json={'ended_at':now(),'last_sequence_no':2}).status_code==200
    attach_sources(user.uid,sid,controller,{})
    assert save_result(user.uid,sid,controller)
    report=user.request('GET',f'/api/robot-insights/reports/template/{sid}')
    assert report.status_code==200
    assert report.json()['combined_score']['answered']==1
    assert report.json()['combined_score']['observed_score']==1


@pytest.mark.parametrize('stage',['paused','declined'])
def test_care_background_respects_collection_stop(stage):
    from app.voice.care_status import instructions
    prompt=instructions({'care_status':'followup','collection_status':stage,'needs_collection':True})
    assert '合适时再继续未答方向' not in prompt
    assert '不继续询问量表' in prompt


def test_sega_comfort_progress_is_not_locked_by_ordinary_symptom_words():
    from app.voice.screening import Screening
    controller=Screening(True,'sega-symptom')
    controller.core_only=controller.direct_collection=True
    controller.review_mode='post_session'
    controller.trigger_origin='sega_model'
    controller.concern(['sega-result'],'sega-followup-v1',['PHQ-9'])
    say(controller,'今天有点难受，胸口闷。')
    assert controller.stage=='waiting_context'
    say(controller,'有时候情绪上来会喘不过气。')
    assert controller.stage=='collecting'


@pytest.mark.parametrize('text,expected',[
    ('就是心里一直闷闷的，做什么都没力气。',False),
    ('我什么都做不好，我很没用。',False),
    ('再怎么努力也赶不上别人。',False),
    ('不知道该怎么面对明天。',False),
    ('不知道该怎么缓解这种难受。',False),
    ('你有什么解决方法吗？',True),
    ('我失眠怎么办？',True),
    ('聊聊别的吧',True),
    ('你能不能陪我聊聊？',True),
])
def test_question_or_help_requires_a_real_request(text,expected):
    from app.voice.screening import user_asks_question_or_help
    assert user_asks_question_or_help(text) is expected


def test_emotion_statement_preserves_the_next_spoken_scale_question():
    controller=core_controller('PHQ-9',2)
    statement='就是心里一直闷闷的，做什么都没力气。'
    say(controller,statement)
    assert controller.defer_collection_turns==0
    question=say(controller,'一直闷着提不起劲，整个人像被裹住一样。最近这两周里，大概有几天会觉得心情低落、没什么盼头呀？','assistant')
    assert controller.question_key=='PHQ-9:2'
    answer=say(controller,'最近两周大概有四五天这样吧。')
    assert controller.answers['PHQ-9:2']['value']==1
    assert controller.answers['PHQ-9:2']['question_context_id']==question.message_id
    assert controller.answers['PHQ-9:2']['evidence_ids']==[answer.message_id]


def test_deferred_answer_still_recognizes_a_question_already_spoken():
    controller=core_controller('PHQ-9',2)
    controller.defer_collection_turns=1
    controller.collection_feedback='先回应用户。'
    question=say(controller,'最近这两周里，大概有几天会觉得心情低落、没什么盼头呀？','assistant')
    assert controller.defer_collection_turns==0
    assert controller.collection_feedback is None
    assert controller.question_key=='PHQ-9:2'
    assert controller.question_context is question
    answer=say(controller,'最近两周大概有四五天这样吧。')
    assert controller.answers['PHQ-9:2']['value']==1
    assert controller.answers['PHQ-9:2']['question_context_id']==question.message_id
    assert controller.answers['PHQ-9:2']['evidence_ids']==[answer.message_id]


@pytest.mark.parametrize('reply,score',[
    ('完全没有。',0),('一天也没有。',0),('一次也没有。',0),('没有。',0),
    ('最近两周大概有四五天这样吧。',1),('这两周大概有三四天吧。',1),
    ('大概四五天这样。',1),('最近两周有五六天。',1),
    ('差不多五六天这样吧。',1),('偶尔几天吧。',1),('大概有几天吧。',1),
    ('差不多一半以上的天数吧。',2),('超过一半的天数吧。',2),
    ('大概十天左右吧。',2),('一周多吧。',2),('十来天吧。',2),
    ('几乎每天都这样。',3),('差不多每天吧。',3),('每天都这样。',3),
    ('七八天吧。',None),('我不确定有多少天。',None),
    ('可能几乎每天吧。',None),('不经常。',None),
])
def test_everyday_spoken_frequency_remains_bounded(reply,score):
    from app.voice.screening import frequency_answer
    question='最近两周，大概有几天觉得心情低落？'
    assert frequency_answer(reply,OPTIONS,question)==score


@pytest.mark.parametrize('reply,score',[
    ('最近两周大概有四五天这样吧',1),('这两周大概有三四天吧',1),
    ('差不多五六天这样吧',1),('大概十天左右吧',2),
    ('一周多吧',2),('十来天吧',2),('七八天吧',None),
])
def test_day_count_keeps_cross_band_answers_for_clarification(reply,score):
    from app.voice.screening import core_day_count
    assert core_day_count(reply)==score


@pytest.mark.parametrize('reply,score',[
    ('偶尔几天吧',1),('少数几天',1),('基本每天',3),
    ('差不多每天吧',3),('可能几乎每天吧',None),
    ('不太经常',None),('没有几天',None),('如果有几天',None),
])
def test_explicit_standard_frequency_avoids_guessing(reply,score):
    from app.voice.screening import explicit_frequency
    assert explicit_frequency(reply,OPTIONS)==score


@pytest.mark.parametrize('reply',[
    '我很开心。','我很难受。','朋友说他有几天低落。',
    '如果有五六天这样。','我不确定大概有几天。','不太经常。','没有几天。',
])
def test_spoken_frequency_rejects_emotion_only_and_uncertain(reply):
    from app.voice.screening import frequency_answer
    assert frequency_answer(reply,OPTIONS,'最近两周大概有几天心情低落？') is None


@pytest.mark.parametrize('answer,score',[
    ('一半吧，一半的天数。',2),('一半的天数',2),('一半天数',2),('一半的日子',2),
    ('大概一半的天数',2),('差不多一半的天数',2),('一半吧',2),
    ('没有没有。',0),('真没有',0),('确实没有',0),('并没有',0),('并没有这样',0),
    ('半天',None),('可能一半吧',None),('一半的天数？',None),('不到一半的天数',None)])
def test_spoken_half_days_and_repeated_negation(answer,score):
    from app.voice.screening import explicit_frequency,frequency_answer
    assert frequency_answer(answer,OPTIONS,'最近两周大概有几天睡不踏实？')==score
    if score is not None:assert explicit_frequency(answer,OPTIONS)==score


@pytest.mark.parametrize('answer',['不会。','不会呀','不会的','完全不会','并没有','并没有这样'])
def test_motor_and_self_criticism_denials_bind_correctly(answer):
    from app.voice.screening import frequency_answer
    q6='最近两周里，你会不会经常觉得自责、对自己失望？'
    q8='那最近两周里，会不会觉得自己说话、动作变慢，或者忍不住坐立不安、静不下来呢？'
    assert question_item(q8,'PHQ-9',preferred_index=6)==8
    for q in (q6,q8):assert frequency_answer(answer,OPTIONS,q)==0
    assert frequency_answer(answer,OPTIONS,'难道你不是没有这样的情况吗？') is None
