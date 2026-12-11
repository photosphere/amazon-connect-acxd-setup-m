#!/usr/bin/env python3
"""Independent referential-integrity checker for generated flow JSON (design §7.1 step 5).

The inbound flow must look up the caller in Customer Profiles (every outcome routed) and write
CustomerName / CustomerPhone / CustomerEmail; the screen pop shows those first, then the ACXD fields (FIELDS).
The ACXD flow must also use Generative Journey / Generative Text with Claude Haiku only,
contain no User input node, and carry the ServiceType chain (generative_text output -> escalate
set-context) that the Connect flows consume.  The outOfScope exit must reach an escalate node that
sets ServiceType to the out-of-scope value, and the inbound flow must disconnect that value.
The input guardrail must route every rule to the out-of-scope flow, which must end the same way,
and the application must contain that flow and reference the guardrail.
Every escalate node must carry a message (an escalate without one raised NoMessages in a live
conversation and the platform's English fallback took over), and the application's ACXD.Fallback
default flow must be our fallback flow, ending in an escalate node.
When the journey prompt names the checkWaitTime tool, the journey must carry that dataRequest tool and
acxd_check_wait_time.json must be the inline-static Data request it points at (without it the model
invented callbackAvailable in a live conversation).

Deliberately does NOT import flowlib or config, so it cannot share their bugs.

Usage: python3 tools/check_flows.py [dir]     (default: output/dry-run)
Exit 0 and print OK when every check passes; otherwise print each problem and exit 1.
"""

import json
import sys
from pathlib import Path

# Independent copies of the expected values (do not import from the project).
FIELDS = ("ServiceType", "ProductCategory", "DeviceName")
# outOfScope exit of the Generative Journey and the ServiceType its escalate node writes.
OUT_OF_SCOPE_EXIT = "outOfScope"
OUT_OF_SCOPE_VALUE = "サービス範囲外"
# Tool name the journey prompt calls before offering SMS / operator / callback.
CHECK_WAIT_TIME = "checkWaitTime"
EXPECTED_ATTRIBUTES = {f: f"$.AgenticCX.ContextVariables.{f}" for f in FIELDS}
# Caller details from Customer Profiles, shown first in the screen pop.
CUSTOMER_FIELDS = ("CustomerName", "CustomerPhone", "CustomerEmail")
SCREENPOP_FIELDS = CUSTOMER_FIELDS + FIELDS
PROFILE_REQUEST = {"IdentifierName": "_phone", "IdentifierValue": "$.CustomerEndpoint.Address"}
PROFILE_ERRORS = {"NoneFoundError", "MultipleFoundError", "NoMatchingError"}
NODE_TYPES = {
    "basic", "choice", "data_request", "define", "end", "escalate", "generative_journey",
    "generative_task", "generative_text", "intent_capture", "knowledge_base", "loop", "multimodal",
    "note", "redirect", "split", "start", "transform", "user_choice", "user_input", "wait",
    "terminate",  # live API type of the Exit application node
}
CONTINUATION_PARENTS = ("escalate", "redirect")
# Claude Haiku model id of the reference app (flow Maintplink); every modelType must be this.
# Every generative node and the guardrail use ONE model: Claude Haiku 5.5, or the Haiku 4.5 fallback.
HAIKU_MODELS = ("anthropic.claude-haiku-5-5", "anthropic.claude-haiku-4-5")
# The caller's turns are taken by the Generative Journey: no User input node may exist.
FORBIDDEN_TYPES = {"user_input"}
# Real Agentic CX block action type (live Connect flows) and its required ids.
AGENTIC_CX_TYPE = "ConnectParticipantWithAgenticCX"
AGENT_CONFIGURATION_KEYS = ("WorkspaceId", "ApplicationId", "Alias")


