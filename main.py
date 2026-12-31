#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PC28 Telegram follow-betting worker. Version 22.

Conservative correlation using Telegram event timestamps (not cross-chat message
IDs), durable send locks, buffered winner lists, and name-only settlement.
Telegram live operation is not claimed tested.
"""
from __future__ import annotations

import asyncio
import json
import hashlib
import logging
import os
import re
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import Any

VERSION = 22
TZ = ZoneInfo("Asia/Taipei")
BET_CHAT = os.getenv("BET_CHAT", "fgyl20")
RESULT_CHAT = os.getenv("RESULT_CHAT", "@pc28")
USER_NAME = os.getenv("USER_NAME", "❄️❄️雪雪爆款")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
AUTO_BET_ENABLED = os.getenv("AUTO_BET_ENABLED", "false").strip().lower() == "true"
DAILY_REPORT_HOUR = 20
DAILY_REPORT_MINUTE = 0
PAYOUT_MULTIPLIERS = {
    8: 22.0, 9: 18.0, 10: 15.7, 11: 14.4, 12: 13.3,
    13: 13.1, 14: 13.1, 15: 13.3, 16: 14.4, 17: 15.7,
    18: 18.0, 20: 27.0,
}

# 四关投注金额：按用户最终确认的金额表执行。
BET_STAKES = {
    1: {8: 743, 9: 908, 10: 1041, 11: 1135, 12: 1229, 13: 1248,
        14: 1248, 15: 1229, 16: 1135, 17: 1041, 18: 908, 20: 605},
    2: {8: 3877, 9: 4738, 10: 5433, 11: 5923, 12: 6413, 13: 6511,
        14: 6511, 15: 6413, 16: 5923, 17: 5433, 18: 4738, 20: 3159},
    3: {8: 17096, 9: 20895, 10: 23957, 11: 26119, 12: 28280, 13: 28711,
        14: 28711, 15: 28280, 16: 26119, 17: 23957, 18: 20895, 20: 13930},
    4: {8: 72857, 9: 89047, 10: 102093, 11: 111309, 12: 120515, 13: 122355,
        14: 122355, 15: 120515, 16: 111309, 17: 102093, 18: 89047, 20: 59365},
}
BET_TOTALS = {level: sum(stakes.values()) for level, stakes in BET_STAKES.items()}
BET_LEVELS = {level: (f"第{level}关", f"第{level}关", BET_TOTALS[level])
              for level in BET_STAKES}


def command_for(level: int = 1) -> str:
    if level not in BET_STAKES:
        raise ValueError(f"无效投注关数：{level}")
    return " ".join(f"{value}/{amount}" for value, amount in BET_STAKES[level].items())


def stake_for(level: int) -> int:
    return BET_TOTALS[level]

SUCCESS_WORDS = ("下注成功", "投注成功")
FAILURE_WORDS = ("下注失败", "投注失败", "余额不足", "余额不够",
                 "投注拒绝", "下注拒绝", "已封盘", "已经封盘")
WINNER_TITLE = "恭喜在Wp28游戏中获胜的用户"
OUTSTANDING = {"sending", "sent", "send_uncertain"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("pc28-monitor")


def event_ts(value: Any = None) -> float:
    """Convert a Telegram datetime or numeric timestamp to UTC epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).timestamp()
    return time.time()


def parse_issue(text: str | None) -> int | None:
    """Parse a numeric game issue, but never mistake a hash prefix for one.

    Winner lists can contain IDs like 868d0c09f008678a8c3e2a0ce363e871.
    The old expression returned 868, which prevented the list from matching
    the numeric stop notice. Hash IDs are intentionally returned as None;
    attach_winner then uses the conservative unique-pending-round match.
    """
    t = text or ""
    m = re.search(r"期号\s*[:：]?\s*(\d+)(?![0-9A-Fa-f])", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:📢\s*)?第?\s*(\d+)\s*期", t)
    return int(m.group(1)) if m else None


def parse_stop(text: str | None) -> int | None:
    t = text or ""
    patterns = (
        r"第?\s*(\d+)\s*期[\s\S]{0,80}?停止下注",
        r"期号\s*[:：]?\s*(\d+)[\s\S]{0,80}?停止下注",
    )
    for pattern in patterns:
        m = re.search(pattern, t)
        if m:
            return int(m.group(1))
    return None


def is_issue_announcement(text: str | None) -> bool:
    t = text or ""
    return parse_issue(t) is not None and any(
        x in t for x in ("赔率", "封盘时间", "开奖时间", "开始下注", "新一期")
    )



