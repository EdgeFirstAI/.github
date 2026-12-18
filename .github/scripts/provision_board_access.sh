#!/usr/bin/env bash
# Give a board's runner user access to the device nodes its board family's
# tests open that its own groups do not already reach. The user's group
# memberships and every other node are left as the board's image sets them. A
# runner that runs as root is left unchanged.
#
# For each board the script finds the user of the actions.runner.* service and,
# when that user is not root:
#   - picks the allowlist of the runner's board family, a list of udev match
#     keys. The family is the one family label among the runner's GitHub
#     labels, else the family the runner name equals or starts with followed
#     by a hyphen. It stops with FAMILY_CONFLICT when the labels name more
#     than one family or a different one from the name, and with NO_ALLOWLIST
#     when the family has no list;
#   - creates the edgefirst-ci group and adds the user to it;
#   - writes /etc/udev/rules.d/99-edgefirst-runner.rules from the allowlist,
#     replacing the file, so that each matching node carries an ACL entry giving
#     edgefirst-ci read and write access and the udev property EDGEFIRST_CI=1,
#     which the rules clear on every other node. The entry is added by
#     /etc/udev/edgefirst-ci-grant, which first sets every other ACL entry to
#     its effective permissions, so the recalculated mask widens no one else's
#     access. A node's owner, group and mode are not changed;
#   - when the replaced rules set a group, owner or mode, reports REBOOT_NEEDED
#     until the board reboots, since those stay on their nodes until then;
#   - re-triggers the subsystems the allowlist names and every node that
#     carries an edgefirst-ci ACL entry, then removes the entry, without
#     recalculating the mask, from every node the rules no longer match. A
#     failed trigger or settle reports INCOMPLETE and revokes nothing;
#   - restarts the runner service when its main process or listener holds a
#     different set of groups from the user's. Before the restart the runner is
#     drained: its custom labels are removed so no new job is assigned, the
#     script waits until GitHub reports it idle on two checks in a row, and the
#     labels are restored afterwards, also when the script fails. A runner still
#     busy after the drain timeout is left running and reported as
#     RESTART_PENDING;
#   - checks, as the runner user, that every node the rules match is readable
#     and writable, and reports INCOMPLETE when the rules match none;
#   - prints the user's groups, so memberships an earlier provisioner added can
#     be compared with the image's defaults.
#
# Usage:
#   provision_board_access.sh [--dry-run] [--org ORG] [--drain-timeout SECONDS]
#                             SSH_ALIAS[=RUNNER_NAME] [...]
#
# SSH_ALIAS is how the board is reached (an alias in ~/.ssh/config); its login
# user is root or has passwordless sudo. RUNNER_NAME is the runner's registered
# name and defaults to SSH_ALIAS. Draining uses the runner's labels and busy
# state, which needs gh with admin:org scope. --drain-timeout defaults to 1800
# seconds. The script exits non-zero when any board does not report OK,
# RUNS_AS_ROOT or DRY_RUN.

set -euo pipefail

ORG="EdgeFirstAI"
DRY_RUN=0
DRAIN_TIMEOUT=1800
TARGETS=()

usage() {
  echo "Usage: provision_board_access.sh [--dry-run] [--org ORG] [--drain-timeout SECONDS] SSH_ALIAS[=RUNNER_NAME] [...]" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --org) ORG="${2:?}"; shift 2 ;;
    --drain-timeout) DRAIN_TIMEOUT="${2:?}"; shift 2 ;;
    -*) usage ;;
    *) TARGETS+=("$1"); shift ;;
  esac
