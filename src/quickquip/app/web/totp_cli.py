"""Host-side management CLI for Web Admin TOTP credentials (``qqtotp``).

Follows the unified host-CLI contract (subcommand tree, ``-o text|json``,
zero-side-effect read-only inspection, explicit TTY / ``--force`` guards) so
future ``qqctl auth totp ...`` can mount the exact same domain layer.
"""

from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable, Sequence

from quickquip.app.web.auth_credentials import (
    CredentialConflictError,
    DEFAULT_PRINCIPAL_ID,
    commit_totp_disable,
    commit_totp_init,
    commit_totp_rotate,
    inspect_credentials_file,
    resolve_step_up_status,
)
from quickquip.app.web.session_store import WebAdminSessionStore, peek_step_up_state_readonly
from quickquip.app.web.settings import (
    get_web_admin_state_dir,
    is_web_admin_step_up_required,
    load_web_env,
)
from quickquip.app.web.totp import (
    DEFAULT_TOTP_ALGORITHM,
    DEFAULT_TOTP_DIGITS,
    DEFAULT_TOTP_PERIOD,
    DEFAULT_TOTP_WINDOW,
    build_otpauth_uri,
    generate_secret_b32,
    time_step_for_timestamp,
    verify_totp_code,
)

# ---------------------------------------------------------------------------
# Pure-Python minimal QR Code (Versions 1..8, Byte mode, Error Correction L)
# ---------------------------------------------------------------------------