def parse_result_sum(text: str | None) -> int | None:
    """只从明确标注和值的开奖结果文本提取，避免误读期号/其他数字。"""
    t = text or ""
    patterns = (
        r"(?:和值|总和|合值)\s*[:：=]?\s*(\d{1,2})(?!\d)",
        r"(?:开奖结果|开出号码)[^\n]{0,50}?(?:和值|总和)\s*[:：=]?\s*(\d{1,2})(?!\d)",
    )
    for pattern in patterns:
        m = re.search(pattern, t)
        if m:
            value = int(m.group(1))
            if 0 <= value <= 27:
                return value
    return None


def in_closing_period(at: datetime | None = None) -> bool:
    now = at.astimezone(TZ) if at else datetime.now(TZ)
    return now.hour == 19 and 0 <= now.minute < 30


def fresh_state() -> dict[str, Any]:
    return {
        "version": VERSION,
        "level": 1,
        "paused": False,
        "pause_reason": "",
        "active_key": None,
        "winner_list_boundary_seen": False,
        "last_winner_fingerprint": None,
        "last_winner_timestamp": None,
        "last_winner_source": None,
        "round_sequence": 0,
        "rounds": {},
        "pending_winner_lists": [],
        "winner_fingerprints": [],
        "last_bet_chat_id": 0,
        "last_result_chat_id": 0,
        "started_at": int(time.time()),
        "daily_report_date": None,
    }


def make_round(issue: int | str | None, level: int) -> dict[str, Any]:
    return {
        "issue": issue,
        "issue_provisional": issue is None,
        "bet_level": level,
        "bet_status": "not_sent",
        "attempts": [],
        "stop_message_id": None,
        "stop_issue": None,
        "stop_ts": None,
        "winner_message_id": None,
        "winner_text": None,
        "winner_ts": None,
        "verified": False,
        "closing_skipped": False,
        "result_sum": None,
    }


def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    if not path.exists():
        return fresh_state()
    try:
        old = json.loads(path.read_text("utf-8"))
        if not isinstance(old, dict) or type(old.get("level")) is not int:
            raise ValueError("状态文件结构或当前关数无效")
        version = old.get("version")
        # V21 was fixed-first-level mode; V22 preserves its own four-level state.
        migration_needs_review = False
        if version in (10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21):
            old["version"] = VERSION
            old.setdefault("round_sequence", 0)
            old.setdefault("active_key", None)
            old.setdefault("rounds", {})
            old.setdefault("pending_winner_lists", [])
            old.setdefault("winner_fingerprints", [])
            # V10-V12 did not persist cross-chat event timestamps. An unsettled
            # provisional wager therefore cannot be safely correlated after
            # upgrade; preserve it and pause rather than guess its issue.
            for key, r in old.get("rounds", {}).items():
                if isinstance(r, dict):
                    if r.get("issue") == key:
                        r["issue"] = None
                        r["issue_provisional"] = True
                        if r.get("bet_status") not in ("settled", "not_sent") and r.get("attempts"):
                            migration_needs_review = True
                    r.setdefault("stop_ts", None)
                    r.setdefault("winner_ts", None)
                    for a in r.get("attempts", []):
                        a.setdefault("trigger_ts", None)
            # Fixed-stake mode does not correlate winner lists or results;
            # legacy event timestamps are therefore not needed for settlement.
            old_pause = str(old.get("pause_reason", ""))
            if any(term in old_pause for term in ("中奖名单", "关数不一致", "关数无效", "三关方案", "11关状态")):
                old["paused"] = False
                old["pause_reason"] = ""
        elif version != VERSION:
            s = fresh_state()
            s["level"] = old["level"]
            s["paused"] = True
            s["pause_reason"] = (
                f"检测到旧版状态文件(version={version})；保留原关数，需人工核对"
            )
            s["legacy_state"] = old
            return s

        if not isinstance(old.get("rounds"), dict):
            raise ValueError("rounds不是有效对象")
        if not isinstance(old.get("pending_winner_lists", []), list):
            raise ValueError("pending_winner_lists不是有效列表")
        if not isinstance(old.get("winner_fingerprints", []), list):
            raise ValueError("winner_fingerprints不是有效列表")

        s = fresh_state()
        s.update(old)
        if version != VERSION:
            s["level"] = 1
        if type(s.get("level")) is not int or s["level"] not in BET_STAKES:
            raise ValueError("状态文件中的当前关数无效（必须为1至4）")
        for key, r in s["rounds"].items():
            if isinstance(r, dict):
                r.setdefault("result_sum", None)
                if version != VERSION:
                    r["bet_level"] = 1
                elif type(r.get("bet_level")) is not int or r["bet_level"] not in BET_STAKES:
                    r["bet_level"] = s["level"]
            if not isinstance(r, dict) or r.get("bet_status") not in {
                "not_sent", "sending", "sent", "send_uncertain",
                "failed_retryable", "confirmed", "settled",
            }:
                raise ValueError(f"期次{key}状态无效")
            if not isinstance(r.get("attempts", []), list):
                raise ValueError(f"期次{key} attempts无效")
            if r.get("bet_status") in ("sending", "sent"):
                # A message may already have reached Telegram. Never resend.
                r["bet_status"] = "send_uncertain"
                if r["attempts"]:
                    r["attempts"][-1]["status"] = "send_uncertain"
                s["paused"] = True
                s["pause_reason"] = (
                    "重启时发现发送中/已发送但未确认的投注；为防重复已锁定，需人工核对"
                )
        # Keep the active round locked after a personal receipt. Only a winner-list
        # message closes the round and permits the next trigger to open a new one.
        s.setdefault("winner_list_boundary_seen", False)
        s.setdefault("last_winner_fingerprint", None)
        s.setdefault("last_winner_timestamp", None)
        s.setdefault("last_winner_source", None)
        return s
    except Exception as exc:
        s = fresh_state()
        # If JSON was readable and the prior level is valid, preserve it even
        # when another field is malformed. Never silently reset progression.
        try:
            if isinstance(old, dict) and type(old.get("level")) is int and old["level"] in (1, 2, 3, 4):
                s["level"] = old["level"]
        except Exception:
            pass
        s["paused"] = True
        s["pause_reason"] = f"状态文件损坏或无法安全读取：{exc}"
        return s


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def own_winner_status(text: str | None) -> str:
    t = text or ""
    if WINNER_TITLE not in t:
        return "not_a_list"
    # Telegram text messages have a 4096-character limit. At/over the limit,
    # completeness cannot be assumed. A short title-only list is a valid empty
    # winner list and therefore means the user did not win.
    if len(t) >= 4096:
        return "uncertain"
    name_pattern = re.escape(USER_NAME) + r"(?=$|[\s🏆🎰💰:：,，。.!！?？])"
    return "present" if re.search(name_pattern, t) else "absent"


