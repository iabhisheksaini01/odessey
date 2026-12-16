-- The org DAG (doc 10, 10.1; ADR-057): each operation the plan will run on the target, at its
-- level and place in the order, with the operations it waits for. A retried build replaces the
-- run's operations.
CREATE TABLE control.plan_operations (
    tenant        text NOT NULL,
    run_id        text NOT NULL,
    operation_id  text NOT NULL,
    level         integer NOT NULL CHECK (level BETWEEN 0 AND 11),
    position      integer NOT NULL CHECK (position >= 0),
    kind          text NOT NULL,
    entity        text NOT NULL,
    target        text NOT NULL,
    operation     jsonb NOT NULL,
    PRIMARY KEY (tenant, run_id, operation_id),
    UNIQUE (tenant, run_id, position)
);
