"""Hands-free parsing: what an open microphone may act on, and what it must leave alone."""

import pytest

from teva_delivery.domain.enums import Action
from teva_delivery.domain.hebrew.commands import Clarification, OrderContext
from teva_delivery.domain.hebrew.hands_free import MAX_WORDS, parse_hands_free
from teva_delivery.domain.hebrew.matcher import Target

LINES = (
    Target.build(1, "line", "סרום שפע לשיער 50 מ״ל", ["סרום שפע לשיער 50 מ״ל"]),
    Target.build(2, "line", "סבון זית טבעי", ["סבון זית טבעי"]),
    Target.build(3, "line", "משחת שיניים מנטה", ["משחת שיניים מנטה"]),
    Target.build(4, "line", "סרום ויטמין C כתום", ["סרום ויטמין C כתום", "הסרום הכתום"]),
    Target.build(5, "line", "תה צמחים מרגיע", ["תה צמחים מרגיע"]),
)
NOTES = (Target.for_note(10, "הוראת אריזה", "לעטוף באריזת מתנה"),)
ALL_OPEN = OrderContext(LINES, NOTES, open_lines=frozenset({1, 2, 3, 4, 5}))


def commands(transcript: str, context: OrderContext = ALL_OPEN) -> list[tuple[Action, int | None]]:
    result = parse_hands_free(transcript, context)
    return [(command.action, command.target_id) for command in result.commands]


@pytest.mark.parametrize(
    ("transcript", "target"),
    [
        ("סרום שפע", 1),
        ("סבון זית", 2),
        ("תה צמחים", 5),
        # Two of the three words, in the order the packer finds them on the shelf.
        ("צמחים מרגיע", 5),
        # A product named in passing, with no verb at all.
        ("אוקיי הנה משחת שיניים", 3),
        # A word the speech model hears a little off.
        ("תה צמחיים מרגיעה", 5),
        ("סירום שפע", 1),
        ("שף", 1),
        ("סרום שף", 1),
        ("זית", 2),
        ("שיניים", 3),
    ],
)
def test_a_product_named_on_its_own_is_picked_up(transcript: str, target: int) -> None:
    assert commands(transcript) == [(Action.CONFIRM_PRODUCT, target)]


def test_several_products_in_one_breath() -> None:
    assert commands("תה צמחים מרגיע ועוד סבון זית טבעי") == [
        (Action.CONFIRM_PRODUCT, 5),
        (Action.CONFIRM_PRODUCT, 2),
    ]


def test_a_quantity_is_read() -> None:
    result = parse_hands_free("שתי משחות שיניים", ALL_OPEN)
    assert [(c.target_id, c.quantity) for c in result.commands] == [(3, 2)]


def test_a_one_word_fragment_in_a_conversation_does_not_confirm_a_product() -> None:
    assert commands("קניתי היום סבון במכולת") == []


def test_a_shared_fragment_needs_clarification_without_a_verb() -> None:
    result = parse_hands_free("סרום", ALL_OPEN)
    assert [(command.target_id, command.candidates) for command in result.commands] == [
        (None, (1, 4))
    ]


def test_a_fragment_matches_past_the_first_words_of_a_long_title() -> None:
    title = "תערובת צמחים אורגנית לעור יבש עם שמן לבנדר ופריחת הדרים"
    line = Target.build(1, "line", title, [title])
    assert commands("פריחת הדרים", OrderContext((line,), ())) == [(Action.CONFIRM_PRODUCT, 1)]


def test_a_lost_final_sound_can_still_be_ambiguous() -> None:
    same_sound = Target.build(6, "line", "שף", ["שף"])
    result = parse_hands_free("שף", OrderContext((LINES[0], same_sound), ()))
    assert [(command.target_id, command.candidates) for command in result.commands] == [
        (None, (6, 1))
    ]


def test_a_verb_makes_a_short_name_a_request() -> None:
    assert commands("שמתי סבון") == [(Action.CONFIRM_PRODUCT, 2)]


def test_a_name_both_products_share_asks_which() -> None:
    result = parse_hands_free("שמתי סרום", ALL_OPEN)
    assert [command.candidates for command in result.commands] == [(1, 4)]


def test_a_product_that_is_packed_is_not_a_candidate() -> None:
    only_orange = OrderContext(LINES, NOTES, open_lines=frozenset({4, 5}))
    result = parse_hands_free("שמתי סרום", only_orange)
    assert [(c.target_id, c.candidates) for c in result.commands] == [(4, ())]


def test_a_product_that_is_packed_is_reported_not_repacked() -> None:
    context = OrderContext(LINES, NOTES, open_lines=frozenset({1, 3, 4, 5}))
    # The command is the same confirmation: the packing service refuses it ("already
    # confirmed") and the screen says so, which is how a third unit of two is noticed.
    assert commands("סבון זית טבעי", context) == [(Action.CONFIRM_PRODUCT, 2)]
    assert commands("סבון זית", OrderContext(LINES, NOTES, open_lines=frozenset())) == [
        (Action.CONFIRM_PRODUCT, 2)
    ]


@pytest.mark.parametrize(
    "transcript",
    [
        "איפה סבון זית?",
        "מה עם סבון זית",
        "כמה סבון זית יש",
        "אין לנו סבון זית",
        "לא שמתי סבון זית",
        "בלי סבון זית",
        "חסר סבון זית",
        "אופס",
        "טעות",
        "מה נשמע אחי, איך היה אתמול",
        "",
    ],
)
def test_questions_negations_and_chatter_are_left_alone(transcript: str) -> None:
    result = parse_hands_free(transcript, ALL_OPEN)
    assert not result.commands, result


