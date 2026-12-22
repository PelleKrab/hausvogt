#!/usr/bin/env bash
set -euo pipefail
umask 077
# Use the index and checkout selected by git -C, including from within a Git hook.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR

usage() {
    cat <<'EOF'
Usage: scripts/flywheel.sh [--rounds K] [--max-findings N] [--dry-run]

Run one round by default, with up to three new findings per round. Stop
early if there are no new findings. Full runs require a clean checkout of
local main. Successful fixes are committed in worktrees and fast-forwarded
into local main. The runner never pushes.

--dry-run runs only the first tester, validates and prints its findings,
and accepts an uncommitted checkout of main.

SWARM_HOME defaults to ~/.swarm. SWARM_TIMEOUT defaults to 3600 seconds
per tester or fixer invocation. Run artifacts are kept in flywheel/runs/.
EOF
}

die() { printf 'flywheel: %s\n' "$*" >&2; exit 1; }
positive() { [[ $1 =~ ^[1-9][0-9]{0,8}$ ]]; }

rounds=1
limit=3
dry_run=0
timeout=${SWARM_TIMEOUT:-3600}
[[ $timeout == 0 ]] && timeout=3600
while (( $# )); do
    case $1 in
        --rounds|--max-findings)
            positive "${2:-}" || die "$1 requires a positive integer"
            if [[ $1 == --rounds ]]; then rounds=$2; else limit=$2; fi
            shift 2
            ;;
        --dry-run) dry_run=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option $1 (see --help)" ;;
    esac
done
positive "$timeout" || die 'SWARM_TIMEOUT requires a positive integer'

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
helperdir="$repo/scripts/flywheel"
console="$repo/tests/e2e/console.py"
python="$repo/.venv/bin/python"
swarm=$(realpath -m -- "${SWARM_HOME:-$HOME/.swarm}")
export SWARM_HOME="$swarm"
state="$swarm/flywheel"
known="$state/known.jsonl"
limit_re=$("$python" -c 'import sys; sys.path.insert(0, sys.argv[1]); import results; print(results.RATE_LIMIT_PATTERN)' "$helperdir")

head_at() { git -C "$1" rev-parse --verify 'HEAD^{commit}'; }

check_head() {
    local tree=$1 branch=$2 expected=$3
    [[ $(git -C "$tree" symbolic-ref --quiet HEAD) == "refs/heads/$branch" ]] ||
        die "expected $branch to be checked out in $tree"
    [[ $(head_at "$tree") == "$expected" ]] || die "HEAD changed in $tree"
}

check_no_operation() {
    local tree=$1 marker path
    for marker in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-merge rebase-apply sequencer BISECT_START; do
        path=$(git -C "$tree" rev-parse --path-format=absolute --git-path "$marker") ||
            die "cannot inspect $tree"
        [[ ! -e $path ]] || die "Git operation in progress in $tree ($marker)"
    done
}

check_clean() {
    local tree=$1 status
    check_no_operation "$tree"
    status=$(git -C "$tree" status --porcelain=v1 --untracked-files=all --ignore-submodules=none) ||
        die "cannot inspect worktree $tree"
    [[ -z $status ]] || die "worktree must be clean: $tree"
}

main_commit=$(head_at "$repo") || die 'cannot read local HEAD'
check_head "$repo" main "$main_commit"
if (( ! dry_run )); then check_clean "$repo"; fi

[[ -x $python ]] || die "missing interpreter $python"
for dependency in "$console" "$repo/tests/e2e/console_client.py" "$helperdir/tester.py"; do
    [[ -f $dependency ]] || die "missing $dependency"
done
if (( ! dry_run )); then
    command -v codex-delegate >/dev/null || die 'codex-delegate is required for fixes'
fi

mkdir -p -- "$state/runs"
exec 9>"$state/lock"
flock -n 9 || die "another flywheel is running under $swarm"

active_session=
session_log=
tester_pid=
summary=

note() {
    printf '%s\n' "$*"
    printf -- '- %s\n' "$*" >> "$summary"
}

finish_round() {
    printf '\n' >> "$summary"
    cat -- "$summary" >> "$state/report.md"
    summary=
}

stop_session() {
    [[ -n $active_session ]] || return 0
    if ! command timeout 30 "$python" "$console" --session "$active_session" stop \
        >> "$session_log" 2>&1 9>&- </dev/null; then
        [[ ! -e $swarm/console/$active_session ]] || return 1
    fi
    active_session=
}

