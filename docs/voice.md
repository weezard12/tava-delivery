# Voice

The employee talks to the packing screen in Hebrew. Speech becomes text, text becomes one or
more of the same validated actions the buttons use, and the screen answers in Hebrew. Nothing
spoken changes an order directly.

```
microphone ─▶ /voice/audio ─▶ stt (faster-whisper, Hebrew) ─▶ text ─┐
browser speech recognition (fallback) ─▶ /voice/text ───────────────┴▶ Hebrew parser
                                                   ─▶ actions ─▶ packing service ─▶ answer
                                    └─ product not found ─▶ AI (optional) ─▶ checked ─┘
```

## Speech recognition

`stt/` is a small FastAPI service around faster-whisper with the ivrit.ai Hebrew model
(`ivrit-ai/whisper-large-v3-turbo-ct2`), voice activity detection and beam search. It runs
next to the service (`deploy/compose.stt.yml`), so audio never leaves the server. Audio is
decoded in memory and never stored; only the recognised sentence is kept, for
`voice_transcript_days` (default 30), so the parser can be improved from real use.

- `POST /v1/transcribe?language=he` takes the raw recording (webm, ogg, wav or mp4) and
  answers `{text, confidence, duration, language}`.
- `STT_DEVICE` (`cpu` or `cuda`), `STT_COMPUTE_TYPE` (`int8` on CPU) and `STT_TOKEN` (a shared
  secret, set as `TEVA_STT_TOKEN` on the service) configure it.
- Without `TEVA_STT_URL` the screen uses the browser's own speech recognition and sends the
  text to `/voice/text`.

A sentence recognised below `stt_min_confidence` (default 0.45) is asked again, not guessed.

## The Hebrew parser

`domain/hebrew/` is deterministic and has no I/O, so every rule is a unit test.

- **Text.** Niqqud and punctuation are removed, final letters normalised, and the prefixes
  ו, ה, ב, ל, מ, ש, כ are tried off each word. Plurals are reduced to their singular.
- **Numbers.** Hebrew number words in both genders (אחד, שתיים, שתי, שלושה…), digits, and
  "הכל" or "את כולם" for every remaining unit.
- **Products.** A spoken span is matched against each line's name and the nicknames the
  warehouse taught it, by word similarity (edit distance) and coverage. A span counts only if
  its first word matches a word of the product, so "סבון ומשחת שיניים" names two products.
  Two close candidates are an ambiguity: the screen asks which one, and the next sentence can
  answer with a name or "הראשון" / "השני".
- **Commands.**

| Say | Action |
| --- | --- |
| שמתי סרום שפע, שמתי שתי משחות, הכנסתי את כל הסבונים | `confirm_product` (with the quantity) |
| תבטל את המוצר האחרון, תוריד את הסבון | `undo_product_confirmation` |
| מה עוד חסר? | `get_remaining_products` |
| מה ההערות?, תקריא את ההערות | `read_order_notes` |
| ביצעתי, בוצע, עשיתי, ביצעתי את הוראת האריזה, עטפתי באריזת מתנה | `confirm_order_note`. If several instructions are open and the command names none, the screen asks which one. |
| חסר לנו סבון, אין במלאי שתי משחות | `report_missing_inventory` |
| סיימתי, סיים הזמנה | `complete_order` |
| תדפיס מדבקה, שלוף לי מדבקה, תדפיס שוב | `print_shipping_label` (again: reprint) |
| עבור להזמנה הבאה, תחזור להזמנה הקודמת | `next_order`, `previous_order` (refused until the order is packed and completed; the answer says what is left) |
| תשהה, דלג כי … | `pause_order`, `skip_order` (with the reason) |
| עזרה | the examples |

One sentence may hold several actions ("שמתי סבון ומשחה"). Each one is checked and run by the
packing service, which refuses what the state does not allow (for example completing with
products still open), and the answer says what was done and what was not.

## Hands-free listening

A switch on the voice panel keeps the microphone open (the browser cuts the room into
sentences by the pauses and sends each one as it ends), so the packer's hands stay on the
products. `/info` says `voice_hands_free: true`, and a screen offers the switch only then: a
service that does not know the field would read what the room says as if it were asked for. The
request is the same `/voice/text` or `/voice/audio` with `hands_free` set, and
the service reads it with `domain/hebrew/hands_free.py`, which acts on far less than a sentence
somebody pressed the button for, because everything said in the room arrives:

