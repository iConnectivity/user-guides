#!/usr/bin/env python3
"""
sysex_check.py - decode and validate iConnectivity SysEx messages.

Works with both protocols:
  * Classic  ("Common System Exclusive Commands", Rev. 27)  class byte 0x7E
  * TNG      ("Common System Exclusive Commands TNG", Rev. 5) class byte 0x7D

Command line:
  python3 sysex_check.py "F0 00 01 73 7E 00 00 00 00 00 00 00 00 00 40 01 00 00 3F F7"
  python3 sysex_check.py "F0 00 01 73 7E ... xx F7"     # 'xx' = compute the checksum

Accepts bytes as "F0 00 01", "0xF0, 0x00, 0x01" or "F00001". A checksum byte
written as xx / ?? is treated as unknown and computed for you. Several
messages can be checked at once; each F0 ... F7 is checked separately.

Checksum rule (both specs): 2's complement of the sum of every byte in the
BODY (everything after the 5-byte header, up to but not including the
checksum), masked to 7 bits.

The web SysEx Checker (sysex-checker-code-block.html) runs this same file in
the browser with Pyodide and calls check(), so keep check()'s return format
stable: a list of dicts with keys ok, protocol, fields, problems, notes,
checksum, fixed, bytes.
"""
import re
import sys

VERSION = "2026-11-24"

MFR = [0x00, 0x01, 0x73]
PRODUCTS = {
    1: "iConnectMIDI (no SysEx support)", 2: "mio10", 3: "mio", 4: "iConnectMIDI1",
    5: "iConnectMIDI2+", 6: "iConnectMIDI4+", 7: "iConnectAUDIO4+", 8: "iConnectAUDIO2+",
    9: "mio2", 10: "mio4", 11: "PlayAUDIO12", 12: "AUDIO4c", 13: "ConnectAUDIO2/4",
    14: "mioXL", 15: "mioXM", 16: "mioXC", 17: "PlayAUDIO1U", 18: "PlayAUDIO2U", 19: "PlayAUDIO2D",
}
TNG_PRODUCTS = set(range(14, 20))
TNG_MSG_CLASSES = {
    0x01: "HstSesnVal", 0x02: "GetParmDef", 0x03: "GetParmVal", 0x04: "GetCmdDef",
    0x10: "SetParmVal", 0x11: "SetCmdVal", 0x40: "Ack", 0x41: "DevSesnVal",
    0x42: "RetParmDef", 0x43: "RetParmVal", 0x44: "RetCmdDef", 0x50: "NotParmVal",
    0x70: "BulkTransfer",
}
TNG_DATA_CLASSES = {
    0x00: "(none)", 0x01: "SessionInfo", 0x02: "DeviceInfo", 0x03: "DeviceFeature",
    0x04: "HardwareInfo", 0x05: "MIDIInfo", 0x06: "MIDIPortInfo", 0x07: "MIDIFeature",
    0x08: "AudioInfo", 0x09: "AudioPortInfo", 0x0A: "AudioChannelInfo",
    0x0B: "AudioAutomationInfo", 0x70: "BulkData",
}
TNG_ACK_ERRORS = {
    0x00: "No error", 0x01: "Malformed message (bad length / bad checksum)",
    0x02: "Message class not supported", 0x03: "Data class not supported",
    0x04: "Message in too large", 0x05: "Message out too large",
    0x06: "Data block length is invalid", 0x07: "Data block type is invalid",
    0x08: "Argument ID is invalid", 0x09: "Argument value is invalid",
    0x0A: "Parameter ID is invalid", 0x0B: "Parameter value is invalid",
    0x0C: "Invalid characters used for name", 0x0D: "Command ID is invalid",
    0x0E: "Command value is invalid", 0x0F: "Command argument is invalid",
    0x10: "Required ArgVal block missing or not first", 0x11: "Sub ID is invalid",
    0x12: "Sub ID value is invalid", 0x13: "Command failed",
}
CLASSIC_ACK_ERRORS = {0x00: "no error", 0x01: "unknown command",
                      0x02: "malformed message", 0x03: "command failed"}

CLASSIC_MIN = 5 + 13 + 2   # header + fixed body fields + checksum + footer
TNG_MIN = 5 + 17 + 2


