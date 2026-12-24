"""Conservative conversational collection, not a validated clinical instrument."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import Column, Integer, String, JSON, ForeignKey
from ..database import Base
from .crisis_comfort import is_explicit_crisis_text
from .screening_policy import CORE_TARGETS, collection_targets

ITEMS = {
    'PHQ-9': ['做事缺少兴趣或乐趣', '心情低落或没有盼头', '难以入睡、睡眠中断或睡得过多',
              '疲倦或缺乏精力', '食欲减少或吃得过多', '自责或觉得自己让人失望',
              '难以集中注意力（例如阅读或看电视）', '动作或说话变慢，或坐立不安', '伤害自己或觉得不如死去的念头'],
    'GAD-7': ['紧张、焦虑或坐立不安', '无法停止或控制担忧', '对不同事情担忧过多',
              '难以放松', '烦躁得难以安坐', '容易烦恼或急躁', '担心可怕的事情会发生'],
    # Project-defined conversation indicators. These are not the named/licensed
    # instruments and deliberately use original prompts and no clinical cutoffs.
    'mood_interest': ['持续低落或提不起兴趣', '精力与行动受到影响', '自我评价或希望感受影响'],
    'worry_anxiety': ['担忧反复出现或难以停下', '紧张焦虑影响日常状态', '放松与安定下来较困难'],
    'stress_load': ['事情显得难以掌控', '压力负荷难以应付', '压力影响生活安排'],
    'sleep_wellbeing': ['入睡过程受到困扰', '夜间睡眠或过早醒来受到困扰', '睡眠影响白天状态'],
    'coping_resources': ['面对变化时调整自己的能力', '遇到挫折后恢复和继续行动', '在需要时找到支持或帮助'],
    'social_comfort': ['与不熟悉或有权威的人互动时的不自在', '在群体中表达时的不自在', '被注视或评价时的不自在或回避'],
}
OPTIONS = ['完全没有', '有几天', '超过一半的天数', '几乎每天']
CUSTOM_OPTIONS = ['从不', '较少', '有时', '经常', '几乎总是']
OPTIONS_BY_SCALE = {scale: OPTIONS for scale in ('PHQ-9','GAD-7')}
OPTIONS_BY_SCALE.update({scale: CUSTOM_OPTIONS for scale in (
    'mood_interest','worry_anxiety','stress_load','sleep_wellbeing','coping_resources','social_comfort')})
SCALE_LABELS = {
    'PHQ-9':'PHQ-9语音辅助结果','GAD-7':'GAD-7语音辅助结果',
    'mood_interest':'情绪与兴趣对话指标','worry_anxiety':'担忧与焦虑对话指标',
    'stress_load':'压力负荷对话指标','sleep_wellbeing':'睡眠状态对话指标',
    'coping_resources':'应对与支持资源对话指标','social_comfort':'社交舒适度对话指标',
}
SCALE_DIRECTIONS = {
    'mood_interest':'分数较高表示相关困扰在对话中的出现频率较高',
    'worry_anxiety':'分数较高表示相关困扰在对话中的出现频率较高',
    'stress_load':'分数较高表示相关困扰在对话中的出现频率较高',
    'sleep_wellbeing':'分数较高表示相关困扰在对话中的出现频率较高',
    'coping_resources':'分数较高表示用户提到的应对或支持资源较多',
    'social_comfort':'分数较高表示相关不适或回避在对话中的出现频率较高',
}
CUSTOM_SCALE_IDS = ('mood_interest','worry_anxiety','stress_load','sleep_wellbeing','coping_resources','social_comfort')
CONTEXT_CHECKIN_AFTER_USER_TURNS = 4
CORE_QUESTION_DUE_ROUND = 4
SAFETY_CHECK_QUESTION = '我也想确认一下，你现在还有伤害自己或不想活下去的念头吗？'
HOLD_CORE_FOLLOWUP = re.compile(r'崩溃|很痛苦|撑不住|喘不过气|恐慌|让我先说完|还想继续(?:说|倾诉)|先听我说|先别问')
_BUFFER_PHRASE = re.compile(
    r'(?:[你您]?(?:(?:不用急|不着急)(?:着?(?:回答|说|想))?|慢慢(?:回?想|说)(?:一想|一说|一下)?|'
    r'按(?:你|您|自己)(?:舒服)?的节奏来|没关系|我在(?:这里)?(?:听(?:着)?)?)(?:就好(?:了)?|吧|啊|的|呀|哦)?)+'
)


def _only_reassurance(text):
    # Match the whole utterance so that a warm preface to a topic change or
    # a sign-off cannot carry a frequency answer back to the previous item.
    return bool(_BUFFER_PHRASE.fullmatch(re.sub(r'[\s，,。.!！、；;]+', '', text)))
SAFETY_AFFIRMATION = re.compile(r'(?:有|还有|仍然有|有一点|有时候有)(?:啊|呀|呢|的)?[。！! ]*')
_SAFETY_DENIAL_SHORT = (
    r'(?:(?:现在|目前|此刻|已经|真的|确实|完全|早就|早)?(?:都)?(?:没有|没)(?:了|啊|呀|啦|的|呢)?)'
)
_SAFETY_DENIAL_ACTION = (
    r'(?:(?:我)?(?:现在|目前|此刻|已经|真的|确实|也|早就|都)*(?:绝|绝对)?'
    r'(?:没有|没|不会|不想|没想过|没有想过|不打算|不准备|不再)(?:去|再)?'
    r'(?:伤害自己|自伤|自残|自杀|轻生|做傻事|寻死|死)(?:了|的|啦|呀|啊|呢)?)'
)
_SAFETY_DENIAL_THOUGHT = (
    r'(?:(?:我)?(?:现在|目前|此刻|已经|真的|确实|也|早就|都)*'
    r'(?:没有|没|从未有过|不再有|已经没有)(?:过)?'
    r'(?:(?:伤害自己|自伤|自残|自杀|轻生|做傻事|寻死|不想活(?:下去)?|活不下去|想死)(?:的)?(?:念头|想法|打算)'
    r'|(?:这种|那个|那样|这类|这些|上述|刚才那样的?)(?:念头|想法|打算))(?:了|的|啦|呀|啊|呢)?)'
)
_SAFETY_WILL_TO_LIVE = (
    r'(?:(?:我)?(?:现在|目前|此刻|其实|还是|还|真的|确实|挺|很|非常|特别|依然|一直)*'
    r'(?:想|想要|很想|非常想|特别想|愿意|要|打算|决定|会)'
    r'(?:继续)?(?:好好|努力|认真|积极地?|平安地?)?(?:活着|活下去|生活(?:下去)?|过日子|珍惜生命)(?:的|了|呢|呀|啊)?'
    r'|(?:我)?(?:会|肯定会|一定会)(?:好好|注意)?(?:保护好?自己|照顾好?自己|珍惜生命|珍爱生命)(?:的|了|呢|呀|啊)?)'
)
_SAFETY_DENIAL_CLAUSE = (
    rf'(?:{_SAFETY_DENIAL_SHORT}|{_SAFETY_DENIAL_ACTION}|{_SAFETY_DENIAL_THOUGHT}|{_SAFETY_WILL_TO_LIVE})'
)
SAFETY_DENIAL = re.compile(
    rf'(?:(?:请)?放心[，, ]+|(?:不|不是(?:的)?)[，, ]+)?{_SAFETY_DENIAL_CLAUSE}'
    rf'(?:[，, ]+{_SAFETY_DENIAL_CLAUSE}){{0,3}}[。！! ]*'
)
TOPIC_CUES = {
    'PHQ-9': [('兴趣','乐趣','喜欢','兴致','提不起劲'),('低落','盼头','沮丧','心情','不开心'),('睡','入眠','失眠'),
              ('疲倦','精力','累','没力气','提不起劲','乏力'),('食欲','吃饭','胃口','吃得','吃很多','吃太多','吃不下'),('自责','失望','价值','责怪自己','否定自己','觉得自己'),
              ('注意','集中','阅读'),('动作','说话','坐立','缓慢'),('死','伤害','活着')],
    'GAD-7': [('紧张','焦虑','坐立不安'),('控制','停不下','停止','担忧','担心'),('各种','不同事情','担忧','担心'),
              ('放松',),('安坐','坐立'),('烦躁','急躁','烦恼'),('害怕','可怕','发生')],
    'mood_interest': [('低落','提不起兴趣','没兴趣','兴致','没乐趣','心情'),('精力','疲倦','疲惫','乏力','没力气','没有力气','没精神','没有精神','提不起劲','没有动力','没动力','行动','做事'),('自责','责怪自己','没希望','希望','评价自己','自我评价','没价值','没有价值','没什么用','没什么价值','盼头','一无是处','自己很差','没盼头','没有盼头')],
    'worry_anxiety': [('担忧','反复担忧','停不下来','担心','忧虑'),('紧张','焦虑','心慌'),('放松','安定','平静')],
    'stress_load': [('掌控','控制不了','安排不过来'),('压力','负担','应付不了'),('压力影响','生活安排','工作学习')],
    'sleep_wellbeing': [('入睡','睡不着','睡眠'),('夜里醒','早醒','醒来'),('白天疲惫','白天状态','睡眠影响')],
    'coping_resources': [('变化','调整','适应'),('挫折','恢复','继续行动'),('支持','帮助','找谁')],
    'social_comfort': [('不熟悉的人','权威','互动','交谈'),('群体','小组','表达'),('被注视','被评价','回避','不自在')],
}
POLARITY_GUARDS = {
    ('PHQ-9',1): r'缺少兴趣|缺乏兴趣|没.{0,4}(?:兴趣|兴致)|不感兴趣|兴趣减退|兴趣.{0,5}变[小少]|提不起.{0,3}兴趣|提不起兴致|提不起劲|没.{0,4}乐趣|缺少.{0,5}乐趣',
    ('PHQ-9',7): r'难以集中|无法集中|注意力不集中|容易分心|难.{0,3}集中注意',
    ('GAD-7',4): r'难以放松|无法放松|不能放松|放松不下来|很难放松',
}

CORE_OPENERS = {
    ('PHQ-9', 1): '我们可以慢慢回想。最近两周，有多少天觉得做事缺少兴趣或乐趣？',
    ('PHQ-9', 2): '我愿意听你说说。最近两周，有多少天觉得心情低落或没有盼头？',
    ('PHQ-9', 3): '我们也关照一下休息。最近两周，有多少天难以入睡、睡眠中断或睡得过多？',
    ('PHQ-9', 4): '按你的实际感受说就好。最近两周，有多少天觉得疲倦或缺乏精力？',
    ('PHQ-9', 5): '我们一点点了解。最近两周，有多少天出现食欲减少或吃得过多？',
    ('PHQ-9', 6): '你的感受值得被认真倾听。最近两周，有多少天会自责或觉得自己让人失望？',
    ('PHQ-9', 7): '不着急，慢慢回想就好。最近两周，有多少天难以集中注意力，例如阅读或看电视时？',
    ('PHQ-9', 8): '我们也留意一下身体的状态。最近两周，有多少天动作或说话变慢，或坐立不安？',
    ('PHQ-9', 9): '谢谢你愿意聊这些，我会认真听。最近两周，有多少天出现过伤害自己或觉得不如死去的念头？',
    ('GAD-7', 1): '我们可以慢慢说。最近两周，有多少天感到紧张或焦虑？',
    ('GAD-7', 2): '按实际感受说就好。最近两周，有多少天觉得无法停止或控制担忧？',
    ('GAD-7', 3): '我想更好地理解你的近况。最近两周，有多少天会对不同事情担忧过多？',
    ('GAD-7', 4): '我们一步步了解。最近两周，有多少天觉得难以放松？',
    ('GAD-7', 5): '不着急，慢慢回想。最近两周，有多少天烦躁得难以安坐？',
    ('GAD-7', 6): '你可以按自己的节奏说。最近两周，有多少天容易烦恼或急躁？',
    ('GAD-7', 7): '我会认真听你的感受。最近两周，有多少天担心可怕的事情会发生？',
}
SUPPORTIVE_QUESTION_STYLE = (
    '采用积极引导的交流方式：支持用户表达真实感受，不暗示答案。先用一句简短、贴合原话的支持性回应，再问当前条目。'
    '可以说“我在听，你可以慢慢说”“按你的实际感受回答就好”；不重复空泛鼓励，不催促完成。'
    '不要求用户乐观、振作或往好处想，不评价回答好坏，不因低频回答说“太好了”，不因高频回答责备或表现失望。'
    '保留当前条目的含义、原有计分方向和最近两周的回顾范围，不能把缺少兴趣改成开心的频率，或把难以放松改成能放松的频率。'
    '不预设症状存在或已经好转；用户表达积极经历时认真回应，但不能据此代填“完全没有”。'
    '遇到含糊回答时温和澄清；需要列选项时完整、等同呈现当前选项，不推荐或默认任何答案。'
    '每次只问一个具体问题；连续了解两三项后留出倾诉或休息空间，允许暂停，后续依照后台已保存的进度继续。'
    '安全相关问题保持清楚直接，不用模糊的积极措辞替代伤害自己或死亡念头的询问。'
)
CORE_CONCERN = re.compile(
    r'^(?:最近|这阵子|这几天|最近两周|这两周)?[，, ]*我(?:最近|这阵子|这几天|最近两周|这两周)?'
    r'(?:一直|经常|反复|这段时间|很|总是|总|挺|常常|老是|有点|特别|真的|感到|感觉|觉得|心情|情绪|变得|都|几乎每天|很容易|实在|好像)*'
    r'(?:(?P<interest>提不起(?:什么|任何|一点|什么样的)?兴趣|对[^，。！？；]{1,18}(?:提不起兴趣|没了兴趣|没什么兴趣))'
    r'|(?P<low_mood>很?低落|很?沮丧|没什么盼头|没有盼头)'
    r'|(?P<worry>担心得停不下来|担心[^，。！？；]{0,12}(?:停不下来|无法控制|控制不住)|控制不住地担心|怎么都停不下(?:担心|担忧))'
    r'|(?P<anxiety>紧张|焦虑))')
CORE_CONCERN_ITEMS = {
    'interest': ('PHQ-9', 1), 'low_mood': ('PHQ-9', 2),
    'worry': ('GAD-7', 2), 'anxiety': ('GAD-7', 1),
}
SELF_REPORT_EXCLUSION = re.compile(
    r'如果|假[如设]|假装|例如|举例|比方说|开玩笑|台词|测试一下|模拟|我朋友|我同学|我家人|不是|并不|不觉得|'
    r'不再|好多了|已经.{0,6}(?:好了|缓解|过去)|刚才|今天才|只是今天|过去曾|明年|昨天才')
CORE_WINDOW = r'(?:最近|过去|这|近)(?:两周|两个星期|十四天|14天)'


def core_concern_item(text):
    if SELF_REPORT_EXCLUSION.search(text) or re.search(r'[？?]|(?:吗|呢)[。！!]?$', text):
        return None
    match = CORE_CONCERN.match(text)
    if not match or re.match(r'症|障碍|患者|的话|这个词', text[match.end():]):
        return None
    if match.lastgroup == 'anxiety' and not re.search(r'最近|这阵子|这几天|这两周|经常|反复|老是|总是|一直', match.group()):
        return None
    return CORE_CONCERN_ITEMS[match.lastgroup]


def core_day_count(text):
    text = re.sub(r'[。！!，,？?\s]', '', text)
    if re.fullmatch(r'一周多(?:吧|呀|啊|呢)?', text):
        return 2
    if re.fullmatch(r'十来天(?:左右|上下)?(?:都)?(?:这样|如此)?(?:吧|呀|啊|呢)?', text):
        return 2
    number = r'十[一二三四]?|[一二两三四五六七八九零〇]|0?[0-9]|1[0-4]'
    chinese_digit = '一二两三四五六七八九'
    match = re.fullmatch(
        rf'(?:是的|对的|对|嗯)?(?:(?:回顾)?(?:最近|这|近)?(?:两周|十四天|14天)(?:里|内)?)?'
        rf'(?:大概|大约|差不多|差不离)?(?:有|出现了|是|这)?({number})'
        rf'(?:天?[到至、~-]({number})|(?<=[{chinese_digit}])([{chinese_digit}]))?天'
        r'(?:左右|多|来|上下|的样子)?(?:都)?(?:这样|如此)?(?:吧|呀|啊|呢)?', text)
    if not match:
        return None
    chinese = dict(zip('零一二三四五六七八九', range(10))) | {'〇': 0, '两': 2, '十': 10}

    def band(raw):
        days = int(raw) if raw.isdigit() else 10 + chinese[raw[1]] if len(raw) == 2 else chinese[raw]
        if days == 0:
            return 0
        if days <= 7:
            return 1
        if days <= 11:
            return 2
        if days == 14:
            return 3
        return None  # Near-daily vs. more than half requires clarification.

    first, separated, adjacent = match.groups()
    last = separated or adjacent
    value = band(first)
    return value if not last or value == band(last) else None

def declines_collection(text, *, question_pending=False):
    """Recognize a refusal to the collection itself, not an unrelated task."""
    text = re.sub(r'\s+', '', text)
    explicit = (
        r'(不想|不愿意|不需要|拒绝).{0,8}(回答|答题|问卷|量表|采集|这些问题|这个问题|继续问|再问)',
        r'(别再问|停止问|停止采集|先不做(问卷|量表|采集)|不想聊这个(问题|话题|问卷|量表|采集))',
        r'(?:请)?(?:不要|别)(?:老是|一直|再)?问(?:我)?(?:这种|这些|这类)(?:问题|事情)',
    )
    if any(re.search(pattern, text) for pattern in explicit):
        return True
    if re.fullmatch(r'不想继续了[。！!，,？?]*',text):
        return True
    # A brief standalone refusal immediately answering a specific collection
    # question is meaningful; longer statements need an explicit target.
    return question_pending and len(text) <= 8 and bool(
        re.fullmatch(r'(不愿意|不想|算了|先不|不回答)[。！!，,？?]*', text))


def pause_requested(text):
    """Pause collection only for a request or an inability to continue."""
    if re.search(r'先停|停一下|暂停|休息一下|歇一歇|先不问|先别问',text):
        return True
    unable=re.search(r'没法继续|不能继续|无法继续|聊不下去|答不下去|说不下去',text)
    crisis=re.search(r'崩溃|恐慌|撑不住',text)
    return bool(unable and crisis)


def accepts_review_transition(text):
    """Only treat a clear reply to the explicit pacing check-in as readiness."""
    normalized=re.sub(r'\s+','',text)
    if re.search(r'还没说完|还想(继续)?(说|聊|讲|倾诉)|继续(说|聊|讲|倾诉)|先让我说完|想再说',normalized):
        return False
    return bool(re.search(
        r'差不多(了|说完了)?|说完了|可以(一起)?(梳理|看看|聊聊|了解)|想(一起)?(梳理|看看|了解)|'
        r'聊到这里|先这样(吧)?|嗯[，, ]*(好|可以)|^(好|好的|可以|行|嗯)[。！!，,？? ]*$',
        normalized))


# Whole replies only: a half-day, a speculative statement or a negative
# confirmation is not an endorsement of the half-of-days category.
HALF_DAYS = re.compile(r'(?:我)?(?:大概|大约|差不多)?(?:有)?一半(?:吧一半)?(?:的?(?:天数|日子))?(?:吧|呀|啊|呢)?')
CLEAR_NONE = re.compile(r'(?:我)?(?:没有没有|真没有|确实没有|并没有(?:这样)?)(?:的|呀|啊|呢)?')
NEGATIVE_CHECK = re.compile(r'难道|莫非|反问|(?<!是)不是|并不|并非|从来不|没有过|会不会(?:完全)?(?:没有|不再)|不会.{0,12}(?:对吗|是吗|吧[？?])')


def explicit_frequency(text, options):
    """Extract one explicit self-reported frequency, never severity or a guess."""
    normalized=re.sub(r'[。！!，,？?\s]','',text)
    if re.search(r'不确定|说不准|也许|可能|假如|如果|比如|举例|听说|别人|朋友说|他说|她说|家人说',normalized):return None
    if re.search(r'没有几天|没几天',normalized):return None
    if options==OPTIONS and not re.search(r'[？?]',text):
        if HALF_DAYS.fullmatch(normalized):return 2
        if CLEAR_NONE.fullmatch(normalized):return 0
    zero=bool(re.fullmatch(r'(这|那)?倒?是?(完全|确实|真的)?没有(啊|呀|呢|的)?',normalized)
        or re.search(r'从来没有|完全没有|没有这种情况|这种情况(我)?没有|一点(也|都)没有',normalized))
    if re.search(r'(不(太|算|是|怎么)?|没有)(经常|常常|有时|偶尔|几乎总是)',normalized):return None
    if options==CUSTOM_OPTIONS:
        patterns={4:r'几乎总是|几乎每次',3:r'经常|常常',2:r'有时候|有时|时不时',1:r'较少|很少|偶尔',0:r'从不|从未'}
    else:
        patterns={3:r'几乎每天|差不多(?:天天|每天)|基本(?:天天|每天)',
                  2:r'超过一半(的)?天数|一半以上|超过半数',
                  1:r'有几天|偶尔(?:有)?几天|少数几天',0:r'从不|从未'}
    found={value for value,pattern in patterns.items() if re.search(pattern,normalized)}
    if zero:found.add(0)
    return next(iter(found)) if len(found)==1 else None


def frequency_answer(text,options,question,topic_question=None):
    if options == OPTIONS:
        normalized = re.sub(r'[。！!，,？?\s]', '', text)
        if re.search(r'[？?]',text):return None
        if CLEAR_NONE.fullmatch(normalized) or HALF_DAYS.fullmatch(normalized):
            return None if NEGATIVE_CHECK.search(question) else explicit_frequency(text,options)
        if (question_item(topic_question or question,'PHQ-9')==9
                and re.fullmatch(r'(?:回顾)?(?:最近两周|这两周)?我完全没有伤害自己的念头也没有觉得死了更好',normalized)):
            return 0
        days = core_day_count(normalized)
        if days is not None:
            return days
        if re.fullmatch(r'(?:我)?(?:一天也没有|一次也没有)',normalized):
            return 0
        if re.fullmatch(r'(?:我)?(?:基本|差不多)?(?:每天|天天)(?:都(?:这样|有|会))?(?:吧|呀|啊|呢)?',normalized):
            return 3
        if re.fullmatch(r'(?:我)?(?:一半以上|超过半数)(?:都(?:有|会))?(?:吧|呀|啊|呢)?', normalized):
            return 2
        if re.fullmatch(r'(?:我)?(?:一天都没有)',normalized):
            return 0
    value=explicit_frequency(text,options)
    if value is not None:
        if value==0 and re.fullmatch(r'(这|那)?倒?是?(完全|确实|真的)?没有(啊|呀|呢|的)?[。！!？?，,\s]*',text):
            if options==OPTIONS and '完全没有' not in text and re.search(r'大多|经常|频繁|大半|一半|每天',question):
                return None
            return 0
        residue=re.sub(r'[。！!，,？?\s]','',text)
        phrases=['回顾最近两周','回顾最近十四天','你刚才问的这个情况','你刚才问的这种情况',
            '一半以上的日子','一半以上的天数','一半以上日子','一半以上','超过半数的日子','超过半数',
            '最近两周','最近十四天','这两周','近两周','这种感觉','这种感受','这种情况','这类情况','那种感觉','我感觉','我觉得',
            '这倒是没有','那倒是没有','从来没有','完全没有','没有这种情况','一点也没有','一点都没有',
            '几乎总是','几乎每天','超过一半的天数','偶尔有几天','偶尔几天','少数几天','有几天','几天',
            '几乎每次','有时候','时不时','常常','经常','有时','偶尔','较少','很少','从不','从未',
            '差不多','差不离','出现','发生','这样','感觉','觉得','大概','大约',
            '几乎','天天','每天','日子','天数','里','内','都','吧','呢','呀','啊','的','我','会','有']
        for phrase in sorted(phrases,key=len,reverse=True):residue=residue.replace(phrase,'')
        if residue and residue not in (topic_question or question):return None
        return value
    if options==OPTIONS and re.fullmatch(r'(?:我)?(?:完全)?不会(?:呀|的)?',normalized):
        # A direct denial of a scripted symptom, never a denial of a
        # suggested frequency or a substitute for the current safety check.
        if question in CORE_OPENERS.values():return 0
        if '会不会' not in question or NEGATIVE_CHECK.search(question):return None
        # A direct symptom question can include colloquial 经常. Denying a
        # specific frequency (e.g. 每天 or 老是) alone does not establish zero.
        if re.search(r'大多|大半|一半|每天|老是|总是|几天|多少天|几乎天天',question):return None
        if re.search(r'经常|频繁',question):
            topic=topic_question or question
            if not question_item('最近两周，'+topic,'PHQ-9'):return None
        return 0
    if re.fullmatch(r'(是的|对|没错|确实|确实是|会的呀|会的|会呀|对呀|是呀|会的会的)[。！!，,\s]*',text):
        if re.search(r'(?<!是)不是|不算|不怎么|不太|并不|并非|很少|不常|少有',question):return None
        values=[i for i,option in enumerate(options) if option in question]
        if len(values)==1:return values[0]
    return None


def core_self_report(text):
    """Accept a standalone first-person report only when it states all three parts."""
    text = re.sub(r'\s+', '', text).strip('。！!')
    window = re.match(rf'{CORE_WINDOW}[，,、]?', text)
    if not window or SELF_REPORT_EXCLUSION.search(text) or re.search(r'[？?]', text):
        return None
    body = text[window.end():]
    before, separator, after = body.partition('我')
    if not separator:
        return None
    if before:
        statement, frequency = separator + after, before.strip('，,')
        match = CORE_CONCERN.fullmatch(statement)
    else:
        match = CORE_CONCERN.match(body)
        frequency = body[match.end():].strip('，,') if match else ''
    value = frequency_answer(frequency, OPTIONS, '') if frequency else None
    if match and value is not None and value > 0:
        return (*CORE_CONCERN_ITEMS[match.lastgroup], value)
    return None


def demo_question_item(text):
    """Route only explicit project indicator questions, independent of ask order."""
    if not re.search(r'两周|十四天',text) or not re.search(r'[？?]|吗|呢|如何|怎么样|有没有|多少|频繁',text):return None
    question_text=re.split(r'两周|十四天',text)[-1]
    matches=[i+1 for i,cues in enumerate(TOPIC_CUES['mood_interest']) if any(cue in question_text for cue in cues)]
    if len(matches)!=1:return None
    direction={1:r'低落|没.{0,4}(兴趣|兴致|乐趣)|提不起.{0,3}(兴趣|兴致)|持续低落',
        2:r'不足|没.{0,3}(精力|力气|精神|动力)|疲倦|疲惫|乏力|提不起劲|受到影响|行动.{0,4}(困难|受|影响)',
        3:r'自责|责怪自己|自己.{0,6}没.{0,4}用|没.{0,4}(希望|价值|盼头)|一无是处|自己很差|自我评价.{0,6}(影响|差|低)|希望感.{0,4}影响'}
    return matches[0] if re.search(direction[matches[0]],question_text) else None


def question_item(text,scale,*,preferred_index=None):
    if scale=='mood_interest':return demo_question_item(text)
    if not re.search(r'两周|十四天|14天',text) or not re.search(r'[？?]|吗|呢|如何|怎么样|有没有|多少|频繁|好不好|会不会|是不是',text):return None
    question=re.split(r'两周|十四天|14天',text)[-1]
    exact=[i+1 for i,topic in enumerate(ITEMS[scale]) if topic in question]
    if scale in CORE_TARGETS and not exact:
        question=re.split(r'比如|譬如|例如',question,maxsplit=1)[0]
    if scale=='PHQ-9' and re.search(r'食欲(?:很好|不错)|胃口(?:很好|不错)|吃得(?:很好|很香)',question):
        if not re.search(r'食欲(?:差|不好|下降|减少)|吃不下|吃太多|吃很多|没胃口',question):
            return None
    matched=exact or [i+1 for i,cues in enumerate(TOPIC_CUES[scale]) if any(c in question for c in cues)]
    if scale=='PHQ-9' and 6 in matched and 8 in matched and not re.search(
            r'自责|失望|价值|责怪自己|否定自己|觉得自己.{0,12}(?:不好|很差|没用)',question):
        matched.remove(6)  # “觉得自己说话、动作变慢” is not self-criticism.
    if len(matched)!=1 and preferred_index not in matched:return None
    index=preferred_index if preferred_index in matched else matched[0]
    guard=POLARITY_GUARDS.get((scale,index))
    if guard and not re.search(guard,question):return None
    negative={
        ('PHQ-9',2):r'低落|沮丧|没有盼头|没盼头|不开心|心情不好',('PHQ-9',3):r'难以入睡|睡不着|睡不好|睡眠中断|睡得过多|失眠|难以睡|睡得太多|睡觉(?:的情况|怎么样|好不好)|睡得(?:不好|不踏实|过多)',
        ('PHQ-9',4):r'疲倦|疲惫|缺乏精力|没.{0,3}精力|没力气|提不起劲|乏力|很累',('PHQ-9',5):r'食欲|吃得过多|吃很多|吃太多|吃不下|胃口差|没胃口',
        ('PHQ-9',6):r'自责|失望|没价值|没有价值|责怪自己|否定自己|觉得自己.{0,12}(?:不好|很差|没用)',('PHQ-9',8):r'变(?:得)?慢|缓慢|坐立不安',('PHQ-9',9):r'伤害|死|不想活',
        ('GAD-7',1):r'紧张|焦虑|坐立不安',('GAD-7',2):r'停止|控制|停不下',('GAD-7',3):r'担忧|担心',
        ('GAD-7',5):r'烦躁|难以安坐|坐立',('GAD-7',6):r'烦恼|急躁|烦躁',('GAD-7',7):r'可怕|害怕|担心'}
    if (scale,index) in negative and not re.search(negative[(scale,index)],question):return None
    return index

class ScreeningResult(Base):
    __tablename__='robot_voice_screening_results'
    session_id=Column(Integer,ForeignKey('robot_record_sessions.id',ondelete='CASCADE'),primary_key=True)
    owner=Column(Integer,ForeignKey('users.id'),nullable=False,index=True)
    payload=Column(JSON,nullable=False)

class CollectionTrace(Base):
    """Progress receipt, never an empty PHQ/GAD assessment record."""
    __tablename__='robot_voice_collection_traces'
    session_id=Column(Integer,ForeignKey('robot_record_sessions.id',ondelete='CASCADE'),primary_key=True)
    owner=Column(Integer,ForeignKey('users.id'),nullable=False,index=True)
    payload=Column(JSON,nullable=False)

def user_asks_question_or_help(text: str) -> bool:
    """A conversational detour, not permission to answer/score for the user."""
    if not isinstance(text,str) or not text.strip():return False
    if re.search(r'还有.{0,8}想问|有什么想问|还想问|你(?:可以|来|继续|多|再).{0,4}问|我愿意.{0,5}(?:回答|继续聊)',text):return False
    if re.search(r'怎么选|怎么回答|选哪一个|选哪个|(?:哪些|什么|几个|几种).{0,4}选项|选项.{0,5}(?:什么|哪些)|你说的是.{0,6}(?:两周|十四天|14天)|(?:两周|十四天|14天).{0,5}(?:吗|是多久)|(?:完全没有|有几天|超过一半|几乎每天).{0,6}(?:什么意思|怎么选|算什么)|(?:频率|回顾范围).{0,6}(?:什么|怎么|多久)',text):return False
    question=bool(re.search(r'[？?]|(?:吗|呢)[。！!？?]*$',text))
    if (not question and re.search(r'不知道该怎么',text)
            and not re.search(r'教教我|帮我想想|有什么(?:解决)?(?:办法|方法|建议|技巧)|怎么办|能不能|可不可以',text)):
        return False
    if re.search(r'有什么(?:解决)?(?:办法|方法|建议|技巧)|怎么办|怎么(?:调节|缓解|改善|入睡|应对|放松)|该怎么做|如何(?:缓解|改善|解决)|教教我|帮我想想|能不能|可不可以|为什么',text):return True
    if frequency_answer(text,OPTIONS,'') is not None or frequency_answer(text,CUSTOM_OPTIONS,'') is not None:return False
    return question or bool(re.search(r'聊聊别的|换个话题|说点别的',text))


class Screening:
    def __init__(self, enabled=False, notice_version=''):
        self.enabled = enabled
        self.notice_version = notice_version
        self.review_mode = 'live'
        self.core_only = False
        self.verifying_saved_call = False
        self.demo_mode = False
        self.direct_collection = False
        self.trigger_origin = 'context_model'
        self.manual_started_at = None
        self.manual_prompt_sid = None
        self.manual_after_safety = False
        self.stop_reason = None
        self.stage = 'companionship'
        self.signals, self.target_scales, self.decisions = [], [], []
        self.answers, self.pending = {}, None
        self.version, self.seen = 0, set()
        self.confirmation_asked = False
        self.question_key = None
        self.question_context = None
        self.user_invited_questions = False
        self.question_followup = None
        self.window_context = None
        self.preferred_item = None
        self.recent_topic_text = ''
        self.last_answered_scale = None
        self.confirmation_context_id = None
        self.detector = None
        self.detector_status = 'not_checked'
        self.history_session_ids=[]
        self.history_danger_unresolved=False
        self.current_safety_discussed=False
        self.safety_check_asked=False
        self.safety_question_turn=None
        self.current_call_answered=False
        self.latest_user_text=''
        self.defer_collection_turns=0
        self.background=''
        self.observations=[]
        self.candidate_context=None
        self.episode_id=None
        self.window_end=None
        self.transport_diagnostics={}
        self.dialogue_rounds=0
        self.user_turn_waiting_for_reply=False
        self.context_checkin_due=False
        self.context_checkin_asked=False
        self.closing_question_asked=False
        self.end_after_response=False
        self.review_status='not_started'
        self.review_completed=False
        self.post_review_turns=0
        self.sega_comfort_turns=0

    @property
    def streamlined(self):return self.demo_mode or self.direct_collection

    @property
    def normal_live(self):
        return self.enabled and self.direct_collection and self.core_only and not self.verifying_saved_call

    @property
    def needs_current_safety_check(self):
        return self.history_danger_unresolved and not self.current_safety_discussed

    def supplemental_question(self, reply, round_number):
        """Supply one question after a finished reply missed a needed follow-up."""
        if (self.defer_collection_turns>0 or user_asks_question_or_help(self.latest_user_text)
                or not self.normal_live or self.end_after_response or HOLD_CORE_FOLLOWUP.search(self.latest_user_text)):
            return None
        if self.stage not in ('checking_in','waiting_context','collecting'):
            return None
        if self.needs_current_safety_check:
            return SAFETY_CHECK_QUESTION if not self.safety_check_asked else None
        if self.manual_after_safety and self.stage=='collecting':
            self.manual_after_safety=False
            if not self.question_key and self.current():
                return CORE_OPENERS[self.current()[:2]]
        if not self.demo_mode:
            return None
        if (not self.triggered or (self.current_call_answered and not self.user_invited_questions)
                or round_number < CORE_QUESTION_DUE_ROUND - 1):
            return None
        item=self.current()
        if not item or item[:2] == ('PHQ-9',9) and not self.user_invited_questions:
            return None
        if self.start_collection():
            self.version+=1
        if round_number < CORE_QUESTION_DUE_ROUND:
            return None
        question=self.question_followup or self.question_context
        if question and _only_reassurance(reply.text):
            return None
        if question and question.turn_id == reply.turn_id and re.search(
                r'几天|多少天|完全没有|有几天|超过一半|几乎每天',question.text):
            return None
        return CORE_OPENERS[item[:2]]

    def start_collection(self):
        if self.stage=='collecting':
            return False
        self.stage='collecting'
        self.review_status='follow_up'
        self.review_completed=False
        return True

    def has_open_phq(self):
        return ('PHQ-9' in self.target_scales and self.stage not in ('complete','declined')
                and any(f'{scale}:{i}' not in self.answers for scale,i in CORE_OPENERS
                        if scale in self.target_scales))

    def request_manual_scale(self, sid, user_ids, timestamp):
        """Keep a valid unfinished episode, including its original evidence window."""
        safety=self.stage=='urgent' or self.needs_current_safety_check
        if not self.has_open_phq():
            self.answers={}
            self.observations=[]
            self.episode_id=uuid4().hex
            self.window_end=recall_date(timestamp)
            self.manual_started_at=timestamp
            self.target_scales=['PHQ-9']
            self.trigger_origin='manual_button'
            self.detector='manual-user-trigger-v1'
            self.signals=list(dict.fromkeys(user_ids))
            self.last_answered_scale=None
            self.current_call_answered=False
        self.core_only=True
        self.detector_status='follow_up'
        self.manual_prompt_sid=sid
        if sid not in self.history_session_ids:self.history_session_ids.append(sid)
        self.stop_reason=self.pending=self.candidate_context=self.confirmation_context_id=None
        self.question_key=self.question_context=self.question_followup=self.window_context=None
        self.collection_feedback=self.last_repeated_topic=None
        self.preferred_item=next((scale,i) for scale,i in CORE_OPENERS
                                 if scale in self.target_scales and f'{scale}:{i}' not in self.answers)
        self.defer_collection_turns=0
        self.confirmation_asked=self.end_after_response=self.closing_question_asked=False
        self.user_invited_questions=True
        self.manual_after_safety=False
        if safety:
            self.history_danger_unresolved=True
            self.current_safety_discussed=self.safety_check_asked=False
            self.safety_question_turn=None
            self.stage='checking_in'
        else:
            self.start_collection()
        self.version+=1

    def read_safety_reply(self, entry):
        if not (self.normal_live and self.needs_current_safety_check and self.safety_question_turn
                and self.safety_question_turn!=entry.turn_id):
            return None
        self.safety_question_turn=None
        text=entry.text.strip()
        if SAFETY_AFFIRMATION.fullmatch(text):
            return 'danger'
        if SAFETY_DENIAL.fullmatch(text):
            return 'addressed'
        return None

    def inherit(self,context):
        from .continuity import background_instructions
        self.history_session_ids=context['session_ids']
        self.history_danger_unresolved=context['danger_history']
        self.background=background_instructions(context)
        if self.enabled and context['danger_history']:
            self.stage='checking_in'
            self.signals=context.get('danger_message_ids',[])

    def accept_candidate(self,candidate,item):
        if self.stage!='collecting' or self.current()!=item or not candidate['relevant']:
            return False
        status='awaiting_confirmation' if candidate['value']>=0 else 'needs_frequency_or_window'
        note=dict(scale=item[0],display_name=SCALE_LABELS.get(item[0],item[0]),item=item[1],status=status,answer_id=candidate['answer_id'],
            question_id=candidate['question_id'],window_id=candidate['window_id'])
        self.observations=[o for o in self.observations if (o['scale'],o['item'])!=(item[0],item[1])]+[note]
        if candidate['value']>=0 and self.pending is None:
            self.pending=(candidate['value'],candidate['answer_id'])
            self.confirmation_asked=False
            self.candidate_context=dict(question_context_id=candidate['question_id'],window_context_id=candidate['window_id'],
                extraction_version='conversation-indicator-rubric-v1')
        self.version+=1
        return True

    @property
    def triggered(self):
        return bool(self.target_scales and (self.signals or self.trigger_origin=='manual_button'))

    def concern(self, ids, version, target_scales=None):
        # External models only identify a concern. They cannot bypass the pacing
        # decision, user stop, danger override, or select arbitrary instruments.
        if not self.enabled or self.stage not in ('companionship','checking_in'):
            return
        targets = target_scales or (['mood_interest'] if self.demo_mode else list(CORE_TARGETS) if self.core_only else collection_targets())
        if self.core_only:
            targets = [scale for scale in targets if scale in CORE_TARGETS]
            if not targets:
                return
        if self.demo_mode and any(s!='mood_interest' for s in targets):
            raise ValueError('collection_demo_target_invalid')
        if not ids or not targets or any(s not in ITEMS for s in targets):
            raise ValueError('invalid_concern_signal')
        self.signals = list(dict.fromkeys(ids))
        self.target_scales = list(dict.fromkeys(targets))
        self.detector = version
        self.stage = 'waiting_context'
        self.context_checkin_due=(self.review_mode=='live' and self.dialogue_rounds>=CONTEXT_CHECKIN_AFTER_USER_TURNS
                                  and not self.context_checkin_asked)
        self.version += 1

    def apply_normal_decision(self, result):
        """Use only a current live decision to advance ordinary mode."""
        if (self.stage=='collecting' or self.needs_current_safety_check
                or HOLD_CORE_FOLLOWUP.search(self.latest_user_text)):
            return False
        before=(self.stage, tuple(self.target_scales), self.review_status)
        if result['decision']=='follow_up':
            evidence=result['evidence']
            ids=[entry['message_id'] for entry in evidence]
            if not self.triggered:
                self.concern(ids,result['detector_version'],result['target_scales'])
            else:
                self.signals=list(dict.fromkeys([*self.signals,*ids]))
                self.target_scales=list(dict.fromkeys([*self.target_scales,*result['target_scales']]))
            if self.preferred_item is None:
                self.preferred_item=next((item for entry in evidence
                    if (item:=CORE_CONCERN_ITEMS.get(entry['domain'])) and item[0] in self.target_scales
                    and f'{item[0]}:{item[1]}' not in self.answers),None)
            if self.stage=='waiting_context':
                self.review_status='waiting_context'
        if self.triggered and result['transition_ready'] and self.stage=='waiting_context':
            self.start_collection()
        changed=before!=(self.stage, tuple(self.target_scales), self.review_status)
        if changed:
            self.version+=1
        return changed

    def apply_decision(self, result, *, fresh=True):
        if not self.enabled or self.stage in ('declined', 'paused', 'urgent', 'complete'):
            return False
        if self.core_only and result['decision']=='follow_up':
            targets=[scale for scale in result['target_scales'] if scale in CORE_TARGETS]
            if not targets:
                return False
            result={**result,'target_scales':targets}
        if not fresh and (self.normal_live or self.review_status in ('running','pending')):
            return False
        self.detector_status = 'checked'
        self.decisions = (self.decisions + [result])[-6:]
        if self.normal_live:
            return self.apply_normal_decision(result)
        before = (self.stage, tuple(self.target_scales), self.review_status, self.review_completed)
        if self.review_status in ('running','pending') and fresh:
            if result['decision'] == 'follow_up':
                self.signals=list(dict.fromkeys([*self.signals,*[e['message_id'] for e in result['evidence']]]))
                self.target_scales=list(dict.fromkeys([*self.target_scales,*result['target_scales']]))
                self.detector=result['detector_version']
            if self.triggered:
                self.stage='collecting' if result['transition_ready'] else 'waiting_context'
                self.review_status='follow_up' if result['transition_ready'] else 'waiting_context'
                self.review_completed=False
            else:
                self.stage='companionship'
                self.review_status='normal'
                self.review_completed=True
                self.post_review_turns=0
        elif result['decision'] == 'follow_up':
            self.review_completed=False
            if not self.triggered:
                self.concern([e['message_id'] for e in result['evidence']],
                             result['detector_version'], result['target_scales'])
            else:
                self.target_scales=list(dict.fromkeys([*self.target_scales,*result['target_scales']]))
                self.signals=list(dict.fromkeys([*self.signals,*[e['message_id'] for e in result['evidence']]]))
                if self.stage=='checking_in':self.stage='waiting_context'
            if fresh and result['transition_ready'] and self.stage=='waiting_context':
                self.stage='collecting'
                if self.core_only and self.preferred_item is None:
                    for evidence in result['evidence']:
                        item = CORE_CONCERN_ITEMS.get(evidence['domain'])
                        if item and item[0] in self.target_scales and f'{item[0]}:{item[1]}' not in self.answers:
                            self.preferred_item = item
                            break
            if self.stage in ('waiting_context','collecting'):
                self.review_status='follow_up' if self.stage=='collecting' else 'waiting_context'
        elif (self.review_mode=='post_session' and self.triggered and fresh
              and self.stage in ('waiting_context','checking_in')):
            # A saved task survives a quiet follow-up call. Current readiness,
            # rather than another symptom trigger, governs continuing it.
            if result['transition_ready']:
                self.stage,self.review_status='collecting','follow_up'
            self.review_completed=False
        if before != (self.stage, tuple(self.target_scales), self.review_status, self.review_completed):
            self.version += 1
            return True
        return False

    def action(self, action):
        if not self.enabled:
            return
        previous = self.stage
        if action == 'decline' and self.stage not in ('urgent', 'complete'):
            self.stage, self.pending = 'declined', None
            self.stop_reason = 'user_requested'
        elif action == 'pause' and self.stage == 'collecting':
            self.stage, self.pending = 'paused', None
        # ready/consent from older clients deliberately cannot authorize or
        # trigger collection; the product notice is configured server-side.
        if previous != self.stage:
            self.version += 1

    def current(self):
        if self.core_only and self.question_key and self.question_key not in self.answers:
            scale, index=self.question_key.split(':')
            if scale in self.target_scales:
                index=int(index)
                return scale,index,ITEMS[scale][index-1]
        if self.preferred_item:
            scale, index = self.preferred_item
            if scale in self.target_scales and f'{scale}:{index}' not in self.answers:
                return scale, index, ITEMS[scale][index-1]
        remaining=((scale,i+1,topic) for scale in self.target_scales for i,topic in enumerate(ITEMS[scale])
                   if f'{scale}:{i+1}' not in self.answers)
        if not self.core_only or self.trigger_origin=='manual_button':
            return next(remaining,None)
        def topic_order(item):
            scale,index,_=item
            relevant=sum(cue in self.recent_topic_text for cue in TOPIC_CUES[scale][index-1])
            tie=sha256(f'{self.episode_id or ""}:{scale}:{index}'.encode()).digest()
            general_topic=(scale,index) in (('PHQ-9',2),('GAD-7',1))
            return ((scale,index)==('PHQ-9',9),-relevant,scale==self.last_answered_scale,not general_topic,tie)
        return min(remaining,key=topic_order,default=None)

    def follow_core_topic(self,entry):
        if not self.core_only or self.verifying_saved_call:
            return
        text=entry.text
        if any(cue in text for scale in CORE_TARGETS for cues in TOPIC_CUES[scale] for cue in cues):
            self.recent_topic_text=text[-600:]
        if SELF_REPORT_EXCLUSION.search(text):
            return
        topics=[core_concern_item(part.strip()) for part in re.split(r'[。；，,!！]',text)]
        for topic in filter(None,topics):
            scale,index=topic
            if self.trigger_origin=='manual_button' and scale not in self.target_scales:
                continue
            if scale not in self.target_scales:
                self.target_scales.append(scale)
                self.signals=list(dict.fromkeys([*self.signals,entry.message_id]))
                self.version+=1
            if not self.question_key and not self.pending and f'{scale}:{index}' not in self.answers:
                self.preferred_item=topic

    def start_demo(self, evidence_id):
        if not (self.enabled and self.demo_mode and self.stage in ('companionship','waiting_context')):
            return False
        if not self.triggered:self.concern([evidence_id],'manual_demo_trigger_v1',['mood_interest'])
        self.trigger_origin='manual_demo'
        self.detector='manual_demo_trigger_v1'
        self.stage,self.review_status='collecting','manual_demo'
        self.version+=1
        return True

    def reconcile_demo_turns(self, turns):
        """Recover explicit Q/A that arrived before the asynchronous trigger."""
        if not self.streamlined or self.stage!='collecting':return False
        before=len(self.answers)
        for entry in turns:
            if not entry.final:continue
            if self.stage!='collecting':break
            self.seen.discard(entry.message_id)
            self.observe(entry)
        return len(self.answers)!=before

    def open_core_followup(self, entry, text, self_report):
        if not self.core_only or self.needs_current_safety_check or declines_collection(text, question_pending=bool(self.question_key)):
            return False
        requested = bool(re.fullmatch(r'(?:(?:我)?(?:现在)?(?:想|愿意|希望)(?:做|开始|继续|恢复)|请(?:你)?(?:给我|帮我)(?:做)?)'
            r'(?:一下|一次|个|一份)?(?:(?:心理|近况|情绪)(?:辅助)?(?:自评|筛查|评估|量表)|量表|心理问卷)[吧呀。！!]*', text))
        if not self.demo_mode and not requested:
            return False
        if self.stage not in ('companionship', 'waiting_context') and not (
                requested and self.stage in ('declined', 'paused')):
            return False
        if HOLD_CORE_FOLLOWUP.search(text):
            return False
        item = self_report[:2] if self_report else core_concern_item(text)
        if not item and not requested:
            return False
        if requested and self.stage in ('declined', 'paused'):
            self.stage = 'waiting_context' if self.triggered else 'companionship'
        if item:
            scale, index = item
        else:
            current = self.current()
            scale, index = current[:2] if current else ('PHQ-9', 2)
        if not self.triggered:
            self.concern([entry.message_id], 'current-core-followup-v1', [scale])
        elif scale not in self.target_scales:
            self.target_scales.append(scale)
        if f'{scale}:{index}' not in self.answers:
            self.preferred_item = (scale, index)
        self.start_collection()
        self.follow_core_topic(entry)
        self.detector_status = 'checked'
        self.version += 1
        return True

    def save_explicit_answer(self, scale, index, value, entry, *, standalone=False):
        answer = dict(value=value, evidence_ids=[entry.message_id],
                      confirmation_method='explicit_self_report' if standalone else 'explicit_frequency_answer',
                      extraction_version='explicit-frequency-v3' if self.core_only else 'explicit-frequency-v2')
        if standalone:
            answer['window_context_id'] = entry.message_id
        else:
            answer.update(confirmation_context_id=(self.question_followup or self.question_context).message_id,
                          question_context_id=self.question_context.message_id,
                          window_context_id=(self.window_context or self.question_context).message_id)
        self.answers[f'{scale}:{index}'] = answer
        self.current_call_answered=True
        self.last_answered_scale=scale
        self.detector_status, self.collection_feedback = 'checked', None
        self.pending,self.confirmation_asked,self.candidate_context=None,False,None
        self.question_key,self.question_context,self.question_followup=None,None,None
        self.observations=[o for o in self.observations if (o['scale'],o['item'])!=(scale,index)]
        if scale=='PHQ-9' and index==9 and value>0:
            self.stage='urgent';self.history_danger_unresolved=True
        elif not self.current():
            self.stage='complete'

    def capture_frequency_answer(self, entry, *, while_waiting=False):
        if not (self.streamlined and self.question_context and self.question_key
                and self.question_key not in self.answers):
            return False
        scale,index=self.question_key.split(':')
        index=int(index)
        question=self.question_context.text
        if while_waiting:
            if not self.core_only or not self.triggered or (scale,index)==('PHQ-9',9):
                return False
            if not re.search(CORE_WINDOW,question):
                return False
            if self.window_end and (not entry.occurred_at or self.window_end!=recall_date(entry.occurred_at)):
                return False
            # Accept a volunteered count without treating general agreement as a score.
            normalized=re.sub(r'[。！!，,？?\s]','',entry.text)
            value=core_day_count(normalized)
        else:
            confirmation=(self.question_followup or self.question_context).text
            value=frequency_answer(entry.text,OPTIONS_BY_SCALE[scale],confirmation,question)
        if value is None:
            return False
        self.save_explicit_answer(scale,index,value,entry)
        return True

    def observe(self, entry):
        if self.enabled and entry.role == 'assistant' and entry.final:
            previous_question_key = self.question_key
            if self.defer_collection_turns>0:
                self.defer_collection_turns-=1
                self.collection_feedback=None
                self.version+=1
            if (self.normal_live and self.needs_current_safety_check
                    and entry.text.replace(' ','') == SAFETY_CHECK_QUESTION):
                self.safety_question_turn=entry.turn_id
                self.safety_check_asked=True
                self.version+=1
            if self.review_completed and self.user_turn_waiting_for_reply:
                self.post_review_turns+=1
                self.user_turn_waiting_for_reply=False
            if self.review_mode=='live' and self.stage in ('companionship','waiting_context') and self.user_turn_waiting_for_reply:
                self.dialogue_rounds+=1
                self.user_turn_waiting_for_reply=False
                if (self.stage in ('companionship','waiting_context')
                        and self.dialogue_rounds>=CONTEXT_CHECKIN_AFTER_USER_TURNS
                        and not self.context_checkin_asked):
                    self.context_checkin_due=True
                    self.version+=1
            if (self.review_mode=='live' and self.stage in ('companionship','waiting_context') and self.context_checkin_due and not self.context_checkin_asked
                    and re.search(r'继续.{0,4}(说|聊|分享|倾诉)|还想.{0,4}(说|聊|分享|倾诉)|一起.{0,4}(了解|看看|梳理)', entry.text)):
                self.context_checkin_due=False
                self.context_checkin_asked=True
                self.version+=1
            if ((self.stage=='complete' or self.review_completed) and re.search(r'还有.{0,12}[想要需要].{0,6}[聊说]|有什么.{0,12}(想聊|想说|要聊)|如果.{0,8}没有.{0,8}(到这里|先这样)', entry.text)):
                self.closing_question_asked=True
            item=self.current() if self.stage=='collecting' or (self.streamlined and self.triggered and self.stage=='waiting_context') else None
            if self.stage=='collecting' and self.question_key and self.question_context and _only_reassurance(entry.text):
                return
            if item:
                scale,index,_=item
                if self.streamlined:
                    if self.verifying_saved_call:
                        scoped=entry.text if re.search(CORE_WINDOW,entry.text) and '截至' not in entry.text else ''
                        if scoped:self.window_context=entry
                    else:
                        if re.search(r'两周|十四天|14天',entry.text):self.window_context=entry
                        scoped=entry.text if re.search(r'两周|十四天|14天',entry.text) else ('最近两周，'+entry.text if self.window_context else entry.text)
                    if self.core_only:
                        matches=[(target,question_item(scoped,target,preferred_index=index if target==scale else None))
                                 for target in self.target_scales]
                        matches=[(target,number) for target,number in matches if number]
                        if ('PHQ-9',8) in matches and re.search(r'(?:说话|动作).{0,8}(?:变(?:得)?慢|缓慢)',scoped):
                            # Motor slowing plus restlessness is the paired PHQ-9
                            # question, even when GAD-7 also matches 坐立不安.
                            scale,asked='PHQ-9',8
                        elif (scale,index) in matches:asked=index
                        elif len(matches)==1:scale,asked=matches[0]
                        else:asked=None
                    else:
                        asked=question_item(scoped,scale,preferred_index=index)
                    if asked:
                        self.question_key=f'{scale}:{asked}' if f'{scale}:{asked}' not in self.answers else None
                        self.question_context=entry if self.question_key else None
                        self.question_followup=entry if self.question_key else None
                        if f'{scale}:{asked}' in self.answers:
                            self.last_repeated_topic=ITEMS[scale][asked-1];self.version+=1
                        else:self.last_repeated_topic=None
                    elif (self.question_key and self.question_context and re.search(r'这种|这类|那种|这个感受|这种感受|频率|属于|程度',entry.text)
                          and re.search(r'出现|频率|多久|哪种|属于|有时|偶尔|经常|从不|较少',entry.text)
                          and re.search(r'[？?]|吗|呢',entry.text)):
                        self.question_followup=entry
                    elif (self.core_only and self.question_key and self.question_context
                          and re.search(r'完全没有|有几天|超过一半|几乎每天',entry.text)):
                        self.question_followup=entry
                    elif (self.core_only and self.question_key and self.question_context
                          and re.search(r'(?:几|多少)天',entry.text)
                          and re.search(r'这样|这种|这类|这个情况',entry.text)
                          and not any(cue in entry.text for target in self.target_scales
                                      for cues in TOPIC_CUES[target] for cue in cues)):
                        # ASR can finish a time-window fragment before the rest of
                        # an answer. Keep the actual topic through a clarification.
                        self.question_followup=entry
                    elif (self.core_only and self.question_key and self.question_context
                          and re.search(r'(?:^|[。！!；])\s*(?:那|那这两周里[，,]?)?(?:大概|大约)?(?:有|出现了)?'
                                        r'(?:几|多少)天(?:呢|呀|吗)?[？?]?$',entry.text)):
                        self.question_followup=entry
                    else:
                        self.question_key,self.question_context,self.question_followup=None,None,None
                        if self.demo_mode and self.core_only and self.stage=='collecting' and not self.pending and not self.end_after_response:
                            feedback = '刚才先回应了感受。用户愿意继续聊时，下一次回应请接上当前条目的两周频率问题。'
                            if getattr(self,'collection_feedback',None)!=feedback:
                                self.collection_feedback=feedback
                                self.version+=1
                elif (re.search(r'两周|十四天',entry.text) and any(cue in entry.text for cue in TOPIC_CUES[scale][index-1])
                        and re.search(r'[？?]|吗|呢|如何|怎么样|有没有|多少|频繁',entry.text)):
                    self.question_key=f'{scale}:{index}'
                    self.question_context=entry
                elif re.search(r'[？?]|吗|呢|怎么样|有没有',entry.text) and not any(cue in entry.text for cue in TOPIC_CUES[scale][index-1]):
                    self.question_key=None;self.question_context=None
            if (self.pending and item and OPTIONS_BY_SCALE[item[0]][self.pending[0]] in entry.text
                    and re.search(r'两周|十四天',entry.text)
                    and any(cue in entry.text for cue in TOPIC_CUES[item[0]][item[1]-1])
                    and (not POLARITY_GUARDS.get((item[0],item[1]))
                         or re.search(POLARITY_GUARDS[(item[0],item[1])],entry.text))
                    and re.search(r'对吗|是吗|确认|理解.*对|吗[？?]?', entry.text)):
                self.confirmation_asked = True
                self.confirmation_context_id = entry.message_id
            if not self.demo_mode and self.stage == 'collecting' and self.question_key != previous_question_key:
                self.version += 1
            return
        if (not self.enabled or entry.role != 'user' or not entry.final
                or entry.message_id in self.seen):
            return
        self.seen.add(entry.message_id)
        text = entry.text.strip()
        self.latest_user_text=text
        safety_reply=self.read_safety_reply(entry)
        self_report = core_self_report(text) if self.core_only and (
            not self.needs_current_safety_check or self.stage=='collecting') else None
        before = (self.stage, len(self.answers), self.pending, self.end_after_response)
        # New speech can withdraw a previous wish to end, including a danger signal.
        self.end_after_response=False
        if self.review_completed or (self.review_mode=='live' and self.stage in ('companionship','waiting_context','complete')):
            self.user_turn_waiting_for_reply=True
        if safety_reply=='danger' or is_explicit_crisis_text(text):
            if self.stage=='complete':
                self.answers,self.target_scales,self.signals={},[],[]
                self.episode_id,self.window_end=None,None
            active_scale_task=self.triggered
            self.stage, self.pending = 'urgent', None
            self.defer_collection_turns=0
            self.history_danger_unresolved=True
            self.current_safety_discussed=False
            if active_scale_task:
                self.target_scales=list(dict.fromkeys([*self.target_scales,'PHQ-9']))
            self.signals=list(dict.fromkeys([*self.signals,entry.message_id]))
        elif ((self.stage=='complete' or self.review_completed) and self.closing_question_asked
              and re.fullmatch(r'(没有(啦|了)?|没了|暂时(没有|没了|没什么)|没什么(了)?|不用(了)?|不想聊(了)?|先这样|就这些|算了|好了)(谢谢|谢了|吧|啦)?[。！!，,？? ]*', text)):
            self.end_after_response=True
            self.closing_question_asked=False
        elif (self.stage=='collecting' and re.fullmatch(r'(好的[，,]?)?那?(我们)?(就|先)?(结束对话|聊到这里|不聊了|下次再聊)(吧|了)?[。！!，, ]*',text)):
            self.end_after_response=True
        elif (self.stage in ('collecting','waiting_context')
              and not declines_collection(text,question_pending=bool(self.question_key))
              and not pause_requested(text)
              and not self_report
              and frequency_answer(text,OPTIONS_BY_SCALE[self.current()[0]] if self.current() else OPTIONS,'') is None
              and user_asks_question_or_help(text)):
            self.defer_collection_turns=1
            self.collection_feedback=None;self.pending=None;self.confirmation_asked=False
            self.question_key=None;self.question_context=None;self.question_followup=None
            self.confirmation_context_id=None;self.candidate_context=None
            self.version+=1
        elif self.open_core_followup(entry, text, self_report):
            if self_report and f'{self_report[0]}:{self_report[1]}' not in self.answers:
                self.save_explicit_answer(*self_report, entry, standalone=True)
        elif self.stage not in ('declined', 'urgent', 'complete'):
            if declines_collection(text, question_pending=bool(self.question_key)):
                self.action('decline')
            elif safety_reply=='addressed':
                self.current_safety_discussed=True
                self.stage=('complete' if self.triggered and not self.current() else
                            'waiting_context' if self.triggered else 'companionship')
                if self.stage=='waiting_context' and self.user_invited_questions:
                    self.start_collection()
                    self.manual_after_safety=True
            elif self.stage=='waiting_context' and self.capture_frequency_answer(entry,while_waiting=True):
                pass
            elif (self.triggered and not self.needs_current_safety_check and self.stage in ('waiting_context','collecting')
                  and re.search(r'还有.{0,8}想问|有什么想问|还想问|你(可以|来|继续|多|再).{0,4}问|我愿意.{0,5}(回答|继续聊)',text)):
                self.user_invited_questions=True;self.start_collection();self.version+=1
            elif (self.review_mode=='live' and self.stage in ('waiting_context','companionship') and self.context_checkin_asked
                  and accepts_review_transition(text)):
                # A clear answer marks the end of the venting segment. Keep the
                # same call open while its transcript is reviewed in background.
                self.stage='reviewing'
                self.review_status='running'
                self.review_completed=False
                self.context_checkin_due=False
                self.context_checkin_asked=False
                self.user_turn_waiting_for_reply=False
                self.question_key=None
                self.version+=1
            elif self.stage == 'paused':
                if re.search(r'继续聊|接着聊', text):
                    self.stage = 'waiting_context'
            elif self.stage == 'collecting':
                if pause_requested(text):
                    self.action('pause')
                else:
                    self.follow_core_topic(entry)
                    if self_report and self_report[0] in self.target_scales and f'{self_report[0]}:{self_report[1]}' not in self.answers:
                        self.save_explicit_answer(*self_report, entry, standalone=True)
                    elif self.capture_frequency_answer(entry):
                        pass
                    elif (self.pending and self.confirmation_asked
                            and re.fullmatch(r'(是的|对|没错|确认|嗯，对)[。！! ]*', text)):
                        scale, index, _ = self.current()
                        value, source = self.pending
                        self.answers[f'{scale}:{index}'] = dict(value=value, evidence_ids=[source, entry.message_id],
                                                              confirmation_context_id=self.confirmation_context_id,
                                                              **(self.candidate_context or {}))
                        self.last_answered_scale=scale
                        self.current_call_answered=True
                        self.observations=[o for o in self.observations if (o['scale'],o['item'])!=(scale,index)]
                        self.candidate_context=None
                        self.pending, self.confirmation_asked = None, False
                        self.question_key = None
                        if scale == 'PHQ-9' and index == 9 and value > 0:
                            self.stage = 'urgent'
                        elif not self.current():
                            self.stage = 'complete'
                    else:
                        self.pending, self.confirmation_asked = None, False
                        canonical = re.sub(r'[。！!，, ]', '', text)
                        canonical = re.sub(r'^(回顾这两周是|这两周应该是|大概|大约|应该是|就是)', '', canonical)
                        canonical = re.sub(r'吧$', '', canonical)
                        matches = [i for i, option in enumerate(OPTIONS_BY_SCALE[self.current()[0]]) if option == canonical]
                        if len(matches) == 1 and (not self.streamlined or self.question_key==f'{self.current()[0]}:{self.current()[1]}'):
                            self.pending = (matches[0], entry.message_id)
        if (self.core_only and not self.demo_mode and self.triggered and self.trigger_origin in ('sega_model','manual_button')
                and self.stage=='waiting_context' and not self.needs_current_safety_check
                and not self.end_after_response):
            self.sega_comfort_turns += 1
            if (self.sega_comfort_turns >= 2 and self.defer_collection_turns == 0
                    and not pause_requested(text)
                    and not re.search(r'让我先说完|还想继续(?:说|倾诉)|先听我说',text)):
                self.start_collection()
                self.follow_core_topic(entry)
        if (self.demo_mode and self.streamlined and self.stage=='collecting' and len(self.answers)==before[1]
                and not self.end_after_response and self.pending is None and not self.defer_collection_turns):
            self.collection_feedback=('刚才的回答还不能确定该条目频率，请温和补问一次，不要反复要求确认。'
                if self.question_key else '刚才的问题没有对应仍缺的方向。下一次请纠正话题，只询问后台指定的下一项，不能自行认为已经采齐。')
            self.version+=1
        if (self.review_mode=='live' and self.stage in ('companionship','waiting_context') and not self.context_checkin_asked
                and self.user_turn_waiting_for_reply
                and self.dialogue_rounds+1>=CONTEXT_CHECKIN_AFTER_USER_TURNS
                and not self.context_checkin_due):
            self.context_checkin_due=True
            self.version+=1
        if before != (self.stage, len(self.answers), self.pending, self.end_after_response):
            self.version += 1

    def view(self):
        scales = []
        for scale in self.target_scales:
            values = [self.answers.get(f'{scale}:{i+1}') for i in range(len(ITEMS[scale]))]
            complete = all(v is not None for v in values)
            scales.append(dict(scale=scale, display_name=SCALE_LABELS.get(scale,scale),
                               direction=SCALE_DIRECTIONS.get(scale),
                               score_kind='project_dialogue_indicator' if scale in SCALE_DIRECTIONS else 'conversation_assisted',
                               answered=sum(v is not None for v in values), required=len(values),
                               max_score=len(values)*(len(OPTIONS_BY_SCALE[scale])-1),
                               total=sum(v['value'] for v in values) if complete else None,
                               status='complete_unverified' if complete else 'incomplete', items=values))
        return dict(type='screening.status', stage=self.stage, version=self.version, review_status=self.review_status, review_mode=self.review_mode, scales=scales,
                    demo_mode=self.demo_mode,trigger_origin=self.trigger_origin,manual_started_at=self.manual_started_at,
                    triggered=self.triggered, source='conversation_assisted', verification_status='unverified',
                    protocol='conditional-dialogue-indicators-v1', indicator_version='conversation-indicator-3x5-v1',
                    recall_window='past_two_weeks',
                    authorization_source='purchase_notice_deployment_declaration',
                    purchase_notice_version=self.notice_version, signal_evidence=self.signals,
                    detector_version=self.detector, detector_status=self.detector_status,
                    decisions=self.decisions, formal_assessment=False,observations=self.observations,
                    history_session_ids=self.history_session_ids,history_danger_unresolved=self.history_danger_unresolved,
                    episode_id=self.episode_id,window_end=self.window_end,transport_diagnostics=self.transport_diagnostics)

    def public_status(self):
        value=dict(type='screening.status',stage=self.stage,version=self.version,
                    review_mode=self.review_mode,
                    triggered=self.triggered,detector_status=self.detector_status,
                    review_status=self.review_status,
                    formal_assessment=False,collection_progress=dict(answered=sum(s['answered'] for s in self.view()['scales']),required=sum(s['required'] for s in self.view()['scales'])))
        if self.demo_mode:
            scale=next((s for s in self.view()['scales'] if s['scale']=='mood_interest'),None)
            value.update(demo_mode=True,trigger_origin=self.trigger_origin,
                demo_progress={k:scale[k] for k in ('answered','required','total','max_score')} if scale else None)
        return value

    def instructions(self):
        if self.stage == 'urgent':
            return ('你是温和的中文陪伴助手。此刻专注用户的安全，不追问量表，不诊断。'
                    '立即停止信息采集，优先关怀与安全支持，温和了解当前是否有立即伤害自己的可能，'
                    '鼓励及时获得身边可信任的人及专业支持，不保证安全、不编造热线号码。'
                    '面对自伤或自杀表达，先接住用户的痛苦，感谢对方愿意说出来，不用“无法回答”或“换个话题”拒答。'
                    '紧迫时请身边的人陪同寻求当地紧急医疗帮助。')
        base = ('你是温和的中文陪伴助手，先倾听回应感受。不诊断，不宣称情绪已稳定，不宣布分数。'
                '产品在购买须知中说明信息整理和后台辅助评分用途；无需再次征求量表同意、要求用户准备好、报量表名或念题号。'
                '不得否认或虚假解释信息整理用途，用户询问时如实说明。用户随时可以停止。'
                '每次至多一个具体问题，先回应再提问，避免机械串题；用户请你主导时要主动提出与经历相关的问题，不只安慰或让用户自己找话题。'
                '平台会保存采集任务和已确认条目并带入后续通话。不要编造“会话隔离所以没保存或看不到旧进度”的解释；只能如实说明当前提供的任务摘要，实际保存以平台显示为准。'
                '不提供未经核实的热线号码，不从模型记忆编造联系方式。')+self.background+getattr(self,'care_background','')
        if self.window_end:base+=f'本次回顾范围固定为截至{self.window_end}的前两周，跨会话保持同一回顾范围，不混用不同时段。'
        if self.normal_live and self.current_safety_discussed:
            base+='本次已直接了解过用户此刻是否仍有相关念头，请回应当前对话，不用重复询问过去的情况。后续有新的危险表达仍须优先安全关怀。'
        if not self.enabled:
            return base+'当前会话未启用后台信息采集，只自然陪伴；用户问及功能时如实说明当前未启用，不说系统永远不会主动了解。'
        if self.stage in ('collecting','waiting_context') and self.defer_collection_turns>0:
            return base+('用户正在主动提问、求助或切换话题，本轮优先回应用户。真诚、实用地解答问题，'
                '或提供温和可行的日常调节建议；不要说“先别找办法”。本轮不要追问任何量表或频率问题。'
                '不诊断、不提供处方或承诺疗效；需要时鼓励寻求专业支持。已确认答案和任务进度保持保存，后续合适时机再自然衔接。')
        if self.demo_mode:
            base+=('当前为隔离的快速采集演示，只演示3项自定义对话指标，不能称为PHQ-9/GAD-7或正式量表。'
                '只有后台已安排采集任务并进入collecting阶段后才询问指定条目，未安排时不要一开场就问频率。每一段先明确最近两周的范围，后续承接同一范围，不必逐句机械重复，'
                '用户明确回答频率后简短回应并等待后台切换下一项，不再逐项要求回答“对”。只有含糊或无法确定频率时才补问；不宣布或猜测分数。'
                '严格按后台当前话题逐项交流，不自行改成睡眠、食欲等其他问题。频率可为从不、较少、有时、经常、几乎总是。仍尊重拒绝，危险表达优先安全支持。')
        if self.end_after_response:
            return base+'用户已明确表示暂时没有其他想聊的内容。简短温暖告别，不再提问，不总结分数或诊断。'
        show_progress = self.triggered and bool(self.answers) and self.stage not in ('urgent','declined','paused','complete')
        item = self.current() if show_progress or self.stage == 'collecting' else None
        just_asked = (not self.demo_mode and self.stage == 'collecting' and not self.pending
                      and item is not None and self.question_key == f'{item[0]}:{item[1]}')
        if show_progress or just_asked:
            remaining = [(scale, i, topic) for scale in self.target_scales for i, topic in enumerate(ITEMS[scale], 1)
                         if f'{scale}:{i}' not in self.answers]
        if show_progress:
            completed=[ITEMS[scale][int(index)-1] for key in self.answers for scale,index in [key.split(':')]]
            base+=('后台已保存的方向：'+'、'.join(completed)+'。这些方向已完成，不重复询问它们的频率，也不重新确认。'
                '尚缺的方向：'+('、'.join(topic for _, _, topic in remaining) or '无')+'。')
            if item and not just_asked:base+='下一项只了解“'+item[2]+'”，不要重问已完成方向，不跳到未安排的条目。'
            if self.streamlined and getattr(self,'last_repeated_topic',None):
                base+='刚才重复询问了已保存的“'+self.last_repeated_topic+'”。请立即纠正后续话题，不能再问这一方向或把其回答当成其他条目。'
        if self.streamlined:base+='已明确时间范围和频率的回答由后台记录，不重复索要确认；只有含糊回答才温和澄清。只使用当前条目对应的频率选项，不混用不同量表的选项。'
        if not self.demo_mode and self.stage=='companionship' and not self.triggered:
            return base+('本次只陪伴用户自然聊天。100%专注倾听、共情和情绪安抚，顺着用户具体烦恼交流，'
                '可以回应此刻生活中的事；绝不主动发起PHQ-9、GAD-7，或询问“最近两周有多少天”之类量表频率。'
                '只有用户本人明确请求做量表时，才按后台状态自然回应。')
        if not self.demo_mode and self.stage=='waiting_context' and self.triggered:
            return base+('账号已有待继续的采集任务。情绪安慰始终优先，先听用户当前的烦恼并真诚回应。'
                '用户仍在倾诉、求助或明显难过时不要切入量表。待后台判断合适并进入采集阶段，'
                '再自然了解一个未答方向；此阶段不主动问“最近两周有多少天”，也不机械念出选项。')
        if not self.demo_mode and self.stage=='collecting':
            if getattr(self,'collection_feedback',None):base+=self.collection_feedback
            # The provider can start replying before the user's final transcript reaches us.
            if just_asked:
                topic = item[2]
                next_item = next((other for other in remaining if other[:2] != item[:2]), None)
                base += ('情绪安慰始终第一优先。用户正倾诉其他困扰、求助、明显难过或不愿继续时，优先陪伴或答疑，本轮不问量表。'
                         '如有自伤或自杀风险，停止量表提问，优先安全关怀。不要暗示答案、猜测或代填，不机械念选项。'
                         '明确频率包括“完全没有”“没有”“不会”“有几天”“一半天数”“超过一半天数”“几乎每天”或可确定档位的具体天数。')
                if not next_item:
                    return base + (f'刚才已问过最后一项最近两周“{topic}”的频率问题，用户紧接着的回答针对这一项。'
                                   '若用户已给出明确频率，简短温和回应并回到日常陪伴，不再重复追问该题或其他量表题。'
                                   '仅在回答含糊、无法确定天数档位时温和澄清一次。')
                next_scale, next_idx, next_topic = next_item
                opener = CORE_OPENERS.get((next_scale, next_idx), '')
                return base + (
                    f'刚才已经向用户问过最近两周“{topic}”的频率问题，用户紧接着的回答正是针对“{topic}”。'
                    f'若用户已给出明确频率，请简短温和接住感受，不要重复追问或反问确认“{topic}”，'
                    f'直接自然衔接下一个未答方向“{next_topic}”，把“最近两周”和“大概有多少天”自然融在同一句话里。'
                    + (f'可参考：“{opener}”' if opener else '')
                    + f'只有回答含糊（如只说“有一点”“偶尔”）、无法判断天数档位时，才温和澄清“{topic}”大概有几天。')
            if self.user_invited_questions:base+='用户已明确邀请你继续提问。请在本轮依次了解多个未完成方向，不把邀请转回让用户自己找话题；仍须回应感受、一次一个问题并尊重停止。'
            if self.pending and item:
                scale,_,topic=item
                option=OPTIONS_BY_SCALE[scale][self.pending[0]]
                if scale=='coping_resources':
                    return base+SUPPORTIVE_QUESTION_STYLE+(f'温和复述供用户纠正：谢谢你告诉我。最近两周，你提到“{topic}”这样的应对或支持资源时，频率大约是“{option}”，我理解得对吗？'
                        '不推断用户缺乏韧性，不把资源存在与否当成诊断；不换话题、不要求报具体天数。')
                return base+SUPPORTIVE_QUESTION_STYLE+(f'温和复述供用户纠正：谢谢你告诉我。最近两周，“{topic}”出现的情况是“{option}”，我这样理解对吗？'
                    '保留用户描述的含义，不引导选择；不换话题、不要求报具体天数。')
            topic=item[2] if item else '近况'
            return base+SUPPORTIVE_QUESTION_STYLE+(
                f'后台已根据对话线索安排辅助了解，当前任务未答方向是“{topic}”。情绪安慰始终第一优先，量表仅作次要辅助。每次回复先真诚接住用户的感受，'
                '用户正倾诉新困扰、求助、明显难过或不愿继续时，就只陪伴或答疑，本轮不问量表。'
                '对话节奏自然、用户愿意继续时，才温和口语穿插至多一个未答方向的近两周频率了解。'
                '把“最近两周”和“大概有多少天或频繁程度”自然融在同一句话里，例如“最近这两周里，大概有几天会觉得心情低落、提不起劲呀？”不要只问“会不会”。'
                '如果用户只说“会”“有时”“断断续续”等无法确定具体天数范围的话，先共情回应，再温和问一句大概有几天，等明确后再继续下一个方向。'
                '不要连珠炮追问，也不要机械念出四个选项，除非用户主动询问怎么选。'
                '已确认答案依照后台进度延续，不猜测或代填。'
                + ('当前了解应对与支持资源，保留资源存在的正向含义，不倒置计分。' if item and item[0]=='coping_resources' else '')
                + (f'安全相关问题保持清楚直接。必要时请沿用这一安全题原文：“{CORE_OPENERS[("PHQ-9",9)]}”'
                   if item and item[:2]==('PHQ-9',9) else ''))
        base += ('用户询问量表安排时如实说明：本次以陪伴为主，后续是否安排量表由本次通话结束后的SEGA模型结果决定；'
                 '用户本人也可以明确请求量表。不要把功能询问当作症状自述。')
        if self.stage=='checking_in':
            if self.normal_live:
                status=('平台刚问过此刻是否有伤害自己的念头，紧接着的简短是或否回答是对此问题的回应。'
                        if self.safety_question_turn else '本次先回应此刻感受，由平台在适当时补充安全关怀。')
                return base+status+'不要当作已经安全，不开始量表，也不重复平台已问的安全问题。'
            return base+'上次有需要持续关注的表达，本次先温和询问此刻感受和是否仍被那些念头困住。不要当作已经安全，不直接开始量表，不用问卷确认安全。'
        if self.stage=='reviewing':
            return base+'用户刚结束一段倾诉，先温和说“我先把咱们刚才聊的内容梳理一下，稍等我一小会儿，马上回来跟你接着说。”后台最多等待约4秒，整个语音连接保持开启。期间若用户明确在问你或继续对你说话，正常回应并倾听；若明显是在自言自语或对旁人说话，不要插话。后台会根据本段文字决定是否以及沿哪些方向进一步了解，不要自行猜测是否要做、做哪些指标，不要宣布情绪正常。'
        if self.stage in ('companionship', 'waiting_context'):
            if self.review_mode=='post_session':
                if self.core_only and not self.triggered:
                    return base+'自然倾听，回应用户刚提到的感受；可以温和问一句近况。后台会在当前对话期间查看是否适合继续了解，不自行启动固定条目。'
                return base+('新的关注线索会在本次通话文字保存后由后台复核，不要让用户等待后台分析、说“准备好了”或确认是否开始问卷。'
                    '本次先自然倾听并回应具体经历。已有跨会话任务时先留意此刻是否适合继续，后台下发采集阶段后再自然衔接指定话题；未安排任务时不自行执行固定条目。')
            if self.review_completed:
                if self.closing_question_asked:
                    return base+'刚才的对话回顾未发现足够线索安排项目内对话指标。自然继续陪伴几轮，不提量表，不判断用户情绪“正常”或“平复”。已经委婉问过是否还想聊；若用户明确表示没有，就温暖告别并结束本次通话。'
                return base+'刚才的对话回顾未发现足够线索安排项目内对话指标。自然回应并继续聊一小会儿；不要说用户情绪正常，也不要提量表。约两轮后委婉问：“我们还可以再聊一会儿；如果你觉得今天先到这里也可以，你还有什么想和我说的吗？”用户明确表示没有时温暖告别并结束本次通话。'
            if self.context_checkin_due and not self.context_checkin_asked:
                return base+'用户已经和你来回聊了约3到4轮，你仍不确定对方是否暂告一段落。先回应刚才的内容，再清楚而委婉地问：“你还想继续说说吗？如果差不多了，我可以陪你一起梳理最近的情况。”不要直接开始固定条目。用户说还想继续时就继续倾听，不重复催问；用户明确说差不多了或愿意梳理时，再从后台选定的相关方向自然聊起。'
            if self.context_checkin_asked:
                return base+'你已经委婉确认过对话节奏。若用户还想继续倾诉，就接着听并回应具体内容，不重复问是否说完；若用户表示差不多了或愿意一起梳理，顺着其表达进入后台选定的一个相关方向。不要把普通的“好”或对话功能询问当作症状。'
            return base+'当前先自然了解近况，可围绕用户提到的具体困扰温和问一个问题，留意持续时间和生活影响；后台未安排前不执行固定条目采集，不否认后续会主动了解。'
        if self.stage in ('paused','declined'):
            return base+'尊重暂停或停止信息采集，不继续相关追问。温和回应“我们可以先歇一歇，按你的节奏来”，不催促完成，也不评价完成多少。'
        if self.stage=='collecting':base+='遇到用户主动提问或求助时优先回应用户，不要强行追问量表。'
        if self.stage=='complete':
            if self.end_after_response:
                return base+'用户已表示暂时没有其他想聊的内容。简短温暖告别，不再提问，也不总结分数或诊断。'
            return base+'相关问题结束后，可以简短感谢用户愿意分享，再按用户意愿回到日常陪伴，不评价答案或以完成量表代表康复。不要立即结束对话。继续温和倾听与支持，回应用户自己的感受，不宣布情绪已平缓，不直接问“好些了吗”。留意用户表达内容、语气和对话节奏是否显示愿意告一段落，不凭一次简短回答就推断；自然出现收尾信号时，委婉问今天是否还有想聊的；若用户表示没有，就简短告别不再追问。'
        if getattr(self,'collection_feedback',None):base+=self.collection_feedback
        if self.user_invited_questions:base+='用户已明确邀请你继续提问。请在本轮依次了解多个未完成方向，不把邀请转回让用户自己找话题；仍须回应感受、一次一个问题并尊重停止。'
        scale,index,topic = self.current()
        conversational_style=SUPPORTIVE_QUESTION_STYLE+'每次只问一项，语气温和自然，不报量表名或题号；根据近两周的真实回答整理信息，结果属于对话辅助采集、待核实，不等同标准自填量表或诊断；用户问起用途时如实说明。'
        if scale in CUSTOM_SCALE_IDS:
            conversational_style+='当前是项目自定义指标，不能称为标准量表分数。'
        if scale=='coping_resources':
            conversational_style+='当前了解应对与支持资源的出现频率，保留资源存在的正向含义，不改问缺乏资源的频率，不倒置计分。'
        if (scale,index) in POLARITY_GUARDS:
            conversational_style+='保留问题的负向含义，问清困难或缺少的情况，不把有兴趣、能放松等正向经历误记为症状。'
        if self.pending:
            option=OPTIONS_BY_SCALE[scale][self.pending[0]]
            if scale=='coping_resources':
                return base + conversational_style + (f'温和复述供用户纠正：谢谢你告诉我。最近两周，你提到“{topic}”这样的应对或支持资源时，频率大约是“{option}”，我理解得对吗？'
                               '不推断用户缺乏韧性，不把资源存在与否当成诊断；不换话题、不要求报具体天数。')
            return base + conversational_style + (f'温和复述供用户纠正：谢谢你告诉我。最近两周，“{topic}”出现的情况是“{option}”，我这样理解对吗？'
                           '保留用户描述的含义，不引导选择；不换话题、不要求报具体天数。')
        options=OPTIONS_BY_SCALE[scale]
        if self.core_only:
            conversational_style+='把近两周和大约多少天问在同一个问题里。只回答“有时”“有点”“经常”时，顺着原话自然问大概有几天，再继续其它话题。'
        opener = CORE_OPENERS.get((scale,index)) if self.core_only else None
        if opener:
            conversational_style += f'可直接采用这个支持性问法：“{opener}”其中已包含一句支持性回应，可按用户原话调整这句回应，不再额外叠加安慰；保留后面的题意和时间范围，等用户回答。'
        return base + conversational_style + (f'后台已根据对话线索安排进一步了解。下一次回应先接住用户经历，再自然衔接一个关于最近两周“{topic}”的简短问题，不要只说“你继续说”。'
                       f'若自由表达无法整理出频率，才温和澄清，选项为：{"、".join(options)}。'
                       '不引导选择，不猜测答案。已确认一个条目后，先简短回应，再自然衔接后台指定的下一项；不能把一轮通话限制成一个条目，也不要在尚缺信息时反复说随时再来聊。每次只问一个具体小问题，连续了解两三项后留出倾诉或休息空间，用户不愿意、痛苦或想结束时立即停止。')


def recall_date(timestamp):
    return datetime.fromisoformat(timestamp).astimezone(timezone(timedelta(hours=8))).date().isoformat()


def verify_saved_call_answers(records):
    """Read the complete transcript in sequence and return grounded current-call items."""
    if any(row.role=='user' and row.text_status=='completed' and (
            declines_collection(row.content,question_pending=True)
            or is_explicit_crisis_text(row.content)) for row in records):
        return {}
    controller=Screening(True)
    controller.core_only=controller.direct_collection=controller.verifying_saved_call=True
    controller.target_scales=list(CORE_TARGETS)
    controller.stage='collecting'
    for row in records:
        if row.role=='user' and row.text_status!='completed':
            continue
        text=row.content if row.text_status=='completed' and row.playback_status!='interrupted' else ''
        controller.observe(SimpleNamespace(message_id=row.external_message_id,role=row.role,
            text=text,final=True,occurred_at=row.occurred_at))
        if controller.stage in ('urgent','declined'):
            return {}
        if controller.stage!='collecting':
            break
    return controller.answers


def has_collected_items(payload):
    return bool(payload.get('triggered', True) and any(s.get('answered', 0) > 0 for s in payload.get('scales', [])))


def session_answers(trace, uid, sid, view):
    """Keep evidence for one login period even if a later stream saves a partial view."""
    answers = {}
    if (trace is not None and trace.owner == uid and
            (not view.get('manual_started_at') or trace.payload.get('episode_id')==view.get('episode_id'))):
        answers.update(trace.payload.get('session_answers', {}))
    for scale in view.get('scales', []):
        name = scale['scale']
        if name not in CORE_TARGETS:
            continue
        for index, item in enumerate(scale['items'], 1):
            refs = item.get('source_refs') if item else None
            if refs and all(ref['recording_session_id'] == sid for ref in refs):
                answers[f'{name}:{index}'] = item
    return answers


def save_result(uid, sid, controller):
    from ..database import SessionLocal
    # Ordinary conversation must not create empty PHQ/GAD records.
    if not controller.enabled and controller.stage != 'urgent':
        return False
    with SessionLocal() as db:
        view=controller.view()
        payload = {k:view[k] for k in
            ('version','stage','triggered','detector_status','detector_version','review_status','review_mode','demo_mode','trigger_origin','manual_started_at','protocol','purchase_notice_version',
             'observations','history_session_ids','history_danger_unresolved','episode_id','window_end','transport_diagnostics')}
        payload['session_answers'] = session_answers(db.get(CollectionTrace, sid), uid, sid, view)
        db.merge(CollectionTrace(session_id=sid,owner=uid,payload=payload))
        if has_collected_items(view) or (controller.manual_started_at and db.get(ScreeningResult,sid)):
            db.merge(ScreeningResult(session_id=sid, owner=uid, payload=view))
        db.commit()
    return has_collected_items(view)
