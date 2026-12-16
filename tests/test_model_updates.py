from mira.fork.model_updates import newer_models

CATALOG = [
    "codex::gpt-6.2-sol",
    "codex::gpt-6.2-astra",
    "codex::gpt-6.3-astra",
    "claudeAgent::claude-sonnet-5-5",
    "claudeAgent::claude-sonnet-5-6",
    "claudeAgent::claude-opus-5-5",
    "antigravity::gemini-4-neon",
    "antigravity::gemini-4-hydrogen",
    "opencode::opencode/deepseek-v4.1-flash-free",
    "opencode::opencode/deepseek-v4.2-flash-free",
    "cursor::claude-sonnet-5-7",
]


def test_newer_version_of_the_same_line_is_reported() -> None:
    pinned = [
        "codex::gpt-6.2-astra",
        "claudeAgent::claude-sonnet-5-5",
        "opencode::opencode/deepseek-v4.1-flash-free",
    ]
    assert newer_models(pinned, CATALOG) == {
        "codex::gpt-6.2-astra": "codex::gpt-6.3-astra",
        # cursor's 5-7 is another provider instance, so it is not offered here.
        "claudeAgent::claude-sonnet-5-5": "claudeAgent::claude-sonnet-5-6",
        "opencode::opencode/deepseek-v4.1-flash-free": "opencode::opencode/deepseek-v4.2-flash-free",
    }


def test_latest_pins_other_lines_and_unversioned_models_are_quiet() -> None:
    pinned = [
        "codex::gpt-6.3-astra",  # already newest
        "codex::gpt-6.2-sol",  # no newer sol; astra is another line
        "claudeAgent::claude-opus-5-5",
        "antigravity::gemini-4-neon",  # hydrogen is another line
        "freebuff::deepseek/deepseek-v4-flash",  # provider not in catalog
        "",
    ]
    assert newer_models(pinned, CATALOG) == {}


def test_date_stamps_are_not_versions() -> None:
    catalog = ["claudeAgent::claude-sonnet-5-5-20261201"]
    assert newer_models(["claudeAgent::claude-sonnet-5-5"], catalog) == {}
