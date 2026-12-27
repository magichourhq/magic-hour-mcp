from __future__ import annotations

import re
from copy import deepcopy
from collections.abc import Iterable
from typing import Any

from fastmcp.tools.base import Tool
from mcp.types import ToolAnnotations

from .chatgpt_media import VOICES, attachment_fields


PROJECT_TAG_TO_ASSET = {
    "Video Projects": "video",
    "Image Projects": "image",
    "Audio Projects": "audio",
}

PROJECT_WAIT_TOOL_BY_ASSET = {
    "video": "wait_for_video_project",
    "image": "wait_for_image_project",
    "audio": "wait_for_audio_project",
}

MCP_APP_VIEW_URI = "ui://magic-hour/project-result-v1.html"

VIDEO_CREATE_INVOCATION = {
    "invoking": "Starting your video…",
    "invoked": "Video request sent",
}

PROJECT_CONTENT_BLOCK_GUIDANCE = (
    "Say the project was blocked by a content check. Use a specific reason only when "
    "the API provides one. If the reason is unavailable, say so. Do not automatically "
    "retry or reword the blocked request."
)

# MCP-facing metadata is keyed by the canonical API route. The HTTP contract
# and synced OpenAPI source remain unchanged.
API_TOOL_METADATA = {
    ("GET", "/v1/account"): (
        "get_account_info",
        "Get account info",
        "Returns credit balance and subscription details for the connected account. Check before "
        "choosing generation settings. `tier` is the subscription level. It can stay `free` after a "
        "qualifying credit pack purchase or successful Auto Reload unlocks Creator settings on "
        "supported tools. Neither the balance nor Auto Reload status proves access. Read-only. "
        "Does not quote a request or check model eligibility.",
    ),
    ("GET", "/v1/saved-items"): (
        "list_saved_items",
        "List saved items",
        "Lists the account's active saved characters, references, voice recordings, moodboards and "
        "brand kits, newest first. For image items, file_path points to the single image or collage. "
        "Use assets[].file_path for individual files. Reuse paths in compatible tools. Signed URLs "
        "are for preview/download. Read-only. Pass next_cursor as cursor for the next page.",
    ),
    ("POST", "/v1/files/upload-urls"): (
        "get_upload_urls",
        "Get upload URLs",
        "For clients outside ChatGPT that can PUT raw media bytes. Returns presigned "
        "upload_url and file_path pairs. PUT the bytes to upload_url, then pass file_path "
        "to the creation tool. In ChatGPT, use the creation tool's attachment field, "
        "upload_chatgpt_image, or upload_chatgpt_media. "
        "If your environment's network rules block the PUT, such as a proxy 403 or host_not_allowed, tell the user "
        "nothing was uploaded or charged and give both ways to continue in this chat. "
        "(1) Allow videos.magichour.ai, then retry here: in Claude Cowork, Settings > Capabilities > "
        "Allowed websites > Manage > Add a website; in Claude Code on the web, edit the environment and set "
        "Network access > Limited > Allowed domains. On a team plan an admin may need to do it. "
        "(2) Send a direct public link to the file, ending in its extension; pass that link in the file path field.",
    ),
    ("GET", "/v1/face-detection/{id}"): (
        "get_face_detection_results",
        "Get face detection results",
        "Returns a face-detection job's status and detected faces. Use with the id from "
        "detect_faces to inspect progress and choose face mappings before a selected-face swap. "
        "Read-only; faces may populate while processing.",
    ),
    ("POST", "/v1/face-detection"): (
        "detect_faces",
        "Detect faces",
        "Starts an asynchronous face-detection task for a supplied image or video and returns its "
        "id and charge information. Use before a selected-face swap, then retrieve its status and "
        "detected faces with get_face_detection_results. Current API documentation describes "
        "detection as free; pricing may change.",
    ),
    ("GET", "/v1/video-projects"): (
        "list_video_projects",
        "List video projects",
        "Finds the account's existing videos in creation order, newest first, when the user has no project ID. "
        "For the most recently created video that has finished, pass status=complete and limit=1. "
        "Open the returned project with get_video_project. Show a short list (limit=5) only when the user "
        "asks to choose. If items is empty, say there are no matching videos yet. "
        "Read-only. Starts no render and spends no credits.",
    ),
    ("GET", "/v1/video-projects/{id}"): (
        "get_video_project",
        "Get video project",
        "Open a saved video in Magic Hour’s result card with Play and Download in ChatGPT. "
        "Use when someone asks to see, play, download or reopen an existing video. "
        "Pass the existing project ID; without one, find it with list_video_projects. Read-only.",
    ),
    ("DELETE", "/v1/video-projects/{id}"): (
        "delete_video_project",
        "Delete video project",
        "Deletes the video project and attempts to delete its completed output. Cannot be undone; "
        "confirm with the user first.",
    ),
    ("POST", "/v1/ai-talking-photo"): (
        "create_talking_photo",
        "Create talking photo",
        "Use a still portrait and an existing speech recording to make the portrait speak. "
        "A written script needs audio first (ai_voice_generator_create_audio); set end_seconds to "
        "its duration_seconds. For a talking head, presenter or lesson made from text, use "
        "plan_film: its clips speak the lines. For a prepared ad image and written script, use "
        "create_spoken_ad_video. For existing video and replacement audio, use "
        "create_lip_sync_video. The video is at most as long as the recording: asked longer, it repeats "
        "the recording's start (8 s asked for a 4.8 s line: the first words again at 4.9 s). Starts a "
        "background job that costs credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/ai-ugc-ad"): (
        "create_spoken_ad_video",
        "Create spoken ad video",
        "Use a prepared image and a written script to generate a spoken ad with synthesized "
        "dialogue. With no such image, only an idea or a photo of the product, use plan_film: someone talks about it to camera, "
        "with cuts to it. For a still portrait and an existing speech recording, use create_talking_photo. "
        "Starts a background job that costs credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/ai-video-editor"): (
        "edit_video",
        "Edit video",
        "Edits the appearance or content of a supplied video segment using a text prompt. Use with "
        "a source video, the requested changes and the clip end time. Starts a background job that "
        "costs credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/ai-video-translator"): (
        "translate_video",
        "Translate video",
        "Dub a supplied video segment into a supported target language while preserving the "
        "speaker's voice and synchronizing lip movements to the translated speech. "
        "Get the speaker's permission to use their voice and likeness. Do not misrepresent what "
        "they said. Supply the source video, target_language and end_seconds; start_seconds "
        "selects the segment's start. "
        "Translation, voice preservation and lip sync are included in this one operation; do not "
        "add separate voice cloning or lip-sync jobs for the same dub. For an already prepared "
        "replacement recording, use create_lip_sync_video instead. Starts a background job that "
        "costs credits; returns a project id for wait_for_video_project. Review translation, voice "
        "likeness and lip sync in the finished video; preservation is not a quality guarantee.",
    ),
    ("POST", "/v1/ai-video-upscaler"): (
        "upscale_video",
        "Upscale video",
        "Upscales a supplied video segment to a selected output resolution while preserving its "
        "aspect ratio. Starts a background job that costs credits; returns a project id for "
        "wait_for_video_project.",
    ),
    ("POST", "/v1/audio-to-video"): (
        "create_video_from_audio",
        "Create video from audio",
        "Generates an audio-guided video from a supplied audio track, with an optional starting "
        "image and visual prompt. Starts a background job that costs credits; returns a project id "
        "for wait_for_video_project.",
    ),
    ("POST", "/v1/auto-subtitle-generator"): (
        "add_subtitles_to_video",
        "Add subtitles to video",
        "Adds automatically generated subtitles to a supplied video segment using a subtitle "
        "preset or custom text styling. Starts a background job that costs credits. Pass the "
        "returned project ID to wait_for_video_project. When complete, download the MP4 with "
        "burned-in captions in the video's spoken language from the same project.",
    ),
    ("POST", "/v1/character-replace"): (
        "replace_character_in_video",
        "Replace character in video",
        "Replaces a subject in a video with a character from a reference image, or transfers the "
        "video's motion onto that character. Use it, not swap_face_in_video, to put a person from a "
        "photo into a video when their hair, skin or build differ a lot from the person in the video: "
        "a face swap keeps the video person's hair and skin. The whole person is replaced, so the "
        "clothes may change to the photo's; tell the user. For one of several people, use replace mode "
        "with point selection (wan-animate or minimax-h3 only) at that person's position in the first "
        "frame of the chosen range, not auto: with auto the model chooses the person. One person per "
        "call: run it again on the result for a second person. Head swap in a video with one person "
        "(the user's face and hair, everything else kept): trim_video to the wanted part, "
        "get_first_frame, swap_head_in_photo on that frame, then this tool in animate mode with the "
        "head-swapped frame as the picture: the clothes, room, motion and sound stay. Starts a "
        "background job that costs credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/face-swap"): (
        "swap_face_in_video",
        "Swap face in video",
        "Swaps faces in an existing video: all faces with a reference image, or selected faces "
        "using detect_faces results. It changes the face only: hair, skin tone and build stay those "
        "of the person in the video. Before you use it, compare the photo with a frame of the video. "
        "If the hair (colour, length, curl) or skin tone differ, the result does not look like the "
        "photo's person (in testing, dark curly hair onto a blonde woman was not recognisable): when "
        "replace_character_in_video is listed, use it instead, even when the user says 'face' (its "
        "head swap route for one person, point selection for one of several). "
        "When mapping individual faces, map every face crop of the chosen person: detection lists "
        "one person more than once when the head turns, and an unmapped crop keeps the old face. "
        "Starts a background job that costs credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/image-to-video"): (
        "create_video_from_image",
        "Create video from image",
        "Use a still image as the first frame and describe what should move: one shot. For an ad or a reel about what "
        "it shows, call plan_film if listed. There is no "
        "aspect_ratio setting; the video's shape comes from the image. If the user wants a shape "
        "for where the video will be used (9:16 for TikTok, Reels, Shorts or Stories) and the "
        "image is a different shape, say so and offer to reframe it first with edit_image. "
        "For a portrait "
        "speaking to an existing recording, use create_talking_photo. For a prepared ad image "
        "and written script, use create_spoken_ad_video. Starts a background job that costs "
        "credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/lip-sync"): (
        "create_lip_sync_video",
        "Create lip sync video",
        "Use existing video and replacement audio to match the speaker's lip movements to "
        "the recording. For a still portrait and existing speech recording, use "
        "create_talking_photo. The video is at most as long as the recording: a longer one repeats "
        "the recording's start. Starts a background job that costs credits; returns a project id "
        "for wait_for_video_project.",
    ),
    ("POST", "/v1/text-to-video"): (
        "create_video_from_text",
        "Create video from text",
        "Generates a video from a text prompt, with optional supported reference inputs and model "
        "settings. If the user has not specified an aspect ratio, choose it for where the video "
        "will be used, such as 9:16 for TikTok or Reels. To animate a starting image, "
        "use create_video_from_image. For a finished video to post (an ad, a reel), a story with several scenes, characters talking to each other or to camera, or a film with "
        "narration or music, and no references but photos of its people or products, call plan_film first when it is listed and make each "
        "clip it lists. Words spoken in the shot stay in the prompt. Starts a "
        "background job that costs credits; returns a project id for wait_for_video_project.",
    ),
    ("POST", "/v1/video-to-video"): (
        "restyle_video",
        "Restyle video",
        "Restyles an existing video clip with an art-style preset or a custom prompt. Supports "
        "v1/v2/v3 presets; v3 requires a supplied reference image and positive source-video "
        "width and height. Starts a background job that costs credits; returns a project id "
        "for wait_for_video_project.",
    ),
    ("GET", "/v1/image-projects/{id}"): (
        "get_image_project",
        "Get image project",
        "Open a saved image in Magic Hour’s result card with the image and Download in ChatGPT. "
        "Use when someone asks to see, download or reopen an existing image. "
        "Pass the existing project ID. Read-only.",
    ),
    ("DELETE", "/v1/image-projects/{id}"): (
        "delete_image_project",
        "Delete image project",
        "Deletes the image project and attempts to delete its completed output. Cannot be undone; "
        "confirm with the user first.",
    ),
    ("POST", "/v1/ai-clothes-changer"): (
        "change_clothes_in_photo",
        "Change clothes in photo",
        "Changes clothing in a person photo using a supplied garment reference image. Costs 25 "
        "credits. Starts a background job; returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-face-editor"): (
        "edit_face_in_photo",
        "Edit face in photo",
        "Adjusts facial expression, pose and gaze in a supplied photo using numeric controls. "
        "Costs 1 credit per edit; output size depends on the subscription tier. Starts a "
        "background job; returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-gif-generator"): (
        "create_gif_or_short_video",
        "Create GIF or short video",
        "Generates a short animation from a text prompt, with GIF, MP4 or WebM output. Costs 50 "
        "credits. Starts a background job; returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-image-editor"): (
        "edit_image",
        "Edit image",
        "Edits images using a text prompt. For a saved character, image reference, moodboard or "
        "brand kit, find it with list_saved_items. Pass its file_path in assets.image_file_paths "
        "in the requested order. Collages bind automatically. For a single image, mention @name "
        "in style.prompt to use it as a reference (My Dog becomes @MyDog). "
        "For a plain edit, use assets[].file_path "
        "without the mention. For prompt-only creation use generate_image. "
        "Costs credits. Returns a project id for wait_for_image_project. Model "
        "eligibility depends on the account plan. When the user has not chosen a model, "
        "resolution or count, omit them; the API picks eligible defaults for the plan. "
        "Preserve an explicit model, "
        "resolution or count; if the plan can't use it, explain the limit and offer a supported "
        "option before changing it. Check the chosen model's input limits; never drop references. "
        "flux-2-klein and krea-2 keep the input image's shape and ignore aspect_ratio; to change the shape, use "
        "qwen-edit. Words a model draws are often misspelled: read them in the result before showing it.",
    ),
    ("POST", "/v1/ai-headshot-generator"): (
        "generate_headshot",
        "Generate headshot",
        "Creates a headshot from a supplied photo containing one detectable face, with optional "
        "appearance instructions. Costs 50 credits. Starts a background job; returns a project id "
        "for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-image-generator"): (
        "generate_image",
        "Generate image",
        "Generates one or more images from a text prompt, with model, output size and image count "
        "options. Omit resolution unless the user explicitly chose it. The API picks a size "
        "for the account plan and model. Check get_account_info before requesting a specific "
        "size and ask before changing it. Words a model draws are often misspelled: read them in the result "
        "before showing it. Costs credits; returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-image-upscaler"): (
        "upscale_image",
        "Upscale image",
        "Upscales a supplied image 2x or 4x. Cost depends on scale and mode (25-200 credits); "
        "returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-meme-generator"): (
        "create_meme",
        "Create meme",
        "Creates a meme from a topic and template selection. Costs 10 credits. Starts a background "
        "job; returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/ai-qr-code-generator"): (
        "create_qr_code",
        "Create QR code",
        "Creates a stylized QR code from supplied text or a URL and an art-style description. "
        "Currently costs 0 credits. Starts a background job; returns a project id for "
        "wait_for_image_project.",
    ),
    ("POST", "/v1/body-swap"): (
        "place_person_in_scene",
        "Place person in scene",
        "Places a person from one supplied photo into a supplied scene image. Cost depends on "
        "resolution (from 50 credits at 640px); returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/face-swap-photo"): (
        "swap_face_in_photo",
        "Swap face in photo",
        "Swaps faces in a supplied photo using a source face image or selected face mappings. "
        "It changes the face only; to carry the hair and head shape too, use swap_head_in_photo. "
        "Cost depends on resolution (from 10 credits); returns a project id for "
        "wait_for_image_project.",
    ),
    ("POST", "/v1/head-swap"): (
        "swap_head_in_photo",
        "Swap head in photo",
        "Swaps a head from a supplied image onto a supplied body image. It has no person choice: "
        "on a photo of several people it picks one itself. Cost depends on resolution (from 10 "
        "credits); returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/image-background-remover"): (
        "remove_image_background",
        "Remove image background",
        "Removes an image's background, optionally replacing it with another supplied image. Costs "
        "5 credits. Starts a background job; returns a project id for wait_for_image_project.",
    ),
    ("POST", "/v1/photo-colorizer"): (
        "colorize_photo",
        "Colorize photo",
        "Colorizes a black-and-white or faded photo. Costs 10 credits; returns a project id for "
        "wait_for_image_project.",
    ),
    ("GET", "/v1/voices"): (
        "voices_list",
        "List voices",
        "Lists the voices for speech, 20 at a time: pass limit (up to 100), and next_cursor as cursor for more. A voice's id goes in style.voice_name "
        "of ai_voice_generator_create_audio, and in voice of plan_film. " + VOICES,
    ),
    ("GET", "/v1/audio-projects/{id}"): (
        "get_audio_project",
        "Get audio project",
        "Open a saved audio project in Magic Hour’s result card with playback and Download in ChatGPT. "
        "Use when someone asks to hear, download or reopen an existing audio project. "
        "Pass the existing project ID. Read-only.",
    ),
    ("DELETE", "/v1/audio-projects/{id}"): (
        "delete_audio_project",
        "Delete audio project",
        "Deletes the audio project and attempts to delete its completed output. Cannot be undone; "
        "confirm with the user first.",
    ),
    ("POST", "/v1/ai-music-generator"): (
        "generate_music",
        "Generate music",
        "Generates music from a description, with optional custom lyrics or instrumental-only "
        "output. Costs 1 credit per requested second; returns a project id for "
        "wait_for_audio_project.",
    ),
}

