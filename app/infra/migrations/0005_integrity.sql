alter table entry add column ord bigint generated always as identity;
alter table run_event add column ord bigint generated always as identity;

alter table entry add constraint entry_kind_check
    check (kind in ('system', 'user', 'assistant', 'toolResult'));
alter table entry add constraint entry_payload_check
    check (jsonb_typeof(payload) = 'object');
alter table run_event add constraint run_event_seq_check check (seq > 0);
alter table run_event add constraint run_event_type_check
    check (type in (
        'run_started', 'turn_start', 'message_start', 'message_delta',
        'message_end', 'tool_started', 'tool_finished', 'turn_end',
        'run_finished', 'run_failed', 'run_cancelled'
    ));
alter table run_event add constraint run_event_payload_check
    check (jsonb_typeof(payload) = 'object');

alter table entry add constraint entry_session_id_key unique (session_id, id);
alter table entry drop constraint entry_parent_id_fkey;
alter table entry add constraint entry_parent_id_fkey
    foreign key (session_id, parent_id) references entry (session_id, id)
    on delete cascade;

alter table session add constraint session_current_entry_fkey
    foreign key (id, current_entry_id) references entry (session_id, id)
    deferrable initially deferred;

create index entry_session_ord_idx on entry (session_id, ord);
create index run_event_session_ord_idx on run_event (session_id, ord);

drop index if exists entry_session_idx;
drop index if exists run_event_session_idx;
drop index if exists entry_parent_idx;
create index entry_parent_idx on entry (session_id, parent_id);
