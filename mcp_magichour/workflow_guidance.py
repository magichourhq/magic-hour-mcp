"""Read-only workflow selection; no account access or media generation."""

from copy import deepcopy
from typing import Annotated, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .helper_schemas import WORKFLOW_GUIDE_OUTPUT_SCHEMA

Workflow = Literal[
    "video-face-swap",
    "character-replace",
    "image-editor",
    "image-to-video",
    "video-generator",
    "lip-sync",
    "video-translator",
    "ugc-ads",
    "talking-photo",
    "media-apis",
]

DOCS = "https://docs.magichour.ai"
SITE = "https://magichour.ai"

WORKFLOWS = {
    "video-face-swap": {
        "title": "Replace a face in an existing video",
        "input": "An existing video and an approved replacement face image. Someone without a video needs only the photo: "
        "tell them you can make a new short scene with them in it.",
        "product_url": f"{SITE}/products/face-swap",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/face-swap-video",
        "models_and_costs_url": f"{DOCS}/tools/video/face-swap-video#pricing",
        "creation_tool": "swap_face_in_video",
        "steps": [
            "If the clip or the face photo is missing, ask for it in one or two sentences and offer the photo-only scene. "
            "Do not ask about resolution, length or settings: use the defaults. For the photo-only scene, call create_video_from_text "
            "with the photo in references; on Free use model minimax-h3 at resolution 480p.",
            "Reuse the approved face image and clip. In ChatGPT, pass the attached clip as video and the face as "
            "source_face, or use replacement_faces for face mappings. For clients outside ChatGPT that can upload local file bytes "
            "themselves, call get_upload_urls and send those bytes to upload_url.",
            "For one selected person in a multi-person clip, use detect_faces and get_face_detection_results, then assets.face_swap_mode=individual-faces with assets.face_mappings; do not swap every face.",
            "Call swap_face_in_video for the requested start_seconds and end_seconds, then wait_for_video_project with the returned id.",
        ],
        "example_request": "Put my face into this short movie-style scene. Keep the other people unchanged and show me the finished clip.",
        "follow_up": "Reuse the accepted clip for subtitles or another edit; do not regenerate the scene merely to change its captions.",
        "review": "Compare the output with the source during mouth opening, head turns and occlusions. "
        "Check identity, overlapping mouths and temporal stability; a completed job can still fail quality review. "
        "If V1 produces distorted mouths, offer a V2 comparison on the same short segment. Preserve an explicitly "
        "requested version unless the user agrees to change it; the comparison is a new charged generation "
        "and does not guarantee a fix. Obtain permission for the likenesses used.",
    },
    "character-replace": {
        "title": "Replace a whole person or character in an existing video",
        "input": "An existing video and one image of the new person or character.",
        "product_url": f"{SITE}/products/character-replace",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/character-replace",
        "models_and_costs_url": f"{DOCS}/api-reference/models#character-replace",
        "creation_tool": "replace_character_in_video",
        "steps": [
            "Use this to change the whole person, including hair, body and clothes. To change only the face, use video-face-swap.",
            "In ChatGPT, pass the attached clip as video and the picture as character_image. Otherwise use assets.video_file_path and assets.image_file_path.",
            "Set start_seconds and end_seconds to the part the user wants. If they did not say, choose a short part within their plan's limit and credits, and say which part you used.",
            "For one person in the video, leave model, resolution and selection_mode out. For one of several people, use "
            "style.selection_mode=point with points on that person in the first frame of the part. Replace one person per call.",
            "Leave style.prompt out with the default model, wan-animate. It does not take prompts.",
            "Call replace_character_in_video, then wait_for_video_project with the returned id if no video card appears.",
        ],
        "example_request": "Replace the person in my video with this robot. Keep the background, the movement and the sound.",
        "follow_up": "For separate versions, pair each new character image with the original video and the same time range. "
        "To replace a second person in one version, start from the accepted result.",
        "review": "Check that the right person was replaced, that the new character looks like the picture, and that hands, movement and "
        "background hold up through the whole clip. The clothes may change to the ones in the picture. Obtain permission for the likenesses used.",
    },
    "image-editor": {
        "title": "Edit a portrait, scene or reference image",
        "input": "Source images, saved library items or both, plus a description of the edit.",
        "product_url": f"{SITE}/products/ai-image-editor",
        "api_docs_url": f"{DOCS}/api-reference/image-projects/ai-image-editor",
        "models_and_costs_url": f"{DOCS}/tools/image/image-editor#pricing",
        "creation_tool": "edit_image",
        "steps": [
            "Use generate_image for a new image from text. For a named library item, check list_saved_items before asking for a source image.",
            "Pass the item's file_path in assets.image_file_paths in the requested order. Collages bind automatically. For a single image, mention its name in style.prompt (My Dog becomes @MyDog). "
            "Keep ASCII letters, digits, hyphens and underscores, preserve case, and drop everything before the first letter. "
            "For a plain edit, copy the selected assets[].file_path values from list_saved_items "
            "into edit_image's assets.image_file_paths and omit the @name mention.",
            "For ChatGPT attachments alone, pass them in images in the requested order. "
            "If mixing attachments with Magic Hour paths or direct image URLs, use upload_chatgpt_image for each new attachment. "
            "Send the ordered paths and URLs in assets.image_file_paths instead of images.",
            "State what changes and what stays fixed: identity, pose, clothing, background, lighting and aspect ratio.",
            "Call edit_image with supported account settings, then wait_for_image_project. Review the still before using it as a video reference.",
        ],
        "example_request": "Turn this portrait into a cinematic space-pilot scene. Preserve my face and keep the framing vertical for a short video.",
        "follow_up": "Animate the accepted still with create_video_from_image rather than recreating its identity from a text prompt.",
        "review": "Check identity, unchanged regions, anatomy and requested edits. Model and resolution eligibility depend on the account.",
    },
    "image-to-video": {
        "title": "Animate a product photo, portrait or scene",
        "input": "A reference image and a motion instruction.",
        "product_url": f"{SITE}/products/image-to-video",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/image-to-video",
        "models_and_costs_url": f"{DOCS}/api-reference/models#video-credit-costs",
        "creation_tool": "create_video_from_image",
        "steps": [
            "For one clip per photo, quote the new photos with plan_photo_set if listed. For a new recipe, make one "
            "sample with permission and wait for approval of the rest. Count the sample toward the total.",
            "Use the approved photo as the first frame. In ChatGPT, pass the attachment directly in image without a separate upload. "
            "For an existing upload or a direct image URL, use assets.image_file_path.",
            "The photo sets the video's shape. If it differs from the requested framing, offer to reframe it with edit_image first. "
            "Otherwise, edit only for a requested change or a problem that prevents the shot.",
            "Describe subject and camera motion in style.prompt. Preserve identity, style and lighting. "
            "Call create_video_from_image once with a supported model, resolution and duration in end_seconds.",
            "Let the ChatGPT video card track the render. If there is no card, the user asks to wait, or a later step needs the video "
            "(the next clip or assemble_film in a plan_film plan), call wait_for_video_project with the returned id.",
        ],
        "example_request": "Turn this product photo into a five-second Instagram Reel. Push in slowly and keep the label in focus.",
        "follow_up": "Keep the accepted footage for captions, lip sync or later editing. For a new shot, reuse the same reference image. "
        "For a new photo set, carry over the approved motion, model, resolution, seconds and audio. Recheck the price before creating clips.",
        "review": "Check the first and last frames and the motion between them. Look for changes to faces, anatomy, product shape, labels and lighting. "
        "Use a separate editing step for exact text.",
    },
    "video-generator": {
        "title": "Generate a new video from a text prompt",
        "input": "Describe one new shot. Optionally supply a photo of the subject to show in that shot.",
        "product_url": f"{SITE}/products/ai-video-generator",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/text-to-video",
        "models_and_costs_url": f"{DOCS}/api-reference/models#video-credit-costs",
        "creation_tool": "create_video_from_text",
        "steps": [
            "If the photo should be the first frame, follow the image-to-video guide and use create_video_from_image instead. "
            "For a new view of the same subject, use references. For a prompt alone, omit references.",
            "For example, mention @bottle in style.prompt and set name to bottle in a references entry. "
            "For an upload, include its file_path in that entry. If reference_images is available, pass the photo there "
            "and use image_index instead of file_path. The first photo is 1.",
            "Specify the subject, one action, camera move, framing and mood. Request only audio and duration supported by the selected model.",
            "Check model access separately from price. For example, minimax-h3 at 480p supports a five-second shot with a photo on Free. "
            "Keep any model or resolution the user chose.",
            "For references, set has_references to true if estimate_video lists it. Set has_video_reference to true only for a video reference. "
            "If the estimator cannot include a photo, name the same supported model in both calls. The defaults can differ.",
            "For the new shot, call create_video_from_text once. Keep its id for wait_for_video_project and review the finished shot.",
        ],
        "example_request": "Create a short cinematic scene of a tiny astronaut discovering a glowing forest inside a glass bottle, with a slow orbiting camera.",
        "follow_up": "Edit or subtitle the accepted result instead of paying to regenerate unchanged footage.",
        "review": "Check prompt adherence, continuity, audio and output settings for the selected model.",
    },
    "lip-sync": {
        "title": "Sync existing footage to a replacement voiceover",
        "input": "An existing video and replacement audio for the selected segment.",
        "product_url": f"{SITE}/products/lip-sync",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/lip-sync",
        "models_and_costs_url": f"{DOCS}/tools/video/lip-sync#pricing",
        "creation_tool": "create_lip_sync_video",
        "steps": [
            "Pass an attached video in the video field and set assets.video_source to file. For an existing upload or YouTube video, use the matching source and path or URL. Pass the recording in the audio field or use its existing Magic Hour path. Use talking-photo for a still portrait.",
            "Keep the complete sentence, including pauses. For a price, round the selected duration up to whole seconds and "
            "use the rate for the mode and resolution at models_and_costs_url. estimate_video does not cover lip sync.",
            "Call create_lip_sync_video, then wait_for_video_project with the returned id and check speech timing before adding subtitles.",
        ],
        "example_request": "Make this character deliver my recorded line. Preserve the scene and let the entire sentence finish.",
        "follow_up": "Add captions to the accepted lip-synced clip rather than generating the performance again.",
        "review": "Check mouth timing, pauses, face identity and cuts. This route uses supplied replacement audio. To translate the original speech while preserving the speaker's voice and synchronizing lips, use translate_video instead; it includes all three steps.",
    },
    "video-translator": {
        "title": "Dub a video while preserving the speaker's voice and syncing lips",
        "input": "A source video containing speech, a supported target_language and the requested start_seconds/end_seconds interval. Read the creation schema for current language, duration, resolution and plan constraints.",
        "product_url": f"{SITE}/products/ai-video-translator",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/ai-video-translator",
        "models_and_costs_url": f"{DOCS}/tools/video/video-translator#check-the-cost",
        "creation_tool": "translate_video",
        "steps": [
            "Reuse the source clip. Pass a native attachment in video, or its uploaded path or supported direct file URL in assets.video_file_path.",
            "Call translate_video with target_language and the requested interval. This one operation translates speech, preserves the speaker's voice and synchronizes lips; do not add separate voice cloning or lip-sync jobs for the same dub. Use lip-sync when replacement audio is already supplied.",
            "Retain the returned id and use wait_for_video_project. After a timeout, resume the same project; download the completed video from its exact signed URL.",
        ],
        "example_request": "Dub this video into Spanish, keeping the speaker's voice and matching the lip movements. Show me the finished video.",
        "follow_up": "Add captions only when requested. Retrieve the same project again for an expired download link instead of creating another dub.",
        "review": "Watch and listen to the entire output. Check translated meaning, names and numbers, voice likeness, lip timing, scene continuity, soundtrack and the final word. Voice preservation and lip sync are capabilities, not guarantees of perfect fidelity; identify any review you cannot perform.",
    },
    "ugc-ads": {
        "title": "Create a scripted presenter video or ad",
        "input": "A prepared presenter/product image, an approved script and a supported duration.",
        "product_url": f"{SITE}/products/ai-ugc-ad-generator",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/ai-ugc-ad-generator",
        "models_and_costs_url": f"{DOCS}/tools/video/ugc-ad-generator#check-the-cost",
        "creation_tool": "create_spoken_ad_video",
        "steps": [
            "With no image of the presenter, only an idea or a photo of the product, call plan_film instead of making one: the product is a subject with its photo as picture, "
            "the presenter a subject, said_by on the lines said to camera, and shots of the product in use between them.",
            "Reuse an approved prepared image directly. Use Image Editor only for a requested visual change or a source problem that prevents the shot; wait for that image result before creating the video.",
            "For a quote, call estimate_video with tool=ai-ugc-ad, an explicit model and resolution, and end_seconds. "
            "For creation, pass the approved script and end_seconds to create_spoken_ad_video. Include a model or resolution if the user "
            "chose that setting or accepted a quote with it. Otherwise omit that field so the API uses its default. "
            "Pass a ChatGPT attachment in image or an existing upload in assets.image_file_path.",
            "Use wait_for_video_project with the returned id if no video card appears. Review speech timing, identity and any spoken claims before reuse.",
        ],
        "example_request": "Use this prepared presenter image and my approved script to announce the new release. Let the complete sentence finish.",
        "follow_up": "Add subtitles to the accepted clip with add_subtitles_to_video; do not regenerate the presenter to change captions.",
        "review": "Compose the image separately with Image Editor if needed, then generate speech and video from the prepared image and script. Use permitted assets and review product fidelity, spoken claims and speech timing; do not present generated testimonials as real customer experience.",
    },
    "talking-photo": {
        "title": "Make a portrait speak",
        "input": "A portrait and an audio file, with start_seconds and end_seconds selecting the spoken segment. From text alone, make both first.",
        "product_url": f"{SITE}/products/ai-talking-photo",
        "api_docs_url": f"{DOCS}/api-reference/video-projects/ai-talking-photo",
        "models_and_costs_url": f"{DOCS}/api-reference/models#duration-based-endpoints",
        "creation_tool": "create_talking_photo",
        "steps": [
            "Use a portrait and an existing approved recording. This tool cannot turn text into speech: from a script, make the audio with ai_voice_generator_create_audio, and a portrait with generate_image when the user gave no picture. For a talking head, presenter or lesson with several parts, call plan_film and set said_by on the spoken beats.",
            "Reuse the supplied portrait and recording, preserving the person's likeness and audio performance. Colorize or edit the portrait only when requested; wait for any requested image edit before animating it.",
            "For a price, use the selected audio duration and the Talking Photo rate for the generation mode at models_and_costs_url. "
            "estimate_video does not cover talking photos.",
            "Call create_talking_photo with the image and audio attachments or their existing Magic Hour paths. Include the full sentence in the selected segment (for a generated voice, end_seconds is wait_for_audio_project's duration_seconds), then wait_for_video_project.",
        ],
        "example_request": "Bring this old family portrait to life using my recording of the letter. Keep the face recognizable and include the full spoken passage.",
        "follow_up": "Use add_subtitles_to_video on the accepted clip when captions are requested; finish with wait_for_video_project.",
        "review": "Use talking photo for a still portrait; use lip sync for existing footage. Review facial motion and speech timing.",
    },
    "media-apis": {
        "title": "Integrate image and video generation into an application",
        "input": "The application's required media inputs, outputs, quality criteria and budget.",
        "product_url": f"{SITE}/api",
        "api_docs_url": f"{DOCS}/get-started/quick-start",
        "models_and_costs_url": f"{DOCS}/api-reference/models",
        "creation_tool": None,
        "steps": [
            "Choose the workflow, then check its API schema and account eligibility. For current model credit costs, see "
            "https://docs.magichour.ai/api-reference/models.md. The Kling 3.0 example at "
            "https://docs.magichour.ai/billing/subscription-pricing#kling-3-0-annual-pricing-example "
            "shows the upfront payment and effective cost at full credit use.",
            "For a ChatGPT attachment, use the creation tool's file input directly. To animate a photo, pass it in the image field of create_video_from_image.",
            "For a local file in a Python app, use client.v1.files.upload_file with the same Magic Hour account. "
            "The product video example at starter_recipes_url passes the returned path in assets.image_file_path to POST /v1/image-to-video.",
            "Create once, retain the project id and poll the matching endpoint until terminal.",
            "Download the accepted output using the exact signed URL; retain the project id for recovery and reuse.",
        ],
        "example_request": "Help me add portrait-to-video generation to my app, including upload, completion polling, download and recovery without duplicate paid jobs.",
        "follow_up": "Measure real completion, usable output, retries and credits before expanding the workflow.",
        "review": "Select a task-specific endpoint. Compare cost per accepted output on matched inputs; do not infer production quality from mock responses.",
    },
}


