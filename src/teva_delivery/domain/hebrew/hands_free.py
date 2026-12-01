"""Hands-free listening: what the screen may do with speech nobody addressed to it.

With the microphone open all the time, every sentence in the room reaches the parser, so it
may act on far less than a sentence somebody pressed the button for. Only three things are
done without being asked for explicitly:

- a product the order still needs, named on its own or in passing ("סרום שפע", "הנה סרום שפע
  ועוד משהו"). Named without a verb it has to be named (nearly) in full: one word of a longer
  name is a word of the conversation. Named with a verb ("שמתי סרום") it is a plain request;
- a packing note, only with a verb ("עטפתי באריזת מתנה");
- taking a confirmation back, only with a clear word for it ("תבטל את הסבון").

Everything else (completing, navigating, printing, reporting what is missing, questions about
the order) waits for the button, the press-to-talk microphone or the keyboard. A sentence with
a negation or a question in it is left alone, and so is a long one. A product that is already
packed is not a candidate, so "סבון" never asks which of two soaps once one of them is done.
"""

from dataclasses import replace

from ..enums import Action
from .commands import (
    CONFIRM_VERBS,
    LAST_WORDS,
    MISSING_WORDS,
    NOTES_WORDS,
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


def _score(mention: Mention) -> float:
    return mention.candidates[0][1] if mention.candidates else 0.0


def _strong(mentions: list[Mention]) -> list[Mention]:
    return [mention for mention in mentions if _score(mention) >= MIN_SCORE]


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
