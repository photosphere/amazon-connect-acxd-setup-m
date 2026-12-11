import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "tools", "check_flows.py")
FIELDS = ("ServiceType", "ProductCategory", "DeviceName")
OUT_OF_SCOPE = "サービス範囲外"
CUSTOMER_FIELDS = ("CustomerName", "CustomerPhone", "CustomerEmail")

INBOUND = {
    "StartAction": "a",
    "Actions": [
        {"Identifier": "a", "Type": "UpdateContactEventHooks",
         "Parameters": {"EventHooks": {"DefaultAgentUI": "arn:sp"}},
         "Transitions": {"NextAction": "p", "Errors": [{"NextAction": "p", "ErrorType": "NoMatchingError"}]}},
        {"Identifier": "b", "Type": "UpdateContactAttributes",
         "Parameters": {"Attributes": {f: f"$.AgenticCX.ContextVariables.{f}" for f in FIELDS}},
         "Transitions": {"NextAction": "t", "Conditions": [{"NextAction": "t"}]}},
        {"Identifier": "c", "Type": "DisconnectParticipant", "Transitions": {}},
        {"Identifier": "d", "Type": "ConnectParticipantWithAgenticCX",
         "Parameters": {"AgentConfiguration": {"WorkspaceId": "WS", "ApplicationId": "APP", "Alias": "AL"}},
         "Transitions": {"NextAction": "b", "Errors": [{"NextAction": "b", "ErrorType": "NoMatchingCondition"}]}},
        # Customer Profiles lookup (a -> p -> q -> d); appended so the indexes above stay stable.
        {"Identifier": "p", "Type": "GetCustomerProfile",
         "Parameters": {"ProfileRequestData": {"IdentifierName": "_phone",
                                               "IdentifierValue": "$.CustomerEndpoint.Address"},
                        "ProfileResponseData": ["FirstName", "LastName", "EmailAddress"]},
         "Transitions": {"NextAction": "q", "Errors": [
             {"NextAction": "q", "ErrorType": "NoneFoundError"},
             {"NextAction": "q", "ErrorType": "MultipleFoundError"},
             {"NextAction": "q", "ErrorType": "NoMatchingError"}]}},
        {"Identifier": "q", "Type": "UpdateContactAttributes",
         "Parameters": {"Attributes": {"CustomerName": "$.Customer.FirstName $.Customer.LastName",
                                       "CustomerPhone": "$.CustomerEndpoint.Address",
                                       "CustomerEmail": "$.Customer.EmailAddress"}},
         "Transitions": {"NextAction": "r", "Errors": [{"NextAction": "r", "ErrorType": "NoMatchingError"}]}},
        # Blank-name fallback (q -> r -> s -> d).
        {"Identifier": "r", "Type": "Compare", "Parameters": {"ComparisonValue": "$.Attributes.CustomerName"},
         "Transitions": {"NextAction": "d",
                         "Conditions": [{"NextAction": "s",
                                         "Condition": {"Operator": "Equals", "Operands": [" "]}}],
                         "Errors": [{"NextAction": "d", "ErrorType": "NoMatchingCondition"}]}},
        {"Identifier": "s", "Type": "UpdateContactAttributes",
         "Parameters": {"Attributes": {"CustomerName": "Not provided"}},
         "Transitions": {"NextAction": "d", "Errors": [{"NextAction": "d", "ErrorType": "NoMatchingError"}]}},
        # Out-of-scope contacts are disconnected (b -> t -> c).
        {"Identifier": "t", "Type": "Compare", "Parameters": {"ComparisonValue": "$.Attributes.ServiceType"},
         "Transitions": {"NextAction": "c",
                         "Conditions": [{"NextAction": "c",
                                         "Condition": {"Operator": "Equals", "Operands": [OUT_OF_SCOPE]}}],
                         "Errors": [{"NextAction": "c", "ErrorType": "NoMatchingCondition"}]}},
    ],
    "Metadata": {"ActionMetadata": {"a": {}, "p": {}, "q": {}, "r": {}, "s": {}, "t": {}, "b": {}, "c": {},
                                    "d": {}}},
}
SCREENPOP = {
    "StartAction": "x",
    "Actions": [
        {"Identifier": "x", "Type": "ShowView",
         "Parameters": {"ViewData": {"AttributeBar": [{"Value": f"$.Attributes.{f}"}
                                                      for f in CUSTOMER_FIELDS + FIELDS]}},
         "Transitions": {"NextAction": "y"}},
        {"Identifier": "y", "Type": "DisconnectParticipant", "Transitions": {}},
    ],
    "Metadata": {"ActionMetadata": {"x": {}, "y": {}}},
}
HAIKU = "anthropic.claude-haiku-5-5"
HAIKU_FALLBACK = "anthropic.claude-haiku-4-5"
CONT = {"conditions": [{"left": {"type": "node_status"}, "operator": "eq",
                        "right": {"type": "constant", "value": "continuation"}}]}


