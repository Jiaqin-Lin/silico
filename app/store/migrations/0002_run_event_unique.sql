delete from run_event a
using run_event b
where a.run_id = b.run_id
  and a.seq = b.seq
  and a.ctid > b.ctid;

drop index if exists run_event_run_idx;

create unique index run_event_run_idx
    on run_event (run_id, seq);