def begin_or_get_round(
    state: dict[str, Any], issue: int | None = None, at_ts: float | None = None
) -> tuple[str, dict[str, Any]]:
    # An explicitly identified issue must always reuse its existing round.
    # This is the per-issue one-wager guard, including after a receipt confirms.
    if issue is not None:
        for existing_key, existing_round in state.get("rounds", {}).items():
            if str(existing_round.get("issue")) == str(issue):
                state["active_key"] = existing_key
                return existing_key, existing_round

    active = state.get("active_key")
    if active and active in state["rounds"]:
        r = state["rounds"][active]
        if r.get("bet_status") != "settled" and r.get("stop_message_id") is None:
            if issue is None or str(r.get("issue")) == str(issue):
                return active, r
            if (
                r.get("issue_provisional")
                and r.get("attempts")
                and at_ts is not None
            ):
                first_ts = r["attempts"][0].get("trigger_ts")
                # An announcement shortly after a trigger can identify that
                # just-created provisional round. Do not bind a later issue
                # announcement to an old wager.
                if first_ts is not None and 0 <= at_ts - first_ts <= 600:
                    r["issue"] = issue
                    r["issue_provisional"] = False
                    return active, r
            if r.get("bet_status") in ("not_sent", "failed_retryable") and not r.get("attempts"):
                r["issue"] = issue
                r["issue_provisional"] = False
                return active, r

    seq = int(state.get("round_sequence", 0)) + 1
    state["round_sequence"] = seq
    key = f"round_{seq}"
    level = state.get("level", 1)
    if type(level) is not int or level not in BET_STAKES:
        level = 1
    r = make_round(issue, level)
    r["local_round_key"] = key
    state["rounds"][key] = r
    state["active_key"] = key
    return key, r


