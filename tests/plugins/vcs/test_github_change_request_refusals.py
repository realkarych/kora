import asyncio
import json
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import pytest

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, context_for, utc_now
from kora.conformance.github import (
    ChangeRequestCounts,
    ChangeRequestExercise,
    call_context,
)
from kora.observability import Level, LoggingSettings
from kora.plugins.vcs.git import GitVcs, create_provider
from kora.plugins.vcs.git.github_model import GitHubConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.secret_value import SecretScope
from kora.protocols.vcs import (
    ChangeRequestIdentity,
    ChangeRequestResult,
    ChangeRequestSearch,
)
from tests.fixtures.provider_tooling.src.kora_tooling_fixture.github_exercises import (
    exercise_for,
)
from tests.support.configured_conformance import vcs_configuration
from tests.support.github_host import (
    BASE_BRANCH,
    CREDENTIAL_MARKER,
    HEAD_BRANCH,
    HOST_TEXT_MARKER,
    NUMBER,
    ChangeRequestCase,
    GitHubState,
    github_host,
    host_configuration,
    published_git,
)
from tests.support.https_fixture import create_authority


@dataclass(frozen=True)
class Exercise:
    provider: GitVcs
    context: ProtocolContext
    case: ChangeRequestExercise
    server: GitHubState
    capture: Capture

    async def lookup(self, *, historical: bool = False) -> ChangeRequestResult:
        call = self.case.recovery if historical else self.case.precreate
        mode = "historical" if historical else "precreate"
        return await self.provider.lookup_change_request(
            ChangeRequestSearch(call, mode), call_context(self.context, call)
        )

    async def dispatch(self) -> ChangeRequestResult:
        request = self.case.dispatch
        return await self.provider.create_change_request(
            request, call_context(self.context, request.call)
        )


@contextmanager
def exercise(root: Path, scenario: ChangeRequestCase) -> Generator[Exercise]:
    tls = root / "tls"
    tls.mkdir(mode=0o700)
    authority = create_authority(tls)
    published = published_git(root)
    state = GitHubState(published)
    settings = LoggingSettings(component_levels={CONFORMANCE_COMPONENT: Level.DEBUG})
    with (
        github_host(state, tls / "server.pem") as host,
        captured(
            CONFORMANCE_COMPONENT, settings, "test-github-refusal", utc_now
        ) as log,
        ExitStack() as scopes,
    ):
        binding = host_configuration(host.origin, authority.bundle)
        configuration = vcs_configuration(root)
        remotes = configuration["remotes"]
        assert isinstance(remotes, dict)
        configuration["remotes"] = {"local": remotes["local"]}
        configuration["change_requests"] = binding
        provider = create_provider(configuration)
        context = context_for(log)

        def counts() -> ChangeRequestCounts:
            return ChangeRequestCounts(*state.cases[scenario].counts())

        def scope() -> SecretScope:
            registered = SecretScope(log.diagnostics)
            scopes.callback(registered.release)
            return registered

        case = exercise_for(
            context,
            GitHubConfiguration.model_validate(binding),
            published.head,
            published.base,
            scenario.value,
            counts,
            scope,
        )
        yield Exercise(provider, context, case, state, log)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "outcome", "count"),
    [
        (ChangeRequestCase.MULTIPLE, "conflict", 2),
        (ChangeRequestCase.MALFORMED, "unresolved", 0),
        (ChangeRequestCase.MALFORMED_MERGE_TIME, "conflict", 1),
        (ChangeRequestCase.INCOMPLETE, "unresolved", 1),
        (ChangeRequestCase.MALFORMED_LINK, "unresolved", 1),
        (ChangeRequestCase.DUPLICATE_LINK, "unresolved", 1),
        (ChangeRequestCase.OTHER_REPOSITORY, "unresolved", 0),
    ],
)
async def test_github_precreate_refuses_search_without_authorizing_a_post(
    tmp_path: Path, scenario: ChangeRequestCase, outcome: str, count: int
) -> None:
    with exercise(tmp_path, scenario) as test:
        repository_id = test.case.expected.identity.repository_id
        expected_ids = tuple(
            ChangeRequestIdentity(repository_id, NUMBER + index)
            for index in range(count)
        )

        observed = await test.lookup()

        assert observed.outcome == outcome
        assert observed.fact is None
        assert not observed.acknowledged_create
        assert observed.identities == expected_ids
        assert test.case.counts() == ChangeRequestCounts(0, count)
        assert test.server.posts == 0
        assert test.server.cases[scenario].list_reads == int(
            scenario is not ChangeRequestCase.OTHER_REPOSITORY
        )


