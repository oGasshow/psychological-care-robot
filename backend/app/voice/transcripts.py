"""Pure transcript/interrupt state: stable IDs, current turns, no audio devices."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import re


def explicit_end_request(text):
    """Match a standalone request to end the call in final user text."""
    normalized = re.sub(r'[，,、\s]', '', text).rstrip('。！!')
    return bool(re.fullmatch(
        r'(?:好(?:的)?|那)?(?:我们)?(?:先|就|现在)?结束(?:(?:这次|本次)?(?:通话|对话|聊天)(?:吧|啦)?|吧)'
        r'|(?:我)?(?:现在|暂时)?不想(?:再|继续)?(?:和|跟|与)你(?:说话|讲话|聊天|聊)(?:了|啦|吧)?'
        r'|(?:好(?:的)?|可以的)?我(?:现在|暂时)?(?:有点)?不想聊天了(?:我们)?下次再聊吧?',
        normalized,
    ))


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')

@dataclass
class Utterance:
    key: str
    role: str
    turn_id: str
    text: str = ''
    final: bool = False
    recorded: bool = False
    interrupted: bool = False
    done: bool = False
    occurred_at: str = ''
    scripted_text: str = ''
    audio_sent: bool = False
    provider_response_id: str | None = None
    stream_id: str = ''

    @property
    def message_id(self):
        return self.role+'_'+hashlib.sha256((self.stream_id + self.key).encode()).hexdigest()[:32]

    def public(self, final=False):
        return dict(type='transcript.final' if final else 'transcript.delta', message_id=self.message_id,
                    role=self.role, text=self.text, turn_id=self.turn_id, interrupted=self.interrupted,occurred_at=self.occurred_at)

    def wire(self):
        return dict(external_message_id=self.message_id, turn_id=self.turn_id, role=self.role,
                    content=self.text, occurred_at=self.occurred_at,
                    text_status='completed' if self.final else 'canceled',
                    playback_status='not_applicable' if self.role=='user' else 'interrupted' if self.interrupted else 'unknown')

class Transcripts:
    def __init__(self, stream_id=''):
        self.stream_id = stream_id
        self.users, self.responses, self.aliases = {}, {}, {}
        self.active_user = None
        self.active_response = None
        self.turn = 0
        self.waiting_cancel = False
        self.queued_speech = None
        self.safety_reply = None
        self.user_rounds = {}
        self.cut_audio_turn = None

    @property
    def live_safety(self):
        entry = self.safety_reply
        return entry if entry and not entry.done and not entry.interrupted else None

    def queue_speech(self, text, reply, *, prefix='followup_'):
        # Keep the scripted line off the transcript until matching audio is sent.
        entry=Utterance(prefix+reply.key, 'assistant', reply.turn_id,
                        occurred_at=utc_now(), scripted_text=text, stream_id=self.stream_id)
        self.responses[entry.key]=entry
        self.queued_speech=entry
        if prefix=='safety_':
            self.safety_reply=entry
        return entry

    def user(self, event):
        named = event.get('item_id') or event.get('question_id')
        round_id = event.get('round_id')
        current = self.user_rounds.get(str(round_id)) if round_id is not None else None
        if current is None:
            current = self.users.get(self.active_user)
        elif not named:
            named = current.key
        if named and named not in self.users and current and not current.final and not current.text and current.key.startswith('user_turn_'):
            # The provider's .started may have an empty item_id. Adopt the real
            # ASR ID on the first delta instead of creating a phantom extra turn.
            del self.users[current.key]
            current.key=named;self.users[named]=current
        key = named or (current.key if current and not current.final else None)
        if not key:
            key = f'user_turn_{self.turn+1}'
        if key not in self.users:
            self.turn += 1
            self.users[key] = Utterance(key,'user',f'turn_{self.turn}',occurred_at=utc_now(),stream_id=self.stream_id)
            # Seeduplex opens an ASR slot while the previous turn's TTS is
            # pending/playing. Anonymous PCM still belongs to that audio stream.
            if self.live_safety is None:
                self.active_response=None
        entry = self.users[key]
        if round_id is not None:
            self.user_rounds[str(round_id)] = entry
        if entry.turn_id == f'turn_{self.turn}':
            self.active_user = key
        return entry

    def response(self, event):
        question, response = event.get('question_id'), event.get('response_id')
        question_key='question_'+question if question else None
        previous=self.responses.get(self.aliases.get(question_key)) if question_key else None
        # A canceled response and its scripted replacement can share a question.
        # A known response ID must always retain its original identity.
        turn_id = self.live_safety.turn_id if self.live_safety else f'turn_{self.turn}'
        key = self.aliases.get(response) or (self.aliases.get(question_key) if question_key else None) or (question_key or response or self.active_response or f'reply_{turn_id}')
        current = self.responses.get(self.active_response)
        if (response and response not in self.aliases and not question and current
                and current.key==f'reply_{turn_id}' and current.provider_response_id is None
                and not current.interrupted and not current.done and event['type']=='response.output_audio.started'):
            # The text can arrive anonymously and get its provider ID at audio start.
            key=current.key
        if (event['type']=='response.output_audio.started' and event.get('tts_type')=='default'
                and self.live_safety and key==self.live_safety.key):
            # A late default stream labels its subsequent anonymous PCM as the
            # canceled reply, even if the fallback has already requested TTS.
            key=f'reply_{turn_id}'
        if response and response not in self.aliases and previous:
            if previous.scripted_text or previous.provider_response_id not in (None, response):
                key=response
        if self.turn==0 and self.active_response=='greeting':key='greeting'
        scripted_start = (self.queued_speech is not None and event['type']=='response.output_audio.started'
                          and event.get('tts_type')=='chat_tts_text')
        if scripted_start:
            key=self.queued_speech.key
            self.queued_speech=None
            self.waiting_cancel=False
            self.cut_audio_turn=None
        if question_key and not key.startswith('safety_') and (
                question_key not in self.aliases or not self.responses.get(key) or not self.responses[key].interrupted):
            self.aliases[question_key]=key
        if response:
            self.aliases[response] = key
        if key not in self.responses:
            parent=self.users.get(question) or previous or self.live_safety
            self.responses[key] = Utterance(key,'assistant',parent.turn_id if parent else turn_id,occurred_at=utc_now(),stream_id=self.stream_id)
        entry = self.responses[key]
        if response:
            entry.provider_response_id=response
        if not entry.interrupted or scripted_start:
            self.active_response = key
        return entry

    def interrupt(self):
        if self.live_safety:
            self.cut_audio_turn = self.live_safety.turn_id
        active = [u for u in self.responses.values() if not u.done and not u.interrupted]
        for entry in active:
            entry.interrupted = True
        self.waiting_cancel = bool(active)
        return active

    def apply(self, event):
        kind = event['type']
        if kind.startswith('conversation.item.input_audio_transcription.'):
            entry = self.user(event)
            if kind.endswith('.started'):
                return entry, None
            if entry.final:
                return entry, None
            if kind.endswith(('.delta','.completed')):
                full_text = next((event[field] for field in ('text','transcript')
                                  if (event.get(field) or '').strip()), None)
                entry.text = full_text if full_text is not None else entry.text + (event.get('delta') or '')
                if kind.endswith('.delta'):
                    return entry, entry.public()
                entry.final = True
                return entry, entry.public(True) if entry.text.strip() else None
            if kind.endswith('.failed'):
                return entry, dict(type='status',state='transcription_failed',message='这句话未能识别清楚，可以再说一次。')
        if kind.startswith('response.output_'):
            if (self.cut_audio_turn and kind in ('response.output_audio.delta','response.output_audio.done')
                    and not event.get('question_id') and not event.get('response_id')):
                return None, None
            if (self.waiting_cancel and not event.get('question_id') and not event.get('response_id')
                    and not (kind.startswith('response.output_audio.') and self.live_safety
                             and self.active_response == self.live_safety.key)
                    and not (self.queued_speech and kind=='response.output_audio.started'
                             and event.get('tts_type')=='chat_tts_text')):
                current=self.users.get(self.active_user)
                if current and current.final and kind.startswith('response.output_text.') and self.active_response is None:
                    self.waiting_cancel=False
                else:return None, None
            entry = self.response(event)
            if entry.interrupted:
                return entry, None
            if self.cut_audio_turn:
                user = self.users.get(self.active_user)
                if (entry is self.live_safety or
                        (user and user.final and entry.turn_id==user.turn_id and entry.turn_id!=self.cut_audio_turn)):
                    self.cut_audio_turn=None
            if self.waiting_cancel and (event.get('question_id') or event.get('response_id')):
                user = self.users.get(self.active_user)
                if user and user.final and entry.turn_id==user.turn_id:
                    # The new reply is identified. Subsequent PCM omits both
                    # IDs, even if the previous reply's cancel ACK is late.
                    self.waiting_cancel=False
            if entry.scripted_text:
                if entry.key.startswith('safety_') and kind=='response.output_audio.started':
                    entry.text=entry.scripted_text
                    return entry,entry.public()
                if kind=='response.output_audio.done':
                    entry.done=True
                    if (entry.audio_sent or entry.key.startswith('safety_')) and not entry.final:
                        entry.text=entry.scripted_text
                        entry.final=True
                        return entry,entry.public(True)
                return entry,None
            if kind=='response.output_text.delta' and not entry.final:
                entry.text += event.get('delta','')
                return entry, entry.public()
            if kind=='response.output_text.done' and not entry.final:
                entry.text = event.get('text') or event.get('transcript') or entry.text
                entry.final = True
                return entry, entry.public(True) if entry.text.strip() else None
            if kind=='response.output_audio.done':entry.done=True
            return entry, None
        if kind=='response.canceled':
            # An ACK for the old response must not reset/discard a newer response.
            self.waiting_cancel = False
            if (self.queued_speech and self.queued_speech.interrupted
                    and not self.queued_speech.key.startswith('safety_')):
                self.queued_speech=None
        if kind=='response.done':
            identifier=event.get('response_id') or event.get('response',{}).get('id')
            key=self.aliases.get(identifier) if identifier else self.active_response
            if key in self.responses and not self.responses[key].key.startswith('safety_'):
                self.responses[key].done=True
        return None, None

    def unfinished(self):
        return [u for u in [*self.users.values(),*self.responses.values()] if u.text.strip() and not u.recorded]