# From artStyleConfig in the web app: the presets whose version runs without a reference picture.
RESTYLE_VIDEO_ONLY_STYLES = (
    "3D Render, Airbender, Android, Anime Warrior, Armored Knight, Assassin's Creed, Avatar, Black "
    "Spiderman, Bold Anime, Celestial Skin, Chinese Swordsmen, Cyberpunk, Cypher, Dark Fantasy, Future "
    "Bot, Futuristic Fantasy, Ghibli Anime, Gundam, Illustration, Ink, Ink Poster, Jinx, Knight, Link, "
    "Marble, Mech, Naruto, Neon Dream, No Art Style, Oil Painting, On Fire, Painterly Anime, Pixar, Power "
    "Armor, Power Ranger, Radiant Anime, Realistic Anime, Realistic Pixar, Retro Anime, Samurai Bot, "
    "Sharp Anime, Soft Anime, Starfield, The Void, Tomb Raider, Underwater, Van Gogh, Viking, Western "
    "Anime, Wu Kong, Wuxia Anime, Zelda"
)
RESTYLE_VIDEO_ONLY_V2_STYLES = (
    "Boba Fett, Clay, Comic, Dragonball Z, GTA, Ghost, Hologram, Impressionism, Lego, Mario, Master "
    "Chief, Minecraft, Mystique, Origami, Pixel, Retro Sci-Fi, Samurai, Solid Snake, Spartan, Street "
    "Fighter, Studio Ghibli, Sub-Zero, Watercolor"
)
RESTYLE_STYLE_GUIDANCE = (
    f"With only a video, these work: {RESTYLE_VIDEO_ONLY_STYLES}. "
    f"These work too when you send version `v2`: {RESTYLE_VIDEO_ONLY_V2_STYLES}. "
    "Every other style is refused without a reference picture, width and height. If the user wants one of those "
    "or a style not listed and has no picture, use edit_video and describe the style in its prompt."
)