def parse_bytes(text):
    """Turn pasted text into a list of byte values (None = unknown 'xx')."""
    tokens = re.findall(r"0x[0-9a-fA-F]{1,2}|0x[xX?]{2}|[xX?]{2}|[0-9a-fA-F]{2}", text)
    out = []
    for t in tokens:
        t = t[2:] if t.lower().startswith("0x") else t
        out.append(None if t.lower() in ("xx", "??") else int(t, 16))
    return out


def split_messages(data):
    """Split a byte list into F0 ... F7 messages. Bytes outside messages are returned as strays."""
    msgs, cur, strays = [], None, []
    for b in data:
        if b == 0xF0:
            if cur:
                msgs.append(cur)        # unterminated message, check it anyway
            cur = [b]
        elif cur is not None:
            cur.append(b)
            if b == 0xF7:
                msgs.append(cur)
                cur = None
        else:
            strays.append(b)
    if cur:
        msgs.append(cur)
    return msgs, strays


def join7(bs):
    v = 0
    for b in bs:
        v = (v << 7) | (b & 0x7F)
    return v


def checksum(body):
    return (-sum(body)) & 0x7F


def hexs(bs):
    return " ".join("xx" if b is None else f"{b:02X}" for b in bs)


def _product(pid, tng):
    if pid == 0:
        return "0 (wildcard: all products)"
    name = PRODUCTS.get(pid)
    if not name:
        return f"{pid} (unknown{' / not in spec list' if tng else ''})"
    return f"{pid} ({name})"


def check_one(msg):
    """Check a single message. Returns a dict (see module docstring)."""
    r = {"ok": False, "protocol": None, "fields": [], "problems": [], "notes": [],
         "checksum": None, "fixed": None, "bytes": hexs(msg)}
    P, F, N = r["problems"], r["fields"], r["notes"]

    if not msg or msg[0] != 0xF0:
        P.append("A SysEx message must start with F0.")
        return r
    if msg[-1] != 0xF7:
        P.append("The message doesn't end with F7. Check whether it was cut off.")
        return r
    if len(msg) < 8:
        P.append(f"Only {len(msg)} bytes. That's too short to be an iConnectivity message.")
        return r
    if msg[1:4] != MFR:
        P.append(f"Manufacturer ID is {hexs(msg[1:4])}, not iConnectivity's 00 01 73.")
    cls = msg[4]
    body, ck = msg[5:-2], msg[-2]
    if None in body:
        P.append("'xx' can only be used for the checksum byte (the byte just before F7).")
        return r
    if any(b > 0x7F for b in body):
        bad = [f"{b:02X}" for b in body if b > 0x7F]
        P.append(f"Every byte between the header and F7 must be 7-bit (00-7F). Found: {', '.join(bad[:6])}.")

    if cls == 0x7E:
        r["protocol"] = "Classic (0x7E)"
        if len(msg) < CLASSIC_MIN:
            P.append(f"A classic message needs at least {CLASSIC_MIN} bytes; this one has {len(msg)}.")
            return r
        pid, snum = join7(body[0:2]), join7(body[2:7])
        tid = join7(body[7:9])
        cmd = join7(body[9:11])
        flags = "Query / Write" if cmd & 0x2000 else "Answer / Read"
        cmd_id = cmd & 0x3FF
        dlen = join7(body[11:13])
        actual = len(body) - 13
        F += [["Protocol", r["protocol"]],
              ["Product ID", _product(pid, False)],
              ["Serial number", f"{snum}{' (wildcard)' if snum == 0 else ''}"],
              ["Transaction ID", str(tid)],
              ["Command", f"ID 0x{cmd_id:02X}, {flags}"],
              ["Data length", f"{dlen} (actual {actual})"]]
        if dlen != actual:
            P.append(f"Data length field says {dlen}, but {actual} data bytes are present.")
        if cmd_id == 0x0F and actual >= 3:
            ec = body[15]
            F.append(["ACK error code", f"0x{ec:02X} {CLASSIC_ACK_ERRORS.get(ec, 'unknown')}"])
        if pid in TNG_PRODUCTS:
            N.append(f"{PRODUCTS[pid]} uses the TNG protocol (class byte 7D), not classic (7E).")
    elif cls == 0x7D:
        r["protocol"] = "TNG (0x7D)"
        if len(msg) < TNG_MIN:
            P.append(f"A TNG message needs at least {TNG_MIN} bytes; this one has {len(msg)}.")
            return r
        pid, snum = join7(body[0:2]), join7(body[2:7])
        sid, tid = join7(body[7:11]), join7(body[11:15])
        mlen = join7(body[15:17])
        content = body[17:]
        F += [["Protocol", r["protocol"]],
              ["Product ID", _product(pid, True)],
              ["Serial number", f"{snum}{' (wildcard)' if snum == 0 else ''}"],
              ["Session ID", str(sid)],
              ["Transaction ID", str(tid)],
              ["Message length", f"{mlen} (actual {len(content)})"]]
        if mlen != len(content):
            P.append(f"Message length field says {mlen}, but {len(content)} content bytes are present.")
        if len(content) >= 2:
            mc, dc = content[0], content[1]
            F.append(["Message type", f"{TNG_MSG_CLASSES.get(mc, f'0x{mc:02X} (unknown)')} : "
                                      f"{TNG_DATA_CLASSES.get(dc, f'0x{dc:02X} (unknown)')}"])
            if mc == 0x40 and len(content) >= 5:
                F.append(["Ack for", f"{TNG_MSG_CLASSES.get(content[2], hex(content[2]))} : "
                                     f"{TNG_DATA_CLASSES.get(content[3], hex(content[3]))}"])
                F.append(["Ack error code", f"0x{content[4]:02X} {TNG_ACK_ERRORS.get(content[4], 'unknown')}"])
        elif len(content) == 0:
            F.append(["Message type", "Ping (no content)"])
        if pid and pid not in TNG_PRODUCTS and pid in PRODUCTS:
            N.append(f"{PRODUCTS[pid]} uses the classic protocol (class byte 7E), not TNG (7D).")
    else:
        P.append(f"Class byte is 0x{cls:02X}. iConnectivity messages use 0x7D (TNG) or 0x7E (classic).")
        return r

    good = checksum(body)
    if ck is None:
        r["checksum"] = f"0x{good:02X} (computed)"
        r["fixed"] = hexs(msg[:-2] + [good, 0xF7])
    elif ck == good:
        r["checksum"] = f"0x{ck:02X} OK"
    else:
        r["checksum"] = f"0x{ck:02X} wrong (should be 0x{good:02X})"
        P.append(f"Checksum is 0x{ck:02X} but should be 0x{good:02X}.")
        r["fixed"] = hexs(msg[:-2] + [good, 0xF7])
    F.append(["Checksum", r["checksum"]])
    r["ok"] = not P
    return r


