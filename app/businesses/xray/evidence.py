"""Correlate physical evidence with this reel's original actions."""


def select_events(events):
    facts, requests = {}, {}
    for event in events:
        payload = event.payload
        if event.stage == "NG_REQUEST":
            by_key, key = requests, payload["source_event_id"]
        else:
            by_key, key = facts, event.stage
        previous = by_key.setdefault(key, event)
        if previous is not event and without_event_id(previous.payload) != without_event_id(
            payload
        ):
            return facts, requests, "STAGE_EVENT_CONFLICT"
    return facts, requests, None


def without_event_id(payload):
    return {name: value for name, value in payload.items() if name != "event_id"}


def command_evidence(reel, actions, views):
    for stage in actions:
        if stage == "EXCEPTION_NOTIFY":
            continue
        view = views[stage]
        if view is None:
            return "COMMAND_EVIDENCE_UNAVAILABLE"
        if not view.result:
            continue
        data = view.result["data"]
        if data["reel_id"] != reel.reel_id:
            return "RESULT_REEL_CONFLICT"
    return None


def terminal(views, key):
    view = views.get(key)
    return view.result if view else None


def failed(result):
    return result is not None and result["result"] == "FAILED"


def succeeded(result):
    return result is not None and result["result"] == "SUCCESS"


def event_actions(facts):
    if "COUNT" in facts:
        yield "ENTRY"
    if "VERIFY" in facts:
        yield "COUNT"
    if "OUTLET" in facts:
        yield "ENTRY" if facts["OUTLET"].payload["mode"] == "BYPASS" else "VERIFY"


def ng_conflicts(stage, facts, actions, views):
    if stage == "ENTRY":
        return "COUNT" in facts or "VERIFY" in facts or succeeded(terminal(views, "ENTRY"))
    if stage in {"COUNT", "LABEL"}:
        if actions.get("ENTRY", {}).get("params", {}).get("decision") == "BYPASS_COUNT":
            return True
        return "VERIFY" in facts or succeeded(terminal(views, "COUNT"))
    return actions.get("ENTRY", {}).get("params", {}).get("decision") == "BYPASS_COUNT"
