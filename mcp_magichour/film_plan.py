"""A film made clip by clip: the plan a chat model follows. Read-only; no account access or media generation."""

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

CLIP_MAX_SECONDS = 15   # one generation holds a look this long; a longer scene is cut and continued from its last frame
CLIP_MIN_SECONDS = 4    # shorter, and several video models refuse the length
PROMPT_MAX = 2500       # the shortest prompt limit among the video models
SPEECH_PER_SECOND = 15  # letters a narrator says


class FilmSubject(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=40, description="Short name the beats use, such as Marcus.")
    looks: str = Field(min_length=1, max_length=400, description="How it looks, repeated in every clip that shows it so it stays the same.")


class FilmBeat(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=600, description="What happens and what is seen, in one shot.")
    seconds: int = Field(ge=1, le=CLIP_MAX_SECONDS, description="How long it lasts.")
    subjects: list[str] = Field(default=[], description="Names of the subjects seen in this beat.")
    continues: bool = Field(False, description="True when it carries on from the beat before: same place, same people, no cut.")
    says: str | None = Field(None, max_length=400, description=(
        "A narrator's line, if any. It starts when this beat starts; keep it short enough to end before the next line."))


class FilmStory(BaseModel, extra="forbid"):
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = Field(description="The user's choice; else 9:16 for TikTok, Reels or Shorts, 16:9 for YouTube or web, 1:1 for a feed.")
    look: str = Field(min_length=1, max_length=400, description="Style, light and setting shared by the whole film.")
    subjects: list[FilmSubject] = Field(default=[], max_length=6)
    beats: list[FilmBeat] = Field(min_length=1, max_length=20, description="The story, in order.")
    voice: str | None = Field(None, description="The narrator: a voice_name from voices_list. Omit to choose one when the plan comes back.")
    music: str | None = Field(None, max_length=300, description="The music under the film: genre, mood, instruments. Omit for none.")


def split(beats: list[FilmBeat]) -> list[list[int]]:
    """Beat numbers (from 0) grouped into clips: a beat that continues stays in the clip before it while the clip fits."""
    clips: list[list[int]] = []
    for n, beat in enumerate(beats):
        if n and beat.continues and sum(beats[i].seconds for i in clips[-1]) + beat.seconds <= CLIP_MAX_SECONDS:
            clips[-1].append(n)
        else:
            clips.append([n])
    return clips


