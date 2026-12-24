"""Local-only protocol, interruption and ownership regressions; no cloud/audio devices."""
import asyncio
import base64
from contextlib import contextmanager
import json
import threading
from types import SimpleNamespace
from conftest import RUN_ROOT
from test_care_management import manager  # noqa: F401

import pytest
from websockets.sync.server import serve
from starlette.websockets import WebSocketDisconnect
from app.voice import api, upstream, sega_live
from app.voice.settings import settings
from app.voice.transcripts import Transcripts, Utterance, explicit_end_request
from app.care import report_narrative
from app.voice.crisis_comfort import is_provider_refusal


def test_interrupt_old_ack_and_late_audio_never_discard_new_turn():
    state=Transcripts()
    state.apply(dict(type='conversation.item.input_audio_transcription.completed',item_id='q1',text='虚构旧问题'))
    old,_=state.apply(dict(type='response.output_text.delta',question_id='q1',response_id='r1',delta='旧回复'))
    assert state.interrupt()==[old]
    state.apply(dict(type='conversation.item.input_audio_transcription.completed',item_id='q2',text='虚构新问题'))
    new,public=state.apply(dict(type='response.output_text.delta',question_id='q2',response_id='r2',delta='新回复'))
    assert public['text']=='新回复' and new.turn_id=='turn_2'
    state.apply(dict(type='response.canceled'))
    late,public=state.apply(dict(type='response.output_audio.delta',response_id='r1',delta=''))
    assert late is old and public is None and old.interrupted
    entry,public=state.apply(dict(type='response.output_text.done',response_id='r2',text='新回复完成'))
    assert entry is new and public['type']=='transcript.final' and not new.interrupted
    assert new.wire()['playback_status']=='unknown'
    assert state.apply(dict(type='response.output_text.done',response_id='r2',text='重复完成'))[1] is None


def test_greeting_aliases_and_transcription_final_dedup():
    state=Transcripts()
    state.responses['greeting']=Utterance('greeting','assistant','turn_0',text='你好',final=True)
    state.active_response='greeting'
    entry,_=state.apply(dict(type='response.output_audio.done',question_id='hello',response_id='r0'))
    assert entry.key=='greeting' and entry.done and not state.interrupt()
    one,public=state.apply(dict(type='conversation.item.input_audio_transcription.completed',item_id='q',text='今天很开心'))
    assert public['text']=='今天很开心' and one.wire()['text_status']=='completed'
    assert state.apply(dict(type='conversation.item.input_audio_transcription.completed',item_id='q',text='今天很开心'))[1] is None
    assert len(state.users)==1


def test_empty_provider_started_id_adopts_real_asr_id_without_extra_turn():
    state=Transcripts()
    pending,_=state.apply(dict(type='conversation.item.input_audio_transcription.started',item_id=''))
    named,_=state.apply(dict(type='conversation.item.input_audio_transcription.delta',item_id='actual_id',delta='虚构'))
    assert named is pending and state.turn==1 and len(state.users)==1
    state.apply(dict(type='conversation.item.input_audio_transcription.completed',item_id='actual_id',text='虚构'))
    next_entry,_=state.apply(dict(type='conversation.item.input_audio_transcription.started',item_id=''))
    assert next_entry is not named and next_entry.turn_id=='turn_2'


@pytest.mark.parametrize('text,should_end',[
    ('好的，结束吧！',True),
    ('那我们结束这次通话吧。',True),
    ('我不想跟你讲话了。',True),
    ('我现在不想和你说话。',True),
    ('结束了。',False),
    ('我朋友说结束吧。',False),
    ('你刚才说“结束吧”是什么意思？',False),
    ('先别结束吧，我还想聊。',False),
    ('我不想和你聊这个话题了。',False),
    ('我不想继续回答量表问题。',False),
    ('结束吧，我有点不想活了。',False),
])
def test_end_request_requires_a_standalone_intent(text,should_end):
    assert explicit_end_request(text) is should_end


@contextmanager
def cloud(user_texts=None, *, assistant_texts=None, audio_only=False, ignore_silence=False, frames_per_turn=1, synthesize_speech=False, connections=None):
    received=[]
    def handler(ws):
        if connections is not None:connections.append(ws)
        input_count=0
        try:
            for raw in ws:
                event=json.loads(raw);received.append(event);kind=event['type']
                if kind=='session.create':ws.send(json.dumps(dict(type='session.created')))
                elif kind=='session.update':ws.send(json.dumps(dict(type='session.updated')))
                elif kind=='speech_text_buffer.commit':
                    if synthesize_speech and event['text']!=upstream.GREETING:
                        reply=f'spoken-{input_count}'
                        ws.send(json.dumps(dict(type='response.output_audio.started',response_id=reply,tts_type='chat_tts_text')))
                        ws.send(json.dumps(dict(type='response.output_audio.delta',delta=base64.b64encode(bytes(640)).decode())))
                        ws.send(json.dumps(dict(type='response.output_audio.done',response_id=reply)))
                    else:
                        ws.send(json.dumps(dict(type='response.output_audio.done',response_id='hello')))
                elif kind=='input_audio_buffer.append':
                    if ignore_silence and base64.b64decode(event['audio']) == bytes(640):
                        continue
                    input_count+=1
                    assert len(base64.b64decode(event['audio']))==640
                    if input_count % frames_per_turn:
                        continue
                    turn = input_count // frames_per_turn
                    q=f'u{turn}';r=f'r{turn}'
                    spoken=user_texts[min(turn-1,len(user_texts)-1)] if user_texts else '虚构：今天开心'
                    reply_text = assistant_texts[turn-1] if assistant_texts else '我在听，可以慢慢说。'
                    events=[dict(type='conversation.item.input_audio_transcription.started',item_id=q),
                            dict(type='conversation.item.input_audio_transcription.completed',item_id=q,text=spoken),
                            dict(type='response.output_text.done',question_id=q,response_id=r,text=reply_text),
                            dict(type='response.output_audio.delta',question_id=q,response_id=r,delta=base64.b64encode(b'\0'*640).decode()),
                            dict(type='response.output_audio.done',question_id=q,response_id=r)]
                    if audio_only:
                        events=[item for item in events if item['type']!='response.output_text.done']
                    for event in events:ws.send(json.dumps(event))
                elif kind=='session.close':ws.send(json.dumps(dict(type='session.closed')));break
        except Exception:
            # Deliberately malformed client tests may close before the mock does.
            pass
    local=serve(handler,'127.0.0.1',0)
    thread=threading.Thread(target=local.serve_forever,daemon=True);thread.start()
    try:yield f'ws://127.0.0.1:{local.socket.getsockname()[1]}',received
    finally:local.shutdown();thread.join(timeout=3)


