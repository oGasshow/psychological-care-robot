"""Count current, owner-scoped utterances once per SEGA collection cycle."""
from concurrent.futures import ThreadPoolExecutor
import logging
import time

from sqlalchemy import Boolean, Column, ForeignKey, Integer, JSON, String, and_, func

from ..care.models import AnalysisJob, AnalysisResult, InputRevision
from ..care.service import digest, effective_map
from ..care.settings import engine_configuration
from ..database import Base
from ..robot_records import RecordMessage, RecordSession, now, transaction
from . import sega_live

THRESHOLD = 9
log = logging.getLogger(__name__)
_close_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='voice-close')


class NegativeEmotionState(Base):
    __tablename__ = 'robot_voice_negative_emotion_state'
    key = Column(String(80), primary_key=True)
    owner = Column(Integer, ForeignKey('users.id'), nullable=False)
    is_test = Column(Boolean, nullable=False)
    negative_count = Column(Integer, nullable=False)
    last_counted_record_id = Column(Integer, nullable=False)
    counted_record_ids = Column(JSON, nullable=False)
    last_session_id = Column(Integer)
    last_status = Column(String(32))
    updated_at = Column(String(32), nullable=False)


def key(uid, is_test):
    return f'{uid}:{int(is_test)}'


def mark_closed(db, session):
    """Make a saved checkpoint (including final close) immediately recoverable."""
    table = sega_live.SegaStaging
    timestamp = time.time()
    # Do not transfer the staged PCM blob back over the tunnel just to mark it due.
    updated = db.query(table).filter_by(session_id=session.id, owner=session.user_id).update(
        {table.gate_after: timestamp}, synchronize_session=False)
    if not updated:
        db.add(table(session_id=session.id, owner=session.user_id, is_test=session.is_test,
                     inputs={}, expires=timestamp + sega_live.MAX_INPUT_AGE, gate_after=timestamp))


def _claim_gate(db, uid, sid, timestamp):
    # Both the immediate executor and the recovery worker must win this same
    # conditional update. A crashed worker leaves a reclaimable lease.
    table = sega_live.SegaStaging
    return db.query(table).filter(table.owner == uid, table.session_id == sid,
                                  table.gate_after <= timestamp).update(
        {table.gate_after: timestamp + 90}, synchronize_session=False)


