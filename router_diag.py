#!/usr/bin/env python3
"""Лише ЧИТАННЯ: історія оновлень роутера Starlink з БД Dish Watch.
Запуск на Pi:  python3 router_diag.py [/var/lib/starlink-monitor/history.db] > router-diag.txt
Покаже: поточний стан роутера (і наскільки він свіжий), стани оновлення з тривалістю (де застрягало),
відомі пристрої, переходи версії ПЗ тарілки з метрик, кожен reboot (авто/вручну/без команди) зі свіжістю прошивки
і наслідком, час на одиницю, прапорці ризику, хронологія reboot -> boot -> зміна версії."""
import sqlite3
import sys
import time
from datetime import datetime

DB = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/starlink-monitor/history.db"
STUCK_SEC = 3600


def fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "—"


def dur(sec):
    return f"{int(sec // 3600)}г {int(sec % 3600 // 60)}хв"


conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
now = time.time()
q = lambda sql, *a: conn.execute(sql, a).fetchall()

print("== Поточний стан роутера (router_status, один рядок)")
r = q("SELECT * FROM router_status WHERE id = 1")
if r:
    r = r[0]
    for k in ("online", "software_version", "hardware_version", "update_state", "update_progress_pct",
              "update_install_pending", "active_alerts", "error"):
        print(f"  {k}: {r[k]}")
    print(f"  останнє опитування: {fmt(r['ts'])} ({dur(now - r['ts'])} тому)")
else:
    print("  порожньо")

print("\n== Стани оновлення роутера з журналу подій (хронологічно) і скільки тривав кожен")
ev = q("SELECT ts, last_ts, message, success, count FROM events WHERE kind = 'router_update_state_change' ORDER BY ts")
for i, e in enumerate(ev):
    end = ev[i + 1]["ts"] if i + 1 < len(ev) else now
    d = end - e["ts"]
    flag = "  <-- ТРИВАЛО > 1 год" if d > STUCK_SEC and i + 1 < len(ev) else ("  <-- СТОЇТЬ ДОСІ > 1 год" if d > STUCK_SEC else "")
    print(f"  {fmt(e['ts'])}  {dur(d):>9}  {'OK ' if e['success'] else 'ERR'} {e['message']}{flag}")
if not ev:
    print("  подій немає")

print("\n== Алерти роутера з журналу (останні 40)")
for e in q("SELECT ts, kind, message FROM events WHERE kind LIKE 'router_alert%' ORDER BY ts DESC LIMIT 40"):
    print(f"  {fmt(e['ts'])}  {e['kind']}: {e['message']}")

print("\n== known_devices (усього рядків: %d)" % q("SELECT COUNT(*) c FROM known_devices")[0]["c"])
for d in q("SELECT * FROM known_devices ORDER BY last_seen_ts DESC LIMIT 12"):
    print(f"  {d['dish_id']}: router {d['router_software_version']} (змінено {fmt(d['router_software_updated_ts'])}); "
          f"dish {d['dish_software_version']} (змінено {fmt(d['dish_software_updated_ts'])}); бачили {fmt(d['last_seen_ts'])}")

print("\n== Контроль: переходи версії ПЗ тарілки в метриках (історія зберігається, для роутера її немає)")
prev, n = None, 0
for m in q("SELECT ts, software_version FROM metrics WHERE software_version IS NOT NULL ORDER BY ts"):
    if prev is not None and m["software_version"] != prev:
        print(f"  {fmt(m['ts'])}  {prev} -> {m['software_version']}")
        n += 1
    prev = m["software_version"]
print(f"  переходів: {n}")

MIN_UPTIME = 1320            # поріг для свіжої прошивки тарілки (STARLINK_UPDATE_REBOOT_MIN_UPTIME за замовчуванням)
OUTCOME_SEC = 600            # зміну версії відносимо до reboot'у, якщо вона сталась не пізніше
is_rollback = lambda msg: "відкат" in msg or "rollback" in msg
is_router = lambda msg: "роутер" in msg.lower() or "router" in msg.split("[")[0].lower()
unit_of = lambda msg: msg.split("[")[1].split("]")[0] if "[" in msg else "?"
changes = [(e["ts"], unit_of(e["message"]), "роутер" if is_router(e["message"]) else "тарілка", is_rollback(e["message"]))
           for e in q("SELECT ts, message FROM events WHERE kind = 'firmware_change' ORDER BY ts")]


def ready_wait(ts):
    """Скільки готове оновлення (тарілки/роутера) чекало reboot'у; None - нічого не чекало."""
    waits = []
    for kind in ("update_state_change", "router_update_state_change"):
        r = q("SELECT ts, message FROM events WHERE kind = ? AND ts <= ? ORDER BY ts DESC LIMIT 1", kind, ts)
        if r and ("оновлення готове" in r[0]["message"] or "update ready" in r[0]["message"]):
            waits.append(ts - r[0]["ts"])
    return max(waits, default=None)


# Завантаження тарілки, перед яким не було команди reboot, - живлення вимкнули або Starlink перезавантажився сам.
commands = [(e["ts"], e["message"], e["count"]) for e in
            q("SELECT ts, message, count FROM events WHERE kind = 'dish_reboot' AND success = 1 ORDER BY ts")]
