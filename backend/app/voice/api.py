"""Owner-authenticated browser/device bridge; cloud credentials stay server-side."""
import asyncio
import base64
from contextlib import suppress
from copy import deepcopy
import json
import logging
import os
import time
from dataclasses import replace
from uuid import uuid4
from urllib.parse import urlsplit

from websockets.exceptions import ConnectionClosed
from fastapi import APIRouter, Depends, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Annotated, Literal
from ..database import SessionLocal
from ..robot_records import owner, RecordError, transaction, now, close_session, SessionClose, bearer
from . import upstream
from .settings import settings, VoiceName, VOICE_OPTIONS
from .recording import Recorder, has_pending, active_snapshot, directory as outbox_directory, internal_base, retry
from .transcripts import Transcripts, Utterance, explicit_end_request, utc_now
from .crisis_comfort import is_explicit_crisis_text, is_crisis_context, is_provider_refusal, next_comfort_message
from .screening import (CORE_OPENERS, SAFETY_CHECK_QUESTION, Screening, ScreeningResult,
                        save_result, has_collected_items, recall_date)
from .screening_policy import CollectionPolicy, collection_policy, collection_targets,collection_demo_enabled
from .screening_monitor import ScreeningMonitor
from .collection_plan import read_plan,restore,store_plan,public_plan,has_saved_answers
from .continuity import recent_context, resume_instructions
from .silence import SilenceClock
from . import sega, sega_integration, sega_live, negative_emotion
from . import demo_reconciliation
from .live_checkpoint import LiveCheckpoint
from .after_call import public_reviews, AfterCallReview,touch_live_call,end_live_call

router=APIRouter(prefix='/api/robot-voice',tags=['Doubao voice'])
router.include_router(sega_integration.router)
logger=logging.getLogger(__name__)
ACTIVE=set()
FINALIZING = {}
STREAM_STOPS = {}
RUNTIMES={}
BACKGROUND_TASKS=set()

class DemoStart(BaseModel):
    evidence_id:str


@router.get('/mode')
def deployment_mode(response:Response):
    response.headers['Cache-Control']='no-store'
    try:demo=collection_demo_enabled()
    except ValueError:return dict(mode='unavailable',name='模式配置待检查',demo_mode=False)
    return dict(mode='demo' if demo else 'normal',name='快速采集演示' if demo else '正常模式',demo_mode=demo,
        description='独立演示数据；单轮近况触发、3项自定义指标，按实际回答计分。' if demo
        else '普通语音陪伴；对话中按需开始核心量表采集，通话后复核。')


def require_demo():
    from fastapi import HTTPException
    try:allowed=collection_demo_enabled() and test_data()
    except ValueError:allowed=False
    if not allowed:raise HTTPException(404,'collection_demo_not_available')


@router.post('/demo/start')
async def start_collection_demo(response:Response,uid=Depends(owner)):
    from fastapi import HTTPException
    require_demo();response.headers['Cache-Control']='no-store'
    runtime=RUNTIMES.get(uid)
    if not runtime or not runtime['controller'].demo_mode:raise HTTPException(409,'demo_voice_not_active')
    if runtime['controller'].stage not in ('companionship','waiting_context'):raise HTTPException(409,'demo_stage_not_startable')
    users=[u for u in runtime['transcripts'].users.values() if u.final and u.text.strip()]
    if not users:raise HTTPException(409,'demo_user_turn_required')
    if runtime['queue'].full():raise HTTPException(429,'screening_signal_queue_full')
    await runtime['queue'].put(DemoStart(evidence_id=users[-1].message_id))
    return dict(status='queued',applied=False,trigger_origin='manual_demo')


@router.post('/demo/reset')
def reset_collection_demo(response:Response,uid=Depends(owner)):
    from fastapi import HTTPException
    from .collection_plan import CollectionPlan,key
    require_demo();response.headers['Cache-Control']='no-store'
    if uid in ACTIVE:raise HTTPException(409,'voice_session_active')
    with SessionLocal() as db:
        row=db.get(CollectionPlan,key(uid,True))
        if row and row.owner==uid:
            if row.payload.get('history_danger_unresolved'):raise HTTPException(409,'safety_followup_not_resettable')
            db.delete(row);db.commit()
    return dict(status='ready',history_preserved=True)


async def retry_outboxes_background(uid,token,base,current_path):
    try:
        paths=await asyncio.to_thread(lambda:tuple(
            path for path in outbox_directory(uid).glob('voice_*.sqlite')
            if path.resolve()!=current_path.resolve()))
        result=await asyncio.to_thread(retry,uid,token,base,paths)
        if result.get('pending'):
            logger.info('voice_outbox_retry_deferred pending=%s',result['pending'])
    except Exception:
        logger.warning('voice_outbox_background_retry_failed')


def schedule_outbox_retry(uid,token,base,current_path):
    task=asyncio.create_task(retry_outboxes_background(uid,token,base,current_path))
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)


@router.get('/diagnostics')
async def diagnostics(response:Response,uid=Depends(owner)):
    """Read-only owner diagnostics; never triggers a model or returns excerpts/keys."""
    response.headers['Cache-Control']='no-store'
    runtime=RUNTIMES.get(uid)
    try:enabled=collection_policy().enabled
    except (ValueError,TypeError):enabled=False
    if not runtime:
        return dict(active=False,conditional_collection_enabled=enabled,message='当前没有正在进行的语音会话。')
    controller=runtime['controller'];monitor=runtime.get('monitor')
    decision=controller.decisions[-1]['decision'] if controller.decisions else None
    count=monitor.user_count if monitor else 0
    applied=runtime.get('applied_policy_version')
    error_messages={
        'context_detector_timeout':'后台判断超时；没有据此启动采集。继续交流后会重试。',
        'context_detector_authentication_failed':'后台判断服务认证失败；没有据此启动采集。请检查服务配置。',
        'context_detector_transport_unavailable':'后台判断服务连接失败；没有据此启动采集。继续交流后会重试。',
        'context_detector_provider_error':'后台判断服务返回错误；没有据此启动采集。继续交流后会重试。',
        'context_detector_invalid_output':'后台判断结果格式或原话依据未通过核验；没有据此启动采集。继续交流后会重试。',
        'context_detector_unavailable':'后台判断暂不可用；没有据此启动采集。继续交流后会重试。',
        'answer_candidate_timeout':'本轮自然回答整理超时；不会记为已确认条目。',
        'answer_candidate_invalid':'本轮自然回答未通过原话或频率范围核验；不会记为已确认条目。',
        'answer_candidate_unavailable':'本轮自然回答整理暂不可用；不会记为已确认条目。',
        'answer_candidate_superseded':'回答期间收到了新内容，旧候选已丢弃，正在核对最新对话。',
    }
    last_error=monitor.last_error_code if monitor else None
    if not controller.enabled:message='本次会话未启用后台信息采集。'
    elif controller.stage=='declined':message='账号的自动量表采集处于停止状态，当前语音对话可以继续。'
    elif controller.stage=='paused':message='自动量表采集已暂停，当前语音对话可以继续。'
    elif controller.stage=='urgent':message='本次对话优先提供安全关怀，量表采集已停止。'
    elif controller.stage=='complete':message='关联量表任务已采齐，当前语音对话可以继续。'
    elif controller.stage=='checking_in' and controller.core_only:message='正在先了解本次安全情况，确认后才会继续了解近况。'
    elif last_error in error_messages and not (controller.core_only and controller.stage=='collecting'
                                                and last_error.startswith('context_detector_')):message=error_messages[last_error]
    elif controller.review_mode=='post_session' and not controller.triggered:message='后台会在对话中查看是否适合继续了解，结束保存后仍可复核。'
    elif controller.stage=='collecting':message='豆包已确认采集指令，可继续自然交流。' if applied==controller.version else '采集任务已下发，正在等待豆包确认。'
    elif controller.stage=='waiting_context' and controller.core_only:message='已有线索。适合继续时，普通版最迟在第 4 轮回复接上一条近况问题。'
    elif controller.stage=='waiting_context':message='已有进一步了解的线索，正在等待适合自然过渡的对话时机。'
    elif controller.stage=='checking_in':message='已带入历史关注任务，先了解当前感受，不因换通话清除任务。'
    elif monitor and monitor.in_flight:message='正在后台核查对话，语音交流可以继续。'
    elif controller.detector_status=='unavailable':message='后台检测暂未完成，请稍后再试；没有据此启动采集。'
    elif count<3:message=f'已收到 {count} 段用户最终转录；至少 3 段后才进行首次后台检测。'
    else:message='本次尚未触发进一步采集；关于系统功能的提问不等于症状自述。'
    raw_transport=controller.transport_diagnostics
    transport={key:raw_transport.get(key) for key in ('audio_frames','remote_events','last_remote_event',
        'last_client_command','capture_gap_count','session_ready_ms','last_final_role')}
    for source,target in (('last_remote_event_at','last_remote_event_age_seconds'),
                          ('last_final_at','last_final_age_seconds')):
        stamp=raw_transport.get(source)
        transport[target]=max(0,round(time.monotonic()-stamp,1)) if isinstance(stamp,(int,float)) else None
    return dict(active=True,conditional_collection_enabled=controller.enabled,session_id=runtime['session_id'],
                concern_review_mode=controller.review_mode,
                stage=controller.stage,user_turns=count,first_check_min_turns=3,
                checked_user_turns=monitor.checked_count if monitor else 0,
                detector_running=bool(monitor and monitor.in_flight),detector_status=controller.detector_status,
                last_decision=decision,target_scales=controller.target_scales,
                sent_policy_version=runtime.get('sent_policy_version'),applied_policy_version=applied,
                transport=transport,
                last_error_code=last_error,message=message)

