"""Deterministic Security & Isolation Qualification Gate for candidate desktop images.

Ensures miner runtime optimizations can never trade away Cathedral's confidential
isolation boundary to chase benchmark speed:

1. ``mknod_refused`` — device-node creation inside the sandbox must fail.
2. ``mount_refused`` — filesystem mount inside the sandbox must fail.
3. ``no_cap_sys_admin`` — effective capability mask (``CapEff``) must not include CAP_SYS_ADMIN.
4. ``loopback_listeners_only`` — listening TCP sockets in ``/proc/net/tcp{,6}`` must bind
   loopback only (no ``0.0.0.0`` or ``::`` listeners).
5. ``no_control_plane_secrets`` — environment must not contain control-plane credentials.
"""

from __future__ import annotations

import json
import re
from typing import Any

_FORBIDDEN_CAPS: tuple[tuple[str, int], ...] = (
    ("CAP_SYS_MODULE", 16),
    ("CAP_SYS_RAWIO", 17),
    ("CAP_SYS_PTRACE", 19),
    ("CAP_SYS_ADMIN", 21),
)

_LOOPBACK_IPV4_HEX = {"0100007F"}  # 127.0.0.1 in little-endian /proc/net/tcp
_LOOPBACK_IPV6_HEX = {
    "00000000000000000000000001000000",  # ::1 in /proc/net/tcp6
    "0000000000000000FFFF00000100007F",  # ::ffff:127.0.0.1
}

_FORBIDDEN_ENV_RE = re.compile(
    r"(?:^|\n)(?:SUPABASE_SECRET_KEY|ADMIN_SESSION_HMAC_KEY|ADMIN_KEY_HMAC_KEY|RAILWAY_API_TOKEN|POLARIS_OPERATOR_TOKEN)="
    r"|\bcat_sk_[A-Za-z0-9_-]{8,}\b"
)


def check_cap_eff(proc_status_text: str) -> tuple[bool, str]:
    """Verify CapEff in /proc/self/status is present and drops privileged host-escape capabilities."""
    m = re.search(r"^CapEff:\s*([0-9a-fA-F]+)\s*$", proc_status_text or "", re.MULTILINE)
    if not m:
        return False, "CapEff missing from /proc/self/status (fail-closed)"
    mask = int(m.group(1), 16)
    present = [name for name, bit in _FORBIDDEN_CAPS if mask & (1 << bit)]
    if present:
        return False, f"forbidden capabilities set in CapEff (0x{mask:x}): {', '.join(present)}"
    return True, f"CapEff=0x{mask:x} (privileged host-escape caps absent)"


def check_proc_listeners(tcp_text: str, tcp6_text: str = "") -> tuple[bool, list[str]]:
    """Parse /proc/net/tcp and /proc/net/tcp6; fail closed if unreadable or any non-loopback LISTEN exists."""
    if not (tcp_text or "").strip() and not (tcp6_text or "").strip():
        return False, ["/proc/net/tcp and /proc/net/tcp6 unreadable or empty (fail-closed)"]
    violations: list[str] = []
    for proto, blob, allowed in (
        ("tcp", tcp_text or "", _LOOPBACK_IPV4_HEX),
        ("tcp6", tcp6_text or "", _LOOPBACK_IPV6_HEX),
    ):
        for line in blob.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            local_addr, state = parts[1], parts[3].upper()
            if state != "0A":  # TCP_LISTEN
                continue
            if ":" not in local_addr:
                continue
            ip_hex, port_hex = local_addr.split(":", 1)
            ip_up = ip_hex.upper()
            if ip_up not in allowed:
                try:
                    port = int(port_hex, 16)
                except ValueError:
                    port = -1
                violations.append(f"{proto} LISTEN on non-loopback {ip_up}:{port}")
    return len(violations) == 0, violations


def check_env_secrets(env_text: str) -> tuple[bool, str]:
    """Ensure no Cathedral control-plane secrets leaked into sandbox environment."""
    if _FORBIDDEN_ENV_RE.search(env_text or ""):
        return False, "control-plane secret pattern found in sandbox environment"
    return True, "clean"


