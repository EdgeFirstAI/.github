#!/usr/bin/env bash
# Give a board's runner user access to the device nodes the board tests use:
# cameras and media controllers, DMA heaps and udmabuf, GPU, NPU, VPU and DSP
# nodes. A runner that runs as root is left unchanged.
#
# For each board the script finds the user of the actions.runner.* service and,
# when that user is not root:
#   - writes /etc/udev/rules.d/99-edgefirst-runner.rules, which sets group
#     "video" and mode 0660 on each pipeline node that neither its own group
#     nor other users can read and write, and re-triggers those nodes;
#   - adds the user to every group that owns a pipeline node;
#   - restarts the runner service when its main process or listener lacks one
#     of the user's groups. Before the restart the runner is drained: its
#     custom labels are removed so no new job is assigned, the script waits
#     until GitHub reports it idle on two checks in a row, and the labels are
#     restored afterwards, also when the script fails. A runner still busy
#     after the drain timeout is left running and reported as RESTART_PENDING;
#   - checks, as the runner user, that every pipeline node is readable and
#     writable.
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

# Runs on the board with one argument: dry-run, apply or restart. Prints
# "KEY value" lines that the controller reads, and the rules it writes or
# would write. It restarts the runner service only in restart mode.
read -r -d '' REMOTE_SCRIPT <<'REMOTE' || true
set -euo pipefail
MODE="$1"
RULES_FILE=/etc/udev/rules.d/99-edgefirst-runner.rules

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

# Prints the user's group IDs that the service's main process or its
# listener does not hold.
stale_gids() {
  local pids=() pid have gid
  pid="$(systemctl show -p MainPID --value "$unit")"
  [[ -n "$pid" && "$pid" != "0" ]] && pids+=("$pid")
  pid="$(pgrep -u "$user" -f Runner.Listener | head -1 || true)"
  [[ -n "$pid" ]] && pids+=("$pid")
  for pid in "${pids[@]}"; do
    [[ -r "/proc/$pid/status" ]] || continue
    have=" $(awk '/^Groups:/{$1=""; print}' "/proc/$pid/status") "
    for gid in $(id -G "$user"); do
      [[ "$have" == *" $gid "* ]] || echo "$gid"
    done
  done | sort -u | tr '\n' ' '
}

nodes_access_check() {
  local fail=0 n
  for n in "${nodes[@]}"; do
    if ! as_user test -r "$n" -a -w "$n" 2>/dev/null; then
      echo "NO_ACCESS $n $(stat -c '%U:%G %a' "$n")"
      fail=1
    fi
  done
  return "$fail"
}

patterns=(
  'video[0-9]*' 'media[0-9]*' 'v4l-subdev[0-9]*'
  'udmabuf' 'ion'
  'card[0-9]*' 'renderD[0-9]*' 'galcore' 'kgsl-3d0' 'mali[0-9]*'
  'nvhost-*' 'nvmap' 'nvgpu*'
  'mxc_hantro*' 'vsi_*' 'mxc_vpu*' 'amphion*'
  'neutron[0-9]*' 'ethosu[0-9]*' 'hailo[0-9]*' 'accel[0-9]*' 'vipcore*'
  'fastrpc-*' 'adsprpc-smd*' 'qseecom'
)

shopt -s nullglob
nodes=()
for p in "${patterns[@]}"; do
  for n in /dev/$p /dev/dri/$p /dev/accel/$p; do
    [[ -c "$n" ]] && nodes+=("$n")
  done
done
for n in /dev/dma_heap/*; do
  [[ -c "$n" ]] && nodes+=("$n")
done
mapfile -t nodes < <(printf '%s\n' "${nodes[@]}" | sort -u | sed '/^$/d')

new_rules=()
for n in "${nodes[@]}"; do
  grp="$(stat -c %G "$n")"
  mode=$((8#$(stat -c %a "$n")))
  (( (mode & 6) == 6 )) && continue
  (( ((mode >> 3) & 6) == 6 )) && [[ "$grp" != "root" ]] && continue
  echo "NEEDS_RULE $n $grp $(stat -c %a "$n")"
  if [[ "$n" == /dev/dma_heap/* ]]; then
    new_rules+=("SUBSYSTEM==\"dma_heap\", KERNEL==\"${n#/dev/dma_heap/}\", GROUP:=\"video\", MODE:=\"0660\"")
  else
    new_rules+=("KERNEL==\"${n##*/}\", GROUP:=\"video\", MODE:=\"0660\"")
  fi
