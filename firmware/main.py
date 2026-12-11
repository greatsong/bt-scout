# 복도 전파 감지기 (Raspberry Pi Pico 2 WH + Grove Shield, MicroPython)
# LED 줄(Grove RGB LED Stick 등): D16, 광대역 전파 센서(선택): A0
# 확인 화면: 들고 다니는 감지기의 와이파이 SCOUT-T에 붙어 http://192.168.4.1
# (고정 감지기는 켠 뒤 5분, BOOTSEL 단추를 2초 누른 뒤 5분 동안만 와이파이 SCOUT를 켠다)

import asyncio
import json
import os
import time

import bluetooth
import neopixel
import network
from machine import ADC, Pin, WDT

import config
from detect import (History, Hunt, Near, Peers, RfWatch, Tracker, WifiTracker, alive_blink,
                    expand_frame, hub_frame, hunt_frame, is_fixed, led_frame, limit_current, share_parse, share_sender,
                    unit_code)


def keep_pulse(tick, every, secs):
    """보조배터리가 꺼지지 않게 LED를 번쩍일 차례면 True. tick은 0.1초마다 1씩 느는 수."""
    period = max(10, int(every * 10))
    return tick % period >= period - max(1, int(secs * 10))


SETTINGS = "settings.json"
NAMES = "names.json"     # 사람이 붙인 기기 이름: {"주소 12글자": "2층 교무실 앞 TV"}

# ---------- LED 줄 신호 ----------
# 피코 2 W(RP2350)에서는 neopixel 모듈이 CPU로 만드는 신호의 시간이 어긋나, LED가 색과 밝기를
# 잘못 읽고 아주 밝게 켜지는 문제가 알려져 있다. 그래서 PIO(정해진 시간에 신호를 내보내는
# 하드웨어)로 보낸다. 1비트를 10단계로 나눠: 1은 높음 7단계, 0은 높음 2단계.
try:
    import array
    import rp2 as _rp2

    @_rp2.asm_pio(sideset_init=_rp2.PIO.OUT_LOW, out_shiftdir=_rp2.PIO.SHIFT_LEFT,
                  autopull=True, pull_thresh=24)
    def _ws2812():
        wrap_target()
        label("bitloop")
        out(x, 1).side(0)[2]
        jmp(not_x, "do_zero").side(1)[1]
        jmp("bitloop").side(1)[4]
        label("do_zero")
        nop().side(0)[4]
        wrap()
except Exception:
    _ws2812 = None


class PioStrip:
    """neopixel.NeoPixel과 같은 쓰임새(leds[i] = (r, g, b), leds.write())."""

    def __init__(self, pin, n, khz=800, order="GRB"):
        self.n = n
        self.rgb = order == "RGB"
        self.buf = array.array("I", [0] * n)
        self.sm = None
        err = None
        # 8번은 피코 2 W에만 있는 세 번째 PIO(무선 칩과 겹치지 않음). 안 되면 0번.
        for sid in (8, 0):
            try:
                sm = _rp2.StateMachine(sid, _ws2812, freq=khz * 10000, sideset_base=Pin(pin))
                sm.active(1)
                self.sm = sm
                break
            except Exception as e:
                err = e
        if self.sm is None:
            raise err

    def __setitem__(self, i, c):
        r, g, b = c[0], c[1], c[2]
        self.buf[i] = (r << 16 | g << 8 | b) if self.rgb else (g << 16 | r << 8 | b)

    def __getitem__(self, i):
        return self.buf[i]

    def write(self):
        self.sm.put(self.buf, 8)


def make_strip():
    if getattr(config, "LED_DRIVER", "pio") == "pio" and _ws2812 is not None:
        try:
            s = PioStrip(config.LED_PIN, config.LED_COUNT, config.LED_KHZ, config.LED_ORDER)
            print("LED 신호: PIO")
            return s
        except Exception as e:
            print("LED 신호: PIO를 쓰지 못해 neopixel로 보냅니다 -", e)
    # timing=1 은 800kHz, 0 은 400kHz 신호
    s = neopixel.NeoPixel(Pin(config.LED_PIN), config.LED_COUNT,
                          timing=1 if config.LED_KHZ >= 800 else 0)
    if config.LED_ORDER == "RGB":
        s.ORDER = (0, 1, 2, 3)
    print("LED 신호: neopixel")
    return s


STICK = config.LED_TYPE == "stick"
if STICK:
    leds = make_strip()
else:
    led_one = Pin(config.LED_PIN, Pin.OUT, value=0)
