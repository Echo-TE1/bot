"""Tools the AI can call, so the owner never has to be told to run a slash command.

The declarations here only describe the tools to Gemini; main.py runs them (uploads and asset cards need Roblox and Discord).
"""

from google.genai import types

UPLOAD = "upload_asset"
SHOW = "show_assets"


def declarations() -> list[types.Tool]:
    string, integer, array = types.Type.STRING, types.Type.INTEGER, types.Type.ARRAY
    return [types.Tool(function_declarations=[
        types.FunctionDeclaration(
            name=UPLOAD,
            description=(
                "Upload the picture(s) the owner attached to Roblox as a group asset. Use it whenever they ask to upload, "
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
    ])]
