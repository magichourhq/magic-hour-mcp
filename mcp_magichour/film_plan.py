"""A film made clip by clip: the plan a chat model follows, with its price. Read-only; no media generation."""

import asyncio
import math
import re
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .media_tools import HAN, HANGUL, KANA, TEXT_SIZES, check_text
from .openapi_auth import current_authorization_header
from .openapi_policies import VIDEO_QUOTE_TOOLS

CLIP_MAX_SECONDS = 15   # one generation holds a look this long; a longer scene is cut and continued from its last frame
CLIP_MAX_ACTIONS = 3    # more in one generation, and the model merges or drops actions (the interns' runs)
CLIP_MIN_SECONDS = 4    # shorter, and several video models refuse the length
PROMPT_MAX = 2500       # the shortest prompt limit among the video models
VOICE_WORDS_PER_SECOND = 2.5  # the narrator's pace: the interns measured 3.0 and 2.6 (22 words in 7.3 s, 16 in 6.2 s); the slower, so a line fits
LETTERS_PER_WORD = 7  # a line also counts a word for every 7 letters: numbers and web addresses have few spaces
# Scripts whose letters take longer to say, and how many of them count as a word. The voice generator read 39 Chinese characters in
# 7.5 s, 50 Japanese in 8.1 s, 47 Korean in 8.6 s and 74 Thai letters in 6.6 s
SLOW_LETTERS = ((f"[{KANA}{HANGUL}{HAN}]", 2), ("[\u0e00-\u0e7f]", 4))
REFERENCE_MODEL = "minimax-h3"  # the interns' model for a clip with a subject's picture: it takes named references, on every plan
# It also speaks the lines of characters who talk. In testing it said them word for word, in the right mouth; given a voice
# recording to follow, it added made-up words in 7 of 11 clips, so a voice is described in words.
PICTURED_MAX_SECONDS = 30  # what it makes in one call: a scene that shows a pictured subject all through stays one clip this long (the interns' rule)
FREE_CLIP_SECONDS = 10  # a Free account's longest video, pictured or not (FREE_DURATION_GUIDANCE in openapi_policies)
MUSIC_TAIL_SECONDS = 2  # the interns' margin: a track a little short of what was asked still lasts the film; assembly cuts the rest
TALK_FPS, TALK_CREDITS_PER_FRAME = 24, 2  # what 14 of them were charged on Dec 21 (6.19 s: 298, 8.2 s: 394); the API has no estimate for it
TALK_MAX_SECONDS = 300  # the longest create_talking_photo in its default mode (realistic)
# A talking photo moves only the face and head of what it is given: the framing and the mouth are set by this picture.
# The quiet moment comes first: told "warm smile" in the looks, the image model drew a toothy grin that the mouth then held.
PORTRAIT = ("A portrait of one character for a talking-head video, in a quiet moment just before they speak: calm face, mouth closed, lips together. "
            "{looks}. {look}. Head and shoulders, centred, facing the camera and looking into the lens, the face fully visible with nothing in front of it. "
            "Lips closed, no teeth showing. No text, no captions.")
# The three checks below are the interns', each from a paid run that went wrong (their evidence is in the messages).
ENTERS = re.compile(r"\b(enters?|entering|walks? (?:in|up|over|into)|arrives?|comes? (?:in|over|into)|joins?|appears?|steps? in(?:to)?|(?:walk|run|step)(?:s|ing)? (?:in|into)|runs? (?:in|up))\b", re.I)
FRAMING = re.compile(r"\b(close|medium|wide|two[- ]shot|over[- ]the[- ]shoulder|from behind|aerial|overhead|top[- ]down)\b", re.I)


def framing(text: str) -> set[str]:
    """The framing a beat's text opens with ("Close two-shot: ...", "Wide shot from behind, ..."); empty if none, or if it keeps the
    shot ("Same ..."). Only a head that opens with framing, or a named shot, counts: "Close the door", "eyes wide" and "She steps
    close to him: ..." are not framing."""
    head = text.split(":", 1)[0] if ":" in text[:50] else ""
    if not (FRAMING.match(head) or re.match(r"same\b", head, re.I)):
        head = (re.match(r"(?:an? )?(?:[\w-]+ ){0,2}(?:[\w-]*shot|close-up|view|angle)\b(?: from behind)?", text, re.I) or [""])[0]
    return set() if re.search(r"\bsame\b", head, re.I) else {m.lower().replace("-", " ") for m in FRAMING.findall(head)}


class FilmSubject(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=40, description="Short name the beats use, such as Marcus.")
    looks: str = Field(min_length=1, max_length=400, description="How it looks, repeated in every clip that shows it so it stays the same.")
    picture: str | None = Field(None, pattern=r"^(https?://|api-assets/)\S+$", description=(
        "A photo of it when its exact look matters (the user's face, their product, a logo): a file_path from "
        "upload_chatgpt_image or get_upload_urls, or the picture's URL. Every clip made from text that shows it takes the "
        "photo as a reference. In the interns' tests a product known only by its name came out wrong; its photo kept it "
        "right in every shot. Never use generate_image for a real person or product: it invents the look. For a made-up "
        "character in more than one clip, make one picture with generate_image and use its download URL, so every clip "
        "shows the same character."))
    sounds_like: str | None = Field(None, max_length=120, description=(
        "For one who talks (said_by): their voice, repeated in every clip so it stays close: age, tone, pace, accent (a man of 50, "
        "warm and low, slow, Texan accent)."))
    voice: str | None = Field(None, description="The id of a voice from voices_list, not its name, when they speak on camera; omit for the film's voice.")