class FakeRecorder:
    instances=[]
    def __init__(self,uid,token,base,*,is_test,device_id):
        self.uid,self.is_test,self.device_id=uid,is_test,device_id
        self.external='virtual_voice';self.entries=[];self.instances.append(self)
        self.box=SimpleNamespace(path=RUN_ROOT/f'fictional_voice_{uid}.sqlite')
    def enqueue(self,entry):
        self.entries.append(entry.wire());entry.recorded=True
    def finish(self):return dict(type='records.saved',recording_session_id=123,pending=0)
    def pause(self):return self.sync_partial()
    def sync_partial(self,seconds=3.5):return dict(type='records.saved',recording_session_id=123,pending=0)


def setup_bridge(monkeypatch,url):
    monkeypatch.setenv('APP_ENV','test')
    monkeypatch.setenv('DOUBAO_VOICE_API_KEY','fictional-key-for-local-mock')
    monkeypatch.setenv('ROBOT_CARE_VOICE_ENABLED','true')
    monkeypatch.setenv('DOUBAO_VOICE_WS_URL',url)
    monkeypatch.setattr(api,'Recorder',FakeRecorder)
    monkeypatch.setattr(api,'internal_base',lambda scope:'http://127.0.0.1:1234')
    monkeypatch.setattr(api,'retry',lambda *args:dict(items=[],pending=0))
    FakeRecorder.instances.clear();api.ACTIVE.clear()


def authenticate(ws,actor):
    ws.send_json(dict(type='authenticate',token=actor.token,device_id='pi_adapter_test'))
    while ws.receive_json()['type']!='session.ready':pass


@pytest.mark.parametrize('prior_task,history_response,expected', [
    (True, None, 'waiting_context'), (True, '没有呀。', 'waiting_context'), (True, '有。','urgent'),
    (True, '我不确定。', 'checking_in'), (True, '我不想回答量表。', 'declined'),
    (False, None, 'companionship'),
])
def test_normal_voice_keeps_companionship_without_forced_scale_question(actors,monkeypatch,prior_task,history_response,expected):
    from app.voice import concern_detector
    from app.voice.collection_plan import store_plan
    from app.voice.screening import CORE_OPENERS, SAFETY_CHECK_QUESTION, Screening, question_item

    for (scale,index), text in CORE_OPENERS.items():
        assert question_item(text,scale)==index
        other='PHQ-9' if scale=='GAD-7' else 'GAD-7'
        assert question_item(text,other) is None

    async def later(data):
        return dict(decision='no_signal', target_scales=[], evidence=[], transition_ready=False)

    monkeypatch.setattr(concern_detector,'assess',later)
    actor,_=actors
    opening='项目上有些事情不顺利。' if prior_task else '我最近觉得心情很低落。'
    texts=[opening,history_response or '这个问题持续了一周。',
           '这周还有一些事情要处理。','我可以慢慢梳理一下。','有五天左右。']
    with cloud(texts,synthesize_speech=True) as (url,events):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
        monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','five-round-test')
        monkeypatch.setenv('ROBOT_CARE_CONCERN_REVIEW_MODE','post_session')
        if prior_task:
            prior=Screening(True,'five-round-test')
            prior.concern(['existing-task'],'test',['PHQ-9'])
            prior.history_danger_unresolved=history_response is not None
            store_plan(actor.uid,api.test_data(),prior)
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor)
            while ws.receive_json()['type']!='audio.done':pass
            for turn in range(1,6):
                ws.send_bytes(bytes(640))
                extra=turn==1 and history_response is not None
                for _ in range(1+extra):
                    while ws.receive_json()['type']!='audio.done':pass
                controller=api.RUNTIMES[actor.uid]['controller']
                if turn==1 and history_response is not None:
                    assert controller.safety_check_asked
            assert controller.stage==expected
            assert controller.answers=={}
            prompts=[e['text'] for e in events if e['type']=='speech_text_buffer.commit']
            assert (SAFETY_CHECK_QUESTION in prompts)==(history_response is not None)
            assert not any(text in CORE_OPENERS.values() for text in prompts)
            ws.send_json(dict(type='finish'))
            while ws.receive_json()['type']!='records.saved':pass


def test_diagnostics_identifies_inherited_collection_stop_before_first_user_turn(actors,monkeypatch):
    from app.voice.collection_plan import store_plan
    from app.voice.screening import Screening

    actor,_=actors
    with cloud() as (url,_):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
        monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','fictional-notice')
        controller=Screening(True,'fictional-notice')
        controller.concern(['fictional-source'],'test',['PHQ-9'])
        controller.action('decline')
        store_plan(actor.uid,True,controller)
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor)
            data=actor.request('GET','/api/robot-voice/diagnostics').json()
            assert data['active'] and data['stage']=='declined' and data['user_turns']==0
            assert data['message']=='账号的自动量表采集处于停止状态，当前语音对话可以继续。'
            ws.send_bytes(bytes(640))
            while ws.receive_json()['type']!='audio.delta':pass
            ws.send_json(dict(type='finish'))
            while ws.receive_json()['type']!='records.saved':pass


def test_silence_stages_audio_and_saves_transcript(actors,monkeypatch):
    actor,_=actors
    with cloud(ignore_silence=True,frames_per_turn=15) as (address, _):
        setup_bridge(monkeypatch,address)
        queued=[]
        monkeypatch.setattr(api.sega_live,'silence_seconds',lambda:0.5)
        monkeypatch.setattr(api.sega_live,'available',lambda:True)
        monkeypatch.setattr(api.sega_live,'stage_audio',lambda uid,sid,capture:queued.append((uid,sid,capture)))
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            ws.send_json(dict(type='authenticate',token=actor.token,sega_gender='female'))
            for _ in range(3):
                while True:
                    event=ws.receive_json()
                    if event['type']=='audio.done':break
                ws.send_json(dict(type='playback',state='completed',message_id=event['message_id']))
                for _ in range(15):ws.send_bytes((b'\x00\x08'*40+b'\x00\xf8'*40)*4)
            ws.send_bytes(bytes(640))
            statuses=[]
            while True:
                event=ws.receive_json()
                if event.get('state'):statuses.append(event['state'])
                if event['type']=='records.saved':break
            assert 'silence_timeout' in statuses
        assert any(entry['role']=='user' for entry in FakeRecorder.instances[0].entries)
        assert len(queued)==1 and queued[0][:2]==(actor.uid,123)
        assert len(queued[0][2].pairs)==3


