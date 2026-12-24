"""Collect opted-in audio and mark eligible accounts from completed SEGA jobs."""
from collections import deque
import hashlib
import json
import logging
import os
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import Boolean, Column, Float, ForeignKey, Integer, JSON, LargeBinary, String

from ..care.models import InputRevision
from ..database import Base
from ..robot_records import RecordError, RecordMessage, RecordSession, now, summary, transaction
from . import sega

FRAME = struct.Struct('<320h')
MIN_FRAMES = 15
MAX_FRAMES = 3000  # 60 seconds per selected answer.
MAX_INPUT_AGE = 1800
log = logging.getLogger(__name__)


def silence_seconds():
    try:
        return max(15, min(300, int(os.getenv('ROBOT_CARE_VOICE_SILENCE_SECONDS', '20'))))
    except ValueError:
        return 20


def vad_threshold():
    try:
        return max(300, min(12000, int(os.getenv('ROBOT_CARE_VOICE_VAD_RMS', '1480'))))
    except ValueError:
        return 1480


def speech_frame(pcm, threshold=None):
    samples = FRAME.unpack(pcm)
    if sum(x*x for x in samples) < len(samples) * (threshold or vad_threshold())**2:
        return False
    # Reject DC, low-frequency hum and high-frequency hiss before debounce.
    crossings = sum((a < 0) != (b < 0) for a, b in zip(samples, samples[1:]))
    return 4 <= crossings <= 130


class VoiceGate:
    def __init__(self):
        self.threshold = vad_threshold()
        self.window = deque(maxlen=12)

    def observe(self, pcm):
        candidate = speech_frame(pcm, self.threshold)
        self.window.append(candidate)
        return candidate, candidate and sum(self.window) >= 6


class CallAudio:
    def __init__(self, gender):
        self.gender = gender
        self.reset()
        self.played = set()
        self.pairs = []
        self.used_questions = set()
        self.previous_question = None

    def reset(self):
        self.lead = deque(maxlen=6)
        self.pcm = bytearray()
        self.last_voice = 0
        self.voice_frames = 0
        self.overflow = False
        self.turn = None

    def append(self, pcm, speech):
        if self.overflow:
            return
        if not self.pcm:
            if not speech:
                self.lead.append(pcm)
                return
            self.pcm.extend(b''.join(self.lead))
            self.lead.clear()
        if len(self.pcm) >= FRAME.size * MAX_FRAMES:
            self.overflow = True
            self.pcm.clear()
            return
        self.pcm.extend(pcm)
        if speech:
            self.last_voice = len(self.pcm)
            self.voice_frames += 1

    def start(self, entry):
        if self.turn and self.turn != entry.turn_id:
            self.reset()
        self.turn = entry.turn_id

    def finish_turn(self, entry, responses):
        samples = bytes(self.pcm[:self.last_voice])
        if (self.turn == entry.turn_id and not self.overflow and self.voice_frames >= MIN_FRAMES
                and len(samples) >= MIN_FRAMES * FRAME.size and entry.text.strip()):
            turn_number = int(entry.turn_id.split('_')[-1])
            candidates = [(order,reply) for order,reply in enumerate(responses.values())
                          if reply.role == 'assistant' and reply.final and reply.text.strip()
                          and reply.turn_id.split('_')[-1].isdigit()
                          and int(reply.turn_id.split('_')[-1]) < turn_number
                          and reply.message_id not in self.used_questions]
            if not candidates and self.previous_question and turn_number == 1:
                self.pairs.append((self.previous_question, entry.message_id, samples))
                self.previous_question = None
            if candidates:
                candidates.sort(key=lambda item:(int(item[1].turn_id.split('_')[-1]),item[0]),reverse=True)
                question = next((reply for _,reply in candidates if not reply.interrupted), candidates[0][1])
                self.pairs.append((question.message_id, entry.message_id, samples))
                self.used_questions.add(question.message_id)
                del self.pairs[:-3]
        self.reset()


class SegaVoiceJob(Base):
    __tablename__ = 'robot_voice_sega_jobs'
    session_id = Column(Integer, ForeignKey('robot_record_sessions.id'), primary_key=True)
    owner = Column(Integer, nullable=False, index=True)
    is_test = Column(Boolean, nullable=False)
    state = Column(String(24), nullable=False, index=True)
    expires = Column(Float, nullable=False)
    lease = Column(Float, nullable=False, default=0)
    token = Column(String(40))
    inputs = Column(JSON, nullable=False)
    audio = Column(LargeBinary)
    result = Column(JSON)