def gj_edge(i, target):
    return {"nodeId": target, "conditions": [{"left": {"type": "system", "name": "System.gjConditionIndex"},
                                              "operator": "eq", "right": {"type": "constant", "value": i}}]}


# Minimal valid chain: start -> generative_journey (3 exits) -> one generative_text per field
# (n3 -> n4 -> n5) -> escalate;
# the outOfScope exit goes to its own escalate node n8 that sets the out-of-scope ServiceType.
ACXD = {"nodes": {
    "n1": {"nodeId": "n1", "type": "start", "childNodes": [{"nodeId": "n2"}]},
    "n2": {"nodeId": "n2", "type": "generative_journey",
           "metadata": {"generativeJourney": {"modelType": HAIKU, "prompt": "p", "tools": [],
                                              "exitConditions": [{"name": "a", "prompt": "x"},
                                                                 {"name": "b", "prompt": "y"},
                                                                 {"name": "outOfScope", "prompt": "z"}]}},
           "childNodes": [gj_edge(0, "n3"), gj_edge(1, "n3"), gj_edge(2, "n8")]},
    "n3": {"nodeId": "n3", "type": "generative_text",
           "metadata": {"generativeText": {"name": FIELDS[0], "modelType": HAIKU, "prompt": "p"}},
           "childNodes": [{"nodeId": "n4"}]},
    "n4": {"nodeId": "n4", "type": "generative_text",
           "metadata": {"generativeText": {"name": FIELDS[1], "modelType": HAIKU, "prompt": "p"}},
           "childNodes": [{"nodeId": "n5"}]},
    "n5": {"nodeId": "n5", "type": "generative_text",
           "metadata": {"generativeText": {"name": FIELDS[2], "modelType": HAIKU, "prompt": "p"}},
           "childNodes": [{"nodeId": "n6"}]},
    "n8": {"nodeId": "n8", "type": "escalate", "messages": [{"messageId": "m8", "body": "oos"}],
           "metadata": {"stateModifications": [
               {"type": "context", "name": FIELDS[0], "modification": "set",
                "value": {"type": "constant", "value": OUT_OF_SCOPE}}]},
           "childNodes": [CONT]},
    "n6": {"nodeId": "n6", "type": "escalate", "messages": [{"messageId": "m6", "body": "bye"}],
           "metadata": {"stateModifications": [
               {"type": "context", "name": f, "modification": "set",
                "value": {"type": "constant", "value": "{" + f + ":NLX.Local}"}} for f in FIELDS]},
           "childNodes": [CONT]},
}}


# Input guardrail chain: route flow (start -> out-of-scope escalate), guardrail, application.
OOS = {"flowId": "XOutOfScope", "nodes": {
    "o1": {"nodeId": "o1", "type": "start", "childNodes": [{"nodeId": "o2"}]},
    "o2": copy.deepcopy(ACXD["nodes"]["n8"]) | {"nodeId": "o2"},
}}
ROUTE = {"action": "route", "behavior": {"flowId": "XOutOfScope"}}
GUARDRAIL = {"name": "XInputGuardrail", "trigger": "input", "modelType": HAIKU, "rules": [
    {"name": "Religion", "detection": {"method": "llmJudge", "prompt": "p", "threshold": 0.8},
     "enforcement": copy.deepcopy(ROUTE)},
    {"name": "OtherBrand", "detection": {"method": "keyword", "keywords": ["k"]}, "enforcement": copy.deepcopy(ROUTE)},
]}
# The application's ACXD.Fallback default flow: start -> escalate with an apology.
FALLBACK = {"flowId": "XFallback", "nodes": {
    "f1": {"nodeId": "f1", "type": "start", "childNodes": [{"nodeId": "f2"}]},
    "f2": {"nodeId": "f2", "type": "escalate", "messages": [{"messageId": "mf", "body": "sorry"}],
           "metadata": {"stateModifications": []}, "childNodes": [CONT]},
}}
APP = {"flows": [{"flowId": "XIntake"}, {"flowId": "XOutOfScope"}, {"flowId": "XFallback"}],
       "settings": {"guardrails": [{"guardrailId": "G1"}],
                    "defaultFlows": {"ACXD.Welcome": {"flowId": "XIntake"}, "ACXD.Fallback": {"flowId": "XFallback"}}}}