def is_continuation(child):
    """Child edge conditioned on node_status == continuation (may have no nodeId)."""
    for c in child.get("conditions") or []:
        if not isinstance(c, dict):
            continue
        left, right = c.get("left") or {}, c.get("right") or {}
        if left.get("type") == "node_status" and right.get("value") == "continuation":
            return True
    return False


def check_connect_flow(name, flow, problems):
    actions = flow.get("Actions")
    if not isinstance(actions, list) or not actions:
        problems.append(f"{name}: no Actions")
        return
    ids = [a.get("Identifier") for a in actions]
    if len(ids) != len(set(ids)):
        dups = sorted({i for i in ids if ids.count(i) > 1}, key=str)
        problems.append(f"{name}: duplicate Identifiers {dups}")
    idset = set(ids)
    if flow.get("StartAction") not in idset:
        problems.append(f"{name}: StartAction {flow.get('StartAction')} not in Actions")
    for a in actions:
        tr = a.get("Transitions") or {}
        targets = []
        if "NextAction" in tr:
            targets.append(("NextAction", tr["NextAction"]))
        for kind in ("Conditions", "Errors"):
            for i, e in enumerate(tr.get(kind) or []):
                if "NextAction" in e:
                    targets.append((f"{kind}[{i}].NextAction", e["NextAction"]))
        for where, t in targets:
            if t not in idset:
                problems.append(f"{name}: {a.get('Identifier')} {where} -> missing {t}")
    for key in ((flow.get("Metadata") or {}).get("ActionMetadata") or {}):
        if key not in idset:
            problems.append(f"{name}: ActionMetadata key {key} is not an Identifier")
    if "{{" in json.dumps(flow, ensure_ascii=False):
        problems.append(f"{name}: residual '{{{{' placeholder")


def check_inbound(name, flow, problems):
    agentic = [a for a in flow.get("Actions", []) if a.get("Type") == AGENTIC_CX_TYPE]
    if len(agentic) != 1:
        problems.append(f"{name}: expected 1 {AGENTIC_CX_TYPE} action, found {len(agentic)}")
    else:
        conf = (agentic[0].get("Parameters") or {}).get("AgentConfiguration")
        conf = conf if isinstance(conf, dict) else {}
        for key in AGENT_CONFIGURATION_KEYS:
            if not isinstance(conf.get(key), str) or not conf.get(key):
                problems.append(f"{name}: {AGENTIC_CX_TYPE} AgentConfiguration.{key} is missing or empty")
    updates = [a for a in flow.get("Actions", []) if a.get("Type") == "UpdateContactAttributes"]
    attrs = [a for a in updates
             if "$.AgenticCX.ContextVariables." in json.dumps(a.get("Parameters", {}).get("Attributes"))]
    if len(attrs) != 1:
        problems.append(f"{name}: expected 1 UpdateContactAttributes action reading "
                        f"$.AgenticCX.ContextVariables, found {len(attrs)}")
    elif attrs[0].get("Parameters", {}).get("Attributes") != EXPECTED_ATTRIBUTES:
        problems.append(f"{name}: UpdateContactAttributes.Attributes != {EXPECTED_ATTRIBUTES}")
    check_customer_profile(name, flow, updates, problems)
    check_out_of_scope_disconnect(name, flow, problems)
    hooks = [a for a in flow.get("Actions", []) if a.get("Type") == "UpdateContactEventHooks"]
    if not any("DefaultAgentUI" in (h.get("Parameters", {}).get("EventHooks") or {}) for h in hooks):
        problems.append(f"{name}: no UpdateContactEventHooks with DefaultAgentUI")