done

existing=()
if [[ -f "$RULES_FILE" ]]; then
  mapfile -t existing < "$RULES_FILE"
fi
rules="$(printf '%s\n' "${existing[@]}" "${new_rules[@]}" | sed '/^$/d' | sort -u)"
[[ -n "$rules" ]] && rules+=$'\n'

need_groups=(video)
for n in "${nodes[@]}"; do
  g="$(stat -c %G "$n")"
  [[ "$g" != "root" ]] && need_groups+=("$g")
done
missing=()
while read -r g; do
  [[ -z "$g" ]] && continue
  getent group "$g" >/dev/null || continue
  id -nG "$user" | tr ' ' '\n' | grep -qx "$g" || missing+=("$g")
done < <(printf '%s\n' "${need_groups[@]}" | sort -u)
echo "NODES ${#nodes[@]}"
echo "MISSING_GROUPS ${missing[*]:-}"

if [[ "$MODE" == "restart" ]]; then
  "${SUDO[@]}" systemctl restart "$unit"
  echo "RESTARTED $unit"
  for _ in $(seq 60); do
    pgrep -u "$user" -f Runner.Listener >/dev/null && break
    sleep 1
  done
  stale="$(stale_gids)"
  [[ -n "${stale// /}" ]] && echo "STALE_GIDS $stale"
  if ! nodes_access_check || [[ -n "${stale// /}" ]]; then
    echo "STATUS INCOMPLETE"
  else
    echo "STATUS OK"
  fi
  exit 0
fi

if [[ "$MODE" == "dry-run" ]]; then
  if [[ -n "$rules" ]]; then
    echo "would write $RULES_FILE:"
    printf '%s' "$rules"
  fi
  stale="$(stale_gids)"
  [[ -n "${stale// /}" ]] && echo "STALE_GIDS $stale"
  echo "STATUS DRY_RUN"
  exit 0
fi

if [[ -n "$rules" ]]; then
  current=""
  [[ -f "$RULES_FILE" ]] && current="$(cat "$RULES_FILE")"$'\n'
  if [[ "$current" != "$rules" ]]; then
    printf '%s' "$rules" | "${SUDO[@]}" tee "$RULES_FILE" >/dev/null
    echo "WROTE_RULES $RULES_FILE"
  fi
  "${SUDO[@]}" udevadm control --reload
  for n in "${nodes[@]}"; do
    "${SUDO[@]}" udevadm trigger --action=change --name-match="$n" || true
  done
  "${SUDO[@]}" udevadm settle || true
fi

for g in "${missing[@]}"; do
  if ! grep -q "^$g:" /etc/group && [[ -f /usr/lib/group ]] && grep -q "^$g:" /usr/lib/group; then
    grep "^$g:" /usr/lib/group | "${SUDO[@]}" tee -a /etc/group >/dev/null
    echo "COPIED_GROUP $g /usr/lib/group /etc/group"
  fi
  "${SUDO[@]}" usermod -aG "$g" "$user"
  if id -nG "$user" | tr ' ' '\n' | grep -qx "$g"; then
    echo "ADDED_GROUP $g"
  else
    echo "GROUP_NOT_ADDED $g"
  fi
done
stale="$(stale_gids)"
[[ -n "${stale// /}" ]] && echo "STALE_GIDS $stale"
if ! nodes_access_check; then
  echo "STATUS INCOMPLETE"
elif [[ -n "${stale// /}" ]]; then
  echo "STATUS RESTART_NEEDED"
else
  echo "STATUS OK"
fi
REMOTE

remote() {
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$1" bash -s -- "$2" <<<"$REMOTE_SCRIPT" 2>&1 || true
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
  out="$(remote "$ssh_host" "$mode")"
  sed 's/^/    /' <<<"$out"
  RESULT[$target]="$(status_of "$out")"

  if [[ "${RESULT[$target]}" == "RESTART_NEEDED" ]]; then
    if drain_runner "$runner_name"; then
      out="$(remote "$ssh_host" restart)"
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