stuck = [e["ts"] for e in q("SELECT ts FROM events WHERE kind = 'watchdog_trigger' AND message LIKE 'Роутер застряг%'")]
reboots = [(ts, "вручну" if "Ручний" in msg else "авто-застряг" if any(0 <= ts - t < 60 for t in stuck) else "авто", cnt, "") for ts, msg, cnt in commands]
for e in q("SELECT ts, message FROM events WHERE kind = 'boot' ORDER BY ts"):
    if not is_router(e["message"]) and not any(0 <= e["ts"] - ts <= 300 for ts, *_ in commands):
        reboots.append((e["ts"], "без команди", 1, unit_of(e["message"])))
reboots.sort()

print("\n== Перезавантаження: хто ініціював, наскільки свіжою була прошивка тарілки і чим закінчилось")
stat = {}                    # (хто, свіжість) -> [усього, оновлень, відкатів]
waits = []
for i, (ts, who, cnt, booted) in enumerate(reboots):
    # Для "без команди" ts - уже ПІСЛЯ завантаження, тож стан беремо з останнього online-опитування до нього.
    m = q("SELECT ts, uptime_s, dish_id FROM metrics WHERE online = 1 AND dish_id != '' AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1",
          ts - 900, ts - (90 if booted else 0))
    m = m[0] if m and booted in ("", m[0]["dish_id"]) else None    # перед boot могла бути підключена інша одиниця
    unit, uptime = (m["dish_id"], m["uptime_s"]) if m else (booted or "?", None)
    fresh = None
    if uptime is not None:
        boot = m["ts"] - uptime
        fresh = any(u == unit and c == "тарілка" and not rb and boot - 120 <= t <= ts for t, u, c, rb in changes)
    age = ("невідомо" if fresh is None else "стара прошивка" if not fresh else
           "свіжа < 22 хв" if uptime < MIN_UPTIME else "свіжа >= 22 хв")
    end = min(ts + OUTCOME_SEC, reboots[i + 1][0] if i + 1 < len(reboots) else float("inf"))
    # Подія зміни версії пишеться трохи раніше за boot, тому для "без команди" дивимось і на хвилину назад.
    got = [(c, rb) for t, u, c, rb in changes if ts - (60 if who == "без команди" else 0) <= t < end and unit in ("?", u)]
    wait = ready_wait(ts) if who != "без команди" else None
    if who == "авто" and wait is not None:
        waits.append(wait)
    st = stat.setdefault((who, age), [0, 0, 0])
    st[0] += 1
    st[1] += any(not rb for _, rb in got)
    st[2] += any(rb for _, rb in got)
    result = ", ".join(f"{'ВІДКАТ' if rb else 'оновлено'} {c}" for c, rb in got) or "без змін"
    print(f"  {fmt(ts)}  {who:12} [{unit[:10]}]  аптайм {dur(uptime) if uptime is not None else '—':>9}  {age:14}  "
          f"оновлення чекало {dur(wait) if wait is not None else '—':>9}  -> {result}{f'  (x{cnt} поспіль)' if cnt > 1 else ''}")
print("  -- підсумок (усього / з оновленням / з відкатом):")
for (who, age), (n, up, rb) in sorted(stat.items()):
    print(f"     {who:12} {age:14} {n:4} / {up:4} / {rb:4}")
if waits:
    waits.sort()
    print(f"  -- авто-reboot: готове оновлення чекало медіанно {dur(waits[len(waits) // 2])}, найдовше {dur(waits[-1])}")
print("  Очікувано після версії 22.12: немає 'авто' + 'свіжа < 22 хв' і відкатів у 'авто' (виняток - reboot зависшої тарілки).")

print("\n== Час на одиницю: від першого підключення до останнього оновлення (без відкатів)")
for d in q("SELECT dish_id, first_seen_ts FROM known_devices ORDER BY first_seen_ts DESC LIMIT 30"):
    first = {}
    for t, u, c, rb in changes:
        if u == d["dish_id"] and not rb:
            first[c] = t             # остання зміна: після відкату рахується повторне оновлення
    if not first:
        continue
    cells = "; ".join(f"{c} {dur(first[c] - d['first_seen_ts']) if c in first else '—':>9}" for c in ("тарілка", "роутер"))
    rbs = sum(u == d["dish_id"] and rb for _, u, _, rb in changes)
    print(f"  {fmt(d['first_seen_ts'])}  [{d['dish_id'][:10]}]  {cells}; відкатів {rbs}")

print("\n== Прапорці монітора зараз")
flags = {r["key"]: r["value"] for r in q("SELECT key, value FROM settings WHERE key IN ('reboot_risk', 'router_slots_pending')")}
print(f"  reboot зараз відкотить: {flags.get('reboot_risk') or 'ні'}" if "reboot_risk" in flags else
      "  reboot_risk ще не записано: стара версія монітора або ризику ще не було")
print(f"  слоти роутера різні: {'так' if flags.get('router_slots_pending') == '1' else 'ні'}")

print("\n== Хронологія: reboot (dish_reboot) -> завантаження (boot: причини, слоти) -> зміна версії (останні 80)")
tl = q("SELECT ts, kind, message FROM events WHERE kind IN ('dish_reboot', 'boot', 'firmware_change') ORDER BY ts DESC LIMIT 80")
for e in reversed(tl):
    print(f"  {fmt(e['ts'])}  {e['kind']:15} {e['message']}")
if not tl:
    print("  подій ще немає")