def check_out_of_scope_disconnect(name, flow, problems):
    """A Compare on $.Attributes.ServiceType routes the out-of-scope value to a DisconnectParticipant."""
    by_id = {a.get("Identifier"): a for a in flow.get("Actions", [])}
    for a in flow.get("Actions", []):
        if a.get("Type") != "Compare" or (a.get("Parameters") or {}).get("ComparisonValue") != "$.Attributes.ServiceType":
            continue
        for c in (a.get("Transitions") or {}).get("Conditions") or []:
            cond = c.get("Condition") or {}
            if (cond.get("Operator") == "Equals" and cond.get("Operands") == [OUT_OF_SCOPE_VALUE]
                    and (by_id.get(c.get("NextAction")) or {}).get("Type") == "DisconnectParticipant"):
                return
    problems.append(f"{name}: no Compare $.Attributes.ServiceType Equals {OUT_OF_SCOPE_VALUE} -> DisconnectParticipant")


def check_customer_profile(name, flow, updates, problems):
    """One GetCustomerProfile by caller number, every outcome routed, customer attributes written."""
    lookups = [a for a in flow.get("Actions", []) if a.get("Type") == "GetCustomerProfile"]
    if len(lookups) != 1:
        problems.append(f"{name}: expected 1 GetCustomerProfile action, found {len(lookups)}")
    else:
        lookup = lookups[0]
        if (lookup.get("Parameters") or {}).get("ProfileRequestData") != PROFILE_REQUEST:
            problems.append(f"{name}: GetCustomerProfile.ProfileRequestData != {PROFILE_REQUEST}")
        tr = lookup.get("Transitions") or {}
        if not tr.get("NextAction"):
            problems.append(f"{name}: GetCustomerProfile has no NextAction")
        routed = {e.get("ErrorType") for e in tr.get("Errors") or [] if e.get("NextAction")}
        missing = sorted(PROFILE_ERRORS - routed)
        if missing:
            problems.append(f"{name}: GetCustomerProfile errors {missing} are not routed")
    written = set()
    for a in updates:
        attributes = (a.get("Parameters") or {}).get("Attributes")
        if isinstance(attributes, dict):
            written.update(attributes)
    missing = [f for f in CUSTOMER_FIELDS if f not in written]
    if missing:
        problems.append(f"{name}: no UpdateContactAttributes writes {missing}")
    # A found profile without names must not show a blank name: a Compare on the written
    # CustomerName routes an Equals match to an action setting a literal (non-$.) CustomerName.
    by_id = {a.get("Identifier"): a for a in flow.get("Actions", [])}
    name_ref = f"$.Attributes.{CUSTOMER_FIELDS[0]}"
    fallback = False
    for a in flow.get("Actions", []):
        if a.get("Type") != "Compare" or (a.get("Parameters") or {}).get("ComparisonValue") != name_ref:
            continue
        for c in (a.get("Transitions") or {}).get("Conditions") or []:
            target = by_id.get(c.get("NextAction")) or {}
            value = ((target.get("Parameters") or {}).get("Attributes") or {}).get(CUSTOMER_FIELDS[0])
            if ((c.get("Condition") or {}).get("Operator") == "Equals"
                    and target.get("Type") == "UpdateContactAttributes"
                    and isinstance(value, str) and value.strip() and not value.startswith("$.")):
                fallback = True
    if not fallback:
        problems.append(f"{name}: no blank-name fallback (Compare {name_ref} Equals -> literal "
                        f"{CUSTOMER_FIELDS[0]})")


def check_screenpop(name, flow, problems):
    views = [a for a in flow.get("Actions", []) if a.get("Type") == "ShowView"]
    if len(views) != 1:
        problems.append(f"{name}: expected 1 ShowView action, found {len(views)}")
        return
    bar = views[0].get("Parameters", {}).get("ViewData", {}).get("AttributeBar")
    values = [b.get("Value") for b in bar] if isinstance(bar, list) else None
    if values != [f"$.Attributes.{f}" for f in SCREENPOP_FIELDS]:
        problems.append(f"{name}: ShowView AttributeBar values {values} != customer fields then ACXD fields "
                        f"{list(SCREENPOP_FIELDS)}")


