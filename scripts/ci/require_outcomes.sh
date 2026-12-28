set -eo pipefail

require_each() {
  local requirement name
  test "$#" -gt 0
  for requirement in "$@"; do
    name="${requirement%%=*}"
    if ! [[ $requirement == *=* && $name =~ ^[[:upper:]][[:upper:][:digit:]_]*$ ]]; then
      exit 1
    fi
    test "${!name}" = "${requirement#*=}"
  done
}

require_test_lane() {
  test "$STATIC_OUTCOME" = skipped
  test "$TESTS_OUTCOME" = success
  test "$UPLOAD_OUTCOME" = success
}

require_general_name() {
  python3 -I -B "$(dirname "${BASH_SOURCE[0]}")/lane_limits.py" \
    "$KORA_SCAFFOLD_OS" "${KORA_SCAFFOLD_PYTHON:-}" "$KORA_SCAFFOLD_LANE"
}

require_macos_general() {
  require_each KORA_SCAFFOLD_OS=macos-15 KORA_SCAFFOLD_PYTHON=3.11.18 \
    DEPENDENCIES_OUTCOME=success FRONTEND_OUTCOME=success TESTS_OUTCOME=success \
    UPLOAD_OUTCOME=success FINAL_SYNC_OUTCOME=success WORKFLOW_CANCELLED=false
  if [[ $KORA_SCAFFOLD_LANE == worker-graphs ]]; then
    require_each PRESERVE_OUTCOME=skipped
  else
    require_general_name
    require_each PRESERVE_OUTCOME=success
  fi
}

require_scaffold_lane() {
  test "$DEPENDENCIES_OUTCOME" = success
  test "$FINAL_SYNC_OUTCOME" = success
  test "$WORKFLOW_CANCELLED" = false
  case "$KORA_SCAFFOLD_OS" in
    ubuntu-24.04)
      if [[ $KORA_SCAFFOLD_LANE == static-checks ]]; then
        test "$SOURCE_OUTCOME" = success
      else
        test "$SOURCE_OUTCOME" = skipped
      fi
      if [[ $KORA_SCAFFOLD_LANE == general-* ]]; then
        test "$PRESERVE_OUTCOME" = success
      else
        test "$PRESERVE_OUTCOME" = skipped
      fi
      ;;
    macos-15)
      if [[ $KORA_SCAFFOLD_LANE == type-checks ]]; then
        test "$KORA_SCAFFOLD_PYTHON" = 3.11.18
        test "$TYPE_CHECKS_OUTCOME" = success
      else
        test "$TYPE_CHECKS_OUTCOME" = skipped
      fi
      ;;
    *) exit 1 ;;
  esac
  case "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_LANE" in
    macos-15:general-*|macos-15:worker-graphs) exit 1 ;;
    macos-15:local-runtime|macos-15:local-runtime-2|macos-15:storage-source|macos-15:type-checks) test "$FRONTEND_OUTCOME" = skipped ;;
    *) test "$FRONTEND_OUTCOME" = success ;;
  esac
  if [[ $KORA_SCAFFOLD_OS == macos-15 && ( $KORA_SCAFFOLD_LANE == storage || $KORA_SCAFFOLD_LANE == storage-installed-2 ) ]]; then
    test "${FRONTEND_PREPARATION_OUTCOME:-}" = success
  else
    test "${FRONTEND_PREPARATION_OUTCOME-skipped}" = skipped
  fi
  if [[ $KORA_SCAFFOLD_LANE == local-runtime-launch-[34567] ]]; then
    test "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_PYTHON" = macos-15:3.11.18
  fi
  if [[ $KORA_SCAFFOLD_LANE == local-runtime-2 || $KORA_SCAFFOLD_LANE == worker-graphs ]]; then
    case "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_PYTHON" in
      ubuntu-24.04:3.11.18|ubuntu-24.04:3.15.3|macos-15:3.11.18) ;;
      *) exit 1 ;;
    esac
  fi
  case "$KORA_SCAFFOLD_LANE" in
    local-runtime-launch-[1234567]) test "$PI_SDK_STAGE_OUTCOME" = success ;;
    *) test "$PI_SDK_STAGE_OUTCOME" = skipped ;;
  esac
  case "$KORA_SCAFFOLD_LANE" in
    static-checks) test "$DISTRIBUTIONS_OUTCOME" = success ;;
    *) test "$DISTRIBUTIONS_OUTCOME" = skipped ;;
  esac
  case "$KORA_SCAFFOLD_LANE" in
    storage-installed-2) test "$KORA_SCAFFOLD_PYTHON" = 3.11.18 ;;
    storage-source) test "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_PYTHON" = macos-15:3.11.18 ;;
    general-*) require_general_name ;;
  esac
  case "$KORA_SCAFFOLD_LANE" in
    general-*|storage|storage-source|storage-installed-2|local-runtime-launch-[1234567]|worker-graphs)
      require_test_lane
      test "$PREPARATION_OUTCOME" = skipped
      test "$TEARDOWN_OUTCOME" = skipped
      ;;
    local-runtime|local-runtime-2)
      require_test_lane
      test "$PREPARATION_OUTCOME" = success
      test "$TEARDOWN_OUTCOME" = success
      ;;
    type-checks)
      require_each KORA_SCAFFOLD_OS=macos-15 STATIC_OUTCOME=skipped TESTS_OUTCOME=skipped \
        UPLOAD_OUTCOME=skipped PREPARATION_OUTCOME=skipped TEARDOWN_OUTCOME=skipped
      ;;
    static-checks)
      test "$STATIC_OUTCOME" = success
      if [[ $KORA_SCAFFOLD_OS:${KORA_SCAFFOLD_PYTHON:-} == ubuntu-24.04:3.11.18 ]]; then
        test "$TESTS_OUTCOME" = success
        test "$UPLOAD_OUTCOME" = success
      else
        test "$TESTS_OUTCOME" = skipped
        test "$UPLOAD_OUTCOME" = skipped
      fi
      test "$PREPARATION_OUTCOME" = skipped
      test "$TEARDOWN_OUTCOME" = skipped
      ;;
    *) exit 1 ;;
  esac
}

