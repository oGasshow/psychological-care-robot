"""End-to-end tests of pause/resume, account boundaries and the negative gate."""
import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from app.database import SessionLocal, engine
from app.robot_records import RecordSession, now, transaction
from app.voice import api, negative_emotion as gate, recording, sega, sega_live
from app.voice.transcripts import Utterance
from test_voice_bridge import authenticate, cloud, setup_bridge, use_database_recorder

VOICE = '/api/robot-voice'
PCM = (b'\x00\x08'*40+b'\x00\xf8'*40)*60


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.setenv('ROBOT_CARE_COLLECTION_DEMO', 'false')
    monkeypatch.setenv('ROBOT_CARE_VOICE_OUTBOX_DIR', str(tmp_path))
    monkeypatch.setenv('ROBOT_CARE_ANALYSIS_ENGINE', 'rules')
    monkeypatch.setattr(sega_live, 'available', lambda: True)
    monkeypatch.setattr(sega_live, 'allowed_for', lambda flag: True)
    monkeypatch.setattr(recording, 'REMOTE_PENDING', {})
    monkeypatch.setattr(recording, 'PENDING_AUDIO', {})


def create(actor, name, texts, is_test=True):
    sid = actor.create('voice_' + name, is_test=is_test, started_at=now()).json()['recording_session_id']
    clip = sega_live.CallAudio('female')
    for i, text in enumerate(texts):
        q, a = f'q{i}', f'a{i}'
        assert actor.send(sid, 2*i+1, role='assistant', playback_status='completed',
                          content='最近过得如何？', external_message_id=q, occurred_at=now()).status_code == 201
        assert actor.send(sid, 2*i+2, content=text, external_message_id=a, occurred_at=now()).status_code == 201
        clip.pairs.append((q, a, PCM))
    sega_live.stage_audio(actor.uid, sid, clip)
    return sid


def finalize(actor):
    result = actor.request('POST', VOICE + '/session/finalize')
    assert result.status_code == 200, result.text
    # Wait for the submitted pass only in tests that inspect its side effects.
    gate._close_pool.submit(lambda: None).result(timeout=15)
    return result.json()


def gate_result(actor):
    receipt = finalize(actor)
    assert receipt['sega_status'] == 'awaiting_sentiment' and not receipt['sega_queued']
    status = sega.session_status(actor.uid, receipt['recording_session_id'])
    with transaction() as db:
        count = db.get(gate.NegativeEmotionState, gate.key(actor.uid, True)).negative_count
    return status['automatic_status'], count


def test_three_clips_count_across_pauses_and_enqueue_once_at_nine(actors, monkeypatch):
    actor, other = actors
    negative = '我今天很难过。'
    first = create(actor, 'eight', [negative]*8)
    assert gate_result(actor) == ('skipped_below_threshold', 8)
    assert not finalize(actor)['finalized']
    assert finalize(other)['negative_count'] == 0
    with transaction() as db:
        assert db.get(sega_live.SegaVoiceJob, first) is None
        assert db.get(sega_live.SegaStaging, first) is None
    second = create(actor, 'nine', ['今天散步很开心。', '我去上课。', negative])
    assert other.request('GET', f'{VOICE}/sega/sessions/{second}').status_code == 404
    assert gate_result(actor) == ('pending', 0)
    assert not finalize(actor)['finalized']
    with transaction() as db:
        assert db.query(sega_live.SegaVoiceJob).count() == 1
        assert db.get(sega_live.SegaStaging, second) is None
        job = db.get(sega_live.SegaVoiceJob, second)
        assert len(job.audio) == len(PCM)*3 and job.result['progress_pct'] == 15
    monkeypatch.setattr(sega_live, 'extractor_config', lambda: 'fixture')
    seen = []

    def infer(config, inputs, samples, on_inference):
        with SessionLocal() as db:
            job = db.get(sega_live.SegaVoiceJob, second)
            assert job.lease > time.time() + 590
            seen.append(job.result['phase'])
        on_inference()
        seen.append(sega.session_status(actor.uid, second)['phase'])
        return dict(status='succeeded', model_class=0, device='cpu',
                    record_ids=[p['answer_id'] for p in inputs['pairs']],
                    question_record_ids=[p['question_id'] for p in inputs['pairs']])

    monkeypatch.setattr(sega_live, 'infer', infer)
    assert sega_live.step() and not sega_live.step()
    assert seen == ['extracting_features', 'inferring_sega']
    result = actor.request('GET', f'{VOICE}/sega/sessions/{second}').json()
    assert result['phase'] == 'succeeded' and result['progress_pct'] == 100 and result['phase_message']
    create(actor, 'next-cycle', [negative])
    assert gate_result(actor)[1] == 1


def test_incomplete_audio_preserves_credit_and_corrections_and_deletion_are_honored(actors):
    actor, _ = actors
    first = create(actor, 'history', ['我很难过。']*7)
    assert gate_result(actor)[1] == 7
    create(actor, 'short', ['我很难过。']*2)
    assert gate_result(actor) == ('insufficient_data', 9)
    rid = actor.messages(first).json()['items'][1]['record_id']
    assert actor.request('POST', f'/api/robot-insights/messages/{rid}/corrections', json={
        'request_id':'positive-fix', 'base_revision':0, 'content':'我很开心。',
    }).status_code == 201
    create(actor, 'positive', ['我很开心。']*3)
    assert gate_result(actor)[1] == 8
    assert actor.request('DELETE', f'/api/robot-records/sessions/{first}').status_code == 204
    create(actor, 'after-delete', ['我很开心。'])
    assert gate_result(actor)[1] == 2


def test_persisted_results_preferred_and_missing_classified_outside_write_lock(actors, monkeypatch):
    from app.care.worker import Worker
    actor, _ = actors
    sid = create(actor, 'classify', ['我很开心。', '我很难过。'])
    worker = Worker()
    worker.scan(session_id=sid)
    assert worker.step()
    calls = []

    def classify(text, active, core):
        calls.append(text)
        assert engine.pool.checkedout() == 0
        return True

    monkeypatch.setattr(gate, '_classify', classify)
    assert gate_result(actor)[1] == 1
    assert calls == ['我很难过。']
    assert gate.process_closed(actor.uid, sid) is None
    assert len(calls) == 1