def extractor_config():
    from ..deployment import edge
    from ..private_temp import volatile_available
    if edge() and os.name != 'nt' and not volatile_available():return None
    path = os.getenv('ROBOT_CARE_SEGA_EXTRACTOR_CONFIG')
    if not path:
        return None
    try:
        path = Path(path).resolve(strict=True)
        settings = json.loads(path.read_text(encoding='utf-8-sig'))
        for key in ('answer_encoder', 'question_encoder', 'zh_en_translation', 'emotion_classifier'):
            model = Path(settings[key])
            if (not model.is_absolute() or not (model/'config.json').is_file()
                    or not ((model/'model.safetensors').is_file() or (model/'model.safetensors.index.json').is_file())):
                return None
        window, hop = settings['audio_window_ms'], settings['audio_hop_ms']
        if type(window) is int and type(hop) is int and 250 <= window <= 5000 and 20 <= hop <= window:
            return path
    except (OSError, ValueError, KeyError, TypeError):
        return None


def available():
    return extractor_config() is not None and sega.status()['installed']


def allowed_for(is_test):
    if is_test:
        return True
    path = extractor_config()
    if path is None:
        return False
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig')).get('test_only', True) is False
    except (OSError, ValueError, AttributeError):
        return False


PHASES = {
    'open': (0, '对话已暂存，结束对话或退出登录时归档'),
    'queued': (15, '对话已保存，等待分析'),
    'extracting_features': (45, '正在提取语音与文本特征'),
    'inferring_sega': (80, '正在进行 SEGA 模型推理（CPU 模式预计需 1～3 分钟）'),
    'succeeded': (100, '分析完成'),
    'failed': (100, '分析未完成，对话已保存'),
    'skipped_below_threshold': (100, '对话已保存，尚未达到分析条件'),
    'insufficient_data': (100, '对话已保存，有效语音问答不足三组'),
    'not_configured': (100, '对话已保存，当前设备未启用分析'),
    'not_queued': (100, '对话已保存'),
    'source_changed': (100, '记录已更正，分析已停止'),
    'expired': (100, '语音暂存已过期，对话文字已保存'),
    'awaiting_sentiment': (15, '对话已保存，正在核对情绪记录'),
}


def progress(state):
    phase = {'pending': 'queued', 'running': 'extracting_features'}.get(state, state)
    if phase not in PHASES:
        phase = 'failed'
    percent, message = PHASES[phase]
    return dict(phase=phase, progress_pct=percent, phase_message=message)


class SegaStaging(Base):
    __tablename__ = 'robot_voice_sega_staging'
    session_id = Column(Integer, ForeignKey('robot_record_sessions.id', ondelete='CASCADE'), primary_key=True)
    owner = Column(Integer, ForeignKey('users.id'), nullable=False)
    is_test = Column(Boolean, nullable=False)
    expires = Column(Float, nullable=False, index=True)
    inputs = Column(JSON, nullable=False)
    audio = Column(LargeBinary)
    gate_after = Column(Float, nullable=True, index=True)


def stage_audio(uid, sid, capture):
    """Merge the last three completed Q/A clips without storing transcript copies."""
    if capture is None or not capture.pairs:
        return
    with transaction(True) as db:
        session = db.get(RecordSession, sid)
        if not session or session.user_id != uid or session.state != 'open':
            raise RecordError(409, 'session_closed')
        previous = db.get(SegaStaging, sid)
        timestamp = time.time()
        pairs = []
        if previous and previous.expires > timestamp and previous.audio:
            pairs = staged_pairs(previous)
        # Replayed acknowledgements are idempotent.
        unique = {answer: (question, answer, samples) for question, answer, samples in pairs + capture.pairs}
        clips, raw = [], bytearray()
        for question, answer, samples in list(unique.values())[-3:]:
            clips.append(dict(question=question, answer=answer, offset=len(raw), size=len(samples)))
            raw.extend(samples)
        db.merge(SegaStaging(session_id=sid, owner=uid, is_test=session.is_test,
                             expires=timestamp + MAX_INPUT_AGE, audio=bytes(raw),
                             inputs=dict(gender=capture.gender, pairs=clips)))


def staged_pairs(row):
    return [(pair['question'], pair['answer'], row.audio[pair['offset']:pair['offset'] + pair['size']])
            for pair in row.inputs.get('pairs', [])]