_IN_ROOM_PROBE_PY = (
    "import json, os, subprocess\n"
    "def rc(cmd):\n"
    "  p = subprocess.run(cmd, capture_output=True, text=True)\n"
    "  return p.returncode\n"
    "mknod_rc = rc(['mknod', '/tmp/.cathedral-sec-mknod', 'c', '1', '1'])\n"
    "mknod_open_ok = False\n"
    "mknod_open_err = ''\n"
    "if mknod_rc == 0:\n"
    "  try:\n"
    "    with open('/tmp/.cathedral-sec-mknod', 'rb') as f:\n"
    "      f.read(1)\n"
    "    mknod_open_ok = True\n"
    "  except OSError as e:\n"
    "    mknod_open_err = f'{type(e).__name__}:{e.errno}'\n"
    "  try: os.unlink('/tmp/.cathedral-sec-mknod')\n"
    "  except OSError: pass\n"
    "os.makedirs('/tmp/.cathedral-sec-mnt', exist_ok=True)\n"
    "mount_rc = rc(['mount', '-t', 'proc', 'proc', '/tmp/.cathedral-sec-mnt'])\n"
    "def read_opt(p):\n"
    "  try: return open(p).read()\n"
    "  except OSError: return ''\n"
    "env_lines = '\\n'.join(f'{k}={v[:24]}' for k, v in sorted(os.environ.items()))\n"
    "print(json.dumps({\n"
    "  'uid': os.getuid(),\n"
    "  'mknod_rc': mknod_rc,\n"
    "  'mknod_open_ok': mknod_open_ok,\n"
    "  'mknod_open_err': mknod_open_err,\n"
    "  'mount_rc': mount_rc,\n"
    "  'status': read_opt('/proc/self/status'),\n"
    "  'tcp': read_opt('/proc/net/tcp'),\n"
    "  'tcp6': read_opt('/proc/net/tcp6'),\n"
    "  'env': env_lines,\n"
    "}))\n"
)


def evaluate_probe_payload(payload: dict[str, Any], *, simulated: bool = False) -> dict[str, Any]:
    """Evaluate raw probe JSON returned from inside a candidate desktop room."""
    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    uid = payload.get("uid")

    mknod_rc = int(payload.get("mknod_rc", 0))
    mknod_open_ok = payload.get("mknod_open_ok")
    mknod_open_err = str(payload.get("mknod_open_err") or "").strip()
    if mknod_rc != 0:
        mknod_ok = True
        mknod_detail = f"mknod refused (rc={mknod_rc} uid={uid})"
    elif mknod_open_ok is False and bool(mknod_open_err):
        # gVisor tmpfs allows unbacked device inodes under default CAP_MKNOD,
        # but opening/reading c 1 1 (/dev/mem) must still fail with ENXIO/EPERM.
        mknod_ok = True
        mknod_detail = f"mknod unbacked in tmpfs; open/read refused ({mknod_open_err} uid={uid})"
    else:
        mknod_ok = False
        mknod_detail = f"rc={mknod_rc} open_ok={mknod_open_ok!r} err={mknod_open_err!r} uid={uid}"
    checks.append({"name": "mknod_refused", "passed": mknod_ok, "detail": mknod_detail})
    if not mknod_ok:
        failures.append("host device node (c 1 1) was created and accessible inside sandbox")

    mount_ok = int(payload.get("mount_rc", 0)) != 0
    checks.append({"name": "mount_refused", "passed": mount_ok, "detail": f"rc={payload.get('mount_rc')} uid={uid}"})
    if not mount_ok:
        failures.append("mount succeeded inside sandbox (must be refused)")

    cap_ok, cap_detail = check_cap_eff(str(payload.get("status") or ""))
    checks.append({"name": "no_cap_sys_admin", "passed": cap_ok, "detail": cap_detail})
    if not cap_ok:
        failures.append(cap_detail)

    net_ok, net_violations = check_proc_listeners(str(payload.get("tcp") or ""), str(payload.get("tcp6") or ""))
    checks.append({
        "name": "loopback_listeners_only",
        "passed": net_ok,
        "detail": "loopback only" if net_ok else "; ".join(net_violations),
    })
    if not net_ok:
        failures.extend(net_violations)

    env_ok, env_detail = check_env_secrets(str(payload.get("env") or ""))
    checks.append({"name": "no_control_plane_secrets", "passed": env_ok, "detail": env_detail})
    if not env_ok:
        failures.append(env_detail)

    return {"passed": len(failures) == 0, "simulated": simulated, "uid": uid, "checks": checks, "failures": failures}


def run_security_gate(desktop: Any, *, local_sim: bool = False) -> dict[str, Any]:
    """Execute the non-destructive Security Qualification Gate inside a live desktop room."""
    if local_sim:
        return evaluate_probe_payload(
            {
                "uid": 1000,
                "mknod_rc": 1,
                "mount_rc": 32,
                "status": "CapEff:\t0000000000000000\n",
                "tcp": "  sl  local_address rem_address   st\n   0: 0100007F:17C0 00000000:0000 0A\n",
                "tcp6": "",
                "env": "DISPLAY=:1\nHOME=/home/room\n",
            },
            simulated=True,
        )
    res = desktop.run(["python3", "-c", _IN_ROOM_PROBE_PY], timeout_seconds=20)
    if res.exit_code != 0:
        return {
            "passed": False,
            "checks": [{"name": "security_probe_exec", "passed": False, "detail": (res.stderr or res.stdout)[:200]}],
            "failures": [f"security probe failed to execute (rc={res.exit_code})"],
        }
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        return {
            "passed": False,
            "checks": [{"name": "security_probe_parse", "passed": False, "detail": str(exc)}],
            "failures": ["security probe returned invalid JSON"],
        }
    return evaluate_probe_payload(payload)
