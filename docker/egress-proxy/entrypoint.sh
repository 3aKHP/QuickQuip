#!/bin/sh
set -eu

TEMPLATE="${EGRESS_TEMPLATE_PATH:-/etc/squid/squid.conf.template}"
OUTPUT="${EGRESS_CONFIG_PATH:-/tmp/squid.conf}"
RAW_TARGETS="${EGRESS_ALLOW_INTERNAL_TARGETS:-}"
RULES_FILE="$(mktemp "${TMPDIR:-/tmp}/egress-rules.XXXXXX")"
trap 'rm -f "$RULES_FILE"' EXIT

fail() {
    printf 'egress-proxy: %s\n' "$1" >&2
    exit 1
}

is_valid_ipv4() {
    ip="$1"
    old_ifs="$IFS"
    IFS='.'
    set -f
    # shellcheck disable=SC2086
    set -- $ip
    set +f
    IFS="$old_ifs"
    [ "$#" -eq 4 ] || return 1
    for octet in "$@"; do
        case "$octet" in
            ''|*[!0-9]*) return 1 ;;
            0[0-9]*) return 1 ;;
        esac
        if [ "$octet" -lt 0 ] || [ "$octet" -gt 255 ]; then
            return 1
        fi
    done
    # Reject cloud metadata addresses even if explicitly configured.
    case "$ip" in
        169.254.*|100.100.100.200) return 1 ;;
    esac
    return 0
}

is_valid_hostname() {
    h="$1"
    case "$h" in
        ''|'_'|.*|*.|-*|*-|*..*|*-.*|*.-*) return 1 ;;
    esac
    # Only ASCII DNS / container hostname characters allowed (no wildcards, brackets, whitespace).
    printf '%s' "$h" | grep -Eq '^[A-Za-z0-9._-]+$' || return 1
    # Reject all-numeric / non-canonical IPv4 literals disguised as hostnames.
    if printf '%s' "$h" | grep -Eq '^[0-9.]+$'; then
        return 1
    fi
    # Reject cloud metadata hostnames (case-insensitive) even if explicitly configured.
    lower="$(printf '%s' "$h" | LC_ALL=C tr 'A-Z' 'a-z')"
    case "$lower" in
        metadata.google.internal|metadata.goog|instance-data|instance-data.ec2.internal)
            return 1
            ;;
    esac
    return 0
}

if [ -n "$RAW_TARGETS" ]; then
    # Reject control characters (newlines, CR, tabs, etc.) anywhere in the raw value.
    if printf '%s' "$RAW_TARGETS" | LC_ALL=C grep -q '[[:cntrl:]]'; then
        fail "EGRESS_ALLOW_INTERNAL_TARGETS contains control characters"
    fi

    idx=0
    remaining="$RAW_TARGETS"
    while :; do
        case "$remaining" in
            *,*)
                entry="${remaining%%,*}"
                remaining="${remaining#*,}"
                has_more=1
                ;;
            *)
                entry="$remaining"
                remaining=""
                has_more=0
                ;;
        esac

        # Trim ASCII spaces around comma separators; reject any internal whitespace.
        entry="${entry#"${entry%%[![:space:]]*}"}"
        entry="${entry%"${entry##*[![:space:]]}"}"

        if [ -z "$entry" ]; then
            fail "EGRESS_ALLOW_INTERNAL_TARGETS contains an empty entry"
        fi

        if ! printf '%s' "$entry" | LC_ALL=C grep -Eq '^[A-Za-z0-9._-]+:[0-9]{1,5}$'; then
            fail "invalid EGRESS_ALLOW_INTERNAL_TARGETS entry: $entry"
        fi

        host="${entry%%:*}"
        port="${entry#*:}"

        case "$port" in
            0*|*[!0-9]*) fail "invalid port in EGRESS_ALLOW_INTERNAL_TARGETS entry: $entry" ;;
        esac
        if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
            fail "port out of range in EGRESS_ALLOW_INTERNAL_TARGETS entry: $entry"
        fi

        if printf '%s' "$host" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
            is_valid_ipv4 "$host" || fail "invalid or blocked IPv4 target: $entry"
            {
                # Bind both literal Host/CONNECT target and resolved destination IP so an
                # attacker domain cannot DNS-rebind onto an allowlisted internal IPv4.
                printf 'acl allow_internal_dom_%s dstdomain -n %s\n' "$idx" "$host"
                printf 'acl allow_internal_host_%s dst %s/32\n' "$idx" "$host"
                printf 'acl allow_internal_port_%s port %s\n' "$idx" "$port"
                printf 'http_access allow localnet allow_internal_dom_%s allow_internal_host_%s allow_internal_port_%s\n' "$idx" "$idx" "$idx"
            } >> "$RULES_FILE"
        else
            is_valid_hostname "$host" || fail "invalid hostname target: $entry"
            {
                printf 'acl allow_internal_host_%s dstdomain %s\n' "$idx" "$host"
                printf 'acl allow_internal_port_%s port %s\n' "$idx" "$port"
                printf 'http_access allow localnet allow_internal_host_%s allow_internal_port_%s\n' "$idx" "$idx"
            } >> "$RULES_FILE"
        fi

        idx=$((idx + 1))
        [ "$has_more" -eq 1 ] || break
    done
fi

[ -f "$TEMPLATE" ] || fail "template not found: $TEMPLATE"

awk -v rules_file="$RULES_FILE" '
    /^# __INTERNAL_ALLOW_RULES__$/ {
        while ((getline line < rules_file) > 0) {
            print line
        }
        close(rules_file)
        next
    }
    { print }
' "$TEMPLATE" > "$OUTPUT"

rm -f "$RULES_FILE" /tmp/squid.pid
trap - EXIT

exec squid -N -f "$OUTPUT"
