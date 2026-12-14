"""Current dialogue warnings shared by session summaries and reports.

Run independently of model/job availability. Callers must supply owned, scoped rows.
"""
from care_core import safety
from ..voice.crisis_comfort import voice_safety_evidence
from ..robot_records import RecordSession


def dialogue_danger_notice(db, rows):
    from .service import effective, exclusion
    sources=[]
    unclear=0
    sessions={}
    for row in rows:
        if exclusion(row):
            continue
        session=sessions.setdefault(row.recording_session_id, db.get(RecordSession,row.recording_session_id))
        if session is None or session.state=='deleted':
            continue
        draft=effective(db,row)
        if session.source == 'doubao_realtime':
            signal, expressions, rule_ids = voice_safety_evidence(draft['effective_content'])
        else:
            evidence = safety(draft['effective_content'])
            signal = evidence['safety_signal']
            expressions = evidence.get('matched_expressions', [])
            rule_ids = evidence['matched_rule_ids']
        unclear += signal == 'undetermined'
        if signal == 'explicit_danger_expression':
            sources.append(dict(record_id=row.id,recording_session_id=row.recording_session_id,
                occurred_at=row.occurred_at,input_revision=draft['input_revision'],is_test=bool(session.is_test),
                expressions=expressions,rule_ids=rule_ids))
    return dict(status='explicit_danger_expression' if sources else 'not_detected',
        count=len(sources),sources=sources,unclear_count=unclear,
        basis='当前范围内用户已完成对话的有效稿；明确危险表达规则，排除否认、引用、他人转述及明确假设。',
        action='请优先安排人工关注与核实，不能仅凭本提示作诊断或自动采取处置。',
        limitation='未检出规则内明确危险表达不代表无风险；普通消极情绪和量表分数不触发本提示。')