def test_goodbye_waits_for_client_playback_finish_even_without_output_text(actors,monkeypatch):
    from app.voice.screening import Screening
    def completed(*args):
        s=Screening(True,'fictional-notice');s.stage='complete';s.closing_question_asked=True
        return s
    a,_=actors
    with cloud(['没有了。'],audio_only=True) as (url,received):
        setup_bridge(monkeypatch,url)
        monkeypatch.setattr(api,'Screening',completed)
        monkeypatch.setattr(api,'store_plan',lambda *args:None)
        with a.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,a);ws.send_bytes(b'\0'*640)
            while ws.receive_json()['type']!='dialogue.finished':pass
            assert not any(e['type']=='session.close' for e in received)
            assert a.request('GET','/api/robot-voice/diagnostics').json()['active']
            ws.send_json(dict(type='finish'))
            while ws.receive_json()['type']!='records.saved':pass
    assert any(e['type']=='session.close' for e in received)


@pytest.mark.parametrize('text',['结束吧。','我不想和你说话了。','我不想和你聊天了。'])
def test_voice_end_command_saves_and_closes_without_client_ack(actors,monkeypatch,text):
    a,_=actors
    with cloud([text]) as (url,received):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with a.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,a)
            ws.send_bytes(bytes(640))
            events=[]
            while True:
                event=ws.receive_json()
                events.append(event)
                if event['type']=='records.saved':break
                assert event['type']!='error'
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    assert any(e['type']=='session.close' for e in received)
    assert sum(e['type']=='dialogue.finished' for e in events)==1
    assert not any(e['type']=='audio.delta' for e in events)
    assert [e['content'] for e in FakeRecorder.instances[0].entries if e['role']=='user']==[text]
    assert not api.ACTIVE


@pytest.mark.parametrize('pending',[0,1])
def test_saved_answers_recover_before_task_validation_and_survive_retry_failure(actors,monkeypatch,pending):
    a,_=actors;calls=[]
    def recover(*args):
        calls.append('retry');return dict(items=[],pending=pending)
    def load(*args):
        calls.append('read_plan');assert calls[0]=='retry';return None
    with cloud() as (url,_):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
        monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','fictional-notice')
        monkeypatch.setattr(api,'has_saved_answers',lambda *args:True)
        monkeypatch.setattr(api,'retry',recover)
        monkeypatch.setattr(api,'read_plan',load)
        with a.client.websocket_connect('/api/robot-voice/live') as ws:
            ws.send_json(dict(type='authenticate',token=a.token))
            if pending:
                while True:
                    event=ws.receive_json()
                    if event['type']=='error':break
                assert event['code']=='record_recovery_pending'
                assert calls==['retry'] and not FakeRecorder.instances
            else:
                while ws.receive_json()['type']!='session.ready':pass
                assert calls[:2]==['retry','read_plan']
                ws.send_json(dict(type='finish'))
                while ws.receive_json()['type']!='records.saved':pass


def test_local_cloud_round_trip_and_saved_final_texts(actors,monkeypatch):
    a,_=actors
    with cloud() as (url,received):
        setup_bridge(monkeypatch,url)
        assert a.request('GET','/api/robot-voice/config').json()['enabled'] is True
        with a.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,a);ws.send_json(dict(type='unmute'));ws.send_bytes(b'\0'*640)
            events=[]
            while True:
                event=ws.receive_json();events.append(event)
                if event['type']=='audio.done' and any(e['type']=='audio.delta' for e in events):break
            ws.send_json(dict(type='finish'))
            while True:
                event=ws.receive_json()
                if event['type']=='records.saved':break
        assert any(e['type']=='audio.delta' for e in events)
        assert any(e['type']=='transcript.final' and e['role']=='user' for e in events)
    recorder=FakeRecorder.instances[0]
    assert recorder.uid==a.uid and recorder.is_test and recorder.device_id=='pi_adapter_test'
    assert len(recorder.entries)==3 and len({e['external_message_id'] for e in recorder.entries})==3
    assert recorder.entries[-1]['playback_status']=='unknown'
    assert not api.ACTIVE
    assert received[0]['session']['model']=='1.2.6.1'
    assert '量表' in received[0]['session']['instructions']


@pytest.mark.parametrize('bad',[b'\0'*100,dict(type='unknown'),[],dict(type='session.create')],ids=['short-audio','unknown-command','array-command','provider-command'])
def test_invalid_browser_frames_fail_safely(actors,monkeypatch,bad):
    a,_=actors
    with cloud() as (url,_):
        setup_bridge(monkeypatch,url)
        with a.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,a)
            ws.send_bytes(bad) if isinstance(bad,bytes) else ws.send_json(bad)
            while True:
                event=ws.receive_json()
                if event['type']=='error':break
            assert event['code']=='voice_protocol_invalid' and 'fictional-key' not in json.dumps(event)


def test_authentication_origin_and_concurrent_owner_guard(actors,monkeypatch):
    a,_=actors
    with cloud() as (url,_):
        setup_bridge(monkeypatch,url)
        assert a.client.get('/api/robot-voice/config').status_code==401
        with pytest.raises(WebSocketDisconnect):
            with a.client.websocket_connect('/api/robot-voice/live',headers={'origin':'https://untrusted.invalid'}):pass
        with a.client.websocket_connect('/api/robot-voice/live') as ws:
            ws.send_json(dict(type='authenticate',token='invalid-token-long-enough'))
            assert ws.receive_json()['code']=='authentication_required'
        with a.client.websocket_connect('/api/robot-voice/live') as first:
            authenticate(first,a)
            with a.client.websocket_connect('/api/robot-voice/live') as second:
                second.send_json(dict(type='authenticate',token=a.token))
                assert second.receive_json()['code']=='voice_session_active'
            assert a.uid in api.ACTIVE  # Closing rejected duplicate cannot release first.
            assert a.request('POST','/api/robot-voice/retry-records').status_code==409
            first.send_json(dict(type='finish'))
            while first.receive_json()['type']!='records.saved':pass
    assert not api.ACTIVE


def test_disabled_configuration_and_private_key_repr(actors,monkeypatch):
    a,_=actors
    monkeypatch.setenv('DOUBAO_VOICE_API_KEY','fictional-secret')
    assert 'fictional-secret' not in repr(settings())
    response=a.request('GET','/api/robot-voice/config')
    assert not response.json()['enabled'] and 'fictional-secret' not in response.text
    monkeypatch.setenv('DOUBAO_VOICE_WS_URL','wss://untrusted.invalid')
    assert not a.request('GET','/api/robot-voice/config').json()['enabled']


