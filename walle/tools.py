"""Tools the AI can call, so the owner never has to be told to run a slash command.

The declarations here only describe the tools to Gemini; main.py runs them (uploads and asset cards need Roblox and Discord).
"""

from google.genai import types

UPLOAD = "upload_asset"
PENDING = "list_pending_open_use"
MARK_DONE = "mark_open_use_done"
SHOW = "show_assets"
LIST = "list_assets"
DELETE = "delete_asset"
RESTORE = "restore_asset"


SCHEDULE_TOOLS = ("schedule_message", "list_scheduled", "cancel_scheduled")
COUNTDOWN_TOOLS = ("set_countdown", "list_countdowns", "remove_countdown", "send_briefing")
STUDY_TOOLS = ("save_study_notes", "list_study_notes", "delete_study_notes", "start_quiz", "answer_quiz", "stop_quiz")
DIGEST_TOOLS = ("set_digest", "list_digests", "remove_digest", "send_digest_now")
EDIT = "edit_asset"
TIMETABLE_TOOLS = ("show_timetable", "set_timetable_class", "rescan_timetable", "post_timetable_now")
UTILITY_TOOLS = ("world_time", "set_alt_access", "generate_secret_code", "lookup_user")
WEB_TOOLS = ("web_search", "read_link")
MEMORY_TOOLS = ("remember", "forget", "set_reminder", "list_reminders", "cancel_reminder")
SERVER_TOOLS = ("manage_channels", "delete_my_messages", "purge_messages", "send_message", "add_role", "remove_role", "create_role", "delete_role", "set_nickname", "lock_channel", "create_invite", "move_member", "server_overview", "list_members", "read_channel", "kick_member", "ban_member", "unban_member", "mute_member", "unmute_member", "create_channel", "move_channel", "edit_channel", "delete_channel")


