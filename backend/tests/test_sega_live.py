from base64 import b64encode

import pytest

from app.robot_records import transaction
from app.voice import sega_live
from app.voice.collection_plan import public_plan
from app.voice.transcripts import Utterance


def test_capture_pairs_use_completed_reply_even_if_playback_receipt_is_late():
    capture = sega_live.CallAudio('female')
    answer = Utterance('answer', 'user', 'turn_1', text='虚构回答')
    question = Utterance('question', 'assistant', 'turn_0', text='虚构问题', final=True)
    voiced = (b'\x00\x08'*40+b'\x00\xf8'*40)*4
    quiet = bytes(640)
    assert sega_live.speech_frame(voiced) and not sega_live.speech_frame(quiet)
    for require_playback in (False, True):
        capture.append(voiced, True)
        capture.start(answer)
        for _ in range(14):
            capture.append(voiced, True)
        capture.append(quiet, False)
        capture.finish_turn(answer, {'question': question})
        assert len(capture.pairs) == 1
        if require_playback:
            capture.played.add(question.message_id)
    assert capture.pairs[0] == (question.message_id, answer.message_id, voiced * 15)


def test_capture_keeps_the_latest_three_distinct_answer_turns():
    capture=sega_live.CallAudio('male')
    frames=b'\x00\x08'*320
    responses={}
    questions=[]
    for turn in range(1,5):
        question=Utterance(f'question_{turn}','assistant',f'turn_{turn-1}',text='愿意聊聊今天吗？',final=True)
        responses[question.key]=question
        questions.append(question.message_id)
        answer=Utterance(f'answer_{turn}','user',f'turn_{turn}',text='我愿意说说。',final=True)
        capture.start(answer)
        for _ in range(15):capture.append(frames,True)
        capture.finish_turn(answer,responses)
    assert [question for question,_,_ in capture.pairs]==questions[1:]
    assert len(capture.used_questions)==4


@pytest.mark.parametrize('model_class', [0, 1, None])
def test_saved_voice_does_not_start_collection_when_collection_is_disabled(actors, monkeypatch, model_class):
    owner, other = actors
    sid = owner.create('automatic-sega').json()['recording_session_id']
    capture = sega_live.CallAudio('female')
    for i in range(3):
        question, answer = f'question_{i}', f'answer_{i}'
        assert owner.send(sid, 2*i+1, role='assistant', playback_status='unknown', external_message_id=question).status_code == 201
        assert owner.send(sid, 2*i+2, external_message_id=answer).status_code == 201
        capture.pairs.append((question, answer, bytes(9600)))
    result = owner.request('POST', f'/api/robot-records/sessions/{sid}/close',
                           json={'ended_at': '2026-10-28T01:00:00+08:00', 'last_sequence_no': 6})
    assert result.status_code == 200
    monkeypatch.setattr(sega_live, 'extractor_config', lambda: 'test')

    def inference(config, inputs, audio, on_inference):
        assert len(audio) == 28800 and len(inputs['pairs']) == 3
        if model_class is None:
            return {'status': 'failed'}
        return dict(status='succeeded', model_class=model_class,
                    record_ids=[pair['answer_id'] for pair in inputs['pairs']],
                    question_record_ids=[pair['question_id'] for pair in inputs['pairs']])

    monkeypatch.setattr(sega_live, 'infer', inference)
    sega_live.enqueue(other.uid, sid, capture)
    assert not sega_live.step()
    sega_live.enqueue(owner.uid, sid, capture)
    sega_live.enqueue(owner.uid, sid, capture)
    assert sega_live.step() and not sega_live.step()
    path = '/api/robot-voice/sega/followup'
    monkeypatch.setenv('APP_ENV', 'test')
    assert owner.request('GET', path).json()['marked'] == (model_class == 1)
    assert not other.request('GET', path).json()['marked']
    assert not sega_live.followup(owner.uid, False)['marked']
    assert not public_plan(owner.uid, True)['needs_collection']
    with transaction() as db:
        job = db.get(sega_live.SegaVoiceJob, sid)
        assert job.audio is None and job.inputs == {}
        assert job.state == ('failed' if model_class is None else 'succeeded')
    assert owner.request('DELETE', f'/api/robot-records/sessions/{sid}').status_code == 204
    assert not owner.request('GET', path).json()['marked']


