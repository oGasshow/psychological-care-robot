"""Reuse the existing durable Outbox; HTTP is kept off audio/event callbacks."""
import os
from pathlib import Path
import time
import threading
import uuid
from sqlalchemy.engine import make_url
from robot_client import Outbox, Transport, Worker
from .transcripts import utc_now
from ..deployment import edge
from ..robot_records import RecordMessage, RecordSession, transaction, summary
from ..care.service import effective_map
REMOTE_PENDING = {}
REMOTE_PENDING_LOCK = threading.RLock()
PENDING_AUDIO = {}


def has_pending(uid):
    with REMOTE_PENDING_LOCK:
        return bool(REMOTE_PENDING.get(uid) or PENDING_AUDIO.get(uid))


def save_audio_or_defer(uid, external, result, capture):
    from .sega_live import MAX_INPUT_AGE, stage_audio
    if result['type'] == 'records.saved':
        try:
            stage_audio(uid, result['recording_session_id'], capture)
            return
        except Exception:
            result['type'] = 'records.pending'
            result['pending'] = max(1, result.get('pending', 0))
    # A failed database write keeps only bounded audio in memory for a retry.
    with REMOTE_PENDING_LOCK:
        expires = time.time() + MAX_INPUT_AGE
        PENDING_AUDIO.setdefault(uid, {})[external] = (expires, capture)

    def discard_expired():
        with REMOTE_PENDING_LOCK:
            items = PENDING_AUDIO.get(uid, {})
            if items.get(external, (None,))[0] == expires:
                items.pop(external, None)

    expiry = threading.Timer(MAX_INPUT_AGE, discard_expired)
    expiry.daemon = True
    expiry.start()


def retry_audio(uid):
    from .sega_live import stage_audio
    with REMOTE_PENDING_LOCK:
        pending = dict(PENDING_AUDIO.get(uid, {}))
    for external, (expires, capture) in pending.items():
        if expires > time.time():
            with transaction() as db:
                session = db.query(RecordSession).filter_by(
                    user_id=uid, external_session_id=external, source='doubao_realtime', state='open').first()
                sid = session.id if session else None
            if sid:
                stage_audio(uid, sid, capture)
        with REMOTE_PENDING_LOCK:
            PENDING_AUDIO.get(uid, {}).pop(external, None)


def directory(uid):
    if edge():
        raise RuntimeError('local_business_spool_disabled_in_edge_mode')
    from ..config import DATABASE_URL
    database=make_url(DATABASE_URL).database
    parent=Path(database).resolve().parent if database and database!=':memory:' else Path(__file__).resolve().parents[3]/'runtime'
    root=Path(os.getenv('ROBOT_CARE_VOICE_OUTBOX_DIR',str(parent/'voice_outbox'))).resolve()/f'user_{uid}'
    root.mkdir(parents=True,exist_ok=True)
    return root

def internal_base(scope):
    explicit=os.getenv('ROBOT_CARE_VOICE_RECORD_BASE_URL')
    if explicit:return explicit
    server=scope.get('server')
    if not server:raise ValueError('voice_internal_api_unavailable')
    host,port=server
    if host in ('0.0.0.0','::'):host='127.0.0.1'
    if ':' in host:host='['+host+']'
    return f'http://{host}:{port}'

def active_voice(db, uid, is_test):
    return db.query(RecordSession).filter(
        RecordSession.user_id == uid, RecordSession.is_test == is_test,
        RecordSession.source == 'doubao_realtime', RecordSession.state == 'open',
        RecordSession.external_session_id.startswith('voice_', autoescape=True),
    ).order_by(RecordSession.started_at.desc(), RecordSession.id.desc()).first()