def check_acxd_flow(name, body, problems):
    nodes = check_acxd_structure(name, body, problems)
    if nodes:
        check_generative(name, nodes, problems)


def check_acxd_structure(name, body, problems):
    """Node graph integrity of any ACXD flow; returns the nodes (None when there are none)."""
    nodes = body.get("nodes")
    if not isinstance(nodes, dict) or not nodes:
        problems.append(f"{name}: no nodes")
        return None
    starts = 0
    for key, node in nodes.items():
        if node.get("nodeId") != key:
            problems.append(f"{name}: key {key} != nodeId {node.get('nodeId')}")
        if node.get("type") not in NODE_TYPES:
            problems.append(f"{name}: node {key} unknown type {node.get('type')}")
        if node.get("type") == "start":
            starts += 1
        for c in node.get("childNodes") or []:
            if (c.get("nodeId") is None and node.get("type") in CONTINUATION_PARENTS
                    and is_continuation(c)):
                continue
            if c.get("nodeId") not in nodes:
                problems.append(f"{name}: node {key} child -> missing {c.get('nodeId')}")
    if starts != 1:
        problems.append(f"{name}: expected exactly 1 start node, found {starts}")
    for key, node in nodes.items():
        if node.get("type") == "escalate" and not any(
                isinstance(m, dict) and str(m.get("body") or "").strip() for m in node.get("messages") or []):
            problems.append(f"{name}: escalate node {key} has no message (NoMessages at run time)")
    if "{{" in json.dumps(body, ensure_ascii=False):
        problems.append(f"{name}: residual '{{{{' placeholder")
    return nodes


def sets_out_of_scope(node):
    return node.get("type") == "escalate" and any(
        m.get("name") == FIELDS[0] and (m.get("value") or {}).get("value") == OUT_OF_SCOPE_VALUE
        for m in (node.get("metadata") or {}).get("stateModifications") or [])


def check_guardrail_chain(loaded, problems):
    """Out-of-scope flow ends like the outOfScope exit; the input guardrail routes every rule there;
    the application contains the flow and references a guardrail."""
    oos_name, g_name, app_name = "acxd_out_of_scope_flow.json", "acxd_guardrail.json", "acxd_application.json"
    for name in (oos_name, g_name, app_name):
        if name not in loaded:
            problems.append(f"{name}: missing")
    if any(n not in loaded for n in (oos_name, g_name, app_name)):
        return
    oos = loaded[oos_name]
    nodes = check_acxd_structure(oos_name, oos, problems) or {}
    if not any(sets_out_of_scope(n) for n in nodes.values()):
        problems.append(f"{oos_name}: no escalate node setting {FIELDS[0]} to {OUT_OF_SCOPE_VALUE}")
    oos_id = oos.get("flowId")
    g = loaded[g_name]
    if g.get("trigger") != "input":
        problems.append(f"{g_name}: trigger {g.get('trigger')!r} != 'input'")
    if g.get("modelType") not in HAIKU_MODELS:
        problems.append(f"{g_name}: modelType {g.get('modelType')!r} is not one of {list(HAIKU_MODELS)}")
    rules = g.get("rules") or []
    if not rules:
        problems.append(f"{g_name}: no rules")
    for r in rules:
        enf = r.get("enforcement") or {}
        if enf.get("action") != "route" or (enf.get("behavior") or {}).get("flowId") != oos_id:
            problems.append(f"{g_name}: rule {r.get('name')} does not route to {oos_id}")
        det = r.get("detection") or {}
        if det.get("method") == "keyword" and not det.get("keywords"):
            problems.append(f"{g_name}: rule {r.get('name')} has no keywords")
        if det.get("method") == "llmJudge" and not det.get("prompt"):
            problems.append(f"{g_name}: rule {r.get('name')} has no judge prompt")
    app = loaded[app_name]
    if not any(isinstance(f, dict) and f.get("flowId") == oos_id for f in app.get("flows") or []):
        problems.append(f"{app_name}: flows do not contain {oos_id}")
    if not ((app.get("settings") or {}).get("guardrails")):
        problems.append(f"{app_name}: settings.guardrails is empty")
    check_fallback(loaded, app, problems)