def test_a_long_sentence_is_a_conversation() -> None:
    chatter = " ".join(["בוא נדבר על"] * (MAX_WORDS // 3) + ["סבון זית טבעי"])
    assert len(chatter.split()) > MAX_WORDS
    assert commands(chatter) == []


@pytest.mark.parametrize(
    "transcript",
    [
        "סיימתי",
        "גמרנו",
        "ההזמנה מוכנה",
        "תחזור להזמנה הקודמת",
        "תדפיס מדבקה",
        "שלוף לי מדבקה",
        "תדלג על ההזמנה כי הלקוח התקשר",
        "תשהה את ההזמנה",
        "חסר לנו סבון זית",
    ],
)
def test_only_packing_is_done_without_being_asked(transcript: str) -> None:
    result = parse_hands_free(transcript, ALL_OPEN)
    assert not result.commands, result


@pytest.mark.parametrize(
    "transcript",
    [
        "עבור להזמנה הבאה",
        "תעבור להזמנה הבאה",
        "תביא את ההזמנה הבאה",
        "תעבור לבאה",
        "הזמנה הבאה בבקשה",
        "ההזמנה הבאה",
        "עבור אל ההזמנה הבאה",
    ],
)
def test_the_next_order_is_taken_when_it_is_asked_for(transcript: str) -> None:
    result = parse_hands_free(transcript, ALL_OPEN)
    assert [command.action for command in result.commands] == [Action.NEXT_ORDER]


@pytest.mark.parametrize(
    "transcript",
    [
        # A word of the conversation, not a request.
        "הבאה",
        "הבא בתור",
        "ההזמנה הבאה של דנה מגיעה מחר בבוקר",
        "אל תעבור להזמנה הבאה",
        "אפשר לעבור להזמנה הבאה?",
        "מה ההזמנה הבאה",
    ],
)
def test_talk_about_the_next_order_is_left_alone(transcript: str) -> None:
    assert commands(transcript) == []


def test_the_next_order_is_heard_where_nothing_else_is() -> None:
    # A packed order, or none open: the parser knows no products, only the next order.
    nothing = OrderContext(lines=(), notes=())
    assert [c.action for c in parse_hands_free("עבור להזמנה הבאה", nothing).commands] == [
        Action.NEXT_ORDER
    ]
    for transcript in ("סרום שפע", "תבטל", "תבטל את האחרון", "עשיתי את ההערה"):
        assert not parse_hands_free(transcript, nothing).commands, transcript


@pytest.mark.parametrize(
    "transcript",
    ["סיימתי את ההזמנה", "סיימנו את ההזמנה", "גמרתי את ההזמנה הזאת", "תסגור את ההזמנה"],
)
def test_completing_the_order_is_taken_when_it_is_asked_for(transcript: str) -> None:
    result = parse_hands_free(transcript, ALL_OPEN)
    assert [command.action for command in result.commands] == [Action.COMPLETE_ORDER]


@pytest.mark.parametrize(
    "transcript",
    [
        # Said about anything.
        "סיימתי את הקפה",
        "ההזמנה מוכנה לאיסוף",
        "מתי סיימתי את ההזמנה?",
        "לא סיימתי את ההזמנה",
        "אל תסגור את ההזמנה",
        "דנה סיימה אתמול את ההזמנה של הלקוחה מרחוב הרצל",
    ],
)
def test_talk_about_finishing_is_left_alone(transcript: str) -> None:
    assert commands(transcript) == []


def test_a_packed_order_is_not_completed_again_by_the_room() -> None:
    nothing = OrderContext(lines=(), notes=())
    assert not parse_hands_free("סיימתי את ההזמנה", nothing).commands


def test_a_note_needs_a_verb() -> None:
    assert commands("לעטוף באריזת מתנה") == []
    assert commands("עטפתי באריזת מתנה") == [(Action.CONFIRM_ORDER_NOTE, 10)]
    assert commands("ביצעתי את ההערה") == [(Action.CONFIRM_ORDER_NOTE, None)]


@pytest.mark.parametrize("transcript", ["ביצעתי", "בוצע", "עשיתי", "בוצעה הוראת האריזה"])
def test_spoken_confirmation_aliases_confirm_the_open_note(transcript: str) -> None:
    assert commands(transcript) == [(Action.CONFIRM_ORDER_NOTE, None)]
    assert not commands(transcript, OrderContext(lines=LINES, notes=()))


@pytest.mark.parametrize(
    "transcript", ["לא ביצעתי", "ביצעתי?", "אל תבצע את ההוראה", "ביצעתי את ההזמנה"]
)
def test_hands_free_confirmation_leaves_the_packing_note_open(transcript: str) -> None:
    assert not commands(transcript)


def test_taking_a_confirmation_back_needs_a_clear_word() -> None:
    assert commands("תבטל את סבון זית") == [(Action.UNDO_PRODUCT_CONFIRMATION, 2)]
    assert commands("תבטל את האחרון") == [(Action.UNDO_PRODUCT_CONFIRMATION, None)]
    assert commands("תבטל") == [(Action.UNDO_PRODUCT_CONFIRMATION, None)]
    assert commands("בוא תבטל את כל מה שאמרנו קודם על המשלוח של אתמול") == []


def test_an_answer_to_the_screens_question_is_taken_where_it_is_heard() -> None:
    asked = Clarification(Action.CONFIRM_PRODUCT, (1, 4))
    context = OrderContext(LINES, NOTES, asked, frozenset({1, 2, 3, 4, 5}))
    assert commands("הכתום", context) == [(Action.CONFIRM_PRODUCT, 4)]
    assert commands("השני", context) == [(Action.CONFIRM_PRODUCT, 4)]
