from mira.fork.model_updates import newer_models, pinned_model_specs
from mira.llm.t3code.models import T3CodeConfig, T3CodeFallbackConfig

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
    catalog = [
        "claudeAgent::claude-sonnet-5-5-20261201",
        "codex::gpt-6.2-astra-2026-12-01",
        "codex::gpt-6.3-sol-2026-12-01",
        "opencode::deepseek-v4.2-flash-2026-12-01-free",
    ]
    same_version = [
        "claudeAgent::claude-sonnet-5-5",
        "codex::gpt-6.2-astra",
        "opencode::deepseek-v4.2-flash-free",  # date sits before a trailing qualifier
    ]
    assert newer_models(same_version, catalog) == {}
    # A dated build of a genuinely newer version is still reported.
    assert newer_models(["codex::gpt-6.2-sol"], catalog) == {
        "codex::gpt-6.2-sol": "codex::gpt-6.3-sol-2026-12-01"
    }


def test_long_dotted_versions_are_compared() -> None:
    catalog = ["opencode::deepseek-v4.2.2-flash", "opencode::model-1.10.0"]
    assert newer_models(["opencode::deepseek-v4.2.1-flash", "opencode::model-1.9.12"], catalog) == {
        "opencode::deepseek-v4.2.1-flash": "opencode::deepseek-v4.2.2-flash",
        "opencode::model-1.9.12": "opencode::model-1.10.0",
    }


def test_disabled_fallback_targets_are_not_pinned() -> None:
    class _Llm:
        t3code = T3CodeConfig(
            fallback=T3CodeFallbackConfig(enabled=False, targets=["codex::gpt-6.2-sol"])
        )

    assert pinned_model_specs(_Llm(), {"review": "codex::gpt-6.3-astra"}) == [
        "codex::gpt-6.3-astra"
    ]
