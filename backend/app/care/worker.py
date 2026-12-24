"""Separate persistent worker. Network/model inference occurs outside SQLite writes."""
import argparse
import os
import logging
import threading
import uuid
from sqlalchemy import or_,and_,func,exists
from ..robot_records import RecordMessage,RecordSession,transaction,now
from .models import AnalysisJob,AnalysisResult,SupportPolicy,InputRevision
from .service import enqueue,current,later
from .settings import engine_configuration

logger=logging.getLogger(__name__)

def report_analysis_progress(uid, sid, sega_percent):
    # Count unqueued inputs too. A cleared queue, a stale revision or a result
    # from another engine must not make the report appear ready.
    _, _, config = engine_configuration()
    with transaction(False) as db:
        rows = db.query(AnalysisJob.state, AnalysisResult.id).select_from(RecordMessage).join(
            RecordSession, RecordSession.id == RecordMessage.recording_session_id
        ).outerjoin(InputRevision, InputRevision.record_id == RecordMessage.id).outerjoin(
            AnalysisJob, and_(
                AnalysisJob.owner == uid, AnalysisJob.session_id == sid,
                AnalysisJob.record_id == RecordMessage.id,
                AnalysisJob.input_revision == func.coalesce(InputRevision.revision, 0),
                AnalysisJob.engine_kind == config['engine_kind'],
                AnalysisJob.engine_version == config['engine_version'],
                AnalysisJob.config_version == config['config_version'],
            )
        ).outerjoin(AnalysisResult, AnalysisResult.job_id == AnalysisJob.id).filter(
            RecordSession.id == sid, RecordSession.user_id == uid, RecordSession.state == 'closed',
            RecordMessage.role == 'user', RecordMessage.text_status == 'completed',
            func.length(func.trim(RecordMessage.content)) > 0,
        ).all()
    total = len(rows)
    completed = sum(state == 'succeeded' and result is not None for state, result in rows)
    failed = sum(state == 'failed' for state, _ in rows)
    pending = total - completed - failed
    details = dict(analysis_total=total, analysis_pending=pending, analysis_failed=failed)
    if sega_percent == 100 and pending:
        details.update(phase='report_sentiment', progress_pct=85 + 14 * (completed + failed) // total,
                       phase_message=f'正在整理情绪变化趋势（{completed + failed}/{total}）')
    elif sega_percent == 100 and failed:
        details.update(phase='report_partial', progress_pct=99,
                       phase_message='部分发言分析未完成，可先查看已有报告。')
    return details