class FilmBeat(BaseModel, extra="forbid"):
    # The wording of these two comes from the interns' test runs: an umbrella came from nowhere in a close-to-wide clip, a man
    # rose into the air with the plane in a clip of seven actions, a 12 s flight written as one beat with its take-off gave 4 s of flight.
    text: str = Field(min_length=1, max_length=600, description=(
        "What is seen: one action in one shot, and the framing if it matters (wide, close). Write the action as its start, "
        "its move and its end: where each person and thing is at the start and at the end (a closed umbrella in her hand, "
        "then open over both heads). A new framing or camera angle, a fourth action, or an action that does not depend on "
        "the one before is a new beat. A change the film must show (a pour that fills a glass, a stage of a build) is one "
        "beat for each stage. A beat that does not continue shares only the film's look and the subjects' looks with the "
        "one before: say again where it is and how things stand. Keep every detail the user gave, word for word. No "
        "colour codes: name the colour. No words on screen here: the clips are made without them; they go in words."))
    seconds: int = Field(ge=1, le=CLIP_MAX_SECONDS, description=(
        "How long it lasts. An action the user gives a length (it flies for 12 seconds) is a beat of that length; its "
        "start and its end (the take-off, the landing) are beats of their own. A beat that does not continue, or that "
        "does not fit in the clip before it, is a clip of its own and needs 4 s or more; split an action over 15 s "
        "(10 s on a Free account) into beats that continue."))
    subjects: list[str] = Field(default=[], description="Names of the subjects seen in this beat.")
    continues: bool = Field(False, description=(
        "True when it carries on from the beat before: same place, same people, no cut. Keep one motion that goes on "
        "(a logo forming, a jump and its landing) together this way. A beat in a new place does not continue: a clip "
        "that starts from the last one's final frame stays in that place whatever the text says. A beat that continues with a "
        "new framing starts a new clip from the last frame, where the camera moves to it; in a film with said_by it stays in the clip."))
    sounds: str | None = Field(None, max_length=200, description=(
        "What this beat sounds like, made with the clip (an espresso machine hissing, milk steaming). Any beat with sounds makes "
        "every clip with sound; some models charge more for it. Not speech and not music: the narrator and music are their own tracks, "
        "and a character's words go in says."))
    says: str | None = Field(None, max_length=400, description=(
        "The line spoken in this beat, if any: by the narrator, by the subject in on_camera, or by the character in said_by. Only the words that "
        "are heard: how a character says them (whispering, laughing) goes in text. It starts when this beat starts and "
        f"must end before the next line: about {VOICE_WORDS_PER_SECOND} words a second (10 words in 4 s), or 5 characters of Chinese, Japanese or Korean. Fill that time; a line that is short leaves silence."))
    said_by: str | None = Field(None, description=(
        "The name of the subject who says this beat's line in the scene, lips moving: characters who talk to each other. Omit for the "
        "narrator. One beat is one line by one character; the answer is the next beat, which continues, also in a closer or new framing: "
        "a beat that does not continue draws the room and the faces again. List everyone in the shot in subjects, frame them so the "
        "speaker's face is seen, and leave the talking out of text: it is what they do as they say it."))
    on_camera: str | None = Field(None, description=(
        "The name of the subject who speaks this beat's says to the viewer, lips in sync: a presenter, teacher, host, founder "
        "or anyone talking to camera. The clip is their picture (or a portrait the plan makes from their looks and the film's "
        "look) speaking the line, so it lasts as long as the line. A video model's clip with a narrator over it does not "
        "lip-sync. Leave out for a narrator's voiceover, and for characters who talk to each other (said_by). Beats of one speaker that continue are one take."))
    captions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default=[], max_length=40, description=(
        "Only when the user wants captions or subtitles: says, word for word, cut where a speaker would take a breath into phrases of "
        "2 to 5 words (up to 28 letters, or 12 Chinese or Japanese characters). Assembly shows each while it is said. For subtitles "
        "in another language, the translation of says, cut the same way. Every beat with says gets them. If people "
        "also talk in the clips, give no beat captions, the narrator's neither, and run add_subtitles_to_video once on the whole finished film."))
    words: str | None = Field(None, max_length=200, description=(
        "Words on screen for this beat (a title, a price, a call to action), drawn over the film at assembly, spelled as given; "
        "a video model misspells them. Arabic, Persian or Urdu as typed, not reversed."))
    footage: str | None = Field(None, description=(
        "The user's own video, shown in this beat as it is instead of a generated clip: the id of a completed video project, "
        "or \"attached\" for a video the user attached in ChatGPT. The part from footage_start for seconds is used, so it must "
        "be that long; a longer video is several footage beats, each with its own footage_start. The beat does not continue "
        "and is a clip of its own, which may be under 4 s. text says what it shows, for a next beat that continues from its last frame."))
    footage_start: float = Field(0, ge=0, description="Where in the user's video this beat's part starts, in seconds.")


class FilmStory(BaseModel, extra="forbid"):
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = Field(description="The user's choice; else 9:16 for TikTok, Reels or Shorts, 16:9 for YouTube or web, 1:1 for a feed.")
    look: str = Field(min_length=1, max_length=400, description=(
        "Style, light and setting shared by the whole film. It is copied into every clip, so it must be true of every "
        "clip: no actions, no people, no words on screen, no model names."))
    subjects: list[FilmSubject] = Field(default=[], max_length=6)
    beats: list[FilmBeat] = Field(min_length=1, max_length=20, description=(
        "The story, in order. Beats that continue share a clip of up to 15 s and three actions (30 s when a subject with a picture "
        "is in every one of them and has no said_by: a clip cut from a last frame cannot take the picture; 10 s for either on a Free account); "
        "the film has at most 10 clips."))
    free: bool = Field(False, description=(
        f"True when get_account_info's tier is Free: its videos are at most {FREE_CLIP_SECONDS} s, so the clips are cut shorter."))
    voice: str | None = Field(None, description="The voice of the narrator and of anyone on camera: the id of a voice from voices_list, not its name. Omit to choose one when the plan comes back.")
    music: str | None = Field(None, max_length=300, description=(
        "The music under the film: genre, mood, instruments. A reel, an ad or a social post gets music unless the user says "
        "otherwise; omit for none."))
    own_music: bool = Field(False, description="True when the user attached their own music in ChatGPT: it goes under the film, and music is not made.")