def check(text):
    """Check every message in pasted text. Returns a list of result dicts."""
    data = parse_bytes(text)
    if not data:
        return [{"ok": False, "protocol": None, "fields": [], "notes": [], "checksum": None,
                 "fixed": None, "bytes": "", "problems": ["No hex bytes found. Paste bytes like F0 00 01 73 …"]}]
    msgs, strays = split_messages(data)
    if not msgs:
        return [check_one(data)]
    results = [check_one(m) for m in msgs]
    if strays:
        results[0]["notes"].append(f"Ignored {len(strays)} byte(s) outside F0 … F7.")
    return results


def report(msg, fix=False):
    """Text report for one message (kept for the command line)."""
    r = check_one(msg)
    lines = [f"{k + ':':16} {v}" for k, v in r["fields"]]
    if r["fixed"]:
        lines.append(f"{'Complete:':16} {r['fixed']}")
    lines += ["Note: " + n for n in r["notes"]]
    if r["problems"]:
        lines.append("PROBLEMS:")
        lines += ["  - " + p for p in r["problems"]]
    return lines, not r["ok"]


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--fix"]
    if not args:
        print(__doc__)
        sys.exit(1)
    bad_any = False
    results = check(" ".join(args))
    for i, r in enumerate(results, 1):
        if len(results) > 1:
            print(f"--- Message {i}")
        lines = [f"{k + ':':16} {v}" for k, v in r["fields"]]
        if r["fixed"]:
            lines.append(f"{'Complete:':16} {r['fixed']}")
        lines += ["Note: " + n for n in r["notes"]]
        if r["problems"]:
            lines.append("PROBLEMS:")
            lines += ["  - " + p for p in r["problems"]]
        print("\n".join(lines))
        bad_any |= not r["ok"]
    sys.exit(1 if bad_any else 0)