_QR_VERSION_SPECS: dict[int, tuple[int, int, int, tuple[int, ...]]] = {
    # version: (total_codewords, ec_codewords_per_block, num_blocks, alignment_centers)
    # Level L (single block for V1-2, 1-2 blocks for V3-8)
    1: (26, 7, 1, ()),
    2: (44, 10, 1, (6, 18)),
    3: (70, 15, 1, (6, 22)),
    4: (100, 20, 1, (6, 26)),
    5: (134, 26, 1, (6, 30)),
    6: (172, 18, 2, (6, 34)),
    7: (196, 20, 2, (6, 22, 38)),
    8: (242, 24, 2, (6, 24, 42)),
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        next_poly = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            next_poly[j] ^= coef
            next_poly[j + 1] ^= _gf_mul(coef, root)
        poly = next_poly
    return poly


def _rs_remainder(data: Sequence[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data) :]


def _qr_version_info_bits(version: int) -> int:
    data = version << 12
    rem = data
    for bit in range(17, 11, -1):
        if rem & (1 << bit):
            rem ^= 0x1F25 << (bit - 12)
    return data | rem


def _qr_format_bits(ec_bits: int, mask: int) -> int:
    data = ((ec_bits << 3) | mask) << 10
    rem = data
    for bit in range(14, 9, -1):
        if rem & (1 << bit):
            rem ^= 0x537 << (bit - 10)
    return (data | rem) ^ 0x5412


def _encode_qr_matrix(text: str) -> list[list[bool]] | None:
    """Encode UTF-8 text into a standard QR matrix (Versions 1..8, EC Level L)."""
    raw = text.encode("utf-8")
    chosen_version: int | None = None
    for ver, (total_cw, ec_cw, blocks, _) in _QR_VERSION_SPECS.items():
        data_cw = total_cw - ec_cw * blocks
        # Byte mode overhead: 4 bits mode + 8 bits length = 12 bits -> max bytes = data_cw - 2
        if len(raw) <= data_cw - 2:
            chosen_version = ver
            break
    if chosen_version is None:
        return None

    total_cw, ec_cw, num_blocks, align_centers = _QR_VERSION_SPECS[chosen_version]
    data_cw = total_cw - ec_cw * num_blocks

    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(raw), 8)  # Character count indicator (V1..V9 = 8 bits)
    for byte in raw:
        push_bits(byte, 8)
    capacity_bits = data_cw * 8
    terminator = min(4, capacity_bits - len(bits))
    push_bits(0, terminator)
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = [
        sum(bits[i + j] << (7 - j) for j in range(8)) for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < data_cw:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    # Split into RS blocks and interleave
    short_len = data_cw // num_blocks
    long_blocks = data_cw % num_blocks
    short_blocks = num_blocks - long_blocks
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    cursor = 0
    for b in range(num_blocks):
        length = short_len + (1 if b >= short_blocks else 0)
        block = codewords[cursor : cursor + length]
        cursor += length
        data_blocks.append(block)
        ec_blocks.append(_rs_remainder(block, ec_cw))

    stream: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for block in data_blocks:
            if i < len(block):
                stream.append(block[i])
    for i in range(ec_cw):
        for block in ec_blocks:
            stream.append(block[i])

    size = 17 + 4 * chosen_version
    matrix: list[list[bool]] = [[False] * size for _ in range(size)]
    is_func: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool) -> None:
        matrix[r][c] = val
        is_func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_core = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_core))

    # Timing patterns
    for i in range(8, size - 8):
        val = (i % 2) == 0
        set_func(6, i, val)
        set_func(i, 6, val)

    # Alignment patterns (skip only the 3 Finder Pattern corners, NOT the timing line at row/col 6)
    for ar in align_centers:
        for ac in align_centers:
            if (
                (ar < 8 and ac < 8)
                or (ar < 8 and ac > size - 9)
                or (ar > size - 9 and ac < 8)
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = max(abs(dr), abs(dc)) != 1
                    set_func(ar + dr, ac + dc, val)

    # Reserve format info areas + dark module
    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)
    set_func(size - 8, 8, True)

    # Version info (V7+)
    if chosen_version >= 7:
        vbits = _qr_version_info_bits(chosen_version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Place data bits
    bit_stream = [(byte >> shift) & 1 for byte in stream for shift in range(7, -1, -1)]
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[row][c]:
                    val = bool(bit_stream[bit_idx]) if bit_idx < len(bit_stream) else False
                    bit_idx += 1
                    # Mask 0: (row + c) % 2 == 0
                    if (row + c) % 2 == 0:
                        val = not val
                    matrix[row][c] = val
        upward = not upward
        col -= 2

    # Write format bits for EC level L (0b01) and mask 0 (0b000)
    fbits = _qr_format_bits(0b01, 0)
    for i in range(6):
        bit = bool((fbits >> i) & 1)
        matrix[i][8] = bit
    matrix[7][8] = bool((fbits >> 6) & 1)
    matrix[8][8] = bool((fbits >> 7) & 1)
    matrix[8][7] = bool((fbits >> 8) & 1)
    for i in range(9, 15):
        matrix[8][14 - i] = bool((fbits >> i) & 1)
    for i in range(8):
        matrix[8][size - 1 - i] = bool((fbits >> i) & 1)
    for i in range(8, 15):
        matrix[size - 15 + i][8] = bool((fbits >> i) & 1)

    return matrix


def render_ascii_qr(text: str, *, border: int = 4) -> str | None:
    """Render compact UTF-8 half-block QR code for terminal display."""
    matrix = _encode_qr_matrix(text)
    if matrix is None:
        return None
    size = len(matrix)
    padded_width = size + border * 2
    padded: list[list[bool]] = (
        [[False] * padded_width for _ in range(border)]
        + [([False] * border) + row + ([False] * border) for row in matrix]
        + [[False] * padded_width for _ in range(border)]
    )
    lines: list[str] = []
    # Invert visually for dark terminals: white quiet zone = full block, dark module = space
    # Use standard light-on-dark mapping: dark module = " ", light background = "█"
    for r in range(0, len(padded), 2):
        top_row = padded[r]
        bot_row = padded[r + 1] if r + 1 < len(padded) else [False] * padded_width
        chars: list[str] = []
        for top_dark, bot_dark in zip(top_row, bot_row):
            top_light = not top_dark
            bot_light = not bot_dark
            if top_light and bot_light:
                chars.append("█")
            elif top_light and not bot_light:
                chars.append("▀")
            elif not top_light and bot_light:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Implementation
# ---------------------------------------------------------------------------


def _resolve_state_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    load_web_env()
    return get_web_admin_state_dir()


def _emit(output_format: str, payload: dict[str, Any], text_lines: Sequence[str]) -> None:
    if output_format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in text_lines:
            print(line)


def _cmd_status(state_dir: Path, *, output_format: str) -> int:
    db_path = state_dir / "web_admin_sessions.db"
    required_policy = is_web_admin_step_up_required()
    db_error: str | None = None
    try:
        db_state = peek_step_up_state_readonly(db_path, DEFAULT_PRINCIPAL_ID)
    except sqlite3.Error as exc:
        db_state = None
        db_error = f"session_db_unavailable:{exc}"

    if db_error is not None:
        insp = inspect_credentials_file(state_dir)
        creds = insp.credentials
        payload = {
            "state": "unavailable",
            "enabled": False,
            "methods": [],
            "generation": creds.generation if creds else 0,
            "reason": db_error,
            "required_policy": required_policy,
            "credentials_path": str(insp.path.resolve()),
            "file_exists": insp.exists,
            "file_mode": insp.mode_octal,
            "file_uid": insp.uid,
            "file_gid": insp.gid,
            "file_error": insp.error,
            "issuer": creds.totp.issuer if creds else None,
            "account": creds.totp.account if creds else None,
            "updated_at": creds.updated_at if creds else None,
        }
        lines = [
            "State:            unavailable",
            "Enabled:          False",
            "Methods:          none",
            f"Generation:       {payload['generation']}",
            f"Policy required:  {required_policy}",
            f"Credentials path: {payload['credentials_path']}",
            f"File exists:      {insp.exists}",
            f"Reason:           {db_error}",
        ]
        _emit(output_format, payload, lines)
        return 2

    status = resolve_step_up_status(
        state_dir, db_state=db_state, required_policy=required_policy
    )
    insp = status.inspection
    creds = status.credentials
    payload: dict[str, Any] = {
        "state": status.state,
        "enabled": status.enabled,
        "methods": list(status.methods),
        "generation": status.generation,
        "reason": status.reason,
        "required_policy": required_policy,
        "credentials_path": str(insp.path.resolve()),
        "file_exists": insp.exists,
        "file_mode": insp.mode_octal,
        "file_uid": insp.uid,
        "file_gid": insp.gid,
        "file_error": insp.error,
        "issuer": creds.totp.issuer if creds else None,
        "account": creds.totp.account if creds else None,
        "updated_at": creds.updated_at if creds else None,
    }
    lines = [
        f"State:            {status.state}",
        f"Enabled:          {status.enabled}",
        f"Methods:          {', '.join(status.methods) if status.methods else 'none'}",
        f"Generation:       {status.generation}",
        f"Policy required:  {required_policy}",
        f"Credentials path: {payload['credentials_path']}",
        f"File exists:      {insp.exists}",
    ]
    if insp.mode_octal is not None:
        lines.append(f"File mode/owner:  {insp.mode_octal} (uid={insp.uid}, gid={insp.gid})")
    if creds is not None:
        lines.append(f"Issuer/Account:   {creds.totp.issuer} / {creds.totp.account}")
        lines.append(f"Updated at:       {creds.updated_at}")
    if status.reason:
        lines.append(f"Reason:           {status.reason}")
    _emit(output_format, payload, lines)
    return 0 if status.state != "unavailable" else 2


def _prompt_verify_code(
    secret_b32: str,
    *,
    prompt_fn: Callable[[str], str],
    is_tty: bool,
    skip_verify: bool,
) -> tuple[bool, str | None]:
    if skip_verify:
        return True, None
    if not is_tty:
        return False, "Non-interactive terminal detected; pass --no-verify to skip confirmation"
    for attempt in range(1, 4):
        entered = prompt_fn(f"Enter 6-digit TOTP code to confirm ({attempt}/3): ").strip()
        matched = verify_totp_code(
            secret_b32,
            entered,
            period=DEFAULT_TOTP_PERIOD,
            digits=DEFAULT_TOTP_DIGITS,
            algorithm=DEFAULT_TOTP_ALGORITHM,
            window=DEFAULT_TOTP_WINDOW,
        )
        if matched is not None:
            return True, None
        print("Invalid TOTP code. Please try again.", file=sys.stderr)
    return False, "Failed to verify TOTP code after 3 attempts; credentials were not written"


def _cmd_init_or_rotate(
    state_dir: Path,
    *,
    mode: str,
    issuer: str | None,
    account: str | None,
    force: bool,
    no_qr: bool,
    skip_verify: bool,
    output_format: str,
    prompt_fn: Callable[[str], str],
    is_tty: bool,
) -> int:
    if not skip_verify and not is_tty:
        print(
            "Non-interactive terminal detected; pass --no-verify to skip confirmation.",
            file=sys.stderr,
        )
        return 1
    if output_format == "json" and not skip_verify:
        print(
            "Interactive confirmation cannot be combined with -o json; "
            "use -o text for interactive setup or pass --no-verify for automation.",
            file=sys.stderr,
        )
        return 1

    insp = inspect_credentials_file(state_dir)
    if mode == "init":
        if insp.error is not None and not force:
            print(
                f"Existing credentials file is unreadable ({insp.error}); "
                "pass --force to reinitialize.",
                file=sys.stderr,
            )
            return 1
        if insp.credentials is not None and insp.credentials.totp.enabled and not force:
            print(
                "TOTP is already enabled. Use 'qqtotp rotate' to replace the seed "
                "or pass --force.",
                file=sys.stderr,
            )
            return 1
        expected_gen = insp.credentials.generation if insp.credentials is not None else 0
        effective_issuer = issuer or (
            insp.credentials.totp.issuer if insp.credentials else "QuickQuip"
        )
        effective_account = account or (
            insp.credentials.totp.account if insp.credentials else DEFAULT_PRINCIPAL_ID
        )
    else:
        if insp.error is not None or insp.credentials is None or not insp.credentials.totp.enabled:
            print(
                "TOTP is not currently enabled. Use 'qqtotp init' first.",
                file=sys.stderr,
            )
            return 1
        expected_gen = insp.credentials.generation
        effective_issuer = issuer or insp.credentials.totp.issuer
        effective_account = account or insp.credentials.totp.account

    secret_b32 = generate_secret_b32()
    uri = build_otpauth_uri(secret_b32, issuer=effective_issuer, account=effective_account)

    if output_format == "text":
        if not no_qr:
            qr = render_ascii_qr(uri)
            if qr:
                print(qr)
        print(f"otpauth URI: {uri}")
        print(f"Base32 key:  {secret_b32}")

    ok, err_msg = _prompt_verify_code(
        secret_b32, prompt_fn=prompt_fn, is_tty=is_tty, skip_verify=skip_verify
    )
    if not ok:
        print(err_msg, file=sys.stderr)
        return 1

    store = WebAdminSessionStore(state_dir / "web_admin_sessions.db")
    try:
        if mode == "init":
            creds = commit_totp_init(
                state_dir,
                session_store=store,
                expected_generation=expected_gen,
                secret_b32=secret_b32,
                issuer=effective_issuer,
                account=effective_account,
                force=force,
            )
        else:
            creds = commit_totp_rotate(
                state_dir,
                session_store=store,
                expected_generation=expected_gen,
                secret_b32=secret_b32,
                issuer=effective_issuer,
                account=effective_account,
            )
    except (CredentialConflictError, RuntimeError) as exc:
        print(f"Failed to commit TOTP credentials: {exc}", file=sys.stderr)
        return 1

    payload = {
        "ok": True,
        "action": mode,
        "state": "enabled",
        "generation": creds.generation,
        "issuer": creds.totp.issuer,
        "account": creds.totp.account,
        "secret_b32": secret_b32,
        "otpauth_uri": uri,
        "credentials_path": str((state_dir / "auth_credentials.json").resolve()),
        "verified": not skip_verify,
    }
    lines = [
        f"TOTP {mode} succeeded (generation={creds.generation}).",
        f"Credentials saved to: {payload['credentials_path']}",
        "All existing Web Admin Sudo grants have been revoked.",
    ]
    _emit(output_format, payload, lines)
    return 0


def _cmd_disable(
    state_dir: Path,
    *,
    yes: bool,
    output_format: str,
    input_fn: Callable[[str], str],
    is_tty: bool,
) -> int:
    insp = inspect_credentials_file(state_dir)
    if insp.error is not None:
        print(
            f"Credentials file is unreadable ({insp.error}); "
            "cannot disable safely. Inspect file or run 'qqtotp init --force'.",
            file=sys.stderr,
        )
        return 1

    db_path = state_dir / "web_admin_sessions.db"
    db_state: dict[str, Any] | None = None
    try:
        db_state = peek_step_up_state_readonly(db_path, DEFAULT_PRINCIPAL_ID)
    except sqlite3.Error as exc:
        print(f"Cannot inspect session DB safely before disabling: {exc}", file=sys.stderr)
        return 1

    db_known_enabled = bool((db_state or {}).get("last_known_enabled"))
    db_known_gen = int((db_state or {}).get("known_generation") or 0)
    if insp.credentials is None and not db_known_enabled and db_known_gen == 0:
        payload = {"ok": True, "state": "uninitialized", "generation": 0}
        _emit(output_format, payload, ["TOTP is not initialized; nothing to disable."])
        return 0

    if not yes:
        if not is_tty:
            print("Non-interactive terminal detected; pass --yes to disable TOTP.", file=sys.stderr)
            return 1
        confirm = input_fn("Disable Web Admin TOTP and revoke all Sudo grants? [y/N]: ").strip()
        if confirm.lower() not in {"y", "yes"}:
            print("Aborted.", file=sys.stderr)
            return 1

    store = WebAdminSessionStore(db_path)
    try:
        creds = commit_totp_disable(
            state_dir,
            session_store=store,
            expected_generation=insp.credentials.generation if insp.credentials else 0,
            issuer=insp.credentials.totp.issuer if insp.credentials else "QuickQuip",
            account=insp.credentials.totp.account if insp.credentials else DEFAULT_PRINCIPAL_ID,
        )
    except (CredentialConflictError, RuntimeError) as exc:
        print(f"Failed to disable TOTP: {exc}", file=sys.stderr)
        return 1

    payload = {
        "ok": True,
        "action": "disable",
        "state": "disabled",
        "generation": creds.generation,
        "credentials_path": str((state_dir / "auth_credentials.json").resolve()),
    }
    _emit(
        output_format,
        payload,
        [
            f"TOTP disabled (generation={creds.generation}).",
            "All existing Web Admin Sudo grants have been cleared.",
        ],
    )
    return 0


def _cmd_verify(
    state_dir: Path,
    *,
    code: str | None,
    output_format: str,
    prompt_fn: Callable[[str], str],
    is_tty: bool,
) -> int:
    insp = inspect_credentials_file(state_dir)
    if insp.error is not None or insp.credentials is None or not insp.credentials.totp.enabled:
        reason = insp.error or "totp_not_enabled"
        payload = {"valid": False, "reason": reason}
        _emit(output_format, payload, [f"TOTP verification unavailable: {reason}"])
        return 1

    candidate = code
    if candidate is None:
        if not is_tty:
            print(
                "No code provided in non-interactive terminal; pass --code or run interactively.",
                file=sys.stderr,
            )
            return 1
        candidate = prompt_fn("Enter 6-digit TOTP code to verify (read-only): ")

    now = time.time()
    totp = insp.credentials.totp
    current_step = time_step_for_timestamp(now, period=totp.period)
    matched_step = verify_totp_code(
        totp.secret_b32,
        candidate,
        timestamp=now,
        period=totp.period,
        digits=totp.digits,
        algorithm=totp.algorithm,
        window=DEFAULT_TOTP_WINDOW,
    )
    valid = matched_step is not None
    step_offset = (matched_step - current_step) if matched_step is not None else None
    payload = {
        "valid": valid,
        "generation": insp.credentials.generation,
        "step_offset": step_offset,
        "read_only": True,
    }
    lines = [
        f"Valid:       {valid}",
        f"Generation:  {insp.credentials.generation}",
        f"Step offset: {step_offset if step_offset is not None else 'n/a'}",
    ]
    _emit(output_format, payload, lines)
    return 0 if valid else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qqtotp",
        description="Host-side management CLI for QuickQuip Web Admin TOTP credentials.",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override QUICKQUIP_WEB_ADMIN_STATE_DIR.",
    )
    parser.add_argument(
        "-o",
        "--output",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("status", help="Inspect TOTP credential status (read-only, zero side effects).")

    init_p = sub.add_parser("init", help="Initialize a new TOTP seed and enable step-up Sudo.")
    init_p.add_argument("--issuer", default="QuickQuip", help="TOTP issuer label.")
    init_p.add_argument("--account", default=DEFAULT_PRINCIPAL_ID, help="TOTP account label.")
    init_p.add_argument("--force", action="store_true", help="Overwrite existing/corrupt record.")
    init_p.add_argument("--no-qr", action="store_true", help="Suppress terminal QR rendering.")
    init_v = init_p.add_mutually_exclusive_group()
    init_v.add_argument(
        "--verify",
        action="store_true",
        default=True,
        help="Require confirmation code (default).",
    )
    init_v.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip confirmation prompt (non-interactive).",
    )

    rot_p = sub.add_parser(
        "rotate", help="Rotate TOTP seed, increment generation, and revoke Sudo."
    )
    rot_p.add_argument(
        "--issuer", default=None, help="Override TOTP issuer label (default: keep current)."
    )
    rot_p.add_argument(
        "--account", default=None, help="Override TOTP account label (default: keep current)."
    )
    rot_p.add_argument("--no-qr", action="store_true", help="Suppress terminal QR rendering.")
    rot_v = rot_p.add_mutually_exclusive_group()
    rot_v.add_argument(
        "--verify",
        action="store_true",
        default=True,
        help="Require confirmation code (default).",
    )
    rot_v.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip confirmation prompt (non-interactive).",
    )

    dis_p = sub.add_parser("disable", help="Disable TOTP and clear all existing Sudo grants.")
    dis_p.add_argument("--yes", action="store_true", help="Skip interactive confirmation.")

    ver_p = sub.add_parser(
        "verify", help="Verify a TOTP code read-only without advancing replay state."
    )
    ver_p.add_argument(
        "--code",
        default=None,
        help="Optional 6-digit code (prefer interactive hidden prompt to avoid shell history).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    prompt_fn: Callable[[str], str] | None = None,
    input_fn: Callable[[str], str] | None = None,
    is_tty: bool | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    state_dir = _resolve_state_dir(args.state_dir)
    effective_tty = sys.stdin.isatty() if is_tty is None else is_tty
    effective_prompt = prompt_fn or getpass.getpass
    effective_input = input_fn or input

    if args.command == "status":
        return _cmd_status(state_dir, output_format=args.output)
    if args.command in {"init", "rotate"}:
        return _cmd_init_or_rotate(
            state_dir,
            mode=args.command,
            issuer=args.issuer,
            account=args.account,
            force=bool(getattr(args, "force", False)),
            no_qr=bool(args.no_qr),
            skip_verify=bool(args.no_verify),
            output_format=args.output,
            prompt_fn=effective_prompt,
            is_tty=effective_tty,
        )
    if args.command == "disable":
        return _cmd_disable(
            state_dir,
            yes=bool(args.yes),
            output_format=args.output,
            input_fn=effective_input,
            is_tty=effective_tty,
        )
    if args.command == "verify":
        return _cmd_verify(
            state_dir,
            code=args.code,
            output_format=args.output,
            prompt_fn=effective_prompt,
            is_tty=effective_tty,
        )
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