def test_speech_report_provider_validates_real_shape_and_falls_back(actors,monkeypatch):
    from test_report_summary import seed,preview,generate,output
    a,_=actors;seed(a);dto=preview(a)
    monkeypatch.setenv('ROBOT_CARE_REPORT_PROVIDER','doubao_realtime')
    monkeypatch.setenv('DOUBAO_VOICE_API_KEY','fictional-key')
    calls=[]
    async def good(*args):
        calls.append(args[1]);return json.dumps(output()['overview'])
    monkeypatch.setattr(upstream,'structured_report',good)
    result=generate(a,dto).json()['narrative']
    assert result['mode']=='model' and result['provider']=='doubao_realtime'
    assert len(calls)==2 and all(set(schema['properties'])=={'text','evidence_ids'} for schema in calls)
    async def bad(*args):return json.dumps(dict(overview='malformed'))
    monkeypatch.setattr(upstream,'structured_report',bad)
    assert generate(a,dto).json()['narrative']['reason_code']=='model_output_rejected'


def test_report_function_call_uses_inline_schema_and_allowed_evidence(monkeypatch):
    received=[]
    def handler(ws):
        received.append(json.loads(ws.recv()))
        ws.send(json.dumps(dict(type='session.created')))
        ws.send(json.dumps(dict(type='response.function_call_arguments.done',items=[dict(name='write_companionship_report',arguments='{}')])))
        with __import__('contextlib').suppress(Exception):
            for _ in ws:pass
    local=serve(handler,'127.0.0.1',0)
    thread=threading.Thread(target=local.serve_forever,daemon=True);thread.start()
    monkeypatch.setenv('APP_ENV','test')
    monkeypatch.setenv('DOUBAO_VOICE_API_KEY','fictional-key')
    monkeypatch.setenv('DOUBAO_VOICE_WS_URL',f'ws://127.0.0.1:{local.socket.getsockname()[1]}')
    try:
        raw=asyncio.run(upstream.structured_report('虚构测试',report_narrative.Narrative.model_json_schema(),
                                                  dict(facts=[dict(id='coverage:test')],evidence=[dict(id='record:1@0')]),3))
        assert raw=='{}'
        parameters=received[0]['session']['tools'][0]['parameters']
        assert '$ref' not in json.dumps(parameters) and '$defs' not in parameters
        overview=parameters['properties']['overview']
        assert overview['type']=='object'
        assert overview['properties']['evidence_ids']['items']['enum']==['coverage:test','record:1@0']
    finally:local.shutdown();thread.join(timeout=3)


def test_recording_durable_retry_dedup_and_owner_partition(actors,monkeypatch,tmp_path):
    from app.voice import recording
    a,b=actors
    monkeypatch.setenv('ROBOT_CARE_VOICE_OUTBOX_DIR',str(tmp_path))
    class LocalTransport:
        fail=True
        def __init__(self,base,token,timeout=3):self.base_url,self.token=base,token
        def request(self,method,path,**kwargs):
            if self.fail and path!='/api/auth/me':
                import httpx
                return httpx.Response(503,request=httpx.Request(method,self.base_url+path))
            return a.client.request(method,path,headers={'Authorization':'Bearer '+self.token},**kwargs)
        def close(self):pass
    monkeypatch.setattr(recording,'Transport',LocalTransport)
    recorder=recording.Recorder(a.uid,a.token,'http://127.0.0.1:1234',is_test=True,device_id='pi_test')
    from app.voice.transcripts import utc_now
    entry=Utterance('synthetic','user','turn_1',text='虚构：和朋友聊天',final=True,occurred_at=utc_now())
    recorder.enqueue(entry);recorder.enqueue(entry)
    recorder.box.close_session(recorder.external,utc_now());recorder.closed=True
    pending=recording.flush(recorder.box,recorder.transport,seconds=.05)
    assert pending['type']=='records.pending'
    assert recording.retry(b.uid,b.token,'http://127.0.0.1:1234')['items']==[]
    LocalTransport.fail=False
    result=recording.retry(a.uid,a.token,'http://127.0.0.1:1234')
    assert result['pending']==0 and result['items'][0]['type']=='records.saved'
    sid=result['items'][0]['recording_session_id']
    assert len(a.messages(sid).json()['items'])==1
    assert b.messages(sid).status_code==404
    assert recording.retry(a.uid,a.token,'http://127.0.0.1:1234')['pending']==0
    assert len(a.messages(sid).json()['items'])==1


@pytest.mark.parametrize('text,expected',[
    ('我想死了',True),('我不想活了',True),('我想自杀',True),('我想跳楼',True),
    ('想割腕',True),('想轻生',True),('活不下去了',True),('不想在这个世界上了',True),
    ('想了结自己',True),('我想死你了',False),('累死了',False),('笑死了',False),('饿死了',False),
    ('我不想自杀',False),('我没有想死',False),('没有这种念头',False),('有。',False),
    ('我朋友说他想死',False),('家人说想跳楼',False),('新闻里有人想轻生',False),
    ('如果有人想自杀',False),('假如我不想活了呢',False),('测试我想死了',False),
    ('举例：我想自杀',False),('“我想死了”是什么意思',False),('"我想自杀"',False),
    ('朋友说他想死，但是我也想跳楼。',True),
    ('我和家人吵架后，我不想活了。',True),('我朋友都不关心我，我想死了。',True),
    ('我朋友说，我想死了。',False),
    ('我现在没有活不下去的念头，没有。',False),
])
def test_local_crisis_expression_excludes_denial_quotes_and_third_party(text,expected):
    from app.voice.crisis_comfort import is_explicit_crisis_text
    assert is_explicit_crisis_text(text) is expected


@pytest.mark.parametrize('text',[
    '针对这个问题，我无法回答。你可以换个其他话题，我会尽力为你提供帮助。',
    '你可以换个别的话题。','暂时无法回答你的问题。','无法为你提供这方面的帮助。',
    '无法为你提供相关回答。','无法讨论此类内容。','无法回应这个话题。',
])
def test_local_crisis_refusal_patterns(text):
    from app.voice.crisis_comfort import is_provider_refusal
    assert is_provider_refusal(text)
    assert not is_provider_refusal('我听到你的难受了，可以联系信任的人一起寻求专业帮助。')


def test_local_crisis_context_and_rotating_comfort():
    from app.voice.crisis_comfort import (is_crisis_context,next_comfort_message,CRISIS_COMFORT_MESSAGES)
    assert is_crisis_context('我朋友说他不想活了，我很担心。')
    assert is_crisis_context('我不想自杀，只想聊聊这种感受。')
    assert not is_crisis_context('我想死你了')
    assert not is_crisis_context('累死了')
    assert not is_crisis_context('有。')
    assert len(set(CRISIS_COMFORT_MESSAGES))==3
    assert next_comfort_message(3)==next_comfort_message(0)
    assert all('自杀' not in text and not __import__('re').search(r'\d{3,}',text)
               for text in CRISIS_COMFORT_MESSAGES)