| Heard | Done |
| --- | --- |
| A product the order still needs, named on its own or in passing ("סרום שפע", "הנה משחת שיניים") | `confirm_product`. Without a verb the name has to be said (nearly) in full: two words of a three-word name count, one word of it does not. The quantity said ("שתי משחות") counts |
| A verb and a product ("שמתי סבון") | `confirm_product`, with the usual leniency |
| A name two open products share | the question, answered by the next sentence ("הכתום", "השני") |
| A confirmation by itself ("ביצעתי", "בוצע", "עשיתי") or a verb and a note ("עטפתי באריזת מתנה", "ביצעתי את הוראת האריזה") | `confirm_order_note`. When several instructions are open, name the instruction or answer the screen's question |
| "תבטל את סבון זית", "תבטל את האחרון" | `undo_product_confirmation`. Only a clear word for it: "אופס" and "טעות" are said about anything |
| "סיימתי את ההזמנה", "תסגור את ההזמנה" | `complete_order`. Only said in full, with the word "order" in a sentence of at most 6 words: completing starts the shipment and the label, so a bare "סיימתי", "גמרנו" or "ההזמנה מוכנה" is a word of the conversation. The packing rule applies as for the button: while a product or note is not marked it is refused, and the answer, read aloud, says what is left. In normal mode the write to the real store is confirmed on the screen as for any voice command |
| "עבור להזמנה הבאה", "תביא את ההזמנה הבאה" | `next_order`. Only said in full: "הבאה" alone is a word of the conversation. The same rule as the button applies: while the packer holds an order that is not completed it is refused, and the answer, read aloud, says what is left (or that the order has to be completed first) |
| A product that is already packed, named again | nothing is changed; the screen says it is already confirmed |
| A question, a negation ("אין", "לא", "בלי"), a sentence of more than 16 words, anything else | nothing, in silence. Previous, skipping, pausing, printing and reporting what is missing wait for the button, the press-to-talk microphone or the keyboard |

Only the products that still have units to pack are candidates, so once the orange serum is
done "סרום" means the other one without asking.

The products and notes of an order are only listened for while this packer is packing it. On a
packed or completed order, or with none open, the screen keeps listening for "the next order"
and nothing else, so the packer can move on without touching it. The screen follows the order
that was opened, and what is said after it is meant for the new one.

In normal mode a command that writes to the real store is never done on what was only
overheard: moving on to an order (it sets the preparing status) and completing it (the pickup
status) answer `confirm`, and the screen asks the person before it sends them. That tap is the
one thing a hands-free packer still touches.

What is heard and not acted on is private to the screen:

- The recognition must reach `voice_hands_free_confidence` (default 0.6, never below
  `stt_min_confidence`); below it the sentence is dropped, with no "לא שמעתי טוב".
- The AI interpreter is never asked, and nothing is answered back for a sentence nobody
  addressed to the screen.
- An `ignored`, `duplicate` or low-confidence utterance is stored with an empty transcript
  (the row and its outcome stay, the words do not). Sentences that were acted on, asked about
  or refused are kept like any other, for `voice_transcript_days`.
- What is read aloud is short ("סרום שפע, עוד 1", "הכול אושר"); a refusal is shown, not spoken,
  except the refusal to complete or to move on, which says what is left.
  The screen does not listen while it speaks, or it would hear its own answer.

## Acting once

- Each recording or sentence carries an utterance ID; the same ID returns the first answer.
- The same words again within `voice_duplicate_seconds` (default 4) after they were acted on
  are taken as a repeated recognition and ignored.
- Every utterance is saved with its outcome (`executed`, `clarify`, `failed`, `ignored`,
  `duplicate`, `low_confidence`, `help`) and which interpreter understood it (`rules`, `ai`).

## The AI fallback

Optional (`TEVA_AI_PROVIDER=anthropic` and `TEVA_ANTHROPIC_API_KEY`). It is asked only
when the parser understood the kind of command but not which product or note was meant,
usually a nickname, a colour or a size instead of the catalogue name.

- **What it sees.** The sentence; the order's products (id, catalogue name, quantity required,
  quantity confirmed); its unconfirmed packing notes, with e-mails and long numbers masked.
  Never the customer's name, phone, address, prices or any other order.
- **What it can say.** Structured output against a fixed JSON schema: up to five of
  `confirm_product`, `report_missing_inventory` and `confirm_order_note` with an ID from the
  lists, a clarification question, or "not for the screen". The sentence is treated as data.
- **What happens to it.** Every proposal is checked: the action must be one of the three, the
  ID must be in this order, the quantity must fit. What passes goes through the packing
  service like a button press. A failure, a refusal or a timeout (15 seconds) leaves the
  parser's answer (usually a question).
- A phrase the warehouse uses for a product can be saved as its nickname (`/aliases`), so
  the parser knows it next time without the AI.

The model is `TEVA_AI_MODEL`; a smaller model answers faster and costs less.