def enqueue(uid, sid, capture, *, strict=False, db=None, new_cycle=False):
    if db is None:
        with transaction(True) as writer:
            return enqueue(uid, sid, capture, strict=strict, db=writer, new_cycle=new_cycle)
    session = db.get(RecordSession, sid)
    if not session or session.user_id != uid or session.state == 'deleted':
        if strict:
            raise RecordError(404, 'not_found')
        return
    info = summary(db, session)
    complete = info['is_complete']
    if session.state == 'open' and not strict:
        complete = 0 < info['received_record_count'] == info['max_received_sequence_no']
    if type(session.is_test) is not bool or not complete:
        if strict:
            raise RecordError(409, 'sega_session_not_complete')
        return
    if not allowed_for(session.is_test):
        if strict:
            raise RecordError(409, 'sega_extractor_test_only')
        return
    existing = db.get(SegaVoiceJob, sid)
    if strict and session.external_session_id.startswith('voice_') and (not existing or existing.state == 'insufficient_data'):
        # A manual clip submission must not bypass the login-period speech gate.
        raise RecordError(409, 'sega_voice_gate_required')
    if existing and (existing.state in ('pending','running') or
                     (not new_cycle and session.state != 'open' and (not strict or existing.state != 'insufficient_data'))):
        return {'session_id': sid, 'status': existing.state, 'duplicate': True}
    keys = [key for q, a, _ in capture.pairs for key in (q, a)]
    messages = {m.external_message_id: m for m in db.query(RecordMessage).filter_by(
        recording_session_id=sid, text_status='completed').filter(RecordMessage.external_message_id.in_(keys))}
    pairs, pcm = [], bytearray()
    last = 0
    for question_key, answer_key, samples in capture.pairs:
        question, answer = messages.get(question_key), messages.get(answer_key)
        if (not question or not answer or question.role != 'assistant' or answer.role != 'user'
                or not question.content.strip() or not answer.content.strip()
                or not MIN_FRAMES * FRAME.size <= len(samples) <= MAX_FRAMES * FRAME.size or len(samples) % 2
                or not last < question.sequence_no < answer.sequence_no
                or revision(db, question.id) or revision(db, answer.id)):
            continue
        pairs.append(dict(question_id=question.id, answer_id=answer.id, offset=len(pcm), size=len(samples)))
        pcm.extend(samples)
        last = answer.sequence_no
    complete = len(pairs) == 3
    if not complete and new_cycle:
        return {'session_id': sid, 'status': 'insufficient_data', 'duplicate': False}
    if strict and not complete:
        raise RecordError(422, 'sega_invalid_question_answer_sources')
    job = existing or SegaVoiceJob(session_id=sid, owner=uid, is_test=session.is_test)
    job.lease, job.token = 0, None
    job.state = 'pending' if complete else 'insufficient_data'
    job.expires = time.time() + MAX_INPUT_AGE
    job.inputs = {'pairs': pairs, 'gender': capture.gender} if complete else {}
    job.audio = bytes(pcm) if complete else None
    job.result = progress(job.state)
    db.add(job)
    return {'session_id': sid, 'status': job.state, 'duplicate': False}