def declarations(assets: bool = True, server: bool = True, memory: bool = True) -> list[types.Tool]:
    string, integer, array = types.Type.STRING, types.Type.INTEGER, types.Type.ARRAY
    boolean, obj = types.Type.BOOLEAN, types.Type.OBJECT
    user = types.Schema(type=string, description="The member: their name, @mention or user ID")
    found = [
        types.FunctionDeclaration(
            name="lookup_user",
            description=("Look up any Discord account by its user ID (the same as the /lookup command): username, display name, when the account was created, its age and "
                         "its profile picture, from Discord's official API. The person does not have to share a server with the bot. Use it when the owner gives a user ID "
                         "or a mention and asks who it is or how old the account is. A card is posted right after your reply, so don't repeat every detail."),
            parameters=types.Schema(type=obj, properties={"user_id": types.Schema(type=string, description="The user ID (digits only) or a <@mention>")}, required=["user_id"])),
        types.FunctionDeclaration(
            name="world_time",
            description=("The exact current date and time in any timezone or city (the same as the /time command). Use it for 'what time is it in London', "
                         "'time in UTC+9', 'is it morning in New York'. Never work out another timezone's time yourself."),
            parameters=types.Schema(type=obj, properties={"zone": types.Schema(type=string, description="City, timezone or offset, e.g. tokyo, Europe/London, PST, UTC+9. Empty for the owner's own time.")})),
    ]
    if memory:
        found += _memory_declarations(string, integer)
        found += _study_declarations(string, integer, boolean)
        found += [
            types.FunctionDeclaration(
                name="web_search",
                description=("Search the live web (Google) and get a short sourced answer. Use it for anything recent or that changes: news, prices, releases, scores, "
                             "weather-like facts, who currently holds a role, whether something still exists, or any fact you aren't sure of. "
                             "Don't use it for things you know well that don't change, or for the bot's own data. Write the query like a search, in English unless the topic is local."),
                parameters=types.Schema(type=obj, properties={"query": types.Schema(type=string, description="What to look up, written as a good search query or a precise question")}, required=["query"])),
            types.FunctionDeclaration(
                name="read_link",
                description=("Open a web link and read it. Use it whenever the owner pastes a URL or says 'check this page / summarise this link / what does this say', "
                             "and for a specific page found with web_search. Pass the question they have about the page, if any."),
                parameters=types.Schema(type=obj, properties={"url": types.Schema(type=string, description="The full http or https link"),
                                                              "question": types.Schema(type=string, description="What to find out from the page; empty for a plain summary")}, required=["url"])),
            types.FunctionDeclaration(
                name="show_timetable",
                description=("Show the owner's school timetable (their grade and class, read from the picture in the timetable channel). Use it for 'what's my timetable', "
                             "'what do I have tomorrow', 'when is maths', 'what's my first lesson on Friday'. A card follows your reply, so don't repeat every lesson; "
                             "answer the question from the text it returns."),
                parameters=types.Schema(type=obj, properties={"day": types.Schema(type=string, description="today (default), tomorrow, a weekday name, or week")})),
            types.FunctionDeclaration(
                name="set_timetable_class",
                description="Set which grade and class is the owner's, so their timetable is read from that class (the same as /timetable set).",
                parameters=types.Schema(type=obj, properties={"grade": types.Schema(type=string, description="e.g. 1, 2, 3 or Year 8"),
                                                              "class": types.Schema(type=string, description="e.g. A, B or 2")}, required=["grade", "class"])),
            types.FunctionDeclaration(
                name="rescan_timetable",
                description="Read the owner's class from the timetable picture again, from scratch (use when they say the timetable is wrong or they posted a new picture)."),
            types.FunctionDeclaration(
                name="post_timetable_now",
                description="Post today's timetable in the timetable channel right now, instead of waiting for the daily post."),
            types.FunctionDeclaration(
                name="set_alt_access",
                description=("Turn the owner's alt account's full owner access on or off, or check it (the same as the /alt command). Only the main "
                             "account can change it, so the alt can't switch itself back on."),
                parameters=types.Schema(type=obj, properties={"access": types.Schema(type=string, description="on, off or status")}, required=["access"])),
            types.FunctionDeclaration(
                name="generate_secret_code",
                description=("Generate a one-time secret code and send it privately to the owner's DMs. Call it ONLY when the owner asks you to break "
                             "protocol (or says 'override protocol', 'protocol break' and the like). The code is never shown to you or in chat, so you "
                             "can't repeat it; just say it was sent to their DMs. It does not unlock anything: your honesty and safety rules stay as they are."),
                parameters=types.Schema(type=obj, properties={"reason": types.Schema(type=string, description="Optional: what they said, in a few words")})),
        ]
    if assets:
        found += _asset_declarations(string, integer, array)
    if server:
        found += _digest_declarations(string, integer)
        found += [
            types.FunctionDeclaration(
                name="schedule_message",
                description=("Post a message in a channel at a later time, for example 'post this in #announcements at 6pm'. Give EITHER minutes_from_now OR at "
                             "(their local time as YYYY-MM-DD HH:MM, 24-hour; work it out from the owner's local time given in the message, and use "
                             "tomorrow's date if the time already passed today). The text is posted exactly as given, as plain text with no pings. "
                             "Works in the server where they are talking, or the home server."),
                parameters=types.Schema(type=obj, properties={
                    "text": types.Schema(type=string, description="The exact message to post"),
                    "channel": types.Schema(type=string, description="Channel name, #mention or ID. Leave empty for the channel they are talking in."),
                    "minutes_from_now": types.Schema(type=integer, description="Minutes from now"),
                    "at": types.Schema(type=string, description="Their local time, YYYY-MM-DD HH:MM"),
                }, required=["text"])),
            types.FunctionDeclaration(
                name="list_scheduled", description="List the messages that are scheduled to be posted later."),
            types.FunctionDeclaration(
                name="cancel_scheduled",
                description="Cancel scheduled messages that mention some words, are for a channel name, match an id, or 'all'.",
                parameters=types.Schema(type=obj, properties={"about": types.Schema(type=string)}, required=["about"])),
            types.FunctionDeclaration(
                name="delete_my_messages",
                description=("Delete YOUR OWN most recent messages (in this chat or a named channel). Use it when they say things like 'delete your last 5 messages' "
                             "or 'clean up your messages'. Works in DMs too and needs no confirmation."),
                parameters=types.Schema(type=obj, properties={
                    "count": types.Schema(type=integer, description="How many of your recent messages, 1 to 50 (default 5)"),
                    "channel": types.Schema(type=string, description="Channel name; leave out for this chat")})),
            types.FunctionDeclaration(
                name="purge_messages",
                description=("Delete other people's recent messages in a server channel (a clean-up), up to 100, optionally only from one member or only ones containing a word. "
                             "Pinned messages stay."),
                parameters=types.Schema(type=obj, properties={
                    "count": types.Schema(type=integer, description="How many messages, 1 to 100 (default 10)"),
                    "channel": types.Schema(type=string, description="Channel name; leave out for this channel"),
                    "from_user": types.Schema(type=string, description="Only this member's messages: name, mention or ID"),
                    "contains": types.Schema(type=string, description="Only messages containing this text")})),
            types.FunctionDeclaration(
                name="send_message",
                description="Post a message as yourself in a channel (or this chat). Use it when they ask you to announce, say or post something somewhere. Mentions are disabled.",
                parameters=types.Schema(type=obj, properties={
                    "text": types.Schema(type=string, description="Exactly what to post"),
                    "channel": types.Schema(type=string, description="Channel name; leave out for this chat")}, required=["text"])),
            types.FunctionDeclaration(
                name="add_role", description="Give a member a role.",
                parameters=types.Schema(type=obj, properties={"user": user, "role": types.Schema(type=string, description="Role name or ID")}, required=["user", "role"])),
            types.FunctionDeclaration(
                name="remove_role", description="Take a role away from a member.",
                parameters=types.Schema(type=obj, properties={"user": user, "role": types.Schema(type=string, description="Role name or ID")}, required=["user", "role"])),
            types.FunctionDeclaration(
                name="create_role", description="Create a new role (with no special permissions).",
                parameters=types.Schema(type=obj, properties={
                    "name": types.Schema(type=string), "color": types.Schema(type=string, description="Colour name like red, or a hex code like ff8800"),
                    "hoist": types.Schema(type=boolean, description="Show the role's members separately in the member list"),
                    "mentionable": types.Schema(type=boolean)}, required=["name"])),
            types.FunctionDeclaration(
                name="delete_role", description="Delete a role from the server.",
                parameters=types.Schema(type=obj, properties={"role": types.Schema(type=string, description="Role name or ID")}, required=["role"])),
            types.FunctionDeclaration(
                name="set_nickname", description="Change a member's server nickname, or reset it by leaving the nickname empty.",
                parameters=types.Schema(type=obj, properties={"user": user, "nickname": types.Schema(type=string, description="New nickname, up to 32 characters; empty to reset")}, required=["user"])),
            types.FunctionDeclaration(
                name="lock_channel", description="Lock a text or forum channel so @everyone can't talk in it, or unlock it again.",
                parameters=types.Schema(type=obj, properties={
                    "channel": types.Schema(type=string, description="Channel name; leave out for this channel"),
                    "action": types.Schema(type=string, enum=["lock", "unlock"], description="lock (default) or unlock")})),
            types.FunctionDeclaration(
                name="create_invite", description="Make an invite link to the server.",
                parameters=types.Schema(type=obj, properties={
                    "channel": types.Schema(type=string, description="Channel to invite into (default: the first one I can use)"),
                    "hours": types.Schema(type=integer, description="How long it stays valid, 1 to 168 hours (default 24)"),
                    "max_uses": types.Schema(type=integer, description="Maximum uses, 0 for unlimited")})),
            types.FunctionDeclaration(
                name="move_member", description="Move a member who is in a voice channel to another voice channel, or disconnect them from voice by leaving the channel empty.",
                parameters=types.Schema(type=obj, properties={"user": user, "channel": types.Schema(type=string, description="Voice channel to move them to; empty to disconnect")}, required=["user"])),
            types.FunctionDeclaration(
                name="server_overview",
                description=("Look at the server: its name, owner, member count, boosts, every category and channel (with type and topic), "
                             "every role and the bot's own permissions. Use it whenever they ask about their server, what channels or roles it has, "
                             "how it is set up, or before suggesting changes to it. Read-only.")),
            types.FunctionDeclaration(
                name="list_members",
                description=("Look up members of the server: search by name, or list the members of a role. Gives names, IDs, top role and join date. "
                             "Read-only. Only members the bot can see are included."),
                parameters=types.Schema(type=obj, properties={
                    "query": types.Schema(type=string, description="Part of a name, or a user ID"),
                    "role": types.Schema(type=string, description="Role name: list the members who have it"),
                    "limit": types.Schema(type=integer, description="How many, up to 25 (default 15)")})),
            types.FunctionDeclaration(
                name="read_channel",
                description=("Read the latest messages of a channel in the server (up to 15), to see what was said there. Read-only. "
                             "Use it when they ask what is happening in a channel or to look at a channel's recent messages."),
                parameters=types.Schema(type=obj, properties={
                    "channel": types.Schema(type=string, description="Channel name, #mention or ID"),
                    "limit": types.Schema(type=integer, description="How many messages, 1 to 15 (default 10)")}, required=["channel"])),
            types.FunctionDeclaration(
                name="kick_member", description="Kick a member out of the server (they can rejoin).",
                parameters=types.Schema(type=obj, properties={"user": user, "reason": types.Schema(type=string)}, required=["user"])),
            types.FunctionDeclaration(
                name="ban_member", description="Ban a member from the server (by name, mention or ID, even if they left).",
                parameters=types.Schema(type=obj, properties={"user": user, "reason": types.Schema(type=string)}, required=["user"])),
            types.FunctionDeclaration(
                name="unban_member", description="Unban someone, by name or user ID.",
                parameters=types.Schema(type=obj, properties={"user": user}, required=["user"])),
            types.FunctionDeclaration(
                name="mute_member", description="Mute a member: by default a timeout (they can't chat or speak) for some minutes. Set voice_only to only server-mute them in voice.",
                parameters=types.Schema(type=obj, properties={
                    "user": user, "minutes": types.Schema(type=integer, description="Length in minutes, default 10, at most 40320"),
                    "voice_only": types.Schema(type=boolean)}, required=["user"])),
            types.FunctionDeclaration(
                name="unmute_member", description="Undo a mute: remove the timeout, or with voice_only remove the voice mute.",
                parameters=types.Schema(type=obj, properties={"user": user, "voice_only": types.Schema(type=boolean)}, required=["user"])),
            types.FunctionDeclaration(
                name="create_channel",
                description=("Create a channel in the server: text, voice, announcement, forum, stage or category, or a thread inside a text or forum channel. "
                             "Announcement, forum and stage channels need Community enabled on the server."),
                parameters=types.Schema(type=obj, properties={
                    "name": types.Schema(type=string),
                    "kind": types.Schema(type=string, description="text (default), voice, announcement, forum, stage, category or thread"),
                    "category": types.Schema(type=string, description="Put it under this category, if they said (it is created if it doesn't exist)"),
                    "parent": types.Schema(type=string, description="For a thread: the channel it goes in"),
                    "private": types.Schema(type=boolean, description="For a thread: make it private"),
                    "topic": types.Schema(type=string, description="Topic, or a forum thread's first post"),
                    "slowmode_seconds": types.Schema(type=integer),
                    "nsfw": types.Schema(type=boolean),
                    "user_limit": types.Schema(type=integer, description="Voice channels: 0 means no limit")}, required=["name"])),
            types.FunctionDeclaration(
                name="move_channel",
                description=("Move a channel: put it under a category (or out of its category with category 'none'), send it to the top or bottom, "
                             "or place it above or below another channel. Give what they asked for; categories can be reordered but not nested."),
                parameters=types.Schema(type=obj, properties={
                    "channel": types.Schema(type=string, description="Channel name, #mention or ID"),
                    "category": types.Schema(type=string, description="Category to move it into, or 'none'"),
                    "position": types.Schema(type=string, description="top, bottom, above or below (with relative_to), or a number"),
                    "relative_to": types.Schema(type=string, description="Another channel to go above or below"),
                    "kind": types.Schema(type=string, description="Optional: text, voice, category... when several channels share the name")}, required=["channel"])),
            types.FunctionDeclaration(
                name="edit_channel",
                description="Change a channel or thread: rename it, or change its topic, slowmode, age restriction, voice user limit or bitrate, or archive or lock a thread.",
                parameters=types.Schema(type=obj, properties={
                    "channel": types.Schema(type=string, description="Channel name, #mention or ID"),
                    "new_name": types.Schema(type=string),
                    "topic": types.Schema(type=string, description="New topic; empty clears it"),
                    "slowmode_seconds": types.Schema(type=integer, description="0 turns it off, up to 21600"),
                    "nsfw": types.Schema(type=boolean),
                    "user_limit": types.Schema(type=integer, description="Voice or stage: 0 means no limit, up to 99"),
                    "bitrate_kbps": types.Schema(type=integer, description="Voice or stage bitrate in kbps"),
                    "archived": types.Schema(type=boolean, description="Threads only"),
                    "locked": types.Schema(type=boolean, description="Threads only"),
                    "kind": types.Schema(type=string, description="Optional: text, voice, category... when several channels share the name")}, required=["channel"])),
            types.FunctionDeclaration(
                name="delete_channel", description="Delete a channel, thread or category. It happens at once. For a category, include_channels=true also deletes the channels inside it (otherwise they just lose their category).",
                parameters=types.Schema(type=obj, properties={
                    "channel": types.Schema(type=string, description="Channel or category name, #mention or ID"),
                    "kind": types.Schema(type=string, description="Optional: text, voice, category... when several channels share the name"),
                    "include_channels": types.Schema(type=boolean, description="Categories only: also delete everything inside")}, required=["channel"])),
            types.FunctionDeclaration(
                name="manage_channels",
                description=("Do SEVERAL channel or category changes in one call, in order: create, edit (also rename), move and delete. Use it whenever they want "
                             "more than one change (for example a category with three channels in it, or tidying a lot of channels), because it is much faster "
                             "than one call per change. A step can refer to something an earlier step created by its name. Each step is an object with 'action' "
                             "(create, edit, move or delete) plus the same fields as create_channel, edit_channel, move_channel or delete_channel "
                             "(name, kind, category, channel, new_name, topic, position, relative_to, include_channels ...). Everything runs at once, no confirmation."),
                parameters=types.Schema(type=obj, properties={"steps": types.Schema(type=array, items=types.Schema(type=obj, properties={
                    "action": types.Schema(type=string, enum=["create", "edit", "move", "delete"]),
                    "name": types.Schema(type=string, description="create: the new name"),
                    "kind": types.Schema(type=string, description="create: text, voice, announcement, forum, stage, category or thread. edit/move/delete: optional hint when names repeat"),
                    "category": types.Schema(type=string, description="create/move: the category to put it in (made if it doesn't exist when creating)"),
                    "channel": types.Schema(type=string, description="edit/move/delete: the channel, category or thread (name, #mention or ID)"),
                    "new_name": types.Schema(type=string),
                    "topic": types.Schema(type=string),
                    "slowmode_seconds": types.Schema(type=integer),
                    "nsfw": types.Schema(type=boolean),
                    "user_limit": types.Schema(type=integer),
                    "bitrate_kbps": types.Schema(type=integer),
                    "position": types.Schema(type=string, description="move: top, bottom, above, below or a number"),
                    "relative_to": types.Schema(type=string),
                    "parent": types.Schema(type=string, description="create thread: the channel it goes in"),
                    "private": types.Schema(type=boolean),
                    "include_channels": types.Schema(type=boolean, description="delete category: also delete the channels inside")}, required=["action"]))}, required=["steps"])),
        ]
    return [types.Tool(function_declarations=found)] if found else []