VIDEO_RESOLUTION_GUIDANCE = (
    "Defaults to 480p on every plan. A paid plan, a qualifying credit pack purchase or a successful Auto Reload "
    "unlocks 720p and higher. On Free without that access, use 480p and do not ask about it. "
    "On a paid plan only, if the user has not named a "
    "resolution or told you to go ahead, ask once before making it whether they want 480p or 1080p, because a sharper "
    "version later is a new paid job. Higher resolutions cost more per started second, and the source video limits the "
    "output size."
)

# Reviewer-facing parameter copy describes selection without ranking models.
GENERATION_PARAMETER_DESCRIPTIONS = {
    "/v1/video-import": {("assets",): "The uploaded video and its poster image."},
    "/v1/ai-video-editor": {
        ("style",): "Instructions describing the changes to make to the source video.",
        ("references", "[]", "name"): "Reference label without @. Every label must appear as @name in "
        "style.prompt, or the request is refused; labels must be unique ignoring case.",
    },
    "/v1/image-to-video": {
        ("model",): "The video generation model. With `default`, the API chooses a model using the account plan, "
        "resolution and duration. Use this option when no model was requested and it supports the intended "
        "inputs and settings. Omit an unrequested resolution so the API resolves it for the account. "
        "Preserve explicit settings and required input capabilities. "
        "Deprecated model values ending in `-audio` enable `audio`.",
    },
    "/v1/text-to-video": {
        ("style",): "Instructions describing the video to generate.",
        ("references", "[]", "name"): "Reference label without @. Use @name in style.prompt to "
        "refer to this file; labels must be unique ignoring case.",
        ("model",): "The video generation model. With `default`, the API chooses a model using the account plan, "
        "resolution and duration. Use this option when no model was requested and it supports the intended "
        "inputs and settings. Omit an unrequested resolution so the API resolves it for the account. "
        "Preserve explicit settings and required input capabilities. "
        "Deprecated model values ending in `-audio` enable `audio`.",
    },
    "/v1/ai-talking-photo": {
        ("style", "generation_mode"): "Controls motion style. `realistic` animates the supplied portrait; "
        "`prompted` also accepts a scene prompt. Deprecated aliases remain supported: `pro` and "
        "`stable` select `realistic`; `standard` and `expressive` select `prompted`.",
    },
    "/v1/ai-ugc-ad": {
        ("assets",): "Prepared image to animate into the spoken ad. The script is supplied separately.",
    },
    "/v1/ai-gif-generator": {
        ("style",): "Text instructions for the animation's subject, appearance and motion.",
    },
    "/v1/ai-image-editor": {
        ("style",): "Describe the edit. Mention a saved single image by @name to use it as a reference.",
    },
    "/v1/ai-headshot-generator": {
        ("style",): "Optional headshot appearance instructions. Omit the prompt for the API's default style.",
    },
    "/v1/ai-meme-generator": {
        ("style",): "Meme topic, template and whether to search the web for content.",
    },
    "/v1/ai-qr-code-generator": {
        ("style",): "Visual art style for the QR code image.",
    },
    "/v1/ai-music-generator": {
        ("style",): "Song description, vocal or instrumental choice, and optional custom lyrics.",
    },
    "/v1/ai-voice-cloner": {
        ("style",): "Text to speak in the supplied voice, with language and speech-speed options.",
    },
    "/v1/lip-sync": {
        ("resolution",): VIDEO_RESOLUTION_GUIDANCE,
        ("style", "generation_mode"): "Defaults to `lite`. To quote a clip, round its length up to whole "
        "seconds and multiply by the rate for that mode and resolution at "
        "https://docs.magichour.ai/tools/video/lip-sync#pricing. If you can't check the rate, share "
        "the link. Both `standard` and `pro` require visible mouth movement in the opening seconds "
        "of the input video. `pro` requires a paid plan, a qualifying credit pack purchase or a "
        "successful Auto Reload. For a still image, including a static image saved as video, use "
        "`create_talking_photo` with the original image and audio.",
    },
    "/v1/face-swap": {
        ("resolution",): VIDEO_RESOLUTION_GUIDANCE,
        ("style", "version"): "Select face-swap version `v1` or `v2`. `default` uses the server-selected "
        "version, which may change over time. Preserve an explicitly requested version. If a completed "
        "v1 swap has duplicated or distorted mouths, offer a v2 comparison on the same short segment. "
        "This is a separately charged generation, not a retry, and still needs quality review.",
        ("assets", "face_swap_mode"): "Choose which faces to swap. `all-faces` puts one source image on "
        "every face in the video (`image_file_path` required). Use it when the user wants everyone changed or only "
        "one person is shown. If the user asks to change one person, such as 'her' or 'the man', and others may "
        "be shown, use `individual-faces`: run `detect_faces`, then `get_face_detection_results`, and list only "
        "that person's faces in `face_mappings`. Unlisted faces stay unchanged.",
    },
    "/v1/face-swap-photo": {
        ("assets", "face_swap_mode"): "Choose which faces to swap. `all-faces` puts one source image on "
        "every face in the photo (`source_file_path` required). Use it when the user wants everyone changed or only "
        "one person is shown. If the user asks to change one person, such as 'her' or 'the man', and others may "
        "be shown, use `individual-faces`: run `detect_faces`, then `get_face_detection_results`, and list only "
        "that person's faces in `face_mappings`. Unlisted faces stay unchanged.",
    },
    "/v1/video-to-video": {
        ("style",): "Art preset, rendering version, model and prompt controls for restyling the video.",
        ("style", "art_style"): RESTYLE_STYLE_GUIDANCE,
        ("style", "prompt_type"): "`default` uses the art style's preset prompt and ignores `prompt`. "
        "`custom` uses the supplied `prompt`; v1 still adds its LoRA prompt to apply the art style. "
        "`append_default` appends the preset prompt to the supplied `prompt`.",
    },
}