def actions(beat: FilmBeat) -> int:
    return 1 + beat.text.count(";")   # not "then": a beat says how its one action ends with it


def spoken_words(line: str) -> float:
    """How many words of VOICE_WORDS_PER_SECOND the line takes to say."""
    words = sum(map(str.isdigit, line))   # a digit is said as a word or more
    for letters, per_word in SLOW_LETTERS:
        if slow := re.findall(letters, line):   # their marks (, 。) are not words: the paces above include the pauses
            words += len(slow) / per_word
            line = " ".join(re.sub(rf"{letters}|[^\w\s]", "", line).split())
    return words + max(len(line.split()), round(len(line) / LETTERS_PER_WORD))


def shot_changes(beats: list[FilmBeat]) -> set[int]:
    """Beat numbers (from 0) that continue with a framing other than the scene's running shot."""
    shot, changes = set(), set()
    for n, beat in enumerate(beats):
        shot = shot if beat.continues else set()
        if shot and framing(beat.text) - shot:
            changes.add(n)
        shot = framing(beat.text) or shot
    return changes


def split(beats: list[FilmBeat], pictured: frozenset[str] | set[str] = frozenset(), shots: bool = True, free: bool = False) -> list[list[int]]:
    """Beat numbers (from 0) grouped into clips: a beat that continues stays in the clip before it while the clip fits, in
    seconds and in actions (CLIP_MAX_ACTIONS), and does not change the shot (the interns' fix: a new shot gets its own clip,
    from the last frame). A clip cut off this way starts from the last frame of the one before.
    pictured: subjects with a picture; a clip made from text (not continued) that shows one in every beat holds up to
    PICTURED_MAX_SECONDS: it takes the picture, and a clip from a last frame cannot.
    shots: cut at new shots, except in a film whose characters talk: REFERENCE_MODEL cut to them inside the clip as written, and a
    clip per line changed the look and the voices. Dropped (the shots stay in their clips, with the warning) when the cuts make a plan refuses (more than 10
    clips, or one under CLIP_MIN_SECONDS) and the split without them does not.
    free: every clip holds up to FREE_CLIP_SECONDS. A beat with footage is a clip of its own.
    A clip of someone speaking on camera (on_camera) holds only their beats that continue, up to TALK_MAX_SECONDS."""
    seconds = lambda clip: sum(beats[i].seconds for i in clip)
    photo = lambda clip: not beats[clip[0]].continues and not any(beats[i].said_by for i in clip) and pictured.intersection(*(beats[i].subjects for i in clip))
    def fits(clip: list[int]) -> bool:
        speakers = {beats[i].on_camera for i in clip}
        if speakers != {None}:   # one take of one speaker; a later title would need the line's timing, unknown until it is made
            return len(speakers) == 1 and not any(beats[i].words for i in clip[1:]) and seconds(clip) <= TALK_MAX_SECONDS
        return (len(clip) == 1 or not any(beats[i].footage for i in clip)) and seconds(clip) <= (
            FREE_CLIP_SECONDS if free else PICTURED_MAX_SECONDS if photo(clip) else CLIP_MAX_SECONDS)
    short = lambda clip: seconds(clip) < CLIP_MIN_SECONDS and not beats[clip[0]].on_camera   # a talking photo has no such floor
    count = lambda clip: sum(actions(beats[i]) for i in clip)
    def keeps(clip: list[int], n: int) -> bool:   # a shot cut at beat n would lose a picture in a beat that joins this clip without it
        grown = list(clip)
        for j in range(n, len(beats)):
            if beats[clip[0]].continues or not beats[j].continues or not fits([*grown, j]) or count([*grown, j]) > CLIP_MAX_ACTIONS:
                return False
            if pictured.intersection(beats[j].subjects):
                return True
            grown.append(j)
        return False
    changes = shot_changes(beats) if shots and not any(beat.said_by for beat in beats) else set()
    cut: list[list[int]] = []
    for n, beat in enumerate(beats):   # no cut on actions or shots before a clip is long enough to make; no cut on a shot that
        if (n and beat.continues and fits([*cut[-1], n]) and (beat.on_camera or seconds(cut[-1]) < CLIP_MIN_SECONDS   # would lose a picture
                or (count(cut[-1]) + actions(beat) <= CLIP_MAX_ACTIONS and (n not in changes or keeps(cut[-1], n))))):
            cut[-1].append(n)
        else:
            cut.append([n])
    clips: list[list[int]] = []
    for clip in cut:   # a leftover too short to make takes the last beat of the clip before, or else goes back into it (with the warning)
        if clips and beats[clip[0]].continues and short(clip):
            moved = [clips[-1][-1], *clip]
            movable = seconds(clips[-1][:-1]) >= CLIP_MIN_SECONDS <= seconds(moved) and fits(moved) and count(moved) <= CLIP_MAX_ACTIONS
            back = clips[-1] + clip   # a short new shot goes back rather than take the old shot's end, within the action limit
            if fits(back) and (not movable or clip[0] in changes and count(back) <= CLIP_MAX_ACTIONS):
                clips[-1] = back
                continue
            if movable:
                clips[-1].pop()
                clip = moved
        clips.append(clip)
    def pull(clips: list[list[int]], i: int) -> list[list[int]] | None:   # clip i still short: move the cuts before it earlier
        if not (i and beats[clips[i][0]].continues and len(clips[i - 1]) > 1):   # (10 + 8 + 3 s becomes 5 + 8 + 8 s), or None
            return None
        before, clip = clips[i - 1][:-1], [clips[i - 1][-1], *clips[i]]
        # the moved beat starts from the last frame: everyone in it must be there or come in (plan's warning), and leaving a clip
        # from text loses a picture of whoever is not there
        moved, there = beats[clip[0]], set(beats[before[-1]].subjects)
        missing = set(moved.subjects) - there
        lost = missing and (not ENTERS.search(moved.text) or not beats[before[0]].continues and pictured.intersection(missing))
        if lost or not fits(clip) or count(clip) > CLIP_MAX_ACTIONS:
            return None
        out = [*clips[:i - 1], before, clip, *clips[i + 1:]]
        return pull(out, i) if seconds(clip) < CLIP_MIN_SECONDS else pull(out, i - 1) if seconds(before) < CLIP_MIN_SECONDS else out
    def pulled(clips: list[list[int]]) -> list[list[int]]:
        for i in range(len(clips)):
            if short(clips[i]):
                clips = pull(clips, i) or clips
        return clips
    bad = lambda clips: len(clips) > 10 or any(short(clip) and not beats[clip[0]].footage for clip in clips)   # plan refuses these
    if shots and bad(clips):   # the split without shot cuts first, as before; then each with its cuts moved back
        plain = split(beats, pictured, False, free)
        return next((option for option in (plain, pulled(clips), pulled(plain)) if not bad(option)), clips)
    return clips


