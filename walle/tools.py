"""Tools the AI can call, so the owner never has to be told to run a slash command.

The declarations here only describe the tools to Gemini; main.py runs them (uploads and asset cards need Roblox and Discord).
"""

from google.genai import types

UPLOAD = "upload_asset"
SHOW = "show_assets"


SERVER_TOOLS = ("kick_member", "ban_member", "unban_member", "mute_member", "unmute_member", "create_channel", "delete_channel")


def declarations(assets: bool = True, server: bool = True) -> list[types.Tool]:
    string, integer, array = types.Type.STRING, types.Type.INTEGER, types.Type.ARRAY
    boolean, obj = types.Type.BOOLEAN, types.Type.OBJECT
    user = types.Schema(type=string, description="The member: their name, @mention or user ID")
    found = []
    if assets:
        found += _asset_declarations(string, integer, array)
    if server:
        found += [
            types.FunctionDeclaration(
                name="kick_member", description="Kick a member out of the server (they can rejoin). The owner must press a Confirm button before it happens.",
                parameters=types.Schema(type=obj, properties={"user": user, "reason": types.Schema(type=string)}, required=["user"])),
            types.FunctionDeclaration(
                name="ban_member", description="Ban a member from the server (by name, mention or ID, even if they left). The owner must press a Confirm button before it happens.",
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
                name="create_channel", description="Create a text channel, voice channel or category in the server.",
                parameters=types.Schema(type=obj, properties={
                    "name": types.Schema(type=string),
                    "kind": types.Schema(type=string, enum=["text", "voice", "category"], description="text (default), voice or category"),
                    "category": types.Schema(type=string, description="Put it under this existing category, if they said")}, required=["name"])),
            types.FunctionDeclaration(
                name="delete_channel", description="Delete a channel. The owner must press a Confirm button before it happens.",
                parameters=types.Schema(type=obj, properties={"channel": types.Schema(type=string, description="Channel name, #mention or ID")}, required=["channel"])),
        ]
    return [types.Tool(function_declarations=found)] if found else []


def _asset_declarations(string, integer, array):
    return [
        types.FunctionDeclaration(
            name=UPLOAD,
            description=(
                "Prepare an upload of the picture(s) the owner attached to Roblox as a group asset: it posts a preview with an Upload button they must press. Use it whenever they ask to upload, "
                "save, make or turn a picture into a decal or image. It uses the PNG/JPEG pictures attached to their latest "
                "message, or else the ones they sent most recently. Pick sensible defaults instead of asking: Decal unless "
                "they said image, Private unless they said open use, and a short name from what they said or from the picture."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "kind": types.Schema(type=string, enum=["Decal", "Image"], description="Decal (default) or Image"),
                "name": types.Schema(type=string, description="Display name, at most 50 characters"),
                "access": types.Schema(type=string, enum=["Private", "Open Use"], description="Requested access, Private by default"),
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
                "kind": types.Schema(type=string, enum=["Decal", "Image"], description="Only this kind, if they said"),
                "count": types.Schema(type=integer, description="How many of the newest to show, 1 to 5 (default 5)"),
            }),
        ),
    ]
