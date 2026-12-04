"""Hands-free listening: the microphone stays open, and the order is only touched on purpose."""

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState, NoteKind, NoteSource
from teva_delivery.domain.ports import ProposedAction, Transcript
from teva_delivery.persistence.models import Note, Utterance
from teva_delivery.services.container import Services
from teva_delivery.services.views import FulfillmentView, VoiceResult

from ..fakes import ScriptedInterpreter
from ..support import DANA, NO_CREDENTIALS, YOSSI, act, pack_everything

counter = iter(range(100_000, 199_999))


@pytest.fixture
def opened(services: Services) -> tuple[Services, FulfillmentView]:
    """The consolidation order: סרום שפע, סרום ויטמין C כתום and two שמן ארגן."""
    services.sync.run()
    view = services.work.next(DANA).fulfillment
    assert view is not None
    return services, view


def overhear(
    services: Services,
    view: FulfillmentView | None,
    text: str,
    *,
    utterance: str | None = None,
    confidence: float | None = 0.9,
) -> VoiceResult:
    return services.voice.text(
        DANA,
        view.id if view else None,
        text,
        utterance_id=utterance or f"hf-{next(counter)}",
        confidence=confidence,
        credentials=NO_CREDENTIALS,
        hands_free=True,
    )


def confirmed(result: VoiceResult, title_start: str) -> int:
    assert result.fulfillment is not None
    return next(
        line.confirmed for line in result.fulfillment.lines if line.title.startswith(title_start)
    )


def stored(services: Services) -> list[Utterance]:
    with services.context.db.session() as session:
        return list(session.scalars(select(Utterance).order_by(Utterance.created_at)))


def test_a_product_named_in_passing_is_packed(opened: tuple[Services, FulfillmentView]) -> None:
    services, view = opened
    result = overhear(services, view, "הנה סרום שפע")
    assert result.outcome == "executed" and result.interpreter == "rules"
    assert confirmed(result, "סרום שפע") == 1
    # What is read aloud is short: the product and what is left of it.
    assert result.speech == "סרום שפע לשיער 50 מ״ל"
    assert "אישרתי" not in result.speech


