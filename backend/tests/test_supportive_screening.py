"""Supportive wording must retain item identity, score direction and safety priority."""
import pytest

from app.voice.screening import CORE_OPENERS, CUSTOM_OPTIONS, OPTIONS, TOPIC_CUES, ITEMS, question_item
from test_guided_screening import collect, say


def core_controller(scale, index):
    controller = collect([scale])
    controller.core_only = controller.direct_collection = True
    controller.preferred_item = (scale, index)
    return controller


@pytest.mark.parametrize('scale,index', CORE_OPENERS)
@pytest.mark.parametrize('value', range(4))
def test_supportive_question_preserves_item_frequency_and_safety(scale, index, value):
    controller = core_controller(scale, index)
    question = CORE_OPENERS[scale, index]
    assert '两周' in question
    assert any(cue in question for cue in TOPIC_CUES[scale][index-1])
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


WARM_PARAPHRASES = [
    ('PHQ-9',1,'平时喜欢的活动不太提得起兴致'),
    ('PHQ-9',1,'对喜欢的事不太提得起兴趣'),
    ('PHQ-9',2,'心情有点沉'),
    ('PHQ-9',2,'心情不太开心'),
    ('PHQ-9',3,'不太好入睡'),
    ('PHQ-9',3,'夜里容易醒'),
    ('PHQ-9',4,'精力不太够用'),
    ('PHQ-9',4,'身体有点累'),
    ('PHQ-9',5,'胃口不太好'),
    ('PHQ-9',5,'吃得偏多'),
    ('PHQ-9',6,'忍不住自责'),
    ('PHQ-9',6,'对自己有些失望'),
    ('PHQ-9',7,'注意力不太容易集中'),
    ('PHQ-9',7,'注意力不太集中'),
    ('PHQ-9',8,'说话或动作比平时慢一些'),
    ('PHQ-9',8,'说话或动作慢一些，或静不下心'),
    ('PHQ-9',9,'出现伤害自己的念头'),
    ('GAD-7',1,'心里有点紧张或焦虑'),
    ('GAD-7',2,'有些担忧不太容易停下来'),
    ('GAD-7',2,'有些担心不太容易控制住'),
    ('GAD-7',2,'担忧停不下来'),
    ('GAD-7',3,'对生活里各种不同的事情担心得比较多'),
    ('GAD-7',3,'为不同事情担忧过多'),
    ('GAD-7',4,'不太容易放松'),
    ('GAD-7',4,'不太容易真正放松下来'),
    ('GAD-7',5,'心里静不下来、不太容易安坐'),
    ('GAD-7',5,'烦躁得难以安坐'),
    ('GAD-7',6,'容易心烦'),
    ('GAD-7',6,'有点急躁'),
    ('GAD-7',7,'隐隐害怕好像有不太好的事情要发生'),
    ('GAD-7',7,'担心不好的事情会发生'),
]


@pytest.mark.parametrize('scale,index,wording',WARM_PARAPHRASES)
def test_warm_same_direction_questions_bind_only_the_intended_item(scale,index,wording):
    question=f'谢谢你愿意告诉我。最近两周里，大概有几天{wording}呢？'
    assert question_item(question,scale)==index
    assert question_item(question,'GAD-7' if scale=='PHQ-9' else 'PHQ-9') is None
    controller=core_controller(scale,index)
    asked=say(controller,question,'assistant')
    answer=say(controller,'有几天')
    saved=controller.answers[f'{scale}:{index}']
    assert saved['value']==1
    assert saved['question_context_id']==asked.message_id
    assert saved['evidence_ids']==[answer.message_id]


@pytest.mark.parametrize('question',[
    '最近两周有几天很开心？',
    '最近两周有几天能放松下来？',
    '最近两周有几天注意力很集中？',
    '最近两周有几天能控制住担忧？',
    '最近两周里有几天能停止担忧呢？',
    '最近两周里有几天觉得胃口很好呢？',
    '最近两周里有几天睡得很好呢？',
    '最近两周里有几天精力很充沛呢？',
    '最近两周里有几天做喜欢的事情很有兴致呢？',
    '最近两周里有几天对各种事情都能控制住担忧呢？',
    '最近两周里有几天对各种事情都不担心呢？',
])
def test_positive_opposite_direction_questions_cannot_score_distress(question):
    for scale in ('PHQ-9','GAD-7'):
        assert question_item(question,scale) is None
        controller=core_controller(scale,1)
        say(controller,question,'assistant');say(controller,'几乎每天')
        assert not controller.answers