report_scaffold_failures() {
  local field result
  local -a upstream=() evidence=()
  for field in SCOPE_RESULT PLAN_RESULT LANES_RESULT MACOS_STORAGE_PREPARATION_RESULT \
    MACOS_LANES_RESULT MACOS_GENERAL_LANES_RESULT FOCUSED_OUTCOME DEPENDENCIES_OUTCOME \
    DOWNLOAD_OUTCOME VERIFICATION_OUTCOME; do
    result="${!field}"
    case "$result" in
      failure|cancelled)
        case "$field" in
          *_RESULT) upstream+=("$field $result") ;;
          *) evidence+=("$field $result") ;;
        esac
        ;;
    esac
  done
  if (( ${#upstream[@]} + ${#evidence[@]} > 0 )); then
    printf '### Scaffold failures\n\n'
    if (( ${#upstream[@]} )); then
      printf 'Check the failed prerequisites first. Their missing reports can also fail evidence checks.\n\n'
      printf -- '- %s\n' "${upstream[@]}"
    fi
    if (( ${#evidence[@]} )); then
      printf '\nEvidence job\n\n'
      printf -- '- %s\n' "${evidence[@]}"
    fi
  fi
}

require_scaffold_evidence() {
  if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
    report_scaffold_failures >> "$GITHUB_STEP_SUMMARY"
  fi
  test "$SCOPE_RESULT" = success
  test "$SCOPE_VERIFIED" = true
  test "$WORKFLOW_CANCELLED" = false
  if test "$FULL_SCOPE" = false; then
    test "$EVENT_NAME" = pull_request
    test "$FOCUSED_OUTCOME" = success
    test "$PLAN_RESULT" = skipped
    test "$LANES_RESULT" = skipped
    test "$MACOS_STORAGE_PREPARATION_RESULT" = skipped
    test "$MACOS_LANES_RESULT" = skipped
    test -z "$MACOS_OFFLINE_BUILD"
    test -z "$MACOS_TYPE_CHECKS"
    test "$MACOS_GENERAL_LANES_RESULT" = skipped
    test "$DEPENDENCIES_OUTCOME" = skipped
    test "$DOWNLOAD_OUTCOME" = skipped
    test "$VERIFICATION_OUTCOME" = skipped
    printf 'verified=true\n' >> "$GITHUB_OUTPUT"
    exit 0
  fi
  test "$FULL_SCOPE" = true
  test "$FOCUSED_OUTCOME" = skipped
  test "$PLAN_RESULT" = success
  test "$LANES_RESULT" = success
  test "$MACOS_STORAGE_PREPARATION_RESULT" = success
  test "$MACOS_LANES_RESULT" = success
  local proof="$KORA_SCAFFOLD_RUN:$KORA_SCAFFOLD_ATTEMPT:$KORA_WORKFLOW_REVISION:$KORA_REQUESTED_REVISION"
  if test "$MACOS_TYPE_CHECKS" != "pyright:$proof"; then
    printf '::error::macOS type checks lack evidence for this CI run, attempt and revision. Partial reruns cannot supply fresh evidence. See design/contributing.md for eligible recovery.\n'
    exit 1
  fi
  if test "$MACOS_OFFLINE_BUILD" != "$proof"; then
    printf '::error::macOS offline build evidence does not match this CI run, attempt and revision. Partial reruns cannot supply fresh evidence. See design/contributing.md for eligible recovery.\n'
    exit 1
  fi
  case "$EVENT_NAME" in
    pull_request|push) test "$MACOS_GENERAL_LANES_RESULT" = skipped ;;
    schedule|workflow_dispatch) test "$MACOS_GENERAL_LANES_RESULT" = success ;;
    *) exit 1 ;;
  esac
  test "$DEPENDENCIES_OUTCOME" = success
  test "$DOWNLOAD_OUTCOME" = success
  test "$VERIFICATION_OUTCOME" = success
  test "$WORKFLOW_CANCELLED" = false
  printf 'verified=true\n' >> "$GITHUB_OUTPUT"
}

require_cel_measurements() {
  test "$SCOPE_RESULT" = success
  test "$SCOPE_VERIFIED" = true
  test "$WORKFLOW_CANCELLED" = false
  if test "$FULL_SCOPE" = false; then
    test "$SCAFFOLD_RESULT" = success
    test "$SCAFFOLD_VERIFIED" = true
    test "$CEL_RESULT" = skipped
    exit 0
  fi
  test "$FULL_SCOPE" = true
  test "$SCAFFOLD_RESULT" = success
  test "$SCAFFOLD_VERIFIED" = true
  test "$CEL_RESULT" = success
  test "$SOURCE_REVISION_OUTCOME" = success
  test "$CEL_LIFETIME_DOWNLOAD_OUTCOME" = success
  test "$CEL_COST_DOWNLOAD_OUTCOME" = success
  test "$CEL_INVENTORY_OUTCOME" = success
  test "$CEL_VERIFIED" = true
  test "$WORKFLOW_CANCELLED" = false
}

require_browser_checks() {
  test "$CANCELLED" = false
  test "$SCOPE_RESULT" = success
  test "$SCOPE_VERIFIED" = true
  if test "$FULL_SCOPE" = false; then
    test "$BROWSER_PNPM_RESULT" = skipped
    test "$BROWSER_RESULT" = skipped
  else
    test "$FULL_SCOPE" = true
    test "$BROWSER_PNPM_RESULT" = success
    test "$BROWSER_RESULT" = success
  fi
}

mode="${1:-}"
shift "$(($# > 0))"
case "$mode:$#" in
  check:*) require_each "$@" ;;
  verify:*)
    require_each "$@"
    printf 'verified=true\n' >> "$GITHUB_OUTPUT"
    ;;
  scaffold-lane:0) require_scaffold_lane ;;
  macos-general:0) require_macos_general ;;
  scaffold-evidence:0) require_scaffold_evidence ;;
  cel-measurements:0) require_cel_measurements ;;
  browser:0) require_browser_checks ;;
  *) exit 1 ;;
esac