@pytest.mark.asyncio
async def test_github_create_refuses_rebound_repository_before_post(
    tmp_path: Path,
) -> None:
    scenario = ChangeRequestCase.OTHER_REPOSITORY_AT_DISPATCH
    with exercise(tmp_path, scenario) as test:
        assert await test.lookup() == ChangeRequestResult("absent")

        observed = await test.dispatch()

        assert observed == ChangeRequestResult("unresolved")
        assert test.case.counts() == ChangeRequestCounts(0, 0)
        assert test.server.posts == 0
        assert test.server.cases[scenario].repository_reads == ["precreate", "dispatch"]


@pytest.mark.asyncio
async def test_github_merged_request_keeps_original_opener(tmp_path: Path) -> None:
    with exercise(tmp_path, ChangeRequestCase.MERGED) as test:
        expected = test.case.expected

        observed = await test.lookup()
        historical = await test.lookup(historical=True)

        assert expected.state == "merged"
        assert expected.opener != test.case.recovery.grant.issued.principal
        assert (
            observed
            == historical
            == ChangeRequestResult("observed", (expected.identity,), expected)
        )
        assert test.case.counts() == ChangeRequestCounts(0, 1)
        assert test.server.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        ChangeRequestCase.MOVED_HEAD,
        ChangeRequestCase.MOVED_BASE,
        ChangeRequestCase.OTHER_OPENER,
        ChangeRequestCase.ECHO,
        ChangeRequestCase.DRAFT_IGNORED,
        ChangeRequestCase.DRAFT_MISSING,
    ],
)
async def test_github_create_preserves_effect_when_enrichment_is_refused(
    tmp_path: Path, scenario: ChangeRequestCase
) -> None:
    with exercise(tmp_path, scenario) as test:
        assert await test.lookup() == ChangeRequestResult("absent")

        observed = await test.dispatch()

        assert observed == ChangeRequestResult(
            "conflict", (test.case.expected.identity,), acknowledged_create=True
        )
        assert test.case.counts() == ChangeRequestCounts(1, 1)
        assert test.server.posts == 1
        published = test.server.published
        record = test.server.cases[scenario].records[0]
        assert published.revision(HEAD_BRANCH) == published.head
        assert published.revision(BASE_BRANCH) == published.base
        expected_head = (
            published.alternate
            if scenario is ChangeRequestCase.MOVED_HEAD
            else published.head
        )
        expected_base = (
            published.alternate
            if scenario is ChangeRequestCase.MOVED_BASE
            else published.base
        )
        assert (record.head, record.base) == (expected_head, expected_base)
        records = test.capture.finish()
        assert [
            (record.get("operation"), record.get("outcome"))
            for record in records
            if record.get("event") == "vcs.git.change_request"
        ] == [("lookup", "absent"), ("create", "conflict")]
        assert CREDENTIAL_MARKER not in (repr(observed) + json.dumps(records))
        assert HOST_TEXT_MARKER not in json.dumps(records)


@pytest.mark.asyncio
async def test_github_generic_create_refusal_stays_unresolved(
    tmp_path: Path,
) -> None:
    with exercise(tmp_path, ChangeRequestCase.REFUSED) as test:
        assert await test.lookup() == ChangeRequestResult("absent")

        created = await test.dispatch()
        observed = await test.lookup(historical=True)

        assert created == observed == ChangeRequestResult("unresolved")
        assert test.case.counts() == ChangeRequestCounts(1, 0)
        assert test.server.posts == 1