@router.get('/collection-plan')
def collection_plan(response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    return public_plan(uid,test_data())

@router.get('/after-call-reviews')
def after_call_reviews(response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    return dict(items=public_reviews(uid,test_data()))

@router.post('/after-call-reviews/{sid}/retry')
def retry_after_call_review(sid:int,response:Response,uid=Depends(owner)):
    from ..robot_records import owned,transaction
    from fastapi import HTTPException
    response.headers['Cache-Control']='no-store'
    with transaction(True) as db:
        owned(db,sid,uid)
        row=db.get(AfterCallReview,sid)
        if row is None or row.owner!=uid:raise HTTPException(404,'review_not_found')
        if row.state not in ('failed','retry_wait','invalidated'):raise HTTPException(409,'review_not_retryable')
        row.state,row.attempt='pending',0
        row.error_code=row.next_retry_at=row.execution_token=row.lease_until=None
    return dict(status='queued')

@router.get('/sega/status')
def sega_status(response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    return dict(**sega.status(),probe_allowed=test_data())

@router.post('/sega/probe')
async def sega_probe(response:Response,uid=Depends(owner)):
    from fastapi import HTTPException
    if not test_data():raise HTTPException(404,'not_found')
    response.headers['Cache-Control']='no-store'
    return await asyncio.to_thread(sega.execute,fixture=True)

@router.get('/care-status')
def account_care_status(response:Response,uid=Depends(owner)):
    from .care_status import profile
    response.headers['Cache-Control']='no-store'
    return profile(uid,test_data())

@router.get('/sega/followup')
def sega_followup(response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    return sega_live.followup(uid,test_data())

@router.get('/sega/sessions/{sid}')
def sega_session(sid:int,response:Response,uid=Depends(owner),include_report:bool=False):
    response.headers['Cache-Control']='no-store'
    status = sega.session_status(uid,sid)
    if include_report and status['phase'] != 'open':
        from ..care.worker import report_analysis_progress
        status.update(report_analysis_progress(uid, sid, status['progress_pct']))
    return status

@router.post('/sega/sessions/{sid}')
async def sega_analyze(sid:int,request:Request,response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    return await sega.analyze_features(uid,sid,request)

class Authenticate(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    type:Literal['authenticate']
    token:Annotated[str,Field(min_length=10,max_length=8192)]
    device_id:Annotated[str,Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')]='browser_audio'
    remaining_silence_seconds:Annotated[float,Field(ge=0,le=300)]|None=None
    silence_dirty:bool|None=None
    trigger_scale_on_ready:bool=False
    guided_screening:bool|None=None  # Accepted for older clients; not an authorization gate.
    sega_gender:Literal['female','male']|None=None  # Explicit opt-in with a self-reported model input.
    voice:VoiceName|None=None
    speed:Annotated[int,Field(ge=-50,le=100)]|None=None

class ConcernSignal(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    session_id:Annotated[str,Field(min_length=1,max_length=100)]
    evidence_ids:Annotated[list[str],Field(min_length=1,max_length=20)]
    detector_version:Annotated[str,Field(min_length=1,max_length=100)]
    target_scales:Annotated[list[Literal['PHQ-9','GAD-7','mood_interest','worry_anxiety',
        'stress_load','sleep_wellbeing','coping_resources','social_comfort']],Field(min_length=1,max_length=8)]=Field(default_factory=collection_targets)

@router.post('/screening-signal')
async def screening_signal(body:ConcernSignal,uid=Depends(owner)):
    from fastapi import HTTPException
    runtime=RUNTIMES.get(uid)
    if not runtime or runtime['session_id']!=body.session_id:raise HTTPException(404,'active_session_not_found')
    known={u.message_id for u in runtime['transcripts'].users.values() if u.final}
    if not set(body.evidence_ids)<=known:raise HTTPException(422,'unknown_user_evidence')
    if not runtime['controller'].enabled:raise HTTPException(409,'guided_collection_not_enabled')
    if not runtime['controller'].demo_mode and not runtime['controller'].triggered:
        raise HTTPException(409,'sega_followup_not_scheduled')
    if runtime['controller'].demo_mode and body.target_scales!=['mood_interest']:
        raise HTTPException(422,'collection_demo_target_invalid')
    if runtime['queue'].full():raise HTTPException(429,'screening_signal_queue_full')
    await runtime['queue'].put(body)
    return dict(status='queued',applied=False)

@router.get('/screening-results/{sid}')
def screening_result(sid:int,response:Response,uid=Depends(owner)):
    from ..robot_records import owned
    response.headers['Cache-Control']='no-store'
    with SessionLocal() as db:
        owned(db,sid,uid)
        value=db.get(ScreeningResult,sid)
        if not value or value.owner!=uid or not has_collected_items(value.payload):
            return dict(result=None)
        from ..care.collection_history import collection_history
        public=collection_history(db,uid,session_ids=[sid],limit=1)[0]
        return dict(result={**value.payload,'scales':public['scales'],'source_status':public['source_status']})

def test_data():
    return os.getenv('APP_ENV','production')!='production' or os.getenv('ROBOT_CARE_DEMO_DATABASE')=='true'

@router.get('/session/active')
def active_session(response: Response, uid=Depends(owner)):
    response.headers['Cache-Control'] = 'no-store'
    value = active_snapshot(uid, test_data(), messages=True)
    return dict(recording_session_id=value['recording_session_id'] if value else None,
                messages=value['messages'] if value else [], saving=uid in ACTIVE)


def close_open_voice(uid, is_test):
    current = active_snapshot(uid, is_test)
    sid = current['recording_session_id'] if current else None
    # The acknowledgement describes the committed close, not a race with
    # the sentiment worker. The progress endpoint reports the live result.
    with transaction() as db:
        table = negative_emotion.NegativeEmotionState
        count = db.query(table.negative_count).filter_by(key=negative_emotion.key(uid, is_test)).scalar() or 0
    if current:
        if current['received_record_count'] != current['max_received_sequence_no']:
            raise RecordError(409, 'sequence_conflict')
        close_session(sid, SessionClose(ended_at=now(), last_sequence_no=current['max_received_sequence_no']), uid)
    return dict(finalized=bool(current), recording_session_id=sid, sega_queued=False,
                sega_status='awaiting_sentiment' if current else 'not_queued',
                negative_count=count, negative_threshold=negative_emotion.THRESHOLD)


async def _finish_login_period(uid, is_test, token, base):
    from fastapi import HTTPException
    from ..deployment import edge
    stop = STREAM_STOPS.get(uid)
    if stop:
        stop.set()
        # The WebSocket owns the final ASR drain, audio staging and checkpoint.
        # Do not close under it, even when upstream takes time to acknowledge.
        try:
            async with asyncio.timeout(45):
                while uid in ACTIVE:
                    await asyncio.sleep(.05)
        except TimeoutError:
            raise HTTPException(503, 'voice_save_pending') from None
    if token and base and (has_pending(uid) or not edge()):
        recovered = await asyncio.to_thread(retry, uid, token, base)
        if recovered.get('pending'):
            raise HTTPException(503, 'voice_save_pending')
    if has_pending(uid):
        raise HTTPException(503, 'voice_save_pending')
    return await asyncio.to_thread(close_open_voice, uid, is_test)


async def finalize_period(uid, token=None, base=None):
    # Concurrent end-conversation/logout requests share one drain, close and enqueue.
    task = FINALIZING.get(uid)
    if task is None or task.done():
        task = asyncio.create_task(_finish_login_period(uid, test_data(), token, base))
        FINALIZING[uid] = task
        def release(completed):
            if FINALIZING.get(uid) is completed:
                FINALIZING.pop(uid, None)
        task.add_done_callback(release)
    return await asyncio.shield(task)


@router.post('/session/finalize')
async def finalize_session(request: Request, response: Response, credentials=Depends(bearer)):
    if not credentials:
        raise RecordError(401, 'authentication_required')
    token = credentials.credentials
    uid = await asyncio.to_thread(authenticate_token, token)
    response.headers['Cache-Control'] = 'no-store'
    return await finalize_period(uid, token, internal_base(request.scope))


@router.get('/config')
def config(response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    try:
        cfg=settings()
        enabled=cfg.enabled and bool(cfg.api_key)
        limit=cfg.session_seconds
        default_voice=cfg.voice if any(v['id']==cfg.voice for v in VOICE_OPTIONS) else VOICE_OPTIONS[0]['id']
        default_speed=cfg.speed
    except (ValueError,TypeError):
        enabled,limit=False,900
        default_voice=VOICE_OPTIONS[0]['id']
        default_speed=0
    try:
        policy=collection_policy();conditional_enabled=policy.enabled;review_mode=policy.review_mode;demo_mode=policy.demo_mode
    except (ValueError,TypeError):conditional_enabled,review_mode,demo_mode=False,'post_session',False
    return dict(enabled=enabled,input_rate=16000,output_rate=24000,frame_bytes=640,
                silence_seconds=sega_live.silence_seconds(),vad_rms=sega_live.vad_threshold(),
                session_seconds=limit,is_test=test_data(),protocol='voice-bridge-v1',
                voices=VOICE_OPTIONS,default_voice=default_voice,default_speed=default_speed,
                conditional_collection_enabled=conditional_enabled,
                concern_review_mode=review_mode,
                demo_mode=demo_mode,
                sega_capture_available=enabled and not demo_mode and sega_live.available() and sega_live.allowed_for(test_data()),
                message='可以开始语音对话。' if enabled else '语音服务尚未配置，请联系项目维护人员。')

@router.post('/retry-records')
def retry_records(request:Request,response:Response,uid=Depends(owner)):
    response.headers['Cache-Control']='no-store'
    if uid in ACTIVE:
        from ..care.service import CareError
        raise CareError(409,'voice_session_active')
    token=request.headers['authorization'].split(' ',1)[1]
    return retry(uid,token,internal_base(request.scope))

def authenticate_token(token):
    with SessionLocal() as db:
        return owner(HTTPAuthorizationCredentials(scheme='Bearer',credentials=token),db)


def resolve_sega_gender(uid, supplied=None):
    if supplied in ('male','female'):
        return supplied
    from ..user_profiles import report_profile
    with SessionLocal() as db:
        gender = report_profile(db,uid)['gender']
    return gender if gender in ('male','female') else 'male'

def origin_allowed(ws):
    origin=ws.headers.get('origin')
    if not origin:return True  # Native/Pi clients still require the same JWT.
    parsed=urlsplit(origin)
    allowed={x.strip() for x in os.getenv('ROBOT_CARE_VOICE_ALLOWED_ORIGINS','').split(',') if x.strip()}
    host=urlsplit('http://'+ws.headers.get('host','')).hostname
    return parsed.scheme in ('http','https') and (origin in allowed or parsed.hostname==host or
        parsed.hostname in ('localhost','127.0.0.1','::1') and host in ('localhost','127.0.0.1','::1'))

def continue_open_plan(controller, sid, plan):
    # The conversation already supplied the context. Only a task originating
    # from THIS session can skip the new-call warm-up. Never override safety.
    if (controller.normal_live and controller.manual_prompt_sid==sid and controller.has_open_phq()
            and controller.stage in ('waiting_context','checking_in')):
        controller.request_manual_scale(sid,(),utc_now())
        return
    if (controller.normal_live and controller.triggered and controller.trigger_origin in ('sega_model','manual_button')
            and controller.stage=='waiting_context' and not controller.needs_current_safety_check
            and plan and sid in plan.get('history_session_ids',[]) and not controller.end_after_response):
        if sid not in controller.history_session_ids:controller.history_session_ids.append(sid)
        controller.start_collection()
        controller.care_background='这是刚才对话的延续，不再问候。等用户开口后先回应当下感受，节奏自然时再温和了解一个方向。'
        controller.version += 1


def checkpoint_plan(uid, is_test):
    from .collection_plan import prepare_sega_plan
    from .care_status import profile, instructions
    # The job result commits just before the worker publishes the plan. This
    # idempotent recheck closes that race, including a reconnect during 100%.
    prepare_sega_plan(uid, is_test)
    return read_plan(uid, is_test), instructions(profile(uid, is_test))


@router.websocket('/live')
async def live(ws:WebSocket):
    from ..deployment import role
    if role() == 'central':
        await ws.close(code=1008)
        return
    if not origin_allowed(ws):
        await ws.close(code=4403);return
    await ws.accept()
    uid=None;reserved=False;recorder=None;state=Transcripts(uuid4().hex);client_closed=False;controller=Screening()
    session_end_code='normal';review_lease=False;checkpoint=None;sega_audio=None
    suppressed_turns=set();held_replies=set();safety_tasks=set()
    staged_pairs=()
    reconnect_required=False
    saved_gate_revision=None
    silence=None
    async def save_stream_data(result, snapshot, clips):
        nonlocal staged_pairs
        if clips and clips.pairs:
            keys=tuple(answer for _,answer,_ in clips.pairs)
            if keys!=staged_pairs:
                from .recording import save_audio_or_defer
                await asyncio.to_thread(save_audio_or_defer,uid,recorder.external,result,clips)
                if result['type']=='records.saved':staged_pairs=keys
        if result['type']!='records.saved':return
        sid=result['recording_session_id']
        if snapshot.enabled:
            from .collection_sources import attach_sources
            await asyncio.to_thread(attach_sources,uid,sid,snapshot,context['references'])
            if sid not in snapshot.history_session_ids:snapshot.history_session_ids.append(sid)
            if snapshot.version!=controller.version:return
            await asyncio.to_thread(store_plan,uid,test_data(),snapshot)
        if snapshot.enabled or snapshot.stage=='urgent':
            await asyncio.to_thread(save_result,uid,sid,snapshot)

    async def emit(value):
        nonlocal client_closed
        if client_closed:return
        try:await ws.send_json(value)
        except (WebSocketDisconnect,RuntimeError):client_closed=True
    async def persist(entry):
        if entry and entry.role=='assistant' and not entry.scripted_text and (
                entry.turn_id in suppressed_turns or entry.key in held_replies):
            return
        if recorder and entry and entry.text.strip() and not entry.recorded:
            await asyncio.to_thread(recorder.enqueue,entry)
            if checkpoint:checkpoint.request()
    try:
        raw=await asyncio.wait_for(ws.receive_text(),8)
        if len(raw)>10000:raise ValueError('invalid_authentication_frame')
        auth=Authenticate.model_validate_json(raw)
        try:policy=collection_policy()
        except (ValueError,TypeError):policy=CollectionPolicy(False,'','doubao_realtime')
        controller=Screening(policy.enabled,policy.notice_version)
        controller.review_mode=policy.review_mode
        controller.core_only=not policy.demo_mode and policy.review_mode=='post_session'
        controller.demo_mode=policy.demo_mode and test_data()
        controller.direct_collection=policy.enabled
        uid=await asyncio.to_thread(authenticate_token,auth.token)
        if os.getenv('ROBOT_CARE_REQUIRE_EMERGENCY_CONTACT','true')=='true':
            from ..user_profiles import contact_ready
            from ..robot_records import transaction
            def ready():
                with transaction() as db:return contact_ready(db,uid)
            if not await asyncio.to_thread(ready):
                await emit(dict(type='error',code='emergency_contact_required',message='开始对话前请先补全紧急联系人。'))
                return
        if uid in ACTIVE or uid in FINALIZING:
            await emit(dict(type='error',code='voice_session_active',message='上一段语音正在保存或仍有连接，请稍后再开始。'));return
        ACTIVE.add(uid);reserved=True
        finishing=asyncio.Event()
        STREAM_STOPS[uid]=finishing
        cfg=settings()
        if auth.voice is not None:cfg=replace(cfg,voice=auth.voice)
        if auth.speed is not None:cfg=replace(cfg,speed=auth.speed)
        if not cfg.enabled or not cfg.api_key:
            await emit(dict(type='error',code='voice_not_configured',message='语音服务尚未配置。'));return
        if not controller.demo_mode and sega_live.available() and sega_live.allowed_for(test_data()):
            gender=await asyncio.to_thread(resolve_sega_gender,uid,auth.sega_gender)
            sega_audio=sega_live.CallAudio(gender)
        startup_started=time.monotonic()
        base=internal_base(ws.scope)
        await emit(dict(type='status',state='connecting',message='正在连接豆包语音…'))
        # Pending speech always has priority over allocating new sequence numbers.
        if has_pending(uid) or (controller.enabled and await asyncio.to_thread(has_saved_answers,uid,test_data())):
            recovery = await asyncio.to_thread(retry,uid,auth.token,base)
            if recovery.get('pending'):
                await emit(dict(type='error',code='record_recovery_pending',
                    message='上次语音仍在保存，请稍后重试，已采集进度会保留。'))
                return
        if controller.enabled:
            from .collection_plan import prepare_sega_plan
            await asyncio.to_thread(prepare_sega_plan,uid,test_data())
            plan=await asyncio.to_thread(read_plan,uid,test_data())
            context=await asyncio.to_thread(recent_context,uid,is_test=test_data(),
                after=plan.get('completed_at') if plan and not plan['needs_collection'] else None)
            controller.inherit(context)
            restore(controller,plan)
            if (controller.core_only and controller.triggered and not controller.answers
                    and controller.trigger_origin!='manual_button' and controller.manual_prompt_sid is None
                    and controller.stage in ('waiting_context','checking_in')):
                controller.window_end=recall_date(utc_now())
        else:context={'turns':[],'references':{}}
        if not controller.demo_mode:
            from .care_status import profile,instructions as care_instructions
            care=await asyncio.to_thread(profile,uid,test_data())
            controller.care_background=care_instructions(care)
        previous=await asyncio.to_thread(active_snapshot,uid,test_data(),messages=True)
        if previous:
            if controller.enabled:continue_open_plan(controller,previous['recording_session_id'],plan)
            controller.background+=resume_instructions(previous)
            history=previous['messages']
            if sega_audio and history and history[-1]['role']=='assistant' and history[-1]['final'] and not history[-1]['interrupted']:
                sega_audio.previous_question=history[-1]['message_id']
        async with upstream.connection(cfg,instructions=controller.instructions()) as (remote,created):
            await remote.send(json.dumps({'type':'input_audio_mute.commit'}))
            recorder=await asyncio.to_thread(Recorder,uid,auth.token,base,is_test=test_data(),device_id=auth.device_id)
            if controller.enabled:
                await asyncio.to_thread(touch_live_call,uid,test_data(),recorder.external)
                review_lease=True
            if hasattr(recorder,'sync_partial'):
                checkpoint=LiveCheckpoint(recorder,uid,controller,context['references'],emit)
                BACKGROUND_TASKS.add(checkpoint.task);checkpoint.task.add_done_callback(BACKGROUND_TASKS.discard)
            controller.collection_external_session_id=recorder.external
            await asyncio.to_thread(demo_reconciliation.register,uid,recorder.external,controller)
            queue=asyncio.Queue(maxsize=16);pending_versions=[]
            transport=dict(audio_frames=0,remote_events=0,last_remote_event=None,last_client_command=None,
                           capture_gap_count=0,last_remote_event_at=None,last_final_role=None,last_final_at=None)
            controller.transport_diagnostics=transport
            last_frame=time.monotonic();mic_enabled=False
            explicitly_muted=False
            silence=SilenceClock(sega_live.silence_seconds(),
                remaining=auth.remaining_silence_seconds if previous else None,
                dirty=(auth.silence_dirty is not False) if previous else True)
            vad=sega_live.VoiceGate()
            save_requested=asyncio.Event()
            manual_scale_requested=False
            autosaving=False
            saving_task=None
            RUNTIMES[uid]=dict(session_id=recorder.external,queue=queue,controller=controller,transcripts=state,
                               sent_policy_version=None,applied_policy_version=None)
            policy_update_lock=asyncio.Lock()
            async def update_policy():
                async with policy_update_lock:
                    if RUNTIMES[uid]['sent_policy_version']==controller.version:
                        return
                    await asyncio.to_thread(store_plan,uid,test_data(),controller)
                    if checkpoint:checkpoint.request()
                    instructions=controller.instructions()
                    payload=upstream.session_payload(cfg,instructions=instructions)
                    payload['type']='session.update'
                    pending_versions.append(controller.version)
                    RUNTIMES[uid]['sent_policy_version']=controller.version
                    await remote.send(json.dumps(payload,ensure_ascii=False))
                    await emit(controller.public_status())
            async def receive_control():
                while True:
                    signal=await queue.get()
                    if isinstance(signal,DemoStart):
                        if not controller.start_demo(signal.evidence_id):continue
                    else:
                        if not controller.demo_mode and not controller.triggered:
                            continue
                        controller.concern(signal.evidence_ids,signal.detector_version,signal.target_scales)
                    await update_policy()
            monitor=ScreeningMonitor(controller,update_policy,provider=policy.detector,emit=emit,history=context['turns'])
            RUNTIMES[uid]['monitor']=monitor
            review_tasks=set()
            checkpoint_uploads=set()
            async def review_checkpoint(snapshot_hash,start_user_count):
                sync_task=asyncio.create_task(asyncio.to_thread(recorder.sync_partial,3.5))
                checkpoint_uploads.add(sync_task)
                sync_task.add_done_callback(checkpoint_uploads.discard)
                try:
                    if state.live_safety:
                        return
                    await interrupt('review_checkpoint')
                    await remote.send(json.dumps({'type':'speech_text_buffer.commit',
                        'text':'我先把咱们刚才聊的内容梳理一下，稍等我一小会儿，马上回来跟你接着说。'},ensure_ascii=False))
                    completed=await monitor.wait_for_snapshot(snapshot_hash,3.8)
                    if (not completed or monitor.last_error_code) and controller.stage=='reviewing':
                        controller.review_status='pending'
                        controller.stage='companionship'
                        controller.version+=1
                        await update_policy()
                    # The same live call remains available throughout. If the
                    # person spoke during review, let the model answer them and
                    # do not inject a competing scripted greeting.
                    if not state.live_safety and monitor.user_count==start_user_count and session_end_code!='user_voice_finish':
                        await interrupt('review_return')
                        await remote.send(json.dumps({'type':'speech_text_buffer.commit',
                            'text':'你好呀，我回来了，我们继续吧。'},ensure_ascii=False))
                except (WebSocketDisconnect,upstream.VoiceServiceError):
                    return
            async def speak_manual_question():
                if finishing.is_set() or client_closed:return
                if controller.needs_current_safety_check and controller.stage=='checking_in':
                    text=SAFETY_CHECK_QUESTION
                elif controller.stage=='collecting' and (item:=controller.current()):
                    text=CORE_OPENERS[item[:2]]
                else:return
                # A resumed socket may have no responses. Never reuse a provider
                # response ID or recursively concatenate previous scripted keys.
                anchor=Utterance('manual','assistant',f'turn_{state.turn}')
                state.queue_speech(text,anchor,prefix=f'manual_scale_{uuid4().hex}_')
                await remote.send(json.dumps({'type':'speech_text_buffer.commit','text':text},ensure_ascii=False))

            if controller.enabled:await update_policy()
            transport['session_ready_ms']=round((time.monotonic()-startup_started)*1000)
            logger.info('voice_session_ready latency_ms=%s',transport['session_ready_ms'])
            await emit(dict(type='session.ready',session_id=recorder.external,input_rate=16000,output_rate=24000,
                            resumed=bool(previous),recording_session_id=previous['recording_session_id'] if previous else getattr(recorder,'sid',None),
                            is_test=test_data(),protocol='voice-bridge-v1'))
            # Scan and retry older outboxes in the background. Exclude the live
            # session database so recovery can never close the current call.
            if getattr(recorder,'persistent_local',True):
                schedule_outbox_retry(uid,auth.token,base,recorder.box.path)
            if previous and not auth.trigger_scale_on_ready and controller.manual_prompt_sid==previous['recording_session_id']:
                await speak_manual_question()
            if not previous:
                greeting=Utterance('greeting','assistant','turn_0',text=upstream.GREETING,final=True,occurred_at=utc_now(),stream_id=state.stream_id)
                state.responses['greeting']=greeting;state.active_response='greeting'
                if sega_audio:sega_audio.played.add(greeting.message_id)
                await persist(greeting);await emit(greeting.public(True))
                await remote.send(json.dumps({'type':'speech_text_buffer.commit','text':upstream.GREETING},ensure_ascii=False))
            pending_comfort={}
            async def interrupt(reason):
                entries=state.interrupt()
                if reason in ('user_started_speaking','manual'):
                    pending_comfort.clear()
                    for task in tuple(safety_tasks):
                        task.cancel()
                    if state.safety_reply is not None:
                        state.active_response=None
                        state.safety_reply=None
                await emit(dict(type='playback.clear',reason=reason))
                for entry in entries:
                    if not entry.scripted_text and (entry.turn_id in suppressed_turns or entry.key in held_replies):
                        entry.text=''
                        continue
                    if not entry.recorded and entry.text.strip():
                        await persist(entry);await emit(entry.public(True))
                if entries:
                    await remote.send(json.dumps({'type':'response.cancel'}))
            async def receive_remote():
                nonlocal session_end_code
                closing_response=None
                closing_announced=False
                supplemented_turn=None
                buffered={};crisis_turns=set();comfort_index=0

                async def user_started_speaking():
                    nonlocal closing_response, closing_announced
                    suppressed_turns.update(crisis_turns)
                    crisis_turns.clear()
                    # A held reply may have finished its audio but not its text.
                    for events in buffered.values():
                        suppressed_turns.add(events[0][1].turn_id)
                        for _,old,_ in events:
                            old.interrupted=True;old.text=''
                    buffered.clear()
                    closing_response=None
                    closing_announced=False
                    controller.end_after_response=False
                    await interrupt('user_started_speaking')

                async def send_comfort(turn_id):
                    entry=pending_comfort.pop(turn_id,None)
                    if entry is None or entry.interrupted or finishing.is_set():return
                    state.queued_speech=entry
                    try:
                        await remote.send(json.dumps({'type':'speech_text_buffer.commit',
                            'text':entry.scripted_text},ensure_ascii=False))
                    except Exception:
                        # Cloud TTS is optional for retaining the local care text.
                        entry.final=True
                        entry.done=True
                        if state.queued_speech is entry:
                            state.queued_speech=None
                        await emit(entry.public(True))
                        logger.warning('voice_safety_tts_unavailable')

                async def delayed_comfort(turn_id):
                    await asyncio.sleep(.6)
                    await send_comfort(turn_id)

                async def safety_override(user,reason):
                    nonlocal comfort_index
                    if user.turn_id in suppressed_turns:return
                    suppressed_turns.add(user.turn_id)
                    for key,events in list(buffered.items()):
                        if events[0][1].turn_id == user.turn_id:
                            buffered.pop(key)
                    for old in state.responses.values():
                        if old.turn_id==user.turn_id and not old.scripted_text:
                            old.interrupted=True;old.text=''
                    if reason=='safety_override':
                        controller.stage='urgent';controller.pending=None
                        controller.history_danger_unresolved=True
                        controller.current_safety_discussed=False
                        controller.end_after_response=False
                        controller.defer_collection_turns=0
                        controller.signals=list(dict.fromkeys([*controller.signals,user.message_id]))
                        controller.version+=1
                    message=next_comfort_message(comfort_index);comfort_index+=1
                    care=state.queue_speech(message,user,prefix='safety_')
                    state.queued_speech=None  # Wait for the cancel barrier or timer.
                    care.text=message
                    pending_comfort[user.turn_id]=care
                    await emit(dict(type='playback.clear',reason=reason))
                    await emit(care.public())
                    with suppress(Exception):await remote.send(json.dumps({'type':'response.cancel'}))
                    task=asyncio.create_task(delayed_comfort(user.turn_id))
                    safety_tasks.add(task);task.add_done_callback(safety_tasks.discard)
                    await persist(user)
                    saved=replace(care,final=True)
                    await persist(saved);care.recorded=saved.recorded
                    if reason=='safety_override':await update_policy()

                async def release_reply(key):
                    events=buffered.pop(key,[])
                    held_replies.discard(key)
                    for event,reply,public in events:
                        if not reply.interrupted:await deliver_reply(event,reply,public)

                async def deliver_reply(event,entry,public):
                    nonlocal closing_response,closing_announced,supplemented_turn
                    kind=event['type']
                    if public:
                        if public.get('text','').strip():silence.activity()
                        if public['type']=='transcript.final':
                            transport['last_final_role']=entry.role
                            transport['last_final_at']=time.monotonic()
                            await persist(entry)
                            version=controller.version;controller.observe(entry)
                            if entry.key.startswith('manual_scale_') and not entry.interrupted:
                                controller.manual_prompt_sid=None
                                controller.version+=1
                            monitor.observe(entry)
                            if version!=controller.version:await update_policy()
                        await emit(public)
                    if kind.startswith('response.output_') and entry and not entry.interrupted and controller.end_after_response and not closing_announced:
                        closing_response=closing_response or entry.message_id
                    if kind=='response.output_audio.delta' and entry and not entry.interrupted:
                        encoded=event.get('delta','')
                        pcm=base64.b64decode(encoded,validate=True)
                        if len(pcm)%2 or len(pcm)>256000:raise ValueError('invalid_provider_audio')
                        if pcm:silence.activity()
                        await emit(dict(type='audio.delta',message_id=entry.message_id,audio=encoded,rate=24000))
                        entry.audio_sent=bool(pcm) or entry.audio_sent
                    elif kind=='response.output_audio.done' and entry and not entry.interrupted:
                        user=state.users.get(state.active_user)
                        if (entry.audio_sent and user and user.final and user.turn_id==entry.turn_id
                                and not entry.scripted_text and supplemented_turn!=entry.turn_id
                                and state.queued_speech is None and not finishing.is_set()):
                            version=controller.version
                            question=controller.supplemental_question(entry,monitor.user_count)
                            if question:
                                supplemented_turn=entry.turn_id
                                state.queue_speech(question,entry)
                                await remote.send(json.dumps(
                                    {'type':'speech_text_buffer.commit','text':question},ensure_ascii=False))
                            if version!=controller.version:
                                await update_policy()
                        await emit(dict(type='audio.done',message_id=entry.message_id))
                        if controller.end_after_response and closing_response==entry.message_id:
                            closing_announced=True
                            await emit(dict(type='dialogue.finished'))
                            # Browser acknowledges finish after its queued audio
                            # drains. Closing the socket here truncates playback.
                            closing_response=None
                async for raw_event in remote:
                    event=upstream.decode_event(raw_event);kind=event['type']
                    transport['remote_events']+=1;transport['last_remote_event']=kind
                    transport['last_remote_event_at']=time.monotonic()
                    if session_end_code=='user_voice_finish':
                        if kind=='session.closed':break
                        continue
                    if kind=='session.updated' and pending_versions:
                        applied=pending_versions.pop(0)
                        RUNTIMES[uid]['applied_policy_version']=applied
                        await emit(dict(type='screening.policy_applied',version=applied))
                    if kind=='conversation.item.input_audio_transcription.started':
                        if state.live_safety is None:
                            await user_started_speaking()
                    if kind in ('conversation.item.input_audio_transcription.delta',
                                'conversation.item.input_audio_transcription.completed') and state.live_safety:
                        if not any((event.get(field) or '').strip() for field in ('text','delta','transcript')):
                            continue  # Silence in the next listening slot.
                    previous_response=state.active_response
                    entry,public=state.apply(event)
                    if public and entry and entry.role=='user' and public.get('text','').strip():
                        silence.activity()
                    if (public and entry.role=='user' and entry.text.strip() and state.safety_reply
                            and kind in ('conversation.item.input_audio_transcription.delta',
                                         'conversation.item.input_audio_transcription.completed')
                            and entry.turn_id!=state.safety_reply.turn_id and entry.key==state.active_user):
                        await user_started_speaking()
                    if entry and kind=='conversation.item.input_audio_transcription.started':
                        if sega_audio:sega_audio.start(entry)
                    if sega_audio and entry and kind=='conversation.item.input_audio_transcription.failed':
                        sega_audio.reset()
                    end_requested = bool(public and public['type']=='transcript.final'
                                         and entry.role=='user' and explicit_end_request(entry.text))
                    if entry and kind=='conversation.item.input_audio_transcription.completed' and entry.final:
                        if sega_audio and public and not end_requested:sega_audio.finish_turn(entry,state.responses)
                    if public and entry.role=='user':
                        if public['type']=='transcript.final':
                            transport['last_final_role']=entry.role
                            transport['last_final_at']=time.monotonic()
                            explicit_crisis=is_explicit_crisis_text(entry.text)
                            if not explicit_crisis:
                                await persist(entry)
                            if end_requested:
                                session_end_code='user_voice_finish'
                                await emit(public)
                                await emit(dict(type='playback.clear',reason='user_voice_finish'))
                                await emit(dict(type='dialogue.finished'))
                                finishing.set()
                                continue
                            version=controller.version;controller.observe(entry)
                            if explicit_crisis:
                                controller.stage='urgent';controller.pending=None
                                controller.end_after_response=False
                            monitor.observe(entry)
                            if version!=controller.version and not explicit_crisis:await update_policy()
                            if entry.role=='user' and controller.stage=='reviewing' and not review_tasks:
                                snapshot_hash=monitor.snapshot()['source_snapshot_hash']
                                task=asyncio.create_task(review_checkpoint(snapshot_hash,monitor.user_count))
                                review_tasks.add(task);task.add_done_callback(review_tasks.discard)
                        await emit(public)
                        if public['type']=='transcript.final':
                            if explicit_crisis:
                                await safety_override(entry,'safety_override')
                            else:
                                if is_crisis_context(entry.text):crisis_turns.add(entry.turn_id)
                                for key,events in list(buffered.items()):
                                    reply=events[0][1]
                                    if reply.turn_id!=entry.turn_id:continue
                                    if entry.turn_id not in crisis_turns:
                                        await release_reply(key)
                                    elif any(is_provider_refusal(part['text']) for _,_,part in events if part):
                                        await safety_override(entry,'safety_refusal_override')
                                        break
                                    elif reply.final and reply.text.strip():
                                        await release_reply(key)
                    if entry and entry.role=='assistant' and kind.startswith('response.output_'):
                        user=state.users.get(state.active_user)
                        if entry.turn_id in suppressed_turns and not entry.scripted_text:
                            entry.interrupted=True;entry.text=''
                            if kind=='response.output_audio.started':
                                state.active_response=entry.key
                            elif state.active_response==entry.key:
                                state.active_response=previous_response
                            if kind=='response.output_audio.done':await send_comfort(entry.turn_id)
                            continue
                        # Nothing from an unfinished ASR turn may escape before
                        # the user's final words determine the safety context.
                        waiting_user=bool(user and not user.final and user.turn_id==entry.turn_id)
                        guarded=entry.turn_id in crisis_turns and not entry.scripted_text
                        if not entry.scripted_text and (waiting_user or guarded):
                            held_replies.add(entry.key)
                            buffered.setdefault(entry.key,[]).append((event,entry,public))
                            if guarded and is_provider_refusal(entry.text):
                                await safety_override(user,'safety_refusal_override')
                            elif not waiting_user and entry.final and entry.text.strip():
                                await release_reply(entry.key)
                            continue
                        await deliver_reply(event,entry,public)
                    elif kind=='response.canceled':
                        # Cancellation acknowledges the request, not the end of
                        # default TTS. Its anonymous PCM can still be in flight.
                        await emit(dict(type='status',state='interrupted',message='已打断旧回复，可以继续说。'))
                    elif kind=='response.done':
                        user=state.users.get(state.active_user)
                        identifier=event.get('response_id') or (event.get('response') or {}).get('id')
                        ended=state.responses.get(state.aliases.get(identifier))
                        if state.live_safety and state.live_safety.turn_id in pending_comfort:
                            if ended is None or ended.turn_id==state.live_safety.turn_id:
                                await send_comfort(state.live_safety.turn_id)
                        elif user and user.turn_id in crisis_turns and any(
                                events[0][1].turn_id==user.turn_id for events in buffered.values()):
                            # The provider ended the reply without verifiable text.
                            await safety_override(user,'safety_refusal_override')
                            await send_comfort(user.turn_id)
                    elif kind=='session.closed':break
            async def receive_client():
                nonlocal client_closed,last_frame,mic_enabled,explicitly_muted,manual_scale_requested
                while True:
                    packet=await ws.receive()
                    if packet['type']=='websocket.disconnect':
                        client_closed=True
                        finishing.set();return
                    if packet.get('bytes') is not None:
                        if session_end_code=='user_voice_finish':continue
                        pcm=packet['bytes']
                        if len(pcm)!=640:raise ValueError('invalid_audio_frame')
                        if autosaving or explicitly_muted:continue
                        if not mic_enabled:
                            await remote.send(json.dumps({'type':'input_audio_unmute.commit'}));mic_enabled=True
                            silence.unmute()
                        last_frame=time.monotonic();transport['audio_frames']+=1
                        candidate,spoken=vad.observe(pcm)
                        if spoken:silence.activity()
                        if sega_audio:sega_audio.append(pcm,candidate)
                        await remote.send(json.dumps({'type':'input_audio_buffer.append','audio':base64.b64encode(pcm).decode('ascii')}))
                        continue
                    text=packet.get('text','')
                    if len(text)>2000:raise ValueError('invalid_control_frame')
                    command=json.loads(text)
                    if not isinstance(command,dict):raise ValueError('invalid_control_frame')
                    kind=command.get('type')
                    transport['last_client_command']=kind
                    if kind=='finish':
                        finishing.set();return
                    if kind=='screening.action':
                        action=command.get('action')
                        if action not in ('decline','pause'):raise ValueError('invalid_screening_action')
                        line=Utterance('screening_action_'+__import__('uuid').uuid4().hex,'user','screening_control',
                            text={'decline':'我不想继续信息采集。','pause':'我想先暂停信息采集。'}[action],final=True,occurred_at=utc_now())
                        await persist(line);await emit(line.public(True))
                        controller.action(action)
                        await update_policy();continue
                    if kind=='interrupt':await interrupt('manual')
                    elif kind=='trigger_scale':
                        if autosaving or finishing.is_set() or manual_scale_requested:continue
                        if not controller.enabled or controller.demo_mode:
                            await emit(dict(type='records.error',in_place=True,manual_scale=True,
                                            message='当前模式未启用 PHQ-9 采集。'))
                            continue
                        manual_scale_requested=True
                        save_requested.set()
                    elif kind=='checkpoint':
                        if not autosaving:save_requested.set()
                    elif kind in ('mute','unmute'):
                        requested=kind=='unmute'
                        explicitly_muted=not requested
                        if requested==mic_enabled:continue
                        mic_enabled=requested;last_frame=time.monotonic()
                        if mic_enabled:silence.unmute()
                        else:
                            silence.mute()
                            vad.window.clear()
                        if not autosaving:
                            await remote.send(json.dumps({'type':'input_audio_mute.commit' if kind=='mute' else 'input_audio_unmute.commit'}))
                    elif kind=='commit':await remote.send(json.dumps({'type':'input_audio_buffer.commit'}))
                    elif kind=='playback':
                        # Client scheduling is visible live. Saved immutable text
                        # remains unknown unless interruption was already known.
                        if command.get('state') in ('playing','completed','interrupted'):
                            message_id=str(command.get('message_id',''))[:100]
                            if mic_enabled and command['state'] in ('playing','completed'):silence.activity()
                            if sega_audio and command['state']=='completed' and any(
                                    reply.message_id==message_id and reply.done and not reply.interrupted
                                    for reply in state.responses.values()):
                                sega_audio.played.add(message_id)
                            await emit(dict(type='playback.status',state=command['state'],message_id=message_id))
                    elif kind not in ('interrupt','mute','unmute','commit','trigger_scale'):
                        raise ValueError('unsupported_voice_command')
            def gate_allowed():
                return (controller.enabled and not controller.demo_mode and not controller.triggered
                        and controller.stage=='companionship' and not controller.needs_current_safety_check
                        and not controller.end_after_response)

            async def checkpoint_analysis(sid):
                nonlocal staged_pairs
                # Keep the browser informed if the final sentiment calls are slow.
                check=asyncio.create_task(asyncio.to_thread(negative_emotion.evaluate_checkpoint_gate,uid,sid))
                completed,_=await asyncio.wait([check],timeout=.6)
                if not completed:
                    await emit(dict(type='save.progress',percent=75,message='正在核对情绪记录…'))
                outcome=await check
                if outcome not in ('pending','running','awaiting_sentiment'):
                    return None
                await emit(dict(type='save.progress',percent=15,message='对话已保存，正在核对情绪记录'))
                last_phase='awaiting_sentiment'
                fallback=None
                touch=time.monotonic()
                pending_since=touch
                deadline=touch+35*60
                while not finishing.is_set() and time.monotonic()<deadline:
                    info=await asyncio.to_thread(sega.session_status,uid,sid)
                    status=info['automatic_status']
                    if status not in ('awaiting_sentiment','pending','running'):
                        if status in ('succeeded','failed','expired','source_changed') and sega_audio:
                            # Do not stage consumed audio again on close or reconnect.
                            sega_audio.pairs.clear()
                            staged_pairs=()
                        if status=='succeeded' and gate_allowed():
                            plan,background=await asyncio.to_thread(checkpoint_plan,uid,test_data())
                            if plan and plan.get('needs_collection') and gate_allowed():
                                restore(controller,plan)
                                controller.care_background=background
                                controller.version+=1
                                continue_open_plan(controller,sid,plan)
                                monitor.started_with_task=controller.triggered
                                if not receiver.done():
                                    await update_policy()
                        return info['phase_message']
                    # With a dedicated worker the lease is normally held by
                    # the first poll. A standalone bridge can claim only its own job.
                    if status=='pending' and time.monotonic()-pending_since>=2 and fallback is None:
                        fallback=asyncio.create_task(asyncio.to_thread(sega_live.step,session_id=sid))
                        BACKGROUND_TASKS.add(fallback)
                        fallback.add_done_callback(BACKGROUND_TASKS.discard)
                    if fallback and fallback.done():
                        fallback.result()
                        fallback=None
                        pending_since=time.monotonic()
                    if info['phase']!=last_phase:
                        last_phase=info['phase']
                        await emit(dict(type='save.progress',percent=info['progress_pct'],message=info['phase_message']))
                    if review_lease and time.monotonic()-touch>=10:
                        await asyncio.to_thread(touch_live_call,uid,test_data(),recorder.external)
                        touch=time.monotonic()
                    await asyncio.sleep(.35)
                return '分析仍在后台进行，对话已保存'

            async def autosave(reason, *, trigger_scale=False):
                nonlocal autosaving,last_frame,reconnect_required,saved_gate_revision,mic_enabled,explicitly_muted
                revision=silence.revision
                start=time.monotonic()
                try:
                    await emit(dict(type='status',state=reason,in_place=True,message='正在自动保存对话记录…'))
                    if trigger_scale:
                        explicitly_muted=False
                        mic_enabled=True
                        silence.unmute()
                    if mic_enabled:
                        try:
                            await remote.send(json.dumps({'type':'input_audio_mute.commit'}))
                            if trigger_scale:
                                # The greeting or a scheduled safety reply can still
                                # be in flight before the first browser audio frame.
                                await interrupt('manual')
                        except (ConnectionClosed,upstream.VoiceServiceError,OSError):
                            reconnect_required=True
                    await asyncio.sleep(.12)
                    await emit(dict(type='save.progress',percent=20,message='整理本段语音'))
                    await asyncio.sleep(.3)
                    await emit(dict(type='save.progress',percent=65,message='同步对话记录'))
                    result=await asyncio.to_thread(recorder.sync_partial,3.5)
                    activate=trigger_scale and result['type']=='records.saved' and not finishing.is_set()
                    if activate:
                        await emit(dict(type='save.progress',percent=85,message='正在准备量表问答…'))
                    async with policy_update_lock:
                        if activate:
                            if not controller.has_open_phq() and controller.stage not in ('complete','declined'):
                                saved=await asyncio.to_thread(read_plan,uid,test_data())
                                if (saved and saved['needs_collection'] and 'PHQ-9' in saved['target_scales']
                                        and saved['status'] not in ('complete','declined') and not controller.has_open_phq()
                                        and controller.stage not in ('complete','declined')):
                                    if controller.stage=='urgent':
                                        controller.history_danger_unresolved=True
                                        controller.current_safety_discussed=False
                                    restore(controller,saved)
                            user_ids=[m['message_id'] for m in (previous or {}).get('messages',[])
                                      if m['role']=='user' and m['final']]
                            user_ids.extend(u.message_id for u in state.users.values() if u.final and u.text.strip())
                            controller.request_manual_scale(result['recording_session_id'],user_ids,utc_now())
                            monitor.started_with_task=True
                        await save_stream_data(result,deepcopy(controller),deepcopy(sega_audio))
                    message='自动保存完成'
                    if activate:
                        message='自动保存完成，开始推送量表'
                        if not receiver.done() and not reconnect_required:
                            try:await update_policy()
                            except (ConnectionClosed,upstream.VoiceServiceError,OSError):
                                reconnect_required=True
                    elif not trigger_scale and result['type']=='records.saved' and gate_allowed():
                        try:
                            message=await checkpoint_analysis(result['recording_session_id']) or message
                            saved_gate_revision=revision
                        except (ConnectionClosed,upstream.VoiceServiceError,OSError):
                            reconnect_required=True
                        except Exception as exc:
                            logger.warning('voice_open_gate_deferred error_type=%s',type(exc).__name__)
                            message='对话已保存，分析稍后继续'
                    await asyncio.sleep(max(0,.95-(time.monotonic()-start)))
                    if receiver.done() or deadline.done():
                        reconnect_required=True
                    if mic_enabled and not finishing.is_set() and not reconnect_required:
                        try:await remote.send(json.dumps({'type':'input_audio_unmute.commit'}))
                        except (ConnectionClosed,upstream.VoiceServiceError,OSError):
                            reconnect_required=True
                    if receiver.done():reconnect_required=True
                    if result['type']=='records.saved':
                        silence.saved(revision)
                        if reconnect_required and not trigger_scale:message='分析完成，正在恢复语音连接…'
                        await emit(dict(type='save.progress',percent=100,message=message))
                    else:
                        silence.mute()
                        silence.elapsed=0
                        if mic_enabled:silence.unmute()
                    receipt={**result,'in_place':True,'dirty':silence.dirty,'reconnect':reconnect_required}
                    if trigger_scale:receipt['manual_scale']=True
                    await emit(receipt)
                    if activate and not reconnect_required:
                        try:await speak_manual_question()
                        except (ConnectionClosed,upstream.VoiceServiceError,OSError):
                            reconnect_required=True
                            await emit({**receipt,'reconnect':True})
                    if reconnect_required:finishing.set()
                except Exception as exc:
                    logger.warning('voice_checkpoint_deferred error_type=%s',type(exc).__name__)
                    silence.mute()
                    silence.elapsed=0
                    if mic_enabled:
                        silence.unmute()
                        with suppress(Exception):await remote.send(json.dumps({'type':'input_audio_unmute.commit'}))
                    await emit(dict(type='records.pending',in_place=True,message='自动保存尚未确认，请稍后重试。'))
                finally:
                    vad.window.clear()
                    last_frame=time.monotonic()
                    autosaving=False

            async def capture_guard():
                nonlocal mic_enabled,session_end_code,saving_task,manual_scale_requested,autosaving
                lease_touch=time.monotonic()
                while True:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(save_requested.wait(),.2)
                    if review_lease and time.monotonic()-lease_touch>10:
                        await asyncio.to_thread(touch_live_call,uid,test_data(),recorder.external)
                        lease_touch=time.monotonic()
                    if mic_enabled and not manual_scale_requested and not finishing.is_set() and time.monotonic()-last_frame>6:
                        await remote.send(json.dumps({'type':'input_audio_mute.commit'}));mic_enabled=False
                        if sega_audio:sega_audio.reset()
                        transport['capture_gap_count']=transport.get('capture_gap_count',0)+1
                        session_end_code='capture_gap'
                        finishing.set()
                        await emit(dict(type='status',state='saving',message='收音中断，正在自动保存对话记录…'))
                        return
                    elif not finishing.is_set() and (save_requested.is_set() or silence.due()):
                        reason='checkpoint' if save_requested.is_set() else 'silence_timeout'
                        trigger_scale=manual_scale_requested
                        if trigger_scale:reason='manual_scale_trigger'
                        manual_scale_requested=False
                        save_requested.clear()
                        autosaving=True
                        saving_task=asyncio.create_task(autosave(reason,trigger_scale=trigger_scale))
                        await asyncio.shield(saving_task)
            receiver=asyncio.create_task(receive_remote())
            client=asyncio.create_task(receive_client())
            deadline=asyncio.create_task(asyncio.sleep(cfg.session_seconds))
            control=asyncio.create_task(receive_control())
            detector=asyncio.create_task(monitor.run())
            guard=asyncio.create_task(capture_guard())
            finish_signal=asyncio.create_task(finishing.wait())
            tasks=(receiver,client,deadline,control,detector,guard,finish_signal)
            try:
                done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
                if saving_task and not saving_task.done() and (receiver in done or deadline in done):
                    # An idle upstream is disposable. Keep the client and the
                    # checkpoint alive until the browser gets the reconnect receipt.
                    reconnect_required=True
                    await asyncio.shield(saving_task)
                for task in done:
                    if task is receiver and reconnect_required:continue
                    if task is not deadline and not task.cancelled() and task.exception():raise task.exception()
                if not reconnect_required and deadline in done:
                    await emit(dict(type='status',state='time_limit',message='已到单次语音连接时限，正在暂存对话。'))
                elif not reconnect_required and finishing.is_set() and not client_closed:
                    await emit(dict(type='status',state='saving',message='正在自动保存对话记录…'))
                if not receiver.done() and not reconnect_required:
                    if state.active_user and not state.users[state.active_user].final:
                        await remote.send(json.dumps({'type':'input_audio_buffer.commit'}))
                    await remote.send(json.dumps({'type':'input_audio_mute.commit'}))
                    # A small drain retains final ASR/text already in flight.
                    if session_end_code!='user_voice_finish':await asyncio.sleep(.6)
                    await remote.send(json.dumps({'type':'session.close'}))
                    with suppress(TimeoutError):await asyncio.wait_for(asyncio.shield(receiver),2)
            finally:
                for task in (*tasks,*review_tasks,*safety_tasks):task.cancel()
                await asyncio.gather(*tasks,*review_tasks,*safety_tasks,return_exceptions=True)
                if saving_task:
                    await asyncio.gather(saving_task,return_exceptions=True)
                if checkpoint_uploads:
                    await asyncio.gather(*checkpoint_uploads,return_exceptions=True)
    except RecordError:
        session_end_code='authentication_required'
        await emit(dict(type='error',code='authentication_required',message='登录已失效，请重新登录。'))
    except (ValidationError,ValueError,TypeError,KeyError):
        session_end_code='voice_protocol_invalid'
        await emit(dict(type='error',code='voice_protocol_invalid',message='语音数据格式不正确，请重新开始。'))
    except upstream.VoiceServiceError as exc:
        session_end_code=exc.code
        await emit(dict(type='error',code=exc.code,provider_code=exc.provider_code,message='语音服务暂时无法继续，已保存的文字将保留，可稍后重试。'))
    except (TimeoutError,WebSocketDisconnect):
        session_end_code='timeout_or_disconnect'
    except Exception:
        # No raw exception or provider payload can expose credentials/text.
        session_end_code='voice_session_failed'
        await emit(dict(type='error',code='voice_session_failed',message='本次语音连接已结束，正在尝试保存已有文字。'))
    finally:
        transport=controller.transport_diagnostics
        command=transport.get('last_client_command')
        if command not in ('finish','checkpoint','trigger_scale','screening.action','interrupt','mute','unmute','commit','playback'):
            command=None
        logger.info('voice_session_closed outcome=%s stage=%s audio_frames=%s remote_events=%s '
                    'last_remote_event=%s capture_gap_count=%s last_client_command=%s detector_error=%s',
                    session_end_code,controller.stage,transport.get('audio_frames',0),
                    transport.get('remote_events',0),transport.get('last_remote_event'),
                    transport.get('capture_gap_count',0),command,
                    RUNTIMES.get(uid,{}).get('monitor').last_error_code
                    if uid and RUNTIMES.get(uid,{}).get('monitor') else None)
        async def finalize_recording():
            final_result=None
            try:
                if checkpoint:await checkpoint.close()
                if recorder:
                    try:
                        for care in state.responses.values():
                            if not care.scripted_text and (care.turn_id in suppressed_turns or care.key in held_replies):
                                care.interrupted=True;care.text=''
                            if care.key.startswith('safety_') and care.text.strip() and not care.final:
                                care.final=True
                                await emit(care.public(True))
                        for entry in state.unfinished():
                            if entry.role=='assistant':entry.interrupted=not entry.done
                            await persist(entry)
                        save = recorder.finish if controller.demo_mode else recorder.pause
                        result=await asyncio.to_thread(save)
                        try:await save_stream_data(result,controller,sega_audio)
                        except Exception:await emit(dict(type='screening.result_failed',message='对话文字已保存，辅助采集结果未能确认保存，后续需从原话重新核实。'))
                        if (result['type']=='records.saved' and not controller.demo_mode and controller.enabled
                                and not controller.triggered and controller.stage=='companionship'
                                and not controller.needs_current_safety_check and uid not in FINALIZING
                                and not reconnect_required and silence and saved_gate_revision!=silence.revision):
                            try:
                                await asyncio.to_thread(negative_emotion.schedule_open_gate,uid,result['recording_session_id'])
                            except Exception as exc:
                                logger.warning('voice_navigation_gate_deferred error_type=%s',type(exc).__name__)
                        if not reconnect_required:final_result=result
                    except Exception:
                        await emit(dict(type='records.error',pending=None,message='部分文字未能确认保存，请保留本页内容并联系项目维护人员。'))
            finally:
                try:
                    if review_lease and recorder:
                        cleanup=asyncio.create_task(asyncio.to_thread(end_live_call,uid,test_data(),recorder.external))
                        BACKGROUND_TASKS.add(cleanup);cleanup.add_done_callback(BACKGROUND_TASKS.discard)
                        with suppress(Exception):await asyncio.shield(cleanup)
                finally:
                    # Cancellation during final storage or lease cleanup must never
                    # leave the account permanently marked as an active call.
                    if reserved:
                        ACTIVE.discard(uid)
                        RUNTIMES.pop(uid, None)
                        STREAM_STOPS.pop(uid, None)
            # A saved receipt also guarantees that a new call can start immediately.
            if final_result is not None:await emit(final_result)
            with suppress(RuntimeError,WebSocketDisconnect):await ws.close()
        finalizer=asyncio.create_task(finalize_recording())
        BACKGROUND_TASKS.add(finalizer);finalizer.add_done_callback(BACKGROUND_TASKS.discard)
        await asyncio.shield(finalizer)

def install(app):
    app.include_router(router)
