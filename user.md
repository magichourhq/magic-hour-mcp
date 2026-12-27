# Magic Hour MCP user guide

Use this guide if Magic Hour has a hosted MCP endpoint at:

```text
https://mcp.magichour.ai/
```

You do not need this repo. After setup, ask for an image, video, or audio result in plain
English; the assistant handles the tool calls. For voice cloning, supply your
own voice recording or one you have permission to use.

## What you need

- A Magic Hour account for the Claude OAuth connector sign-in flow
- For the Claude Code and Codex CLI bearer-token setup below, a Magic Hour API key
- Claude, Claude Code, or Codex CLI
- Enough credits for the generation you request

Claude OAuth users sign in and select **Allow**; no manual key entry is needed.
Keep API keys private. Real generations spend Magic Hour credits.

## Connect with Claude

1. In Claude, open **Settings > Connectors** and add a custom connector.
2. Enter `https://mcp.magichour.ai/` as the connector URL.
3. Add the connector, then select **Connect**.
4. Sign in to Magic Hour if asked, then select **Allow** on the authorization page.
   This creates an API key named "Claude connector" in your Developer Hub; delete it
   there to disconnect.
5. Return to Claude and verify the connector is enabled. Ask Claude to call
   `get_account_info`; a returned credit balance confirms real API authorization.

## Connect with Claude Code

```sh
claude mcp add --scope user --transport http magic-hour https://mcp.magichour.ai/ --header "Authorization: Bearer YOUR_MAGIC_HOUR_API_KEY"
```

Start a new Claude Code session and ask it to call `get_account_info`.

If `--scope user` is not supported, use project scope:

```sh
claude mcp add --scope project --transport http magic-hour https://mcp.magichour.ai/ --header "Authorization: Bearer YOUR_MAGIC_HOUR_API_KEY"
```

## Connect with Codex CLI

Set your API key in the same shell where you will launch Codex.

macOS/Linux:

```sh
export MAGIC_HOUR_API_KEY="YOUR_MAGIC_HOUR_API_KEY"
```

PowerShell:

```powershell
$env:MAGIC_HOUR_API_KEY = "YOUR_MAGIC_HOUR_API_KEY"
```

Add the MCP server:

```sh
codex mcp add magic-hour --url https://mcp.magichour.ai/ --bearer-token-env-var MAGIC_HOUR_API_KEY
```

Start Codex from that same shell and ask it to call `get_account_info`.

## Verify API access before generating

Use `get_account_info` to verify API authorization and inspect the account before
generating. It does not validate a particular model, input or setting, or quote
that request's credit cost. Tool discovery can work without credentials, and an
invalid API key can still receive
`pong`; only the account read checks actual API authorization. `Authentication
required` means the bearer token is missing;
an account `401` means authorization failed. Check the key and the environment
that launched the agent before reinstalling anything. Keep account details private.

