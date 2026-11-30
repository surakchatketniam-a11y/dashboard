"""อ่าน log การใช้งาน Claude Code และ Codex ในเครื่อง (อ่านเฉพาะตัวเลข ไม่แตะไฟล์โทเค็นล็อกอิน)"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", HOME / ".claude")) / "projects"
CODEX_DIR = Path(os.environ.get("CODEX_HOME", HOME / ".codex")) / "sessions"
HOUR, DAY = 3600, 86400
WINDOW_SECONDS = {"five_hour": 5 * HOUR, "weekly": 7 * DAY}

_cache = {}  # path -> (signature, parsed)


def _epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _json_lines(path, needle):
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if needle not in line:
                continue
            try:
                yield json.loads(line)
            except ValueError:  # บรรทัดที่กำลังถูกเขียนอยู่
                continue


def _parsed(folder, parser):
    if not folder.exists():
        return
    for path in folder.rglob("*.jsonl"):
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if path not in _cache or _cache[path][0] != sig:
                _cache[path] = (sig, parser(path))
        except OSError:
            continue
        yield _cache[path][1]


def _parse_claude(path):
    rows = {}
    for o in _json_lines(path, '"usage"'):
        msg = o.get("message")
        if not isinstance(msg, dict) or not msg.get("usage") or msg.get("model") == "<synthetic>":
            continue
        u = msg["usage"]
        write = u.get("cache_creation_input_tokens") or 0
        write_1h = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
        try:
            ts = _epoch(o["timestamp"])
        except (KeyError, ValueError):
            continue
        # ข้อความเดียวถูกบันทึกซ้ำหลายบรรทัด จึงเก็บตาม id แล้วใช้บรรทัดล่าสุด
        rows[msg.get("id") or o.get("uuid")] = (ts, msg.get("model"), {
            "input": u.get("input_tokens") or 0,
            "output": u.get("output_tokens") or 0,
            "cache_read": u.get("cache_read_input_tokens") or 0,
            "cache_write_5m": max(write - write_1h, 0),
            "cache_write_1h": write_1h,
        })
    return rows


def claude_events():
    merged = {}
    for rows in _parsed(CLAUDE_DIR, _parse_claude):
        merged.update(rows)
    return list(merged.values())


def _parse_codex(path):
    events, limits, model, prev = [], None, None, {}
    for o in _json_lines(path, '"payload"'):
        p = o.get("payload") or {}
        if o.get("type") == "turn_context":
            model = p.get("model") or model
        if p.get("type") != "token_count":
            continue
        try:
            ts = _epoch(o["timestamp"])
        except (KeyError, ValueError):
            continue
        rl = p.get("rate_limits")
        if rl and rl.get("limit_id", "codex") == "codex":
            limits = (ts, rl)
        total = (p.get("info") or {}).get("total_token_usage")
        if not total:
            continue
        # คิดส่วนต่างจากยอดสะสม เพื่อไม่ให้ event ที่ส่งซ้ำถูกนับสองรอบ
        delta = {k: total.get(k, 0) - prev.get(k, 0) for k in total}
        if any(v < 0 for v in delta.values()):
            delta = (p.get("info") or {}).get("last_token_usage") or {}
        prev = total
        cached = delta.get("cached_input_tokens", 0)
        write = delta.get("cache_write_input_tokens", 0)
        tokens = {
            "input": max(delta.get("input_tokens", 0) - cached - write, 0),
            "output": delta.get("output_tokens", 0),
            "cache_read": cached,
            "cache_write_5m": write,
            "cache_write_1h": 0,
        }
        if any(tokens.values()):
            events.append((ts, model, tokens))
    return events, limits


def codex_data():
    events, limits = [], None
    for file_events, file_limits in _parsed(CODEX_DIR, _parse_codex):
        events += file_events
        if file_limits and (not limits or file_limits[0] > limits[0]):
            limits = file_limits
    return events, limits


def cost_usd(events, prices, since):
    """คืน (มูลค่าเทียบราคา API, ชื่อโมเดลที่ยังไม่มีราคา)"""
    total, missing = 0.0, set()
    for ts, model, tokens in events:
        if ts < since:
            continue
        price = prices.get(model)
        if not price:
            missing.add(model or "ไม่ทราบโมเดล")
            continue
        total += sum(n * price.get(kind, 0) for kind, n in tokens.items()) / 1e6
    return total, missing


def tokens_since(events, since):
    return sum(sum(t.values()) for ts, _, t in events if ts >= since)


def claude_estimate(events, prices, kind, entry, now=None):
    """ประมาณ % ปัจจุบันจากค่าที่กรอกไว้ โดยเทียบสัดส่วนมูลค่าโทเคนในรอบเดียวกัน"""
    now = now or time.time()
    if not entry:
        return None
    if now >= entry["resets_at"]:
        return {"expired": True}
    start = entry["resets_at"] - WINDOW_SECONDS[kind]
    in_window = [e for e in events if start <= e[0] <= now]
    base, _ = cost_usd([e for e in in_window if e[0] <= entry["entered_at"]], prices, start)
    current, _ = cost_usd(in_window, prices, start)
    pct, estimated = entry["percent"], False
    # ค่าที่กรอกต่ำเกินไปทำให้อัตราส่วนแกว่งมาก จึงไม่ประมาณต่อ
    if entry["percent"] >= 5 and base > 0 and current > base:
        pct, estimated = min(entry["percent"] * current / base, 100), True
    return {"expired": False, "percent": pct, "estimated": estimated,
            "resets_at": entry["resets_at"], "entered_at": entry["entered_at"]}


def snapshot(config, state):
    now = time.time()
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    prices = config["prices_usd_per_million"]

    c_events = claude_events()
    claude = {kind: claude_estimate(c_events, prices, kind, state.get("claude", {}).get(kind), now)
              for kind in WINDOW_SECONDS}

    x_events, x_limits = codex_data()
    codex = {"five_hour": None, "weekly": None, "updated_at": None, "plan": None}
    if x_limits:
        ts, rl = x_limits
        codex["updated_at"], codex["plan"] = ts, rl.get("plan_type")
        for slot in ("primary", "secondary"):
            w = rl.get(slot)
            if not w:
                continue
            minutes = w.get("window_minutes") or 0
            kind = "five_hour" if minutes <= 300 else "weekly"
            resets = w.get("resets_at") or ts + (w.get("resets_in_seconds") or 0)
            expired = now >= resets
            codex[kind] = {"expired": False, "percent": 0 if expired else w.get("used_percent", 0),
                           "estimated": False, "resets_at": None if expired else resets,
                           "days": round(minutes / 1440)}

    for data, events in ((claude, c_events), (codex, x_events)):
        week = data.get("weekly")
        start = (week["resets_at"] - 7 * DAY
                 if week and not week["expired"] and week.get("resets_at") else now - 7 * DAY)
        data["today_tokens"] = tokens_since(events, midnight)
        data["week_usd"], data["unpriced"] = cost_usd(events, prices, start)
    return {"claude": claude, "codex": codex, "at": now}