class Worker:
    def __init__(self,*,clock=now,analyzer=None):
        self.refresh_configuration()
        self.clock=clock
        self.analyzer=analyzer

    def refresh_configuration(self):
        self.active,self.core,self.config=engine_configuration()

    def scan(self,limit=100,*,session_id=None):
        self.refresh_configuration()
        if limit<=0:return 0
        # Read candidate IDs first. An idle poll must not acquire the global
        # writer lock, and corrected inputs/config reactivation remain eligible.
        with transaction(False) as db:
            present=exists().where(
                AnalysisJob.record_id==RecordMessage.id,
                AnalysisJob.owner==RecordSession.user_id,
                AnalysisJob.input_revision==func.coalesce(InputRevision.revision,0),
                AnalysisJob.engine_kind==self.config['engine_kind'],
                AnalysisJob.engine_version==self.config['engine_version'],
                AnalysisJob.config_version==self.config['config_version'],
                AnalysisJob.state!='invalidated').correlate(RecordMessage,RecordSession,InputRevision)
            query=db.query(RecordMessage.id).join(RecordSession,RecordSession.id==RecordMessage.recording_session_id).outerjoin(
                InputRevision,InputRevision.record_id==RecordMessage.id).filter(
                RecordSession.state!='deleted',RecordMessage.role=='user',RecordMessage.text_status=='completed',
                func.length(func.trim(RecordMessage.content))>0,~present)
            if session_id is not None:query=query.filter(RecordSession.id==session_id)
            ids=[rid for rid, in query.order_by(RecordMessage.id).limit(limit).all()]
        if not ids:return 0
        with transaction(True) as db:
            rows=db.query(RecordMessage,RecordSession.user_id).join(RecordSession,RecordSession.id==RecordMessage.recording_session_id).filter(
                RecordMessage.id.in_(ids),RecordSession.state!='deleted',RecordMessage.role=='user',
                RecordMessage.text_status=='completed').order_by(RecordMessage.id).all()
            created=0
            for row,owner in rows:
                if not row.content.strip():continue
                _,duplicate=enqueue(db,row,owner,(self.active,self.core,self.config))
                created+=not duplicate
            return created

    def claim(self):
        self.refresh_configuration()
        stamp=self.clock()
        with transaction(False) as db:
            ready=db.query(AnalysisJob.id).filter_by(engine_kind=self.config['engine_kind'],engine_version=self.config['engine_version'],config_version=self.config['config_version']).filter(or_(
                AnalysisJob.state=='pending',and_(AnalysisJob.state=='retry_wait',AnalysisJob.next_retry_at<=stamp),
                and_(AnalysisJob.state=='running',AnalysisJob.lease_until<=stamp))).first()
        if ready is None:return None
        with transaction(True) as db:
            jobs=db.query(AnalysisJob).filter_by(engine_kind=self.config['engine_kind'],engine_version=self.config['engine_version'],config_version=self.config['config_version']).filter(or_(
                AnalysisJob.state=='pending',and_(AnalysisJob.state=='retry_wait',AnalysisJob.next_retry_at<=stamp),
                and_(AnalysisJob.state=='running',AnalysisJob.lease_until<=stamp))).order_by(AnalysisJob.id).all()
            for job in jobs:
                if not current(db,job):
                    job.state='invalidated'
                    job.input_snapshot=None
                    job.execution_token=None
                    job.lease_until=None
                    job.next_retry_at=None
                    db.query(SupportPolicy).filter_by(job_id=job.id).update({'is_current':0})
                    continue
                if job.attempt>=self.active.max_attempts:
                    job.state='failed'
                    job.error_code='attempt_limit_reached'
                    job.input_snapshot=None
                    job.next_retry_at=None
                    job.execution_token=None
                    job.lease_until=None
                    continue
                job.state='running'
                job.attempt+=1
                job.execution_token=uuid.uuid4().hex
                job.lease_until=later(self.active.lease_seconds,stamp)
                job.error_code=None
                return dict(job_id=job.id,token=job.execution_token,text=job.input_snapshot)
        return None

    def finish(self,claim,result=None,error=None):
        from care_core import safety
        stamp=self.clock()
        with transaction(True) as db:
            job=db.get(AnalysisJob,claim['job_id'])
            if job is None or job.state!='running' or job.execution_token!=claim['token'] or job.lease_until<=stamp or not current(db,job):
                return False
            policy_data=None
            if error is None:
                job.state='succeeded'
                job.next_retry_at=None
                data={key:result.get(key) for key in ('classification_status','emotion_label','emotion_tags','safety_signal','matched_rule_ids','reason_code')}
                policy_data=result.get('support')
                previous=db.query(AnalysisResult).filter_by(job_id=job.id).first()
                if previous:
                    previous.data=data
                else:
                    db.add(AnalysisResult(job_id=job.id,data=data))
                job.analyzed_at=stamp
            else:
                job.error_code=error.code
                job.state='retry_wait' if error.retryable and job.attempt<self.active.max_attempts else 'failed'
                job.next_retry_at=later(self.active.retry_seconds*2**(job.attempt-1),stamp) if job.state=='retry_wait' else None
                safe=error.safety_result or safety(claim['text'])
                policy_data=safe.get('support')
                data=dict(classification_status='failed',emotion_label=None,emotion_tags=[],
                          safety_signal=safe['safety_signal'],matched_rule_ids=safe['matched_rule_ids'],reason_code=error.code)
                previous=db.query(AnalysisResult).filter_by(job_id=job.id).first()
                if previous:
                    previous.data=data
                else:
                    db.add(AnalysisResult(job_id=job.id,data=data))
            if policy_data:
                old=db.query(SupportPolicy).filter_by(job_id=job.id).first()
                if old:
                    old.data=policy_data
                    old.expires_at=later(self.active.policy_lifetime,stamp)
                    old.is_current=1
                else:
                    db.add(SupportPolicy(job_id=job.id,owner=job.owner,session_id=job.session_id,record_id=job.record_id,
                        data=policy_data,expires_at=later(self.active.policy_lifetime,stamp),is_current=1))
            job.execution_token=None
            job.lease_until=None
            if job.state in ('succeeded','failed'):
                job.input_snapshot=None
        return True

    def step(self):
        from care_core import analyze,CoreAnalysisError,safety
        claim=self.claim()
        if claim is None:
            return False
        try:
            analyzer=self.analyzer or analyze
            if self.analyzer is None and self.active.engine=='doubao_realtime':
                from .sentiment import analyze as analyzer
            result=analyzer(claim['text'],self.active.engine,settings=self.core)
        except CoreAnalysisError as error:
            self.finish(claim,error=error)
        except Exception:
            self.finish(claim,error=CoreAnalysisError('analysis_execution_error',retryable=False,safety_result=safety(claim['text'])))
        else:
            # Storage failures are retried by the outer loop, rather than being
            # mislabeled as permanent model failures. The lease fences results.
            self.finish(claim,result=result)
        return True


