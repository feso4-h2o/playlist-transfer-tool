from __future__ import annotations

from io import StringIO

from rich.console import Console

from playlist_porter.cli import build_parser
from playlist_porter.review.terminal import (
    _ACTION_PROMPT,
    _ACTION_PROMPT_WITH_OVERRIDE,
    _ACTION_PROMPT_WITHOUT_OVERRIDE,
)


def test_review_cli_accepts_action_aliases() -> None:
    parser = build_parser()

    for action in ("a", "r", "s"):
        args = parser.parse_args(["review", "--config", "porter.json", "--action", action])
        assert args.action == action


def test_interactive_review_prompt_renders_literal_brackets() -> None:
    output = StringIO()
    console = Console(file=output, force_terminal=False)

    console.print(_ACTION_PROMPT)

    assert output.getvalue().strip() == "Action [accept/reject/skip] or [a/r/s]"


def test_interactive_review_dynamic_prompts_render_literal_brackets() -> None:
    output = StringIO()
    console = Console(file=output, force_terminal=False)

    console.print(_ACTION_PROMPT_WITH_OVERRIDE)
    console.print(_ACTION_PROMPT_WITHOUT_OVERRIDE)

    assert output.getvalue().splitlines() == [
        "Action [accept/reject/skip] or [a/r/s] (skip keeps current decision)",
        "Action [accept/reject/skip] or [a/r/s] (skip leaves unresolved)",
    ]
