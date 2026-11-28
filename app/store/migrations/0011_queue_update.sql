-- Queue polling is part of the run trace: who was waiting, and who was taken.

alter table run_event drop constraint if exists run_event_type_check;
alter table run_event add constraint run_event_type_check
    check (type in (
        'run_started', 'turn_start', 'message_start', 'message_delta',
        'message_end', 'tool_started', 'tool_finished', 'turn_end',
        'compaction_start', 'compaction_end', 'queue_update',
        'run_finished', 'run_failed', 'run_cancelled'
    ));