@pytest.mark.parametrize('recorder_cls', [recording.DurableRecorder, recording.ServerRecorder])
def test_recorders_resume_max_sequence_and_restore_only_current_owner(actors, monkeypatch, recorder_cls):
    actor, other = actors

    class LocalTransport:
        def __init__(self, base, token, timeout):
            self.base_url, self.token = base, token

        def request(self, method, path, **kwargs):
            return actor.client.request(method, path, headers={'Authorization': 'Bearer ' + self.token}, **kwargs)

        def close(self):
            pass

    monkeypatch.setattr(recording, 'Transport', LocalTransport)
    monkeypatch.setattr(api, 'internal_base', lambda scope: 'http://localhost')
    for i in range(2):
        recorder = recorder_cls(actor.uid, actor.token, 'http://localhost', is_test=True)
        recorder.enqueue(Utterance('repeat-provider-key', 'user', 'turn_1', text=f'消息{i}', final=True,
                                   occurred_at=now(), stream_id=f'stream{i}'))
        result = recorder.pause()
        assert result['type'] == 'records.saved'
        if i == 0:
            sid = result['recording_session_id']
            old_external = recorder.external
        assert result['recording_session_id'] == sid and recorder.external == old_external
        assert actor.detail(sid).json()['state'] == 'open'
        assert other.request('GET', VOICE + '/session/active').json()['messages'] == []
        assert actor.request('GET', f'/api/robot-insights/reports/template/{sid}').status_code == 409
    data = actor.request('GET', VOICE + '/session/active').json()
    assert [m['text'] for m in data['messages']] == ['消息0', '消息1']
    assert [m['sequence_no'] for m in data['messages']] == [1, 2]
    assert finalize(actor)['recording_session_id'] == sid
    assert actor.detail(sid).json()['is_complete']
    assert not actor.request('GET', VOICE + '/session/active').json()['messages']


def test_next_login_closes_stranded_voice_only_for_authenticated_account_and_scope(actors):
    actor, other = actors
    sid = create(actor, 'stranded', ['我今天很开心。'])
    other_sid = create(other, 'other', ['我今天很开心。'])
    real_sid = create(actor, 'business', ['我今天很开心。'], is_test=False)
    body = {'username':'virtual_a', 'password':'wrong-password'}
    assert actor.client.post('/api/auth/login', json=body).status_code == 401
    assert actor.detail(sid).json()['state'] == 'open'
    body['password'] = 'fictional-only'
    assert actor.client.post('/api/auth/login', json=body).status_code == 200
    assert actor.detail(sid).json()['is_complete']
    assert other.detail(other_sid).json()['state'] == 'open'
    assert actor.detail(real_sid).json()['state'] == 'open'


def test_websocket_stages_last_three_across_streams_and_finalize_drains_active_voice(actors, monkeypatch):
    actor, _ = actors
    with cloud(['我今天很开心。'], frames_per_turn=15) as (url, _):
        setup_bridge(monkeypatch, url)
        use_database_recorder(monkeypatch, actor)
        for stream in range(2):
            with actor.client.websocket_connect(VOICE + '/live') as ws:
                authenticate(ws, actor)
                if stream == 0:
                    while ws.receive_json()['type'] != 'audio.done':
                        pass
                for _ in range(2):
                    for _ in range(15):
                        ws.send_bytes(PCM[:640])
                    while ws.receive_json()['type'] != 'audio.done':
                        pass
                if stream == 0:
                    ws.send_json({'type':'finish'})
                    while True:
                        event = ws.receive_json()
                        if event['type'] == 'records.saved':
                            sid = event['recording_session_id']
                            break
                    with transaction() as db:
                        assert db.get(RecordSession, sid).state == 'open'
                        assert len(db.get(sega_live.SegaStaging, sid).inputs['pairs']) == 2
                        assert db.get(sega_live.SegaVoiceJob, sid) is None
                else:
                    assert actor.uid in api.ACTIVE
                    receipt = finalize(actor)
                    assert receipt['recording_session_id'] == sid and not receipt['sega_queued']
        messages = actor.messages(sid).json()['items']
        assert len(messages) == 9 and len({m['external_message_id'] for m in messages}) == 9
        assert [m['sequence_no'] for m in messages] == list(range(1, 10))
        assert actor.detail(sid).json()['is_complete']


def test_silence_limits_and_staging_ttl(actors, monkeypatch):
    monkeypatch.delenv('ROBOT_CARE_VOICE_SILENCE_SECONDS', raising=False)
    assert sega_live.silence_seconds() == 20
    for raw, expected in [('bad', 20), ('2', 15), ('301', 300)]:
        monkeypatch.setenv('ROBOT_CARE_VOICE_SILENCE_SECONDS', raw)
        assert sega_live.silence_seconds() == expected
    actor, _ = actors
    sid = create(actor, 'expired', ['我很开心。']*4)
    with transaction(True) as db:
        staging = db.get(sega_live.SegaStaging, sid)
        assert [pair['answer'] for pair in staging.inputs['pairs']] == ['a1', 'a2', 'a3']
        staging.expires = 0
    gate.recover_staged()
    with transaction() as db:
        assert db.get(sega_live.SegaStaging, sid) is None
        assert db.get(RecordSession, sid).state == 'open'


def test_real_sega_cpu_with_cuda_hidden():
    root = Path(__file__).resolve().parents[2]
    python, reference = sega.config()
    if not python.is_file() or not (reference / 'EATD/3-model/checkpoints/sega_best.pt').is_file():
        pytest.skip('Requires local SEGA environment and author checkpoint')
    env = {k: v for k, v in os.environ.items() if not any(word in k.upper() for word in ('SECRET', 'PASSWORD', 'KEY', 'TOKEN', 'DATABASE_URL'))}
    env.update(CUDA_VISIBLE_DEVICES='-1', ROBOT_CARE_SEGA_DEVICE='cpu', ROBOT_CARE_SEGA_THREADS='2')
    proc = subprocess.run([str(python), '-X', 'utf8', str(root/'backend/tools/sega_infer.py'),
                           '--reference', str(reference), '--fixture'], cwd=root, env=env,
                          text=True, capture_output=True, encoding='utf-8', timeout=180)
    assert proc.returncode == 0, proc.stderr
    output = json.loads(proc.stdout)
    assert output['device'] == 'cpu' and output['status'] == 'succeeded'

def test_gate_retries_transient_classification_and_does_not_consume_twice(actors, monkeypatch):
    actor, _ = actors
    sid = create(actor, 'deferred', ['我很难过。']*9)
    calls = []

    def temporarily_unavailable(*args):
        calls.append(1)
        if len(calls) == 4:
            raise TimeoutError
        return True

    monkeypatch.setattr(gate, '_classify', temporarily_unavailable)
    assert gate_result(actor) == ('awaiting_sentiment', 3)
    with transaction(True) as db:
        row = db.get(sega_live.SegaStaging, sid)
        assert row.audio and db.get(sega_live.SegaVoiceJob, sid) is None
        row.gate_after = 0
    gate.recover_staged()
    gate.recover_staged()
    assert len(calls) == 10
    with transaction() as db:
        assert db.get(gate.NegativeEmotionState, gate.key(actor.uid, True)).negative_count == 0
        assert db.get(sega_live.SegaStaging, sid) is None
        assert db.get(sega_live.SegaVoiceJob, sid).state == 'pending'