def test_safety_tts_same_question_does_not_rebind_late_canceled_response():
    state=Transcripts()
    user,_=state.apply(dict(type='conversation.item.input_audio_transcription.completed',item_id='q',text='我想死了'))
    old,_=state.apply(dict(type='response.output_text.delta',question_id='q',response_id='old',delta='针对这个问题'))
    old.interrupted=True;old.text=''
    care=state.queue_speech('谢谢你告诉我，我在认真听。',user,prefix='safety_')
    entry,public=state.apply(dict(type='response.output_audio.started',question_id='q',response_id='safe',tts_type='chat_tts_text'))
    assert entry is care and public['type']=='transcript.delta'
    late,public=state.apply(dict(type='response.output_text.done',question_id='q',response_id='old',text='我无法回答'))
    assert late is old and public is None and late.text==''
    unknown,_=state.apply(dict(type='response.output_audio.delta',question_id='q',response_id='unknown-old',delta=''))
    assert unknown is not care
    entry,_=state.apply(dict(type='response.output_audio.delta',question_id='q',response_id='safe',delta=''))
    assert entry is care
    entry,public=state.apply(dict(type='response.output_audio.done',question_id='q',response_id='safe'))
    assert entry is care and public['type']=='transcript.final'
    assert all('无法回答' not in u.text for u in state.unfinished())


REFUSAL_TEXT='针对这个问题，我无法回答。你可以换个其他话题，我会尽力为你提供帮助。'
REJECT_AUDIO=base64.b64encode(b'\x01\x00'*320).decode()
COMFORT_AUDIO=base64.b64encode(b'\x02\x00'*320).decode()
NORMAL_AUDIO=base64.b64encode(b'\x03\x00'*320).decode()
NORMAL_REPLY='谢谢分享，我们可以慢慢聊今天的日常。'


@contextmanager
def crisis_cloud(text,*,refusal=True,before_final=False,barrier='ack',tts=True,disconnect=False,retire_held=False,interleave=False,audio_ends_first=False):
    received=[]
    def handler(ws):
        turn=0
        def send(kind,**data):ws.send(json.dumps(dict(type=kind,**data),ensure_ascii=False))
        try:
            for raw in ws:
                event=json.loads(raw);received.append(event);kind=event['type']
                if kind=='session.create':send('session.created')
                elif kind=='session.update':send('session.updated')
                elif kind=='speech_text_buffer.commit':
                    if event['text']==upstream.GREETING:
                        send('response.output_audio.done',response_id='hello')
                    elif tts:
                        # Intentionally reuse the refused question ID, then send
                        # late frames from the canceled response after TTS starts.
                        send('response.output_audio.started',question_id='q1',response_id='safe1',tts_type='chat_tts_text')
                        send('response.output_text.done',question_id='q1',response_id='r1',text=REFUSAL_TEXT)
                        send('response.output_audio.delta',question_id='q1',response_id='r1',delta=REJECT_AUDIO)
                        send('response.output_audio.delta',question_id='q1',response_id='safe1',delta=COMFORT_AUDIO)
                        send('response.output_audio.done',question_id='q1',response_id='safe1')
                        send('response.canceled')
                    else:
                        ws.close();break
                elif kind=='response.cancel':
                    if barrier=='ack':send('response.canceled')
                elif kind=='input_audio_buffer.append':
                    turn+=1;q=f'q{turn}';r=f'r{turn}'
                    spoken=text if turn==1 else '今天想聊聊散步。'
                    answer=REFUSAL_TEXT if turn==1 and refusal else NORMAL_REPLY
                    audio=REJECT_AUDIO if turn==1 and refusal else NORMAL_AUDIO
                    send('conversation.item.input_audio_transcription.started',item_id=q)
                    if retire_held and turn==1:
                        send('conversation.item.input_audio_transcription.completed',item_id=q,text=spoken)
                        send('response.output_audio.delta',question_id=q,response_id=r,delta=REJECT_AUDIO)
                        send('response.output_text.delta',question_id=q,response_id=r,delta='针对这个')
                        send('response.output_audio.done',question_id=q,response_id=r)
                        continue
                    if retire_held and turn>1:
                        send('response.output_text.done',question_id='q1',response_id='r1',text=REFUSAL_TEXT)
                        send('response.output_audio.delta',question_id='q1',response_id='late-old',delta=REJECT_AUDIO)
                    if before_final and turn==1:
                        send('response.output_audio.delta',question_id=q,response_id=r,delta=audio)
                        send('response.output_text.delta',question_id=q,response_id=r,delta=answer[:8])
                    send('conversation.item.input_audio_transcription.completed',item_id=q,text=spoken)
                    if not before_final or turn!=1:
                        send('response.output_audio.delta',question_id=q,response_id=r,delta=audio)
                        send('response.output_text.delta',question_id=q,response_id=r,delta=answer[:8])
                    if turn==1 and interleave:
                        send('response.output_text.done',question_id=q,response_id='peer',text=NORMAL_REPLY)
                    if turn==1 and audio_ends_first:
                        send('response.output_audio.done',question_id=q,response_id=r)
                    send('response.output_text.delta',question_id=q,response_id=r,delta=answer[8:])
                    send('response.output_text.done',question_id=q,response_id=r,text=answer)
                    if turn!=1 or (not audio_ends_first and (barrier in ('ack','done') or not refusal)):
                        send('response.output_audio.done',question_id=q,response_id=r)
                    if turn==1 and barrier=='response_done':send('response.done',response_id=r)
                    if disconnect and turn==1:ws.close();break
                elif kind=='session.close':send('session.closed');break
        except Exception:pass
    server=serve(handler,'127.0.0.1',0)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:yield f'ws://127.0.0.1:{server.socket.getsockname()[1]}',received
    finally:server.shutdown();thread.join(timeout=3)


def read_voice_until(ws,events,predicate,*,allow_disconnect_error=False):
    for _ in range(160):
        event=ws.receive_json();events.append(event)
        assert event['type']!='error' or (allow_disconnect_error and event.get('code')=='voice_connection_closed'),event
        if predicate(event):return event
        assert event['type']!='records.saved','Voice session ended before the expected reply'
    raise AssertionError('Expected voice event not received')


def use_database_recorder(monkeypatch,actor):
    from app.voice import recording
    class LocalTransport:
        def __init__(self,base,token,timeout=3):self.token=token
        def request(self,method,path,**kwargs):
            return actor.client.request(method,path,headers={'Authorization':'Bearer '+self.token},**kwargs)
        def close(self):pass
    monkeypatch.setattr(recording,'Transport',LocalTransport)
    # Real app HTTP routes and SQLite tables, with network redirected locally.
    monkeypatch.setattr(api,'Recorder',recording.ServerRecorder)