def _after_close(uid, sid, count):
    try:
        from ..care.worker import Worker
        worker = Worker()
        for _ in range(max(1, (count + 24) // 25)):
            if not worker.scan(limit=25, session_id=sid):
                break
    except Exception as exc:
        log.warning('close_analysis_enqueue_deferred error_type=%s', type(exc).__name__)
    try:
        with transaction(True) as db:
            claimed = _claim_gate(db, uid, sid, time.time())
        if claimed:
            process_closed(uid, sid)
    except Exception as exc:
        log.warning('voice_gate_deferred error_type=%s', type(exc).__name__)


def schedule_closed(uid, sid, count):
    # Pass only immutable identifiers/counts across the transaction boundary.
    return _close_pool.submit(_after_close, uid, sid, count)


def _collection_blocked(db, uid, is_test):
    from .care_status import recent_completion
    from .collection_plan import CollectionPlan, key as plan_key
    row = db.get(CollectionPlan, plan_key(uid, is_test))
    plan = row.payload if row and row.owner == uid else {}
    return bool((plan.get('needs_collection') and plan.get('target_scales')) or recent_completion(plan))


def _start_open_gate(uid, sid):
    """Publish the gate before the browser can reconnect. Reuse an outstanding lease."""
    with transaction(True) as db:
        session = db.get(RecordSession, sid)
        if (not session or session.user_id != uid or session.state != 'open'
                or session.source != 'doubao_realtime' or not session.external_session_id.startswith('voice_')):
            return False
        if _collection_blocked(db, uid, session.is_test):
            return False
        if db.query(sega_live.SegaVoiceJob.session_id).filter_by(session_id=sid,owner=uid).filter(
                sega_live.SegaVoiceJob.state.in_(('pending','running'))).first():
            return False
        table = sega_live.SegaStaging
        if db.query(table.session_id).filter_by(session_id=sid).filter(table.gate_after.isnot(None)).first():
            return False
        mark_closed(db, session)
        db.flush()
        return _claim_gate(db, uid, sid, time.time())


def schedule_open_gate(uid, sid):
    if _start_open_gate(uid, sid):
        return _close_pool.submit(process_closed, uid, sid)
    return None


def evaluate_checkpoint_gate(uid, sid):
    if _start_open_gate(uid, sid):
        return process_closed(uid, sid)
    with transaction() as db:
        job = db.query(sega_live.SegaVoiceJob.state).filter_by(session_id=sid, owner=uid).scalar()
        if job in ('pending','running'):
            return job
        if db.query(sega_live.SegaStaging.session_id).filter_by(session_id=sid,owner=uid).filter(
                sega_live.SegaStaging.gate_after.isnot(None)).first():
            return 'awaiting_sentiment'
    return None


def reset_after_completion(db, uid, is_test, completed_at):
    # Late uploads are also fenced by occurred_at in _snapshot.
    latest = db.query(func.max(RecordMessage.id)).join(
        RecordSession, RecordSession.id == RecordMessage.recording_session_id).filter(
        RecordSession.user_id == uid, RecordSession.is_test == is_test,
        RecordMessage.role == 'user', RecordMessage.occurred_at <= completed_at).scalar() or 0
    state = db.get(NegativeEmotionState, key(uid, is_test))
    if not state:
        state = NegativeEmotionState(key=key(uid,is_test),owner=uid,is_test=is_test)
        db.add(state)
    state.last_counted_record_id = max(state.last_counted_record_id or 0,latest)
    state.negative_count = 0
    state.counted_record_ids = {}
    state.updated_at = now()


def _snapshot(db, uid, is_test, config, sid=None):
    state = db.get(NegativeEmotionState, key(uid, is_test))
    # Enqueue and assessment completion advance this cursor. Within a cycle,
    # revision-aware labels let a correction or deletion change the total.
    cursor = state.last_counted_record_id if state else 0
    known = state.counted_record_ids if state else {}
    query = db.query(RecordMessage, AnalysisJob.input_snapshot_hash, AnalysisResult.data).join(
        RecordSession, RecordSession.id == RecordMessage.recording_session_id
    ).outerjoin(InputRevision, InputRevision.record_id == RecordMessage.id).outerjoin(
        AnalysisJob, and_(
            AnalysisJob.record_id == RecordMessage.id, AnalysisJob.owner == uid,
            AnalysisJob.session_id == RecordSession.id, AnalysisJob.state == 'succeeded',
            AnalysisJob.input_revision == func.coalesce(InputRevision.revision, 0),
            AnalysisJob.engine_kind == config['engine_kind'],
            AnalysisJob.engine_version == config['engine_version'],
            AnalysisJob.config_version == config['config_version'],
        )
    ).outerjoin(AnalysisResult, AnalysisResult.job_id == AnalysisJob.id).filter(
        RecordSession.user_id == uid, RecordSession.is_test == is_test,
        RecordSession.state.in_(('open', 'closed')),
        (RecordSession.state == 'closed') | (RecordSession.id == sid),
        RecordMessage.role == 'user', RecordMessage.text_status == 'completed',
        RecordMessage.id > cursor, func.length(func.trim(RecordMessage.content)) > 0,
    )
    from .collection_plan import CollectionPlan
    plan = db.get(CollectionPlan, key(uid, is_test))
    if plan and plan.owner == uid and not plan.payload.get('needs_collection') and plan.payload.get('completed_at'):
        query = query.filter(RecordMessage.occurred_at > plan.payload['completed_at'])
    rows = query.all()
    drafts = effective_map(db, [row for row, _, _ in rows])
    labels, missing = {}, {}
    for row, text_hash, data in rows:
        draft = drafts[row.id]
        text = draft['effective_content']
        revision = draft['input_revision']
        previous = known.get(str(row.id))
        if data and text_hash == digest(text):
            labels[str(row.id)] = [revision, data.get('emotion_label') == 'negative']
        elif previous and previous[0] == revision:
            labels[str(row.id)] = previous
        else:
            missing[str(row.id)] = (revision, text)
    return cursor, labels, missing


def _classify(text, active, core):
    if active.engine == 'doubao_realtime':
        from ..care.sentiment import analyze
    else:
        from care_core import analyze
    return analyze(text, active.engine, settings=core).get('emotion_label') == 'negative'


def _finish_gate(db, session, stage, state, count):
    sid, uid = session.id, session.user_id
    status = 'skipped_below_threshold'
    consumed = False
    if count >= THRESHOLD:
        if not stage.audio or stage.expires <= time.time() or len(stage.inputs.get('pairs', [])) != 3:
            status = 'insufficient_data'
        elif not sega_live.available() or not sega_live.allowed_for(session.is_test):
            status = 'not_configured'
        else:
            capture = sega_live.CallAudio(stage.inputs['gender'])
            capture.pairs = sega_live.staged_pairs(stage)
            result = sega_live.enqueue(uid, sid, capture, db=db, new_cycle=True)
            status = result['status'] if result else 'not_configured'
            if status == 'pending' and not result['duplicate']:
                consumed = True
                state.last_counted_record_id = max(map(int, state.counted_record_ids))
                state.negative_count = 0
                state.counted_record_ids = {}
    state.last_session_id = sid
    state.last_status = status
    if session.state == 'closed' or consumed:
        db.delete(stage)
    else:
        stage.gate_after = None
    return status


def _skip_gate(db, session, stage):
    if not _collection_blocked(db, session.user_id, session.is_test):
        return False
    if session.state == 'closed':
        db.delete(stage)
    else:
        stage.gate_after = None
    return True


def process_closed(uid, sid):
    """Do slow classification outside transactions, then revalidate and commit atomically."""
    active, core, config = engine_configuration()
    with transaction() as db:
        session = db.get(RecordSession, sid)
        if not session or session.user_id != uid or session.state not in ('open','closed'):
            return
        stage = db.query(sega_live.SegaStaging.gate_after, sega_live.SegaStaging.owner).filter_by(session_id=sid).first()
        if not stage or stage.gate_after is None or stage.owner != uid:
            return
        is_test = session.is_test
        lease = stage.gate_after
        blocked = _collection_blocked(db, uid, is_test)
        if not blocked:
            _, labels, missing = _snapshot(db, uid, is_test, config, sid)
            # If even all unknown turns cannot reach nine, avoid a cloud
            # round-trip on the fast path. The worker will classify them.
            if (session.state == 'open' and active.engine != 'rules'
                    and sum(v[1] for v in labels.values()) + len(missing) < THRESHOLD):
                missing = {}
        else:
            missing = {}
    instant = {}
    # The normal worker has typically classified all but the most recent turns.
    # Bound each background pass; remaining messages are picked up on a later poll.
    deadline = time.monotonic() + 12
    for rid, (revision, text) in missing.items():
        if time.monotonic() > deadline:
            break
        try:
            instant[rid] = [revision, _classify(text, active, core)]
        except Exception as exc:
            log.warning('voice_gate_classification_deferred error_type=%s', type(exc).__name__)
            break
    with transaction(True) as db:
        session = db.get(RecordSession, sid)
        stage = db.get(sega_live.SegaStaging, sid)
        if (not session or session.user_id != uid or session.state not in ('open','closed') or session.is_test != is_test
                or not stage or stage.owner != uid or stage.is_test != is_test or stage.gate_after is None):
            return
        if stage.gate_after != lease:
            return
        if _skip_gate(db, session, stage):
            return 'collection_active'
        cursor, labels, remaining = _snapshot(db, uid, is_test, config, sid)
        for rid, (revision, _) in remaining.items():
            if rid in instant and instant[rid][0] == revision:
                labels[rid] = instant[rid]
        state = db.get(NegativeEmotionState, key(uid, is_test))
        if not state:
            state = NegativeEmotionState(key=key(uid, is_test), owner=uid, is_test=is_test, last_counted_record_id=cursor)
            db.add(state)
        state.counted_record_ids = labels
        state.negative_count = count = sum(negative for _, negative in labels.values())
        state.updated_at = now()
        unknown = remaining.keys() - labels.keys()
        if unknown and stage.expires > time.time() and (session.state == 'closed' or count + len(unknown) >= THRESHOLD):
            stage.gate_after = time.time() + 10
            return 'awaiting_sentiment'
        return _finish_gate(db, session, stage, state, count)


def recover_staged():
    """Recover interrupted gates and purge expired, unfinalized audio even when idle."""
    table = sega_live.SegaStaging
    timestamp = time.time()
    with transaction() as db:
        row = db.query(table.owner, table.session_id).filter(table.gate_after <= timestamp).order_by(
            table.gate_after, table.session_id).first()
        expired = db.query(table.session_id).filter(table.gate_after.is_(None), table.expires <= timestamp).first()
    if row or expired:
        with transaction(True) as db:
            if expired:
                db.query(table).filter(table.gate_after.is_(None), table.expires <= timestamp).delete()
            if row:
                claimed = _claim_gate(db, row.owner, row.session_id, timestamp)
        if row and claimed:
            process_closed(row.owner, row.session_id)