def check_wait_time_tool(loaded, problems):
    """A journey prompt that calls checkWaitTime needs the tool and its inline-static Data request."""
    name = "acxd_flow.json"
    for key, node in (loaded[name].get("nodes") or {}).items():
        if node.get("type") != "generative_journey":
            continue
        gj = (node.get("metadata") or {}).get("generativeJourney") or {}
        if CHECK_WAIT_TIME not in (gj.get("prompt") or ""):
            continue
        tools = [t.get("dataRequest") or {} for t in gj.get("tools") or [] if t.get("type") == "dataRequest"]
        match = [t for t in tools if t.get("toolName") == CHECK_WAIT_TIME]
        if not match:
            problems.append(f"{name}: generative_journey {key} prompt calls {CHECK_WAIT_TIME} but has no such tool")
            continue
        dr_name = "acxd_check_wait_time.json"
        dr = loaded.get(dr_name)
        if dr is None:
            problems.append(f"{dr_name}: missing")
            continue
        if match[0].get("dataRequestId") != dr.get("dataRequestId"):
            problems.append(f"{name}: tool {CHECK_WAIT_TIME} -> {match[0].get('dataRequestId')!r} != "
                            f"{dr_name} {dr.get('dataRequestId')!r}")
        hook = dr.get("webhook") or {}
        if hook.get("implementation") != "inline-static":
            problems.append(f"{dr_name}: webhook.implementation {hook.get('implementation')!r} != 'inline-static'")
        try:
            response = json.loads(hook.get("code") or "")
        except ValueError:
            response = None
        if not isinstance(response, dict) or not isinstance(response.get("callbackAvailable"), bool):
            problems.append(f"{dr_name}: webhook.code must be JSON with a boolean callbackAvailable")


def check_fallback(loaded, app, problems):
    """ACXD.Fallback points at our fallback flow, which is in the app and ends in an escalate."""
    fb_name, app_name = "acxd_fallback_flow.json", "acxd_application.json"
    if fb_name not in loaded:
        problems.append(f"{fb_name}: missing")
        return
    fb = loaded[fb_name]
    nodes = check_acxd_structure(fb_name, fb, problems) or {}
    if not any(n.get("type") == "escalate" for n in nodes.values()):
        problems.append(f"{fb_name}: no escalate node")
    fb_id = fb.get("flowId")
    target = (((app.get("settings") or {}).get("defaultFlows") or {}).get("ACXD.Fallback") or {}).get("flowId")
    if target != fb_id:
        problems.append(f"{app_name}: settings.defaultFlows ACXD.Fallback {target!r} != {fb_id!r}")
    if not any(isinstance(f, dict) and f.get("flowId") == fb_id for f in app.get("flows") or []):
        problems.append(f"{app_name}: flows do not contain {fb_id}")


