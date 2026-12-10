#!/bin/bash
set -uo pipefail

readonly PATH=/usr/sbin:/usr/bin:/sbin:/bin
readonly CONFIG=/etc/slurm/slurm.conf
readonly SLURMD_CGROUP="/system.slice/slurmd.service"
readonly TARGET_NODE="${GPU_LEDGER_TARGET_NODE:-gpu-a}"
readonly DRY_RUN="${DRY_RUN:-0}"
readonly TERM_GRACE_SECONDS="${TERM_GRACE_SECONDS:-2}"

declare -A ACTIVE_JOB_CACHE=()
declare -A TARGET_BY_UID=()
declare -A TARGET_UIDS=()
declare -A GUARD_GROUPS=()

log_guard() {
    logger -p authpriv.warning -t gpu-guard -- "$*"
}

proc_start_time() {
    awk '{print $22}' "/proc/$1/stat" 2>/dev/null
}

proc_uid() {
    awk '/^Uid:/ {print $2; exit}' "/proc/$1/status" 2>/dev/null
}

proc_ppid() {
    awk '/^PPid:/ {print $2; exit}' "/proc/$1/status" 2>/dev/null
}

proc_cgroup() {
    awk -F: '$1 == "0" {print $3; exit}' "/proc/$1/cgroup" 2>/dev/null
}

is_in_slurmd_cgroup() {
    local cgroup
    cgroup="$(proc_cgroup "$1")"
    case "$cgroup" in
        "$SLURMD_CGROUP"|"$SLURMD_CGROUP"/*) return 0 ;;
        *) return 1 ;;
    esac
}

trusted_slurm_job_id() {
    local current="$1"
    local depth=0
    local comm uid cmdline
    while [[ "$current" =~ ^[0-9]+$ ]] && [ "$current" -gt 1 ] \
        && [ -d "/proc/$current" ] && [ "$depth" -lt 128 ]; do
        comm="$(< "/proc/$current/comm")" 2>/dev/null || return 1
        uid="$(proc_uid "$current")"
        if [ "$comm" = "slurmstepd" ] && [ "$uid" = "0" ] \
            && is_in_slurmd_cgroup "$current"; then
            cmdline="$(tr '\0' ' ' < "/proc/$current/cmdline" 2>/dev/null)"
            if [[ "$cmdline" =~ slurmstepd:\ \[([0-9]+)\. ]]; then
                printf '%s\n' "${BASH_REMATCH[1]}"
                return 0
            fi
            return 1
        fi
        current="$(proc_ppid "$current")"
        depth=$((depth + 1))
    done
    return 1
}

is_controller_job_active() {
    local job_id="$1"
    local user="$2"
    local uid="$3"
    local cache_key="$job_id:$uid"
    local record status

    if [ -n "${ACTIVE_JOB_CACHE[$cache_key]+present}" ]; then
        [ "${ACTIVE_JOB_CACHE[$cache_key]}" != "inactive" ]
        return
    fi

    record="$(scontrol show job -o "$job_id" 2>&1)"
    status=$?
    if [ "$status" -eq 0 ]; then
        if [[ "$record" == *"UserId=$user($uid)"* ]] \
            && [[ "$record" =~ JobState=(RUNNING|COMPLETING|CONFIGURING) ]]; then
            ACTIVE_JOB_CACHE[$cache_key]="active"
            return 0
        fi
        ACTIVE_JOB_CACHE[$cache_key]="inactive"
        return 1
    fi
    if grep -qiE 'invalid job id|not found' <<< "$record"; then
        ACTIVE_JOB_CACHE[$cache_key]="inactive"
        return 1
    fi
    ACTIVE_JOB_CACHE[$cache_key]="controller-unavailable"
    log_guard "Cannot validate Slurm JobId=$job_id (scontrol status=$status); temporarily allowing its GPU processes: $record"
    return 0
}

is_slurm_managed() {
    local pid="$1"
    local user="$2"
    local uid="$3"
    local job_id
    is_in_slurmd_cgroup "$pid" || return 1
    job_id="$(trusted_slurm_job_id "$pid")" || return 1
    is_controller_job_active "$job_id" "$user" "$uid"
}

terminate_pid() {
    local pid="$1"
    local uid="$2"
    local expected_start="$3"
    kill -TERM "$pid" 2>/dev/null || return 0
    sleep "$TERM_GRACE_SECONDS"
    if [ -d "/proc/$pid" ] \
        && [ "$(proc_uid "$pid")" = "$uid" ] \
        && [ "$(proc_start_time "$pid")" = "$expected_start" ]; then
        kill -KILL "$pid" 2>/dev/null || true
    fi
}

load_target_users() {
    local line group members member uid
    while IFS= read -r line; do
        group="$(sed -n 's/.*AllowGroups=\([^[:space:]]*\).*/\1/p' <<< "$line")"
        [ -n "$group" ] && GUARD_GROUPS[$group]=1
    done < <(awk -v target="$TARGET_NODE" '
        /^PartitionName=/ && index($0, "Nodes=" target) && /PriorityTier=(10|20)( |$)/
    ' "$CONFIG")

    for group in "${!GUARD_GROUPS[@]}"; do
        members="$(getent group "$group" | awk -F: '{print $4}')"
        IFS=',' read -r -a member_list <<< "$members"
        for member in "${member_list[@]}"; do
            [ -n "$member" ] || continue
            uid="$(id -u "$member" 2>/dev/null)" || continue
            TARGET_BY_UID[$uid]="$member"
            TARGET_UIDS[$uid]=1
        done
    done
}

main() {
    load_target_users
    [ "${#TARGET_BY_UID[@]}" -gt 0 ] || return 0

    local pid uid user cmd start_time cgroup
    while read -r pid; do
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        [ -d "/proc/$pid" ] || continue
        uid="$(proc_uid "$pid")"
        [ -n "${TARGET_UIDS[$uid]+present}" ] || continue
        user="${TARGET_BY_UID[$uid]}"
        is_slurm_managed "$pid" "$user" "$uid" && continue

        cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null)"
        start_time="$(proc_start_time "$pid")"
        cgroup="$(proc_cgroup "$pid")"
        [ -n "$start_time" ] || continue

        if [ "$DRY_RUN" = "1" ]; then
            log_guard "DRY-RUN would kill non-Slurm GPU process: user=$user uid=$uid pid=$pid cgroup=$cgroup cmd=$cmd"
            continue
        fi
        log_guard "Killing non-Slurm GPU process: user=$user uid=$uid pid=$pid cgroup=$cgroup cmd=$cmd"
        terminate_pid "$pid" "$uid" "$start_time"
    done < <(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits 2>/dev/null | awk 'NF {print $1}' | sort -nu)
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