def plan(story: FilmStory) -> dict[str, Any]:
    story = story.model_copy(update={"beats": [   # whoever talks is seen in the beat; an empty on_camera is nobody
        beat.model_copy(update={"on_camera": beat.on_camera or None, "subjects": list(dict.fromkeys(
            [*beat.subjects, *(name for name in (beat.said_by, beat.on_camera) if name)]))})
        for beat in story.beats]})
    looks = {s.name: s.looks for s in story.subjects}
    voices = {s.name: s.sounds_like for s in story.subjects if s.sounds_like}
    subjects = {s.name: s for s in story.subjects}
    speakers = list(dict.fromkeys(beat.on_camera for beat in story.beats if beat.on_camera))
    unknown = sorted({name for beat in story.beats for name in beat.subjects} - set(looks))
    problems = [f"Beats name subjects that are not listed: {', '.join(unknown)}."] if unknown else []
    if story.beats[0].continues:
        problems.append("Beat 1 cannot continue: nothing comes before it.")
    problems += [f"Beat {n + 1} has footage, so it cannot continue: the user's video is a clip of its own." for n, beat in enumerate(story.beats) if beat.footage and beat.continues]
    problems += [f"Beat {n + 1} has said_by, so it needs says: the line {beat.said_by} speaks." for n, beat in enumerate(story.beats) if beat.said_by and not beat.says]
    problems += [f"Beat {n + 1} has footage, so leave said_by out: the user's video has its own sound." for n, beat in enumerate(story.beats) if beat.said_by and beat.footage]
    talkers = {beat.said_by for beat in story.beats if beat.said_by}
    drawn: dict[str, list[int]] = {}   # a subject with no picture -> the clips made from text that show it
    problems += [f"Beat {n + 1} has said_by and on_camera; use one: said_by for characters who talk to each other, on_camera for someone who talks to the viewer." for n, beat in enumerate(story.beats) if beat.said_by and beat.on_camera]
    problems += [f"Beat {n + 1} is on camera, so it needs says: the line {beat.on_camera} speaks." for n, beat in enumerate(story.beats) if beat.on_camera and not beat.says]
    problems += [f"Beat {n + 1} has footage, so leave on_camera out: the user's video is shown with its own sound." for n, beat in enumerate(story.beats) if beat.on_camera and beat.footage]
    # a speaker with no picture gets a portrait; where clips made from a prompt show them too, it is also their reference there
    portraits = {name: f"<download url of {name}'s portrait>" for name in speakers if name in subjects and not subjects[name].picture}
    prompted = {name for beat in story.beats if not beat.on_camera for name in beat.subjects}
    pictures = {s.name: s.picture or portraits[s.name] for s in story.subjects
                if (s.picture or s.name in portraits) and (s.name in prompted or s.name not in speakers)}
    changes, groups, clips, warnings, shot = shot_changes(story.beats), split(story.beats, set(pictures), free=story.free), [], [], set()
    tags: dict[str, str] = {}   # a pictured subject's reference name, as the API takes it: a letter first, unique ignoring case
    for name in pictures:
        tag = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_-")
        tag = tag if tag[:1].isalpha() else f"S{tag}"
        while tag.lower() in {t.lower() for t in tags.values()}:
            tag += "_"
        tags[name] = tag
    # every clip on it: one model keeps one look. A Free account that names a model must ask for 480p
    chosen = {"model": REFERENCE_MODEL, **({"resolution": "480p"} if story.free else {})} if tags or talkers else {}
    sound = bool(talkers) or any(beat.sounds for beat in story.beats if not beat.on_camera)   # every clip or none: sound that cuts in and out between clips
    heard = {"audio": True} if sound else {}
    if len(groups) > 10:   # what assemble_film joins
        problems.append(f"The story makes {len(groups)} clips; the most is 10. Use fewer beats, let more of them continue, or "
                        "put fewer actions in a scene: a clip holds three."
                        + (" On camera, each beat with words starts a new take: give words to fewer of them."
                           if any(beat.on_camera and beat.words for beat in story.beats) else ""))
    if unknown:   # the prompts need every subject's looks
        return {"ok": False, "problems": problems}
    for n, group in enumerate(groups):
        beats, at, shots = [story.beats[i] for i in group], 0, []
        for beat in beats:
            # The line is joined to the action: in the interns' runs a talking verb in a sentence of its own gave made-up words after it
            line = f"{beat.text.rstrip('. ')}, and {beat.said_by} says, word for word: \"{beat.says}\"" if beat.said_by else beat.text
            if beat.said_by and (others := [name for name in beat.subjects if name in talkers - {beat.said_by}]):   # not a product
                line += f" {' and '.join(others)} {'listen' if len(others) > 1 else 'listens'}, mouth closed."
            shots.append(f"{at}-{at + beat.seconds} s: {line}" + (f" Sound: {beat.sounds.rstrip('.')}." if beat.sounds else ""))
            at += beat.seconds
        seconds, speaker = at, beats[0].on_camera
        line = " ".join(beat.says or "" for beat in beats) if speaker else ""
        if speaker:   # the take lasts as long as its line: planned by the slower of the two, so the music is not short
            seconds = max(seconds, math.ceil(spoken_words(line) / VOICE_WORDS_PER_SECOND))
        carried = beats[0].continues and not speaker   # the scene was too long for one clip: this one starts where the last ended
        names = list(dict.fromkeys(name for beat in beats for name in beat.subjects))
        pictured = [] if carried else [name for name in names if name in tags]   # image to video takes no references
        # The interns' tested wording for a picture reference
        shown = [f"{f'@{tags[name]} is the reference for ' if name in pictured else ''}{name}: {looks[name].rstrip('.')}." + (
            f" {name}'s voice: {voices[name].rstrip('.')}." if name in voices and any(beat.said_by == name for beat in beats) else "") for name in names]
        if pictured:
            guides = " and ".join(f"@{tags[name]}" for name in pictured)
            shown.append(f"Use {guides} as {'likeness guides' if len(pictured) > 1 else 'a likeness guide'}, not "
                         f"{'pasted photos' if len(pictured) > 1 else 'a pasted photo'}. Build the scene around {'them' if len(pictured) > 1 else 'it'}.")
        for name in names if not carried and not beats[0].footage and not speaker else []:
            if name not in tags:
                drawn.setdefault(name, []).append(n + 1)
        held = n + 1 < len(groups) and story.beats[groups[n + 1][0]].continues and not story.beats[groups[n + 1][0]].on_camera
        # The sentences are the interns' tested wording: without "first frame" a carried clip redrew the people.
        prompt = " ".join([
            f"A {seconds}-second {story.aspect_ratio} clip. {story.look}",
            *(["The supplied image is the first frame. Continue from it: the same people, place and light."] if carried else []),
            # the start frame has the last shot's framing: a clip from it cannot cut, so it makes the change one move
            *(["The camera moves from the first frame's view to the framing below in the first second, one smooth move."]
              if group[0] in changes else []),
            *shown, *shots,
            # no hold before a new shot: the next clip moves the camera, and a motion would stop for a second
            *([f"End with everyone from the last action still in frame{'' if groups[n + 1][0] in changes else ', held still for the last second'}."] if held else []),
            *(["After the last line nobody speaks." if any(beat.said_by for beat in beats) else "Nobody speaks."] if talkers else []),
            "Each action happens once, in this order. No repeated shots, no title cards, no captions, no other scenes.",
            # the interns' sentence; music is one track for the whole film, added at assembly
            *([f"Sound: only {'the voices and ' if any(beat.said_by for beat in beats) else ''}the sounds of the scene itself. No music."] if sound else []),
        ])
        if footage := beats[0].footage:   # the user's own video, cut to its beat and set to the film's shape: nothing is generated
            start = beats[0].footage_start
            steps = [{"tool": "trim_video", "arguments": {
                **({"video": f"<the video the user attached for beat {group[0] + 1}>"} if footage == "attached" else {"id": footage}),
                "start_seconds": start, "end_seconds": start + seconds}},
                {"tool": "wait_for_video_project", "arguments": {"id": "<id from trim_video>"}},   # reframe reads a finished project
                # crop when the next clip starts from its last frame: a fill's blurred bars would carry into it
                {"tool": "reframe_video", "arguments": {"id": "<id from trim_video>", "aspect_ratio": story.aspect_ratio, **({"fit": "crop"} if held else {})}}]
        elif speaker:   # the line first: the talking photo lasts as long as its recording
            steps = [
                {"tool": "ai_voice_generator_create_audio", "arguments": {"style": {"prompt": line, "voice_name": (
                    subjects[speaker].voice or story.voice or "<one voice_name from voices_list, the same for all their lines>")}}},
                {"tool": "wait_for_audio_project", "arguments": {"id": "<id from ai_voice_generator_create_audio>"}},
                {"tool": "create_talking_photo", "arguments": {"assets": {
                    "image_file_path": subjects[speaker].picture or portraits[speaker], "audio_file_path": "<download url from wait_for_audio_project>"},
                    "start_seconds": 0, "end_seconds": "<duration_seconds from wait_for_audio_project>"}},
            ]
            if subjects[speaker].picture:   # the take has its picture's shape: set it to the film's, or it would set the film's
                steps += [{"tool": "wait_for_video_project", "arguments": {"id": "<id from create_talking_photo>"}},
                          {"tool": "reframe_video", "arguments": {"id": "<id from create_talking_photo>", "aspect_ratio": story.aspect_ratio,
                                                              **({"fit": "crop"} if held else {})}}]
        elif carried:
            steps = [
                {"tool": "get_last_frame", "arguments": {"id": f"<id of clip {n}>"}},
                {"tool": "create_video_from_image", "arguments": {
                    "end_seconds": seconds, "style": {"prompt": prompt}, **chosen, **heard, "assets": {"image_file_path": "<file_path from get_last_frame>"}}},
            ]
        else:
            steps = [{"tool": "create_video_from_text", "arguments": {
                "end_seconds": seconds, "aspect_ratio": story.aspect_ratio, "style": {"prompt": prompt}, **chosen, **heard,
                **({"references": [{"name": tags[name], "file_path": pictures[name]} for name in pictured]} if pictured else {})}}]
        clips.append({"clip": n + 1, "beats": [i + 1 for i in group], "seconds": seconds, "steps": steps})
        if speaker and any(beat.sounds for beat in beats):
            warnings.append(f"Clip {n + 1}'s sounds are left out: {speaker}'s take on camera has only their voice.")
        if speaker and (others := [name for name in names if name != speaker]):
            warnings.append(f"Clip {n + 1} is only {speaker}'s picture speaking, so it will not add {' or '.join(others)}. "
                            "Show what is missing in a cutaway beat.")
        if story.free and seconds > FREE_CLIP_SECONDS and not (footage or speaker):   # one beat longer than a clip
            problems.append(f"Clip {n + 1} (from beat {group[0] + 1}) is {seconds} s; a Free account makes {FREE_CLIP_SECONDS} s at most. Split the beat into beats that continue.")
        if speaker and seconds > TALK_MAX_SECONDS:
            problems.append(f"Clip {n + 1}'s lines take about {seconds} s; a take on camera is at most {TALK_MAX_SECONDS} s. Cut words, or set continues to false on a later beat.")
        if seconds < CLIP_MIN_SECONDS and not (footage or speaker):
            problems.append(f"Clip {n + 1} (from beat {group[0] + 1}) is {seconds} s; a clip is at least {CLIP_MIN_SECONDS} s. Lengthen it"
                            + ("." if carried and story.beats[group[0] - 1].on_camera else
                               ", or set continues to false: a beat cannot join footage." if carried and story.beats[group[0] - 1].footage
                               else ", or shorten the beats before it so it joins them."))
        if len(prompt) > PROMPT_MAX and not (footage or speaker):
            problems.append(f"Clip {n + 1}'s prompt is {len(prompt)} characters; the most is {PROMPT_MAX}. Shorten look, the subjects' looks or the beats' text.")
        # who the last frame shows: the subjects of the beat that ends the clip before. A subject is fine if the first beat that shows it says it comes in
        there = set(story.beats[group[0] - 1].subjects) if carried else None
        new = sorted(name for name in looks if there is not None and name not in there and any(
            name in beat.subjects for beat in beats) and not ENTERS.search(next(beat.text for beat in beats if name in beat.subjects)))
        if new:
            warnings.append(   # a warning, not a refusal: a subject here can be a thing taken from a pocket
                f"Clip {n + 1} starts from the last frame of clip {n}, but {' and '.join(new)} {'is' if len(new) == 1 else 'are'} not in beat {group[0]}, where clip {n} ends: "
                f"the video model gives a person's action to whoever is in that frame (in testing, the wrong person said the line). Add "
                f"{' and '.join(new)} to the subjects and text of beat {group[0]}, or say in the beat that first shows them how they come into the "
                f"frame (walks in, enters), or set continues to false on beat {group[0] + 1}.")
        lost = sorted(name for name in names if carried and name in tags and name not in story.beats[group[0] - 1].subjects)
        if lost:
            warnings.append(
                f"Clip {n + 1} starts from the last frame of clip {n}, so it takes no pictures, and {' and '.join(lost)} "
                f"{'is' if len(lost) == 1 else 'are'} not in that frame: the model draws {'them' if len(lost) > 1 else 'it'} from the words alone. "
                f"Set continues to false on beat {group[0] + 1}, or show {' and '.join(lost)} in beat {group[0]} already.")
        if sum(map(actions, beats)) > CLIP_MAX_ACTIONS and not (footage or speaker):   # one beat with several, or beats too short to cut into two clips
            warnings.append(
                f"Clip {n + 1} holds about {sum(map(actions, beats))} actions in {seconds} s. After three, the model merges or drops actions (in testing, "
                "seven in 12 s: a man rose into the air with the plane; three: he stayed on the sand). Give each action its own beat that "
                "continues, with seconds enough for two clips of 4 s or more.")
        shot = shot if carried else set()   # a carried clip starts on the shot the last one ended on
        changed = []
        for k, beat in enumerate(beats):   # a new shot on a carried clip's first beat is at the cut
            if k and shot and framing(beat.text) - shot:
                changed.append(beat)
            shot = framing(beat.text) or shot
        if changed and not talkers and not speaker:
            warnings.append(
                f"Clip {n + 1} changes the shot with no cut ({changed[0].text[:40]}...). The model turns a new shot inside a clip into an unclear move (in testing, "
                "close two-shot then wide from behind: a second umbrella came in front of the camera). " + (
                    f"The plan keeps it in one clip so the picture of {' and '.join(sorted(kept))} stays: a clip from a last frame takes "
                    "none. Set continues to false on the beat with the new shot (a new clip from text, with the picture) and say again where it is."
                    if (kept := {name for b in beats[beats.index(changed[0]):] for name in b.subjects} & set(pictured)) else
                    "The plan cuts at a new shot when both sides make clips of 4 s or more; here one would be shorter. Lengthen the beats, "
                    "or set continues to false on the beat with the new shot and say again where it is."))
    for name, numbers in drawn.items():
        if len(numbers) > 1:
            warnings.append(   # in testing, a boy's face, glasses and shoes changed in each clip; with one picture they stayed
                f"{name} is in clips {', '.join(map(str, numbers[:-1]))} and {numbers[-1]} with no picture, so each clip draws {name} again from the words "
                f"and the look changes. If {name} is made up, run generate_image once for a full-body picture of {name} on a plain background, in the "
                f"film's look, check it matches the words, set it as the subject's picture and plan again. If {name} is real, ask the user for a photo.")
    total, sound, starts = sum(clip["seconds"] for clip in clips), [], [sum(b.seconds for b in story.beats[:n]) for n in range(len(story.beats))]
    spoken = [(n + 1, starts[n], beat) for n, beat in enumerate(story.beats) if beat.says]   # each line starts with its beat
    lines = [(n, at, beat.says) for n, at, beat in spoken if not beat.on_camera and not beat.said_by]   # the narrator's; the others are in their clip
    ends = {i: starts[group[-1]] + story.beats[group[-1]].seconds for group in groups for i in group}   # beat -> the second its clip ends
    for (n, at, beat), (_, until, _) in zip(spoken, [*spoken[1:], (0, sum(b.seconds for b in story.beats), None)]):
        if beat.said_by:   # a character cannot talk on into the next clip, as the narrator can
            until = min(until, ends[n - 1])
        words = 0 if beat.on_camera else spoken_words(beat.says)
        if words > (until - at) * VOICE_WORDS_PER_SECOND:   # in testing, 12 words in a 4 s beat ran past the film's end
            problems.append(f"Beat {n}'s line is about {words:.0f} words: {words / VOICE_WORDS_PER_SECOND:.1f} s at "
                            f"{VOICE_WORDS_PER_SECOND} words a second, and {until - at} s before the next line or the end. Cut words or make the beats longer.")
    frame = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}[story.aspect_ratio]
    for n, beat in enumerate(story.beats):   # what assemble_film would refuse, after every clip is made
        for kind, drawn in (("words", [beat.words] if beat.words else []), ("captions", beat.captions)):
            try:
                for text in drawn:
                    check_text(text, frame, TEXT_SIZES["normal"])
            except ValueError as error:
                problems.append(f"Beat {n + 1}'s {kind}: {error}")
        if beat.captions and (not beat.says or beat.said_by or beat.on_camera):
            problems.append(f"Beat {n + 1} has captions and no narrator's line in says. Text of its own goes in words; for what people say in the clips, use add_subtitles_to_video on the finished film.")
    where = {i: (c + 1, starts[i] - starts[group[0]]) for c, group in enumerate(groups) for i in group}   # beat -> its clip, seconds into it
    if problems:
        return {"ok": False, "problems": problems}
    # over the cutaways, a lone speaker's voice unless the story names a narrator's
    narrator = story.voice or (subjects[speakers[0]].voice if len(speakers) == 1 else None) or (
        f"<the voice id chosen for {speakers[0]}'s lines>" if len(speakers) == 1
        else "<the id of one voice from voices_list, the same for every line>")
    for n, at, says in lines:
        sound.append({"for": f"the line of beat {n}", "tool": "ai_voice_generator_create_audio", "arguments": {
            "style": {"prompt": says, "voice_name": narrator}}})
    last: dict[str, Any] = {"ids": [f"<id of clip {clip['clip']}>" for clip in clips]}
    if talkers or speakers:
        last["clips_talk"] = [n + 1 for n, group in enumerate(groups) if any(story.beats[i].said_by or story.beats[i].on_camera for i in group)]
    if lines:
        last["narration"] = [{"id": f"<id for the line of beat {n}>", "clip": where[n - 1][0], "at": where[n - 1][1],
                              **({"captions": story.beats[n - 1].captions} if story.beats[n - 1].captions else {})} for n, _, _ in lines]
    if texts := [{"text": b.words, "clip": where[i][0], "at": where[i][1], "seconds": b.seconds, **({"place": "top"} if any(beat.captions for beat in story.beats) else {})}   # captions are at the bottom
                 for i, b in enumerate(story.beats) if b.words]:
        last["texts"] = texts
    if story.own_music:
        last["music"] = "<the music the user attached>"
    elif story.music:
        sound.append({"for": "music_id", "tool": "generate_music", "arguments": {
            "duration": min(300, max(15, total + MUSIC_TAIL_SECONDS)), "style": {"prompt": story.music, "instrumental": True}}})
        last["music_id"] = "<id from generate_music>"
    faces = [{"for": f"{name}'s portrait", "steps": [
        {"tool": "generate_image", "arguments": {"image_count": 1, "aspect_ratio": story.aspect_ratio, "style": {"prompt": PORTRAIT.format(looks=looks[name].rstrip("."), look=story.look.rstrip("."))}}},
        {"tool": "wait_for_image_project", "arguments": {"id": "<id from generate_image>"}}]} for name in portraits]
    return {
        "ok": True, "seconds": total, **({"portraits": faces} if faces else {}), "clips": clips, "sound": sound, "warnings": warnings,
        "assemble": {"tool": "assemble_film", "arguments": last} if len(clips) > 1 or sound or texts or story.own_music or speakers or talkers else None,
        "how": (
            ("Make the footage clips first: trim_video keeps only what the video has, so if one comes out shorter than its beat, "
             "plan again with that length before anything is generated. " if any(b.footage for b in story.beats) else "") +
            ("Make the portraits first and use each one's download url. In a speaker's clip the line comes first: its "
             "duration_seconds is create_talking_photo's end_seconds, since a longer one repeats the first words. " if speakers else "") +
            "Make the clips in order: run each clip's steps, then wait_for_video_project, and keep its id. A clip that starts "
            "from a last frame needs the clip before it finished. Leave model and resolution out unless the user chose them "
            f"(with subjects' pictures or characters who talk the clips name {REFERENCE_MODEL}: on a Free account add resolution 480p. A model the user "
            "chose replaces it only if create_video_from_text says it takes that many image references at that length, with a "
            "resolution that model offers on the account's plan in place of 480p; "
            "else tell the user the pictures would be dropped and ask; without them, plan again with no pictures); "
            + (f"if a chosen model makes no sound, nobody would be heard: tell the user, and keep {REFERENCE_MODEL} unless they want that. " if talkers else
               "if a chosen model makes no sound and the clips have audio, tell the user the scene sounds will be missing and drop audio. ") +
            "Run the sound steps and wait_for_audio_project. Then call assemble, if there is one, with the ids filled in and "
            "clips_talk listing every clip in which people speak, such as [1, 3], the user's footage included. "
            + (f"The user's music must last the film, {total} s; a shorter track stops early, so tell the user. " if story.own_music else "") +
            "If there are warnings, fix the story and plan again before making anything, or tell the user what may go wrong."
        ),
    }


