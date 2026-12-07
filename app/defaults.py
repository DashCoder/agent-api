"""Default site configuration. Admins override these in the UI (stored in the settings table)."""

DEFAULT_SITE = {
    "brand": {
        "name": "Agent UI",
        "adminTitle": "",   # empty = show the machine's address
        "landingUrl": "/",
        # Product name in the admin's top bar, next to adminTitle (the host name).
        "consoleName": "InAgentic Command",
    },
    "assistant": {
        "name": "Builder",
        "greeting": "Hi! I'm Builder 👋 How can I help you today?\n\n"
                    "By the way — tap \"🔐 Save my work\" below if you'd like your saved tiles and "
                    "documents linked to your email, so they're there next time, even on a different device.",
        "learnByDefault": False,
    },
    "avatar": {
        # Leave lists empty to show the poster image only.
        # Idle clips play while listening; talk clips while the assistant is replying.
        "posterUrl": "/avatar/poster.svg",
        "idleVideos": [],
        "talkVideos": [],
        # An agent's own face, e.g. {"kpi": {"posterUrl": …, "idleVideos": […], "talkVideos": […]}}. An agent without
        # one (or with everything empty) uses the face above. "voice" is its own voice (empty: the voice below); its own
        # live face is in simliFaces.
        "agents": {},
        "speakReplies": False,
        # Clips move on their own (muted) when the page opens; the play button adds the voice
        "autoplay": True,
        # Microsoft Edge neural voice used by /api/tts, e.g. en-GB-RyanNeural, en-GB-SoniaNeural
        "voice": "en-GB-RyanNeural",
        # Live lip-synced avatar from Simli (needs SIMLI_API_KEY in .env). Visitors can switch it on.
        "simliEnabled": False,
        "simliFaceId": "",
        # Trinity-2 faces stream in this shape: square (768×768), portrait (576×1024) or landscape (1024×576)
        "simliFormat": "square",
        # An agent's own face, e.g. {"builder": "<face id>"}; agents without one use simliFaceId
        "simliFaces": {},
    },
    "quickReplies": [
        "What services do you offer?",
        "How do I make a booking?",
        "What are your rates?",
        "What areas do you cover?",
    ],
    # Used by the built-in mock agent and as context you can pass to Hermes.
    "business": {
        "services": "We set up AI assistants that answer calls, chat on your website and book appointments.",
        "booking": "Pick a time in the calendar, or tell me a day that suits you and I'll find a slot.",
        "rates": "Plans start at £49 per month, with a free 14-day trial.",
        "areas": "We work with businesses across the UK, fully remotely.",
    },
    "phone": {"number": "", "script": ""},
    "calendar": {"provider": "", "connected": False},
}
