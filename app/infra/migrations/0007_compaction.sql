alter table entry drop constraint if exists entry_kind_check;
alter table entry add constraint entry_kind_check
    check (kind in (
        'system', 'user', 'assistant', 'toolResult', 'compactionSummary'
    ));

alter table run_event drop constraint if exists run_event_type_check;
alter table run_event add constraint run_event_type_check
    check (type in (
        'run_started', 'turn_start', 'message_start', 'message_delta',
        'message_end', 'tool_started', 'tool_finished', 'turn_end',
        'compaction_start', 'compaction_end',
        'run_finished', 'run_failed', 'run_cancelled'
    ));
