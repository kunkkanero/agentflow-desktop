"""Local drafts only. No network, browser control, credentials or project scanning."""
import argparse
import json
from pathlib import Path
import re
import sys


PATTERNS = {
    "local path": r"(?i)(?:[a-z]:[\\/]|\\\\[^\\\s]+\\|/(?:home|users|mnt|private|var|tmp)/|~[/\\])",
    "link or network address": r"(?i)(?:\w+://|www\.|localhost\b|\b(?:\d{1,3}\.){3}\d{1,3}\b)",
    "contact": r"[\w.+-]+@[\w.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d)",
    "identifier": r"(?i)(?<![a-f0-9])(?:[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}|[a-f0-9]{24,})(?![a-f0-9])",
    "private field": r"(?i)(?:af[_-]nonce|(?:session|thread|task|turn)[_-]?id\b|"
                     r"authorization|bearer\s+|cookie\s*[:=]|api[_-]?key|password|"
                     r"(?:token|secret)\s*[:=]|BEGIN [A-Z ]*PRIVATE KEY|gh[pousr]_|sk-[\w-]{12,})",
}


class Hold(ValueError):
    """Safe diagnostic text, independent of input and local file names."""


def review(data):
    """Decide on the same artifact only. The caller verifies the actual receipts."""
    version, threshold = data["artifact"], data["threshold"]
    if not isinstance(version, str) or not version.strip():
        raise Hold("missing artifact")
    if type(threshold) not in (int, float) or not 0 <= threshold <= 100:
        raise Hold("invalid threshold")
    seen, fixes = set(), []
    for role in ("frontend", "backend"):
        row = data[role]
        reviewer = row["reviewer"].strip().casefold()
        if not reviewer or reviewer in seen:
            raise Hold("two distinct reviewers required")
        seen.add(reviewer)
        if row["artifact"] != version or row["state"] != "REPLIED":
            raise Hold(f"{role}: missing final reply for this version")
        why = row["evidence"].strip()
        decision = row["decision"]
        if not why or decision not in ("PASS", "REWORK_REQUIRED"):
            raise Hold(f"{role}: incomplete evidence or decision")
        score, blockers = row["score"], row["open_blockers"]
        if type(score) not in (int, float) or not 0 <= score <= 100:
            raise Hold(f"{role}: invalid score")
        if type(blockers) is not int or blockers < 0:
            raise Hold(f"{role}: invalid blocker count")
        if decision != "PASS" or blockers or score < threshold:
            fixes.append(f"- {role}: {why}")
    if not fixes:
        return "PASS", ""
    return "REWORK", (
        "请在本对话上一版基础上修正以下问题，保留已通过行为。\n"
        + "\n".join(fixes)
        + "\n请返回修订产物、变更摘要、原失败用例的复测结果与未完成项。"
        "只使用合成输入，维持原范围，不部署或调用外部服务。"
    )


def draft(mode, path, blocked):
    raw = path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        raise Hold("empty input")
    if mode == "review":
        state, text = review(json.loads(raw))
    else:
        state = "DRAFT"
        text = "请按以下任务书完成一个可独立复测的版本。\n\n" + raw
    # Scan only what would leave the workspace. Do not echo matches or filenames.
    for label, pattern in PATTERNS.items():
        if re.search(pattern, text):
            raise Hold("check outbound text: " + label)
    if any(word.strip() and word.strip().casefold() in text.casefold() for word in blocked):
        raise Hold("check outbound text: private name")
    return state, text


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=["brief", "review"])
    ap.add_argument("input", type=Path)
    ap.add_argument("--deny-file", type=Path, help="Local names to flag, one per line")
    args = ap.parse_args()
    try:
        blocked = args.deny_file.read_text(encoding="utf-8-sig").splitlines() if args.deny_file else []
        state, text = draft(args.mode, args.input, blocked)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, Hold) else "check input format and availability"
        print("WAIT:", reason, file=sys.stderr)
        return 2
    print(state, file=sys.stderr)
    if text:
        print(text)
    return 1 if state == "REWORK" else 0


if __name__ == "__main__":
    sys.exit(main())
