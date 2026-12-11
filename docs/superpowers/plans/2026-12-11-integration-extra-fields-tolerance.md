# ECS and WMS Extra-Field Tolerance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make all ECS and WMS inbound envelopes, responses, callbacks, decisions, facts, and result payloads tolerate unknown extra fields while preserving required-field, type, identity, and business-value validation.

**Architecture:** Keep strict validation for required fields and semantic identities. Change protocol and business payload checks from exact-key equality to required-key subset checks, and use Pydantic models with `extra="ignore"` at inbound boundaries. Preserve raw payloads for evidence and auditing. Internal frozen snapshots and set-completeness checks remain strict when they validate platform-owned state rather than external payloads.

**Tech Stack:** Python 3.13, Pydantic, FastAPI, SQLAlchemy, pytest.

**Spec:** User principle stated on 2026-12-11. The principle requires every ECS/WMS inbound payload to accept extra fields without causing protocol rejection or business early return.

## Global Constraints

- Preserve required-field, type, identity, revision, quantity, and device-role validation.
- Preserve raw request and response evidence for audit and replay.
- Do not relax platform-owned frozen route, command, task, member, or revision identity checks.
- Add regression coverage before changing each boundary.
- Keep the fix compatible with the current `source-mounted` integration server workflow.
- Do not add dependencies or create a generic wrapper for one-off parsing.

---

### Task 1: WMS envelope and decision adapter tolerance

**Files:**
- Modify: `app/integrations/wms_request/adapter.py:84-134`
- Test: `tests/integrations/wms_request/test_adapter.py` or the existing adapter test module discovered with `rg -n "classify_response|WmsEndpointAdapter" tests/integrations`

**Interfaces:**
- Consumes the existing `read_ack`, registered operation contracts, and endpoint success sets.
- Produces the same `Verdict` values and preserves the existing response body evidence.

- [ ] **Step 1: Write failing tests for extra envelope and data fields**

Add cases covering:

```python
ack = {
    "operation_id": operation_id,
    "code": "DECIDED",
    "timestamp": 123,
    "data": {"result": "ACCEPT", "target": target, "detailMessage": "OK"},
    "trace_id": "peer-added-field",
}
assert adapter.classify_response(message, http_result(200, ack)).kind is VerdictKind.DELIVERED
```

Also cover `429 BUSY`, `409 CONFLICT`, and `422 REJECTED` payloads with diagnostic fields. Required fields must remain mandatory and invalid types must remain `UNKNOWN`.

- [ ] **Step 2: Run the focused adapter tests and verify failure**

Run:

```bash
uv run pytest tests/integrations/wms_request -q --maxfail=1
```

Expected failure comes from exact `set(ack)` or `data_fields ==` checks.

- [ ] **Step 3: Replace exact-key checks with required-key checks**

Use subset checks for required fields. For structured error payloads, validate required fields with `data.get(...)` and type checks. Keep `detailMessage`, trace IDs, diagnostics, and future peer fields ignored by business classification.

- [ ] **Step 4: Run focused tests and lint**

```bash
uv run pytest tests/integrations/wms_request -q
uv run ruff check app/integrations/wms_request/adapter.py tests/integrations/wms_request
```

- [ ] **Step 5: Commit the isolated boundary change**

```bash
git add app/integrations/wms_request/adapter.py tests/integrations/wms_request
git commit -m "fix: tolerate extra WMS response fields"
```

### Task 2: SMT AUTO and business decision payloads

**Files:**
- Modify: `app/businesses/smt_auto/inbound.py:640-680`
- Modify: `app/businesses/smt_auto/rack_ports.py:140-170`
- Modify: `app/businesses/smt_auto/work_plans.py:590-615,1000-1015`
- Test: `tests/businesses/smt_auto/test_inbound.py`
- Test: `tests/businesses/smt_auto/test_rack_ports.py`
- Test: existing SMT AUTO work-plan tests discovered with `rg -n "READY|WORK_PLAN|source_rack_exhausted" tests/businesses/smt_auto`

**Interfaces:**
- Consumes registered WMS decision readers and existing Pydantic contracts.
- Produces the same plate, work-plan, rack, and command progression states.

- [ ] **Step 1: Add regression payloads with peer-added fields**

Extend ACCEPT, READY, source-empty, and work-plan decision fixtures with fields such as `detailMessage`, `trace_id`, and `diagnostic`. Assert the decision is consumed and the next command or state is created.

- [ ] **Step 2: Run focused SMT AUTO tests and verify failures**

```bash
uv run pytest tests/businesses/smt_auto/test_inbound.py tests/businesses/smt_auto/test_rack_ports.py -q --maxfail=1
```

- [ ] **Step 3: Replace exact field-set checks**

For `_ready`, `work_plans`, and inbound decisions, validate required fields through model validation or `required <= data.keys()`. Keep branch-specific required fields and value checks. Do not compare the complete raw dictionary to a model dump.