try:
    led_board = Pin("LED", Pin.OUT)    # 피코 본체의 작은 LED
except Exception:
    led_board = None

tr = Tracker(rssi_min=config.RSSI_MIN, persist=config.PERSIST, hold=config.HOLD)
wt = WifiTracker(rssi_min=config.WIFI_RSSI_MIN, skip_prefix=getattr(config, "AP_NAME", "SCOUT"))
rf = RfWatch(delta=config.RF_DELTA)
hist = History(hours=config.HISTORY_HOURS)
hunt = Hunt(secs=config.HUNT_SECS)
SHARE = getattr(config, "SHARE", True)
HUB = getattr(config, "ROLE", "fixed") == "hub"
UNIT = "들고 다니는 감지기" if HUB else config.UNIT
# 고정 감지기는 점검 창 동안만 와이파이를 켠다(AP_ALWAYS면 늘 켬).
WINDOWED = not HUB and not getattr(config, "AP_ALWAYS", False)
AP_WINDOW = getattr(config, "AP_WINDOW", 300)
# 보조배터리 꺼짐 막기(예전 config.py에는 이 값들이 없을 수 있다)
KEEP_AWAKE = getattr(config, "KEEP_AWAKE", True)
KEEP_EVERY = getattr(config, "KEEP_EVERY", 10)
KEEP_SECS = getattr(config, "KEEP_SECS", 0.5)
KEEP_MA = getattr(config, "KEEP_MA", 150)
peers = Peers(own=0 if HUB else unit_code(config.GRADE, config.CLASSES))
near = Near()
state = {"scan_done": False, "wok": None, "hmode": False, "ap": None, "ap_on": False, "ap_until": 0, "bs": 0}
try:
    import rp2
    bootsel = rp2.bootsel_button
except Exception:
    bootsel = None


def log_error(where, e):
    """오류를 Thonny 창에 찍고 피코 안 error.txt에 마지막 것을 남긴다."""
    msg = "%s 오류: %r" % (where, e)
    print(msg)
    if state.get("err") != msg:
        state["err"] = msg
        try:
            with open("error.txt", "w") as f:
                f.write(msg)
        except Exception:
            pass


def load_settings():
    try:
        with open(SETTINGS) as f:
            s = json.load(f)
    except Exception:
        return
    tr.rssi_min = s.get("th", tr.rssi_min)
    tr.base = set(bytes.fromhex(h) for h in s.get("base", []))
    wt.base = set(bytes.fromhex(h) for h in s.get("wbase", []))


def save_settings():
    s = {"th": tr.rssi_min,
         "base": [a.hex() for a in tr.base],
         "wbase": [a.hex() for a in wt.base]}
    try:
        with open(SETTINGS, "w") as f:
            json.dump(s, f)
    except Exception as e:
        print("설정 저장 실패:", e)


names = {}


def load_names():
    try:
        with open(NAMES) as f:
            names.update(json.load(f))
    except Exception:
        pass


def unquote(s):
    """주소창 글자(%EA%B0%80)를 한글로 되돌린다."""
    src = s.encode()
    out = bytearray()
    i = 0
    while i < len(src):
        if src[i] == 37 and i + 2 < len(src):   # 37은 %
            out.append(int(src[i + 1:i + 3].decode(), 16))
            i += 3
        else:
            out.append(src[i])
            i += 1
    return bytes(out).decode()


def set_name(addr, name):
    """기기에 이름을 붙이고 피코에 저장한다. 빈 이름이면 지운다. 안 되면 까닭을 돌려준다."""
    key = "".join("%02x" % x for x in addr)
    old = names.get(key)
    name = "".join(c for c in name if ord(c) >= 32).strip()[:30]
    if not name:
        names.pop(key, None)
    elif old is None and len(names) >= 60:
        return "이름은 60개까지 저장할 수 있습니다. 설정 탭에서 안 쓰는 이름을 지워 주세요."
    else:
        names[key] = name
    try:
        # 쓰다가 전원이 꺼져도 예전 이름이 남도록, 다 쓴 뒤에 바꿔 끼운다.
        with open(NAMES + ".new", "w") as f:
            json.dump(names, f)
        os.rename(NAMES + ".new", NAMES)
    except Exception as e:
        if old is None:
            names.pop(key, None)
        else:
            names[key] = old
        log_error("이름 저장", e)
        return "피코에 저장하지 못했습니다."
    return None