def _asset_declarations(string, integer, array):
    return [
        types.FunctionDeclaration(
            name=UPLOAD,
            description=(
                "Prepare an upload of up to 10 pictures or audio files (MP3, OGG, WAV, FLAC) the owner attached to Roblox as a group asset: it posts a preview with an Upload button they must press. Use it whenever they ask to upload, "
                "save, make or turn a picture into a decal or image. It uses the PNG/JPEG pictures attached to their latest "
                "message, or else the ones they sent most recently. Pick sensible defaults instead of asking: Decal unless "
                "they said image, Private unless they said open use, and a short name from what they said or from the picture."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "kind": types.Schema(type=string, enum=["Decal", "Image", "Audio"], description="Decal (default), Image, or Audio for a sound file"),
                "name": types.Schema(type=string, description="Display name, at most 50 characters"),
                "access": types.Schema(type=string, enum=["Private", "Open Use"], description="Requested access, Private by default"),
                "names": types.Schema(type=array, items=types.Schema(type=string), description="When they attached several pictures and named each one, one name per picture in the order sent; otherwise leave out"),
                "again": types.Schema(type=types.Type.BOOLEAN, description="true ONLY when they say to upload it again, anyway or as a duplicate. Files already uploaded before are skipped otherwise"),
            }),
        ),
        types.FunctionDeclaration(
            name=PENDING,
            description=("List the approved assets the owner uploaded as Open Use that are still waiting for them to switch Open Use on in Creator Hub (the same as /pending), "
                         "with a link to each. Use it for 'what's pending', 'which assets still need open use', 'what do I need to open'."),
        ),
        types.FunctionDeclaration(
            name=MARK_DONE,
            description="Tick assets off the pending Open Use list once the owner says they switched them on in Creator Hub (the same as /pending's Mark buttons).",
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "asset_ids": types.Schema(type=array, items=types.Schema(type=string), description="The asset IDs they finished"),
                "all": types.Schema(type=types.Type.BOOLEAN, description="true to tick off everything pending, only if they said all of them are done"),
            }),
        ),
        types.FunctionDeclaration(
            name=SHOW,
            description=(
                "Show the owner their uploaded assets as picture cards in this chat. Use it when they ask to see, show, "
                "pull up or look at assets, decals or images: the latest ones, ones with a name, or specific asset IDs."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "asset_ids": types.Schema(type=array, items=types.Schema(type=string), description="Specific asset IDs, if given"),
                "name": types.Schema(type=string, description="Part of the asset name to search for"),
                "kind": types.Schema(type=string, enum=["Decal", "Image", "Audio"], description="Only this kind, if they said"),
                "count": types.Schema(type=integer, description="How many of the newest to show, 1 to 5 (default 5)"),
                "status": types.Schema(type=string, enum=["active", "archived", "rejected", "all"],
                                       description="active = hides archived and rejected assets (the default, also for 'my assets' or 'active assets'); "
                                                   "archived = only archived/deleted ones; rejected = only ones Roblox rejected; all = everything. Only use the others if they say so."),
            }),
        ),
        types.FunctionDeclaration(
            name=LIST,
            description=(
                "List the NAMES of the owner's assets as plain text, with no picture cards. Use it when they ask to name, list or "
                "count their assets, 'what assets do I have', or want the names and/or IDs (for example 'give me all assets name and ID'). Use show_assets only when they want to see the pictures."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "name": types.Schema(type=string, description="Only assets whose name contains this"),
                "kind": types.Schema(type=string, enum=["Decal", "Image", "Audio"], description="Only this kind, if they said"),
                "status": types.Schema(type=string, enum=["active", "archived", "rejected", "all"],
                                       description="active (default) hides archived and rejected ones; the others only if they say so"),
                "limit": types.Schema(type=integer, description="How many names, up to 60 (default 60)"),
            }),
        ),
        types.FunctionDeclaration(
            name=DELETE,
            description=(
                "Delete (archive) the owner's uploaded group assets. Roblox only archives: the asset disappears from the website and from "
                "experiences, and can be restored later. Give asset IDs, or part of the name. The owner must press an Archive button first, "
                "so say it's waiting for their tap."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "asset_ids": types.Schema(type=array, items=types.Schema(type=string), description="Asset IDs to archive"),
                "name": types.Schema(type=string, description="Part of the asset name, if they didn't give IDs"),
            }),
        ),
        types.FunctionDeclaration(
            name=EDIT,
            description=("Rename an uploaded group asset or change its description (the same as the /edit command). Give the asset ID. Access "
                         "(Private or Open Use) cannot be changed by the bot, only in Creator Hub."),
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "asset_id": types.Schema(type=string, description="The asset ID"),
                "name": types.Schema(type=string, description="New name, up to 50 characters"),
                "description": types.Schema(type=string, description="New description, up to 1000 characters"),
            }, required=["asset_id"]),
        ),
        types.FunctionDeclaration(
            name=RESTORE,
            description="Restore archived (deleted) assets so they work again. Give asset IDs or part of the name.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "asset_ids": types.Schema(type=array, items=types.Schema(type=string)),
                "name": types.Schema(type=string),
            }),
        ),
    ]