def active_snapshot(uid, is_test, *, messages=False):
    with transaction() as db:
        session = active_voice(db, uid, is_test)
        if not session:
            return None
        value = summary(db, session)
        if messages:
            rows = db.query(RecordMessage).filter_by(recording_session_id=session.id).order_by(
                RecordMessage.sequence_no).all()
            drafts = effective_map(db, rows)
            value['messages'] = [
                dict(message_id=row.external_message_id, role=row.role,
                     text=drafts[row.id]['effective_content'], final=row.text_status == 'completed',
                     interrupted=row.playback_status == 'interrupted', occurred_at=row.occurred_at,
                     sequence_no=row.sequence_no) for row in rows
            ]
        return value


def session_body(uid, is_test, device_id):
    existing = active_snapshot(uid, is_test)
    if existing:
        fields = ('source', 'device_id', 'external_session_id', 'started_at', 'is_test')
        return {field: existing[field] for field in fields}, existing
    return dict(source='doubao_realtime', device_id=device_id, external_session_id='voice_' + uuid.uuid4().hex,
                started_at=utc_now(), is_test=is_test), None


class DurableRecorder:
    def __init__(self,uid,token,base,*,is_test,device_id='voice_bridge'):
        body, current = session_body(uid, is_test, device_id)
        self.external = body['external_session_id']
        self.uid = uid
        self.transport=Transport(base,token,timeout=3)
        self.box=Outbox(directory(uid)/(self.external+'.sqlite'),base,uid,transport=self.transport,upload_policy='after_close')
        self.box.create_session(body)
        if current:
            with self.box.write() as db:
                row = self.box.session(db, self.external)
                db.execute('UPDATE sessions SET next_sequence=max(next_sequence, ?) WHERE id=?',
                           (current['max_received_sequence_no'] + 1, row['id']))
        self.closed=False
        self.io_lock=threading.RLock()

    def enqueue(self,entry):
        if not entry.recorded and entry.text.strip():
            self.box.enqueue(self.external,entry.wire())
            entry.recorded=True

    def sync_partial(self,seconds=3.5):
        """Upload one coalesced checkpoint; serialize with final close/retries."""
        with self.io_lock:
            if self.closed:return dict(type='records.pending',recording_session_id=None,pending=1)
            previous=self.box.upload_policy;self.box.upload_policy='streaming'
            try:
                result=flush(self.box,self.transport,self.external,seconds=seconds)
                result['upload_policy']='same_session_checkpoint';return result
            finally:self.box.upload_policy=previous

    def pause(self):
        try:
            return self.sync_partial(seconds=10)
        finally:
            self.transport.close()

    def finish(self):
        with self.io_lock:
            if not self.closed:self.box.close_session(self.external,utc_now());self.closed=True
            try:return flush(self.box,self.transport,self.external)
            finally:self.transport.close()


def flush(box,transport,external=None,seconds=8):
    worker=Worker(box,transport,retry_base=.3,retry_cap=2)
    until=time.monotonic()+seconds
    while time.monotonic()<until:
        rows=[r for r in box.status() if external is None or r['external']==external]
        if rows and all(r['state']=='acked' for r in rows):break
        if any(r['state'] in ('dead_letter','blocked_auth','paused_retry') for r in rows):break
        if not worker.step():time.sleep(.12)
    rows=[r for r in box.status() if external is None or r['external']==external]
    saved=bool(rows) and all(r['state']=='acked' for r in rows)
    sid=next((r['server_id'] for r in rows if r['server_id']),None)
    return dict(type='records.saved' if saved else 'records.pending',recording_session_id=sid,
                pending=sum(r['state']!='acked' for r in rows),upload_policy='after_close')