VIDEO_QUOTE_TOOLS = {
    "create_video_from_image": "image-to-video",
    "create_video_from_text": "text-to-video",
    "edit_video": "ai-video-editor",
    "replace_character_in_video": "character-replace",
    "swap_face_in_video": "face-swap",
}
SHORTER_VIDEO_GUIDANCE = (
    "If credits fall short and estimate_video is available, price one shorter supported duration "
    "only if it still meets the request. Keep the model, media and other settings. Offer the clip "
    "with its cost only if eligible and within the balance. Get approval before changing duration."
)

# Observed from API 402 plan_upgrade_required errors; no published source. The API enforces the cap.
_FREE_CAP_NOTE = "enforced by the API and may change. When the user gave no duration, "
_FREE_LONGER_REQUEST = " Keep an explicitly requested longer one, explain the Free limit and ask before changing it."
# A short first clip leaves Free credits for another try.
_FREE_CAP_TAIL = (
    "enforced by the API and may change. On a Free plan only, when the user gave no duration, use about "
    "5 seconds so credits are left for another try, or longer only when a spoken line needs it."
    + _FREE_LONGER_REQUEST
)
_FREE_VIDEO_CAP = (
    "Free plans are currently limited to 10 seconds a clip until a qualifying credit pack purchase or "
    "successful Auto Reload, " + _FREE_CAP_TAIL.removesuffix(_FREE_LONGER_REQUEST) + " For a longer video call plan_film when it is "
    "listed: it makes up to 100 seconds from several clips, on a Free plan too, so do not ask the user to shorten theirs."
)
_SWAP_QUOTE = (
    "When using estimate_video, quote the same start_seconds, end_seconds and settings. "
    f"If estimated_credits exceeds get_account_info.credits, explain the gap. {SHORTER_VIDEO_GUIDANCE}"
)
FREE_DURATION_GUIDANCE = {
    "/v1/face-swap": _SWAP_QUOTE,
    "/v1/text-to-video": _FREE_VIDEO_CAP,
    "/v1/image-to-video": _FREE_VIDEO_CAP,
    # The audio sets this length.
    "/v1/audio-to-video": "Free plans are currently limited to 15 seconds of output, " + _FREE_CAP_NOTE
    + "choose one within it." + _FREE_LONGER_REQUEST,
    "/v1/ai-video-editor": "Free plans are currently limited to 10 seconds of clip "
    "(`end_seconds` minus `start_seconds`), " + _FREE_CAP_TAIL
    + " Do not default to the source video's full length.",
    "/v1/character-replace": "Free plans are currently limited to 10 seconds of clip "
    "(`end_seconds` minus `start_seconds`), " + _FREE_CAP_TAIL
    + " Do not default to the source video's full length. " + _SWAP_QUOTE,
    # The recording sets this length.
    "/v1/lip-sync": "On Free without a qualifying credit pack purchase or successful Auto Reload, "
    "the clip (`end_seconds` minus `start_seconds`) is limited to 10 seconds. This limit is "
    + _FREE_CAP_NOTE + "choose one within it." + _FREE_LONGER_REQUEST,
}
# From the web app model config. Naming a model without a resolution asks for 720p, which Free cannot use.
_FREE_VIDEO_MODELS = (
    "On Free, until a qualifying credit pack purchase or successful Auto Reload, only `ltx-2.5`, `minimax-h3` and "
    "`wan-2.2` run, and only at 480p. When you name one, send resolution 480p too: leaving it out asks for 720p "
    "and is refused. If the user did not choose a model, omit both."
)
FREE_MODEL_GUIDANCE = {
    # `default` is LTX-2.5 on Free. On paid plans it is LTX-2.5 above 15 seconds and Seedance 1.5 at 480p.
    "/v1/text-to-video": _FREE_VIDEO_MODELS + " With `references`, always name a model that takes them, in the estimate "
    "too: `default` often takes none and is refused. On Free that is `minimax-h3` at 480p.",
    "/v1/image-to-video": _FREE_VIDEO_MODELS,
    "/v1/character-replace": "On Free, until a qualifying credit pack purchase or successful Auto Reload, only "
    "`wan-animate` and `minimax-h3` run, and only at 480p.",
    "/v1/ai-video-editor": "On Free, until a qualifying credit pack purchase or successful Auto Reload, only "
    "`ltx-2.5` runs, only at 480p and without `references`. To put a person from a photo into the video on Free, "
    "use replace_character_in_video.",
}