def test_latest_normal_sega_result_does_not_reopen_an_older_positive_task(actors,monkeypatch):
    from app.voice.care_status import positive_source
    from app.voice.collection_plan import CollectionPlan,prepare_sega_plan,read_plan
    from test_care_lifecycle import prediction
    owner,_=actors
    monkeypatch.setenv('APP_ENV','test')
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','sega-latest-result-test')
    monkeypatch.setenv('ROBOT_CARE_COLLECTION_DEMO','false')
    prediction(owner,1)
    assert read_plan(owner.uid,True)['needs_collection']
    prediction(owner,0)
    with transaction(True) as db:
        assert positive_source(db,owner.uid,True) is None
        db.query(CollectionPlan).filter_by(owner=owner.uid).delete()
    prepare_sega_plan(owner.uid,True)
    assert read_plan(owner.uid,True) is None


def test_service_endpoints_scope_and_deduplicate(actors, monkeypatch):
    owner, other = actors
    root = '/api/robot-voice/sega/integration'
    input_token, followup_token = 'test-input-token'*3, 'test-followup-token'*3
    monkeypatch.setenv('ROBOT_CARE_SEGA_INPUT_TOKEN', input_token)
    monkeypatch.setenv('ROBOT_CARE_SEGA_FOLLOWUP_TOKEN', followup_token)
    monkeypatch.setattr(sega_live, 'available', lambda: True)
    sid = owner.create('integration').json()['recording_session_id']
    end = f'{root}/sessions/{sid}'
    input_headers = {'Authorization': 'Bearer '+input_token}
    followup_headers = {'Authorization': 'Bearer '+followup_token}
    pcm = b64encode((b'\x00\x08'*40+b'\x00\xf8'*40)*60).decode()
    body = dict(user_id=owner.uid, consent=True, gender='female', sample_rate=16000, pairs=[
        dict(question_message_id=f'q{i}', answer_message_id=f'a{i}', pcm_base64=pcm) for i in range(3)])
    assert owner.client.post(end, headers=followup_headers, json=body).status_code == 401
    assert owner.client.post(end, headers=input_headers, json={**body,'user_id':other.uid}).status_code == 404
    assert owner.client.post(end, headers=input_headers, json=body).status_code == 409
    for i in range(3):
        owner.send(sid, 2*i+1, role='assistant', playback_status='completed', external_message_id=f'q{i}')
        owner.send(sid, 2*i+2, external_message_id=f'a{i}')
    owner.request('POST', f'/api/robot-records/sessions/{sid}/close',
                  json={'ended_at':'2026-10-28T01:00:00+08:00','last_sequence_no':6})
    assert owner.client.post(end, headers=input_headers, json={**body,'consent':False}).status_code == 422
    first = owner.client.post(end, headers=input_headers, json=body)
    assert first.status_code == 202 and first.json()['status'] == 'pending' and not first.json()['duplicate']
    assert owner.client.post(end, headers=input_headers, json=body).json()['duplicate']
    followup = f'{root}/followups/{owner.uid}?is_test=true'
    assert owner.client.get(followup, headers=input_headers).status_code == 401
    result = owner.client.get(followup, headers=followup_headers)
    assert result.status_code == 200 and result.json()['marked'] is False
    assert result.headers['cache-control'] == 'no-store'



def test_short_voice_session_stays_insufficient_and_never_creates_plan(actors,monkeypatch):
    from app.voice.collection_plan import read_plan
    owner,_=actors
    sid=owner.create('short-sega').json()['recording_session_id']
    capture=sega_live.CallAudio('male')
    for i in range(2):
        q,a=f'short-question-{i}',f'short-answer-{i}'
        assert owner.send(sid,2*i+1,role='assistant',content='今天想聊聊近况吗？',external_message_id=q,playback_status='unknown').status_code==201
        assert owner.send(sid,2*i+2,content='我想慢慢聊。',external_message_id=a).status_code==201
        capture.pairs.append((q,a,b'\x00\x08'*4800))
    assert owner.request('POST',f'/api/robot-records/sessions/{sid}/close',json={
        'ended_at':'2026-10-28T01:00:00+08:00','last_sequence_no':4}).status_code==200
    monkeypatch.setattr(sega_live,'allowed_for',lambda is_test:True)
    monkeypatch.setattr(sega_live,'infer',lambda *args: (_ for _ in ()).throw(AssertionError('No model inference for two pairs')))
    receipt=sega_live.enqueue(owner.uid,sid,capture)
    assert receipt['status']=='insufficient_data' and not sega_live.step()
    assert read_plan(owner.uid,True) is None