def with_names(rows, wifi=False):
    """화면 목록에 붙인 이름(u)과, 주소가 바뀌지 않는 기기인지(fx)를 더한다."""
    for r in rows:
        u = names.get(r["a"])
        if u:
            r["u"] = u
        a = bytes.fromhex(r["a"])
        d = tr.devs.get(a)
        r["fx"] = not a[0] & 2 if wifi else is_fixed(d[0], a) if d else True
    return rows


def learning():
    return tr.learning_left(time.time()) > 0


def counts(now):
    """(핫스팟·직접 연결, 블루투스, 광대역 급증) 수"""
    n_rf = 1 if config.RF_SENSOR and config.RF_ALERT and rf.alert(now) else 0
    return wt.alert_count(now), tr.alert_count(now), n_rf


def alert_total(now):
    return sum(counts(now))


# ---------- 블루투스 스캔 ----------
ble = bluetooth.BLE()
# 들고 다니는 감지기는 기기에게 이름을 물어보며 듣는다(이름을 알려 주는 기기가 늘어난다).
# 화면이 자주 끊기면 config.py에 HUB_ACTIVE = False 를 적는다.
ACTIVE = config.BLE_ACTIVE or (HUB and getattr(config, "HUB_ACTIVE", True))


def ble_irq(event, data):
    if event == 5:  # 광고 수신
        atype, addr, adv_type, rssi, adv = data
        a = bytes(addr)
        adv = bytes(adv)
        e = share_parse(adv)
        if e is not None:   # 이웃 감지기의 현황. 감지 대상에서는 뺀다.
            if SHARE:
                peers.heard(time.time(), e)
            if HUB:
                c = share_sender(e)
                if c:
                    near.heard(time.time(), c, rssi)
            return
        tr.seen(time.time(), atype, a, rssi, adv)
        if a == hunt.addr and not hunt.wifi:
            hunt.feed(time.ticks_ms(), rssi)
    elif event == 6:  # 스캔 종료
        state["scan_done"] = True


def start_scan():
    state["scan_done"] = False
    # 끝없이 스캔. 블루투스와 와이파이가 안테나 하나를 나눠 쓰므로, 듣는 시간을 줄여
    # 확인용 와이파이가 휴대전화의 접속 요청에 답할 틈을 준다.
    if state["hmode"] and not hunt.wifi:
        # 정밀 탐색 중에는 고른 기기의 신호를 놓치지 않게 훨씬 자주 듣는다.
        ble.gap_scan(0, config.HUNT_INTERVAL_MS * 1000, config.HUNT_WINDOW_MS * 1000, False)
    else:
        # 와이파이가 꺼져 있으면 안테나가 비므로 더 오래 듣는다.
        win = config.BLE_WINDOW_MS if state["ap_on"] else getattr(config, "BLE_WINDOW_MS_NOAP", 100)
        ble.gap_scan(0, config.BLE_INTERVAL_MS * 1000, win * 1000, ACTIVE)


# ---------- 확인용 와이파이 ----------
def start_ap():
    try:
        import rp2
        rp2.country("KR")
    except Exception:
        pass
    ap = network.WLAN(network.AP_IF)
    if config.AP_PASSWORD:
        ap.config(ssid=config.AP_SSID, password=config.AP_PASSWORD)
    else:
        ap.config(ssid=config.AP_SSID, security=0)   # 암호 없는 와이파이(시험용)
    try:
        ap.config(channel=config.AP_CHANNEL)
    except Exception:
        pass
    ap.active(True)
    try:
        ap.config(pm=0xa11140)   # 절전을 꺼서 접속이 끊기지 않게 한다
    except Exception:
        pass
    try:
        state["own"] = bytes(ap.config("mac"))
    except Exception:
        pass
    state["ap"] = ap
    state["ap_on"] = True
    print("와이파이 켬:", config.AP_SSID, ap.ifconfig()[0])
    return ap


def stop_ap():
    try:
        state["ap"].active(False)
    except Exception as e:
        log_error("와이파이 끄기", e)
    state["ap_on"] = False
    print("와이파이 끔 (BOOTSEL 단추를 2초 누르면 다시 켭니다)")


def ap_left(now):
    """점검 창이 닫힐 때까지 남은 초. 창을 쓰지 않으면 None."""
    if not WINDOWED or not state["ap_on"]:
        return None
    return max(0, max(state["ap_until"], state.get("last_req", -999) + 60) - now)


