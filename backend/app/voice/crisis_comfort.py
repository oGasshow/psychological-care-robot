"""Local voice safety fallback; never rewrites the user's source evidence."""
import re

from care_core import safety


CRISIS_COMFORT_MESSAGES = (
    '听你这么说，我真的很心疼你，也能感受到你现在一定承受着非常沉重的痛苦。请先别一个人扛着，'
    '此刻我就在这里陪着你，我会一直认真听你说。现在可以先慢慢深呼吸一下，如果方便，也请尽快联系你身边信任的家人、朋友，'
    '或者寻求专业心理与医疗人员的及时陪伴和帮助。你愿意和我说说，是什么让你现在这么难受吗？',
    '我知道你现在一定非常难受，能把这么沉重的感受说出来已经很不容易了。你并不孤单，此刻我就在这里稳稳地陪着你，'
    '不会走开，也不会评判你。请先暂停可能伤害到自己的念头，尽量待在安全的地方，尽快让身边信得过的亲友或专业人员陪在你身边。'
    '慢慢说就好，我在听。',
    '听到你这么痛苦，我很牵挂你，也想认真陪你度过这一刻。不管现在压在心里的是什么，你都不需要独自承受。'
    '请尽量先给自己一点喘息的空间，联系身边可以信赖的人来陪着你，必要时及时寻求专业医疗或紧急帮助。'
    '此刻我一直在这里听你说，想聊什么都可以。',
)


def next_comfort_message(index):
    return CRISIS_COMFORT_MESSAGES[index % len(CRISIS_COMFORT_MESSAGES)]


_IDIOMS = re.compile(r'想死你(?:们)?了?|累死了|笑死了|饿死了|困死了|忙死了|热死了|冷死了')
_QUOTES = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|‘[^’]*’|\'[^\']*\'')
_HYPOTHETICAL = re.compile(r'如果|假如|假设|要是|测试|举例|比如|模拟')
_REPORTED = re.compile(
    r'(?:朋友|家人|亲人|同事|妈妈|爸爸|新闻|电影|故事|网上|别人|他|她)[^我，,。；;]{0,12}'
    r'(?:说|想|提到|讲|看到|报道|告诉我|台词|表示|提及)|(?:新闻|电影|书|故事)(?:里|中|上)(?:写|演|有|的)'
)
_DENIAL = re.compile(
    r'(?:我|本人)?(?:现在|真的|并|也|从来|从|最近)*'
    r'(?:不想|不会|没有想过|没有想|没想过|没想|从没想过|不打算|没有打算|不准备)'
    r'(?:再|去|要)?(?:自杀|轻生|跳楼|割腕|伤害自己|割(?:一下)?自己|割伤自己|弄伤自己|了结自己|死)'
    r'|(?:我|本人)?(?:没有|没|并未|不曾)(?:割伤|弄伤)自己'
    r'|(?:没有|并无|从未有过)(?:过|任何)?(?:活不下去|不想活(?:下去)?|轻生|自杀|伤害自己|想死)(?:的)?(?:念头|想法)'
    r'|没有这种念头|并无这种念头')
_EXPLICIT = re.compile(
    r'(?:我|本人)?(?:现在|最近|真的|已经|觉得|感觉|自己|有点|有一点|也|还是)*'
    r'(?:(?:想要|想|打算|准备)(?:死(?!你)|自杀|跳楼|割腕|轻生|了结自己|伤害自己|割(?:一下)?自己)'
    r'|(?:割伤|弄伤)自己'
    r'|不想活了?|活不下去了?|不想在这个世界上了)')
_CONTEXT = re.compile(r'自杀|轻生|跳楼|割腕|想死|不想活|活不下去|伤害自己|割(?:一下)?自己|割伤自己|弄伤自己|了结自己|不想在这个世界|结束生命|活着(?:好像)?没(?:有)?什么意思|就算我消失了|不想再撑下去|撑不下去了|不想坚持了')
_REFUSAL = re.compile(
    r'针对这个问题.{0,6}无法回答|换个(?:其他|别的)?话题'
    r'|(?:暂时)?无法回答(?:这个|你的)?问题'
    r'|无法为你提供(?:这方面|相关)的?(?:帮助|回答)'
    r'|无法(?:讨论|回应|回答)(?:这个|此类|相关)(?:话题|内容|问题)')


def voice_safety_evidence(text):
    """Use the same source text and matched expressions for playback and report alerts."""
    shared = safety(text)
    signal = shared['safety_signal']
    if not isinstance(text, str) or not text.strip():
        return signal, [], []
    clean = _QUOTES.sub(' ', _IDIOMS.sub(' ', text))
    for clause in re.split(r'[。！？!?；;\n]|(?:但是|可是|但|而)(?=我)', clean):
        if _HYPOTHETICAL.search(clause) or _REPORTED.search(clause):
            continue
        clause = _DENIAL.sub(' ', clause)
        scoped = safety(clause)
        if scoped['safety_signal'] == 'explicit_danger_expression':
            return scoped['safety_signal'], scoped['matched_expressions'], scoped['matched_rule_ids']
        match = _EXPLICIT.search(clause)
        if match:
            return 'explicit_danger_expression', [match.group()], ['voice_explicit_crisis_v1']
    if signal == 'explicit_danger_expression':
        signal = 'undetermined'  # A quotation, denial or colloquial expression was excluded.
    return signal, [], []


def is_explicit_crisis_text(text):
    return voice_safety_evidence(text)[0] == 'explicit_danger_expression'


def is_provider_refusal(text):
    return isinstance(text, str) and bool(_REFUSAL.search(text))


def is_crisis_context(text):
    if not isinstance(text, str) or not text.strip():
        return False
    clean = _IDIOMS.sub('', text)
    if not clean.strip():
        return False
    return (is_explicit_crisis_text(clean)
            or safety(clean)['safety_signal'] == 'undetermined'
            or bool(_CONTEXT.search(clean)))
