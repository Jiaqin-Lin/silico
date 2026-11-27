alter table session drop column if exists parent_session_id;

drop index if exists entry_payload_idx;

drop index if exists run_event_type_idx;