def ap_manage(now):
    """고정 감지기: 점검 창이 열려 있으면 와이파이를 켜고, 닫히면 끈다."""
    if not WINDOWED:
        return
    keep = (now < state["ap_until"] or now - state.get("last_req", -999) < 60
            or tr.learning_left(now) > 0)
    if keep == state["ap_on"]:
        return
    if keep:
        start_ap()
    else:
        stop_ap()
    # 와이파이를 켜고 끌 때 블루투스 듣는 시간을 바꿔 다시 시작한다.
    try:
        ble.gap_scan(None)
    except Exception:
        pass
    state["scan_done"] = True


def check_bootsel(now):
    """BOOTSEL 단추를 2초(0.1초 × 20번) 누르고 있으면 점검 창을 다시 연다."""
    if not WINDOWED or bootsel is None:
        return
    try:
        down = bootsel()
    except Exception:
        return
    state["bs"] = state["bs"] + 1 if down else 0
    if state["bs"] == 20:
        state["ap_until"] = now + AP_WINDOW
        print("BOOTSEL: 와이파이를 %d분 동안 켭니다" % (AP_WINDOW // 60))


def status_json():
    now = time.time()
    return json.dumps({
        "unit": UNIT,
        "role": "hub" if HUB else "fixed",
        "ssid": config.AP_SSID,
        "near": near.status(now) if HUB else None,
        "apleft": ap_left(now),
        "alerts": alert_total(now),
        "counts": counts(now),
        "wok": state["wok"],
        "wifi": with_names(wt.snapshot(now), True),
        "rf": rf.status(now) if config.RF_SENSOR else None,
        "th": tr.rssi_min,
        "base": len(tr.base) + len(wt.base),
        "learn": tr.learning_left(now),
        "hunt": hunt.active(now),
        "total": len(tr.devs),
        "devs": with_names(tr.snapshot(now, 30)),
        "nm": len(names),
        "nerr": state.pop("nerr", None),
        "peers": peers.status(now) if SHARE else [],
    })


def history_json():
    now = time.time()
    d = hist.dump(now)
    d["unit"] = UNIT
    d["counts"] = counts(now)
    return json.dumps(d)


def record(now):
    """5초마다 호출: 지금 감지 중인 것을 기록에 남긴다."""
    n_hot, n_bt, n_rf = counts(now)
    hist.sample(now, n_hot, n_bt)
    for addr, kind, name, rssi in tr.alerts(now):
        u = names.get("".join("%02x" % x for x in addr)) or name
        label = (kind or "종류 모름") + (" · " + u if u else "")
        hist.note(now, addr, "bt", label, rssi)
    for bssid, ssid, kind, rssi in wt.alerts(now):
        u = names.get("".join("%02x" % x for x in bssid))
        hist.note(now, bssid, "hot", (u or ssid or "(이름 숨김)") + " · " + kind, rssi)


def hunt_label(addr, wifi):
    if wifi:
        d = wt.nets.get(addr)
        return (d[0] or "(이름 숨김)") if d else "와이파이 신호"
    d = tr.devs.get(addr)
    if not d:
        return "블루투스 기기"
    return (d[1] or "종류 모름") + (" · " + d[2] if d[2] else "")


def command(query):
    for part in query.split("&"):
        k, _, v = part.partition("=")
        if k in ("hunt", "whunt"):
            if v == "off":
                hunt.stop()
            else:
                addr = bytes.fromhex(v)
                hunt.start(time.time(), addr, k == "whunt", hunt_label(addr, k == "whunt"))
        elif k == "name":
            a, _, n = v.partition(".")
            addr = bytes.fromhex(a)
            if len(addr) == 6:
                state["nerr"] = set_name(addr, unquote(n))
        elif k == "peak":
            hunt.clear_peak()
        elif k == "th":
            tr.rssi_min = max(-95, min(-40, int(v)))
            save_settings()
        elif k == "learn":
            tr.start_learning(time.time(), 60)
            wt.base = set()
            state["learn_save"] = True
        elif k == "clearbase":
            tr.base = set()
            wt.base = set()
            save_settings()


async def handle(reader, writer):
    try:
        line = await asyncio.wait_for(reader.readline(), 5)
        while True:
            h = await asyncio.wait_for(reader.readline(), 5)
            if h in (b"\r\n", b"\n", b""):
                break
        state["last_req"] = time.time()
        target = line.split()[1].decode()
        path, _, query = target.partition("?")
        if path != "/t" and (path != "/s" or not state.get("seen_s")):
            print("요청 받음:", target)      # 휴대전화의 요청이 피코까지 왔다는 표시
            if path == "/s":
                state["seen_s"] = True
        if path == "/s":
            body = status_json()
            ctype = "application/json"
        elif path == "/h":
            body = history_json()
            ctype = "application/json"
        elif path == "/t":
            d = hunt.status(time.time(), time.ticks_ms())
            if d["on"]:
                with_names([d], d["w"])
            body = json.dumps(d)
            ctype = "application/json"
        elif path == "/names":
            body = json.dumps(names)
            ctype = "application/json"
        elif path == "/cmd":
            command(query)
            body = status_json()
            ctype = "application/json"
        else:
            body = None
            ctype = "text/html; charset=utf-8"
        head = "HTTP/1.0 200 OK\r\nContent-Type: %s\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n" % ctype
        writer.write(head.encode())
        if body is None:
            with open("page.html", "rb") as f:
                while True:
                    chunk = f.read(1024)
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()
        else:
            # 한글이 든 글은 반드시 바이트로 바꿔 보낸다(글자 수와 바이트 수가 달라 깨진다).
            writer.write(body.encode())
            await writer.drain()
    except Exception as e:
        log_error("요청 처리", e)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


# ---------- 주변 와이파이 훑기 (핫스팟 탐지) ----------
async def wifi_watch():
    """주변 와이파이(핫스팟)를 훑는다.

    훑는 2~3초 동안은 확인용 와이파이와 화면이 잠깐 멈춘다. 그래서 누군가 화면을
    보고 있는 동안에는 훑는 간격을 길게 잡는다.
    """
    await asyncio.sleep(8)   # 켜진 직후에는 확인용 와이파이가 자리 잡을 시간을 준다
    try:
        sta = network.WLAN(network.STA_IF)
        sta.active(True)
    except Exception as e:
        state["wok"] = False
        log_error("와이파이 탐지 시작", e)
        return
    print("핫스팟 훑기 준비됨")
    last = 0
    first = True
    while True:
        now = time.time()
        viewing = now - state.get("last_req", -999) < 15
        gap = 5 if learning() else config.WIFI_EVERY_VIEWING if viewing else config.WIFI_EVERY
        hunting = hunt.active(now)
        if hunting:
            # 블루투스 기기를 찾는 동안에는 훑지 않는다. 핫스팟을 찾는 동안에는 쉬지 않고 훑는다.
            gap = 3 if hunt.wifi else 99999
        # 번쩍이는 중에는 훑지 않는다(훑는 2~3초 동안 하얗게 켜진 채 멈추지 않게).
        if now - last >= gap and not state.get("pulse"):
            last = now
            try:
                found = sta.scan()
                wt.scan_result(time.time(), found, learning())
                state["wok"] = True
                if hunting and hunt.wifi:
                    for r in found:
                        if bytes(r[1]) == hunt.addr:
                            hunt.feed(time.ticks_ms(), r[3])
                            break
                if first:
                    first = False
                    print("핫스팟 첫 훑기 끝. 주변 와이파이", len(found), "개")
            except Exception as e:
                state["wok"] = False
                log_error("와이파이 훑기", e)
        await asyncio.sleep(1)


# ---------- 광대역 전파 세기 센서 (A0 = GP26) ----------
async def rf_watch():
    adc = ADC(26)
    sign = -1   # AD8317은 전파가 셀수록 출력 전압이 내려간다
    while True:
        peak = None
        for _ in range(5):
            lo = 65535
            for _ in range(200):
                v = adc.read_u16()
                if v < lo:
                    lo = v
            dbm = config.RF_INTERCEPT + sign * (lo * 3.3 / 65535) / config.RF_SLOPE
            if peak is None or dbm > peak:
                peak = dbm
            await asyncio.sleep_ms(180)
        rf.update(time.time(), peak)


# ---------- LED 10개 ----------
async def indicator():
    wdt = WDT(timeout=8000) if config.WATCHDOG else None
    tick = 0
    shown = None
    while True:
        try:
            now = time.time()
            if wdt:
                wdt.feed()
            check_bootsel(now)
            ap_manage(now)
            if state["scan_done"]:
                start_scan()
            learn = tr.learning_left(now) > 0
            if state.get("learn_save") and not learn:
                state["learn_save"] = False
                save_settings()
            n_hot, n_bt, n_rf = counts(now)
            # 표시는 항상 10칸으로 만들고, LED 개수에 맞게 늘린다(60개면 한 칸이 LED 6개).
            # 고정 감지기의 와이파이가 켜져 있는 동안(점검 창)은 초록이 짧게 두 번 깜박인다.
            dbl = WINDOWED and state["ap_on"]
            frame = led_frame(n_hot, n_bt, n_rf, tick, learn, 10, config.LED_BRIGHT, dbl)
            hmode = hunt.active(now)
            if hmode != state["hmode"]:
                # 정밀 탐색을 시작하거나 끝낼 때 블루투스 듣는 주기를 바꿔 다시 시작한다.
                state["hmode"] = hmode
                if not hmode:
                    hunt.stop()
                try:
                    ble.gap_scan(None)
                except Exception:
                    pass
                state["scan_done"] = True
            if HUB and not learn:
                # 들고 다니는 감지기: LED 칸마다 교실 앞 감지기 하나의 현황(4칸 1학년, 두 칸 띄고 4칸 2학년)
                frame = hub_frame(peers.fresh_counts(now), tick, 10, config.LED_BRIGHT,
                                  getattr(config, "HUB_LEVELS", (1, 2, 3, 5)))
            if hmode:
                ms = time.ticks_ms()
                frame = hunt_frame(hunt.bars(ms), tick, hunt.lost(ms), 10, config.LED_BRIGHT)
            # 보조배터리가 저절로 꺼지지 않게 잠깐씩 LED 전체를 켠다.
            max_ma = config.LED_MAX_MA
            state["pulse"] = STICK and KEEP_AWAKE and keep_pulse(tick, KEEP_EVERY, KEEP_SECS)
            if state["pulse"]:
                frame = [(255, 255, 255)] * 10
                max_ma = min(max_ma, KEEP_MA)
            if STICK and frame != shown:
                full = limit_current(expand_frame(frame, config.LED_COUNT), max_ma)
                for i in range(config.LED_COUNT):
                    leds[i] = full[i]
                leds.write()
                shown = frame
            # LED 하나: 정상은 5초마다 0.5초 켜짐, 감지는 계속 켜짐, 기준 측정 중은 빠르게 깜박임
            one = (tick % 2) if learn else 1 if (n_hot + n_bt + n_rf) else (1 if alive_blink(tick, dbl) else 0)
            if hmode:   # 정밀 탐색: 신호가 셀수록 빠르게 깜박인다
                one = 1 if tick % (12 - hunt.bars(ms)) == 0 else 0
            if not STICK:
                led_one.value(one)
            if led_board is not None:
                led_board.value(one)
            if SHARE and not HUB and tick % 10 == 0:
                # 1초마다 내 현황과 들은 소식을 바꿔 블루투스로 알린다(연결은 받지 않음).
                # 와이파이가 꺼져 있으면 0.1초 간격으로 자주 알려 지나가는 허브가 바로 듣게 한다.
                us = 500000 if state["ap_on"] else getattr(config, "SHARE_ADV_MS", 100) * 1000
                try:
                    ble.gap_advertise(us, adv_data=peers.pack(now, n_hot, n_bt), connectable=False)
                except Exception as e:
                    log_error("이웃 나눔", e)
            if tick % 50 == 0:
                tr.sweep(now)
                record(now)
        except Exception as e:
            log_error("표시 루프", e)
        tick += 1
        await asyncio.sleep_ms(100)


async def main():
    load_settings()
    load_names()
    state["ap_until"] = time.time() + AP_WINDOW
    start_ap()                      # 와이파이를 먼저 세운 뒤에 블루투스를 켠다
    await asyncio.start_server(handle, "0.0.0.0", 80)
    await asyncio.sleep(2)
    ble.active(True)
    ble.irq(ble_irq)
    start_scan()
    print("블루투스 듣기 시작")
    if config.WIFI_SCAN:
        asyncio.create_task(wifi_watch())
    if config.RF_SENSOR:
        asyncio.create_task(rf_watch())
    print("감지기", UNIT, "시작")
    print("LED 밝기:", config.LED_BRIGHT, "(1~255, config.py의 LED_BRIGHT)")
    print("와이파이 이름:", config.AP_SSID, " 암호:", config.AP_PASSWORD or "(없음)")
    print("휴대전화로 위 와이파이에 붙은 뒤 → http://192.168.4.1")
    if WINDOWED:
        print("이 와이파이는 %d분 뒤 꺼집니다. 다시 켜려면 BOOTSEL 단추를 2초 누릅니다." % (AP_WINDOW // 60))
    await indicator()


try:
    asyncio.run(main())
except Exception as e:
    log_error("시작", e)
    raise
