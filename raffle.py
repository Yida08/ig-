from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9._])@([A-Za-z0-9._]{1,30})")


@dataclass(frozen=True)
class CommentRecord:
    comment_id: str
    username: str
    text: str
    timestamp: str = ""


@dataclass
class EvaluationResult:
    comment_id: str
    username: str
    text: str
    has_required_phrase: bool
    mentions: list[str]
    mention_count: int
    is_eligible: bool
    reason: str


def validate_ig_post_url(post_url: str) -> str:
    cleaned = post_url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"無效的網址協定：{post_url}")

    host = parsed.netloc.lower()
    if host not in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
        raise ValueError(f"不是有效的 Instagram 網域：{post_url}")

    path_parts = [p for p in parsed.path.split("/") if p]
    valid_segments = {"p", "reel", "reels"}
    if not any(seg in valid_segments for seg in path_parts):
        raise ValueError(
            f"網址路徑不像貼文或 Reels 連結（需包含 /p/ 或 /reel/）：{post_url}"
        )

    return cleaned


def extract_mentions(text: str) -> list[str]:
    return MENTION_PATTERN.findall(text)


def normalize_text(text: str, ignore_whitespace: bool = False) -> str:
    normalized = text.replace("\u3000", " ")
    if ignore_whitespace:
        normalized = re.sub(r"\s+", "", normalized)
    return normalized


def evaluate_comment(
    record: CommentRecord,
    required_phrase: str = "一起去嘉中聖晚",
    required_mention_count: int = 3,
    exact_mention_count: bool = True,
    ignore_whitespace: bool = False,
) -> EvaluationResult:
    username = record.username.strip().lstrip("@")
    raw_text = record.text or ""

    check_text = normalize_text(raw_text, ignore_whitespace=ignore_whitespace)
    check_phrase = normalize_text(required_phrase, ignore_whitespace=ignore_whitespace)

    has_phrase = check_phrase in check_text
    mentions = extract_mentions(raw_text)
    mention_count = len(mentions)

    if exact_mention_count:
        mentions_ok = mention_count == required_mention_count
    else:
        mentions_ok = mention_count >= required_mention_count

    reasons: list[str] = []
    if not username:
        reasons.append("缺少留言者帳號")
    if not has_phrase:
        reasons.append(f"未包含指定文字「{required_phrase}」")
    if not mentions_ok:
        comparator = "剛好" if exact_mention_count else "至少"
        reasons.append(
            f"@標記數量為 {mention_count}，不符合{comparator} {required_mention_count} 個"
        )

    is_eligible = len(reasons) == 0
    reason_str = "符合資格" if is_eligible else "；".join(reasons)

    return EvaluationResult(
        comment_id=record.comment_id,
        username=username,
        text=raw_text,
        has_required_phrase=has_phrase,
        mentions=mentions,
        mention_count=mention_count,
        is_eligible=is_eligible,
        reason=reason_str,
    )


def deduplicate_eligible_users(
    evaluations: Iterable[EvaluationResult],
    allow_duplicate_users: bool = False,
) -> list[EvaluationResult]:
    seen_users: set[str] = set()
    pool: list[EvaluationResult] = []

    for item in evaluations:
        if not item.is_eligible:
            continue

        user_key = item.username.lower()
        if not allow_duplicate_users and user_key in seen_users:
            continue

        seen_users.add(user_key)
        pool.append(item)

    return pool


def draw_winners(
    pool: list[EvaluationResult],
    winner_count: int = 1,
) -> list[EvaluationResult]:
    if winner_count <= 0:
        raise ValueError("中獎人數必須大於 0")
    if len(pool) < winner_count:
        raise ValueError(
            f"符合資格人數（{len(pool)}）少於欲抽出人數（{winner_count}），無法抽獎"
        )

    candidates = list(pool)
    for i in range(len(candidates) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        candidates[i], candidates[j] = candidates[j], candidates[i]

    return candidates[:winner_count]


def load_comments_from_json(file_path: Path) -> list[CommentRecord]:
    data = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("JSON 頂層結構必須為陣列（list）")

    records: list[CommentRecord] = []
    for idx, item in enumerate(data, start=1):
        records.append(
            CommentRecord(
                comment_id=str(item.get("comment_id") or item.get("id") or f"c_{idx}"),
                username=str(item.get("username") or item.get("from") or ""),
                text=str(item.get("text") or item.get("message") or ""),
                timestamp=str(item.get("timestamp") or item.get("created_time") or ""),
            )
        )
    return records


def load_comments_from_csv(file_path: Path) -> list[CommentRecord]:
    records: list[CommentRecord] = []
    with file_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=1):
            records.append(
                CommentRecord(
                    comment_id=str(row.get("comment_id") or row.get("id") or f"c_{idx}"),
                    username=str(row.get("username") or ""),
                    text=str(row.get("text") or ""),
                    timestamp=str(row.get("timestamp") or ""),
                )
            )
    return records