@pytest.mark.parametrize('question',[
    '最近两周有几天睡不着，也有几天胃口不太好呢？',
    '最近两周有几天心情低落？最近两周有几天难以入睡？',
    '最近两周有几天不太容易控制担忧，同时为各种不同事情担心得比较多呢？',
    '最近两周有几天不太容易安坐，同时容易心烦呢？',
    '最近两周有几天担心不好的事情发生，同时不太容易控制住担忧呢？',
    '最近两周有几天难以放松，也有几天心情低落呢？',
    '最近两周有几天做事缺少兴趣或乐趣，同时有几天难以放松呢？',
    '最近两周有几天疲倦或缺乏精力，同时有几天睡不好呢？',
    '最近两周有几天感到紧张或焦虑，同时容易心烦呢？',
    '最近两周有几天睡不好，比如还有几天做喜欢的事提不起兴趣呢？',
])
def test_mixed_items_cannot_bind_a_single_frequency(question):
    for scale in ('PHQ-9','GAD-7'):
        assert question_item(question,scale) is None
        controller=core_controller(scale,1)
        say(controller,question,'assistant');say(controller,'有几天')
        assert not controller.answers


@pytest.mark.parametrize('scale,index',CORE_OPENERS)
def test_legacy_canonical_questions_keep_original_identity(scale,index):
    question=f'最近两周，{ITEMS[scale][index-1]}的情况有几天？'
    assert question_item(question,scale)==index
    assert question_item(question,'GAD-7' if scale=='PHQ-9' else 'PHQ-9') is None


@pytest.mark.parametrize('scale,index',CORE_OPENERS)
@pytest.mark.parametrize('value',range(4))
def test_pending_warm_restatement_preserves_value_and_item(scale,index,value):
    controller=core_controller(scale,index)
    say(controller,CORE_OPENERS[scale,index],'assistant')
    # Exercise the established candidate -> restatement -> user-confirmation
    # path separately from direct explicit-frequency collection.
    controller.direct_collection=False
    candidate=say(controller,OPTIONS[value])
    assert controller.pending==(value,candidate.message_id)
    prompt=controller.instructions()
    assert '谢谢你愿意和我分享' in prompt
    match=__import__('re').search(r'温和复述并邀请纠正：(.*?)贴近用户原话',prompt)
    assert match
    confirmation=match.group(1)
    assert question_item(confirmation,scale)==index
    assert question_item(confirmation,'GAD-7' if scale=='PHQ-9' else 'PHQ-9') is None
    restated=say(controller,confirmation,'assistant');confirmed=say(controller,'对')
    saved=controller.answers[f'{scale}:{index}']
    assert saved['value']==value
    assert saved['confirmation_context_id']==restated.message_id
    assert saved['evidence_ids']==[candidate.message_id,confirmed.message_id]


def test_instruction_phrases_and_clear_safety_opener_are_retained():
    assert set(CORE_OPENERS)=={(scale,i) for scale,count in [('PHQ-9',9),('GAD-7',7)] for i in range(1,count+1)}
    controller=core_controller('PHQ-9',9)
    prompt=controller.instructions()
    for phrase in ('无需再次征求量表同意','后台已根据对话线索','不暗示答案','不评价回答好坏',
                   '不能据此代填','安全相关问题保持清楚直接'):
        assert phrase in prompt
    assert CORE_OPENERS['PHQ-9',9] in prompt
    assert '伤害自己' in CORE_OPENERS['PHQ-9',9] and '死去' in CORE_OPENERS['PHQ-9',9]
    assert all(word not in opener for opener in CORE_OPENERS.values()
        for word in ('没有盼头','让人失望','可怕的事情','烦躁得难以安坐'))
    assert '保留问题的负向含义' not in prompt
    assert '不再额外叠加安慰' not in prompt
    controller.user_invited_questions=True
    assert '本轮依次了解多个' in controller.instructions()
    controller.collection_feedback='请温和补问一次'
    assert '请温和补问一次' in controller.instructions()
    controller.stage='paused'
    assert '按你的节奏来' in controller.instructions()
    controller.stage='complete'
    assert '继续温和倾听' in controller.instructions()
    controller.end_after_response=True
    assert '不再提问' in controller.instructions()


def test_extractor_prompt_accepts_same_direction_without_inverting_positive_frequency():
    from app.voice.answer_extractor import PROMPT
    for wording in ('不太提得起兴致','不太容易放松','胃口不太好','能放松','很开心','不能用14天减去'):
        assert wording in PROMPT