def retry(uid,token,base,paths=None):
    if edge():
        with REMOTE_PENDING_LOCK:
            pending=list(REMOTE_PENDING.get(uid,[]))
        results=[]
        for recorder in pending:
            recorder.transport=Transport(base,token,timeout=6)
            if recorder.ended_at is None:
                results.append(recorder.pause())
            else:
                results.append(recorder.finish())
        if not any(r['pending'] for r in results):
            retry_audio(uid)
        return dict(items=results,pending=sum(r['pending'] for r in results),storage='server')
    results=[]
    with_transport=Transport(base,token,timeout=3)
    try:
        for path in paths if paths is not None else directory(uid).glob('voice_*.sqlite'):
            box=Outbox(path,base,uid,transport=with_transport,upload_policy='after_close')
            # Reconnect may resume this same session. Never seal it just to flush.
            box.upload_policy = 'streaming'
            if any(r['state']=='blocked_auth' for r in box.status()):box.resume()
            result=flush(box,with_transport)
            results.append(result)
    finally:with_transport.close()
    if paths is None and not any(r['pending'] for r in results):
        retry_audio(uid)
    return dict(items=results,pending=sum(r['pending'] for r in results))


class ServerRecorder:
    """No local disk spool. ACKs mean a committed write to the shared server DB."""
    persistent_local = False

    def __init__(self, uid, token, base, *, is_test, device_id='voice_bridge'):
        body, current = session_body(uid, is_test, device_id)
        self.external = body['external_session_id']
        self.transport = Transport(base, token, timeout=6)
        self.io_lock = threading.RLock()
        self.closed, self.pending, self.ended_at = False, [], None
        self.uid = uid
        try:
            if current is None:
                response = self.transport.request('POST', '/api/robot-records/sessions', json=body)
                response.raise_for_status()
                current = response.json()
            self.sid = current['recording_session_id']
            self.sequence = current['max_received_sequence_no']
        except BaseException:
            self.transport.close();raise

    def enqueue(self, entry):
        with self.io_lock:
            if entry.recorded or not entry.text.strip():return
            self.sequence+=1
            self.pending.append(dict(sequence_no=self.sequence,**entry.wire()))
            entry.recorded=True
            self._flush()

    def _flush(self):
        while self.pending:
            try:
                response=self.transport.request('POST',f'/api/robot-records/sessions/{self.sid}/messages',json=self.pending[0])
                response.raise_for_status()
            except Exception:
                return False
            self.pending.pop(0)
        return True

    def sync_partial(self, seconds=3.5):
        with self.io_lock:
            saved=self._flush()
            return dict(type='records.saved' if saved else 'records.pending',
                recording_session_id=self.sid if saved else None,pending=len(self.pending),
                upload_policy='server_only',storage='server')

    def pause(self):
        try:
            result = self.sync_partial()
            with REMOTE_PENDING_LOCK:
                pending = REMOTE_PENDING.setdefault(self.uid, [])
                if result['pending'] and self not in pending:
                    pending.append(self)
                elif not result['pending'] and self in pending:
                    pending.remove(self)
            return result
        finally:
            self.transport.close()

    def finish(self):
        with self.io_lock:
            if self.closed:return dict(type='records.saved',recording_session_id=self.sid,pending=0,storage='server')
            if self.ended_at is None:self.ended_at=utc_now()
            result=None
            try:
                if not self._flush():
                    result=dict(type='records.pending',recording_session_id=self.sid,pending=len(self.pending),storage='server')
                    return result
                response=self.transport.request('POST',f'/api/robot-records/sessions/{self.sid}/close',json=dict(
                    ended_at=self.ended_at,last_sequence_no=self.sequence))
                response.raise_for_status();self.closed=True
                result=dict(type='records.saved',recording_session_id=self.sid,pending=0,storage='server')
                return result
            except Exception:
                result=dict(type='records.pending',recording_session_id=self.sid,pending=max(1,len(self.pending)),storage='server')
                return result
            finally:
                self.transport.close()
                with REMOTE_PENDING_LOCK:
                    rows=REMOTE_PENDING.setdefault(self.uid,[])
                    if result and result['type']=='records.pending' and self not in rows:rows.append(self)
                    if self.closed and self in rows:rows.remove(self)


def Recorder(*args, **kwargs):
    return (ServerRecorder if edge() else DurableRecorder)(*args, **kwargs)
