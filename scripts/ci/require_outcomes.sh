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

require_launcher_inputs() {
  require_each PI_SDK_STAGE_OUTCOME=success LAUNCHER_PYTHON=success \
    LAUNCHER_SDK=success LAUNCHER_CLEANUP=success LAUNCHER_HANDOFF=success
}

require_scaffold_lane() {
  case "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_LANE" in
    macos-15:local-runtime-launch-[12345])
      test "$KORA_SCAFFOLD_PYTHON" = 3.11.17
      test "$DEPENDENCIES_OUTCOME" = skipped
      test "$LAUNCHER_INPUTS_OUTCOME" = success
      require_launcher_inputs
      ;;
    *)
      test "$DEPENDENCIES_OUTCOME" = success
      test "${LAUNCHER_INPUTS_OUTCOME-skipped}" = skipped
      test -z "${LAUNCHER_PYTHON-}${LAUNCHER_SDK-}${LAUNCHER_CLEANUP-}${LAUNCHER_HANDOFF-}"
      ;;
  esac
  test "$FINAL_SYNC_OUTCOME" = success
  test "$WORKFLOW_CANCELLED" = false
  case "$KORA_SCAFFOLD_OS" in
    ubuntu-24.04|macos-15) ;;
    *) exit 1 ;;
  esac
  case "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_LANE" in
    macos-15:local-runtime|macos-15:local-runtime-2) test "$FRONTEND_OUTCOME" = skipped ;;
    *) test "$FRONTEND_OUTCOME" = success ;;
  esac
  if test "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_LANE" = macos-15:storage; then
    test "${FRONTEND_PREPARATION_OUTCOME:-}" = success
  else
    test "${FRONTEND_PREPARATION_OUTCOME-skipped}" = skipped
  fi
  if [[ $KORA_SCAFFOLD_LANE == local-runtime-launch-[345] ]]; then
    test "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_PYTHON" = macos-15:3.11.17
  fi
  if [[ $KORA_SCAFFOLD_LANE == local-runtime-2 ]]; then
    case "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_PYTHON" in
      ubuntu-24.04:3.11.17|ubuntu-24.04:3.15.0|macos-15:3.11.17) ;;
      *) exit 1 ;;
    esac
  fi
  case "$KORA_SCAFFOLD_LANE" in
    local-runtime-launch-[12345]) test "$PI_SDK_STAGE_OUTCOME" = success ;;
    *) test "$PI_SDK_STAGE_OUTCOME" = skipped ;;
  esac
  case "$KORA_SCAFFOLD_LANE" in
    static-checks) test "$DISTRIBUTIONS_OUTCOME" = success ;;
    *) test "$DISTRIBUTIONS_OUTCOME" = skipped ;;
  esac
  if [[ $KORA_SCAFFOLD_LANE == general-24 || $KORA_SCAFFOLD_LANE == storage-installed-2 ]]; then
    test "$KORA_SCAFFOLD_OS:$KORA_SCAFFOLD_PYTHON" = ubuntu-24.04:3.11.17
  fi
  case "$KORA_SCAFFOLD_LANE" in
    general-[1-9]|general-1[0-9]|general-2[0-4]|storage|storage-installed-2|local-runtime-launch-[12345])
      require_test_lane
      test "$PREPARATION_OUTCOME" = skipped
      test "$TEARDOWN_OUTCOME" = skipped
      ;;
    local-runtime|local-runtime-2)
      require_test_lane
      test "$PREPARATION_OUTCOME" = success
      test "$TEARDOWN_OUTCOME" = success
      ;;
    static-checks)
      test "$STATIC_OUTCOME" = success
      if [[ $KORA_SCAFFOLD_OS == macos-15 || $KORA_SCAFFOLD_OS:${KORA_SCAFFOLD_PYTHON:-} == ubuntu-24.04:3.11.17 ]]; then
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

require_scaffold_evidence() {
  test "$SCOPE_RESULT" = success
  test "$SCOPE_VERIFIED" = true
  test "$WORKFLOW_CANCELLED" = false
  if test "$FULL_SCOPE" = false; then
    test "$PLAN_RESULT" = skipped
    test "$LANES_RESULT" = skipped
    test "$MACOS_STORAGE_PREPARATION_RESULT" = skipped
    test "$MACOS_LANES_RESULT" = skipped
    test -z "$MACOS_OFFLINE_BUILD"
    test "$MACOS_GENERAL_LANES_RESULT" = skipped
    test "$DEPENDENCIES_OUTCOME" = skipped
    test "$DOWNLOAD_OUTCOME" = skipped
    test "$VERIFICATION_OUTCOME" = skipped
    printf 'verified=true\n' >> "$GITHUB_OUTPUT"
    exit 0
  fi
  test "$FULL_SCOPE" = true
  test "$PLAN_RESULT" = success
  test "$LANES_RESULT" = success
  test "$MACOS_STORAGE_PREPARATION_RESULT" = success
  test "$MACOS_LANES_RESULT" = success
  if test "$MACOS_OFFLINE_BUILD" != \
    "$KORA_SCAFFOLD_RUN:$KORA_SCAFFOLD_ATTEMPT:$KORA_WORKFLOW_REVISION:$KORA_REQUESTED_REVISION"; then
    printf '::error::macOS offline build evidence does not match this CI run, attempt and revision.\n'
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
  launcher-inputs:0) require_launcher_inputs ;;
  scaffold-evidence:0) require_scaffold_evidence ;;
  cel-measurements:0) require_cel_measurements ;;
  browser:0) require_browser_checks ;;
  *) exit 1 ;;
esac
