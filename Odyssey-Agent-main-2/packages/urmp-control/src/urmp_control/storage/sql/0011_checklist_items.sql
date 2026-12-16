-- Checklist items a run raised (doc 10, 7.4; ADR-049): what discovery could not read and a human
-- answers. The run records them and goes on; answers come through its answer_checklist update,
-- and plan approval enforces the blocking ones. The first item saved under an id is kept.
CREATE TABLE control.checklist_items (
    tenant      text NOT NULL,
    run_id      text NOT NULL,
    item_id     text NOT NULL,
    position    integer NOT NULL,
    blocking    boolean NOT NULL,
    item        jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id, item_id),
    FOREIGN KEY (tenant, run_id) REFERENCES control.runs (tenant, run_id)
);
