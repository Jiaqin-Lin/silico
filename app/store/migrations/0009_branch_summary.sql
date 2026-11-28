-- The summary a fork leaves under the point it came back to.

alter table entry drop constraint if exists entry_kind_check;
alter table entry add constraint entry_kind_check
    check (kind in (
        'system', 'user', 'assistant', 'toolResult', 'compactionSummary',
        'branchSummary'
    ));