def _study_declarations(string, integer, boolean):
    obj = types.Type.OBJECT
    return [
        types.FunctionDeclaration(
            name="save_study_notes",
            description=("Save study notes for a subject so they can be used for quizzes later. Use it when the owner gives notes, a worksheet or a file and says to keep or "
                         "save it for a subject, or 'these are my science notes'. Give the notes in `text`, or set use_attached_file when the notes are in the file or picture "
                         "they just sent (the text is read from it, Japanese included). append adds to the notes already saved for that subject instead of replacing them."),
            parameters=types.Schema(type=obj, properties={
                "subject": types.Schema(type=string, description="The subject, e.g. science, 英語, history"),
                "text": types.Schema(type=string, description="The notes themselves, when they were typed in the chat"),
                "use_attached_file": types.Schema(type=boolean, description="True to take the notes from the file or picture they just sent"),
                "append": types.Schema(type=boolean, description="True to add to the existing notes"),
            }, required=["subject"])),
        types.FunctionDeclaration(name="list_study_notes", description="The subjects the owner has saved study notes for."),
        types.FunctionDeclaration(
            name="delete_study_notes", description="Delete the saved notes for a subject.",
            parameters=types.Schema(type=obj, properties={"subject": types.Schema(type=string)}, required=["subject"])),
        types.FunctionDeclaration(
            name="start_quiz",
            description=("Start a quiz that asks one question at a time. Use it for 'quiz me on science', 'test me on tomorrow's lessons', 'quiz me on this worksheet'. "
                         "subject can be a saved subject, 'today' or 'tomorrow' (the subjects of that day's timetable that have saved notes are used), or a topic. "
                         "Use source_text or use_attached_file to quiz from a worksheet or file they just sent. If there are no notes, the result says so: then ask whether "
                         "to quiz from general school knowledge (and call again with general_knowledge true if they agree). The result gives the first question: ask it exactly as written."),
            parameters=types.Schema(type=obj, properties={
                "subject": types.Schema(type=string, description="A saved subject, today, tomorrow, or a topic"),
                "count": types.Schema(type=integer, description="Number of questions, default 5, at most 15"),
                "source_text": types.Schema(type=string, description="Material to quiz from, when typed into the chat"),
                "use_attached_file": types.Schema(type=boolean, description="True to quiz from the file or picture they just sent"),
                "general_knowledge": types.Schema(type=boolean, description="True to quiz from general school knowledge when there are no notes"),
            }, required=["subject"])),
        types.FunctionDeclaration(
            name="answer_quiz",
            description=("Grade the owner's answer to the quiz question that is waiting. Call it whenever their message is an answer (or 'skip' / 'I don't know') while a quiz is "
                         "running, passing their words exactly. The result says whether it was right, the real answer, and the next question or the final score: relay it in "
                         "your own words and ask the next question exactly as written. Never grade an answer yourself."),
            parameters=types.Schema(type=obj, properties={"answer": types.Schema(type=string, description="Their answer, exactly as they wrote it")}, required=["answer"])),
        types.FunctionDeclaration(name="stop_quiz", description="Stop the running quiz (they said stop, enough, or quit)."),
    ]