def model_types(obj):
    """Every value of a 'modelType' key anywhere in obj."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "modelType":
                yield v
            yield from model_types(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from model_types(v)


def check_generative(name, nodes, problems):
    """No User input, one Haiku model (5.5 or the 4.5 fallback) everywhere, routed GJ exits, and the data chain of every FIELD."""
    for key, node in nodes.items():
        if node.get("type") in FORBIDDEN_TYPES:
            problems.append(f"{name}: node {key} has forbidden type {node.get('type')}")
    models = set(model_types(nodes))
    for model in sorted(models - set(HAIKU_MODELS), key=str):
        problems.append(f"{name}: modelType {model!r} is not one of {list(HAIKU_MODELS)}")
    if len(models) > 1:
        problems.append(f"{name}: generative nodes use different models {sorted(models, key=str)}")
    gjs = [(k, n) for k, n in nodes.items() if n.get("type") == "generative_journey"]
    if len(gjs) != 1:
        problems.append(f"{name}: expected exactly 1 generative_journey node, found {len(gjs)}")
    for key, node in gjs:
        gj = (node.get("metadata") or {}).get("generativeJourney") or {}
        if gj.get("modelType") not in HAIKU_MODELS:
            problems.append(f"{name}: generative_journey {key} has no Haiku modelType")
        routed = set()
        for c in node.get("childNodes") or []:
            for cond in c.get("conditions") or []:
                if (cond.get("left") or {}).get("name") == "System.gjConditionIndex":
                    routed.add((cond.get("right") or {}).get("value"))
        exits = gj.get("exitConditions") or []
        for i in range(len(exits)):
            if i not in routed:
                problems.append(f"{name}: generative_journey {key} exit condition {i} has no "
                                "System.gjConditionIndex edge")
        names = [e.get("name") for e in exits]
        if OUT_OF_SCOPE_EXIT not in names:
            problems.append(f"{name}: generative_journey {key} has no {OUT_OF_SCOPE_EXIT} exit condition")
        else:
            i = names.index(OUT_OF_SCOPE_EXIT)
            targets = [c.get("nodeId") for c in node.get("childNodes") or []
                       for cond in c.get("conditions") or []
                       if (cond.get("left") or {}).get("name") == "System.gjConditionIndex"
                       and (cond.get("right") or {}).get("value") == i]
            target = nodes.get(targets[0]) if len(targets) == 1 else None
            mods = ((target or {}).get("metadata") or {}).get("stateModifications") or []
            if not (target and target.get("type") == "escalate" and any(
                    m.get("name") == FIELDS[0] and (m.get("value") or {}).get("value") == OUT_OF_SCOPE_VALUE
                    for m in mods)):
                problems.append(f"{name}: {OUT_OF_SCOPE_EXIT} exit does not reach an escalate node setting "
                                f"{FIELDS[0]} to {OUT_OF_SCOPE_VALUE}")
    gt_names = {((n.get("metadata") or {}).get("generativeText") or {}).get("name")
                for n in nodes.values() if n.get("type") == "generative_text"}
    set_ctx = {}
    for n in nodes.values():
        if n.get("type") == "escalate":
            for m in (n.get("metadata") or {}).get("stateModifications") or []:
                if m.get("type") == "context" and m.get("modification") == "set":
                    set_ctx.setdefault(m.get("name"), set()).add((m.get("value") or {}).get("value"))
    for f in FIELDS:
        if f not in gt_names:
            problems.append(f"{name}: no generative_text node with generativeText.name {f}")
        if "{" + f + ":NLX.Local}" not in set_ctx.get(f, set()):
            problems.append(f"{name}: no escalate state modification setting context {f} to {{{f}:NLX.Local}}")


def main(argv):
    d = Path(argv[1] if len(argv) > 1 else "output/dry-run")
    problems = []
    loaded = {}
    files = sorted(d.glob("*.json"))
    if not files:
        problems.append(f"no *.json files in {d}")
    for p in files:
        try:
            loaded[p.name] = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as exc:
            problems.append(f"{p.name}: invalid JSON: {exc}")
    for name, extra in (("screenpop_flow.json", check_screenpop), ("inbound_acxd_flow.json", check_inbound)):
        if name in loaded:
            check_connect_flow(name, loaded[name], problems)
            extra(name, loaded[name], problems)
        else:
            problems.append(f"{name}: missing")
    if "acxd_flow.json" in loaded:
        check_acxd_flow("acxd_flow.json", loaded["acxd_flow.json"], problems)
        check_wait_time_tool(loaded, problems)
    else:
        problems.append("acxd_flow.json: missing")
    check_guardrail_chain(loaded, problems)
    if problems:
        for prob in problems:
            print(prob)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