def test_voice_silence_actually_pauses_without_closing_or_queuing(actors, monkeypatch):
    actor, _ = actors
    with cloud(['我今天很开心。'], ignore_silence=True, frames_per_turn=15) as (url, _):
        setup_bridge(monkeypatch, url)
        use_database_recorder(monkeypatch, actor)
        monkeypatch.setattr(sega_live, 'silence_seconds', lambda: .5)
        with actor.client.websocket_connect(VOICE + '/live') as ws:
            authenticate(ws, actor)
            while ws.receive_json()['type'] != 'audio.done':
                pass
            for _ in range(15):
                ws.send_bytes(PCM[:640])
            ws.send_bytes(bytes(640))
            while True:
                event = ws.receive_json()
                if event['type'] == 'records.saved':
                    sid = event['recording_session_id']
                    assert event['in_place'] and actor.uid in api.ACTIVE
                    break
            ws.send_json({'type':'finish'})
            while ws.receive_json()['type'] != 'records.saved':
                pass
    with transaction() as db:
        assert db.get(RecordSession, sid).state == 'open'
        assert len(db.get(sega_live.SegaStaging, sid).inputs['pairs']) == 1
        assert db.get(sega_live.SegaVoiceJob, sid) is None
    assert actor.request('GET', VOICE + '/session/active').json()['recording_session_id'] == sid


def test_three_streams_one_login_preserves_grounded_answers_and_all_emotion_points(actors, monkeypatch):
    from app.care.worker import Worker
    from app.voice import concern_detector
    from app.voice.collection_plan import store_plan
    from app.voice.screening import CORE_OPENERS, Screening, CollectionTrace, ScreeningResult

    actor, _ = actors
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED', 'true')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION', 'login-report-test')
    monkeypatch.setenv('ROBOT_CARE_CONCERN_REVIEW_MODE', 'post_session')
    monkeypatch.setattr(sega_live, 'silence_seconds', lambda: .6)
    async def quiet_review(data):
        return dict(decision='no_signal', target_scales=[], evidence=[], transition_ready=False)
    monkeypatch.setattr(concern_detector, 'assess', quiet_review)
    controller = Screening(True, 'login-report-test')
    controller.core_only = controller.direct_collection = True
    controller.review_mode = 'post_session'
    controller.concern(['prior'], 'test', ['PHQ-9'])
    store_plan(actor.uid, True, controller)
    sid = None
    exchanges = [
        (['今天去散步很开心。', '最近两周有三天。'], [CORE_OPENERS['PHQ-9',1], '谢谢你愿意说。']),
        (['今天学习有点难过。', '最近两周有九天。'], [CORE_OPENERS['PHQ-9',2], '我会认真听。']),
        (['今天和朋友去散步，很开心。'], ['能和朋友一起散步真好。']),
    ]
    for number, (users, replies) in enumerate(exchanges):
        with cloud(users, assistant_texts=replies, ignore_silence=True) as (url, _):
            setup_bridge(monkeypatch, url)
            use_database_recorder(monkeypatch, actor)
            with actor.client.websocket_connect(VOICE + '/live') as ws:
                authenticate(ws, actor)
                if number == 0:
                    while ws.receive_json()['type'] != 'audio.done':
                        pass
                for _ in users:
                    ws.send_bytes(PCM[:640])
                    while ws.receive_json()['type'] != 'audio.done':
                        pass
                if number == 0:
                    ws.send_bytes(bytes(640))
                else:
                    ws.send_json({'type': 'finish'})
                states = []
                while True:
                    event = ws.receive_json()
                    assert event['type'] not in ('records.error', 'error')
                    if event['type'] == 'status':
                        states.append(event['state'])
                    if event['type'] == 'records.saved':
                        break
                if number == 0:
                    assert 'silence_timeout' in states and event['in_place']
                    sid = event['recording_session_id']
                    ws.send_json({'type':'finish'})
                    while ws.receive_json()['type'] != 'records.saved':
                        pass
                assert event['recording_session_id'] == sid
        # Rehydration after a page reload must be read-only.
        for _ in range(2):
            assert actor.request('GET', VOICE + '/session/active').json()['recording_session_id'] == sid
            assert actor.detail(sid).json()['state'] == 'open'
        with transaction() as db:
            trace = db.get(CollectionTrace, sid)
            assert len(trace.payload['session_answers']) == min(number+1, 2)
    assert finalize(actor)['recording_session_id'] == sid
    history = actor.request('GET', '/api/robot-records/sessions').json()['items']
    assert len(history) == 1 and history[0]['is_complete'] and history[0]['state'] == 'closed'
    worker = Worker()
    worker.scan()
    while worker.step():
        pass
    report = actor.request('GET', f'/api/robot-insights/reports/template/{sid}?period=session').json()
    assert report['conversation_count'] == 1 and report['user_turns'] == 5
    assert report['summary'] == '本报告纳入 1 次完整对话段，共 5 条有效用户发言。'
    assert report['combined_score']['answered'] == 2
    assert report['combined_score']['observed_score'] == 3
    assert report['instruments'][0]['answered'] == 2
    turns = [row for row in actor.messages(sid).json()['items'] if row['role'] == 'user']
    assert [point['occurred_at'] for point in report['emotion_trend']['points']] == [r['occurred_at'] for r in turns]
    assert report['emotion_trend']['points'][-1]['score'] == 100

    # Reproduce the last stream persisting an empty view. Disable transcript
    # reconstruction to prove that it is the scoped, source-checked snapshot
    # that recovers the earlier answers, without changing either range report.
    from app.care.template_report import read_template_report
    with SessionLocal() as db:
        saved = db.get(ScreeningResult, sid)
        trace = db.get(CollectionTrace, sid)
        saved.payload = dict(saved.payload, scales=[], triggered=False, stage='companionship')
        trace.payload = dict(trace.payload, triggered=False, stage='companionship')
        db.flush()
        recovered = read_template_report(db, actor.uid, sid, 'session')
        assert recovered['combined_score']['observed_score'] == 3
        assert recovered['instruments'][0]['answered'] == 2
        for period in ('three_days', 'week'):
            period_report = read_template_report(db, actor.uid, sid, period)
            assert period_report['conversation_count'] == 1
            assert period_report['combined_score']['answered'] == 0
        db.rollback()