def quote(step: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The API's estimate for a step: its path and fields. None: the step costs nothing."""
    tool, given = step["tool"], step["arguments"]
    if tool in VIDEO_QUOTE_TOOLS:
        return "/v1/estimate/video", {"tool": VIDEO_QUOTE_TOOLS[tool], **{
            name: given[name] for name in ("end_seconds", "model", "resolution", "audio") if name in given}}
    if tool == "ai_voice_generator_create_audio":
        return "/v1/estimate/audio", {"tool": "ai-voice-generator", "character_count": len(given["style"]["prompt"])}
    if tool == "generate_image":
        return "/v1/estimate/image", {"tool": "ai-image-generator", "image_count": given["image_count"]}
    if tool == "generate_music":
        return "/v1/estimate/audio", {"tool": "ai-music-generator", "duration": given["duration"]}
    return None


async def price(film: dict[str, Any], api: Callable[[], Any]) -> None:
    """Adds the film's price and the account's balance to its plan, and what to do when the balance is short. The plan
    stays without a price when any part of it cannot be read: a total with a clip missing would mislead."""
    quotes = [(part, found) for part, steps in [*((part, part["steps"]) for part in [*film.get("portraits", []), *film["clips"]]), *((sound, [sound]) for sound in film["sound"])]
              for step in steps if (found := quote(step))]
    if not quotes:   # only the user's own footage
        return
    async with api() as client:
        async def read(path: str, fields: dict[str, Any] | None = None) -> dict[str, Any]:
            response = await client.get(path, params=fields, headers={"Authorization": current_authorization_header()}, timeout=10)
            response.raise_for_status()
            return response.json()
        account, *prices = await asyncio.gather(read("/v1/account"), *(read(*found) for _, found in quotes), return_exceptions=True)
    if any(isinstance(answer, BaseException) for answer in (account, *prices)):
        return
    for (part, _), estimate in zip(quotes, prices):
        part["credits"] = estimate["estimated_credits"]
        if any(step["tool"] == "create_talking_photo" for step in part.get("steps", [])):
            part["credits"] += math.ceil(TALK_FPS * part["seconds"]) * TALK_CREDITS_PER_FRAME
    credits, balance = sum(part["credits"] for part, _ in quotes), account["credits"]
    film["cost"] = {"credits": credits, "balance": balance}
    told = f"The film costs {credits} credits and the account has {balance}. "
    if credits <= balance:
        told += "Tell the user both before making anything, then carry on. "
    elif account["auto_reload"]["status"] in ("active", "auto_reload_pending"):
        told += "Auto Reload is on: it adds credits as they run low, charged to the saved card. Tell the user this and both numbers before making anything, then carry on. "
    elif (fits := film["seconds"] * balance // credits) < CLIP_MIN_SECONDS or any(clip["steps"][0]["tool"] == "trim_video" for clip in film["clips"]):
        # footage costs nothing, so a shorter film with it is not cheaper by its length
        told += "Make nothing: tell the user both, and offer the film once they have the credits. "
    else:
        film["cost"]["fits_seconds"] = fits
        told += (f"Make nothing of this plan: the film would stop part way. The balance covers about {fits} s. If the story is yours and the user named no "
                 f"length, do not stop to ask: plan it again at {fits} s, with its hook and its close, make that, and tell them what the longer one costs. "
                 f"If they named a length, or gave the scenes or lines themselves, tell them both numbers and offer {fits} s now, or this film once they have the credits. ")
    film["how"] = told + "This is the price as planned: if the user chose a model or resolution, price the clips with estimate_video and use that total instead. " + film["how"]


def register_film_plan(mcp: FastMCP, api: Callable[[], Any]) -> None:
    @mcp.tool(
        name="plan_film",
        title="Plan a film",
        description=(
            "Turns a story into the tool calls that make it as one film: the clips, each with its prompt and how it "
            "starts, the narration and music, and the final assemble_film call. Use for a video with more than one "
            "shot, with narration or music, with characters who talk to each other (says with said_by), or with anyone speaking to camera (a talking "
            "head, presenter, lesson, training video or spoken ad), and when the user asks for a plan or storyboard of such a video before anything is made: "
            "it is free, and the plan it returns is the one the tools can make. Otherwise a single shot goes straight to "
            "create_video_from_text. For someone speaking to camera, set on_camera on their beats so their lips match; "
            "cutaways are other beats with a narrator line in the same voice. "
            "Photos of its people or products go in as the subjects' pictures, the user's own videos as beats' footage and music "
            "they attached as own_music; other reference files are not for this tool. "
            "Call get_account_info first: on the Free tier set free, or the longer clips are refused. Write the story "
            "as beats first. With no story from the user, write one: a hook first, then the body, then the close; "
            "for an ad, aim the hook and the close at its audience and end on a call to action in the narrator's line, with "
            "no made-up price, date or web address; for an explainer or a list, one point per beat. Fill the length: no stretching, no pauses. "
            "The plan comes back with its price and the account's balance. "
            "Does not generate media or spend credits; the clips and sound it lists do."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def plan_film(story: FilmStory) -> dict[str, Any]:
        film = plan(story)
        if film["ok"]:
            await price(film, api)
        return film