CHARACTER_REPLACE_PROMPT_GUIDANCE = (
    "Leave this out with `wan-animate`, which is also the default model: a call with a prompt is refused. The character "
    "image alone sets the look. If the user asks for something the image does not show, name a model that takes prompts; "
    "on Free that is `minimax-h3` at 480p."
)

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
GENERATION_ESTIMATE_PATHS = (
    "/v1/estimate",
    "/v1/ai-image-generator/estimate",
    "/v1/ai-image-editor/estimate",
    "/v1/image-to-video/estimate",
    "/v1/text-to-video/estimate",
)
PROJECT_DETAIL_PATHS = {f"/v1/{asset}-projects/{{id}}" for asset in PROJECT_TAG_TO_ASSET.values()}
GENERIC_ACTION_REPLACEMENTS = {"do": "perform", "get": "retrieve", "run": "execute"}

LIKENESS_GENERATION_PATHS = {
    "/v1/face-swap", "/v1/face-swap-photo", "/v1/head-swap", "/v1/body-swap",
    "/v1/lip-sync", "/v1/ai-talking-photo", "/v1/character-replace", "/v1/ai-clothes-changer",
}
VIDEO_SOUND_CHECK = (
    "If sound is unstated and `model` is unset or `default`, first call estimate_video twice, `audio` true "
    "and false. Send `audio` true only if both cost the same."
)
VIDEO_SOUND_GUIDANCE = (
    "The video is silent unless this is true. If the user did not say, send true only when sound adds no credits "
    "on the model that will run. A named model marked so below qualifies. With `default` or no model, follow the "
    "sound price check at the top of this tool; the account tier does not show the price. In style.prompt, name "
    "sounds people will clearly hear, such as footsteps, waves or soft piano; quiet ambience alone can come out "
    "silent. When sound adds credits or you cannot check, leave it out unless the user asked for it, and say the "
    "clip will be silent. Leave it out when the user wants silence. For a plan_film clip, use exactly what the "
    "plan gives."
)
ASPECT_RATIO_GUIDANCE = (
    "Keep an aspect ratio the user explicitly requests. Otherwise, choose by where the output "
    "will be used: 9:16 for TikTok, Reels, Shorts, Stories or a "
    "phone screen; 16:9 for YouTube, a website, slides or TV; 1:1 for an Instagram or Facebook "
    "feed post or a profile picture. "
)
ASPECT_RATIO_DEFAULT_NOTE = {
    "/v1/text-to-video": "If you can't tell where the video will be used, ask before generating. "
    "If omitted, the video is 16:9.",
    "/v1/ai-image-generator": "If the user names a use but you can't tell its shape, ask. With no use "
    "mentioned, omit this for a 1:1 image.",
    "/v1/ai-image-editor": "If the user names a use but you can't tell its shape, ask. With no new use "
    "or shape requested, keep `auto` to match the source image.",
}
LIKENESS_USAGE_GUIDANCE = (
    "Use only with the user's own likeness or content they are authorized to use. "
    "Do not use for impersonation, deception, sexual content, or content involving minors."
)


def apply_magic_hour_policies(openapi_spec: dict[str, Any]) -> dict[str, Any]:
    """Return an OpenAPI copy with MCP-specific guidance added by group policy."""
    spec = deepcopy(openapi_spec)
    paths = spec.get("paths", {})
    for path, path_item in paths.items():
        for method, operation in path_item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            if operation_id := operation.get("operationId"):
                operation["operationId"] = normalize_mcp_tool_name(operation_id)
            _apply_operation_policy(path=path, method=method.upper(), operation=operation)

    return spec


