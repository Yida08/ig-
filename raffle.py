from __future__ import annotations

import argparse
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

import instaloader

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


def extract_shortcode_from_url(post_url: str) -> tuple[str, str]:
    """驗證 IG 貼文或 Reels 網址並擷取 shortcode。"""
    cleaned = post_url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"無效的網址協定：{post_url}")

    host = parsed.netloc.lower()
    if host not in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
        raise ValueError(f"不是有效的 Instagram 網域：{post_url}")

    path_parts = [p for p in parsed.path.split("/") if p]
    for idx, seg in enumerate(path_parts):
        if seg in {"p", "reel", "reels"} and idx + 1 < len(path_parts):
            shortcode = path_parts[idx + 1]
            return cleaned, shortcode

    raise ValueError(f"網址中找不到貼文代碼（需包含 /p/ 或 /reel/）：{post_url}")


def fetch_comments_from_instagram(
    post_url: str,
    session_id: str = "",
    include_replies: bool = False,
    allow_partial: bool = False,
) -> tuple[str, list[CommentRecord], dict]:
    """直接透過貼文網址抓取所有留言，並檢查是否完整無漏抓。"""
    validated_url, shortcode = extract_shortcode_from_url(post_url)

    loader = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        save_metadata=False,
        quiet=True,
    )

    if session_id.strip():
        loader.context._session.cookies.set(
            "sessionid", session_id.strip(), domain=".instagram.com"
        )

    try:
        post = instaloader.Post.from_shortcode(loader.context, shortcode)
    except Exception as exc:
        raise RuntimeError(
            f"無法讀取該則 IG 貼文（可能為私人帳號、貼文不存在，或被 IG 暫時阻擋連線）：{exc}"
        ) from exc

    expected_total = getattr(post, "comments", None)
    records: list[CommentRecord] = []
    seen_comment_ids: set[str] = set()

    try:
        for comment in post.get_comments():
            cid = str(comment.id)
            if cid not in seen_comment_ids:
                seen_comment_ids.add(cid)
                records.append(
                    CommentRecord(
                        comment_id=cid,
                        username=comment.owner.username,
                        text=comment.text or "",
                        timestamp=comment.created_at_utc.isoformat()
                        if getattr(comment, "created_at_utc", None)
                        else "",
                    )
                )

            if include_replies:
                for answer in comment.answers:
                    aid = str(answer.id)
                    if aid not in seen_comment_ids:
                        seen_comment_ids.add(aid)
                        records.append(
                            CommentRecord(
                                comment_id=aid,
                                username=answer.owner.username,
                                text=answer.text or "",
                                timestamp=answer.created_at_utc.isoformat()
                                if getattr(answer, "created_at_utc", None)
                                else "",
                            )
                        )
    except Exception as exc:
        raise RuntimeError(
            f"抓取留言過程中遭到 Instagram 中斷（已抓 {len(records)} 則）：{exc}。"
            "建議在 GitHub Secrets 設定 IG_SESSION_ID 後再執行。"
        ) from exc

    fetch_meta = {
        "shortcode": shortcode,
        "post_owner": post.owner_username,
        "expected_total_comments_reported_by_ig": expected_total,
        "fetched_comments_count": len(records),
        "used_session_login": bool(session_id.strip()),
        "include_replies": include_replies,
    }

    # 防漏抓保護：若 IG 顯示的留言總數明顯高於實際抓到的數量，拒絕在不完整名單下抽獎
    if (
        isinstance(expected_total, int)
        and expected_total > 0
        and len(records) < expected_total
        and not allow_partial
    ):
        raise RuntimeError(
            f"【安全攔截：防止漏抓出錯】IG 顯示此貼文共有 {expected_total} 則留言，"
            f"但程式實際只抓到 {len(records)} 則（未登入狀態常會被 IG 折疊留言）。"
            "請在 GitHub Secrets 設定 IG_SESSION_ID 後重新執行，以確保抓到全部留言。"
        )

    return validated_url, records, fetch_meta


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


def run_raffle_from_url(
    post_url: str,
    session_id: str = "",
    output_dir: Path = Path("raffle_output"),
    required_phrase: str = "一起去嘉中聖晚",
    required_mention_count: int = 3,
    exact_mention_count: bool = True,
    ignore_whitespace: bool = False,
    allow_duplicate_users: bool = False,
    include_replies: bool = False,
    allow_partial: bool = False,
    winner_count: int = 1,
) -> dict:
    validated_url, comments, fetch_meta = fetch_comments_from_instagram(
        post_url=post_url,
        session_id=session_id,
        include_replies=include_replies,
        allow_partial=allow_partial,
    )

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
        "fetch_meta": fetch_meta,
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
        "fetch_meta": fetch_meta,
        "rules": {
            "required_phrase": required_phrase,
            "required_mention_count": required_mention_count,
            "exact_mention_count": exact_mention_count,
            "ignore_whitespace": ignore_whitespace,
            "allow_duplicate_users": allow_duplicate_users,
            "include_replies": include_replies,
            "winner_count": winner_count,
        },
        "summary": {
            "total_comments_fetched": len(comments),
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
        "fetch_meta": fetch_meta,
    }


def parse_bool(val: str) -> bool:
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def main() -> None:
    parser = argparse.ArgumentParser(description="IG Giveaway Raffle Runner (Direct URL)")
    parser.add_argument(
        "--post-url",
        required=True,
        help="Instagram 貼文或 Reels 連結",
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
        "--include-replies",
        default=os.environ.get("INCLUDE_REPLIES", "false"),
        help="是否包含子留言回覆（true/false）",
    )
    parser.add_argument(
        "--allow-partial",
        default=os.environ.get("ALLOW_PARTIAL", "false"),
        help="若抓取筆數少於 IG 顯示總數是否仍強制抽獎（預設 false 保護不漏抓）",
    )
    parser.add_argument(
        "--winners",
        type=int,
        default=int(os.environ.get("WINNER_COUNT", "1")),
        help="中獎人數",
    )
    args = parser.parse_args()

    session_id = os.environ.get("IG_SESSION_ID", "")

    result = run_raffle_from_url(
        post_url=args.post_url,
        session_id=session_id,
        required_phrase=args.phrase,
        required_mention_count=args.mentions,
        exact_mention_count=parse_bool(args.exact_mentions),
        allow_duplicate_users=parse_bool(args.allow_duplicates),
        include_replies=parse_bool(args.include_replies),
        allow_partial=parse_bool(args.allow_partial),
        winner_count=args.winners,
    )

    print("=== 抽獎完成 ===")
    print(f"貼文作者：@{result['fetch_meta']['post_owner']}")
    print(f"IG 顯示留言數：{result['fetch_meta']['expected_total_comments_reported_by_ig']}")
    print(f"實際抓取留言數：{result['summary']['total_comments_fetched']}")
    print(f"符合資格人數（去重後抽獎池）：{result['summary']['unique_eligible_pool']}")
    print("中獎者：")
    for idx, w in enumerate(result["winners"], start=1):
        print(f"  {idx}. @{w.username}｜標記：{w.mentions}｜留言：{w.text}")
    print(f"審核紀錄檔：{result['report_path']}")
    print(f"SHA-256 稽核碼：{result['audit_sha256']}")


if __name__ == "__main__":
    main()
