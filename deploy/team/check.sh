#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
unset COMPOSE_REMOVE_ORPHANS COMPOSE_ENV_FILES
export COMPOSE_DISABLE_ENV_FILE=1
TEST_STORE=$(openssl rand -hex 16)
TEST_DATABASE_PASSWORD=$(openssl rand -hex 24)
TEST_ACCESS=$(openssl rand -hex 8)
TEST_SECRET=$(openssl rand -hex 24)
export TEST_STORE TEST_DATABASE_PASSWORD TEST_ACCESS TEST_SECRET
project="kora-check-$TEST_STORE"

team_compose() {
    docker compose --env-file /dev/null --project-name "$project" -f compose.yaml "$@"
}

cleanup_team_check() {
    team_compose down --volumes --rmi local
    local filter="label=com.docker.compose.project=$project"
    local containers volumes networks
    containers=$(docker ps -aq --filter "$filter")
    volumes=$(docker volume ls -q --filter "$filter")
    networks=$(docker network ls -q --filter "$filter")
    [[ -z $containers && -z $volumes && -z $networks ]]
}

run_team_phase() {
    team_compose run --rm --no-deps -T check "tests/team_authorization/compose.py::test_$1"
}

printf 'Isolated team check %s\n' "$project"
team_compose config --quiet
trap cleanup_team_check EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
team_compose build check
team_compose up -d --wait --wait-timeout 90 postgres objects
team_compose run --rm --no-deps -T bucket
run_team_phase publish
team_compose down
team_compose up -d --wait --wait-timeout 90 postgres
run_team_phase unavailable
team_compose up -d --wait --wait-timeout 90 objects
run_team_phase reopen