def workflow_guide(workflow: str) -> dict:
    if workflow not in WORKFLOWS:
        raise ValueError(
            f"Unknown workflow: {workflow}. Choose one of: {', '.join(WORKFLOWS)}"
        )
    return {
        "workflow": workflow,
        **deepcopy(WORKFLOWS[workflow]),
        "evaluation_url": f"{DOCS}/integration/evaluating-media-apis",
        "starter_recipes_url": f"{DOCS}/get-started/starter-recipes",
        "guidance": [
            "If the user asked for a result and supplied what it needs, carry out these steps for them now. Do not hand them over as instructions.",
            "This guide reads static documentation only; it spends no generation credits and does not verify account access.",
            "Inspect the current creation tool schema and check model eligibility and estimated credits before generating.",
            "Check the rates at models_and_costs_url. Use a read-only credit estimator when it supports this tool. "
            "For a price-only request, give the estimate and stop. "
            "Compare subscription and credit-pack terms at https://docs.magichour.ai/billing/overview.md. On Free, a qualifying credit pack purchase or successful Auto Reload gives Creator-level model and resolution access in the web editor and on supported API and MCP tools. Each generation still uses credits. "
            "Match the model, resolution, audio, duration and reference inputs.",
            "An effective annual allocation assumes use of all included credits; it is not a standalone per-output purchase. This static guide is not an account-specific price or eligibility quote.",
            "In ChatGPT, prefer the matching attachment fields. When a path is needed, use upload_chatgpt_image or upload_chatgpt_media. "
            "Only clients outside ChatGPT that can upload file bytes should use get_upload_urls.",
            "Save the project ID and preserve signed download URLs exactly. Use the matching wait_for_*_project tool to track progress. "
            "If a ChatGPT video card is tracking the render, call wait_for_video_project only when the user asks to wait "
            "or a later step needs the video, such as the next clip or assemble_film in a plan_film plan.",
            "Record the initial credits_charged with the project ID. Reconcile that entry with "
            "the terminal project response's credits_charged when available.",
            "A timeout or failed inline download is not permission to create a replacement job. Resume the same project id; after completion, retrieve its existing download URLs.",
            "Commercial use requires a paid subscription, credit-pack purchase or agreed paid usage-based arrangement, plus rights to the assets used. A qualifying credit pack also covers commercial use of eligible outputs created earlier and saved to the same Magic Hour account. Check current terms at https://magichour.ai/terms-of-service.",
        ],
    }


