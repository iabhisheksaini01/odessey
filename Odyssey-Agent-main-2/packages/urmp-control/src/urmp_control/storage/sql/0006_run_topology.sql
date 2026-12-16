-- The topology decision (doc 10, 6.2; ADR-041). topology_evidence is the summary the Topology
-- Agent reads, saved once before it runs, so a retry gives the agent the same task.
-- topology_decision is the human decision, saved once together with the topology column (0004).
ALTER TABLE control.runs
    ADD COLUMN topology_evidence jsonb,
    ADD COLUMN topology_decision jsonb,
    ADD CONSTRAINT runs_topology_decided
        CHECK ((topology IS NULL) = (topology_decision IS NULL));