@pytest.mark.asyncio
async def test_github_same_app_competing_effect_carries_observation_only(
    tmp_path: Path,
) -> None:
    with exercise(tmp_path, ChangeRequestCase.COMPETING_WRITER) as test:
        assert await test.lookup() == ChangeRequestResult("absent")

        lost, _ = await asyncio.gather(
            test.dispatch(),
            asyncio.to_thread(test.server.create_from_competing_dispatch),
        )
        recovered = await test.lookup(historical=True)

        assert lost == ChangeRequestResult("unresolved")
        assert recovered == ChangeRequestResult(
            "observed", (test.case.expected.identity,), test.case.expected
        )
        assert test.case.counts() == ChangeRequestCounts(1, 1)
        assert test.server.posts == test.server.competing_posts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_draft"),
    [
        (ChangeRequestCase.CREATE, True),
        (ChangeRequestCase.CREATE_READY, False),
    ],
)
async def test_github_create_sends_and_verifies_draft_flag(
    tmp_path: Path, scenario: ChangeRequestCase, expected_draft: bool
) -> None:
    with exercise(tmp_path, scenario) as test:
        assert await test.lookup() == ChangeRequestResult("absent")
        assert test.case.dispatch.draft is expected_draft

        created = await test.dispatch()
        recovered = await test.lookup(historical=True)

        expected = test.case.expected
        assert expected.draft is expected_draft
        assert created == ChangeRequestResult(
            "created", (expected.identity,), expected, acknowledged_create=True
        )
        assert recovered == ChangeRequestResult(
            "observed", (expected.identity,), expected
        )
        assert test.server.cases[scenario].posted_drafts == [expected_draft]
        assert test.server.cases[scenario].records[0].draft is expected_draft


@pytest.mark.asyncio
async def test_github_create_ready_rejects_host_returning_draft(
    tmp_path: Path,
) -> None:
    scenario = ChangeRequestCase.DRAFT_IGNORED
    with exercise(tmp_path, scenario) as test:
        ready_request = replace(test.case.dispatch, draft=False)
        assert await test.lookup() == ChangeRequestResult("absent")

        observed = await test.provider.create_change_request(
            ready_request, call_context(test.context, ready_request.call)
        )

        assert observed == ChangeRequestResult(
            "conflict", (test.case.expected.identity,), acknowledged_create=True
        )
        assert test.server.cases[scenario].posted_drafts == [False]
        assert test.server.cases[scenario].records[0].draft is True


@pytest.mark.asyncio
async def test_github_response_loss_recovery_preserves_draft_state(
    tmp_path: Path,
) -> None:
    scenario = ChangeRequestCase.RESPONSE_LOSS
    with exercise(tmp_path, scenario) as test:
        assert await test.lookup() == ChangeRequestResult("absent")
        assert test.case.dispatch.draft is True

        lost = await test.dispatch()
        recovered = await test.lookup(historical=True)

        expected = test.case.expected
        assert expected.draft is True
        assert lost == ChangeRequestResult("unresolved")
        assert recovered == ChangeRequestResult(
            "observed", (expected.identity,), expected
        )
        assert recovered.fact is not None
        assert recovered.fact.draft is True
        assert test.server.cases[scenario].posted_drafts == [True]
        assert test.case.counts() == ChangeRequestCounts(1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_draft", [1, 0, "true", None])
async def test_github_create_refuses_non_bool_draft_before_network(
    tmp_path: Path, bad_draft: object
) -> None:
    with exercise(tmp_path, ChangeRequestCase.CREATE) as test:
        invalid = replace(test.case.dispatch, draft=cast("bool", bad_draft))

        with pytest.raises(KoraProtocolError) as raised:
            await test.provider.create_change_request(
                invalid, call_context(test.context, invalid.call)
            )

        assert raised.value.code == "vcs_request_invalid"
        assert test.server.posts == 0
        assert ChangeRequestCase.CREATE not in test.server.cases