cleanup() {
    local status=$?
    trap - EXIT
    if [[ -n $tester_pid ]]; then kill -TERM "$tester_pid" 2>/dev/null || true; fi
    if ! stop_session; then
        printf 'flywheel: could not stop console %s (see %s)\n' "$active_session" "$session_log" >&2
        if (( status == 0 )); then status=1; fi
    fi
    if [[ -n $summary ]]; then
        note "Round stopped (exit $status). Artifacts: $round_dir"
        finish_round
    fi
    exit "$status"
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

run_tester() {
    local target=$1 session=$2 scratch=$3 promptfile=$4 log=$5 status=0
    mkdir -- "$scratch" || die "cannot create tester scratch directory $scratch"
    [[ ! -e $swarm/console/$session ]] || die "console session already exists: $session"
    session_log="$log.console"
    active_session=$session
    "$python" "$console" start --repo "$target" --session "$session" > "$session_log" 2>&1 9>&- </dev/null ||
        die "console $session failed to start (see $session_log)"

    python3 "$helperdir/tester.py" --scratch "$scratch" --socket "$swarm/console/$session/control.sock" \
        --client "$repo/tests/e2e/console_client.py" --brief "$promptfile" --timeout "$timeout" \
        --output "${6:-findings.jsonl}" \
        > "$log" 2>&1 9>&- </dev/null &
    tester_pid=$!
    wait "$tester_pid" || status=$?
    tester_pid=

    stop_session || die "console $session failed to stop (see $session_log)"
    return "$status"
}

run_fixer() {
    local tree=$1 prompt=$2 log=$3
    if codex-delegate run --cwd "$tree" --mode auto --effort medium --timeout "$timeout" \
        --prompt-file "$prompt" > "$log.codex" 2>&1 9>&- </dev/null; then
        return 0
    fi
    grep -qiE "$limit_re" "$log.codex" || return 1
    printf 'flywheel: Codex limited, trying Antigravity for %s\n' "$tree" >&2
    agy-delegate run --cwd "$tree" --mode edits --effort medium --timeout "$timeout" \
        --prompt-file "$prompt" > "$log.agy" 2>&1 9>&- </dev/null
}

run_units() {
    local tree=$1 log=$2
    (cd -- "$tree" && PYTHONPATH="$tree" "$python" -m pytest -q tests deploy/tests) \
        > "$log" 2>&1 9>&- </dev/null
}

has_changes() {
    local tree=$1 base=$2 candidate=$3 status=0
    git -C "$tree" diff --quiet --no-ext-diff --ignore-submodules=none "$base" "$candidate" -- || status=$?
    (( status <= 1 )) || die "cannot compare $candidate with $base in $tree"
    (( status == 1 ))
}

fix_finding() {
    local findingfile=$1 job=$2 session_suffix=$3 id branch tree base start candidate attempt
    local prefix previous= reason= rc staged
    id=$(python3 -B "$helperdir/results.py" id "$findingfile") || die 'invalid selected finding'
    branch="flywheel/$round-$id"
    tree="$swarm/wt/$round-$id"
    base=$main_commit
    check_head "$repo" main "$base"
    check_clean "$repo"
    mkdir -p -- "$swarm/wt"
    git -C "$repo" worktree add -q -b "$branch" "$tree" "$base"
    note "\`$id\` started on \`$branch\` at \`$base\`."

    for attempt in 1 2; do
        prefix="$job/attempt-$attempt"
        start=$(head_at "$tree") || die "cannot read HEAD in $tree"
        check_head "$tree" "$branch" "$start"
        check_no_operation "$tree"
        {
            cat -- "$helperdir/fix.md"
            printf '\nFinding JSON\n'
            cat -- "$findingfile"
            if [[ -n $reason ]]; then
                printf '\nPrevious attempt result\n%s\n' "$reason"
                if [[ -n $previous ]]; then
                    printf '\nPrevious evidence, for diagnosis only\n'
                    tail -c 6000 -- "$previous"
                fi
            fi
        } > "$prefix.fix.md"

        rc=0
        run_fixer "$tree" "$prefix.fix.md" "$prefix.fix" || rc=$?
        check_head "$tree" "$branch" "$start"
        check_no_operation "$tree"
        check_head "$repo" main "$base"
        check_clean "$repo"
        previous=
        if (( rc != 0 )); then
            reason='Fixer invocation failed.'
        else
            git -C "$tree" add -A
            staged=0
            git -C "$tree" diff --cached --quiet --no-ext-diff --ignore-submodules=none -- || staged=$?
            case $staged in
                0) ;;
                1) git -C "$tree" commit -qm "flywheel: $id (attempt $attempt)" ;;
                *) die "cannot inspect staged changes in $tree" ;;
            esac
            candidate=$(head_at "$tree") || die "cannot read candidate commit in $tree"
            check_head "$tree" "$branch" "$candidate"
            check_clean "$tree"
            git -C "$tree" merge-base --is-ancestor "$start" "$candidate" || die "candidate does not descend from $start"
            printf '%s\n' "$candidate" > "$prefix.commit"

            if ! has_changes "$tree" "$base" "$candidate"; then
                reason='Fixer produced no change relative to main.'
            elif ! run_units "$tree" "$prefix.units"; then
                reason='Unit tests failed.'
                previous="$prefix.units"
            else
                check_head "$tree" "$branch" "$candidate"
                check_clean "$tree"
                {
                    cat -- "$helperdir/retest.md"
                    printf '\nFinding JSON\n'
                    cat -- "$findingfile"
                } > "$prefix.retest.md"
                if run_tester "$tree" "fw-$session_suffix-$attempt" "$prefix.scratch" \
                    "$prefix.retest.md" "$prefix.retest" verdict.json; then
                    rc=0
                    python3 -B "$helperdir/results.py" verdict "$prefix.scratch/verdict.json" \
                        > "$prefix.verdict.json" 2> "$prefix.verdict.error" || rc=$?
                    case $rc in
                        0)
                            check_head "$tree" "$branch" "$candidate"
                            check_clean "$tree"
                            git -C "$repo" merge-base --is-ancestor "$base" "$candidate" ||
                                die "candidate does not descend from $base"
                            check_clean "$repo"
                            check_head "$repo" main "$base"
                            GIT_MERGE_AUTOEDIT=no git -C "$repo" merge --ff-only "$candidate"
                            check_head "$repo" main "$candidate"
                            check_clean "$repo"
                            main_commit=$candidate
                            note "\`$id\` fixed at \`$candidate\` after attempt $attempt."
                            python3 -B "$helperdir/results.py" record "$findingfile" "$known" fixed "$branch" "$candidate"
                            if ! git -C "$repo" worktree remove "$tree"; then
                                note "Worktree cleanup failed for \`$branch\`."
                            fi
                            return 0
                            ;;
                        1) reason='Black-box retest returned FAIL.'; previous="$prefix.verdict.json" ;;
                        *) reason='Black-box retest did not produce a valid verdict.' ;;
                    esac
                else
                    reason='Retest invocation failed.'
                fi
            fi
        fi
        note "\`$id\` attempt $attempt. $reason"
    done

    candidate=$(head_at "$tree") || die "cannot read open branch commit in $tree"
    check_head "$tree" "$branch" "$candidate"
    python3 -B "$helperdir/results.py" record "$findingfile" "$known" open "$branch" "$candidate"
    note "\`$id\` open. Worktree retained at \`$tree\`."
}

