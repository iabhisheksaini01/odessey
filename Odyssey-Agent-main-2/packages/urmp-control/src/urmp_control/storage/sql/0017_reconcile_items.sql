-- The reconciler's items (doc 10, 9.2; ADR-056): each desired object's class against the target
-- snapshot, and each orphan, by target skill entity and key. A conflict or a drift holds the
-- human's choice once answered. A retried classification replaces the run's items.
CREATE TABLE control.reconcile_items (
    tenant          text NOT NULL,
    run_id          text NOT NULL,
    entity          text NOT NULL,
    target_key      text NOT NULL,
    classification  text NOT NULL CHECK (classification IN
        ('absent', 'identical', 'equivalent', 'drift', 'conflict', 'orphan')),
    item            jsonb NOT NULL,
    PRIMARY KEY (tenant, run_id, entity, target_key)
);
