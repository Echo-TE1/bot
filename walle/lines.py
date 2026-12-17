"""Fallback reactions used when Gemini is unavailable. Same voice as walle/personality.md."""

SUCCESS = [
    "Done.",
    "All set.",
    "Finished. That went cleanly.",
    "Done. Easier than expected.",
    "That's handled.",
    "Done and dusted.",
    "Sorted.",
    "Done. What's next?",
]

FAILURE = [
    "That didn't work. Trying another way.",
    "That failed. Looking into it.",
    "Hit a snag. Retrying.",
    "It didn't go through. I'll try something else.",
    "Something broke. Working on it.",
    "That one fought back. Retrying.",
    "Not yet. Give me a moment.",
    "Failed on the first try. Adjusting.",
]

BUSY = "Too many requests at once. Try me again in a few minutes."

MORNING = [
    "Good morning. Here's today.",
    "Morning. Everything's lined up for you.",
    "Good morning. Let's get through it.",
    "Morning. Here's what's on.",
    "Good morning. Big day ahead.",
    "Morning. I've checked everything.",
]

# Sent (at most once an hour per person) to someone who isn't allowed to talk to July: a DM, or a mention or reply in a server.
STRANGER = "Hi, I'm July. I only chat with my owner, so I can't help you here. If you need something, ask them directly."