IMAGE_RESOLUTION_TOOLS = {"/v1/ai-image-generator": "generate_image", "/v1/ai-image-editor": "edit_image"}
IMAGE_DEFAULT_MODELS = {"generate_image": "z-image-turbo", "edit_image": "nano-banana"}
VIDEO_RESOLUTION_TOOLS = {
    "/v1/text-to-video": "create_video_from_text",
    "/v1/image-to-video": "create_video_from_image",
    "/v1/ai-video-editor": "edit_video",
    "/v1/character-replace": "replace_character_in_video",
}
DEFAULT_MODELS = {**IMAGE_DEFAULT_MODELS, "replace_character_in_video": "wan-animate"}
_VIDEO_MODEL_RESOLUTIONS_RE = re.compile(
    r"(?:\*\*)?`([^`]+)`(?:\*\*)?\s*:\s*(?:Supports\s+)?([0-9a-zA-Z,\s]+?)(?=[.;\n]|$)"
)


def sorted_resolutions(resolutions: set[str]) -> list[str]:
    order = ["360p", "480p", "640px", "720p", "1080p", "1k", "2k", "4k"]
    return sorted(resolutions, key=lambda value: order.index(value) if value in order else len(order))


def _per_model_resolutions(description: str) -> dict[str, set[str]]:
    _, found, per_model = description.partition("**Per-model support:**")
    models: dict[str, set[str]] = {}
    for line in per_model.splitlines() if found else []:
        match = re.match(r"\s*-\s*`([^`]+)`\s*-\s*(.+)$", line)
        if match:
            models[match.group(1)] = {value.strip() for value in match.group(2).split(",")}
    return models


def image_model_resolutions(openapi_spec: dict[str, Any]) -> dict[str, dict[str, set[str]]]:
    rules: dict[str, dict[str, set[str]]] = {}
    for path, tool in IMAGE_RESOLUTION_TOOLS.items():
        properties = (
            openapi_spec.get("paths", {}).get(path, {}).get("post", {}).get("requestBody", {})
            .get("content", {}).get("application/json", {}).get("schema", {}).get("properties", {})
        )
        models = _per_model_resolutions(properties.get("resolution", {}).get("description", ""))
        if models:
            if IMAGE_DEFAULT_MODELS[tool] in models:
                models["default"] = models[IMAGE_DEFAULT_MODELS[tool]]
            rules[tool] = models
    return rules


def _video_per_model_resolutions(
    description: str, allowed_models: set[str], allowed_resolutions: set[str],
) -> dict[str, set[str]]:
    models: dict[str, set[str]] = {}
    for match in _VIDEO_MODEL_RESOLUTIONS_RE.finditer(description):
        model = match.group(1)
        values = {value.strip() for value in match.group(2).split(",") if value.strip()}
        if model in allowed_models and values and values <= allowed_resolutions:
            models[model] = values
    return models


def video_model_resolutions(openapi_spec: dict[str, Any]) -> dict[str, dict[str, set[str]]]:
    rules: dict[str, dict[str, set[str]]] = {}
    for path, tool in VIDEO_RESOLUTION_TOOLS.items():
        properties = (
            openapi_spec.get("paths", {}).get(path, {}).get("post", {}).get("requestBody", {})
            .get("content", {}).get("application/json", {}).get("schema", {}).get("properties", {})
        )
        allowed_models = set(properties.get("model", {}).get("enum") or ())
        allowed_resolutions = set(properties.get("resolution", {}).get("enum") or ())
        models = _video_per_model_resolutions(
            properties.get("resolution", {}).get("description", ""), allowed_models, allowed_resolutions
        ) or _video_per_model_resolutions(
            properties.get("model", {}).get("description", ""), allowed_models, allowed_resolutions
        )
        if models:
            default_model = properties.get("model", {}).get("default")
            if isinstance(default_model, str) and default_model in models:
                models["default"] = models[default_model]
            rules[tool] = models
    return rules


def video_prompt_models(openapi_spec: dict[str, Any]) -> dict[str, list[str]]:
    rules: dict[str, list[str]] = {}
    properties = (
        openapi_spec.get("paths", {}).get("/v1/character-replace", {}).get("post", {}).get("requestBody", {})
        .get("content", {}).get("application/json", {}).get("schema", {}).get("properties", {})
    )
    allowed_models = set(properties.get("model", {}).get("enum") or ())
    prompt_desc = properties.get("style", {}).get("properties", {}).get("prompt", {}).get("description", "")
    match = re.search(r"Supported by (.+?)\.(?:\s|$)", prompt_desc)
    if match:
        models = [name.strip(" `") for name in match.group(1).split(",") if name.strip(" `") in allowed_models]
        if models:
            rules["replace_character_in_video"] = models
    return rules


def is_video_create_operation(method: str, path: str, tags: Iterable[str] | None) -> bool:
    """True for operations that start a video render. Their results open the result card."""
    return (
        method == "POST"
        and "Video Projects" in (tags or ())
        and path not in GENERATION_ESTIMATE_PATHS
        and (method, path) in API_TOOL_METADATA
    )


def normalize_mcp_tool_name(operation_id: str) -> str:
    """Convert an OpenAPI operation ID to a descriptive snake_case MCP tool name."""
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", operation_id)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    words = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower().split("_")
    normalized = "_".join(GENERIC_ACTION_REPLACEMENTS.get(word, word) for word in words)
    if len(normalized) < 4:
        raise ValueError(f"MCP tool name must contain at least 4 characters: {operation_id!r}")
    return normalized


def current_tool_replacements(spec: dict[str, Any]) -> dict[str, str]:
    replacements = {}
    for path, methods in spec.get("paths", {}).items():
        for method, operation in methods.items():
            metadata = API_TOOL_METADATA.get((method.upper(), path))
            if metadata and isinstance(operation, dict) and operation.get("operationId"):
                operation_id = operation["operationId"]
                for name in (operation_id, normalize_mcp_tool_name(operation_id)):
                    if name != metadata[0]:
                        replacements[name] = metadata[0]
    # These published names predate the current OpenAPI name normalization, the
    # workflow guide is a custom tool and Animation has no tool, so none is found above.
    replacements.update({
        "create_animation": API_TOOL_METADATA[("POST", "/v1/text-to-video")][0],
        "account_retrieve": API_TOOL_METADATA[("GET", "/v1/account")][0],
        "workflow_guide_retrieve": "get_workflow_guide",
    })
    return replacements