def test_mute_survives_both_deadlines_then_finalize_and_open_next_session(actors, monkeypatch):
    from app.care.models import AnalysisJob, AnalysisResult
    from app.care.worker import Worker

    actor, other = actors
    monkeypatch.setenv('ROBOT_CARE_VOICE_SILENCE_SECONDS', '20')
    with cloud(['我今天很开心。', '我今天很难过。']) as (url, received):
        setup_bridge(monkeypatch, url)
        use_database_recorder(monkeypatch, actor)
        with actor.client.websocket_connect(VOICE + '/live') as ws:
            authenticate(ws, actor)
            while ws.receive_json()['type'] != 'audio.done':
                pass
            ws.send_json({'type':'unmute'})
            ws.send_bytes(PCM[:640])
            while ws.receive_json()['type'] != 'audio.done':
                pass
            sid = actor.request('GET', VOICE + '/session/active').json()['recording_session_id']
            ws.send_json({'type':'mute'})
            # Wait past both the 6 s capture-gap guard and the actual 20 s silent save.
            time.sleep(21)
            diag = actor.request('GET', VOICE + '/diagnostics').json()
            assert diag['active'] and diag['transport']['capture_gap_count'] == 0
            assert received[-1]['type'] == 'input_audio_mute.commit'
            assert actor.detail(sid).json()['state'] == 'open'
            with transaction() as db:
                assert db.get(sega_live.SegaStaging, sid) is None
                assert db.get(sega_live.SegaVoiceJob, sid) is None
                assert not db.query(AnalysisJob).filter_by(session_id=sid).count()
            ws.send_json({'type':'unmute'})
            ws.send_bytes(PCM[:640])
            while True:
                event = ws.receive_json()
                assert event['type'] not in ('records.saved','error')
                if event['type'] == 'audio.done':
                    break
            active = actor.request('GET', VOICE + '/session/active').json()
            assert active['recording_session_id'] == sid
            assert len([m for m in active['messages'] if m['role']=='user']) == 2
            ws.send_json({'type':'finish'})
            assert finalize(actor)['recording_session_id'] == sid
        assert actor.detail(sid).json()['is_complete']
        assert actor.request('GET', '/api/auth/me').status_code == 200
        path = f'{VOICE}/sega/sessions/{sid}?include_report=true'
        assert other.request('GET', path).status_code == 404
        status = actor.request('GET', path).json()
        assert status['analysis_pending'] == 2 and status['progress_pct'] < 100
        worker = Worker()
        assert worker.step()
        assert actor.request('GET', path).json()['analysis_pending'] == 1
        assert worker.step()
        status = actor.request('GET', path).json()
        assert status['progress_pct'] == 100 and status['analysis_pending'] == 0
        with transaction() as db:
            assert db.query(AnalysisResult).join(AnalysisJob).filter(AnalysisJob.session_id==sid).count() == 2
        report = actor.request('GET', f'/api/robot-insights/reports/template/{sid}?period=session').json()
        assert [p['score'] for p in report['emotion_trend']['points']] == [100, 0]
        assert report['suggestions'] and report['conversation_count'] == 1
        with actor.client.websocket_connect(VOICE + '/live') as ws:
            authenticate(ws, actor)
            while ws.receive_json()['type'] != 'audio.done':
                pass
            ws.send_bytes(PCM[:640])
            while ws.receive_json()['type'] != 'audio.done':
                pass
            new_sid = actor.request('GET', VOICE + '/session/active').json()['recording_session_id']
            assert new_sid and new_sid != sid
            assert actor.detail(new_sid).json()['state'] == 'open'
            ws.send_json({'type':'finish'})
            while ws.receive_json()['type'] != 'records.saved':
                pass


def test_finalize_enqueues_all_report_inputs_beyond_first_batch(actors):
    from app.care.models import AnalysisJob
    actor, _ = actors
    sid = actor.create('voice_long_report',started_at=now()).json()['recording_session_id']
    for seq in range(1, 29):
        actor.send(sid, seq, content='我今天很开心。', occurred_at=now())
    assert finalize(actor)['recording_session_id'] == sid
    with transaction() as db:
        assert db.query(AnalysisJob).filter_by(session_id=sid,owner=actor.uid).count() == 28
    status = actor.request('GET', f'{VOICE}/sega/sessions/{sid}?include_report=true').json()
    assert status['analysis_pending'] == 28 and status['progress_pct'] < 100


def test_vad_rejects_noise_clicks_and_dc_keeps_leading_frames(monkeypatch):
    import math
    def tone(freq, amp):
        return sega_live.FRAME.pack(*(round(amp*math.sin(2*math.pi*freq*i/16000)) for i in range(320)))
    vad = sega_live.VoiceGate()
    speech = tone(200, 4200)
    for frame in [tone(200,1500),tone(50,8000),tone(6500,10000),bytes([0,8])*320]:
        assert not any(vad.observe(frame)[1] for _ in range(15))
    assert not vad.observe(speech)[1]
    for _ in range(12):assert not vad.observe(bytes(640))[1]
    assert [vad.observe(speech)[1] for _ in range(6)] == [False]*5+[True]
    monkeypatch.setenv('ROBOT_CARE_VOICE_VAD_RMS','4000')
    assert not sega_live.speech_frame(speech)
    audio = sega_live.CallAudio('male')
    for _ in range(10):audio.append(bytes(640),False)
    audio.append(speech,True)
    assert audio.pcm == bytes(640*6)+speech and audio.voice_frames==1


def test_silence_clock_freezes_and_stays_clean_until_real_activity():
    from app.voice.silence import SilenceClock
    stamp=[0.]
    clock=SilenceClock(20,clock=lambda:stamp[0])
    clock.unmute()
    stamp[0]=9.2
    clock.mute()
    stamp[0]=14.2
    clock.unmute()
    stamp[0]=24.99
    assert not clock.due()
    stamp[0]=25.01
    assert clock.due()
    clock.saved(clock.revision)
    clock.mute()
    clock.unmute()
    stamp[0]=125.
    assert not clock.due()
    clock.activity()
    stamp[0]=145.
    assert clock.due()


