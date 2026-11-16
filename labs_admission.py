"""Local request validation and code/evidence generation; never connects to Labs."""
from __future__ import annotations

import argparse
from datetime import date, datetime
import hashlib
import json
import pprint
from pathlib import Path
import re
import secrets
from zoneinfo import ZoneInfo

SCHEMA = "labs-admission/v2"
ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = Path(__file__).with_name("labs_admission_template.py")
REPORT_OWNER = {"thread_id": "01a0f8b9-4712-7a00-b029-2c5e0d29d880", "host_id": "local"}
SESSION_CONSTRAINTS = ROOT / "reference/research-session-constraints.json"


def require_new_request_permission(request):
    """Apply current requester policy before validating or generating new work.

    Historical result recording remains available. Request prefixes also catch
    existing session aliases and accidental requester-ID transcription errors.
    """
    sessions = json.loads(SESSION_CONSTRAINTS.read_text(encoding="utf-8"))["sessions"]
    thread_id = request["requester"]["thread_id"]
    external_id = request["external_request_id"].casefold()
    for session_id, policy in sessions.items():
        if policy.get("new_labs_requests_allowed") is not False:
            continue
        prefixes = policy.get("labs_request_prefixes", [])
        if thread_id == session_id or any(external_id.startswith(p.casefold()) for p in prefixes):
            raise ValueError(
                "NEW_LABS_REQUEST_DISABLED_BY_SESSION_POLICY: "
                f"{session_id} 的新Labs申请权限已撤销；沿官方元数据和已有实测继续研究，"
                "不得从旧goal恢复申请。历史结果登记及在途证据保留。"
            )