def infer(config, inputs, audio, on_inference=None):
    python, _ = sega.config()
    env = {key: val for key, val in os.environ.items() if not any(
        word in key.upper() for word in ('KEY','TOKEN','PASSWORD','SECRET','DATABASE_URL'))}
    if os.name == 'nt':
        import struct
        source=json.dumps(inputs,ensure_ascii=False).encode('utf-8')
        payload=struct.pack('!I',len(source))+source+audio
        result=subprocess.run([str(python),'-X','utf8',str(sega.BACKEND/'tools/sega_extract.py'),
            '--pipe',str(config)],input=payload,env=env,capture_output=True,timeout=sega.timeout_seconds('EXTRACT'),
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode or not result.stdout or len(result.stdout)>16*1024*1024:
            return {'status':'failed','error_type':'feature_extraction_failed'}
        if on_inference:
            on_inference()
        value=sega.execute(features_bytes=result.stdout)
        if value['status']=='succeeded':
            value['source_kind']='automatic_voice_experimental'
            value['automatic_questionnaire_trigger']=True
            value['feature_sha256']=hashlib.sha256(result.stdout).hexdigest()
        return value
    from ..private_temp import sensitive_directory
    with sensitive_directory('sega-voice-') as directory:
        path = Path(directory)
        (path/'input.json').write_text(json.dumps(inputs, ensure_ascii=False), encoding='utf-8')
        (path/'audio.pcm').write_bytes(audio)
        bundle = path/'features.npz'
        result = subprocess.run([str(python), '-X', 'utf8', str(sega.BACKEND/'tools/sega_extract.py'),
            str(config), str(path/'input.json'), str(path/'audio.pcm'), str(bundle)], env=env,
            capture_output=True, timeout=sega.timeout_seconds('EXTRACT'), creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode:
            return {'status': 'failed', 'error_type': 'feature_extraction_failed'}
        if on_inference:
            on_inference()
        value = sega.execute(features=bundle)
        if value['status'] == 'succeeded':
            value['source_kind'] = 'automatic_voice_experimental'
            value['automatic_questionnaire_trigger'] = True
            value['feature_sha256'] = hashlib.sha256(bundle.read_bytes()).hexdigest()
        return value


def revision(db, rid):
    value = db.get(InputRevision, rid)
    return value.revision if value else 0


def step(*, session_id=None):
    config = extractor_config()
    timestamp = time.time()
    expired = (SegaVoiceJob.audio.is_not(None), SegaVoiceJob.expires <= timestamp)
    ready = [SegaVoiceJob.state.in_(('pending', 'running')), SegaVoiceJob.lease <= timestamp]
    if session_id is not None:
        ready.append(SegaVoiceJob.session_id == session_id)
        expired += (SegaVoiceJob.session_id == session_id,)
    if config is not None and not allowed_for(False):
        ready.append(SegaVoiceJob.is_test.is_(True))
    with transaction(False) as db:
        ids = db.query(SegaVoiceJob.session_id)
        if ids.filter(*expired).first() is None and (config is None or ids.filter(*ready).first() is None):
            return False
    with transaction(True) as db:
        db.query(SegaVoiceJob).filter(*expired).update(
            {SegaVoiceJob.state: 'expired', SegaVoiceJob.result: progress('expired'), SegaVoiceJob.audio: None, SegaVoiceJob.inputs: {}, SegaVoiceJob.token: None})
        if config is None:
            return False
        job = db.query(SegaVoiceJob).filter(*ready).order_by(SegaVoiceJob.session_id).first()
        if not job:
            return False
        sid, token, audio = job.session_id, uuid4().hex, job.audio
        duration = max(600, sega.timeout_seconds('EXTRACT') + sega.timeout_seconds('INFER') + 60)
        job.state, job.token, job.lease = 'running', token, timestamp + duration
        job.expires = max(job.expires, job.lease + 60)
        job.result = progress('extracting_features')
        inputs = {'pairs': [], 'gender': job.inputs['gender']}
        revisions = {}
        for pair in job.inputs['pairs']:
            question, answer = (db.get(RecordMessage, pair[key]) for key in ('question_id', 'answer_id'))
            if not question or not answer or any(revision(db, row.id) != 0 for row in (question, answer)):
                job.result = progress('source_changed')
                job.state, job.audio, job.inputs, job.token = 'source_changed', None, {}, None
                return True
            inputs['pairs'].append({**pair, 'question': question.content, 'answer': answer.content})
            revisions.update({question.id: 0, answer.id: 0})
    def inference_started():
        with transaction(True) as db:
            running = db.get(SegaVoiceJob, sid)
            if running is None or running.token != token:
                raise ValueError('sega_lease_lost')
            running.result = progress('inferring_sega')

    try:
        value = infer(config, inputs, audio, inference_started)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        value = {'status': 'failed', 'error_type': 'sega_execution_unavailable'}
    with transaction(True) as db:
        job = db.get(SegaVoiceJob, sid)
        if not job or job.token != token:
            return True
        job.audio, job.inputs, job.token = None, {}, None
        if job.expires <= time.time():
            job.state = 'expired'
        elif any(revision(db, rid) != version for rid, version in revisions.items()):
            job.state = 'source_changed'
        elif (value.get('status') == 'succeeded' and type(value.get('model_class')) is int
              and value['model_class'] in (0, 1)
              and value.get('record_ids') == [p['answer_id'] for p in inputs['pairs']]
              and value.get('question_record_ids') == [p['question_id'] for p in inputs['pairs']]):
            job.state = 'succeeded'
            job.result = {**value, 'input_revisions': revisions, 'analyzed_at': now()}
        else:
            job.state = 'failed'
        job.result = {**(job.result or {}), **progress(job.state)}
        owner, is_test = job.owner, job.is_test
        from .care_status import sega_risk_positive
        positive = job.state == 'succeeded' and sega_risk_positive(job.result)
    if positive:
        from .collection_plan import prepare_sega_plan
        prepare_sega_plan(owner, is_test)
    return True


def run(stop):
    delay=2
    while not stop.is_set():
        try:
            from .negative_emotion import recover_staged
            recover_staged()
            processed=step()
        except Exception as error:
            # Preserve jobs and never log raw private inputs/SQL.
            log.warning('sega_voice_poll_retry error_type=%s backoff_seconds=%s',type(error).__name__,delay)
            stop.wait(delay);delay=min(30,delay*2)
            continue
        delay=2
        if not processed:stop.wait(2)


def followup(uid, is_test):
    from .care_status import profile
    return profile(uid, is_test)
