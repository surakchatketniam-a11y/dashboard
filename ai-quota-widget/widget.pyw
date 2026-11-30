"""วิดเจ็ตโควต้า AI บนหน้าจอ: ลากเพื่อย้าย คลิกขวาเพื่อเปิดเมนู"""
import ctypes
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox

import quota_data

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
STATE = HERE / "state.json"

BG, FG, DIM, TRACK = "#22262d", "#f2f4f7", "#9aa3b0", "#3a414c"
FONT = "Leelawadee UI"


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def duration(seconds):
    m = max(int(seconds // 60), 0)
    d, h, m = m // 1440, m % 1440 // 60, m % 60
    if d:
        return f"{d} วัน {h} ชม."
    return f"{h} ชม. {m} นาที" if h else f"{m} นาที"


def parse_duration(text):
    """รับ '3h56m', '5d 20h', '3ชม 56น', '5ว 20ชม'"""
    units = {"d": 86400, "ว": 86400, "วัน": 86400, "h": 3600, "ชม": 3600,
             "m": 60, "น": 60, "นาที": 60}
    text = text.strip().lower().replace(".", "")
    pattern = r"(\d+)\s*(วัน|นาที|ชม|ว|น|d|h|m)"
    if not text or re.sub(pattern, "", text).strip():
        raise ValueError(text)
    return sum(int(n) * units[u] for n, u in re.findall(pattern, text))


def millions(n):
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}K"


class Widget:
    def __init__(self):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
        self.root = tk.Tk()
        self.scale = self.root.winfo_fpixels("1i") / 96
        self.state = load(STATE, {})
        self.results = queue.Queue()
        self.busy = False
        self.again = False

        self.root.title("โควต้า AI")
        self.root.overrideredirect(True)
        self.root.configure(bg=BG)
        self.root.attributes("-alpha", 0.94)
        self.topmost = tk.BooleanVar(value=self.state.get("topmost", False))
        self.root.attributes("-topmost", self.topmost.get())
        self.width = self.px(300)
        x, y = self.state.get("pos") or (self.root.winfo_screenwidth() - self.width - self.px(24), self.px(24))
        self.root.geometry(f"+{x}+{y}")

        self.body = tk.Frame(self.root, bg=BG, padx=self.px(14), pady=self.px(10))
        self.body.pack()

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="กรอก % ของ Claude…", command=self.edit_claude)
        self.menu.add_command(label="รีเฟรชตอนนี้", command=self.refresh)
        self.menu.add_checkbutton(label="อยู่บนสุดเสมอ", variable=self.topmost, command=self.toggle_top)
        self.menu.add_command(label="แก้ไขราคา / ค่าสมัคร", command=lambda: os.startfile(CONFIG, "edit"))
        self.menu.add_separator()
        self.menu.add_command(label="ปิดวิดเจ็ต", command=self.root.destroy)

        self.root.bind_all("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))
        self.root.bind("<ButtonPress-1>", self.drag_start)
        self.root.bind("<B1-Motion>", self.drag)
        self.root.bind("<ButtonRelease-1>", self.drag_end)

        self.label(self.body, "กำลังอ่านข้อมูล…", DIM).pack()
        self.poll()
        self.tick()

    def px(self, n):
        return int(n * self.scale)

    def label(self, parent, text, color=FG, size=9, bold=False):
        return tk.Label(parent, text=text, bg=BG, fg=color, font=(FONT, size, "bold" if bold else "normal"))

    def row(self, left, right="", left_color=FG, right_color=FG, size=9, bold=False):
        f = tk.Frame(self.body, bg=BG)
        f.pack(fill="x")
        self.label(f, left, left_color, size, bold).pack(side="left")
        self.label(f, right, right_color, size, bold).pack(side="right")

    def note(self, text, color=DIM):
        tk.Label(self.body, text=text, bg=BG, fg=color, font=(FONT, 8), justify="left",
                 wraplength=self.width, anchor="w").pack(fill="x")

    def meter(self, title, info):
        if not info or info["expired"]:
            self.row(title, "ไม่มีข้อมูล", right_color=DIM)
            self.bar(0, TRACK)
            self.note("รีเซ็ตแล้ว คลิกขวาเพื่อกรอก % ใหม่" if info else "คลิกขวาเพื่อกรอก %")
            return
        used = info["percent"]
        color = "#ef5350" if used >= 90 else "#f2b134" if used >= 60 else "#4cd07d"
        mark = "~" if info["estimated"] else ""
        self.row(title, f"ใช้ {mark}{used:.0f}% · เหลือ {mark}{100 - used:.0f}%", right_color=color, bold=True)
        self.bar(used, color)
        reset = info.get("resets_at")
        self.note(f"รีเซ็ตใน {duration(reset - time.time())}" if reset else "รีเซ็ตแล้ว")

    def bar(self, percent, color):
        h = self.px(6)
        c = tk.Canvas(self.body, width=self.width, height=h, bg=TRACK, highlightthickness=0)
        c.pack(pady=(1, 1))
        c.create_rectangle(0, 0, self.width * min(percent, 100) / 100, h, fill=color, width=0)

    def money(self, key, data, config):
        week = data["weekly"]
        fee = config["subscription_thb"].get(key)
        if fee and week and not week["expired"]:
            used = fee * 7 / 30.4 * week["percent"] / 100
            self.row("ใช้ค่าสมัครสัปดาห์นี้", f"~{used:,.0f} บาท", DIM, bold=True)
        self.row("วันนี้", f"{millions(data['today_tokens'])} โทเคน", DIM, DIM)
        if data["week_usd"] > 0:
            thb = data["week_usd"] * config["usd_to_thb"]
            self.row("เทียบราคา API รอบสัปดาห์", f"~{thb:,.0f} บาท", DIM, DIM)
        if data["unpriced"]:
            self.note("ยังไม่ได้ตั้งราคา: " + ", ".join(sorted(data["unpriced"])))

    def render(self, data, config):
        for child in self.body.winfo_children():
            child.destroy()
        self.row("โควต้า AI", "อัปเดต " + datetime.fromtimestamp(data["at"]).strftime("%H:%M"),
                 right_color=DIM, bold=True)

        claude = data["claude"]
        self.row("Claude", left_color="#f0884d", size=11, bold=True)
        self.meter("5 ชั่วโมง", claude["five_hour"])
        self.meter("รายสัปดาห์", claude["weekly"])
        entries = [w for w in (claude["five_hour"], claude["weekly"]) if w and not w["expired"]]
        if entries:
            at = datetime.fromtimestamp(max(w["entered_at"] for w in entries)).strftime("%d/%m %H:%M")
            self.note(f"กรอกเองเมื่อ {at} · ~ คือประมาณจาก log ในเครื่องนี้")
        self.money("claude", claude, config)

        codex = data["codex"]
        self.row("Codex", (codex["plan"] or "").title(), "#3fd1c1", DIM, 11, True)
        for kind, title in (("five_hour", "5 ชั่วโมง"), ("weekly", "รายสัปดาห์")):
            info = codex[kind]
            if info:
                if kind == "weekly" and info["days"] != 7:
                    title = f"{info['days']} วัน"
                self.meter(title, info)
        if codex["updated_at"]:
            at = datetime.fromtimestamp(codex["updated_at"]).strftime("%d/%m %H:%M")
            self.note(f"ค่าจาก Codex เมื่อ {at}")
        else:
            self.note("ยังไม่พบข้อมูลโควต้าใน log ของ Codex")
        self.money("codex", codex, config)

    # อ่าน log ใน thread แยก เพื่อไม่ให้หน้าต่างค้าง
    def refresh(self):
        if self.busy:
            self.again = True  # อ่านอีกรอบหลังรอบนี้เสร็จ
            return
        self.busy = True
        state = json.loads(json.dumps(self.state))

        def work():
            try:
                config = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
                self.results.put((quota_data.snapshot(config, state), config, None))
            except Exception as e:  # แสดงบนวิดเจ็ต เพราะ pythonw ไม่มีคอนโซล
                self.results.put((None, None, f"{type(e).__name__}: {e}"))

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            data, config, error = self.results.get_nowait()
            self.busy = False
            if error:
                for child in self.body.winfo_children():
                    child.destroy()
                self.note("อ่านข้อมูลไม่สำเร็จ: " + error, "#ef5350")
            else:
                self.render(data, config)
            if self.again:
                self.again = False
                self.refresh()
        except queue.Empty:
            pass
        self.root.after(200, self.poll)

    def tick(self):
        self.refresh()
        self.root.after(60_000, self.tick)

    def edit_claude(self):
        win = tk.Toplevel(self.root, padx=self.px(14), pady=self.px(12))
        win.title("กรอก % ของ Claude")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        tk.Label(win, font=(FONT, 9), justify="left",
                 text="ดูค่าจากหน้า Usage ของ Claude (หรือ /usage)\n"
                      "เวลาที่เหลือพิมพ์แบบ 3h56m หรือ 5d20h\nเว้นว่างทั้งแถว = ไม่เปลี่ยน").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        for col, text in ((1, "ใช้ไป %"), (2, "รีเซ็ตในอีก")):
            tk.Label(win, text=text, font=(FONT, 9)).grid(row=1, column=col)
        fields = {}
        for r, (kind, title) in enumerate((("five_hour", "5 ชั่วโมง"), ("weekly", "รายสัปดาห์")), 2):
            tk.Label(win, text=title, font=(FONT, 9)).grid(row=r, column=0, sticky="w")
            fields[kind] = (tk.Entry(win, width=8), tk.Entry(win, width=12))
            for col, entry in enumerate(fields[kind], 1):
                entry.grid(row=r, column=col, padx=4, pady=3)

        def apply():
            changes, now = {}, time.time()
            for kind, (pct, left) in fields.items():
                if not pct.get().strip() and not left.get().strip():
                    continue
                try:
                    value = float(pct.get().strip().rstrip("%"))
                    seconds = parse_duration(left.get())
                    if not 0 <= value <= 100 or not 0 < seconds <= quota_data.WINDOW_SECONDS[kind]:
                        raise ValueError
                except ValueError:
                    messagebox.showerror("ข้อมูลไม่ถูกต้อง",
                                         "ใส่ % ระหว่าง 0–100 และเวลาที่เหลือไม่เกินความยาวรอบ", parent=win)
                    return
                changes[kind] = {"percent": value, "resets_at": now + seconds, "entered_at": now}
            self.state.setdefault("claude", {}).update(changes)
            save(STATE, self.state)
            win.destroy()
            self.refresh()

        tk.Button(win, text="บันทึก", command=apply, font=(FONT, 9), width=10).grid(
            row=4, column=0, columnspan=3, pady=(8, 0))
        fields["five_hour"][0].focus_set()

    def toggle_top(self):
        self.root.attributes("-topmost", self.topmost.get())
        self.state["topmost"] = self.topmost.get()
        save(STATE, self.state)

    def drag_start(self, e):
        self.drag_from = None
        if e.widget.winfo_toplevel() is self.root:
            self.drag_from = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def drag(self, e):
        if getattr(self, "drag_from", None):
            self.root.geometry(f"+{e.x_root - self.drag_from[0]}+{e.y_root - self.drag_from[1]}")

    def drag_end(self, e):
        if getattr(self, "drag_from", None):
            self.state["pos"] = [self.root.winfo_x(), self.root.winfo_y()]
            save(STATE, self.state)
            self.drag_from = None


if __name__ == "__main__":
    # กันการเปิดซ้อนสองหน้าต่าง
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "ai-quota-widget")
    if ctypes.windll.kernel32.GetLastError() != 183:
        Widget().root.mainloop()
