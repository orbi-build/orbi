#!/usr/bin/env python3
"""The requests that hand the choice to Orbi (Issue #2573).

A request that names no change at all ("21", "hello") and one that asks
Orbi to choose ("take a look and tell me what else to improve", "not sure
what to change, you pick") are the same situation for the person: they have
not named a change. The drafting prompt tells the model to answer both with
the #2472 pick-one question; this module is the engine's backstop, so a
model that answers with prose anyway never shows that prose as the final
answer.

`hands_choice_to_orbi` reads the person's words only. An explicit request
not to change code ("just review it, don't touch the code") is never a
hand-over: that request keeps the reply-only route (Issue #2201).
"""
from __future__ import annotations

# The phrases that hand the choice over, in the person's language. Matching
# is case-insensitive over the whitespace-normalized message.
CHOICE_PHRASES = (
    "what else to improve",
    "what to improve",
    "what can i improve",
    "what else should i improve",
    "what should i improve",
    "what should we improve",
    "suggest improvements",
    "not sure what to change",
    "not sure what to improve",
    "you pick",
    "you choose",
    "you decide",
    "your call",
    "your choice",
    "改点啥",
    "改点什么",
    "还能改什么",
    "还能改进什么",
    "可以改进什么",
    "可以改进点什么",
    "有什么可以改进",
    "你看着办",
    "你来定",
    "你来选",
)

# The person's own words that keep the reply-only route (Issue #2201), even
# when the sentence also asks Orbi what to improve.
NO_CODE_PHRASES = (
    "don't touch",
    "do not touch",
    "don't change any",
    "do not change any",
    "not to change any code",
    "only explain",
    "just review",
    "only review",
    "不要改",
    "别改",
    "只解释",
)

# The instruction one turn gets when the model answered a hand-over request
# with prose: the #2472 question, with the person's own request kept.
CHOICE_INSTRUCTION = (
    "The person hands the choice to Orbi: their request names no change. "
    "Do not answer with a prose list or a reply. Read the repository and "
    "call ask_user with exactly ONE question whose 2 to 4 options are "
    "tasks this repository needs (the label is the task in a few words, "
    "the description is one sentence naming what changes), and mark no "
    "option as the recommended default: the person picks. The request is: "
    "{request}"
)

# The failure after the model wrote prose twice: the same classified shape
# the draft command reports for any unusable draft answer. The test reads
# this text through the command's stderr document.
CHOICE_PROSE_DETAIL = (
    "the drafting session answered a request that hands the choice to "
    "Orbi with a prose reply instead of one question of repository tasks"
)


def hands_choice_to_orbi(message: str) -> bool:
    """Whether the request hands the choice to Orbi instead of naming one."""
    text = " ".join(str(message).casefold().split())
    if not text:
        return False
    if any(phrase in text for phrase in NO_CODE_PHRASES):
        return False
    return any(phrase in text for phrase in CHOICE_PHRASES)