- [ ] **Step 4: Run the full SMT AUTO test group**

```bash
uv run pytest tests/businesses/smt_auto -q
uv run ruff check app/businesses/smt_auto tests/businesses/smt_auto
```

- [ ] **Step 5: Commit the business boundary change**

```bash
git add app/businesses/smt_auto tests/businesses/smt_auto
git commit -m "fix: tolerate extra SMT AUTO decision fields"
```

### Task 3: ECS callback, command result, and WMS Transport result review

**Files:**
- Modify only confirmed violations in `app/integrations/ecs_callback/`, `app/integrations/ecs_command/`, and `app/integrations/wms_transport/results.py`
- Test: existing ECS callback/result tests discovered with `rg -n "response|event|result" tests/integrations/ecs* tests/businesses/*/ecs*`
- Test: existing WMS Transport result tests discovered with `rg -n "validate_outcome|RACK_MOVE|final_position" tests/integrations/wms_transport tests`

**Interfaces:**
- Consumes ECS event/result envelopes and WMS Transport result readers.
- Produces the same public result readers, evidence records, and applied outcomes.

- [ ] **Step 1: Classify each strict comparison**

Mark each match as either external payload validation or platform-owned identity validation. Keep strict checks for command identity, frozen route snapshots, task members, revisions, and predecessor sets.

- [ ] **Step 2: Add failing tests only for external payloads**

Add extra fields to ECS result data, ECS event context, WMS Transport result envelopes, and nested result members. Assert public readers return `FOUND` or the existing successful outcome.

- [ ] **Step 3: Fix external payload comparisons**

Use `extra="ignore"`, required-field subset checks, and normalized model comparisons. Remove raw-versus-model full-dictionary comparisons when the raw dictionary is peer-owned.

- [ ] **Step 4: Run focused ECS and Transport tests**

```bash
uv run pytest tests/integrations tests/businesses -q --maxfail=1
uv run ruff check app/integrations tests/integrations
```

- [ ] **Step 5: Commit only confirmed external-boundary fixes**

```bash
git add app/integrations tests/integrations
git commit -m "fix: tolerate extra ECS and transport fields"
```

### Task 4: Cross-boundary contract audit and regression gate

**Files:**
- Modify: `tests/integrations/` and affected business test modules only
- Create: `tests/integrations/test_extra_field_tolerance.py` if shared protocol-level coverage is needed
- Review: `app/integrations/ecs_callback/envelope.py`, `app/integrations/ecs_request/envelope.py`, `app/integrations/wms_callback/operation.py`, `app/integrations/wms_request/operation.py`

**Interfaces:**
- Consumes all external ECS/WMS contract registrations.
- Produces a reusable regression gate for future operations.

- [ ] **Step 1: Search for remaining external exact-key checks**

Run:

```bash
rg -n "set\((ack|data|payload|request|raw)\)|data_fields ==|set\(data\) !=|raw != data|model_config.*extra" app/integrations app/businesses
```

For every match, record whether the object is peer-owned input or platform-owned state.

- [ ] **Step 2: Add one protocol-level test per registered inbound family**

Cover ECS event, ECS command result, WMS callback, WMS decision, WMS fact, and WMS Transport result with one harmless extra top-level and one harmless nested field.

- [ ] **Step 3: Run the complete verification set**

```bash
uv run pytest tests/integrations tests/businesses/smt_auto tests/businesses/coarse_sorting tests/businesses/xray -q
uv run ruff check .
uv run ruff format --check .
```

- [ ] **Step 4: Review migration and deployment impact**

Confirm no migration, database data rewrite, or infrastructure change is needed. For the integration server, deploy only the affected `app/` files through the existing source-mounted workflow, restart `api`, `worker`, and `beat` sequentially, then check `/ready`, worker ping, and one read-only protocol result.

- [ ] **Step 5: Update the integration registration guidance**

Add a short rule to `docs/integrations/registration.md` or the most central protocol contract document stating that registered inbound models must use `extra="ignore"` and business logic must not reject peer-added fields.

---

## Acceptance Criteria

- Every external ECS/WMS payload family accepts harmless unknown top-level and nested fields.
- Missing required fields, invalid types, identity mismatches, invalid revisions, invalid quantities, and invalid branch values still fail.
- The KT11 incident payload with `detailMessage` advances to ARM01 command creation.
- No platform-owned frozen identity or task-membership validation is weakened.
- Focused regression tests, integration tests, Ruff, and format checks pass.

## Self-review

- The plan separates WMS adapters, SMT AUTO business logic, ECS/Transport readers, and the cross-boundary audit so each change has an independent test gate.
- The plan does not treat every dictionary equality as a bug. Internal frozen-state checks remain strict.
- The known `detailMessage` regression is covered in the SMT AUTO task and the existing incident path.
