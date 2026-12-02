"""Hands-free listening: what the screen may do with speech nobody addressed to it.

With the microphone open all the time, every sentence in the room reaches the parser, so it
may act on far less than a sentence somebody pressed the button for. Only five things are
done without being asked for explicitly:

- a product the order still needs, named on its own or in passing ("סרום שפע", "הנה סרום שפע
  ועוד משהו"). Named without a verb it has to be named (nearly) in full: one word of a longer
  name is a word of the conversation. Named with a verb ("שמתי סרום") it is a plain request;
- a packing note, only with a verb ("עטפתי באריזת מתנה");
- taking a confirmation back, only with a clear word for it ("תבטל את הסבון");
- completing the order, only when it is asked for in full ("סיימתי את ההזמנה", "תסגור את
  ההזמנה"): it starts the shipment, so a bare "סיימתי" is a word of the conversation. The
  service still refuses it while something is not marked, and says what is left;
- moving on to the next order, only when it is asked for in full ("עבור להזמנה הבאה", "הזמנה
  הבאה בבקשה"): a bare "הבאה" is a word of the conversation. The service still refuses it
  while the order in hand is not completed, and says what is left.

Everything else (going back, skipping, pausing, printing, reporting what is missing, questions
about the order) waits for the button, the press-to-talk microphone or the keyboard.
A sentence with a negation or a question in it is left alone, and so is a long one. A product
that is already packed is not a candidate, so "סבון" never asks which of two soaps once one of
them is done.
"""

from dataclasses import replace
from itertools import pairwise

from ..enums import Action
from .commands import (
    COMPLETE_WORDS,
    CONFIRM_VERBS,
    LAST_WORDS,
    MISSING_WORDS,
    NAV_VERBS,
    NEXT_WORDS,
    NOTES_WORDS,
    ORDER_WORDS,
    QUESTION_WORDS,
    Command,
    OrderContext,
    ParseResult,
    answer_clarification,
    content_words,
    has_any,
    mention_commands,
    resolve_mention,
)
from .matcher import Mention, find_mentions
from .text import normalize, significant, tokens

# Longer than this is somebody talking, not somebody packing.
MAX_WORDS = 16
# A product named without a verb must score at least this against its name (the parser
# itself takes 0.62): two words of a three-word name do, one word of it does not.
MIN_SCORE = 0.75
# "No soap", "not the soap", "without the soap": not a request to pack it.
NEGATIONS = MISSING_WORDS | frozenset(normalize(word) for word in ("לא", "בלי"))
# "יש" is a request at the packing table and a remark everywhere else.
VERBS = CONFIRM_VERBS - frozenset({normalize("יש")})
# Taking something back needs a verb that means it. "אופס" and "טעות" are said about anything.
UNDO_VERBS = frozenset(
    normalize(word)
    for word in ("תבטל", "תבטלי", "בטל", "בטלי", "תמחק", "תמחקי", "מחק", "תוריד", "תורידי", "הורד")
)
UNDO_BARE_MAX_WORDS = 3
# "ההזמנה הבאה של דנה מגיעה מחר" is talk about the next order; "הזמנה הבאה בבקשה" is a request.
# Without a verb of moving it has to be short.
NEXT_BARE_MAX_WORDS = 4
# "אל תעבור" forbids, "עבור אל ההזמנה" asks: the word only denies in front of a verb of moving.
DO_NOT = normalize("אל")
# "The order is ready" is said about an order by anybody; "I finished the order" is the packer's.
# Completing starts the shipment and the label, so only the words of the packer count, and only in a
# short sentence about the order.
COMPLETE_VERBS = COMPLETE_WORDS - frozenset(normalize(word) for word in ("מוכן", "מוכנה"))
COMPLETE_MAX_WORDS = 6


def _score(mention: Mention) -> float:
    return mention.candidates[0][1] if mention.candidates else 0.0


def _strong(mentions: list[Mention]) -> list[Mention]:
    return [mention for mention in mentions if _score(mention) >= MIN_SCORE]


def _forbids(words: list[str], verbs: frozenset[str]) -> bool:
    return any(first == DO_NOT and second in verbs for first, second in pairwise(words))


def _asks_for_next_order(words: list[str]) -> bool:
    if not has_any(words, NEXT_WORDS):
        return False
    if _forbids(words, NAV_VERBS):
        return False
    return has_any(words, NAV_VERBS) or (
        has_any(words, ORDER_WORDS) and len(words) <= NEXT_BARE_MAX_WORDS
    )


def _asks_to_complete(words: list[str]) -> bool:
    return (
        has_any(words, COMPLETE_VERBS)
        and has_any(words, ORDER_WORDS)
        and len(words) <= COMPLETE_MAX_WORDS
        and not _forbids(words, COMPLETE_VERBS)
    )


def parse_hands_free(transcript: str, context: OrderContext) -> ParseResult:
    words = tokens(transcript)
    if not words:
        return ParseResult(ignored="empty")
    if len(words) > MAX_WORDS:
        return ParseResult(ignored="unrelated")

    open_lines = tuple(line for line in context.lines if context.is_open(line))
    open_context = replace(context, lines=open_lines)
    # The answer to a question the screen asked ("הכתום") is an answer wherever it is heard.
    answered = answer_clarification(words, open_context)
    if answered is not None:
        return answered

    question = has_any(words, QUESTION_WORDS) or transcript.strip().endswith("?")
    if question or has_any(words, NEGATIONS):
        return ParseResult(ignored="unrelated")

    # "הבאה" is said about anything; "go to the next order" is a request.
    if _asks_for_next_order(words):
        return ParseResult(commands=(Command(Action.NEXT_ORDER, words=transcript),))

    if not context.lines and not context.notes:
        # A packed order, or none open: there is nothing to pack, so no product, note or
        # "cancel" is anybody's request, and the next order was the only thing to hear.
        return ParseResult(ignored="unrelated")

    if _asks_to_complete(words):
        return ParseResult(commands=(Command(Action.COMPLETE_ORDER, words=transcript),))

    content = content_words(words)
    if has_any(words, UNDO_VERBS):
        found = find_mentions(content, context.lines)
        if found.mentions and not has_any(words, LAST_WORDS):
            commands = tuple(
                resolve_mention(mention, Action.UNDO_PRODUCT_CONFIRMATION, "line")
                for mention in found.mentions
            )
            return ParseResult(commands=commands)
        if has_any(words, LAST_WORDS) or len(words) <= UNDO_BARE_MAX_WORDS:
            return ParseResult(
                commands=(Command(Action.UNDO_PRODUCT_CONFIRMATION, words=transcript),)
            )
        return ParseResult(ignored="unrelated")

    verb = has_any(words, VERBS)
    targets = (*open_lines, *context.notes) if verb else open_lines
    found = find_mentions(content, targets)
    mentions = found.mentions if verb else _strong(found.mentions)
    if mentions:
        return ParseResult(commands=tuple(mention_commands(mentions, words)))

    if (
        verb
        and has_any(words, NOTES_WORDS)
        and not [word for word in significant(content) if word not in NOTES_WORDS]
    ):
        # "ביצעתי את ההערה": the only open packing note, if there is exactly one.
        return ParseResult(commands=(Command(Action.CONFIRM_ORDER_NOTE, words=transcript),))

    # A product that is already packed, named again: the screen says so and changes nothing.
    packed = tuple(line for line in context.lines if not context.is_open(line))
    again = _strong(find_mentions(content, packed).mentions)
    if again:
        return ParseResult(commands=tuple(mention_commands(again, words)))
    return ParseResult(ignored="unrelated")