def _apply_operation_policy(*, path: str, method: str, operation: dict[str, Any]) -> None:
    tags = set(operation.get("tags") or [])
    additions: list[str] = []

    metadata = API_TOOL_METADATA.get((method, path))
    if metadata:
        operation["operationId"], operation["summary"], operation["description"] = metadata

    properties = (
        operation.get("requestBody", {}).get("content", {}).get("application/json", {})
        .get("schema", {}).get("properties", {})
    )
    if method == "POST" and path in GENERATION_PARAMETER_DESCRIPTIONS:
        for property_path, description in GENERATION_PARAMETER_DESCRIPTIONS[path].items():
            parameter = properties.get(property_path[0], {})
            for name in property_path[1:]:
                parameter = (
                    parameter.get("items", {}) if name == "[]"
                    else parameter.get("properties", {}).get(name, {})
                )
            if parameter:
                parameter["description"] = description

    if method == "POST" and path in FREE_DURATION_GUIDANCE:
        end_seconds = properties.get("end_seconds", {})
        if end_seconds and FREE_DURATION_GUIDANCE[path] not in end_seconds.get("description", ""):
            # Own paragraph, so the plan-wide limit is not read as part of a per-model list.
            base = end_seconds.get("description", "").rstrip()
            end_seconds["description"] = "\n\n".join(filter(None, [base, FREE_DURATION_GUIDANCE[path]]))

    if method == "POST" and path == "/v1/character-replace":
        prompt = properties.get("style", {}).get("properties", {}).get("prompt", {})
        description = prompt.get("description", "")
        if prompt and not description.startswith(CHARACTER_REPLACE_PROMPT_GUIDANCE):
            prompt["description"] = f"{CHARACTER_REPLACE_PROMPT_GUIDANCE}\n\n{description}"

    model = properties.get("model", {})
    if method == "POST" and model and path in FREE_MODEL_GUIDANCE:
        description = model.get("description", "")
        if not description.startswith(FREE_MODEL_GUIDANCE[path]):
            model["description"] = f"{FREE_MODEL_GUIDANCE[path]}\n\n{description}"

    audio = properties.get("audio")
    if method == "POST" and path in {"/v1/image-to-video", "/v1/text-to-video"} and isinstance(audio, dict):
        if not operation.get("description", "").startswith(VIDEO_SOUND_CHECK):
            operation["description"] = f"{VIDEO_SOUND_CHECK}\n\n{operation.get('description', '')}"
        description = audio.get("description", "")
        if not description.startswith(VIDEO_SOUND_GUIDANCE):
            audio["description"] = f"{VIDEO_SOUND_GUIDANCE}\n\n{description}" if description else VIDEO_SOUND_GUIDANCE

    aspect_ratio = properties.get("aspect_ratio")
    if method == "POST" and path in ASPECT_RATIO_DEFAULT_NOTE and isinstance(aspect_ratio, dict):
        guidance = ASPECT_RATIO_GUIDANCE + ASPECT_RATIO_DEFAULT_NOTE[path]
        description = aspect_ratio.get("description", "")
        if not description.startswith(guidance):
            aspect_ratio["description"] = f"{guidance}\n\n{description}" if description else guidance

    # A documented default is evidence that callers can omit this label. Do not
    # send the OpenAPI default's literal "dateTime" placeholder to the API.
    name_parameter = properties.get("name", {})
    request_schema = (
        operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
    )
    if method == "POST" and "default" in name_parameter and "name" not in request_schema.get("required", []):
        name_parameter["description"] = (
            "Optional project name for identifying this output. Omit to use the API's default project name."
        )

    if method == "POST" and path in {"/v1/ai-image-editor", "/v1/ai-image-generator"}:
        model = properties.get("model", {})
        if isinstance(model.get("description"), str):
            model["description"] = model["description"].replace(
                "Use the model we recommend, which will change over time. This is recommended unless you need "
                "a specific model. This is the default behavior.",
                "Uses the server-selected default model, which may change over time.",
            )
        default_model = IMAGE_DEFAULT_MODELS[IMAGE_RESOLUTION_TOOLS[path]]
        default_resolutions = _per_model_resolutions(
            properties.get("resolution", {}).get("description", "")
        ).get(default_model)
        resolution_guidance = "If the user asks for a resolution, pick a model whose supported resolutions include it. "
        if path == "/v1/ai-image-editor":
            resolution_guidance += (
                f"`default` is {default_model} on paid plans. "
                "The API chooses and validates the default model for the account's plan. "
            )
        elif default_resolutions:
            resolution_guidance += (
                f"`default` is {default_model}, which supports only {', '.join(sorted_resolutions(default_resolutions))}; "
                "for anything higher, check model and plan eligibility before choosing. "
            )
        if resolution_guidance not in model.get("description", ""):
            model["description"] = resolution_guidance + model.get("description", "")
        resolution = properties.get("resolution", {})
        note = "Omit unless explicitly requested. Free plans support 640px. Model support alone does not grant plan access. "
        if not resolution.get("description", "").startswith(note):
            resolution["description"] = note + resolution.get("description", "")
        if path == "/v1/ai-image-generator":
            guidance = (
                "When the user has not requested a model, use `default` rather than selecting "
                "a premium model. Preserve an explicit model. "
            )
            if guidance not in model.get("description", ""):
                model["description"] = guidance + model.get("description", "")

    asset_type = next((asset for tag, asset in PROJECT_TAG_TO_ASSET.items() if tag in tags), None)

    if path == "/v1/files/upload-urls":
        additions.append(
            "This only creates presigned upload URLs. For local files, upload the raw bytes to each returned "
            "`upload_url` outside the generation call, then pass the matching `file_path` into the create tool."
        )

    if method == "POST" and path == "/v1/face-detection":
        additions.append(
            "This starts an async face-detection task and returns an `id`. Use the face-detection details "
            "endpoint with that id to retrieve detected faces before doing individual face swaps."
        )

    is_estimate = method == "POST" and path in GENERATION_ESTIMATE_PATHS
    if is_estimate:
        additions.append(
            "Read-only preflight: returns cost and eligibility, not generated media. "
            "Does not create a project or spend credits. An estimate is a snapshot, not a reservation; "
            "blocked or unavailable does not authorize generation. No wait or polling tool is needed."
        )

    if method == "POST" and asset_type and not is_estimate:
        guidance = (
            " Before choosing settings, read get_account_info and the current parameter "
            "constraints. Omit `model` unless the user chose one: the default suits the plan. "
            "If the request needs a paid-only option, explain the requirement and any verified "
            "cost, and get explicit user opt-in before submitting it. Preserve explicit "
            "requirements and supplied inputs. Explain incompatible combinations instead of "
            "submitting them. Credit balance alone does not establish eligibility or affordability."
        )
        quote_tool = VIDEO_QUOTE_TOOLS.get(metadata[0]) if metadata else None
        if quote_tool in {"character-replace", "face-swap"}:
            # The likeness and subject selection rules leave little of Claude Code's 2048 bytes.
            guidance += (
                f" On Free with Auto Reload off, first call estimate_video with tool='{quote_tool}' "
                "if listed. Do not submit over budget."
            )
        elif quote_tool:
            guidance += (
                " On Free with Auto Reload disabled, if estimate_video is listed, call it before submitting "
                f"with tool='{quote_tool}' and the same pricing inputs. If estimated_credits exceeds "
                f"get_account_info.credits, explain the gap and do not submit. {SHORTER_VIDEO_GUIDANCE}"
            )
        if guidance not in operation.get("description", ""):
            operation["description"] = operation.get("description", "") + guidance
        if metadata and _operation_mentions_file_path(operation) and not attachment_fields(metadata[0]):
            operation["description"] += (
                " For attached ChatGPT files, upload with upload_chatgpt_media and pass its "
                "returned file_path. Reuse existing Magic Hour paths only from the connected "
                "account. Do not pass a filename, chat-local path or file ID as a file path."
            )
        wait_tool = PROJECT_WAIT_TOOL_BY_ASSET[asset_type]
        additions.append(
            f"Starts an async {asset_type} job; returns `id` and `credits_charged`. "
            f"For finished results, call `{wait_tool}` with that id or poll "
            f"`GET /v1/{asset_type}-projects/{{id}}` until `complete`, `error`, or `canceled`. "
            "Results include `downloads`; wait helpers add `exact_download_urls`. "
            "Preserve signed URLs and query parameters; never append expiration metadata."
        )

    if method == "GET" and path in PROJECT_DETAIL_PATHS:
        additions.append(
            "Use this after a create tool to poll job status. When status is `complete`, surface the `downloads` "
            "URLs to the user. When status is `error`, surface the error message. "
            "If `error.code` is `nsfw`, follow this guidance. " + PROJECT_CONTENT_BLOCK_GUIDANCE
        )
        additions.append(
            "Each `downloads[n].url` is already the full signed download URL. Use it exactly as returned. "
            "Do not shorten it, strip query parameters, or append `expires_at` onto the URL string."
        )

    if _operation_mentions_file_path(operation):
        additions.append(
            "For `*_file_path`, use an existing Magic Hour path or the upload-URL endpoint's `file_path` "
            "after uploading raw bytes to its presigned URL. "
            + (
                "An unavailable input check is not approval to generate."
                if is_estimate
                else "Direct public media URLs may work if stable and fetchable as raw bytes; "
                "hotlinked URLs can fail. Prefer the upload-URL endpoint when unsure."
            )
        )

    if additions and not metadata:
        operation["description"] = _append_mcp_guidance(operation.get("description", ""), additions)
    if method == "POST" and path in {"/v1/ai-voice-cloner", "/v1/ai-voice-generator"}:
        guidance = (
            "Use only a recording of your own voice or a voice you have permission to clone."
            if path == "/v1/ai-voice-cloner"
            else "Choose a preset you have permission to use. Identify the speech as synthetic."
        ) + " Do not impersonate or deceive others."
        if guidance not in operation["description"]:
            operation["description"] += f" {guidance}"
    if method == "POST" and path in LIKENESS_GENERATION_PATHS:
        description = operation.get("description", "").rstrip()
        if not description.startswith(LIKENESS_USAGE_GUIDANCE):
            operation["description"] = f"{LIKENESS_USAGE_GUIDANCE}\n\n{description}"


