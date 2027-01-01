from datetime import UTC, datetime

from kora.cli.action_status import format_actions
from kora.models.action_status import ExternalActionPage, PublicationAction

NOW = datetime(2026, 12, 16, 9, 0, 0, 123456, tzinfo=UTC)
RUN_ID = "run_" + "1" * 26


def _issue(
    slot: str,
    *,
    status: str = "created",
    publication_status: str = "published",
    notification_status: str = "none",
    notification_detail: str | None = None,
    deduplicated: bool = False,
    reason: str | None = None,
) -> PublicationAction:
    confirmed = status in ("created", "reconciled")
    return PublicationAction.model_validate(
        {
            "action_kind": "github_issue",
            "destination": "github_issue:project",
            "approval_id": None,
            "personal_direct": True,
            "node_instance_id": "node_0" + slot * 25,
            "step": f"publish_{slot}",
            "bound_commit_sha": None,
            "observed_head_sha": None,
            "artifact_digest": "b" * 64,
            "intent_digest": "c" * 64,
            "status": status,
            "confirmed_draft": None,
            "external_id": "42" if confirmed else None,
            "number": 18 if confirmed else None,
            "url": (
                "https://github.com/example/project/issues/18" if confirmed else None
            ),
            "observed_at": NOW,
            "dedup_key": "project:issue/18" if deduplicated else None,
            "deduplicated": deduplicated,
            "dry_run": False,
            "reason": reason,
            "publication_status": publication_status,
            "notification_status": notification_status,
            "notification_detail": notification_detail,
        }
    )


def test_format_actions_uses_status_authority_deduplicates_and_keeps_wire_json() -> (
    None
):
    delivered = "GitHub confirmed the mention comment. Recipient delivery is unknown."
    failed_confirmed = (
        "GitHub did not confirm the comment. Publication remains confirmed."
    )
    page = ExternalActionPage(
        run_id=RUN_ID,
        items=(
            _issue("1", notification_status="none"),
            _issue(
                "2",
                notification_status="pending",
                notification_detail="GitHub mention comment queued.",
            ),
            _issue("3", notification_status="requested"),
            _issue("4", notification_status="delivered", notification_detail=None),
            _issue("5", notification_status="delivered", notification_detail=delivered),
            _issue("6", notification_status="delivered", notification_detail="📬"),
            _issue(
                "7",
                status="refused",
                publication_status="failed",
                notification_status="failed",
                notification_detail=failed_confirmed,
                reason="label_not_found",
            ),
            _issue(
                "8",
                status="reconciled",
                publication_status="reused",
                deduplicated=True,
            ),
        ),
        observed_at=NOW,
        next_cursor=None,
    )

    text = format_actions(page)
    wire = page.model_dump(mode="json")

    assert "Notification " not in text
    assert text.count(f"  {delivered}") == 3
    assert "  Mention detail 📬" in text
    assert "  GitHub mention comment queued." in text
    assert "  GitHub mention comment requested." in text
    assert "  GitHub did not confirm the mention comment." in text
    assert failed_confirmed not in text
    assert "  Publication reused" in text
    assert wire["items"][3]["notification_status"] == "delivered"
    assert wire["items"][5]["notification_detail"] == "📬"
    assert wire["items"][7]["publication_status"] == "reused"