def test_live_checkpoint_is_in_place_once_and_reconnect_has_context(actors,monkeypatch):
    from app.voice.upstream import GREETING
    actor,_=actors
    monkeypatch.setattr(sega_live,'silence_seconds',lambda:.6)
    with cloud(['我养了一只小猫。','它叫豆豆。'],ignore_silence=True) as (url,received):
        setup_bridge(monkeypatch,url)
        use_database_recorder(monkeypatch,actor)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            while ws.receive_json()['type']!='audio.done':pass
            ws.send_bytes(PCM[:640])
            progress=[]
            while True:
                event=ws.receive_json()
                assert event['type']!='error'
                if event['type']=='save.progress':progress.append(event['percent'])
                if event['type']=='records.saved':break
            assert progress==[20,65,100] and event['in_place'] and not event['dirty']
            sid=event['recording_session_id']
            assert actor.detail(sid).json()['state']=='open'
            time.sleep(1.1)
            ws.send_bytes(PCM[:640])
            while True:
                event=ws.receive_json()
                assert event['type'] not in ('save.progress','records.saved','error')
                if event['type']=='audio.done':break
            ws.send_json({'type':'mute'})
            ws.send_json({'type':'checkpoint'})
            while True:
                event=ws.receive_json()
                if event['type']=='records.saved':break
            assert event['in_place'] and event['recording_session_id']==sid
            ws.send_json({'type':'finish'})
            while ws.receive_json()['type']!='records.saved':pass
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            ws.send_json({'type':'finish'})
            while ws.receive_json()['type']!='records.saved':pass
        launches=[e for e in received if e['type']=='session.create']
        assert len(launches)==2 and '豆豆' in json.dumps(launches[-1],ensure_ascii=False)
        assert sum(e.get('text')==GREETING for e in received)==1
        assert sum(r['content']==GREETING for r in actor.messages(sid).json()['items'])==1
        assert finalize(actor)['recording_session_id']==sid


def test_live_pause_preserves_remaining_budget_with_continuous_quiet_pcm(actors,monkeypatch):
    actor,_=actors
    monkeypatch.setenv('ROBOT_CARE_VOICE_SILENCE_SECONDS','20')
    with cloud(ignore_silence=True) as (url,_):
        setup_bridge(monkeypatch,url)
        use_database_recorder(monkeypatch,actor)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            while ws.receive_json()['type']!='audio.done':pass
            ws.send_json({'type':'unmute'})
            started=time.monotonic()
            while time.monotonic()-started<9:
                ws.send_bytes(bytes(640))
                time.sleep(.15)
            ws.send_json({'type':'mute'})
            time.sleep(5)
            ws.send_json({'type':'unmute'})
            while time.monotonic()-started<25.3:
                ws.send_bytes(bytes(640))
                time.sleep(.15)
            while True:
                event=ws.receive_json()
                if event['type']=='records.saved':break
                assert event.get('state')!='saving'
            assert event['in_place'] and 25<=time.monotonic()-started<29
            ws.send_json({'type':'finish'})
            while ws.receive_json()['type']!='records.saved':pass


def test_finalize_returns_before_slow_gate_and_worker_does_not_claim_twice(actors, monkeypatch):
    import threading
    actor, _ = actors
    sid = create(actor, 'slow_gate', ['我今天很难过。'])
    entered, release = threading.Event(), threading.Event()
    original = gate.process_closed
    calls = []

    def blocked(uid, target):
        calls.append((uid, target))
        entered.set()
        if not release.wait(8):
            raise TimeoutError
        return original(uid, target)

    monkeypatch.setattr(gate, 'process_closed', blocked)
    try:
        start = time.monotonic()
        result = actor.request('POST', VOICE + '/session/finalize')
        assert time.monotonic() - start < 2
        assert result.status_code == 200
        receipt = result.json()
        assert receipt['finalized'] and receipt['recording_session_id'] == sid
        assert receipt['sega_status'] == 'awaiting_sentiment' and not receipt['sega_queued']
        assert entered.wait(3)
        assert actor.detail(sid).json()['state'] == 'closed'
        progress = actor.request('GET', f'{VOICE}/sega/sessions/{sid}').json()
        assert progress['phase'] == 'awaiting_sentiment' and progress['progress_pct'] == 15
        assert actor.request('POST', VOICE + '/session/finalize').json()['recording_session_id'] is None
        gate.recover_staged()
        assert calls == [(actor.uid, sid)]
    finally:
        release.set()
    gate._close_pool.submit(lambda: None).result(timeout=10)
    assert actor.request('GET', f'{VOICE}/sega/sessions/{sid}').json()['progress_pct'] == 100


def test_gate_due_immediately_if_background_submission_fails(actors, monkeypatch):
    actor, _ = actors
    sid = create(actor, 'missed_dispatch', ['我今天很难过。'])
    def unavailable(*args):
        raise RuntimeError('executor unavailable')
    monkeypatch.setattr(gate, 'schedule_closed', unavailable)
    receipt = finalize(actor)
    assert receipt['sega_status'] == 'awaiting_sentiment'
    with transaction() as db:
        stage = db.get(sega_live.SegaStaging, sid)
        assert stage.gate_after <= time.time() and stage.audio
    gate.recover_staged()
    assert sega.session_status(actor.uid, sid)['phase'] == 'skipped_below_threshold'


def enable_open_gate(monkeypatch, predict):
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','open-gate-test')
    monkeypatch.setenv('ROBOT_CARE_CONCERN_REVIEW_MODE','post_session')
    monkeypatch.setattr(sega_live, 'extractor_config', lambda:'fixture')
    monkeypatch.setattr(sega_live, 'infer', predict)


def prediction(inputs, model_class):
    return dict(status='succeeded',model_class=model_class,device='cpu',
                source_kind='automatic_voice_experimental',
                record_ids=[p['answer_id'] for p in inputs['pairs']],
                question_record_ids=[p['question_id'] for p in inputs['pairs']])


def until_event(ws, kind):
    while True:
        event=ws.receive_json()
        assert event['type'] not in ('error','records.error','records.pending'), event
        if event['type']==kind:return event


def send_answer(ws):
    for offset in range(0,len(PCM),640):
        ws.send_bytes(PCM[offset:offset+640])
    until_event(ws,'audio.done')


def manual_bridge(monkeypatch, actor, url):
    enable_open_gate(monkeypatch,lambda *args:pytest.fail('manual collection ran SEGA'))
    monkeypatch.setattr(gate,'evaluate_checkpoint_gate',lambda *args:pytest.fail('manual collection ran the gate'))
    setup_bridge(monkeypatch,url)
    use_database_recorder(monkeypatch,actor)


def manual_checkpoint(ws, *, reconnect=False, stage='collecting'):
    ws.send_json({'type':'trigger_scale'})
    progress=[]
    stages=[]
    while True:
        event=ws.receive_json()
        assert event['type'] not in ('error','records.error','records.pending','audio.delta'),event
        if event['type']=='status' and event.get('in_place'):
            assert event['state']=='manual_scale_trigger'
            progress.append(0)
        if event['type']=='save.progress':progress.append(event['percent'])
        if event['type']=='screening.status':stages.append(event['stage'])
        if event['type']=='records.saved':break
    assert progress==[0,20,65,85,100]
    assert event['in_place'] and event['manual_scale'] and event['reconnect'] is reconnect
    if not reconnect:assert stages[-1]==stage
    return event['recording_session_id']