def test_the_spoken_confirmation_says_what_is_left(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    first = overhear(services, view, "שמן ארגן")
    assert first.speech.endswith(", עוד 1") and "אישרתי" not in first.speech
    second = overhear(services, view, "שמן ארגן", utterance="hf-second-00001")
    assert second.outcome == "duplicate"


def test_the_last_product_says_everything_is_done(
    opened: tuple[Services, FulfillmentView], clock: ManualClock
) -> None:
    services, view = opened
    for text in ("סרום שפע", "סרום ויטמין כתום", "שמן ארגן", "שמן ארגן", "עשיתי את ההערה"):
        result = overhear(services, view, text)
        clock.advance(10)
    assert result.outcome == "executed"
    assert result.speech == "ההוראה אושרה. הכול אושר"


def test_chatter_changes_nothing_and_is_not_kept(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    secret = "הלקוחה מרחוב הרצל ביקשה שנתקשר אליה מחר בבוקר"
    result = overhear(services, view, secret)
    assert result.outcome == "ignored" and result.speech == ""
    # The packer's own screen may show what was heard; the database never holds it.
    assert result.transcript == secret
    rows = stored(services)
    assert [(row.outcome, row.transcript, row.normalized) for row in rows] == [("ignored", "", "")]
    assert secret not in str(rows[0].response)
    assert services.work.show(DANA, view.id).progress.units_confirmed == 0


def test_what_was_acted_on_is_kept(opened: tuple[Services, FulfillmentView]) -> None:
    services, view = opened
    overhear(services, view, "הנה סרום שפע")
    [row] = stored(services)
    assert (row.outcome, row.transcript) == ("executed", "הנה סרום שפע")


def test_a_replayed_utterance_is_not_run_twice(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    first = overhear(services, view, "סרום שפע", utterance="hf-replay-0001")
    again = overhear(services, view, "סרום שפע", utterance="hf-replay-0001")
    assert first.outcome == again.outcome == "executed"
    assert services.work.show(DANA, view.id).lines[0].confirmed == 1


def test_an_unclear_recognition_is_dropped_not_asked_again(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    # Pressed for, 0.5 is clear enough (the floor is 0.45); overheard, it is not (0.6).
    pressed = services.voice.text(
        DANA,
        view.id,
        "שמתי סרום שפע",
        utterance_id="hf-pressed-0001",
        confidence=0.5,
        credentials=NO_CREDENTIALS,
    )
    assert pressed.outcome == "executed"
    heard = overhear(services, view, "סבון ורד", confidence=0.5)
    assert heard.outcome == "ignored" and heard.speech == ""
    noise = overhear(services, view, "סרום ויטמין כתום", confidence=0.2)
    assert (noise.outcome, noise.speech) == ("ignored", "")
    assert services.work.show(DANA, view.id).progress.units_confirmed == 1


def test_nothing_is_done_without_an_open_order(services: Services) -> None:
    services.sync.run()
    result = overhear(services, None, "סרום שפע")
    assert (result.outcome, result.speech) == ("ignored", "")


def test_the_next_order_is_opened_when_none_is_open(services: Services) -> None:
    services.sync.run()
    result = overhear(services, None, "עבור להזמנה הבאה")
    assert result.outcome == "executed"
    assert result.navigated_to is not None
    assert result.fulfillment is not None and result.fulfillment.id == result.navigated_to
    assert result.speech.startswith("הזמנה")


def test_the_order_is_completed_by_voice_once_everything_is_marked(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    pack_everything(services, DANA, view)
    result = overhear(services, view, "סיימתי את ההזמנה")
    assert result.outcome == "executed" and result.interpreter == "rules"
    assert [(item.action, item.ok) for item in result.results] == [(Action.COMPLETE_ORDER, True)]
    assert result.speech.startswith("ההזמנה נארזה")
    assert services.work.show(DANA, view.id).state == FulfillmentState.PACKED
    # Then on to the next one, with no hand on the screen.
    after = overhear(services, result.fulfillment, "עבור להזמנה הבאה")
    assert after.outcome == "executed" and after.navigated_to not in (None, view.id)
    # What was acted on is kept like any other command.
    assert [row.transcript for row in stored(services)] == ["סיימתי את ההזמנה", "עבור להזמנה הבאה"]


def test_completing_is_refused_with_what_is_left(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    overhear(services, view, "סרום שפע")
    result = overhear(services, view, "סיימתי את ההזמנה")
    assert result.outcome == "failed"
    [refusal] = result.results
    assert (refusal.action, refusal.code) == (Action.COMPLETE_ORDER, "incomplete_order")
    assert "נשאר:" in result.speech and "סרום ויטמין" in result.speech
    assert services.work.show(DANA, view.id).state == FulfillmentState.PACKING


def test_a_bare_finished_is_not_completing_the_order(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    pack_everything(services, DANA, view)
    for text in ("סיימתי", "גמרנו", "ההזמנה מוכנה", "סיימתי את הקפה"):
        result = overhear(services, view, text)
        assert (result.outcome, result.speech, result.results) == ("ignored", "", [])
    assert services.work.show(DANA, view.id).state == FulfillmentState.PACKING


def test_the_next_order_is_refused_until_everything_is_marked(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    result = overhear(services, view, "עבור להזמנה הבאה")
    assert result.outcome == "failed" and result.navigated_to is None
    [refusal] = result.results
    assert (refusal.action, refusal.code) == (Action.NEXT_ORDER, "order_not_finished")
    # The packer hears what is left, not just that it was refused.
    assert "נשאר:" in result.speech and "סרום שפע" in result.speech
    assert services.work.show(DANA, view.id).progress.units_confirmed == 0
    # A refused request is a request: it is kept like any other that was acted on.
    assert stored(services)[-1].transcript == "עבור להזמנה הבאה"


def test_the_next_order_is_refused_until_the_order_is_completed(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    pack_everything(services, DANA, view)
    result = overhear(services, view, "עבור להזמנה הבאה")
    assert result.outcome == "failed" and result.navigated_to is None
    assert [item.code for item in result.results] == ["order_not_completed"]
    assert "סיימו את ההזמנה" in result.speech
    assert services.work.show(DANA, view.id).state == FulfillmentState.PACKING


def test_the_next_order_follows_a_completed_one(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    result = overhear(services, view, "עבור להזמנה הבאה")
    assert result.outcome == "executed"
    assert result.navigated_to is not None and result.navigated_to != view.id
    assert services.work.show(DANA, result.navigated_to).state == FulfillmentState.PACKING


def test_on_a_packed_order_nothing_but_the_next_order_is_heard(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    # The products of the order are no business of a microphone once it is packed.
    for text in ("סרום שפע", "שמתי סרום שפע", "תבטל את האחרון", "עשיתי את ההערה"):
        result = overhear(services, view, text)
        assert (result.outcome, result.speech, result.results) == ("ignored", "", [])
    assert all(row.transcript == "" for row in stored(services) if row.outcome == "ignored")


def test_another_packers_order_is_not_listened_to(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    result = services.voice.text(
        YOSSI,
        view.id,
        "סרום שפע",
        utterance_id=f"hf-{next(counter)}",
        confidence=0.9,
        credentials=NO_CREDENTIALS,
        hands_free=True,
    )
    assert result.outcome == "ignored"
    assert services.work.show(DANA, view.id).progress.units_confirmed == 0


def test_the_ai_is_never_asked_about_what_was_only_overheard(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    oil = next(line for line in view.lines if line.title.startswith("שמן ארגן"))
    interpreter = ScriptedInterpreter(ProposedAction("confirm_product", product_id=oil.id))
    services.context.providers.interpreter = interpreter
    result = overhear(services, view, "שמתי את הבקבוק הזהוב")
    assert interpreter.asked == []
    assert result.outcome == "ignored"
    assert services.work.show(DANA, view.id).progress.units_confirmed == 0


@pytest.mark.parametrize(
    "text",
    ["סיימתי", "תחזור להזמנה הקודמת", "חסר לנו שמן ארגן", "תדפיס מדבקה", "עזרה"],
)
def test_only_packing_is_done_without_being_asked(
    opened: tuple[Services, FulfillmentView], text: str
) -> None:
    services, view = opened
    result = overhear(services, view, text)
    assert result.outcome == "ignored" and not result.results
    current = services.work.show(DANA, view.id)
    assert current.progress.units_confirmed == 0 and current.progress.lines_missing == 0


def test_a_name_two_products_share_is_asked_about_and_answered(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened
    question = overhear(services, view, "שמתי סרום")
    assert question.outcome == "clarify" and "?" in question.speech
    answer = overhear(services, view, "הכתום")
    assert answer.outcome == "executed"
    assert confirmed(answer, "סרום ויטמין") == 1 and confirmed(answer, "סרום שפע") == 0


def test_a_packed_product_is_no_longer_ambiguous(
    opened: tuple[Services, FulfillmentView], clock: ManualClock
) -> None:
    services, view = opened
    overhear(services, view, "סרום ויטמין כתום")
    clock.advance(10)
    result = overhear(services, view, "שמתי סרום")
    assert result.outcome == "executed"
    assert confirmed(result, "סרום שפע") == 1


def test_a_packed_product_named_again_is_reported_quietly(
    opened: tuple[Services, FulfillmentView], clock: ManualClock
) -> None:
    services, view = opened
    overhear(services, view, "סרום שפע")
    clock.advance(10)
    result = overhear(services, view, "סרום שפע לשיער")
    assert result.outcome == "failed"
    assert [item.code for item in result.results] == ["line_already_confirmed"]
    assert confirmed(result, "סרום שפע") == 1


def test_a_mistake_is_taken_back_by_voice(
    opened: tuple[Services, FulfillmentView], clock: ManualClock
) -> None:
    services, view = opened
    overhear(services, view, "סרום שפע")
    clock.advance(10)
    result = overhear(services, view, "תבטל את סרום שפע")
    assert result.outcome == "executed" and result.speech == "בוטל"
    assert confirmed(result, "סרום שפע") == 0


def test_a_packing_note_needs_a_verb(opened: tuple[Services, FulfillmentView]) -> None:
    services, view = opened
    said = overhear(services, view, "לצרף את ההזמנה הקודמת של הלקוח")
    assert said.outcome == "ignored"
    assert services.work.show(DANA, view.id).progress.notes_open == 1
    done = overhear(services, view, "ביצעתי")
    assert done.outcome == "executed" and done.speech == "ההוראה אושרה"
    assert services.work.show(DANA, view.id).progress.notes_open == 0


def test_vague_confirmation_asks_which_open_packing_note(
    opened: tuple[Services, FulfillmentView],
    clock: ManualClock,
) -> None:
    services, view = opened
    with services.context.db.session(write=True) as session:
        session.add(
            Note(
                fulfillment_id=view.id,
                source=NoteSource.WAREHOUSE,
                kind=NoteKind.PACKING,
                store_key="warehouse:extra",
                position=99,
                text="לצרף ברכה ליום הולדת",
            )
        )
    question = overhear(services, view, "ביצעתי")
    assert question.outcome == "clarify" and "לצרף ברכה ליום הולדת" in question.speech
    assert question.fulfillment is not None and question.fulfillment.clarification is not None
    assert question.fulfillment.clarification.candidates == []
    assert services.work.show(DANA, view.id).progress.notes_open == 2
    answer = overhear(services, view, "השנייה")
    assert answer.outcome == "executed" and answer.fulfillment is not None
    assert [note.text for note in answer.fulfillment.notes if note.confirmed] == [
        "לצרף ברכה ליום הולדת"
    ]
    clock.advance(10)
    done = overhear(services, view, "בוצע")
    assert done.outcome == "executed" and done.fulfillment is not None
    assert done.fulfillment.progress.notes_open == 0


def test_hands_free_audio_is_recognised_then_read_the_same_way(
    opened: tuple[Services, FulfillmentView],
) -> None:
    services, view = opened

    class Heard:
        def __init__(self, text: str, confidence: float) -> None:
            self.text, self.confidence = text, confidence

        def transcribe(self, audio: bytes, content_type: str) -> Transcript:
            return Transcript(text=self.text, confidence=self.confidence)

    services.context.providers.transcriber = Heard("סרום שפע", 0.9)
    result = services.voice.audio(
        DANA,
        view.id,
        b"audio",
        "audio/wav",
        utterance_id="hf-audio-0001",
        credentials=NO_CREDENTIALS,
        hands_free=True,
    )
    assert result.outcome == "executed" and confirmed(result, "סרום שפע") == 1
    services.context.providers.transcriber = Heard("מה נשמע", 0.9)
    quiet = services.voice.audio(
        DANA,
        view.id,
        b"audio",
        "audio/wav",
        utterance_id="hf-audio-0002",
        credentials=NO_CREDENTIALS,
        hands_free=True,
    )
    assert quiet.outcome == "ignored"
    assert [row.transcript for row in stored(services)] == ["סרום שפע", ""]