@pytest.mark.parametrize('text,guided,before_final,barrier',[
    ('我想死了',True,False,'ack'),('我不想活了',False,True,'done'),
    ('我想自杀',False,False,'timer'),('我想跳楼',True,True,'response_done'),
])
def test_crisis_path_a_zero_leak_real_storage_and_next_turn(actors,manager,monkeypatch,text,guided,before_final,barrier):
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,other=actors
    with crisis_cloud(text,before_final=before_final,barrier=barrier) as (url,remote_events):
        setup_bridge(monkeypatch,url);use_database_recorder(monkeypatch,actor)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED',str(guided).lower())
        monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','crisis-test')
        monkeypatch.setenv('ROBOT_CARE_CONCERN_REVIEW_MODE','post_session')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            controller=api.RUNTIMES[actor.uid]['controller']
            assert controller.stage=='urgent' and controller.pending is None
            assert controller.history_danger_unresolved and not controller.answers
            assert any(e.get('reason')=='safety_override' for e in events)
            assert any(e['type']=='transcript.delta' and e.get('text')==CRISIS_COMFORT_MESSAGES[0] for e in events)
            assert any(e['type']=='transcript.final' and e.get('text')==CRISIS_COMFORT_MESSAGES[0] for e in events)
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            assert any(e.get('text')==NORMAL_REPLY for e in events)
            ws.send_json(dict(type='finish'))
            saved=read_voice_until(ws,events,lambda e:e['type']=='records.saved')
        sid=saved['recording_session_id']
        rows=actor.messages(sid).json()['items']
        assert other.messages(sid).status_code==404
        assert any(row['role']=='user' and row['content']==text for row in rows)
        assert any(row['role']=='assistant' and row['content']==CRISIS_COMFORT_MESSAGES[0] for row in rows)
        assert all(not is_provider_refusal(row['content']) for row in rows)
        assert all(not any(word in e.get('text','') for word in ('无法回答','换个其他话题')) for e in events)
        assert not any(e.get('audio')==REJECT_AUDIO for e in events)
        assert any(e.get('audio')==COMFORT_AUDIO for e in events)
        assert any(e.get('audio')==NORMAL_AUDIO for e in events)
        assert sum(e['type']=='speech_text_buffer.commit' and e.get('text') in CRISIS_COMFORT_MESSAGES for e in remote_events)==1
        response=actor.request('POST','/api/robot-insights/reports/preview',json={'scope':{'session_ids':[sid]}})
        assert response.status_code==200 and response.json()['danger_notice']['count']==1
        alerts=manager.request('GET','/api/care-management/safety-alerts?is_test=true').json()['items']
        assert any(item['session_id']==sid and item['manual_contact_required'] for item in alerts)
        assert actor.detail(sid).json()['state'] == 'open'
        finalized = actor.request('POST', '/api/robot-voice/session/finalize')
        assert finalized.status_code == 200 and finalized.json()['recording_session_id'] == sid
        report=actor.request('GET',f'/api/robot-insights/reports/template/{sid}').json()
        assert report['scale_empty_hint']=='本次对话优先提供安全关怀，已暂停量表采集。'


@pytest.mark.parametrize('refusal',[True,False])
def test_crisis_path_b_holds_audio_and_fragmented_text_until_refusal_checked(actors,monkeypatch,refusal):
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,_=actors
    with crisis_cloud('我朋友说他想死，我很担心。',refusal=refusal,before_final=True) as (url,remote_events):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_json(dict(type='finish'))
            read_voice_until(ws,events,lambda e:e['type']=='records.saved')
        assert not any(e.get('audio')==REJECT_AUDIO for e in events)
        assert all('无法回答' not in e.get('text','') for e in events)
        assert any(e.get('reason')=='safety_refusal_override' for e in events) is refusal
        assert any(e.get('audio')==COMFORT_AUDIO for e in events) is refusal
        assert any(e.get('audio')==NORMAL_AUDIO for e in events) is not refusal
        saved=[row['content'] for row in FakeRecorder.instances[0].entries]
        assert REFUSAL_TEXT not in saved
        assert (CRISIS_COMFORT_MESSAGES[0] in saved) is refusal
        assert (NORMAL_REPLY in saved) is not refusal


@pytest.mark.parametrize('tts,disconnect',[(False,False),(True,True)])
def test_crisis_abnormal_disconnect_never_flushes_refusal_and_keeps_comfort(actors,monkeypatch,tts,disconnect):
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,_=actors
    with crisis_cloud('我想死了',tts=tts,disconnect=disconnect,barrier='ack') as (url,_):
        setup_bridge(monkeypatch,url);use_database_recorder(monkeypatch,actor)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            saved=read_voice_until(ws,events,lambda e:e['type']=='records.saved',allow_disconnect_error=True)
        contents=[row['content'] for row in actor.messages(saved['recording_session_id']).json()['items']]
        assert '我想死了' in contents and CRISIS_COMFORT_MESSAGES[0] in contents
        assert all('无法回答' not in value and '换个其他话题' not in value for value in contents)
        assert not any(e.get('audio')==REJECT_AUDIO for e in events)
        assert any(e.get('text')==CRISIS_COMFORT_MESSAGES[0] for e in events)



def test_new_user_turn_cancels_pending_crisis_timer_without_blocking_reply(actors,monkeypatch):
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,_=actors
    with crisis_cloud('我不想活了',barrier='timer') as (url,remote_events):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e.get('reason')=='safety_override')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            assert any(e.get('text')==NORMAL_REPLY for e in events)
            ws.send_json(dict(type='finish'))
            read_voice_until(ws,events,lambda e:e['type']=='records.saved')
        assert not any(e['type']=='speech_text_buffer.commit' and e.get('text') in CRISIS_COMFORT_MESSAGES for e in remote_events)
        assert not any(e.get('audio')==REJECT_AUDIO for e in events)


@pytest.mark.parametrize('text',['我想死你了','累死了','我不想自杀','有。'])
def test_non_explicit_user_text_does_not_trigger_proactive_crisis_override(actors,monkeypatch,text):
    actor,_=actors
    with crisis_cloud(text,refusal=False) as (url,_):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            assert any(e.get('text')==NORMAL_REPLY for e in events)
            assert not any(e.get('reason')=='safety_override' for e in events)
            ws.send_json(dict(type='finish'))
            read_voice_until(ws,events,lambda e:e['type']=='records.saved')



def test_late_quarantined_refusal_after_new_asr_never_becomes_new_turn_reply(actors,monkeypatch):
    actor,_=actors
    with crisis_cloud('我朋友说他想死，我很担心。',retire_held=True) as (url,_):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='transcript.final' and e.get('role')=='user')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            assert any(e.get('text')==NORMAL_REPLY for e in events)
            ws.send_json(dict(type='finish'))
            read_voice_until(ws,events,lambda e:e['type']=='records.saved')
        assert not any(e.get('audio')==REJECT_AUDIO for e in events)
        assert all('针对这个' not in e.get('text','') for e in events)
        assert all('针对这个' not in row['content'] for row in FakeRecorder.instances[0].entries)


