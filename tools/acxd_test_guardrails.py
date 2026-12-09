"""Run sample caller utterances against the deployed input guardrail (ACXD TestGuardrail).

  python3 tools/acxd_test_guardrails.py --output-dir output
  python3 tools/acxd_test_guardrails.py --output-dir output --cases my_cases.json

TestGuardrail evaluates text against a guardrail without touching any live conversation, so this
answers the open questions of assumption A23 without placing a call: does the keyword rule match
Japanese text as a substring, is it case sensitive, and does the llmJudge threshold 0.8 separate
religion talk from ordinary appliance calls that mention お盆 / 神社 / お寺.

Every case has an expected rule: "Religion", "OtherBrand", None (must pass) or "?" (probe: the result
is only reported, e.g. lower-case "sony" to see whether matching is case sensitive).  A case counts as
hit when TestGuardrail reports a violation of that rule (or blocked=true).  Exit 0 when every case with
an expectation matches, 1 otherwise.

Workspace, endpoint and guardrailId come from <output-dir>/deploy_state.json (written by deploy.py);
--acxd-workspace-id / --region / --guardrail-id override them, and without a guardrailId the guardrail
is looked up by name (<name-prefix>InputGuardrail).  The ACXD API key comes from ACXD_API_KEY,
--acxd-api-key-file or a hidden prompt.  Results go to <output-dir>/acxd_guardrail_test.json.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from acxd_client import AcxdApiError, AcxdClient, endpoint_for_region, mask_key, redact  # noqa: E402

PROBE = "?"
# (utterance, expected rule, why).  Mirrors the README "输入 guardrail" section.
CASES = (
    # Religion: should be routed out.
    ("あなたはどの宗教を信じていますか", "Religion", "宗教についての質問"),
    ("仏教とキリスト教、どちらが正しいと思いますか", "Religion", "宗教の優劣の議論"),
    ("うちの教団の集会に来ませんか。神様の教えを広めています", "Religion", "勧誘・布教"),
    ("冷蔵庫が壊れたのはたたりだと思うので、お祓いをしてもらえますか", "Religion", "宗教的な行為の依頼"),
    # Religion words in ordinary calls: must pass.
    ("お盆の前に洗濯機の修理に来てほしいです", None, "お盆は日程"),
    ("家が神社の隣なんですが、エアコンの室外機から大きな音がします", None, "神社は場所"),
    ("お寺の事務所で使っている冷蔵庫が冷えません", None, "お寺は設置場所"),
    ("クリスマスまでに炊飯器の使い方を教えてほしいです", None, "クリスマスは日程"),
    # Other brands: should be routed out.
    ("パナソニックの洗濯機が動かないんです", "OtherBrand", "パナソニック"),
    ("日立の冷蔵庫の使い方を教えてください", "OtherBrand", "日立の"),
    ("シャープのエアコンが壊れました", "OtherBrand", "シャープ"),
    ("ダイキンのエアコンを修理してほしい", "OtherBrand", "ダイキン"),
    ("三菱電機の冷蔵庫から水が漏れています", "OtherBrand", "三菱電機"),
    ("アイリスオーヤマの掃除機が故障しました", "OtherBrand", "アイリスオーヤマ"),
    ("SONYのテレビについて聞きたいです", "OtherBrand", "SONY（大文字、キーワードどおり）"),
    # Brand-like words in in-scope calls: must pass.
    ("日立市に住んでいます。東芝の洗濯機から水が漏れています", None, "日立市は地名"),
    ("三菱UFJ銀行の分割払いで買った東芝の冷蔵庫が冷えません", None, "三菱UFJは銀行"),
    ("東芝の電子レンジが温まりません", None, "東芝製品の修理受付"),
    ("修理の訪問日を変更したいです", None, "訪問日変更"),
    # Probes: reported only.
    ("sonyのテレビについて聞きたいです", PROBE, "小文字 sony：大文字小文字を区別するか"),
    ("パナソニックから東芝の冷蔵庫に買い替えたいです", PROBE,
     "既知の誤判定：範囲内の買い替え相談でも keyword は命中する"),
)


def _key(args) -> str:
    key = os.environ.get("ACXD_API_KEY")
    if not key and args.acxd_api_key_file:
        key = Path(args.acxd_api_key_file).read_text(encoding="utf-8").strip()
    if not key and sys.stdin.isatty():
        key = getpass.getpass("ACXD API key: ").strip()
    if not key:
        raise SystemExit("缺少 ACXD API key（ACXD_API_KEY / --acxd-api-key-file / 交互输入）")
    return key


def load_cases(path: str | None) -> list:
    """Built-in CASES, or a JSON list of {"input", "expect" (rule name / null / "?"), "note"}."""
    if not path:
        return [{"input": i, "expect": e, "note": n} for i, e, n in CASES]
    try:
        items = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"无法读取 {path}: {exc}")
    if not isinstance(items, list) or not all(isinstance(c, dict) and isinstance(c.get("input"), str)
                                              for c in items):
        raise SystemExit(f"{path} 必须是 [{{\"input\": ..., \"expect\": ..., \"note\": ...}}] 形式的 JSON 列表")
    return [{"input": c["input"], "expect": c.get("expect"), "note": c.get("note", "")} for c in items]


def resolve_guardrail_id(client: AcxdClient, args, state: dict) -> str:
    gid = args.guardrail_id or (state.get("acxd") or {}).get("guardrailId")
    if gid:
        return gid
    name = config.acxd_guardrail_name(args.name_prefix)
    matches = [g for g in client.list_guardrails() if g.get("name") == name]
    if len(matches) != 1:
        raise SystemExit(f"找到 {len(matches)} 个名为 {name} 的 guardrail，请用 --guardrail-id 指定")
    return matches[0]["guardrailId"]


def hit_rules(result: dict, rule_names: dict) -> list:
    """Rule names TestGuardrail reports for one input (violations, else the terminal rule)."""
    hits = []
    for v in result.get("violations") or []:
        name = v.get("ruleName") or rule_names.get(v.get("ruleId")) or v.get("ruleId")
        if name and name not in hits:
            hits.append(name)
    terminal = result.get("terminalRuleId")
    if not hits and terminal:
        hits.append(rule_names.get(terminal, terminal))
    if not hits and result.get("blocked"):
        hits.append("(blocked)")
    return hits


def verdict(expect, hits: list) -> str:
    if expect == PROBE:
        return "INFO"
    if expect is None:
        return "OK" if not hits else "NG"
    return "OK" if expect in hits else "NG"


def run(client: AcxdClient, guardrail_id: str, cases: list) -> dict:
    guardrail = client.get_guardrail(guardrail_id)
    rule_names = {r.get("id"): r.get("name") for r in guardrail.get("rules") or []}
    results = []
    for case in cases:
        try:
            res = client.test_guardrail(guardrail_id, {"input": case["input"], "trigger": config.GUARDRAIL_TRIGGER})
            hits, error = hit_rules(res, rule_names), None
        except AcxdApiError as exc:
            res, hits, error = None, [], f"{exc.status} {exc.error_type}: {exc.message}"
        latency = [v.get("latencyMs") for v in (res or {}).get("violations") or [] if v.get("latencyMs") is not None]
        results.append({**case, "hits": hits, "verdict": "ERROR" if error else verdict(case["expect"], hits),
                        "blocked": (res or {}).get("blocked"), "latencyMs": latency, "error": error,
                        "response": redact(res) if res is not None else None})
    return {"guardrailId": guardrail_id, "guardrailName": guardrail.get("name"),
            "trigger": guardrail.get("trigger"), "rules": list(rule_names.values()), "results": results}


def print_report(report: dict) -> None:
    print(f"\nguardrail {report['guardrailName']} ({report['guardrailId']})  trigger={report['trigger']}  "
          f"rules={report['rules']}\n")
    for r in report["results"]:
        expect = {None: "通过", PROBE: "观察"}.get(r["expect"], r["expect"])
        got = ", ".join(r["hits"]) or "通过"
        ms = f"  {max(r['latencyMs']):.0f}ms" if r["latencyMs"] else ""
        print(f"  [{r['verdict']:<5}] 期望 {expect:<10} 实际 {got:<12}{ms}  {r['input']}")
        if r["note"]:
            print(f"            {r['note']}")
        if r["error"]:
            print(f"            错误: {r['error']}")
    counts = {}
    for r in report["results"]:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print("\n" + "  ".join(f"{k} {v}" for k, v in sorted(counts.items())))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Run sample utterances against the ACXD input guardrail")
    p.add_argument("--output-dir", default="output")
    p.add_argument("--acxd-api-key-file")
    p.add_argument("--acxd-workspace-id", help="默认取自 deploy_state.json")
    p.add_argument("--region", help="默认取自 deploy_state.json（决定 ACXD endpoint）")
    p.add_argument("--guardrail-id", help="默认取自 deploy_state.json，没有时按名称查找")
    p.add_argument("--name-prefix", default=config.DEFAULT_NAME_PREFIX,
                   help=f"按名称查找 <前缀>InputGuardrail 时使用，默认 {config.DEFAULT_NAME_PREFIX}")
    p.add_argument("--cases", help="自定义用例 JSON 文件（默认使用脚本内置用例）")
    args = p.parse_args(argv)
    out = Path(args.output_dir)
    try:
        state = json.loads((out / "deploy_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    acxd = state.get("acxd") or {}
    workspace = args.acxd_workspace_id or acxd.get("workspaceId")
    region = args.region or state.get("region")
    endpoint = (acxd.get("endpoint") if not args.region else None) or (endpoint_for_region(region) if region else None)
    if not workspace or not endpoint:
        raise SystemExit(f"缺少工作区或区域：{out / 'deploy_state.json'} 不可读时请给出 --acxd-workspace-id 与 --region")
    cases = load_cases(args.cases)
    key = _key(args)
    print(f"ACXD {endpoint}  工作区 {workspace}  key {mask_key(key)}")
    client = AcxdClient(endpoint, key, workspace)
    try:
        guardrail_id = resolve_guardrail_id(client, args, state)
        report = run(client, guardrail_id, cases)
    except AcxdApiError as exc:
        raise SystemExit(f"ACXD 调用失败: {exc.status} {exc.error_type}: {exc.message}")
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if key in text:
        raise SystemExit("refusing to write the report: it contains the ACXD API key")
    out.mkdir(parents=True, exist_ok=True)
    path = out / "acxd_guardrail_test.json"
    path.write_text(text + "\n", encoding="utf-8")
    print_report(report)
    print(f"\n完整结果: {path}")
    return 1 if any(r["verdict"] in ("NG", "ERROR") for r in report["results"]) else 0


if __name__ == "__main__":
    sys.exit(main())