def _digest_declarations(string, integer):
    obj = types.Type.OBJECT
    return [
        types.FunctionDeclaration(
            name="set_digest",
            description=("Post a short summary of what happened in a channel every day (the same as /digest add). Use it for 'summarise #general for me every evening'. "
                         "The summary covers the last 24 hours and is sent to the owner's DMs unless post_in names a channel."),
            parameters=types.Schema(type=obj, properties={
                "channel": types.Schema(type=string, description="The channel to read: #mention, ID or name"),
                "hour": types.Schema(type=integer, description="Hour of day, 0 to 23, Tokyo time (default 21)"),
                "post_in": types.Schema(type=string, description="A channel to post the digest in; leave empty for the owner's DMs"),
            }, required=["channel"])),
        types.FunctionDeclaration(name="list_digests", description="The channels that get a daily digest."),
        types.FunctionDeclaration(
            name="remove_digest", description="Stop the daily digest for a channel, or 'all'.",
            parameters=types.Schema(type=obj, properties={"channel": types.Schema(type=string)}, required=["channel"])),
        types.FunctionDeclaration(
            name="send_digest_now",
            description=("Summarise the last 24 hours of a channel right now and post it (the same as /digest now). Use it for 'what happened in #general today'. "
                         "The summary card follows your reply, so don't repeat it."),
            parameters=types.Schema(type=obj, properties={"channel": types.Schema(type=string, description="#mention, ID or name; empty for the channel you are talking in")})),
    ]