def manual_spoken(ws, received, expected):
    audio=until_event(ws,'audio.delta')
    line=until_event(ws,'transcript.final')
    assert line['role']=='assistant' and line['text']==expected and not line['interrupted']
    assert until_event(ws,'audio.done')['message_id']==line['message_id']==audio['message_id']
    assert [e['text'] for e in received if e['type']=='speech_text_buffer.commit'][-1]==expected
    return line['message_id']


def test_manual_scale_zero_turn_audio_evidence_and_report(actors,monkeypatch):
    from app.care.worker import Worker
    from app.voice.collection_plan import read_plan
    from app.voice.screening import CORE_OPENERS,CollectionTrace,ScreeningResult
    actor,_=actors
    answers=['有几天。','一半的天数。','没有。','不会。']
    replies=[CORE_OPENERS['PHQ-9',i] for i in (2,3,4)]+['我在听。']
    with cloud(answers,assistant_texts=replies,synthesize_speech=True) as (url,received):
        manual_bridge(monkeypatch,actor,url)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            ws.send_json({'type':'mute'})
            sid=manual_checkpoint(ws)
            assert actor.detail(sid).json()['state']=='open'
            question=manual_spoken(ws,received,CORE_OPENERS['PHQ-9',1])
            controller=api.RUNTIMES[actor.uid]['controller']
            assert controller.triggered and controller.stage=='collecting' and controller.signals==[]
            assert controller.question_key=='PHQ-9:1'
            assert controller.question_context.message_id==controller.window_context.message_id==question
            assert read_plan(actor.uid,True)['trigger_origin']=='manual_button'
            assert any('做事缺少兴趣或乐趣' in json.dumps(e,ensure_ascii=False)
                       for e in received if e['type']=='session.update')
            assert any(e['type']=='input_audio_unmute.commit' for e in received)
            for _ in answers:
                ws.send_bytes(PCM[:640])
                until_event(ws,'audio.done')
            # The provider may start replying before the user's final transcript arrives.
            # Check the last instructions it received before each audio input.
            prompt = ''
            prompts_at_input = []
            for event in received:
                if event['type']=='session.update':
                    prompt = event['session']['instructions']
                elif event['type']=='input_audio_buffer.append':
                    prompts_at_input.append(prompt)
            assert len(prompts_at_input)==len(answers)
            assert '不要重复追问或反问确认“做事缺少兴趣或乐趣”' in prompts_at_input[0]
            for index, prompt in enumerate(prompts_at_input, 1):
                assert '当前任务未答方向是' not in prompt
                assert CORE_OPENERS['PHQ-9',index+1] in prompt
            assert [controller.answers[f'PHQ-9:{i}']['value'] for i in range(1,5)]==[1,2,0,0]
            assert finalize(actor)['recording_session_id']==sid
    with transaction() as db:
        assert db.get(CollectionTrace,sid).payload['trigger_origin']=='manual_button'
        items=db.get(ScreeningResult,sid).payload['scales'][0]['items']
        assert items[0]['question_context_id']==question and len(items[0]['source_refs'])==2
    worker=Worker()
    while worker.step():pass
    report=actor.request('GET',f'/api/robot-insights/reports/template/{sid}?period=session').json()
    score=report['combined_score']
    assert (score['answered'],score['observed_score'],score['confidence'])==(4,3,25)


@pytest.mark.parametrize('new_call',[False,True])
def test_manual_scale_resume_paused_two_answers_and_repeat_question(actors,monkeypatch,new_call):
    from app.voice.screening import CORE_OPENERS
    from app.voice.collection_plan import read_plan
    actor,_=actors
    with cloud(['有几天','没有'],assistant_texts=[CORE_OPENERS['PHQ-9',2],'谢谢你告诉我。'],
               synthesize_speech=True) as (url,received):
        manual_bridge(monkeypatch,actor,url)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            sid=manual_checkpoint(ws)
            manual_spoken(ws,received,CORE_OPENERS['PHQ-9',1])
            for _ in range(2):
                ws.send_bytes(PCM[:640])
                until_event(ws,'audio.done')
            ws.send_json({'type':'screening.action','action':'pause'})
            assert until_event(ws,'screening.status')['stage']=='paused'
            ws.send_json({'type':'finish'})
            until_event(ws,'records.saved')
        prior=read_plan(actor.uid,True)
        assert prior['status']=='paused' and len(prior['answers'])==2
        if new_call:assert finalize(actor)['recording_session_id']==sid
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            if new_call:until_event(ws,'audio.done')
            ids=set()
            resumed_sid=None
            for _ in range(2):
                saved_sid=manual_checkpoint(ws)
                assert (saved_sid!=sid)==new_call
                if resumed_sid is not None:assert saved_sid==resumed_sid
                resumed_sid=saved_sid
                ids.add(manual_spoken(ws,received,CORE_OPENERS['PHQ-9',3]))
            assert len(ids)==2
            plan=read_plan(actor.uid,True)
            assert plan['status']=='collecting'
            for field in ('answers','episode_id','window_end'):assert plan[field]==prior[field]
            ws.send_json({'type':'finish'})
            until_event(ws,'records.saved')


@pytest.mark.parametrize('declined',[False,True])
def test_manual_scale_new_episode_after_completion_or_decline(actors,monkeypatch,declined):
    from app.voice.collection_plan import read_plan
    from app.voice.care_status import recent_completion
    from app.voice.screening import CORE_OPENERS
    from app.care.worker import Worker
    actor,_=actors
    count=1 if declined else 9
    replies=[CORE_OPENERS['PHQ-9',i] for i in range(2,count+1)]+['我在听。']*2
    with cloud(['有几天']*(count-1)+['没有','几乎每天'],assistant_texts=replies,synthesize_speech=True) as (url,received):
        manual_bridge(monkeypatch,actor,url)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            sid=manual_checkpoint(ws)
            manual_spoken(ws,received,CORE_OPENERS['PHQ-9',1])
            for _ in range(count):
                ws.send_bytes(PCM[:640])
                until_event(ws,'audio.done')
            if declined:
                ws.send_json({'type':'screening.action','action':'decline'})
                assert until_event(ws,'screening.status')['stage']=='declined'
            prior=read_plan(actor.uid,True)
            assert len(prior['answers'])==count
            if not declined:assert prior['status']=='complete' and recent_completion(prior)
            assert manual_checkpoint(ws)==sid
            manual_spoken(ws,received,CORE_OPENERS['PHQ-9',1])
            plan=read_plan(actor.uid,True)
            assert plan['episode_id']!=prior['episode_id'] and plan['answers']=={}
            assert plan['signal_evidence'] and plan['stop_reason'] is None
            ws.send_bytes(PCM[:640])
            until_event(ws,'audio.done')
            assert finalize(actor)['recording_session_id']==sid
    worker=Worker()
    worker.scan()
    while worker.step():pass
    report=actor.request('GET',f'/api/robot-insights/reports/template/{sid}?period=session').json()
    score=report['combined_score']
    assert (score['answered'],score['observed_score'],score['confidence'])==(1,3,6.25)
    answers=read_plan(actor.uid,True)['answers']
    assert list(answers)==['PHQ-9:1'] and answers['PHQ-9:1']['value']==3