for (( number=1; number<=rounds; number++ )); do
    check_head "$repo" main "$main_commit"
    if (( ! dry_run )); then check_clean "$repo"; fi

    round_dir=$(mktemp -d "$state/runs/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")
    round=${round_dir##*/}
    session_token=${round##*-}
    printf 'flywheel: round %s (artifacts %s)\n' "$round" "$round_dir"
    if (( ! dry_run )); then
        summary="$round_dir/summary.md"
        printf '## Round %s\n\n' "$round" > "$summary"
        note "Tested local main at \`$main_commit\`."
    fi
    promptfile="$round_dir/test.md"
    { cat -- "$helperdir/test.md"; printf '\nFinding limit: %s\n' "$limit"; } > "$promptfile"
    run_tester "$repo" "fw-$session_token-test" "$round_dir/test.scratch" "$promptfile" "$round_dir/test" ||
        die "tester invocation failed (see $round_dir/test)"
    if (( dry_run )); then
        python3 -B "$helperdir/results.py" findings "$round_dir/test.scratch/findings.jsonl"
        exit 0
    fi

    check_head "$repo" main "$main_commit"
    check_clean "$repo"
    python3 -B "$helperdir/results.py" select "$round_dir/test.scratch/findings.jsonl" "$known" "$limit" \
        > "$round_dir/selected.jsonl"
    mapfile -t selected < "$round_dir/selected.jsonl"
    if (( ${#selected[@]} == 0 )); then
        note 'No new findings.'
        finish_round
        break
    fi

    note "Selected ${#selected[@]} new finding(s)."
    index=0
    for finding in "${selected[@]}"; do
        index=$((index + 1))
        job="$round_dir/finding-$index"
        mkdir -- "$job"
        printf '%s\n' "$finding" > "$job/finding.json"
        fix_finding "$job/finding.json" "$job" "$session_token-$index"
    done
    finish_round
done
