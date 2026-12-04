from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Appeal:
    id: int
    user_id: int
    text: str
    status: int
    answer: str | None
    created_at: str
    answered_at: str | None
    workflow_status: str
    updated_at: str | None
    closed_at: str | None
    category: str
    rating: int | None = None


@dataclass(frozen=True, slots=True)
class AppealMessage:
    id: int
    appeal_id: int
    sender_id: int
    sender_role: str
    text: str
    created_at: str
    content_type: str
    file_id: str | None
    file_name: str | None


@dataclass(frozen=True, slots=True)
class BroadcastRecord:
    id: int
    admin_id: int
    kind: str
    audience: str
    text: str
    button_text: str | None
    button_url: str | None
    status: str
    total_recipients: int
    sent_count: int
    unavailable_count: int
    failed_count: int
    created_at: str
    updated_at: str
    finished_at: str | None

    @property
    def remaining_count(self) -> int:
        return max(0, self.total_recipients - self.sent_count - self.unavailable_count - self.failed_count)
