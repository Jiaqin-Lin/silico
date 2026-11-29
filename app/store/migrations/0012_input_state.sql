-- Every queued message keeps the answer to "what happened to it": queued,
-- placed in a turn, answered, or closed with a reason. A run no longer deletes
-- what it never delivered, so the sender can always look it up.

alter table input_queue
    add column status text not null default 'queued',
    add column reason text,
    add column settled_at timestamptz;

alter table input_queue
    add constraint input_queue_status_check
        check (status in ('queued', 'placed', 'done', 'unanswered')),
    add constraint input_queue_reason_check
        check (reason is null or reason in ('max_steps', 'error', 'aborted', 'run_ended'));

-- Rows written before this migration: claimed ones were already placed.
update input_queue set status = 'placed' where taken_at is not null;

drop index if exists input_queue_open_idx;
create index if not exists input_queue_waiting_idx
    on input_queue (session_id, kind, epoch, ord)
    where status = 'queued';
create index if not exists input_queue_epoch_idx
    on input_queue (session_id, epoch)
    where status in ('queued', 'placed');