Before a paid request, choose the model, duration, resolution and audio settings
using the [model directory](https://docs.magichour.ai/api-reference/models) and
[billing guide](https://docs.magichour.ai/billing/overview). The
[workload evaluation guide](https://docs.magichour.ai/integration/evaluating-media-apis)
shows what to record when comparing cost, usable outputs and integration work.
If the available information does not establish the request's cost or access,
resolve that uncertainty before asking the assistant to generate.

Keep the project ID returned by creation. If waiting times out, resume that
project rather than creating and paying for another attempt. Ask for the finished
download and inspect it; a completed status alone does not establish that the
result meets your brief.

## Improve output quality with Magic Hour skills

The MCP gives your agent access to Magic Hour tools. The [Magic Hour skills cookbook](https://github.com/magichourhq/skills) adds workflows and published examples for choosing and sequencing those tools, writing prompts, reviewing outputs, and recovering without duplicate paid jobs. Each example records its validation limits.

Install the cookbook and choose your agent:

```sh
npx skills add magichourhq/skills --skill '*'
```

For product or character animation, use an approved supplied still directly as the image-to-video start frame. Create or edit a still first only when its appearance must change or a source problem prevents the requested shot. Prompt the video step for motion, camera movement, timing, and what must stay fixed.

## Prompt cookbook

These examples cover the most-used Magic Hour endpoints. For inputs, use uploaded files or existing Magic Hour `file_path` values when possible.

| Endpoint | Example prompt | You provide | You get |
|---|---|---|---|
| Face Swap (image) | `Swap the face from my source image onto the person in my target image.` | Source face image, target image | Edited image |
| Face Swap (video) | `Swap this source face onto the person in this video for the first 10 seconds.` | Source face image, video | Face-swapped video |
| AI Image | `Create a square cinematic image of a neon ramen shop at night.` | Text prompt | Generated image |
| AI Image Editor | `Add stylish sunglasses to my uploaded photo and keep it realistic.` | Image, edit prompt | Edited image |
| Image to Video | `Turn my uploaded image into a 5 second video with gentle camera movement.` | Image, motion prompt | Generated video |
| Photo Editor / Colorizer | `Colorize this old black-and-white photo naturally.` | Photo | Colorized image |
| Talking Photo | `Make this portrait say my uploaded audio in a realistic style.` | Portrait image, audio | Talking photo video |
| Background Remover | `Remove the background from my uploaded product photo.` | Image | Cutout image |
| Face Editor | `Make this portrait smile slightly and look toward the camera.` | Face image, edit request | Edited portrait |
| Head Swap | `Place the head from this photo onto the body in this other photo.` | Head image, body image | Head-swapped image |

Direct public media URLs can work, but uploaded Magic Hour `file_path` inputs are more reliable.

### Swap a face in a photo

Give `swap_face_in_photo` the photo to edit in `assets.target_file_path` and say whose face to change.

- **Everyone or a single-person photo.** Supply the replacement portrait in `assets.source_file_path`. The default, `all-faces`, uses it for every face. In ChatGPT you can attach the photo as `target_image` and the portrait as `source_face` instead.
- **One person in a group.** Run `detect_faces` on the same photo. Pass its task ID as `id` to `get_face_detection_results` and inspect the previews when complete. Set `assets.face_swap_mode` to `individual-faces`. In `assets.face_mappings`, pair the selected face’s exact `path` as `original_face` with the replacement portrait’s file path as `new_face`. Leave everyone else out.

Keep the project ID from `swap_face_in_photo`. Pass it as `id` to `wait_for_image_project`. Download the finished photo from the result card or pass the same ID as `project_id` to `fetch_image_download`. Compare the other faces with the original photo, as in this [two-person example](https://github.com/magichourhq/skills/tree/main/examples/scene-remixes#select-one-face-in-a-group).

## Files and download links

Magic Hour returns signed download URLs. Use the full URL exactly as returned.

Do not shorten the URL, remove query parameters, or append `expires_at`.

If a link shows `SignatureDoesNotMatch`, ask the assistant for the exact download URL again.

When the result card offers **Refresh link**, use it to retrieve the same completed
project's current links and retry its preview. The selected output is preserved,
including when output order changes. A failed refresh keeps the current result;
it does not generate another project or spend generation credits. Clients without
this control can ask the assistant to retrieve the original project again.

When a request returns several images, the result card shows a thumbnail for each
one. **Compare** shows two of them side by side. Pick another thumbnail to change
the image that is not selected, then select the one to keep. Download and the
follow-up actions use the selected image. Comparing and selecting images do not
generate another project or spend generation credits.

For photos attached in ChatGPT, use `upload_chatgpt_image` with the native file
reference. It transfers a PNG, JPEG or WebP image (up to 20 MiB) to the connected
Magic Hour account and returns the `file_path` for the generation tool. The chat
runtime does not need to upload the bytes itself. This transfer does not start a
generation or spend generation credits.

For attached video or audio, use `upload_chatgpt_media` with the native `file`
reference and `media_type=video` or `media_type=audio`. It supports MP4/MOV/WebM
video and MP3/WAV/M4A/FLAC/Ogg/WebM audio within the same 20 MiB limit. It also
accepts the image formats above with `media_type=image`. Transfer each reference
separately and keep its returned path paired with its intended role, such as
source footage, replacement audio or reference image.

ChatGPT supplies the file object with `download_url` and `file_id`; `mime_type`
and `file_name` may be omitted. A direct MCP caller must send that object, not a
bare file ID, filename or local path. A native client may instead display a local
file input and convert it automatically. The hosted server never reads local
paths. An unsupported source host remains blocked; reattaching may help with an
expired link, but does not change host support.

For local files in other clients, use `get_upload_urls` and PUT the raw bytes to
the returned URL before passing its `file_path` to a generation tool. It accepts
image, audio, and video files.

## Troubleshooting

- If tools do not appear, restart the client after adding the server.
- If auth fails, verify your API key and the
  `Authorization: Bearer YOUR_MAGIC_HOUR_API_KEY` header.

- If Codex cannot see the server, launch it from the shell where
  `MAGIC_HOUR_API_KEY` is set.
- If the assistant returns only a project `id`, ask for the finished result.