def _memory_declarations(string, integer):
    obj = types.Type.OBJECT
    return [
        types.FunctionDeclaration(
            name="remember",
            description=("Save a short fact about the owner or their projects to your long-term memory, so you still know it next week. Use it when they say "
                         "'remember', or share something lasting (a preference, a project, a name, a plan). Not for passing chatter. Write it as one short sentence."),
            parameters=types.Schema(type=obj, properties={"fact": types.Schema(type=string, description="One short sentence")}, required=["fact"])),
        types.FunctionDeclaration(
            name="forget", description="Delete saved memory notes that mention some words, when the owner asks you to forget something.",
            parameters=types.Schema(type=obj, properties={"about": types.Schema(type=string, description="Words from the note to forget")}, required=["about"])),
        types.FunctionDeclaration(
            name="set_reminder",
            description=("Set a reminder that messages the owner at a time. Give EITHER minutes_from_now OR at (their local time as YYYY-MM-DD HH:MM, 24-hour). "
                         "Work times out from the owner's local time given in the message. Don't ask for a time you can reasonably work out."),
            parameters=types.Schema(type=obj, properties={
                "text": types.Schema(type=string, description="What to remind them about, short, in plain words. Never just \"that\", \"it\" or \"again\": work out what they mean from the conversation (for \"remind me that again\" use the text of the reminder that just came)"),
                "minutes_from_now": types.Schema(type=integer, description="Minutes from now"),
                "at": types.Schema(type=string, description="Their local time, YYYY-MM-DD HH:MM"),
            }, required=["text"])),
        types.FunctionDeclaration(
            name="set_countdown",
            description=("Start (or move) a countdown to a day, like 'winter break is in 7 days' or 'sports day is on 3/14'. July counts the days down in the "
                         "morning briefing. Give EITHER days_from_now OR date (YYYY-MM-DD, or MM-DD for the next time it comes). Work the date out from today's date "
                         "in the message, don't ask for it when you can."),
            parameters=types.Schema(type=obj, properties={
                "name": types.Schema(type=string, description="What it counts down to, short, e.g. winter break"),
                "days_from_now": types.Schema(type=integer, description="Days until the day (0 = today)"),
                "date": types.Schema(type=string, description="The day, YYYY-MM-DD or MM-DD"),
            }, required=["name"])),
        types.FunctionDeclaration(
            name="list_countdowns",
            description="The owner's countdowns with how many days are left. Use it for 'how many days until winter break'."),
        types.FunctionDeclaration(
            name="remove_countdown", description="Remove a countdown by name, or 'all'.",
            parameters=types.Schema(type=obj, properties={"name": types.Schema(type=string)}, required=["name"])),
        types.FunctionDeclaration(
            name="send_briefing",
            description=("Post the morning briefing right now (countdowns, today's reminders and scheduled posts), the same as /briefing. A card with it follows "
                         "your reply, so don't repeat the details.")),
        types.FunctionDeclaration(
            name="list_reminders", description="List the owner's pending reminders."),
        types.FunctionDeclaration(
            name="cancel_reminder", description="Cancel pending reminders that mention some words, or 'all'.",
            parameters=types.Schema(type=obj, properties={"about": types.Schema(type=string)}, required=["about"])),
    ]