def test_manual_scale_urgent_prompts_safety_before_first_question(actors,monkeypatch):
    from app.voice.screening import CORE_OPENERS,SAFETY_CHECK_QUESTION
    actor,_=actors
    with cloud(['我想死了','现在没有了。'],synthesize_speech=True) as (url,received):
        manual_bridge(monkeypatch,actor,url)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            ws.send_bytes(PCM[:640])
            until_event(ws,'audio.done')
            controller=api.RUNTIMES[actor.uid]['controller']
            assert controller.stage=='urgent'
            manual_checkpoint(ws,stage='checking_in')
            manual_spoken(ws,received,SAFETY_CHECK_QUESTION)
            assert controller.needs_current_safety_check and controller.safety_check_asked
            assert not any(e.get('text') in CORE_OPENERS.values() for e in received)
            ws.send_bytes(PCM[:640])
            until_event(ws,'audio.done')
            manual_spoken(ws,received,CORE_OPENERS['PHQ-9',1])
            assert controller.stage=='collecting' and controller.question_key=='PHQ-9:1'
            assert not controller.answers and not controller.needs_current_safety_check
            ws.send_json({'type':'finish'})
            until_event(ws,'records.saved')


def test_manual_scale_disconnect_during_save_replays_once_on_ready(actors,monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    from app.voice.screening import CORE_OPENERS
    from app.voice.collection_plan import read_plan
    actor,_=actors
    links=[]
    sync=recording.ServerRecorder.sync_partial
    def disconnect(recorder,seconds=3.5):
        if seconds==3.5 and len(links)==1:links[0].close()
        return sync(recorder,seconds)
    monkeypatch.setattr(recording.ServerRecorder,'sync_partial',disconnect)
    with cloud(synthesize_speech=True,connections=links) as (url,received):
        manual_bridge(monkeypatch,actor,url)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            sid=manual_checkpoint(ws,reconnect=True)
            with pytest.raises(WebSocketDisconnect):
                while True:assert ws.receive_json()['type']!='error'
        plan=read_plan(actor.uid,True)
        assert plan['manual_prompt_sid']==sid and plan['needs_collection']
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            manual_spoken(ws,received,CORE_OPENERS['PHQ-9',1])
            controller=api.RUNTIMES[actor.uid]['controller']
            assert controller.stage=='collecting' and controller.episode_id==plan['episode_id']
            assert controller.question_key=='PHQ-9:1' and controller.manual_prompt_sid is None
            assert sum(e.get('text')==CORE_OPENERS['PHQ-9',1] for e in received)==1
            ws.send_json({'type':'finish'})
            until_event(ws,'records.saved')


@pytest.mark.parametrize('disconnect',[False,True])
def test_in_place_sega_activates_and_stays_in_one_session(actors,monkeypatch,disconnect):
    from app.care.worker import Worker
    from app.voice.collection_plan import read_plan
    from app.voice.screening import CORE_OPENERS
    from app.voice.upstream import GREETING
    actor,_=actors
    links, calls=[],[]
    def infer(config, inputs, audio, on_inference):
        calls.append(inputs)
        time.sleep(.55)
        on_inference()
        if disconnect:
            links[0].close()
        time.sleep(.55)
        return prediction(inputs,1)
    enable_open_gate(monkeypatch,infer)
    monkeypatch.setattr(sega_live,'silence_seconds',lambda: .8)
    users=['我今天很难过。']*9+['我现在愿意接着聊。','最近两周有三天。']
    responses=['我在认真听。']*9+[CORE_OPENERS['PHQ-9',2],'谢谢你愿意说。']
    with cloud(users,assistant_texts=responses,ignore_silence=True,frames_per_turn=15,connections=links) as (url,received):
        setup_bridge(monkeypatch,url)
        use_database_recorder(monkeypatch,actor)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            for _ in range(9):send_answer(ws)
            progress=[]
            while True:
                event=ws.receive_json()
                assert event['type'] not in ('error','records.pending','records.error'), event
                if event['type']=='save.progress':progress.append(event['percent'])
                if event['type']=='records.saved':break
            assert event.get('in_place') and event.get('reconnect') is disconnect
            assert all(n in progress for n in (20,65,15,45,80,100)),progress
            sid=event['recording_session_id']
            assert actor.detail(sid).json()['state']=='open'
            plan=read_plan(actor.uid,True)
            assert plan['needs_collection'] and plan['target_scales']==['PHQ-9']
            if disconnect:
                from starlette.websockets import WebSocketDisconnect
                with pytest.raises(WebSocketDisconnect):
                    while True:assert ws.receive_json()['type']!='error'
            else:
                controller=api.RUNTIMES[actor.uid]['controller']
                assert controller.triggered and controller.stage=='collecting'
                assert any('当前任务未答方向是“'+controller.current()[2]+'”' in json.dumps(e,ensure_ascii=False)
                           for e in received if e['type']=='session.update')
                send_answer(ws)
                assert controller.question_key=='PHQ-9:2'
                send_answer(ws)
                assert controller.answers['PHQ-9:2']['value']==1
                assert finalize(actor)['recording_session_id']==sid
        if disconnect:
            with actor.client.websocket_connect(VOICE+'/live') as ws:
                ws.send_json(dict(type='authenticate',token=actor.token))
                ready=until_event(ws,'session.ready')
                assert ready['resumed'] and ready['recording_session_id']==sid
                controller=api.RUNTIMES[actor.uid]['controller']
                assert controller.triggered and controller.stage=='collecting'
                assert finalize(actor)['recording_session_id']==sid
        assert sum(e.get('text')==GREETING for e in received)==1
    assert len(calls)==1
    with transaction() as db:
        assert db.query(RecordSession).count()==1
        assert db.get(RecordSession,sid).state=='closed'
        assert db.get(sega_live.SegaStaging,sid) is None
        assert db.get(sega_live.SegaVoiceJob,sid).state=='succeeded'
    if not disconnect:
        worker=Worker()
        while worker.step():pass
        report=actor.request('GET',f'/api/robot-insights/reports/template/{sid}?period=session').json()
        assert report['combined_score']['answered']==1 and report['combined_score']['observed_score']==1
        assert report['conversation_count']==1 and len(report['emotion_trend']['points'])==11


def test_open_gate_keeps_early_clips_and_reuses_terminal_job_for_next_nine(actors,monkeypatch):
    actor,_=actors
    calls=[]
    def infer(config,inputs,audio,on_inference):
        calls.append(inputs)
        return prediction(inputs,0)
    enable_open_gate(monkeypatch,infer)
    sid=create(actor,'open_cycles',['我今天很难过。']*4)
    def check():return gate.evaluate_checkpoint_gate(actor.uid,sid)
    assert check()=='skipped_below_threshold'
    with transaction() as db:
        stage=db.get(sega_live.SegaStaging,sid)
        assert stage.gate_after is None and len(stage.inputs['pairs'])==3 and stage.audio
        assert db.get(gate.NegativeEmotionState,gate.key(actor.uid,True)).negative_count==4
    def add(start, count, clips):
        capture=sega_live.CallAudio('female')
        for turn in range(start,start+count):
            q,a=f'q{turn}',f'a{turn}'
            actor.send(sid,2*turn+1,role='assistant',content='今天过得怎么样？',
                       playback_status='completed',external_message_id=q,occurred_at=now())
            actor.send(sid,2*turn+2,content='我今天很难过。',external_message_id=a,occurred_at=now())
            if turn>=start+count-clips:capture.pairs.append((q,a,PCM))
        sega_live.stage_audio(actor.uid,sid,capture)
    add(4,5,1)
    assert check()=='pending'
    assert sega_live.step()
    assert len(calls)==1 and len(calls[0]['pairs'])==3
    assert check()=='skipped_below_threshold'
    add(9,9,3)
    assert check()=='pending'
    assert sega_live.step()
    assert len(calls)==2
    assert not set(p['answer_id'] for p in calls[0]['pairs']) & set(p['answer_id'] for p in calls[1]['pairs'])
    assert finalize(actor)['recording_session_id']==sid
    assert not sega_live.step()
    with transaction() as db:
        assert db.query(sega_live.SegaVoiceJob).count()==1
        assert db.get(gate.NegativeEmotionState,gate.key(actor.uid,True)).negative_count==0


def test_navigation_gate_waits_for_worker_without_closing_session(actors,monkeypatch):
    actor,_=actors
    enable_open_gate(monkeypatch,lambda cfg,inputs,audio,cb:prediction(inputs,1))
    with cloud(['我今天很难过。'],frames_per_turn=15) as (url,_):
        setup_bridge(monkeypatch,url)
        use_database_recorder(monkeypatch,actor)
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            authenticate(ws,actor)
            until_event(ws,'audio.done')
            for _ in range(9):send_answer(ws)
            ws.send_json({'type':'finish'})
            sid=until_event(ws,'records.saved')['recording_session_id']
        gate._close_pool.submit(lambda:None).result(timeout=15)
        assert sega.session_status(actor.uid,sid)['automatic_status']=='pending'
        assert sega_live.step()
        assert actor.detail(sid).json()['state']=='open'
        with actor.client.websocket_connect(VOICE+'/live') as ws:
            ws.send_json(dict(type='authenticate',token=actor.token))
            assert until_event(ws,'session.ready')['resumed']
            assert api.RUNTIMES[actor.uid]['controller'].stage=='collecting'
            assert finalize(actor)['recording_session_id']==sid


@pytest.mark.parametrize('complete',[False,True])
def test_open_gate_respects_existing_task_or_cooldown_and_keeps_audio(actors,monkeypatch,complete):
    from app.voice.collection_plan import CollectionPlan
    actor,_=actors
    sid=create(actor,'protected',['我很难过。']*9)
    with transaction(True) as db:
        state=gate.NegativeEmotionState(key=gate.key(actor.uid,True),owner=actor.uid,is_test=True,
                negative_count=4,last_counted_record_id=0,counted_record_ids={},updated_at=now())
        db.add(state)
        db.add(CollectionPlan(key=gate.key(actor.uid,True),owner=actor.uid,updated_at=now(),
               payload=dict(target_scales=['PHQ-9'],needs_collection=not complete,
                            completed_at=now() if complete else None)))
    monkeypatch.setattr(gate,'_classify',lambda *_:pytest.fail('must not reclassify'))
    assert gate.evaluate_checkpoint_gate(actor.uid,sid) is None
    with transaction() as db:
        stage=db.get(sega_live.SegaStaging,sid)
        assert stage.gate_after is None and stage.audio
        assert db.get(gate.NegativeEmotionState,gate.key(actor.uid,True)).negative_count==4
        assert not db.get(sega_live.SegaVoiceJob,sid)
    finalize(actor)
    with transaction() as db:
        assert not db.get(sega_live.SegaStaging,sid)
        assert not db.get(sega_live.SegaVoiceJob,sid)


def test_open_gate_incomplete_audio_and_sequence_gap_preserve_credit(actors):
    actor,_=actors
    sid=create(actor,'short_audio',['我很难过。']*2)
    for seq in range(5,12):
        actor.send(sid,seq,content='我很难过。',occurred_at=now())
    assert gate.evaluate_checkpoint_gate(actor.uid,sid)=='insufficient_data'
    with transaction() as db:
        stage=db.get(sega_live.SegaStaging,sid)
        assert stage.audio and len(stage.inputs['pairs'])==2 and stage.gate_after is None
        assert db.get(gate.NegativeEmotionState,gate.key(actor.uid,True)).negative_count==9
    actor.send(sid,13,role='assistant',playback_status='completed',content='愿意继续说吗？',
               external_message_id='lastq',occurred_at=now())
    actor.send(sid,14,content='我愿意。',external_message_id='lasta',occurred_at=now())
    clip=sega_live.CallAudio('male')
    clip.pairs=[('lastq','lasta',PCM)]
    sega_live.stage_audio(actor.uid,sid,clip)
    gate.evaluate_checkpoint_gate(actor.uid,sid)
    with transaction() as db:
        assert db.get(sega_live.SegaVoiceJob,sid) is None
        assert db.get(sega_live.SegaStaging,sid).audio
    actor.send(sid,12,content='我想接着说。',occurred_at=now())
    assert gate.evaluate_checkpoint_gate(actor.uid,sid)=='pending'