done
[[ ${#TARGETS[@]} -gt 0 ]] || usage

# Runs on the board with three arguments: dry-run, apply or restart, the
# runner name, and its GitHub labels, comma-separated. Prints "KEY value" lines that the controller reads, and the rules
# it writes or would write. It restarts the runner service only in restart mode.
read -r -d '' REMOTE_SCRIPT <<'REMOTE' || true
set -euo pipefail
MODE="$1"
RUNNER_NAME="$2"
RUNNER_LABELS=",${3:-},"
RULES_FILE=/etc/udev/rules.d/99-edgefirst-runner.rules
GROUP=edgefirst-ci
SETFACL=/usr/bin/setfacl
GRANT=/etc/udev/edgefirst-ci-grant
REBOOT_MARKER=/run/edgefirst-ci-reboot-needed

# Prints the udev match keys of the nodes a board family's tests open, one
# node class per line.
allowlist() {
  case "$1" in
    imx8mp) cat <<'LIST'
SUBSYSTEM=="dma_heap", KERNEL=="linux,cma|linux,cma-uncached"
SUBSYSTEM=="gpu_class", KERNEL=="galcore"
SUBSYSTEM=="drm", DRIVERS=="galcore"
SUBSYSTEM=="video4linux", DRIVERS=="vsiv4l2"
LIST
      ;;
    imx95) cat <<'LIST'
SUBSYSTEM=="dma_heap", KERNEL=="linux,cma|linux,cma-uncached"
SUBSYSTEM=="misc", KERNEL=="mali0"
SUBSYSTEM=="drm", KERNEL=="renderD*"
SUBSYSTEM=="video4linux", DRIVERS=="mxc-jpeg|wave6-vpu"
LIST
      ;;
    iq9075) cat <<'LIST'
SUBSYSTEM=="dma_heap", KERNEL=="system"
SUBSYSTEM=="drm", KERNEL=="renderD*"
SUBSYSTEM=="kgsl", KERNEL=="kgsl-3d0"
SUBSYSTEM=="video4linux", DRIVERS=="msm_vidc_v4l2"
SUBSYSTEM=="video4linux|media", DRIVERS=="uvcvideo"
LIST
      ;;
    orin) cat <<'LIST'
SUBSYSTEM=="drm", KERNEL=="renderD*"
SUBSYSTEM=="misc", KERNEL=="nvmap"
SUBSYSTEM=="nvidia-gpu-v2", KERNEL=="ctrl|prof"
SUBSYSTEM=="nvidia-gpu-v2-power", KERNEL=="power"
LIST
      ;;
    rpi5) cat <<'LIST'
SUBSYSTEM=="dma_heap", KERNEL=="linux,cma|system"
SUBSYSTEM=="drm", KERNEL=="renderD*"
SUBSYSTEM=="video4linux|media", DRIVERS=="rpi-hevc-dec"
SUBSYSTEM=="video4linux|media", DRIVERS=="rp1-cfe|pispbe|imx708"
LIST
      ;;
    rk3588) cat <<'LIST'
SUBSYSTEM=="dma_heap", KERNEL=="cma|cma-uncached|system"
SUBSYSTEM=="drm", KERNEL=="renderD*"
LIST
      ;;
    sl1680) cat <<'LIST'
SUBSYSTEM=="dma_heap", KERNEL=="reserved|system|CMA-CUST-reserved|system_cust"
SUBSYSTEM=="misc", KERNEL=="berlin-bm|synap"
SUBSYSTEM=="video4linux", DRIVERS=="synaptics,berlin-vpu"
LIST
      ;;
  esac
}
FAMILIES=(imx8mp imx95 iq9075 orin rk3588 rpi5 sl1680)

if [[ "$(id -u)" -eq 0 ]]; then SUDO=(); else SUDO=(sudo -n); fi