def plan(story: FilmStory) -> dict[str, Any]:
    looks = {s.name: s.looks for s in story.subjects}
    unknown = sorted({name for beat in story.beats for name in beat.subjects} - set(looks))
    problems = [f"Beats name subjects that are not listed: {', '.join(unknown)}."] if unknown else []
    if story.beats[0].continues:
        problems.append("Beat 1 cannot continue: nothing comes before it.")
    groups, clips = split(story.beats), []
    if len(groups) > 10:   # what assemble_film joins
        problems.append(f"The story makes {len(groups)} clips; the most is 10. Use fewer beats, or let more of them continue.")
    if unknown:   # the prompts need every subject's looks
        return {"ok": False, "problems": problems}
    for n, group in enumerate(groups):
        beats, at, shots = [story.beats[i] for i in group], 0, []
        for beat in beats:
            shots.append(f"{at}-{at + beat.seconds} s: {beat.text}")
            at += beat.seconds
        seconds = at
        shown = [f"{name}: {looks[name].rstrip('.')}." for name in dict.fromkeys(name for beat in beats for name in beat.subjects)]
        carried = beats[0].continues   # the scene was too long for one clip: this one starts where the last ended
        held = n + 1 < len(groups) and story.beats[groups[n + 1][0]].continues
        # The sentences are the interns' tested wording: without "first frame" a carried clip redrew the people, and clips made their own music.
        prompt = " ".join([
            f"A {seconds}-second {story.aspect_ratio} clip. {story.look}",
            *(["The supplied image is the first frame. Continue from it: the same people, place and light."] if carried else []),
            *shown, *shots,
            *(["End with everyone from the last action still in frame, held still for the last second."] if held else []),
            "Each action happens once, in this order. No repeated shots, no title cards, no captions, no other scenes.",
            "Sound: only the sounds of the scene itself. No music.",
        ])
        if carried:
            steps = [
                {"tool": "get_last_frame", "arguments": {"id": f"<id of clip {n}>"}},
                {"tool": "create_video_from_image", "arguments": {
                    "end_seconds": seconds, "style": {"prompt": prompt}, "assets": {"image_file_path": "<file_path from get_last_frame>"}}},
            ]
        else:
            steps = [{"tool": "create_video_from_text", "arguments": {
                "end_seconds": seconds, "aspect_ratio": story.aspect_ratio, "style": {"prompt": prompt}}}]
        clips.append({"clip": n + 1, "beats": [i + 1 for i in group], "seconds": seconds, "steps": steps})
        if seconds < CLIP_MIN_SECONDS:
            problems.append(f"Clip {n + 1} (from beat {group[0] + 1}) is {seconds} s; a clip is at least {CLIP_MIN_SECONDS} s. Lengthen it, or shorten the beats before it so it joins them.")
        if len(prompt) > PROMPT_MAX:
            problems.append(f"Clip {n + 1}'s prompt is {len(prompt)} characters; the most is {PROMPT_MAX}. Shorten look, the subjects' looks or the beats' text.")
    total, sound, starts = sum(clip["seconds"] for clip in clips), [], [sum(b.seconds for b in story.beats[:n]) for n in range(len(story.beats))]
    lines = [(n + 1, starts[n], beat.says) for n, beat in enumerate(story.beats) if beat.says]   # each line starts with its beat
    for (n, at, says), (_, until, _) in zip(lines, [*lines[1:], (0, total, "")]):
        if len(says) > (until - at) * SPEECH_PER_SECOND:
            problems.append(f"Beat {n}'s line takes about {-(-len(says) // SPEECH_PER_SECOND)} s to say and has {until - at} s before the next line or the end. Shorten it.")
    where = {i: (c + 1, starts[i] - starts[group[0]]) for c, group in enumerate(groups) for i in group}   # beat -> its clip, seconds into it
    if problems:
        return {"ok": False, "problems": problems}
    for n, at, says in lines:
        sound.append({"for": f"the line of beat {n}", "tool": "ai_voice_generator_create_audio", "arguments": {
            "style": {"prompt": says, "voice_name": story.voice or "<one voice_name from voices_list, the same for every line>"}}})
    last: dict[str, Any] = {"ids": [f"<id of clip {clip['clip']}>" for clip in clips]}
    if lines:
        last["narration"] = [{"id": f"<id for the line of beat {n}>", "clip": where[n - 1][0], "at": where[n - 1][1]} for n, _, _ in lines]
    if story.music:
        sound.append({"for": "music_id", "tool": "generate_music", "arguments": {
            "duration": min(300, max(15, total)), "style": {"prompt": story.music, "instrumental": True}}})
        last["music_id"] = "<id from generate_music>"
    return {
        "ok": True, "seconds": total, "clips": clips, "sound": sound,
        "assemble": {"tool": "assemble_film", "arguments": last} if len(clips) > 1 or sound else None,
        "how": (
            "Make the clips in order: run each clip's steps, then wait_for_video_project, and keep its id. A clip that starts "
            "from a last frame needs the clip before it finished. Leave model and resolution out unless the user chose them. "
            "Run the sound steps and wait_for_audio_project. Then call assemble, if there is one, with the ids filled in."
        ),
    }


def register_film_plan(mcp: FastMCP) -> None:
    @mcp.tool(
        name="plan_film",
        title="Plan a film",
        description=(
            "Turns a story into the tool calls that make it as one film: the clips, each with its prompt and how it "
            "starts, the narration and music, and the final assemble_film call. Use for a video with more than one "
            "shot, or with narration or music; a single shot goes straight to create_video_from_text. Write the story "
            "as beats first. Does not generate media, read the account or spend credits; the clips and sound it lists do."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def plan_film(story: FilmStory) -> dict[str, Any]:
        return plan(story)