def settle_round(state: dict[str, Any], key: str) -> str:
    r = state["rounds"][key]
    if r.get("bet_status") != "confirmed":
        return "not_ready"
    if r.get("winner_ts") is None:
        return "waiting"

    # A complete winner list can settle the only confirmed, unsettled own
    # wager even when the stop notice was missed or could not be correlated.
    # It must not predate the wager's own trigger event.
    attempts = r.get("attempts", [])
    trigger_ts = attempts[-1].get("trigger_ts") if attempts else None
    if trigger_ts is not None and float(r["winner_ts"]) < float(trigger_ts):
        return "waiting"

    status = own_winner_status(r.get("winner_text"))
    if status == "uncertain":
        state["paused"] = True
        state["pause_reason"] = f"第{r.get('stop_issue', r.get('issue'))}期中奖名单可能被截断，暂停结算"
        log.error("结算保护：中奖名单可能截断，投注记录=%s，保持第%s关", key, state.get("level"))
        return "paused"
    if status not in ("present", "absent"):
        return "waiting"

    level = r.get("bet_level")
    if type(level) is not int or level not in BET_LEVELS:
        state["paused"] = True
        state["pause_reason"] = f"第{r.get('issue')}期缺少有效下注关数"
        log.error("结算保护：投注记录=%s的关数无效，暂停", key)
        return "paused"

    # Fail closed: an old/mis-associated round must never reset or advance
    # a different currently active progression level.
    current_level = state.get("level")
    if level != current_level:
        state["paused"] = True
        state["pause_reason"] = (
            f"关数不一致：投注记录={key}，投注时第{level}关，"
            f"当前状态第{current_level}关；为防止错误重置/推进，暂停结算"
        )
        log.error(
            "结算保护触发：记录=%s，投注关数=%s，当前关数=%s，名单判断=%s；不改变关数",
            key, level, current_level, status,
        )
        return "paused"

    next_level = 1 if status == "present" or level == 4 else level + 1
    state["level"] = next_level
    r["verified"] = True
    r["bet_status"] = "settled"
    r["decision"] = status
    r["settled_at"] = time.time()
    if state.get("active_key") == key:
        state["active_key"] = None
    log.info(
        "结算完成：记录=%s，投注第%s关，名单判断=%s，关数变化为第%s关",
        key, level, status, next_level,
    )
    return status


