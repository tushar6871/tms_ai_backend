"""Fast paths that need no DB or LangGraph hop: greetings and help."""

# "help" and "start" used to live in GREETING_WORDS, so asking for help returned
# the generic greeting instead of anything useful. They now route to help_message().
GREETING_WORDS = frozenset({"hi", "hello", "hey", "yo", "hiya", "good morning",
                            "good afternoon", "good evening"})

HELP_WORDS = frozenset({"help", "/help", "?", "start", "what can you do",
                        "what can i ask"})


def greeting_message() -> str:
    return (
        "Hi - ask me anything about your toilet monitoring data "
        "(status, feedback, trends, cleaners). Type 'help' to see what I cover."
    )


def help_message() -> str:
    return (
        "I answer questions about your toilet monitoring data.\n\n"
        "- **Live status** - which toilets are online/offline, latest readings\n"
        "- **Gases** - NH3, H2S, CO2, CH4 by toilet, area or date range\n"
        "- **Water** - tank levels and rapid-drop detection\n"
        "- **Footfall** - visitor counts per toilet\n"
        "- **Cleaners** - rosters, check-ins and daily worker reports\n"
        "- **Feedback** - open complaints and ratings\n"
        "- **Reports** - executive summary, ROI\n\n"
        "Ask about a specific toilet, sensor or device id, or say "
        '"which locations am I assigned to" to see what you can access.'
    )