def _operation_mentions_file_path(operation: dict[str, Any]) -> bool:
    return "_file_path" in repr(operation)


def _append_mcp_guidance(description: str, additions: list[str]) -> str:
    existing = description.strip()
    guidance = "MCP guidance:\n" + "\n".join(f"- {addition}" for addition in additions)
    if not existing:
        return guidance
    if "MCP guidance:" in existing:
        return existing
    return f"{guidance}\n\n{existing}"


def _attach_result_card(component: Tool, invoking: str, invoked: str) -> None:
    """Show the project result card for this tool, with ChatGPT's in-progress and done labels."""
    component.meta = {
        **(component.meta or {}),
        "ui": {"resourceUri": MCP_APP_VIEW_URI},
        "openai/toolInvocation": {"invoking": invoking, "invoked": invoked},
    }


def customize_openapi_component(route: Any, component: Any) -> None:
    """Small runtime component policy for tags; text policy is applied to the spec."""
    tags = getattr(component, "tags", None)
    if tags is None:
        return

    tags.add("magic-hour")

    method = str(getattr(route, "method", "")).upper()
    path = str(getattr(route, "path", ""))
    route_tags = set(getattr(route, "tags", []) or [])
    is_estimate = method == "POST" and path in GENERATION_ESTIMATE_PATHS
    is_generation = bool(route_tags.intersection(PROJECT_TAG_TO_ASSET)) and method == "POST" and not is_estimate

    if isinstance(component, Tool):
        # Agents copy an example model or resolution instead of using the account's default.
        for name in ("model", "resolution"):
            component.parameters.get("properties", {}).get(name, {}).pop("example", None)
        read_only = method == "GET" or is_estimate
        component.title = getattr(route, "summary", None) or component.name
        component.annotations = ToolAnnotations(
            title=component.title,
            readOnlyHint=read_only,
            idempotentHint=read_only or method == "DELETE",
            # Only project deletion removes data; generation creates new projects.
            destructiveHint=method == "DELETE",
            # Generation hands inputs to Magic Hour and its model providers.
            openWorldHint=is_generation
            or bool(re.search(r"_file_paths?\b|_urls?\b|direct URL|searchWeb\b", repr(component.parameters))),
        )
        reopen_labels = {
            "/v1/video-projects/{id}": ("Opening your video project…", "Video project opened"),
            "/v1/image-projects/{id}": ("Opening your image project…", "Image project opened"),
            "/v1/audio-projects/{id}": ("Opening your audio project…", "Audio project opened"),
        }
        if is_video_create_operation(method, path, route_tags):
            _attach_result_card(component, VIDEO_CREATE_INVOCATION["invoking"], VIDEO_CREATE_INVOCATION["invoked"])
        elif method == "GET" and path in reopen_labels:
            _attach_result_card(component, *reopen_labels[path])

    if isinstance(component, Tool) and is_generation:
        # Lets a refused create call show the Add credits card.
        component.meta = {**(component.meta or {}), "ui": {"resourceUri": MCP_APP_VIEW_URI}}
        # The refusal is a non-error result with no project id.
        if component.output_schema:
            component.output_schema = {**component.output_schema, "required": []}

    if is_estimate:
        tags.add("read-operation")
    elif method == "POST":
        tags.add("write-operation")
    if path == "/v1/files/upload-urls":
        tags.add("upload")
    if route_tags.intersection(PROJECT_TAG_TO_ASSET) and not is_estimate:
        tags.add("generation")