@pytest.mark.parametrize('model_class',[0,1])
def test_three_pairs_classification_creates_only_next_call_pending_task(actors,monkeypatch,model_class):
    from app.voice.collection_plan import read_plan,restore
    from app.voice.screening import Screening
    owner,_=actors
    monkeypatch.setenv('APP_ENV','test')
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','sega-next-call-test')
    monkeypatch.setenv('ROBOT_CARE_COLLECTION_DEMO','false')
    sid=owner.create(f'three-pairs-{model_class}',is_test=False).json()['recording_session_id']
    capture=sega_live.CallAudio('male')
    for i in range(3):
        q,a=f'q-{i}',f'a-{i}'
        assert owner.send(sid,2*i+1,role='assistant',content='想聊聊今天过得怎么样吗？',external_message_id=q,playback_status='interrupted').status_code==201
        assert owner.send(sid,2*i+2,content='谢谢你愿意听我说。',external_message_id=a).status_code==201
        capture.pairs.append((q,a,b'\x00\x08'*4800))
    assert owner.request('POST',f'/api/robot-records/sessions/{sid}/close',json={
        'ended_at':'2026-10-28T01:00:00+08:00','last_sequence_no':6}).status_code==200
    monkeypatch.setattr(sega_live,'extractor_config',lambda:'fictional-config')
    monkeypatch.setattr(sega_live,'allowed_for',lambda is_test:True)
    monkeypatch.setattr(sega_live,'infer',lambda config,inputs,audio,on_inference:dict(status='succeeded',model_class=model_class,
        source_kind='automatic_voice_experimental',record_ids=[p['answer_id'] for p in inputs['pairs']],
        question_record_ids=[p['question_id'] for p in inputs['pairs']]))
    assert read_plan(owner.uid,False) is None
    receipt=sega_live.enqueue(owner.uid,sid,capture)
    assert receipt['status']=='pending' and sega_live.step()
    plan=read_plan(owner.uid,False)
    if model_class:
        assert plan['needs_collection'] and plan['target_scales']==['PHQ-9']
        assert plan['trigger_origin']=='sega_model' and plan['status']=='waiting_context'
        resumed=Screening(True);resumed.core_only=True;restore(resumed,plan)
        assert resumed.stage=='waiting_context' and resumed.triggered
    else:
        assert plan is None


def test_sega_logit_margin_gates_weak_positive_and_preserves_trigger_origin(actors,monkeypatch):
    from app.voice.collection_plan import read_plan,store_plan
    from app.voice.screening import Screening
    owner,_=actors
    monkeypatch.setenv('APP_ENV','test')
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','sega-margin-test')
    monkeypatch.setenv('ROBOT_CARE_COLLECTION_DEMO','false')
    monkeypatch.setattr(sega_live,'extractor_config',lambda:'fictional-config')
    monkeypatch.setattr(sega_live,'allowed_for',lambda is_test:True)

    def run_session(tag,logits):
        sid=owner.create(tag,is_test=False).json()['recording_session_id']
        capture=sega_live.CallAudio('male')
        for i in range(3):
            q,a=f'{tag}-q-{i}',f'{tag}-a-{i}'
            assert owner.send(sid,2*i+1,role='assistant',content='今天过得怎么样？',external_message_id=q,playback_status='unknown').status_code==201
            assert owner.send(sid,2*i+2,content='聊聊天。',external_message_id=a).status_code==201
            capture.pairs.append((q,a,b'\x00\x08'*4800))
        assert owner.request('POST',f'/api/robot-records/sessions/{sid}/close',json={
            'ended_at':'2026-10-28T01:00:00+08:00','last_sequence_no':6}).status_code==200
        monkeypatch.setattr(sega_live,'infer',lambda config,inputs,audio,on_inference:dict(status='succeeded',model_class=1,
            logits=logits,source_kind='automatic_voice_experimental',
            record_ids=[p['answer_id'] for p in inputs['pairs']],
            question_record_ids=[p['question_id'] for p in inputs['pairs']]))
        assert sega_live.enqueue(owner.uid,sid,capture)['status']=='pending'
        assert sega_live.step()

    # Happy/borderline margin (+1.21 < 1.8) does not create a PHQ-9 task.
    run_session('weak-happy',[-0.65,0.56])
    assert read_plan(owner.uid,False) is None

    # Strong distress margin (+2.19 >= 1.8) creates a SEGA-triggered PHQ-9 task.
    run_session('strong-distress',[-1.17,1.02])
    plan=read_plan(owner.uid,False)
    assert plan and plan['needs_collection'] and plan['trigger_origin']=='sega_model'

    # Closing an in-flight companionship call that started before SEGA finished preserves trigger_origin.
    in_flight=Screening(True,'sega-margin-test')
    in_flight.core_only=in_flight.direct_collection=True
    store_plan(owner.uid,False,in_flight)
    merged=read_plan(owner.uid,False)
    assert merged['trigger_origin']=='sega_model' and merged['detector_version']=='sega-followup-v1'