class CheckFlowsTests(unittest.TestCase):
    def run_checker(self, inbound=INBOUND, screenpop=SCREENPOP, acxd=ACXD, extra=None, oos=OOS, guardrail=GUARDRAIL,
                    app=APP, fallback=FALLBACK, check_wait_time=None):
        with tempfile.TemporaryDirectory() as tmp:
            for name, obj in (("inbound_acxd_flow.json", inbound), ("screenpop_flow.json", screenpop),
                              ("acxd_flow.json", acxd), ("acxd_out_of_scope_flow.json", oos),
                              ("acxd_guardrail.json", guardrail), ("acxd_application.json", app),
                              ("acxd_fallback_flow.json", fallback),
                              ("acxd_check_wait_time.json", check_wait_time)):
                if obj is None:
                    continue
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                    json.dump(obj, fh)
            for name, text in (extra or {}).items():
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            return subprocess.run([sys.executable, SCRIPT, tmp], capture_output=True, text=True)

    def test_ok(self):
        r = self.run_checker()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("OK", r.stdout)

    def test_dangling_next_action(self):
        f = copy.deepcopy(INBOUND)
        f["Actions"][0]["Transitions"]["Errors"][0]["NextAction"] = "zz"
        self.assertEqual(self.run_checker(inbound=f).returncode, 1)
        f = copy.deepcopy(INBOUND)
        f["Actions"][1]["Transitions"]["Conditions"][0]["NextAction"] = "zz"
        self.assertEqual(self.run_checker(inbound=f).returncode, 1)

    def test_extra_action_metadata(self):
        f = copy.deepcopy(SCREENPOP)
        f["Metadata"]["ActionMetadata"]["q"] = {}
        self.assertEqual(self.run_checker(screenpop=f).returncode, 1)

    def test_two_start_nodes(self):
        a = copy.deepcopy(ACXD)
        a["nodes"]["n9"] = {"nodeId": "n9", "type": "start", "childNodes": [{"nodeId": "n2"}]}
        self.assertEqual(self.run_checker(acxd=a).returncode, 1)

    def test_residual_placeholder(self):
        f = copy.deepcopy(INBOUND)
        f["Actions"][2]["Type"] = "{{X}}"
        self.assertEqual(self.run_checker(inbound=f).returncode, 1)

    def test_wrong_attributes(self):
        f = copy.deepcopy(INBOUND)
        f["Actions"][1]["Parameters"]["Attributes"] = "{}"
        self.assertEqual(self.run_checker(inbound=f).returncode, 1)

    def test_customer_profile_lookup_required(self):
        no_lookup = copy.deepcopy(INBOUND)
        no_lookup["Actions"] = [a for a in no_lookup["Actions"] if a["Identifier"] != "p"]
        no_lookup["Actions"][0]["Transitions"] = {"NextAction": "q"}
        del no_lookup["Metadata"]["ActionMetadata"]["p"]
        r = self.run_checker(inbound=no_lookup)
        self.assertEqual(r.returncode, 1)
        self.assertIn("GetCustomerProfile", r.stdout)
        unrouted = copy.deepcopy(INBOUND)
        lookup = [a for a in unrouted["Actions"] if a["Identifier"] == "p"][0]
        lookup["Transitions"]["Errors"] = [e for e in lookup["Transitions"]["Errors"]
                                           if e["ErrorType"] != "NoneFoundError"]
        r = self.run_checker(inbound=unrouted)
        self.assertEqual(r.returncode, 1)
        self.assertIn("NoneFoundError", r.stdout)
        wrong_id = copy.deepcopy(INBOUND)
        [a for a in wrong_id["Actions"] if a["Identifier"] == "p"][0]["Parameters"]["ProfileRequestData"] = {
            "IdentifierName": "_email", "IdentifierValue": "$.CustomerEndpoint.Address"}
        self.assertEqual(self.run_checker(inbound=wrong_id).returncode, 1)

    def test_customer_attributes_required(self):
        f = copy.deepcopy(INBOUND)
        q = [a for a in f["Actions"] if a["Identifier"] == "q"][0]
        del q["Parameters"]["Attributes"]["CustomerEmail"]
        r = self.run_checker(inbound=f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("CustomerEmail", r.stdout)

    def test_blank_name_fallback_required(self):
        no_compare = copy.deepcopy(INBOUND)
        no_compare["Actions"] = [a for a in no_compare["Actions"] if a["Identifier"] not in ("r", "s")]
        [a for a in no_compare["Actions"] if a["Identifier"] == "q"][0]["Transitions"] = {"NextAction": "d"}
        for k in ("r", "s"):
            del no_compare["Metadata"]["ActionMetadata"][k]
        r = self.run_checker(inbound=no_compare)
        self.assertEqual(r.returncode, 1)
        self.assertIn("blank-name fallback", r.stdout)
        raw = copy.deepcopy(INBOUND)  # fallback writes a JSONPath, not a literal
        [a for a in raw["Actions"] if a["Identifier"] == "s"][0]["Parameters"]["Attributes"] = {
            "CustomerName": "$.Customer.FirstName"}
        self.assertEqual(self.run_checker(inbound=raw).returncode, 1)

    def test_screenpop_customer_fields_first(self):
        missing = copy.deepcopy(SCREENPOP)
        missing["Actions"][0]["Parameters"]["ViewData"]["AttributeBar"] = [
            {"Value": f"$.Attributes.{f}"} for f in ("CustomerName", "CustomerPhone") + FIELDS]
        self.assertEqual(self.run_checker(screenpop=missing).returncode, 1)
        device_first = copy.deepcopy(SCREENPOP)
        device_first["Actions"][0]["Parameters"]["ViewData"]["AttributeBar"] = [
            {"Value": f"$.Attributes.{f}"} for f in FIELDS + CUSTOMER_FIELDS]
        self.assertEqual(self.run_checker(screenpop=device_first).returncode, 1)
        device_only = copy.deepcopy(SCREENPOP)
        device_only["Actions"][0]["Parameters"]["ViewData"]["AttributeBar"] = [
            {"Value": f"$.Attributes.{f}"} for f in FIELDS]
        self.assertEqual(self.run_checker(screenpop=device_only).returncode, 1)

    def test_agentic_cx_action_required(self):
        f = copy.deepcopy(INBOUND)
        del f["Actions"][3]["Parameters"]["AgentConfiguration"]["Alias"]
        r = self.run_checker(inbound=f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Alias", r.stdout)
        f = copy.deepcopy(INBOUND)
        f["Actions"][3]["Parameters"]["AgentConfiguration"]["ApplicationId"] = ""
        self.assertEqual(self.run_checker(inbound=f).returncode, 1)
        f = copy.deepcopy(INBOUND)
        f["Actions"][3]["Type"] = "UNVERIFIED_AGENTIC_CX_ACTION"
        self.assertEqual(self.run_checker(inbound=f).returncode, 1)

    def test_continuation_child_without_node_id(self):
        r = self.run_checker(acxd=ACXD)  # escalate n6 has a nodeId-less continuation child
        self.assertEqual(r.returncode, 0, r.stdout)
        b = copy.deepcopy(ACXD)
        b["nodes"]["n7"] = {"nodeId": "n7", "type": "basic", "childNodes": [copy.deepcopy(CONT)]}
        self.assertEqual(self.run_checker(acxd=b).returncode, 1)
        c = copy.deepcopy(ACXD)
        c["nodes"]["n7"] = {"nodeId": "n7", "type": "basic", "childNodes": [{"conditions": []}]}
        self.assertEqual(self.run_checker(acxd=c).returncode, 1)
        d = copy.deepcopy(ACXD)
        d["nodes"]["n6"]["childNodes"] = [{"conditions": []}]
        self.assertEqual(self.run_checker(acxd=d).returncode, 1)

    def test_terminate_type(self):
        a = copy.deepcopy(ACXD)
        a["nodes"]["n7"] = {"nodeId": "n7", "type": "terminate"}
        self.assertEqual(self.run_checker(acxd=a).returncode, 0)

    def test_user_input_node(self):
        a = copy.deepcopy(ACXD)
        a["nodes"]["n7"] = {"nodeId": "n7", "type": "user_input", "childNodes": [{"nodeId": "n2"}]}
        a["nodes"]["n1"]["childNodes"] = [{"nodeId": "n7"}]
        r = self.run_checker(acxd=a)
        self.assertEqual(r.returncode, 1)
        self.assertIn("user_input", r.stdout)

    def test_mixed_models_rejected(self):
        # Every generative node must use the same model (5.5, or the 4.5 fallback everywhere).
        a = copy.deepcopy(ACXD)
        a["nodes"]["n3"]["metadata"]["generativeText"]["modelType"] = HAIKU_FALLBACK
        r = self.run_checker(acxd=a)
        self.assertEqual(r.returncode, 1)
        self.assertIn("different models", r.stdout)

    def test_fallback_model_everywhere_ok(self):
        a = copy.deepcopy(ACXD)
        a["nodes"]["n2"]["metadata"]["generativeJourney"]["modelType"] = HAIKU_FALLBACK
        for n in ("n3", "n4", "n5"):
            a["nodes"][n]["metadata"]["generativeText"]["modelType"] = HAIKU_FALLBACK
        r = self.run_checker(acxd=a)
        self.assertEqual(r.returncode, 0, r.stdout)
    def test_non_haiku_model(self):
        for node, key in (("n2", "generativeJourney"), ("n3", "generativeText")):
            a = copy.deepcopy(ACXD)
            a["nodes"][node]["metadata"][key]["modelType"] = "anthropic.claude-sonnet-5"
            r = self.run_checker(acxd=a)
            self.assertEqual(r.returncode, 1, node)
            self.assertIn("anthropic.claude-sonnet-5", r.stdout)

    def test_missing_state_modification(self):
        a = copy.deepcopy(ACXD)
        mods = a["nodes"]["n6"]["metadata"]["stateModifications"]
        a["nodes"]["n6"]["metadata"]["stateModifications"] = [m for m in mods if m["name"] != "ServiceType"]
        r = self.run_checker(acxd=a)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ServiceType to {ServiceType:NLX.Local}", r.stdout)
        b = copy.deepcopy(ACXD)
        b["nodes"]["n3"]["metadata"]["generativeText"]["name"] = "Other"
        r = self.run_checker(acxd=b)
        self.assertEqual(r.returncode, 1)
        self.assertIn("generativeText.name ServiceType", r.stdout)

    def test_out_of_scope_exit(self):
        missing = copy.deepcopy(ACXD)
        missing["nodes"]["n2"]["metadata"]["generativeJourney"]["exitConditions"][2]["name"] = "other"
        r = self.run_checker(acxd=missing)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no outOfScope exit condition", r.stdout)
        to_gt = copy.deepcopy(ACXD)  # outOfScope routed into the extraction instead of its escalate node
        to_gt["nodes"]["n2"]["childNodes"][2] = gj_edge(2, "n3")
        r = self.run_checker(acxd=to_gt)
        self.assertEqual(r.returncode, 1)
        self.assertIn("outOfScope exit does not reach", r.stdout)
        wrong_value = copy.deepcopy(ACXD)
        wrong_value["nodes"]["n8"]["metadata"]["stateModifications"][0]["value"]["value"] = "x"
        self.assertEqual(self.run_checker(acxd=wrong_value).returncode, 1)

    def test_out_of_scope_disconnect(self):
        f = copy.deepcopy(INBOUND)
        t = [a for a in f["Actions"] if a["Identifier"] == "t"][0]
        t["Transitions"]["Conditions"][0]["NextAction"] = "d"  # back into the Agentic CX block, not a hang-up
        r = self.run_checker(inbound=f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("DisconnectParticipant", r.stdout)

    def test_missing_gj_condition_edge(self):
        a = copy.deepcopy(ACXD)
        a["nodes"]["n2"]["childNodes"] = [gj_edge(0, "n3")]
        r = self.run_checker(acxd=a)
        self.assertEqual(r.returncode, 1)
        self.assertIn("exit condition 1", r.stdout)

    def test_guardrail_chain(self):
        wrong_route = copy.deepcopy(GUARDRAIL)
        wrong_route["rules"][1]["enforcement"]["behavior"]["flowId"] = "XIntake"
        r = self.run_checker(guardrail=wrong_route)
        self.assertEqual(r.returncode, 1)
        self.assertIn("rule OtherBrand does not route to XOutOfScope", r.stdout)
        output = copy.deepcopy(GUARDRAIL) | {"trigger": "output"}
        self.assertEqual(self.run_checker(guardrail=output).returncode, 1)
        no_keywords = copy.deepcopy(GUARDRAIL)
        no_keywords["rules"][1]["detection"]["keywords"] = []
        self.assertEqual(self.run_checker(guardrail=no_keywords).returncode, 1)
        no_end = copy.deepcopy(OOS)
        no_end["nodes"]["o2"]["metadata"]["stateModifications"] = []
        r = self.run_checker(oos=no_end)
        self.assertEqual(r.returncode, 1)
        self.assertIn("acxd_out_of_scope_flow.json: no escalate node", r.stdout)
        app = {"flows": [{"flowId": "XIntake"}], "settings": {"guardrails": []}}
        r = self.run_checker(app=app)
        self.assertEqual(r.returncode, 1)
        self.assertIn("flows do not contain XOutOfScope", r.stdout)
        self.assertIn("settings.guardrails is empty", r.stdout)
        r = self.run_checker(guardrail=None)
        self.assertEqual(r.returncode, 1)
        self.assertIn("acxd_guardrail.json: missing", r.stdout)

    def test_escalate_needs_message(self):
        # Live conversation 78664ff6: an escalate without messages raised NoMessages.
        for flow, node, kw in ((ACXD, "n6", "acxd"), (OOS, "o2", "oos"), (FALLBACK, "f2", "fallback")):
            bad = copy.deepcopy(flow)
            bad["nodes"][node]["messages"] = []
            r = self.run_checker(**{kw: bad})
            self.assertEqual(r.returncode, 1, kw)
            self.assertIn(f"escalate node {node} has no message", r.stdout)
        blank = copy.deepcopy(ACXD)
        blank["nodes"]["n6"]["messages"] = [{"messageId": "m6", "body": "  "}]
        self.assertEqual(self.run_checker(acxd=blank).returncode, 1)

    def test_fallback_flow(self):
        r = self.run_checker(fallback=None)
        self.assertEqual(r.returncode, 1)
        self.assertIn("acxd_fallback_flow.json: missing", r.stdout)
        no_default = copy.deepcopy(APP)
        del no_default["settings"]["defaultFlows"]["ACXD.Fallback"]
        r = self.run_checker(app=no_default)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ACXD.Fallback None != 'XFallback'", r.stdout)
        not_in_app = copy.deepcopy(APP)
        not_in_app["flows"] = not_in_app["flows"][:2]
        r = self.run_checker(app=not_in_app)
        self.assertEqual(r.returncode, 1)
        self.assertIn("flows do not contain XFallback", r.stdout)
        no_escalate = copy.deepcopy(FALLBACK)
        no_escalate["nodes"]["f2"]["type"] = "basic"
        no_escalate["nodes"]["f2"]["childNodes"] = []
        r = self.run_checker(fallback=no_escalate)
        self.assertEqual(r.returncode, 1)
        self.assertIn("acxd_fallback_flow.json: no escalate node", r.stdout)

    def test_check_wait_time_tool(self):
        def with_prompt(tools):
            a = copy.deepcopy(ACXD)
            gj = a["nodes"]["n2"]["metadata"]["generativeJourney"]
            gj["prompt"] = "checkWaitTime ツールを呼び出してください"
            gj["tools"] = tools
            return a
        tool = {"type": "dataRequest", "dataRequest": {"type": "custom", "dataRequestId": "XCheckWaitTime",
                                                         "toolName": "checkWaitTime"}}
        dr = {"dataRequestId": "XCheckWaitTime",
              "webhook": {"implementation": "inline-static", "code": '{"callbackAvailable": false}'}}
        self.assertEqual(self.run_checker(acxd=with_prompt([tool]), check_wait_time=dr).returncode, 0)
        r = self.run_checker(acxd=with_prompt([]), check_wait_time=dr)
        self.assertEqual(r.returncode, 1)
        self.assertIn("prompt calls checkWaitTime but has no such tool", r.stdout)
        r = self.run_checker(acxd=with_prompt([tool]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("acxd_check_wait_time.json: missing", r.stdout)
        bad = copy.deepcopy(dr)
        bad["webhook"]["code"] = '{"callbackAvailable": "no"}'
        r = self.run_checker(acxd=with_prompt([tool]), check_wait_time=bad)
        self.assertEqual(r.returncode, 1)
        self.assertIn("boolean callbackAvailable", r.stdout)
        # A prompt that never mentions the tool needs neither.
        self.assertEqual(self.run_checker().returncode, 0)

    def test_invalid_json_file(self):
        self.assertEqual(self.run_checker(extra={"broken.json": "{"}).returncode, 1)


if __name__ == "__main__":
    unittest.main()
