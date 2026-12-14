"""Write-lock boundaries for polling and voice startup; all sessions are isolated fixtures."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app import robot_records
from app.care.models import InputRevision
from app.care.service import effective, effective_map, later
from app.database import SessionLocal, engine
from app.robot_records import RecordMessage, now
from app.voice import after_call, collection_plan, demo_reconciliation, sega_live
from app.voice.after_call import AfterCallReview, ReviewWorker
from test_after_call import call
from test_scale_reports import legacy_call, setup_controller


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.setenv('ROBOT_CARE_GUIDED_SCREENING_ENABLED', 'true')
    monkeypatch.setenv('ROBOT_CARE_CONCERN_REVIEW_MODE', 'post_session')
    monkeypatch.setenv('ROBOT_CARE_PURCHASE_NOTICE_VERSION', 'lock-tests')
    monkeypatch.setenv('ROBOT_CARE_COLLECTION_DEMO', 'false')


def observe_transactions(monkeypatch, module, *, before_write=None):
    actual = module.transaction
    modes = []

    @contextmanager
    def observe(write=False):
        modes.append(write)
        if write and before_write:
            before_write()
        with actual(write) as db:
            yield db

    monkeypatch.setattr(module, 'transaction', observe)
    return modes


def assert_only_reads(modes):
    assert modes and not any(modes), modes


def test_postgresql_writer_sets_idle_timeout_before_advisory_lock(monkeypatch):
    commands = []

    class Database:
        bind = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def execute(self, statement):
            commands.append(str(statement))

        def commit(self):
            commands.append('commit')

        def rollback(self):
            commands.append('rollback')

    monkeypatch.setattr(robot_records, 'SessionLocal', Database)
    with robot_records.transaction(True):
        commands.append('body')
    assert commands == ["SET LOCAL lock_timeout = '5s'",
                        "SET LOCAL idle_in_transaction_session_timeout = '30s'",
                        'SELECT pg_advisory_xact_lock(783241908)', 'body', 'commit']


@pytest.mark.skipif(engine.dialect.name != 'postgresql', reason='requires PostgreSQL')
def test_postgresql_writer_idle_timeout_is_transaction_local():
    from sqlalchemy import text

    with robot_records.transaction(True) as db:
        assert db.execute(text('SHOW idle_in_transaction_session_timeout')).scalar_one() == '30s'


def test_effective_map_matches_single_with_bounded_query_count(actors):
    actor, _ = actors
    sid, ids = call(actor, 'batch', ['original A', 'original B', 'original C','original D'])
    for index, revision in [(0,0), (0,1), (1,0)]:
        result = actor.request('POST', f'/api/robot-insights/messages/{ids[index]}/corrections', json={
            'request_id':f'edit-{index}-{revision}', 'base_revision':revision, 'content':f'edited-{index}-{revision}'})
        assert result.status_code == 201
    with SessionLocal() as db:
        # The scalar API preserves the revision and falls back to original text
        # if a legacy revision marker has no matching correction row.
        db.add(InputRevision(record_id=ids[3], owner=actor.uid, session_id=sid, revision=3))
        db.commit()
        rows = db.query(RecordMessage).filter_by(recording_session_id=sid).order_by(RecordMessage.id).all()
        expected = {row.id:effective(db,row) for row in rows}
        conn = db.connection()
        statements = []
        event.listen(conn, 'before_cursor_execute', lambda *args: statements.append(args[2]))
        assert effective_map(db, []) == {} and not statements
        assert effective_map(db, [rows[2]]) == {ids[2]:expected[ids[2]]} and len(statements)==1
        statements.clear()
        assert effective_map(db, [*rows, rows[0]]) == expected
        assert len(statements)==2
        assert expected[ids[0]]['input_revision']==2 and expected[ids[0]]['effective_content']=='edited-0-1'
        assert expected[ids[3]]['corrected_at'] is None


def test_after_call_unchanged_snapshots_and_ineligible_claims_do_not_lock(actors, monkeypatch):
    actor, _ = actors
    stamp=now();worker=ReviewWorker(clock=lambda:stamp)
    sid,_=call(actor, 'lock-idle', ['one','two'])
    assert worker.scan()==1
    modes=observe_transactions(monkeypatch, after_call)
    assert worker.scan()==0
    for state in ('retry_wait','running','succeeded'):
        with SessionLocal() as db:
            row=db.get(AfterCallReview,sid);row.state=state
            row.next_retry_at=row.lease_until=later(60,stamp);db.commit()
        assert worker.claim() is None
    with SessionLocal() as db:
        db.get(AfterCallReview,sid).state='pending';db.commit()
    call(actor,'other-live-call',['talking'],close=False)
    assert worker.claim() is None
    assert_only_reads(modes)


def test_after_call_claim_rechecks_lease_with_writer_lock(actors, monkeypatch):
    actor,_=actors;sid,_=call(actor,'competing-claim',['one','two'])
    worker=ReviewWorker();assert worker.scan()==1
    def another_claim():
        with SessionLocal() as db:
            row=db.get(AfterCallReview,sid);row.state='running';row.lease_until=later(60)
            row.attempt=1;row.execution_token='other-worker';db.commit()
    modes=observe_transactions(monkeypatch, after_call, before_write=another_claim)
    assert worker.claim() is None and modes.count(True)==1
    with SessionLocal() as db:assert db.get(AfterCallReview,sid).execution_token=='other-worker'


def test_review_scan_does_not_reset_a_concurrently_created_review(actors, monkeypatch):
    actor, _ = actors
    sid, _ = call(actor, 'scan-race', ['one', 'two'])
    def another_scan_and_claim():
        with SessionLocal() as db:
            target = db.get(robot_records.RecordSession, sid)
            data, refs = after_call.snapshot(db, target)
            db.add(AfterCallReview(session_id=sid, owner=actor.uid, state='running', attempt=1,
                                   input_hash=data['source_snapshot_hash'], source_refs=refs,
                                   execution_token='winner', lease_until=later(60), updated_at=now()))
            db.commit()
    modes = observe_transactions(monkeypatch, after_call, before_write=another_scan_and_claim)
    assert ReviewWorker().scan()==0 and True in modes
    with SessionLocal() as db:
        row = db.get(AfterCallReview, sid)
        assert (row.state, row.attempt, row.execution_token)==('running', 1, 'winner')


def test_claim_invalidates_orphaned_review_for_tombstone(actors):
    actor, _ = actors
    sid, _ = call(actor, 'legacy-review', ['one','two'])
    worker = ReviewWorker()
    assert worker.scan()==1
    with SessionLocal() as db:
        target=db.get(robot_records.RecordSession,sid)
        target.state, target.is_test = 'deleted', None
        db.commit()
    assert worker.claim() is None
    with SessionLocal() as db:
        assert db.get(AfterCallReview,sid).state=='invalidated'


def test_reconciliation_bootstrap_hash_and_legacy_repair_only_write_when_needed(actors,monkeypatch):
    actor,_=actors
    controller=setup_controller();controller.stage='declined'
    collection_plan.store_plan(actor.uid,True,controller)
    sid=legacy_call(actor,controller,[('user','可以的，我现在有点不想聊天了，我们下次再聊吧。')],old=True)
    modes=observe_transactions(monkeypatch,demo_reconciliation)
    assert demo_reconciliation.scan()==0 and True in modes
    pk=collection_plan.key(actor.uid,True)
    with SessionLocal() as db:
        row=db.get(collection_plan.CollectionPlan,pk)
        assert row.payload['stop_reason']=='legacy_call_end'
        job=db.query(demo_reconciliation.DemoAnswerReview).one()
        signature=job.input_hash
        assert signature
        row.payload={**row.payload,'status':'declined','stop_reason':None};db.commit()
    # A matching signature does not exempt a pending legacy plan repair.
    modes.clear();assert demo_reconciliation.scan()==0 and True in modes
    with SessionLocal() as db:
        assert db.get(collection_plan.CollectionPlan,pk).payload['stop_reason']=='legacy_call_end'
        assert db.query(demo_reconciliation.DemoAnswerReview).one().input_hash==signature
    modes.clear();assert demo_reconciliation.scan()==0;assert_only_reads(modes)
    rid=actor.messages(sid).json()['items'][0]['record_id']
    assert actor.request('POST',f'/api/robot-insights/messages/{rid}/corrections',json={
        'request_id':'demo-edited','base_revision':0,'content':'更正后的原话。'}).status_code==201
    modes.clear();assert demo_reconciliation.scan()==0 and True in modes
    with SessionLocal() as db:assert db.query(demo_reconciliation.DemoAnswerReview).one().state=='needs_revalidation'


def test_register_existing_receipt_preserves_owner_check_without_lock(actors, monkeypatch):
    actor, other = actors
    modes = observe_transactions(monkeypatch, demo_reconciliation)
    controller = SimpleNamespace(streamlined=True, episode_id=None, window_end=now()[:10])
    demo_reconciliation.register(actor.uid, 'voice_lock_receipt', controller)
    assert not modes
    controller.episode_id = 'lock-receipt'
    demo_reconciliation.register(actor.uid, 'voice_lock_receipt', controller)
    assert modes == [False, True]
    modes.clear()
    demo_reconciliation.register(actor.uid, 'voice_lock_receipt', controller)
    with pytest.raises(ValueError,match='review_owner_or_episode_mismatch'):
        demo_reconciliation.register(other.uid, 'voice_lock_receipt', controller)
    assert_only_reads(modes)


def test_sega_poll_ignores_leased_and_disallowed_jobs_but_still_expires_audio(actors,monkeypatch):
    import time
    actor,_=actors;sid=actor.create('idle-sega',is_test=False).json()['recording_session_id']
    modes=observe_transactions(monkeypatch,sega_live)
    monkeypatch.setattr(sega_live,'extractor_config',lambda:None)
    assert not sega_live.step();assert_only_reads(modes)
    with SessionLocal() as db:
        db.add(sega_live.SegaVoiceJob(session_id=sid,owner=actor.uid,is_test=False,state='pending',
            lease=0,expires=time.time()+300,inputs={},audio=b'clip'));db.commit()
    monkeypatch.setattr(sega_live,'extractor_config',lambda:'test-only')
    monkeypatch.setattr(sega_live,'allowed_for',lambda is_test:is_test)
    assert not sega_live.step();assert_only_reads(modes)
    with SessionLocal() as db:
        row=db.get(sega_live.SegaVoiceJob,sid);row.state='running';row.lease=time.time()+300;db.commit()
    monkeypatch.setattr(sega_live,'allowed_for',lambda is_test:True)
    assert not sega_live.step();assert_only_reads(modes)
    with SessionLocal() as db:
        db.get(sega_live.SegaVoiceJob,sid).expires=0;db.commit()
    monkeypatch.setattr(sega_live,'extractor_config',lambda:None)
    assert not sega_live.step() and modes[-1] is True
    with SessionLocal() as db:
        row=db.get(sega_live.SegaVoiceJob,sid);assert row.state=='expired' and row.audio is None
    modes.clear();assert not sega_live.step();assert_only_reads(modes)


def test_prepare_plan_skips_lock_when_no_source_or_existing_plan(actors,monkeypatch):
    actor,_=actors;pk=collection_plan.key(actor.uid,True)
    modes=observe_transactions(monkeypatch,robot_records)
    collection_plan.prepare_sega_plan(actor.uid,True)
    for active in (True,False):
        with SessionLocal() as db:
            db.merge(collection_plan.CollectionPlan(key=pk,owner=actor.uid,updated_at=now(),payload={
                'episode_id':'prior','window_end':now()[:10],'answers':{},'needs_collection':active,
                'status':'collecting' if active else 'complete','completed_at':None if active else now()}));db.commit()
        collection_plan.prepare_sega_plan(actor.uid,True)
    assert_only_reads(modes)


def test_prepare_plan_rechecks_positive_source(actors,monkeypatch):
    actor,_=actors
    from app.voice import care_status
    values=iter([SimpleNamespace(id=100),None])
    monkeypatch.setattr(care_status,'positive_source',lambda *args:next(values))
    modes=observe_transactions(monkeypatch,robot_records)
    collection_plan.prepare_sega_plan(actor.uid,True)
    assert modes==[False,True] and collection_plan.read_plan(actor.uid,True) is None


@pytest.mark.skipif(engine.dialect.name!='postgresql', reason='requires PostgreSQL advisory locks')
def test_idle_operations_finish_while_another_connection_holds_global_lock(actors, monkeypatch):
    actor, _ = actors
    sid, _ = call(actor, 'held-global-lock', ['one', 'two'])
    worker = ReviewWorker()
    assert worker.scan() == 1
    with SessionLocal() as db:
        db.get(AfterCallReview, sid).state = 'succeeded'
        db.commit()
    monkeypatch.setattr(sega_live, 'extractor_config', lambda: None)
    # The four paths below use separate connections. A regression would fail
    # with PostgreSQL's real 5s lock_timeout, not just a timing assertion.
    with robot_records.transaction(True):
        assert worker.scan() == 0
        assert worker.claim() is None
        assert demo_reconciliation.scan() == 0
        assert not sega_live.step()
        assert collection_plan.prepare_sega_plan(actor.uid, True) is None