as_user() {
  if [[ ${#SUDO[@]} -gt 0 ]]; then
    sudo -n -u "$user" "$@"
  elif command -v runuser >/dev/null 2>&1; then
    runuser -u "$user" -- "$@"
  else
    su -s /bin/sh "$user" -c "$(printf '%q ' "$@")"
  fi
}

unit="$(systemctl list-units --type=service --all --no-legend --plain 'actions.runner.*' 2>/dev/null | awk '{print $1}' | head -1)"
if [[ -z "$unit" ]]; then
  echo "STATUS NO_RUNNER"
  exit 0
fi
user="$(systemctl show -p User --value "$unit")"
user="${user:-root}"
echo "UNIT $unit"
echo "USER $user"
if [[ "$user" == "root" ]]; then
  echo "STATUS RUNS_AS_ROOT"
  exit 0
fi
if [[ ${#SUDO[@]} -gt 0 ]] && ! sudo -n true 2>/dev/null; then
  echo "STATUS NO_PASSWORDLESS_SUDO"
  exit 0
fi

family=""
name_family=""
label_families=()
for f in "${FAMILIES[@]}"; do
  [[ "$RUNNER_LABELS" == *",$f,"* ]] && label_families+=("$f")
  if [[ -z "$name_family" && ( "$RUNNER_NAME" == "$f" || "$RUNNER_NAME" == "$f"-* ) ]]; then
    name_family="$f"
  fi
done
if [[ ${#label_families[@]} -gt 1 ]] \
  || [[ ${#label_families[@]} -eq 1 && -n "$name_family" && "${label_families[0]}" != "$name_family" ]]; then
  echo "FAMILY_LABELS ${label_families[*]}"
  echo "FAMILY_FROM_NAME ${name_family:-none}"
  echo "STATUS FAMILY_CONFLICT"
  exit 0
fi
family="${label_families[0]:-$name_family}"
echo "FAMILY ${family:-none}"
if [[ -z "$family" ]]; then
  echo "STATUS NO_ALLOWLIST"
  exit 0
fi
if [[ ! -x "$SETFACL" ]]; then
  echo "STATUS NO_SETFACL"
  exit 0
fi

mapfile -t allowed_keys < <(allowlist "$family")
rules="# Written by provision_board_access.sh for the $family board family."$'\n'
rules+='ENV{EDGEFIRST_CI}=""'$'\n'
for k in "${allowed_keys[@]}"; do
  rules+="$k, ENV{EDGEFIRST_CI}=\"1\", RUN+=\"$GRANT \$devnode\""$'\n'
done

# Adds the group's read-write ACL entry to the node given as its argument,
# after setting every other entry to its effective permissions.
grant="#!/bin/sh
# Written by provision_board_access.sh.
set -eu
keep=\$(getfacl -p --omit-header -e \"\$1\" | awk '
  /#effective:/ && \$1 !~ /^group:$GROUP:/ {
    split(\$1, e, \":\"); n = split(\$NF, f, \":\"); print e[1] \":\" e[2] \":\" f[n]
  }' | paste -sd, -)
exec $SETFACL -m \"\${keep:+\$keep,}g:$GROUP:rw\" \"\$1\"
"
mapfile -t subsystems < <(printf '%s\n' "${allowed_keys[@]}" \
  | sed -n 's/.*SUBSYSTEM=="\([^"]*\)".*/\1/p' | tr '|' '\n' | sort -u)

# Prints the character devices under /dev.
device_nodes() {
  find /dev -xdev -type c 2>/dev/null | sort
}

# Prints the nodes that carry an ACL entry for the group.
acl_nodes() {
  local n
  while read -r n; do
    getfacl -p --omit-header "$n" 2>/dev/null | grep -q "^group:$GROUP:" && echo "$n"
  done < <(device_nodes)
}

# Prints the user's group IDs that the service's main process or its listener
# does not hold, and the ones they hold that the user no longer has.
stale_gids() {
  local pids=() pid have want gid
  pid="$(systemctl show -p MainPID --value "$unit")"
  [[ -n "$pid" && "$pid" != "0" ]] && pids+=("$pid")
  pid="$(pgrep -u "$user" -f '[R]unner.Listener' | head -1 || true)"
  [[ -n "$pid" ]] && pids+=("$pid")
  want=" $(id -G "$user") "
  for pid in "${pids[@]}"; do
    [[ -r "/proc/$pid/status" ]] || continue
    have=" $(awk '/^Groups:/{$1=""; print}' "/proc/$pid/status") "
    for gid in $want; do
      [[ "$have" == *" $gid "* ]] || echo "$gid"
    done
    for gid in $have; do
      [[ "$want" == *" $gid "* ]] || echo "$gid"
    done
  done | sort -u | tr '\n' ' '
}

# Prints the nodes udev marks with EDGEFIRST_CI=1.
allowed_nodes() {
  udevadm info --export-db 2>/dev/null | awk '
    /^$/ { node = "" }
    /^N: / { node = "/dev/" substr($0, 4) }
    /^E: EDGEFIRST_CI=1$/ && node != "" { print node }' | sort -u
}

# Checks, as the user, that every node the rules match is readable and
# writable. Prints a NO_ACCESS line for each one that is not and returns 1 if
# any, if the check cannot run as the user, or, with "require", if the rules
# match no node.
access_check() {
  local fail=0 line n out rc=0
  mapfile -t allowed < <(allowed_nodes)
  echo "ALLOWED ${#allowed[@]}"
  for n in "${allowed[@]}"; do
    echo "ALLOWED_NODE $n $(stat -c '%U:%G %a' "$n")"
  done
  if [[ ${#allowed[@]} -eq 0 ]]; then
    if [[ "${1:-}" == "require" ]]; then
      echo "NO_ALLOWED_NODES"
      return 1
    fi
    return 0
  fi
  out="$(as_user bash -c '
    for n in "$@"; do
      [[ -r "$n" && -w "$n" ]] || echo "NO_ACCESS $n $(stat -c "%U:%G %a" "$n")"
    done' _ "${allowed[@]}")" || rc=$?
  if (( rc != 0 )); then
    echo "AS_USER_FAILED $rc"
    return 1
  fi
  while read -r line; do
    [[ -n "$line" ]] || continue
    echo "$line"
    fail=1
  done <<<"$out"
  return "$fail"
}

echo "SUBSYSTEMS ${subsystems[*]}"
echo "GROUPS $(id -nG "$user")"
in_group=0
id -nG "$user" | tr ' ' '\n' | grep -qx "$GROUP" && in_group=1

if [[ "$MODE" == "restart" ]]; then
  "${SUDO[@]}" systemctl restart "$unit"
  echo "RESTARTED $unit"
  for _ in $(seq 60); do
    pgrep -u "$user" -f '[R]unner.Listener' >/dev/null && break
    sleep 1
  done
  stale="$(stale_gids)"
  [[ -n "${stale// /}" ]] && echo "STALE_GIDS $stale"
  if ! access_check require || [[ -n "${stale// /}" ]]; then
    echo "STATUS INCOMPLETE"
  elif [[ -e "$REBOOT_MARKER" ]]; then
    echo "STATUS REBOOT_NEEDED"
  else
    echo "STATUS OK"
  fi
  exit 0
fi

if [[ "$MODE" == "dry-run" ]]; then
  echo "would write $RULES_FILE:"
  printf '%s' "$rules"
  echo "would write $GRANT:"
  printf '%s' "$grant"
  (( in_group )) || echo "would add $user to $GROUP"
  stale="$(stale_gids)"
  [[ -n "${stale// /}" ]] && echo "STALE_GIDS $stale"
  access_check || true
  echo "STATUS DRY_RUN"
  exit 0
fi

if ! cut -d: -f1 /etc/group | grep -qx -- "$GROUP"; then
  "${SUDO[@]}" groupadd --system "$GROUP"
  echo "CREATED_GROUP $GROUP"
fi
current_grant=""
[[ -f "$GRANT" ]] && current_grant="$(cat "$GRANT")"$'\n'
if [[ "$current_grant" != "$grant" ]]; then
  printf '%s' "$grant" | "${SUDO[@]}" tee "$GRANT" >/dev/null
  "${SUDO[@]}" chmod 0755 "$GRANT"
  echo "WROTE_GRANT $GRANT"
fi
current=""
[[ -f "$RULES_FILE" ]] && current="$(cat "$RULES_FILE")"$'\n'
if [[ "$current" != "$rules" ]]; then
  printf '%s' "$rules" | "${SUDO[@]}" tee "$RULES_FILE" >/dev/null
  echo "WROTE_RULES $RULES_FILE"
  if grep -qE '(GROUP|MODE|OWNER):?=' <<<"$current"; then
    "${SUDO[@]}" touch "$REBOOT_MARKER"
    echo "NOTE nodes the replaced rules gave a group, owner or mode keep it until the board reboots"
  fi
fi
mapfile -t granted < <(acl_nodes)
"${SUDO[@]}" udevadm control --reload
trigger_failed=0
for s in "${subsystems[@]}"; do
  if ! "${SUDO[@]}" udevadm trigger --action=change --subsystem-match="$s"; then
    echo "TRIGGER_FAILED subsystem $s"
    trigger_failed=1
  fi
done
for n in "${granted[@]}"; do
  [[ -e "$n" ]] || continue
  if ! "${SUDO[@]}" udevadm trigger --action=change "$n"; then
    echo "TRIGGER_FAILED node $n"
    trigger_failed=1
  fi
done
if ! "${SUDO[@]}" udevadm settle; then
  echo "SETTLE_FAILED"
  trigger_failed=1
fi
if (( trigger_failed )); then
  echo "STATUS INCOMPLETE"
  exit 0
fi
while read -r n; do
  udevadm info -q property -n "$n" 2>/dev/null | grep -qx 'EDGEFIRST_CI=1' && continue
  "${SUDO[@]}" "$SETFACL" -n -x "g:$GROUP" "$n" && echo "REVOKED_ACL $n"
done < <(acl_nodes)

if (( ! in_group )); then
  "${SUDO[@]}" usermod -aG "$GROUP" "$user"
  echo "ADDED_GROUP $GROUP"
fi

stale="$(stale_gids)"
[[ -n "${stale// /}" ]] && echo "STALE_GIDS $stale"
if ! access_check require; then
  echo "STATUS INCOMPLETE"
elif [[ -n "${stale// /}" ]]; then
  echo "STATUS RESTART_NEEDED"
elif [[ -e "$REBOOT_MARKER" ]]; then
  echo "STATUS REBOOT_NEEDED"
else
  echo "STATUS OK"
fi
REMOTE

# Runs the remote script on host $1 with the rest as its arguments. ssh hands
# the board's shell one command string, so each argument must match
# SAFE_ARG and is quoted as well.
SAFE_ARG='^[A-Za-z0-9._,+=-]*$'
remote() {
  local host="$1" arg
  shift
  for arg in "$@"; do
    if [[ ! "$arg" =~ $SAFE_ARG ]]; then
      echo "STATUS UNSAFE_ARGUMENT"
      return 0
    fi
  done
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$host" "bash -s -- $(printf '%q ' "$@")" <<<"$REMOTE_SCRIPT" 2>&1 || true
}

# Prints the runner's labels, comma-separated, or nothing when GitHub does not
# list it.
runner_labels() {
  gh api "orgs/${ORG}/actions/runners" --paginate \
    --jq ".runners[] | select(.name==\"$1\") | [.labels[].name] | join(\",\")" 2>/dev/null | head -1
}

status_of() {
  awk '/^STATUS /{s=$2} END{print s ? s : "FAILED"}' <<<"$1"
}

DRAIN_ID=""
DRAIN_LABELS=()

restore_labels() {
  [[ -z "$DRAIN_ID" ]] && return 0
  local args=()
  for label in "${DRAIN_LABELS[@]}"; do
    args+=(-f "labels[]=$label")
  done
  if [[ ${#args[@]} -gt 0 ]]; then
    if gh api --method PUT "orgs/${ORG}/actions/runners/${DRAIN_ID}/labels" "${args[@]}" >/dev/null; then
      echo "    restored labels: ${DRAIN_LABELS[*]}"
    else
      echo "    ERROR: could not restore labels on runner ${DRAIN_ID}: ${DRAIN_LABELS[*]}" >&2
    fi
  fi
  DRAIN_ID=""
  DRAIN_LABELS=()
}
trap restore_labels EXIT

# Removes the runner's custom labels and waits until it is idle on two checks
# in a row. Returns 1 when the runner cannot be found or stays busy.
drain_runner() {
  local name="$1" id busy idle=0 deadline
  id="$(gh api "orgs/${ORG}/actions/runners" --paginate \
    --jq ".runners[] | select(.name==\"$name\") | .id" 2>/dev/null | head -1)"
  if [[ -z "$id" ]]; then
    echo "    runner $name not found on GitHub; not draining"
    return 1
  fi
  mapfile -t DRAIN_LABELS < <(gh api "orgs/${ORG}/actions/runners/${id}" \
    --jq '.labels[] | select(.type=="custom") | .name')
  DRAIN_ID="$id"
  gh api --method DELETE "orgs/${ORG}/actions/runners/${id}/labels" >/dev/null
  echo "    draining: removed labels ${DRAIN_LABELS[*]:-<none>}"
  deadline=$(( $(date +%s) + DRAIN_TIMEOUT ))
  while (( $(date +%s) < deadline )); do
    busy="$(gh api "orgs/${ORG}/actions/runners/${id}" --jq .busy 2>/dev/null || echo unknown)"
    if [[ "$busy" == "false" ]]; then
      idle=$(( idle + 1 ))
      (( idle >= 2 )) && return 0
    else
      idle=0
    fi
    sleep 15
  done
  echo "    still busy after ${DRAIN_TIMEOUT}s"
  return 1
}

declare -A RESULT
for target in "${TARGETS[@]}"; do
  ssh_host="${target%%=*}"
  runner_name="${target#*=}"
  echo
  echo "==> $ssh_host (runner: $runner_name)"

  if ! ssh -o BatchMode=yes -o ConnectTimeout=8 "$ssh_host" true 2>/dev/null; then
    echo "    unreachable"
    RESULT[$target]="UNREACHABLE"
    continue
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then mode=dry-run; else mode=apply; fi
  labels="$(runner_labels "$runner_name")"
  echo "    labels: ${labels:-<not listed>}"
  out="$(remote "$ssh_host" "$mode" "$runner_name" "$labels")"
  sed 's/^/    /' <<<"$out"
  RESULT[$target]="$(status_of "$out")"

  if [[ "${RESULT[$target]}" == "RESTART_NEEDED" ]]; then
    if drain_runner "$runner_name"; then
      out="$(remote "$ssh_host" restart "$runner_name" "$labels")"
      sed 's/^/    /' <<<"$out"
      RESULT[$target]="$(status_of "$out")"
    else
      RESULT[$target]="RESTART_PENDING"
    fi
    restore_labels
  fi
done

echo
echo "==> summary"
for target in "${TARGETS[@]}"; do
  printf '    %-28s %s\n' "$target" "${RESULT[$target]}"
done

rc=0
for target in "${TARGETS[@]}"; do
  case "${RESULT[$target]}" in
    OK|RUNS_AS_ROOT|DRY_RUN) ;;
    *) rc=1 ;;
  esac
done
exit "$rc"
