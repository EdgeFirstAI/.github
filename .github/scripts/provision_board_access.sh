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
#   - restarts the runner service when its listener lacks one of the user's
#     groups and the runner is idle; a busy runner is reported as
#     RESTART_PENDING and restarted by a later run;
#   - checks, as the runner user, that every pipeline node is readable and
#     writable.
#
# Usage:
#   provision_board_access.sh [--dry-run] [--org ORG] SSH_ALIAS[=RUNNER_NAME] [...]
#
# SSH_ALIAS is how the board is reached (an alias in ~/.ssh/config); its login
# user is root or has passwordless sudo. RUNNER_NAME is the runner's registered
# name and defaults to SSH_ALIAS; GitHub is asked whether that runner is busy
# before the service is restarted, which needs gh with admin:org scope. When
# the answer is not "idle" the service is left running and the board reports
# RESTART_PENDING. The script exits non-zero when any board does not report
# OK, RUNS_AS_ROOT or DRY_RUN.

set -euo pipefail

ORG="EdgeFirstAI"
DRY_RUN=0
TARGETS=()

usage() {
  echo "Usage: provision_board_access.sh [--dry-run] [--org ORG] SSH_ALIAS[=RUNNER_NAME] [...]" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --org) ORG="${2:?}"; shift 2 ;;
    -*) usage ;;
    *) TARGETS+=("$1"); shift ;;
  esac
done
[[ ${#TARGETS[@]} -gt 0 ]] || usage

# Runs on the board with arguments DRY_RUN MAY_RESTART. Prints "KEY value"
# lines that the controller reads, and the rules it writes or would write.
read -r -d '' REMOTE_SCRIPT <<'REMOTE' || true
set -euo pipefail
DRY_RUN="$1"
MAY_RESTART="$2"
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

unit="$(systemctl list-units --type=service --all --no-legend 'actions.runner.*' 2>/dev/null | awk '{print $1}' | head -1)"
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

if [[ "$DRY_RUN" -eq 1 ]]; then
  if [[ -n "$rules" ]]; then
    echo "would write $RULES_FILE:"
    printf '%s' "$rules"
  fi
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
# The runner's processes keep the groups they started with; restart the
# service when the listener lacks one of the user's groups.
pending=0
listener="$(pgrep -u "$user" -f Runner.Listener | head -1 || true)"
if [[ -n "$listener" ]]; then
  have=" $(awk '/^Groups:/{$1=""; print}' "/proc/$listener/status") "
  stale=()
  for gid in $(id -G "$user"); do
    [[ "$have" == *" $gid "* ]] || stale+=("$gid")
  done
  if [[ ${#stale[@]} -gt 0 ]]; then
    if [[ "$MAY_RESTART" -eq 1 ]]; then
      "${SUDO[@]}" systemctl restart "$unit"
      echo "RESTARTED $unit"
    else
      echo "RESTART_PENDING $unit (listener lacks gids ${stale[*]})"
      pending=1
    fi
  fi
fi

fail=0
for n in "${nodes[@]}"; do
  if ! as_user test -r "$n" -a -w "$n" 2>/dev/null; then
    echo "NO_ACCESS $n $(stat -c '%U:%G %a' "$n")"
    fail=1
  fi
done
if [[ "$fail" -ne 0 ]]; then
  echo "STATUS INCOMPLETE"
elif [[ "$pending" -ne 0 ]]; then
  echo "STATUS RESTART_PENDING"
else
  echo "STATUS OK"
fi
REMOTE

runner_busy() {
  gh api "orgs/${ORG}/actions/runners" --paginate \
    --jq ".runners[] | select(.name==\"$1\") | .busy" 2>/dev/null | head -1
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

  may_restart=0
  if [[ "$DRY_RUN" -eq 0 && "$(runner_busy "$runner_name")" == "false" ]]; then
    may_restart=1
  fi

  out="$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$ssh_host" \
    bash -s -- "$DRY_RUN" "$may_restart" <<<"$REMOTE_SCRIPT" 2>&1)" || true
  sed 's/^/    /' <<<"$out"
  RESULT[$target]="$(awk '/^STATUS /{s=$2} END{print s ? s : "FAILED"}' <<<"$out")"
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