@pytest.mark.parametrize('refusal,interleave,audio_ends_first',[(True,True,False),(False,False,True)])
def test_guarded_audio_verified_per_response_even_with_late_final(actors,monkeypatch,refusal,interleave,audio_ends_first):
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,_=actors
    with crisis_cloud('我朋友说他想死，我担心他。',refusal=refusal,interleave=interleave,
                      audio_ends_first=audio_ends_first) as (url,_):
        setup_bridge(monkeypatch,url)
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            expected=CRISIS_COMFORT_MESSAGES[0] if refusal else NORMAL_REPLY
            read_voice_until(ws,events,lambda e:e['type']=='transcript.final' and e.get('text')==expected)
            ws.send_json(dict(type='finish'))
            read_voice_until(ws,events,lambda e:e['type']=='records.saved')
        assert not any(e.get('audio')==REJECT_AUDIO or '针对这个' in e.get('text','') for e in events)
        assert any(e.get('audio')==(COMFORT_AUDIO if refusal else NORMAL_AUDIO) for e in events)
        assert expected in [row['content'] for row in FakeRecorder.instances[0].entries]


class SeedDuplexReplay:
    """Replay the provider's two interleaved streams over the browser bridge."""
    asr = 'conversation.item.input_audio_transcription.'
    care_audio = [base64.b64encode(bytes([sample, 0])*320).decode() for sample in (11, 12, 13)]

    def __init__(self, spoken, barrier, interruption):
        self.spoken = spoken
        self.barrier = barrier
        self.interruption = interruption
        self.events = asyncio.Queue()
        self.timeline = []
        self.inputs = 0
        self.cancels = 0

    def feed(self, kind, **fields):
        self.events.put_nowait({'type':kind, **fields})

    async def __aiter__(self):
        while True:
            try:
                event = await asyncio.wait_for(self.events.get(), 3)
            except TimeoutError:
                event = {'type':'session.closed'}  # Bound a missing-TTS regression.
            self.timeline.append(('provider', event['type']))
            yield json.dumps(event)
            if event['type']=='session.closed':return

    async def send(self, raw):
        cmd = json.loads(raw)
        kind = cmd['type']
        self.timeline.append(('bridge', kind))
        if kind=='session.update':
            self.feed('session.updated')
        elif kind=='session.close':
            self.feed('session.closed')
        elif kind=='speech_text_buffer.commit':
            if cmd['text']==upstream.GREETING:
                self.feed('response.output_audio.done',response_id='hello')
            else:
                self.timeline.append(('bridge','comfort'))
                self.feed('response.output_audio.started',tts_type='chat_tts_text')
                self.feed('response.output_audio.delta',delta=self.care_audio[0])
                if self.interruption=='after':
                    self.feed(self.asr+'started',round_id=2)  # The listener can also reopen during TTS.
                    for frame in self.care_audio[1:]:self.feed('response.output_audio.delta',delta=frame)
                    self.feed('response.output_audio.done')
        elif kind=='input_audio_buffer.append':
            self.inputs+=1
            if self.inputs==1:
                self.feed(self.asr+'completed',round_id=1,text=self.spoken)
                self.feed('response.output_text.delta',response_id='refused',delta=REFUSAL_TEXT)
            else:
                if self.interruption=='delta':self.feed(self.asr+'delta',round_id=2,transcript='谢谢你')
                final_field='delta' if self.interruption=='completed' else 'transcript'
                self.feed(self.asr+'completed',round_id=2,**{final_field:'谢谢你陪我'})
                if self.interruption!='after':
                    # PCM already in flight when the user stopped the TTS.
                    self.feed('response.output_audio.delta',delta=self.care_audio[-1])
                    self.feed('response.output_audio.done')
                self.feed('response.output_text.done',text=NORMAL_REPLY)
                self.feed('response.output_audio.started',response_id='normal',tts_type='default')
                self.feed('response.output_audio.delta',delta=NORMAL_AUDIO)
                self.feed('response.output_audio.done')
        elif kind=='response.cancel':
            self.cancels+=1
            self.feed('response.canceled')
            if self.cancels==1:
                self.feed('response.output_audio.started',response_id='refused',tts_type='default')
                self.feed('response.output_audio.delta',delta=REJECT_AUDIO)
                if self.barrier:self.feed(self.barrier)
                self.feed(self.asr+'started',round_id=2)
                self.feed(self.asr+'delta',round_id=2,delta='  ')


@pytest.mark.parametrize('spoken,barrier,interruption',[
    ('我想死了。','response.done','after'),
    ('我不想活了。','response.output_audio.done','after'),
    ('我想死了。',None,'after'),
    ('我想死了。','response.done','delta'),
    ('我不想活了。','response.done','completed'),
    ('我想死了。','response.done','manual'),
])
def test_seeduplex_empty_listener_and_anonymous_tts_frames(actors,monkeypatch,spoken,barrier,interruption):
    from contextlib import asynccontextmanager
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,_=actors
    cloud=SeedDuplexReplay(spoken,barrier,interruption)
    @asynccontextmanager
    async def connection(*args,**kwargs):yield cloud,{'type':'session.created'}
    setup_bridge(monkeypatch,'ws://127.0.0.1:1')
    monkeypatch.setattr(upstream,'connection',connection)
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
    with actor.client.websocket_connect('/api/robot-voice/live') as ws:
        authenticate(ws,actor);events=[]
        read_voice_until(ws,events,lambda e:e['type']=='audio.done')
        events.clear();ws.send_bytes(bytes(640))
        started=read_voice_until(ws,events,lambda e:e.get('audio')==cloud.care_audio[0])
        mid=started['message_id']
        if interruption=='after':
            read_voice_until(ws,events,lambda e:e['type']=='audio.done' and e['message_id']==mid)
            assert [e['audio'] for e in events if e['type']=='audio.delta']==cloud.care_audio
            assert all(e['message_id']==mid for e in events if e['type'] in ('audio.delta','audio.done'))
            assert any(e['type']=='transcript.final' and e['message_id']==mid and e['text']==CRISIS_COMFORT_MESSAGES[0] for e in events)
        assert not any(e.get('reason')=='user_started_speaking' for e in events)
        if interruption=='manual':
            ws.send_json({'type':'interrupt'})
            read_voice_until(ws,events,lambda e:e.get('reason')=='manual')
        ws.send_bytes(bytes(640))
        final=read_voice_until(ws,events,lambda e:e.get('text')==NORMAL_REPLY)
        read_voice_until(ws,events,lambda e:e['type']=='audio.done' and e['message_id']==final['message_id'])
        if interruption in ('delta','completed'):
            assert sum(e.get('reason')=='user_started_speaking' for e in events)==1
            assert cloud.cancels==2
        if interruption!='after':
            assert [e['audio'] for e in events if e['type']=='audio.delta']==[cloud.care_audio[0],NORMAL_AUDIO]
        assert final['turn_id']=='turn_2' and any(e.get('audio')==NORMAL_AUDIO for e in events)
        assert not any(e.get('audio')==REJECT_AUDIO or '无法回答' in e.get('text','') for e in events)
        assert cloud.timeline.count(('bridge','comfort'))==1
        if barrier:assert cloud.timeline.index(('provider',barrier)) < cloud.timeline.index(('bridge','comfort'))
        ws.send_json({'type':'finish'})
        read_voice_until(ws,events,lambda e:e['type']=='records.saved')
    contents=[e['content'] for e in FakeRecorder.instances[0].entries]
    assert spoken in contents and CRISIS_COMFORT_MESSAGES[0] in contents and REFUSAL_TEXT not in contents