def register_workflow_guidance(mcp: FastMCP) -> None:
    @mcp.tool(
        name="get_workflow_guide",
        title="Choose a media workflow",
        output_schema=WORKFLOW_GUIDE_OUTPUT_SCHEMA,
        description=(
            'Returns required inputs, ordered steps, example requests and review criteria for '
            'supported Magic Hour workflows. Use when planning a generation, not to run one. '
            'Requires authentication but does not check account eligibility or spend credits.'
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def get_workflow_guide(workflow: Annotated[Workflow, Field(description="Choose the workflow matching the task and supplied inputs. Returns static planning guidance, not an account eligibility or cost quote.")]) -> dict:
        return workflow_guide(workflow)

    @mcp.resource(
        "magic-hour://workflows/index",
        name="Magic Hour workflow index",
        description="Discover task-specific workflow guides and their resource URIs.",
        mime_type="application/json",
    )
    def workflow_index() -> dict:
        return {
            "workflows": [
                {
                    "workflow": key,
                    "title": guide["title"],
                    "uri": f"magic-hour://workflows/{key}",
                }
                for key, guide in WORKFLOWS.items()
            ]
        }

    @mcp.resource(
        "magic-hour://workflows/{workflow}",
        name="Magic Hour workflow guide",
        description="Read workflow inputs, tool steps, example requests, follow-up edits and review criteria.",
        mime_type="application/json",
    )
    def workflow_resource(workflow: str) -> dict:
        return workflow_guide(workflow)