def outstanding_attempt_rounds(state: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    found = []
    for key, r in state["rounds"].items():
        if r.get("bet_status") in OUTSTANDING and r.get("attempts"):
            last = r["attempts"][-1]
            if last.get("status") in OUTSTANDING:
                found.append((key, r))
    return found


def winner_fingerprint(text: str) -> str:
    """Stable identity for the same winner-list body received in two chats."""
    normalized = re.sub(r"\s+", " ", (text or "").strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def find_receipt_round(
    state: dict[str, Any], reply_to_id: int | None
) -> tuple[str, dict[str, Any]] | None:
    candidates = outstanding_attempt_rounds(state)
    if reply_to_id is not None:
        candidates = [
            (k, r) for k, r in candidates
            if r["attempts"][-1].get("send_message_id") is not None
            and int(r["attempts"][-1]["send_message_id"]) == int(reply_to_id)
        ]
    # Without reply_to, only a single outstanding attempt globally is safe.
    return candidates[0] if len(candidates) == 1 else None


class Engine:
    def __init__(self, state: dict[str, Any]):
        self.s = state

    def other_success(
        self, message_id: int, text: str, sender_id: int, my_id: int,
        now: datetime | None = None, trigger_ts: float | None = None,
    ) -> tuple[str, str | None]:
        if self.s["paused"]:
            return "paused", None
        if sender_id == my_id or USER_NAME in text or not any(w in text for w in SUCCESS_WORDS):
            return "ignored", None

        # Idempotency guard: same trigger IDs are rejected. The permanent
        # round-level lock below also rejects different trigger IDs in one issue.
        for old_round in self.s.get("rounds", {}).values():
            for old_attempt in old_round.get("attempts", []):
                if int(old_attempt.get("trigger_message_id") or 0) == int(message_id):
                    return "locked", None

        # Recover a legacy active round after upgrade: older versions cleared
        # active_key on personal success. Reattach the latest wager that has not
        # yet been closed by a winner-list message, rather than opening a duplicate.
        if not self.s.get("active_key"):
            unfinished = [
                (k, old) for k, old in self.s.get("rounds", {}).items()
                if old.get("attempts") and not old.get("round_closed_by_winner_list")
            ]
            if unfinished:
                key0, _ = max(unfinished, key=lambda item: int(item[1].get("attempts", [{}])[-1].get("trigger_message_id") or 0))
                self.s["active_key"] = key0
        # A winner-list message, not a numeric issue label, is the round boundary.
        # Before the first list, the first trigger may start the initial round.
        # After a list, the next trigger starts exactly one new round.
        key, r = begin_or_get_round(self.s, None, trigger_ts)
        # STRICT PER-ISSUE LOCK: once any send attempt exists, this issue is
        # permanently locked. Failure, uncertainty, or more trigger messages
        # never permit a second wager. Only a separately identified new issue
        # can create a new round.
        if r.get("attempts"):
            return "locked", None
        # Winner-list message is the only round boundary; progression is settled
        # when a readable list is attached to this confirmed personal wager.

        if r.get("bet_status") in ("confirmed", "settled", "sending", "sent", "send_uncertain"):
            return "locked", None
        if r.get("bet_status") not in ("not_sent", "failed_retryable"):
            return "ignored", None

        # Do not send during the blocked interval. Do not permanently poison
        # the whole issue: a later, new success receipt after 19:30 can trigger.
        if in_closing_period(now):
            r.setdefault("skipped_triggers", []).append({
                "message_id": message_id, "timestamp": trigger_ts,
                "reason": "closing_period",
            })
            return "closing_skipped", key

        r["bet_level"] = int(self.s.get("level", 1))
        r["bet_status"] = "sending"
        r.setdefault("attempts", []).append({
            "number": len(r.get("attempts", [])) + 1,
            "level": r["bet_level"],
            "command": command_for(r["bet_level"]),
            "trigger_message_id": message_id,
            "trigger_ts": trigger_ts,
            "status": "sending",
            "send_message_id": None,
            "receipt_message_id": None,
        })
        return "send", key

    def send_result(
        self, key: str, sent_message_id: int | None, error: str | None = None
    ) -> str:
        r = self.s["rounds"][key]
        a = r["attempts"][-1]
        if error is not None or sent_message_id is None:
            r["bet_status"] = "send_uncertain"
            a["status"] = "send_uncertain"
            a["send_error"] = error
            return "uncertain"
        a["send_message_id"] = sent_message_id
        a["status"] = "sent"
        r["bet_status"] = "sent"
        return "sent"

    def personal_receipt(
        self, message_id: int, text: str, sender_id: int, my_id: int,
        reply_to_id: int | None = None,
    ) -> str:
        if self.s["paused"] or sender_id == my_id:
            return "ignored"
        if USER_NAME not in text or not any(w in text for w in SUCCESS_WORDS + FAILURE_WORDS):
            return "ignored"
        found = find_receipt_round(self.s, reply_to_id)
        if not found:
            return "unmatched"
        key, r = found
        success = any(w in text for w in SUCCESS_WORDS)
        a = r["attempts"][-1]
        a["receipt_message_id"] = message_id
        a["receipt_status"] = "confirmed" if success else "failed"
        a["receipt_ts"] = time.time()
        r["receipt_message_id"] = message_id
        # Receipt records the result but never unlocks this issue.
        r["bet_status"] = "confirmed" if success else "failed_retryable"
        # A winner-list may arrive before the bot's own receipt. If it is already
        # attached, settle now only when no later round has started; otherwise
        # pause rather than retroactively changing a level used by a later bet.
        if success and r.get("winner_message_id") is not None:
            this_seq = int(r.get("local_round_key", key).split("_")[-1]) if str(r.get("local_round_key", key)).split("_")[-1].isdigit() else 0
            later_started = any(
                int(other_key.split("_")[-1]) > this_seq
                and bool(other.get("attempts"))
                for other_key, other in self.s.get("rounds", {}).items()
                if str(other_key).startswith("round_") and str(other_key.split("_")[-1]).isdigit()
            )
            if later_started:
                self.s["paused"] = True
                self.s["pause_reason"] = "本人成功回执晚于开奖名单，且下一期已开始；为避免错误推进关数，需人工核对"
            else:
                settle_round(self.s, key)
        # Personal receipts never unlock or retry the same period.
        return "confirmed" if success else "failed_locked"

    def attach_stop(
        self, issue: int, message_id: int, stop_ts: float
    ) -> str:
        """Attach a stop notice only to the round active in its time window.

        Exact issue matches take priority. For provisional rounds, the previous
        stop notice is a hard lower boundary. If more than one round still fits,
        do not guess.
        """
        previous_stops = [
            float(r["stop_ts"])
            for r in self.s["rounds"].values()
            if r.get("stop_ts") is not None
            and float(r["stop_ts"]) < stop_ts
        ]
        previous_stop = max(previous_stops, default=float("-inf"))

        exact = []
        provisional = []
        for key, r in self.s["rounds"].items():
            if (
                r.get("bet_status") in ({"confirmed"} | OUTSTANDING)
                and r.get("stop_ts") is None
                and not r.get("verified")
            ):
                known_issue = r.get("issue")
                if known_issue is not None and str(known_issue) == str(issue):
                    exact.append((key, r))
                    continue
                if not r.get("issue_provisional"):
                    continue
                trigger_times = [
                    float(a["trigger_ts"])
                    for a in r.get("attempts", [])
                    if a.get("trigger_ts") is not None
                ]
                if trigger_times and previous_stop < max(trigger_times) <= stop_ts:
                    provisional.append((key, r))

        candidates = exact if exact else provisional
        if len(candidates) != 1:
            return "unmatched_stop"

        key, r = candidates[0]
        if r.get("issue") is None or r.get("issue_provisional"):
            r["issue"] = issue
            r["issue_provisional"] = False
        elif str(r.get("issue")) != str(issue):
            return "unmatched_stop"
        r["stop_message_id"] = message_id
        r["stop_issue"] = issue
        r["stop_ts"] = stop_ts
        return key

    def attach_winner(
        self, message_id: int, text: str, winner_ts: float,
        issue: int | None = None,
    ) -> str | None:
        """Attach a complete winner list to the unique unsettled own success.

        Stop notices and numeric issue parsing are not prerequisites: those
        messages may be missing, delayed, or uncorrelatable. Safety comes from
        requiring exactly one confirmed, unverified own wager, and ensuring
        the list is not older than that wager's trigger event.
        """
        candidates = []
        for key, r in self.s["rounds"].items():
            attempts = r.get("attempts", [])
            trigger_ts = attempts[-1].get("trigger_ts") if attempts else None
            if (
                r.get("bet_status") != "confirmed"
                or r.get("winner_message_id") is not None
                or r.get("verified")
            ):
                continue
            if trigger_ts is not None and winner_ts < float(trigger_ts):
                continue
            candidates.append((key, r))

        if len(candidates) != 1:
            return None
        key, r = candidates[0]
        r["winner_message_id"] = message_id
        r["winner_text"] = text
        r["winner_ts"] = winner_ts
        # Diagnostic only; never require an issue match for name-only settlement.
        r["winner_issue"] = issue
        return key



async def run_worker() -> None:
    try:
        from telethon import TelegramClient, events
        from telethon.sessions import StringSession
    except Exception as exc:
        raise RuntimeError("缺少Telethon依赖，请安装 requirements.txt") from exc

    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    session = os.environ.get("TELEGRAM_SESSION", "").strip()
    if not session:
        raise RuntimeError("TELEGRAM_SESSION为空")

    state = load_state()
    if state["paused"]:
        save_state(state)
        raise RuntimeError("状态保护暂停：" + state["pause_reason"])

    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.start()
    bet_entity = await client.get_entity(BET_CHAT)
    result_entity = await client.get_entity(RESULT_CHAT)
    me = await client.get_me()
    my_id = int(me.id)
    lock = asyncio.Lock()

    async def send_daily_report_if_due() -> None:
        now = datetime.now(TZ)
        day = now.date().isoformat()
        if (now.hour, now.minute) < (DAILY_REPORT_HOUR, DAILY_REPORT_MINUTE):
            return
        if state.get("daily_report_date") == day:
            return

        bet_count = 0
        total_bet = 0
        for r in state.get("rounds", {}).values():
            for attempt in r.get("attempts", []):
                trigger_ts = attempt.get("trigger_ts")
                trigger_day = (
                    datetime.fromtimestamp(float(trigger_ts), TZ).date().isoformat()
                    if trigger_ts else None
                )
                if trigger_day == day and (
                    attempt.get("send_message_id") is not None
                    or attempt.get("receipt_message_id") is not None
                ):
                    bet_count += 1
                    level = attempt.get("level", 1)
                    if level in BET_TOTALS:
                        total_bet += BET_TOTALS[level]
        report = (
            f"📊 每日投注记录报告\n日期：{day}\n"
            f"投注次数：{bet_count} 次\n"
            f"投注总额：{total_bet:,} 元"
        )
        await client.send_message(my_id, report)
        state["daily_report_date"] = day
        save_state(state)
        log.info("每日投注记录报告已发送：%s", day)

    async def daily_report_loop() -> None:
        while True:
            try:
                async with lock:
                    await send_daily_report_if_due()
            except Exception:
                log.exception("每日盈亏报告发送失败；稍后重试")
            await asyncio.sleep(20)

    async def latest_id(entity) -> int:
        msgs = await client.get_messages(entity, limit=1)
        return int(msgs[0].id) if msgs else 0

    current_bet, current_result = await asyncio.gather(
        latest_id(bet_entity), latest_id(result_entity)
    )
    old_bet = int(state.get("last_bet_chat_id", 0))
    old_result = int(state.get("last_result_chat_id", 0))
    if old_bet and current_bet > old_bet:
        state["paused"] = True
        state["pause_reason"] = (
            "Worker离线期间投注群出现新消息；为避免漏掉他人成功回执触发，先人工核对历史消息"
        )
        save_state(state)
        await client.disconnect()
        raise RuntimeError(state["pause_reason"])

    state["last_bet_chat_id"] = current_bet
    state["last_result_chat_id"] = current_result
    save_state(state)
    log.info(
        "登录成功；投注群=%s；结果频道=%s；本人ID=%s；当前第%s关；AUTO_BET_ENABLED=%s",
        BET_CHAT, RESULT_CHAT, my_id, state["level"], AUTO_BET_ENABLED,
    )

    async def retry_pending_winners() -> None:
        # Kept as a compatibility shim for existing call sites. Round progression
        # is performed immediately when a winner-list boundary is processed.
        return

    async def process_winner_list(
        mid: int, text: str, source: str, winner_ts: float
    ) -> None:
        # Any message containing the winner-list title closes the current round,
        # regardless of whether the list contains our name or anyone else.
        # Mirrored copies in the two chats are deduplicated by body + short time window.
        fingerprint = winner_fingerprint(text)
        previous_fp = state.get("last_winner_fingerprint")
        previous_ts = state.get("last_winner_timestamp")
        previous_source = state.get("last_winner_source")
        if (previous_fp == fingerprint and previous_ts is not None
                and previous_source != source
                and abs(float(winner_ts) - float(previous_ts)) <= 30):
            log.info("重复/跨频道转发的中奖名单已去重；本期边界不重复推进")
            return
        state["last_winner_fingerprint"] = fingerprint
        state["last_winner_timestamp"] = float(winner_ts)
        state["last_winner_source"] = source
        old_key = state.get("active_key")
        if not old_key:
            unfinished = [
                (k, old) for k, old in state.get("rounds", {}).items()
                if old.get("attempts") and not old.get("round_closed_by_winner_list")
            ]
            if unfinished:
                old_key, _ = max(unfinished, key=lambda item: int(item[1].get("attempts", [{}])[-1].get("trigger_message_id") or 0))
        if old_key and old_key in state.get("rounds", {}):
            old_round = state["rounds"][old_key]
            old_round["winner_message_id"] = mid
            old_round["winner_text"] = text
            old_round["winner_ts"] = float(winner_ts)
            old_round["round_closed_by_winner_list"] = True
            old_round["round_closed_source"] = source
            old_round["round_closed_at"] = float(winner_ts)
            if old_round.get("bet_status") == "confirmed":
                decision = settle_round(state, old_key)
                log.info("开奖名单结算：记录=%s，判断=%s，下一关=%s", old_key, decision, state.get("level"))
            else:
                # Boundary always closes the period. Without a confirmed personal
                # receipt, do not guess whether the wager was accepted or advance.
                log.warning("开奖名单已关闭本期，但本人投注尚无成功确认；关数保持第%s关", state.get("level"))
        state["active_key"] = None
        state["winner_list_boundary_seen"] = True
        save_state(state)
        log.info("收到开奖名单（来源=%s）；不论名单是否有人名，本期已结束，等待下一条他人成功回执开启新一期", source)


    async def on_bet(event):
        async with lock:
            msg = event.message
            text = msg.message or ""
            mid = int(msg.id or 0)
            msg_ts = event_ts(getattr(msg, "date", None))
            state["last_bet_chat_id"] = max(int(state.get("last_bet_chat_id", 0)), mid)
            if state["paused"]:
                save_state(state)
                return

            sender_id = int(event.sender_id or 0)
            reply_to = getattr(msg, "reply_to_msg_id", None)
            sender_obj = await event.get_sender()
            sender_is_bot = bool(getattr(sender_obj, "bot", False))
            eng = Engine(state)

            if sender_is_bot and USER_NAME in text and any(
                w in text for w in SUCCESS_WORDS + FAILURE_WORDS
            ):
                result = eng.personal_receipt(mid, text, sender_id, my_id, reply_to)
                save_state(state)
                if result == "confirmed":
                    log.info("本人收到成功回执：本期已锁定，不再下注")
                    await retry_pending_winners()
                elif result == "failed_locked":
                    log.warning("本人收到失败/封盘回执：本期仍永久锁定，不会再次下注")
                else:
                    log.warning("本人回执未能唯一匹配当前尝试，保持原锁定：%s", result)
                return

            stop_issue = parse_stop(text)
            if stop_issue is not None:
                key = eng.attach_stop(stop_issue, mid, msg_ts)
                save_state(state)
                if key == "unmatched_stop":
                    log.warning(
                        "收到第%s期停止通知，但无法唯一关联对应投注；暂不结算",
                        stop_issue,
                    )
                else:
                    log.info("第%s期停止通知已关联到对应投注", stop_issue)
                    await retry_pending_winners()

            if WINNER_TITLE in text:
                await process_winner_list(mid, text, "投注群", msg_ts)
                return

            if (
                sender_id == my_id or not sender_is_bot or USER_NAME in text
                or not any(w in text for w in SUCCESS_WORDS)
            ):
                save_state(state)
                return

            # Before applying the previous-round protection, retry buffered
            # complete winner lists against the unique unsettled own success.
            # A stop notice or numeric issue match is not required.
            await retry_pending_winners()
            result, key = eng.other_success(
                mid, text, sender_id, my_id,
                now=getattr(msg, "date", None), trigger_ts=msg_ts,
            )
            if result == "send" and key:
                r = state["rounds"][key]
                # Persist the lock before making the network send.
                save_state(state)
                if not AUTO_BET_ENABLED:
                    r["bet_status"] = "not_sent"
                    r["attempts"][-1]["status"] = "dry_run"
                    save_state(state)
                    log.info(
                        "模拟触发：第%s期第%s关命令=%s（未发送）",
                        r.get("issue") or key, r["bet_level"],
                        r["attempts"][-1]["command"],
                    )
                    return
                try:
                    sent = await client.send_message(
                        bet_entity, r["attempts"][-1]["command"]
                    )
                except Exception as exc:
                    eng.send_result(key, None, str(exc))
                    save_state(state)
                    log.error("发送结果不确定，已锁定，绝不自动重发：%s", exc)
                    return
                eng.send_result(key, int(sent.id) if sent else None)
                save_state(state)
                log.info(
                    "已发送第%s期第%s关跟单，等待本人明确回执",
                    r.get("issue") or key, r["bet_level"],
                )
            else:
                save_state(state)
                if result == "waiting_previous_settlement":
                    log.warning("检测到上一笔本人成功投注尚未完成中奖名单结算；为防止使用错误关数，本期暂不下注，等待关联结算")
                elif result not in ("ignored", "locked"):
                    log.info("他人成功回执处理结果：%s", result)

    async def on_result(event):
        async with lock:
            msg = event.message
            mid = int(msg.id or 0)
            text = msg.message or ""
            msg_ts = event_ts(getattr(msg, "date", None))
            state["last_result_chat_id"] = max(
                int(state.get("last_result_chat_id", 0)), mid
            )
            result_sum = parse_result_sum(text)
            issue = parse_issue(text)
            if result_sum is not None:
                matched = 0
                for r in state.get("rounds", {}).values():
                    if issue is not None and str(r.get("issue")) == str(issue):
                        r["result_sum"] = result_sum
                        matched += 1
                log.info("识别开奖结果和值=%s；匹配投注记录=%s", result_sum, matched)
            if WINNER_TITLE in text:
                await process_winner_list(mid, text, "结果频道", msg_ts)
            else:
                save_state(state)
                log.info("收到结果频道消息ID=%s", mid)

    report_task = asyncio.create_task(daily_report_loop())
    client.add_event_handler(on_bet, events.NewMessage(chats=bet_entity))
    client.add_event_handler(on_result, events.NewMessage(chats=result_entity))
    log.info("四关循环监听启动：开奖名单出现即结束本期；本人成功且名单有名字则回第一关，无名字则升关；下一条他人成功回执开启新一期；每期只下注一次")
    try:
        await client.run_until_disconnected()
    finally:
        report_task.cancel()
        await asyncio.gather(report_task, return_exceptions=True)
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        log.info("收到退出信号")