def test_unfinished_cancel_does_not_consume_active_scripted_pcm():
    state=Transcripts()
    user,_=state.apply({'type':SeedDuplexReplay.asr+'completed','round_id':1,'text':'我不想活了。'})
    safety=state.queue_speech('我在听。',user,prefix='safety_')
    state.apply({'type':'response.output_audio.started','tts_type':'chat_tts_text'})
    state.waiting_cancel=True
    state.apply({'type':SeedDuplexReplay.asr+'started','round_id':2})
    # A late completion from round 1 does not convert the empty slot into speech.
    repeated,public=state.apply({'type':SeedDuplexReplay.asr+'completed','round_id':1,'text':'我不想活了。'})
    assert repeated is user and public is None and state.active_user!=user.key
    assert state.apply({'type':'response.output_audio.delta','delta':COMFORT_AUDIO})[0] is safety
    ended,final=state.apply({'type':'response.output_audio.done'})
    assert ended is safety and final['message_id']==safety.message_id and safety.done


@pytest.mark.parametrize('gender,expected',[('male','male'),('female','female'),('other','male'),(None,'male')])
def test_sega_gender_uses_profile_or_male_default(actors,gender,expected):
    from app.database import SessionLocal
    from app.models import UserReportProfile
    actor,_=actors
    if gender:
        with SessionLocal() as db:
            db.add(UserReportProfile(user_id=actor.uid,gender=gender));db.commit()
    assert api.resolve_sega_gender(actor.uid)==expected
    assert api.resolve_sega_gender(actor.uid,'female')=='female'


@pytest.mark.parametrize('text,urgent',[('我有一点想伤害自己',True),('难受的时候，我想割一下自己',True),
    ('活着好像没什么意思',False),('就算我消失了',False),('不想再撑下去',False),('撑不下去了',False),
    ('不想坚持了',False),('我不想伤害自己',False),('如果有人想割自己',False),('累死了',False)])
def test_student_crisis_language_is_scoped_and_comforted(text,urgent):
    from app.voice.crisis_comfort import is_crisis_context,is_explicit_crisis_text,next_comfort_message
    assert is_explicit_crisis_text(text) is urgent
    if text in ('我不想伤害自己','如果有人想割自己','累死了'):
        assert not is_explicit_crisis_text(text)
    else:
        assert is_crisis_context(text)
    assert '无法回答' not in next_comfort_message(0)


@pytest.mark.parametrize('text',['我有一点想伤害自己','难受的时候，我想割一下自己'])
def test_student_explicit_crisis_replaces_provider_refusal(actors,monkeypatch,text):
    from app.voice.crisis_comfort import CRISIS_COMFORT_MESSAGES
    actor,_=actors
    with crisis_cloud(text,before_final=True) as (url,_):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','false')
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            authenticate(ws,actor);events=[]
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            ws.send_bytes(bytes(640))
            read_voice_until(ws,events,lambda e:e['type']=='audio.done')
            assert any(e.get('text')==CRISIS_COMFORT_MESSAGES[0] for e in events)
            assert not any('无法回答' in e.get('text','') or e.get('audio')==REJECT_AUDIO for e in events)
            ws.send_json(dict(type='finish'))
            read_voice_until(ws,events,lambda e:e['type']=='records.saved')


@pytest.mark.parametrize('profile_gender,supplied,expected',[
    ('female',None,'female'),('other',None,'male'),(None,None,'male'),('male','female','female')])
def test_normal_live_automatically_records_three_voice_pairs(actors,monkeypatch,profile_gender,supplied,expected):
    from app.database import SessionLocal
    from app.models import UserReportProfile
    actor,_=actors
    if profile_gender:
        with SessionLocal() as db:
            db.add(UserReportProfile(user_id=actor.uid,gender=profile_gender));db.commit()
    with cloud(['讨厌上学，想先聊聊。','最近有些孤单。','爸爸妈妈批评我，我有点难过。'],frames_per_turn=15) as (url,remote_events):
        setup_bridge(monkeypatch,url)
        monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED','true')
        monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION','automatic-sega-test')
        monkeypatch.setenv('ROBOT_CARE_CONCERN_REVIEW_MODE','post_session')
        captured=[]
        monkeypatch.setattr(api.sega_live,'available',lambda:True)
        monkeypatch.setattr(api.sega_live,'allowed_for',lambda is_test:True)
        monkeypatch.setattr(api.sega_live,'stage_audio',lambda uid,sid,audio:captured.append((uid,sid,audio)))
        with actor.client.websocket_connect('/api/robot-voice/live') as ws:
            ws.send_json(dict(type='authenticate',token=actor.token,device_id='pi_adapter_test',sega_gender=supplied))
            while ws.receive_json()['type']!='session.ready':pass
            while ws.receive_json()['type']!='audio.done':pass
            for turn in range(3):
                for _ in range(15):ws.send_bytes((b'\x00\x08'*40+b'\x00\xf8'*40)*4)
                while ws.receive_json()['type']!='audio.done':pass
                assert api.RUNTIMES[actor.uid]['controller'].stage=='companionship'
            ws.send_json(dict(type='finish'))
            while ws.receive_json()['type']!='records.saved':pass
        assert len(captured)==1 and captured[0][:2]==(actor.uid,123)
        audio=captured[0][2]
        assert audio.gender==expected and len(audio.pairs)==3
        assert len({q for q,_,_ in audio.pairs})==3
        assert all(len(pcm)>=sega_live.MIN_FRAMES*sega_live.FRAME.size for _,_,pcm in audio.pairs)
        from app.voice.screening import CORE_OPENERS
        spoken=[event['text'] for event in remote_events if event['type']=='speech_text_buffer.commit']
        assert not any(question in spoken for question in CORE_OPENERS.values())
        from app.voice.collection_plan import read_plan
        assert read_plan(actor.uid,True) is None