def keys(value, allowed, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    extra = set(value) - set(allowed)
    if extra:
        raise ValueError(f"{label}: unsupported keys {sorted(extra)}; no custom diagnostics")


def text(value, label, maximum=200):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{label} must be a nonempty string of at most {maximum} characters")
    return value


def validate(request):
    keys(request, {"schema_version", "request_id", "external_request_id", "received_at", "requester",
                   "dataset_id", "requested_scope", "requested_period", "fields", "mechanism",
                   "signal_mode", "pair_check", "membership_cache", "history_evidence_paths"}, "request")
    if request.get("schema_version") != SCHEMA:
        raise ValueError(f"schema_version must be {SCHEMA}")
    if request.get("request_id") is not None and not re.fullmatch(r"[A-Za-z0-9_+\-]{1,180}", request["request_id"]):
        raise ValueError("request_id contains unsafe characters")
    text(request.get("external_request_id"), "external_request_id", 120)
    dataset = text(request.get("dataset_id"), "dataset_id", 100)
    if not re.fullmatch(r"[A-Za-z0-9_]+", dataset):
        raise ValueError("dataset_id contains unsafe characters")
    if request.get("mechanism") is not None:
        text(request["mechanism"], "mechanism", 160)
    if "signal_mode" in request:
        raise ValueError("signal_mode is not a measurement setting; omit it from the request")
    requester = request.get("requester")
    keys(requester, {"thread_id", "host_id"}, "requester")
    text(requester.get("thread_id"), "requester.thread_id", 100)
    text(requester.get("host_id"), "requester.host_id", 100)
    scope = request.get("requested_scope")
    keys(scope, {"instrument_type", "region", "universe", "delay"}, "requested_scope")
    if scope.get("instrument_type") != "EQUITY":
        raise ValueError("this fixed admission template supports EQUITY")
    for key in ("region", "universe"):
        if not re.fullmatch(r"[A-Z0-9_]+", text(scope.get(key), f"requested_scope.{key}", 40)):
            raise ValueError(f"invalid {key}")
    if type(scope.get("delay")) is not int or scope["delay"] not in {0, 1}:
        raise ValueError("delay must be the explicit supported value 0 or 1")
    period = request.get("requested_period")
    keys(period, {"start", "end"}, "requested_period")
    try:
        start, end = (date.fromisoformat(period[k]) for k in ("start", "end"))
    except (KeyError, TypeError, ValueError):
        raise ValueError("explicit start/end dates YYYY-MM-DD are required") from None
    if start > end:
        raise ValueError("start must not be after end")
    fields = request.get("fields")
    if not isinstance(fields, list) or not 1 <= len(fields) <= 10:
        raise ValueError("a request contains 1..10 fields from one dataset and Scope")
    ids = []
    for field in fields:
        keys(field, {"id", "type", "raw", "aggregate", "expected_domain", "domain_basis",
                     "domain_source_ref", "timing_note", "timing_source_ref"}, "field")
        fid = text(field.get("id"), "field.id", 120)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", fid):
            raise ValueError("invalid field ID")
        ids.append(fid)
        if field.get("type") not in {"MATRIX", "VECTOR"}:
            raise ValueError(f"{fid}: preserve the official MATRIX/VECTOR source type")
        if field.get("raw", False) is not False:
            raise ValueError(f"{fid}: raw is fixed to false by the template; omit raw (legacy false accepted)")
        aggregate = field.get("aggregate")
        if field["type"] == "VECTOR" and aggregate not in {"mean", "sum", "max"}:
            raise ValueError(f"{fid}: VECTOR requires one planned mean/sum/max aggregate")
        if field["type"] == "MATRIX" and aggregate is not None:
            raise ValueError(f"{fid}: MATRIX aggregate must be null or omitted")
        # Legacy neutral defaults remain readable; semantic assertions belong in source evidence.
        if field.get("expected_domain", "numeric") != "numeric" or field.get("domain_basis", "unknown") != "unknown":
            raise ValueError(f"{fid}: domain settings are no longer requester configurable; use source evidence")
        for key in ("domain_source_ref", "timing_note", "timing_source_ref"):
            if key in field:
                raise ValueError(f"{fid}: {key} belongs in history_evidence_paths, not execution configuration")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate fields")
    pair = request.get("pair_check")
    if pair is not None:
        keys(pair, {"kind", "numerator", "denominator"}, "pair_check")
        if pair.get("kind") not in {"co_observed", "subset", "ratio"}:
            raise ValueError("pair_check supports co_observed, subset or ratio only")
        if pair.get("numerator") not in ids or pair.get("denominator") not in ids or pair["numerator"] == pair["denominator"]:
            raise ValueError("pair_check requires two distinct requested fields")
    cache = request.get("membership_cache")
    if cache is not None:
        raise ValueError("membership_cache is not requester configurable; fixed measurement uses the loaded panel")
    history = request.get("history_evidence_paths", [])
    if not isinstance(history, list) or not all(isinstance(x, str) and x for x in history):
        raise ValueError("history_evidence_paths must be saved evidence paths")
    return request


def load(path):
    return validate(json.loads(Path(path).read_text(encoding="utf-8-sig")))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def emit(request, output):
    validate(request)
    config = {k: request[k] for k in ("schema_version", "request_id", "dataset_id", "requested_scope",
                                    "requested_period", "pair_check") if k in request}
    config["fields"] = [{k: v for k, v in field.items() if k in {"id", "type", "aggregate"}} for field in request["fields"]]
    config["output"] = (request.get("request_id") or "labs_admission_" + hashlib.sha256(request["external_request_id"].encode()).hexdigest()[:12]) + ".json"
    code = TEMPLATE.read_text(encoding="utf-8").replace(
        "# __CONFIG__", "CONFIG = " + pprint.pformat(config, width=110, sort_dicts=False)
    ).replace(
        "'__REQUEST_ID__'", repr(request.get("request_id") or request["external_request_id"])
    )
    compile(code, str(output), "exec")
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    Path(output).write_text(code, encoding="utf-8")
    return Path(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("validate", "emit", "prepare", "record"):
        p = sub.add_parser(command)
        p.add_argument("--request", required=True, type=Path)
        if command == "emit":
            p.add_argument("--output", required=True, type=Path)
        if command == "prepare":
            p.add_argument("--root", type=Path, default=ROOT / "tracking/labs_field_profiles")
        if command == "record":
            p.add_argument("--script", required=True, type=Path)
            p.add_argument("--screenshot", required=True, type=Path)
            p.add_argument("--outcome", required=True, choices=("measured", "execution_error", "reused"))
            p.add_argument("--raw", type=Path, help="Optional already obtained local JSON; no export/recovery is initiated")
    args = parser.parse_args(argv)
    request = load(args.request)
    if args.command in {"validate", "emit", "prepare"}:
        require_new_request_permission(request)
    if args.command == "validate":
        print("valid: fixed four-part admission request")
    elif args.command == "emit":
        print(emit(request, args.output))
    elif args.command == "prepare":
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        request["request_id"] = f"labs_{now.strftime('%Y%m%dT%H%M%S%z')}_{request['dataset_id']}_{secrets.token_hex(4)}"
        request["received_at"] = now.isoformat(timespec="seconds")
        folder = args.root / request["request_id"]
        folder.mkdir(parents=True, exist_ok=False)
        write_json(folder / "request.json", request)
        emit(request, folder / "script.py")
        print(folder)
    else:
        folder = args.request.resolve().parent
        if args.raw is not None:
            raw = json.loads(args.raw.read_text(encoding="utf-8-sig"))
            if (raw.get("schema_version") != SCHEMA or raw.get("request_id") != request.get("request_id")
                    or raw.get("requested_scope") != request["requested_scope"]
                    or [f.get("id") for f in raw.get("fields", [])] != [f["id"] for f in request["fields"]]):
                raise ValueError("local raw JSON does not match this request and actual template output")
        artifacts = {}
        for name, path in (("script", args.script), ("screenshot", args.screenshot), ("raw", args.raw)):
            artifacts[name] = None if path is None else {"path": path.resolve().as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        manifest = {"schema_version": SCHEMA, "request_id": request.get("request_id"),
                    "service_status": args.outcome, "evidence_kind": "labs_summary" if args.raw is None else "labs_raw",
                    "requested_scope": request["requested_scope"], "observed_scope": None,
                    "recorded_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
                    "artifacts": artifacts, "requester": request["requester"],
                    "report_owner": dict(REPORT_OWNER), "report_state": "pending_report_owner_analysis"}
        write_json(folder / "evidence.json", manifest)
        screenshot = artifacts["screenshot"]["path"]
        message = (f"LABS_ADMISSION_SCREENSHOT\nrequest_id={request.get('request_id')}\n"
                   f"service_status={args.outcome}; evidence_kind={manifest['evidence_kind']}\n"
                   f"![Labs admission screenshot]({screenshot})\nScreenshot: {screenshot}\n"
                   f"Evidence: {(folder / 'evidence.json').as_posix()}\n"
                   f"Request: {args.request.resolve().as_posix()}\n"
                   f"Original requester: {request['requester']['thread_id']} ({request['requester']['host_id']})\n"
                   "本消息只发给唯一报告会话；该会话结合官方定义按研究技能十问分析，每字段至少推荐5个经济机制，保存报告和最小结构化结果并同步检索历史。"
                   "报告与原图引用只落盘到本请求目录，由GM及原请求者自行读取，不发送报告或完成通知。其他研究员不用写画像报告。"
                   "报告只记录事实、解释、假设和信息缺口，不作准入或机制去留判断；截图交付不授权模拟或提交。")
        write_json(folder / "delivery.json", {"request_id": request.get("request_id"),
                   "target_thread_id": REPORT_OWNER["thread_id"], "host_id": REPORT_OWNER["host_id"],
                   "original_requester": request["requester"],
                   "status": "pending", "sent_at": None, "message": message, "tool_receipt": None})
        print(message)


if __name__ == "__main__":
    main()