def run_raffle(
    post_url: str,
    comments_file: Path,
    output_dir: Path = Path("raffle_output"),
    required_phrase: str = "一起去嘉中聖晚",
    required_mention_count: int = 3,
    exact_mention_count: bool = True,
    ignore_whitespace: bool = False,
    allow_duplicate_users: bool = False,
    winner_count: int = 1,
) -> dict:
    validated_url = validate_ig_post_url(post_url)

    if not comments_file.exists():
        raise FileNotFoundError(f"找不到留言檔案：{comments_file}")

    suffix = comments_file.suffix.lower()
    if suffix == ".json":
        comments = load_comments_from_json(comments_file)
    elif suffix == ".csv":
        comments = load_comments_from_csv(comments_file)
    else:
        raise ValueError(f"不支援的檔案格式：{suffix}（請使用 .json 或 .csv）")

    evaluations = [
        evaluate_comment(
            record=c,
            required_phrase=required_phrase,
            required_mention_count=required_mention_count,
            exact_mention_count=exact_mention_count,
            ignore_whitespace=ignore_whitespace,
        )
        for c in comments
    ]

    pool = deduplicate_eligible_users(
        evaluations=evaluations,
        allow_duplicate_users=allow_duplicate_users,
    )
    winners = draw_winners(pool=pool, winner_count=winner_count)

    audit_payload = {
        "post_url": validated_url,
        "required_phrase": required_phrase,
        "required_mention_count": required_mention_count,
        "exact_mention_count": exact_mention_count,
        "total_comments": len(comments),
        "eligible_pool_size": len(pool),
        "winners": [asdict(w) for w in winners],
        "evaluations": [asdict(e) for e in evaluations],
    }
    audit_json_str = json.dumps(audit_payload, ensure_ascii=False, sort_keys=True)
    audit_sha256 = hashlib.sha256(audit_json_str.encode("utf-8")).hexdigest()

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    report_path = output_dir / f"raffle_result_{stamp}.json"

    final_report = {
        "drawn_at_utc": datetime.now(timezone.utc).isoformat(),
        "post_url": validated_url,
        "rules": {
            "required_phrase": required_phrase,
            "required_mention_count": required_mention_count,
            "exact_mention_count": exact_mention_count,
            "ignore_whitespace": ignore_whitespace,
            "allow_duplicate_users": allow_duplicate_users,
            "winner_count": winner_count,
        },
        "summary": {
            "total_comments": len(comments),
            "eligible_comments": sum(1 for e in evaluations if e.is_eligible),
            "unique_eligible_pool": len(pool),
            "winners_count": len(winners),
        },
        "winners": [asdict(w) for w in winners],
        "audit_sha256": audit_sha256,
        "all_evaluations": [asdict(e) for e in evaluations],
    }

    report_path.write_text(
        json.dumps(final_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "report_path": str(report_path),
        "audit_sha256": audit_sha256,
        "winners": winners,
        "summary": final_report["summary"],
    }


def parse_bool(val: str) -> bool:
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def main() -> None:
    parser = argparse.ArgumentParser(description="IG Giveaway Raffle Runner")
    parser.add_argument(
        "--post-url",
        default=os.environ.get("POST_URL", "https://www.instagram.com/p/EXAMPLE_POST_ID/"),
        help="Instagram 貼文或 Reels 連結",
    )
    parser.add_argument(
        "--comments-file",
        default=os.environ.get("COMMENTS_FILE", "sample_comments.json"),
        help="留言 JSON 或 CSV 檔案路徑",
    )
    parser.add_argument(
        "--phrase",
        default=os.environ.get("REQUIRED_PHRASE", "一起去嘉中聖晚"),
        help="指定留言文字",
    )
    parser.add_argument(
        "--mentions",
        type=int,
        default=int(os.environ.get("REQUIRED_MENTION_COUNT", "3")),
        help="@ 標記數量",
    )
    parser.add_argument(
        "--exact-mentions",
        default=os.environ.get("EXACT_MENTION_COUNT", "true"),
        help="是否需剛好符合 @ 數量（true/false）",
    )
    parser.add_argument(
        "--allow-duplicates",
        default=os.environ.get("ALLOW_DUPLICATE_USERS", "false"),
        help="是否允許同一帳號重複計入（true/false）",
    )
    parser.add_argument(
        "--winners",
        type=int,
        default=int(os.environ.get("WINNER_COUNT", "1")),
        help="中獎人數",
    )
    args = parser.parse_args()

    result = run_raffle(
        post_url=args.post_url,
        comments_file=Path(args.comments_file),
        required_phrase=args.phrase,
        required_mention_count=args.mentions,
        exact_mention_count=parse_bool(args.exact_mentions),
        allow_duplicate_users=parse_bool(args.allow_duplicates),
        winner_count=args.winners,
    )

    print("=== 抽獎完成 ===")
    print(f"總留言數：{result['summary']['total_comments']}")
    print(f"符合資格人數（去重後抽獎池）：{result['summary']['unique_eligible_pool']}")
    print("中獎者：")
    for idx, w in enumerate(result["winners"], start=1):
        print(f"  {idx}. @{w.username}｜標記：{w.mentions}｜留言：{w.text}")
    print(f"審核紀錄檔：{result['report_path']}")
    print(f"SHA-256 稽核碼：{result['audit_sha256']}")


if __name__ == "__main__":
    main()