def run_worker(stop,worker,*,once=False):
    delay=2
    while not stop.is_set():
        try:
            worker.scan()
            if once:
                processed=0
                while worker.step():processed+=1
                from ..voice.demo_reconciliation import scan as reconcile_demo
                from ..voice.after_call import ReviewWorker
                from ..voice.sega_live import step as step_sega
                reconcile_demo()
                reviews=ReviewWorker();reviews.scan()
                while reviews.step():pass
                while step_sega():pass
                print('{"analysis_worker":"completed","processed":'+str(processed)+'}')
                return
            processed=worker.step()
        except Exception as error:
            if once:raise
            # No raw exception/SQL/source text in logs. logging adds timestamps.
            logger.warning('analysis_worker_retry error_type=%s backoff_seconds=%s',type(error).__name__,delay)
            stop.wait(delay);delay=min(30,delay*2)
            continue
        delay=2
        if not processed:stop.wait(worker.active.poll_seconds)


def main():
    from ..deployment import require_compute
    require_compute()
    parser=argparse.ArgumentParser()
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--instance-id',default=None)
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s')
    stop=threading.Event()
    # Import/startup also tolerates a tunnel that has not recovered yet.
    from sqlalchemy.exc import SQLAlchemyError
    delay=2
    while not stop.is_set():
        try:
            from ..main import app
            worker=Worker()
            break
        except (SQLAlchemyError,OSError) as error:
            if args.once:raise
            logger.warning('analysis_worker_startup_retry error_type=%s backoff_seconds=%s',type(error).__name__,delay)
            stop.wait(delay);delay=min(30,delay*2)
    else:return
    from ..voice.after_call import ReviewWorker,run as run_reviews
    from ..voice.sega_live import run as run_sega, step as step_sega
    review_thread=None
    sega_thread=None
    if not args.once:
        review_thread=threading.Thread(target=run_reviews,args=(stop,),daemon=True,name='after-call-review')
        review_thread.start()
        sega_thread=threading.Thread(target=run_sega,args=(stop,),daemon=True,name='sega-voice')
        sega_thread.start()
    try:
        run_worker(stop,worker,once=args.once)
    except KeyboardInterrupt:
        stop.set()
    finally:
        stop.set()
        if review_thread:review_thread.join(timeout=1)
        if sega_thread:sega_thread.join(timeout=1)

if __name__=='__main__':
    main()
