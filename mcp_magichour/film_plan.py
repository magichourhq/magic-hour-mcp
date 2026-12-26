"""A film made clip by clip: the plan a chat model follows, with its price. Read-only; no media generation."""

import asyncio
import math
import re
import unicodedata
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, model_validator

from .chatgpt_media import VOICES
from .media_tools import HAN, HANGUL, KANA, TEXT_SIZES, check_text
from .openapi_auth import current_authorization_header
from .openapi_policies import VIDEO_QUOTE_TOOLS

CLIP_MAX_SECONDS = 15   # one generation keeps its people, places and light this long through its cuts; at 30 s it repeated its shots
SHOT_MAX_ACTIONS = 3    # more in one shot, and the model merges or drops actions (the interns' runs)
CLIP_MIN_SECONDS = 4    # shorter, and several video models refuse the length
PROMPT_MAX = 5000       # FILM_MODEL takes 20,000; six shots with their subjects fit in this
VOICE_WORDS_PER_SECOND = 2.5  # a character's pace, acted: 30 lines in finished clips took up to 1.2 s more than this, half of them less than 0.3 s more
LETTERS_PER_WORD = 7  # a line also counts a word for every 7 letters: numbers and web addresses have few spaces
# Scripts whose letters take longer to say, and how many of them count as a word. The voice generator read 39 Chinese characters in
# 7.5 s, 50 Japanese in 8.1 s, 47 Korean in 8.6 s and 74 Thai letters in 6.6 s
SLOW_LETTERS = ((f"[{KANA}{HANGUL}{HAN}]", 2), ("[\u0e00-\u0e7f]", 4))
FILM_MODEL = "minimax-h3"  # every clip's: it makes the cuts inside a clip as written, takes named references, and runs on every plan
# It also speaks the lines of characters who talk. In testing it said them word for word, in the right mouth; given a voice
# recording to follow, it added made-up words in 7 of 11 clips, so a voice is described in words.
MUSIC_LONGER = 1.15, 4  # times the film's length, plus seconds: 28 tracks ended by themselves 0 to 7.5 s early, and assembly puts the ending at the film's
FREE_CLIP_SECONDS = 10  # a Free account's longest video (FREE_DURATION_GUIDANCE in openapi_policies)
REAL_LOOK = ("Real footage shot on a phone, handheld with small natural shake, ordinary daylight and room light, deep focus, true skin with "
             "pores and small flaws, lived-in places with everyday clutter. Not glossy, not cinematic, no slow motion.")
# The checks below are the interns', each from a paid run that went wrong (their evidence is in the messages).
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


class FilmPhoto(BaseModel, extra="forbid"):
    source: str = Field(min_length=1, description=(
        "An image project ID, 'attached' for the user's still photo in ChatGPT, or 'generate' for a new image of the "
        "moment described in text. Only generate a real product or person with their picture in subjects."))
    motion: Literal["push_in", "pull_out", "still"] = Field("push_in", description=(
        "Move the camera gently in or out, or hold still. A move crops up to 5% on each edge."))
    output_index: int = Field(1, ge=1, description="For an existing image project with several pictures, which one to use, counting from 1.")


class FilmSubject(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=40, description="Short name the beats use, such as Marcus.")
    looks: str = Field(min_length=1, max_length=400, description=(
        "How it looks, repeated in every clip that shows it so it stays the same. Only what is true in the whole film: what changes (wet, then dry with "
        "a bandana on) goes in the text of each beat, or every clip shows all of it. Dress people, also at work, in what is checked, striped, knitted or denim (a flannel shirt, "
        "a striped apron): a uniform, cap, polo, T-shirt or tote bag came out with a made-up logo, even when called blank. Use one only when the user asks for it or a picture shows it."))
    picture: str | None = Field(None, pattern=r"^(https?://|api-assets/)\S+$", description=(
        "A photo of it when its exact look matters (the user's face, their product, a logo; a house or a room for sale or rent: with no photo of it, ask for photos before you plan, for a made-up house would mislead its buyers): a file_path from "
        "upload_chatgpt_image or get_upload_urls, or the picture's URL. Every clip made from text that shows it takes the "
        "photo as a reference. In the interns' tests a product known only by its name came out wrong; its photo kept it "
        "right in every shot. A name or logo printed on it came out misspelled when the thing moved, never when it stood still: so in the beats it stands still, large, "
        "its printed side to the camera, while people, water or the camera move; where it is poured, opened or carried, its plain side is to the camera. Never use generate_image for a real person or product: it invents the look. A made-up one needs "
        "none: later clips take a frame of an earlier clip that shows it."))
    sounds_like: str | None = Field(None, max_length=120, description=(
        "For one who talks (said_by): their voice, repeated in every clip so it stays close: age, tone, pace, accent (a man of 50, "
        "warm and low, slow, Texan accent)."))


class FilmBeat(BaseModel, extra="forbid"):
    # The wording of these two comes from the interns' test runs: an umbrella came from nowhere in a close-to-wide clip, a man
    # rose into the air with the plane in a clip of seven actions, a 12 s flight written as one beat with its take-off gave 4 s of flight.
    text: str = Field(min_length=1, max_length=600, description=(
        "One shot: its framing first (Close: ..., Wide: ..., From above: ...), then where it is and one action, written as its start, "
        "its move and its end: where each person and thing is at the start and at the end (a closed umbrella in her hand, "
        "then open over both heads). Start with the action already going (the bottle is open and tipping), so no time goes on getting there. "
        "Something moves in every shot. "
        "Next to the shot before it, change the framing and the place or the angle: a detail very close, then the whole place. Show what a real person would film: a specific place "
        "with its everyday mess, a real reaction, not people smiling at a product. A change the film must show (a pour that fills a "
        "glass, a stage of a build) is one beat for each stage. After a cut the model has forgotten the story: say again "
        "where it is and how each person and thing looks by now (dry and brushed, the blue bandana on). For what is empty or gone, write what is there to see instead "
        "(a pizza box with only crumbs and a grease stain): an empty box came out full. Keep every detail the user "
        "gave, word for word. No colour codes: name the colour. No shop front, street of shops or shelf of products: their signs come out in made-up letters, so show the place from inside or close. No phone or computer screen that faces the camera, unless a picture of it is a subject: an app came out with a made-up name and made-up words, so show the back of the phone, and the face and hands of the one who uses it. Nor writing seen close (a worksheet, a menu, stickers), or other bottles and packs next to the product: say that nothing else stands there. No words on screen here: the clips are made without them; they go in words."))
    seconds: int = Field(ge=1, le=CLIP_MAX_SECONDS, description=(
        "How long it lasts. In a video for social media 2 or 3 s, as popular ones cut; longer for a line said to camera, or for one "
        "motion that has to be seen whole. An action the user gives a length (it flies for 12 seconds) is a beat of that length; its "
        "start and its end (the take-off, the landing) are beats of their own."))
    subjects: list[str] = Field(default=[], description="Names of the subjects seen in this beat.")
    continues: bool = Field(False, description=(
        "False: a hard cut to a new place or time. True when it carries on in the same place with the same people. "
        "With a new framing it is still a hard cut, to another angle on the same scene; with the same framing, or none, the "
        "shot runs on with no cut (a jump and its landing)."))
    sounds: str | None = Field(None, max_length=200, description=(
        "What this beat sounds like, made with the clip (an espresso machine hissing, milk steaming). Not speech and not music: the "
        "narrator and music are their own tracks, and a character's words go in says."))
    says: str | None = Field(None, max_length=400, description=(
        "The line spoken in this beat, if any: by the narrator, or by the character in said_by. Only the words that are heard: how a "
        "character says them (whispering, laughing) goes in text. It starts when this beat starts and "
        f"must end before the next line, and may run on over the beats after it: the narrator says 8 or 9 words in 3 s, a character 7, less when they are long, and each full stop inside "
        "the line takes half a second; or 5 characters of Chinese, Japanese or Korean a second. "
        "The last line ends in the film's last second: no silent seconds after it. The first line starts in beat 1 and is the hook: what is odd, at stake or wrong, in under 10 words. Write as people talk: short, "
        "one detail instead of praise. For a product or a business, in says and in words, say only what the user told you or their photo shows: no feature, ingredient, price, "
        "hours, result, happy customer or way it is made of your own (ads said a bottle does not leak, and that a soap healed cracked hands: a seller cannot post that). The narrator is the seller, not a customer (\"my new favorite\"). With one fact, show it at work in someone's day instead of adding a second. No \"meet\", \"imagine\", \"say goodbye to\", \"isn't just\", no question the viewer would answer no to."))
    said_by: str | None = Field(None, description=(
        "The name of the subject who says this beat's line in the scene, lips moving: characters who talk to each other, or a presenter talking to camera. Omit for the "
        "narrator. One beat is one line by one character; the answer is the next beat, which continues, also in a closer or new framing. List everyone in the shot in subjects, frame them so the "
        "speaker's face is seen, and leave the talking out of text: it is what they do as they say it. "
        "A presenter is not on screen all the time: between their lines, beats of 2 or 3 s with no line show the thing itself, very close, doing what they just said (the ice sliding out of the bottle)."))
    captions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default=[], max_length=40, description=(
        "For a video for social media in which anyone speaks, unless the user wants none (many watch with the sound off), and whenever the user wants captions or subtitles: says, word for word, cut where a speaker would take a breath into phrases of "
        "2 to 5 words (up to 28 letters, or 12 Chinese or Japanese characters). Assembly shows each while it is said. For subtitles "
        "in another language, the translation of says, cut the same way. Every beat with says gets them, "
        "a character's lines too."))
    words: str | None = Field(None, max_length=200, description=(
        "Words on screen for this beat (a title, a price, a call to action), drawn over the film at assembly, spelled as given. In a video for "
        "social media beat 1 has the hook, 3 to 7 words that make sense with the sound off, not the brand's name. A new line for each part (the name, the date, the place), no dots or bars between them; no sentence that is said at that moment; "
        "a video model misspells them. The last beat asks for something (call, message, book, order, come by), in says or here, "
        "with the name and, if the user gave them, the number, site or town. Arabic, Persian or Urdu as typed, not reversed."))
    photo: FilmPhoto | None = Field(None, description=(
        "Only for a slideshow or when the user agrees to a still shot. Describe one moment in text. The subject stays still. "
        "The camera can move. No sound except narration and music. The photo is center-cropped to the film's shape. "
        "For action, speech to camera or a demonstration of movement, leave out photo."))
    footage: str | None = Field(None, description=(
        "The user's own video, shown in this beat as it is instead of a generated clip: the id of a completed video project, "
        "or \"attached\" for a video the user attached in ChatGPT. The part from footage_start for seconds is used, so it must "
        "be that long; a longer video is several footage beats, each with its own footage_start. The beat does not continue. "
        "text says what it shows, for a next beat that continues from its last frame."))
    footage_start: float = Field(0, ge=0, description="Where in the user's video this beat's part starts, in seconds.")

    @model_validator(mode="after")
    def once(self) -> "FilmBeat":
        """No line on screen that says what the beat's caption says: three of five words the same. A name of one or two words may be both."""
        letters = lambda words: "".join(filter(str.isalnum, words.lower()))
        if self.words and self.says and self.captions:
            heard = {letters(word) for word in self.says.split()}
            new = lambda line: [word for word in line.split() if letters(word) not in heard]
            same = lambda line: letters(line) in letters(self.says) or len(new(line)) <= 0.4 * len(line.split()) and not re.search(r"\d", "".join(new(line)))   # $12, heard as twelve dollars, stays
            self.words = "\n".join(line for line in self.words.split("\n") if len(line.split()) < 3 or not same(line)) or None
        return self


class FilmStory(BaseModel, extra="forbid"):
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = Field(description="The user's choice; else 9:16 for TikTok, Reels or Shorts, 16:9 for YouTube or web, 1:1 for a feed.")
    look: str = Field(min_length=1, max_length=400, description=(
        "How the whole film is shot: camera, light, style. It is copied into every clip, so it must be true of every "
        "shot: no actions, no people, no places, no words on screen, no model names. Unless the user asks for a style (animation, a film look), make it look "
        f"filmed and not generated: \"{REAL_LOOK}\" Where a phone would not be (under water, in the air), name the camera a real crew has there."))
    subjects: list[FilmSubject] = Field(default=[], max_length=6, description=(
        "Every person, animal and thing seen in more than one shot, such as the product, the pan or the car: what is not listed looks different in the next clip."))
    opening_frame: str | None = Field(None, min_length=1, max_length=40, description=(
        "Only when the film must start by animating a supplied photo. Give the name of the subject in beat 1 whose picture "
        "is the starting frame. Keep the opening shot uncut for at least 4 seconds. For a new angle on that subject, "
        "leave this out and give just its picture. For a still or a camera move alone use photo."))
    beats: list[FilmBeat] = Field(min_length=1, max_length=40, description=(
        "The shots, in order. They are made together in clips of up to 15 s (10 s on a Free account), cuts included; the film has at most 10 clips. "
        "A 15 s video for social media is 5 to 7 beats and five lines: at 2.5 words a second three lines fill 10 s, and stretched over 15 s they leave "
        "4 to 7 s in which nobody speaks. With less to say, make it 10 s, not slower. A face is seen in at least one beat, not hands only."))
    free: bool = Field(False, description=(
        f"True when get_account_info's tier is Free: its videos are at most {FREE_CLIP_SECONDS} s, so the film is made in shorter clips."))
    voice: str | None = Field(None, description=(
        "The narrator: the id of a voice, not its name. Omit to choose one when the plan comes back. " + VOICES))
    music: str | None = Field(None, max_length=300, description=(
        "The music under the film: genre, tempo, two or three instruments; under a narrator also \"sparse, no lead melody, the beat in from the first second\", or it fights the voice or starts too late. A reel, an ad or a social post gets music unless the user says "
        "otherwise; omit for none. Choose what people who post about this subject put under it: a light, upbeat funk bass line for a trade, a trap or "
        "drum-and-bass beat for sport, a house groove or synth-pop for fashion, beauty or an app, a soul or bossa nova groove for food or travel, a slow "
        "lo-fi beat for something cosy, one sparse piano or synth for a story or an explainer; or what fits better. Unless the user asks, not the "
        "music of stock ads, which gives an ad away: upbeat acoustic guitar, ukulele, claps, finger snaps, whistling, corporate pop."))
    own_music: bool = Field(False, description="True when the user attached their own music in ChatGPT: it goes under the film, and music is not made.")
    name_on_product: bool = Field(False, description=(
        "True when a product with a name or logo printed on it is shown: captions then go above the middle, not over it, and in a beat "
        "with captions only words of one or two, or a number the narrator never says, are shown, so that two texts do not crowd it."))


def actions(beat: FilmBeat) -> int:
    return 1 + beat.text.count(";")   # not "then": a beat says how its one action ends with it


SMALL = " one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(" ")
TENS = "  twenty thirty forty fifty sixty seventy eighty ninety".split(" ")


def spoken_words(line: str) -> float:
    """How many words of VOICE_WORDS_PER_SECOND the line takes to say."""
    words = sum(map(str.isdigit, line))   # a digit is said as a word or more
    for letters, per_word in SLOW_LETTERS:
        if slow := re.findall(letters, line):   # their marks (, 。) are not words: the paces above include the pauses
            words += len(slow) / per_word
            line = " ".join(re.sub(rf"{letters}|[^\w\s]", "", line).split())
    return words + max(len(line.split()), round(len(line) / LETTERS_PER_WORD))


def narrator_seconds(line: str) -> float:
    """How long the narrator takes to say the line. The narrator reads by letters and stops at marks, whatever the number of words:
    on 20 lines it was not fitted to, in 7 languages, it was typically off by 0.3 s, and words a second by 1 s."""
    seconds = 0.1 + 0.5 * len(re.findall(r"[.?!:;]\s|[。？！]\s*(?=\S)|\d\s(?=\d)", line)) + 0.3 * len(re.findall(r"[,\u2013\u2014]\s|[、，]", line))
    for letters, per_word in SLOW_LETTERS:
        seconds += len(re.findall(letters, line)) / per_word / VOICE_WORDS_PER_SECOND
        line = re.sub(letters, "", line)
    return seconds + 0.35 * sum(map(str.isdigit, line)) + 0.062 * sum(unicodedata.category(letter)[0] in "LM" for letter in line)


def cuts(beats: list[FilmBeat]) -> set[int]:
    """Beat numbers (from 0) that start a new shot: they do not continue, or do with a framing other than the running shot's."""
    shot, found = set(), set()
    for n, beat in enumerate(beats):
        new = framing(beat.text)
        if not beat.continues or shot and new - shot:
            found.add(n)
            shot = set()
        shot = new or shot
    return found


def split(beats: list[FilmBeat], cut: set[int], free: bool = False, *, opening_frame: bool = False) -> list[list[int]]:
    """Beat numbers (from 0) grouped into clips. Of the ways that fit, the one with the fewest clips that break a shot (they start
    from the last frame, which takes no pictures), then the fewest that break a scene, then the fewest clips, the first ones longest.
    A clip that starts from an image holds that shot only: after a cut, a clip from text can take the pictures.
    A beat with footage or a photo is a clip of its own."""
    separate = [bool(b.footage or b.photo) for b in beats]
    longest = FREE_CLIP_SECONDS if free else CLIP_MAX_SECONDS
    best: dict[int, tuple[tuple[int, ...], list[list[int]]]] = {len(beats): ((0, 0, 0, 0), [])}
    for start in reversed(range(len(beats))):
        from_image = start not in cut or start == 0 and opening_frame
        options, seconds = [], 0
        for end in range(start, len(beats)):
            seconds += beats[end].seconds
            if end > start and (seconds > longest or separate[start] or separate[end] or from_image and end in cut):
                break
            short = seconds < CLIP_MIN_SECONDS and not separate[start]   # plan refuses it
            costs, rest = best[end + 1]
            options.append((tuple(map(sum, zip(costs, (short, start not in cut, beats[start].continues, 1)))), [[*range(start, end + 1)], *rest]))
        best[start] = min(reversed(options), key=lambda option: option[0])
    return best[0][1]


def plan(story: FilmStory) -> dict[str, Any]:
    story = story.model_copy(update={"beats": [   # whoever talks is seen in the beat
        beat.model_copy(update={"subjects": [*beat.subjects, beat.said_by]}) if beat.said_by and beat.said_by not in beat.subjects else beat for beat in story.beats]})
    looks = {s.name: s.looks for s in story.subjects}
    voices = {s.name: s.sounds_like for s in story.subjects if s.sounds_like}
    unknown = sorted({name for beat in story.beats for name in beat.subjects} - set(looks))
    problems = [f"Beats name subjects that are not listed: {', '.join(unknown)}."] if unknown else []
    if story.beats[0].continues:
        problems.append("Beat 1 cannot continue: nothing comes before it.")
    problems += [f"Beat {n + 1} has footage, so it cannot continue: the user's video is a clip of its own." for n, beat in enumerate(story.beats) if beat.footage and beat.continues]
    problems += [f"Beat {n + 1} has said_by, so it needs says: the line {beat.said_by} speaks." for n, beat in enumerate(story.beats) if beat.said_by and not beat.says]
    problems += [f"Beat {n + 1} has footage, so leave said_by out: the user's video has its own sound." for n, beat in enumerate(story.beats) if beat.said_by and beat.footage]
    for n, beat in enumerate(story.beats, 1):
        if beat.photo:
            if beat.footage or beat.footage_start or beat.continues or beat.said_by or beat.sounds:
                problems.append(f"Beat {n} is a silent photo clip. Leave out footage, footage_start, continues, said_by and sounds. For a narrator, use says.")
            if beat.photo.source in ("generate", "attached") and beat.photo.output_index != 1:
                problems.append(f"Beat {n}: output_index is for an existing image project.")
            if beat.photo.source.startswith(("api-assets/", "https://", "http://")):
                problems.append(f"Beat {n}: use the photo's image project ID or 'attached' for a ChatGPT photo. Put reference paths in subjects.")
    talkers = {beat.said_by for beat in story.beats if beat.said_by}
    cut = cuts(story.beats)
    scenes = [sum(not beat.continues for beat in story.beats[:i + 1]) for i in range(len(story.beats))]   # beat -> its scene's number
    groups, clips, warnings = split(story.beats, cut, story.free, opening_frame=bool(story.opening_frame)), [], []
    pictures = {s.name: s.picture for s in story.subjects if s.picture}
    if story.opening_frame:
        first = story.beats[0]
        if first.footage or first.photo:
            problems.append("An opening_frame starts a moving shot. Leave out footage and photo in beat 1.")
        if story.opening_frame not in first.subjects or story.opening_frame not in pictures:
            problems.append("Use the name of a subject in beat 1 with a picture for opening_frame.")
        if problems:
            return {"ok": False, "problems": problems}
    tags: dict[str, str] = {}   # a pictured subject's reference name, as the API takes it: a letter first, unique ignoring case
    for name in pictures:
        tag = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_-")
        tag = tag if tag[:1].isalpha() else f"S{tag}"
        while tag.lower() in {t.lower() for t in tags.values()}:
            tag += "_"
        tags[name] = tag
    # every clip on it: one model keeps one look. A Free account that names a model must ask for 480p
    chosen = {"model": FILM_MODEL, **({"resolution": "480p"} if story.free else {}), "audio": True}
    if len(groups) > 10:   # what assemble_film joins
        problems.append(f"The story makes {len(groups)} clips; the most is 10. Make it shorter.")
    if unknown:   # the prompts need every subject's looks
        return {"ok": False, "problems": problems}
    for n, group in enumerate(groups):
        beats, at, shots = [story.beats[i] for i in group], 0, []
        several = len(cut.intersection(group)) > 1
        for i, beat in zip(group, beats):
            # The line is joined to the action: in the interns' runs a talking verb in a sentence of its own gave made-up words after it
            line = f"{beat.text.rstrip('. ')}, and {beat.said_by} says, word for word: \"{beat.says}\"" if beat.said_by else beat.text
            if beat.said_by and (others := [name for name in beat.subjects if name in talkers - {beat.said_by}]):   # not a product
                line += f" {' and '.join(others)} {'listen' if len(others) > 1 else 'listens'}, mouth closed."
            # FILM_MODEL's own format for a cut; in testing each came within half a second of its time
            shot = "" if not several or i not in cut else f"[Shot {len(cut.intersection(group[:group.index(i) + 1]))}] " + (
                f"At 00:{at:02}.000, the camera cuts to: " if at else "")
            shots.append((shot or f"{at}-{at + beat.seconds} s: ") + line + (f" Sound: {beat.sounds.rstrip('.')}." if beat.sounds else ""))
            at += beat.seconds
        seconds = at
        footage = beats[0].footage
        carried = group[0] not in cut and not footage   # the shot was too long for one clip: this one starts where the last ended
        opening = pictures.get(story.opening_frame) if n == 0 and story.opening_frame else None
        from_image = carried or bool(opening)
        names = list(dict.fromkeys(name for beat in beats for name in beat.subjects))
        if opening and any(pictures[name] != opening for name in names if name in pictures):
            problems.append("The opening shot takes just its starting picture. Move subjects with other pictures to the next shot.")
        pictured = [] if from_image else [name for name in names if name in tags]   # image to video takes no references
        # The interns' tested wording for a picture reference
        shown = [f"{f'@{tags[name]} is the reference for ' if name in pictured else ''}{name}: {looks[name].rstrip('.')}." + (
            f" {name}'s voice: {voices[name].rstrip('.')}." if name in voices and any(beat.said_by == name for beat in beats) else "") for name in names]
        if pictured:
            guides = " and ".join(f"@{tags[name]}" for name in pictured)
            shown.append(f"Use {guides} as {'likeness guides' if len(pictured) > 1 else 'a likeness guide'}, not "
                         f"{'pasted photos' if len(pictured) > 1 else 'a pasted photo'}. Build the scene around {'them' if len(pictured) > 1 else 'it'}.")
        # Frames of the film so far, for the people and things that have no picture and the place of a scene that goes on: in testing
        # the same man, cat, clothes and home came back in new scenes. Always the earliest one: copies of copies went dark and hazy.
        # With as little else in it as can be: a red bike in the frame turned the clip's blue one red.
        frames: list[tuple[int, float, set[Any]]] = []   # clip, second in it, who and which scene (a number) it shows
        if not from_image and not footage and (not beats[0].photo or beats[0].photo.source == "generate"):
            shows = lambda i: set(story.beats[i].subjects) - set(tags) | {scenes[i]}
            seen = [(c + 1, sum(story.beats[k].seconds for k in g if k < i) + story.beats[i].seconds / 2, shows(i), "medium" in framing(story.beats[i].text))
                    for c, g in enumerate(groups[:n]) for i in g]   # a medium shot has the face and the clothes
            while missing := (set().union(*map(shows, group)) & set().union(*(who for _, _, who, _ in seen))).difference(*(who for _, _, who in frames)):
                frames.append(max(seen, key=lambda shot: (len(missing & shot[2]), -len(shot[2] - set().union(*map(shows, group))), shot[3]))[:3])
        if photo := beats[0].photo:
            steps = []
            photo_args: dict[str, Any] = {"aspect_ratio": story.aspect_ratio, "seconds": seconds, "motion": photo.motion}
            if photo.source == "generate":
                # The same people and places as in motion shots, from the user's references or an earlier frame.
                paths = [pictures[name] for name in pictured]
                guides = [f"Image {i + 1} shows {name}." for i, name in enumerate(pictured)]
                for c, second, who in frames:
                    ref = f"image {len(paths) + 1}"
                    steps.append({"tool": "get_first_frame", "arguments": {"id": f"<id of clip {c}>", "at_seconds": second}, "for": ref})
                    paths.append(f"<file_path of the frame for {ref}>")
                    guides.append(f"Keep {', '.join(name for name in names if name in who)} as in {ref}.")
                if len(paths) > 2:
                    problems.append(f"Beat {group[0] + 1} needs {len(paths)} pictures. A generated photo takes at most two. Supply a finished photo or split the beat.")
                prompt = " ".join([story.look, *(f"{name}: {looks[name]}." for name in names), *guides, beats[0].text,
                                   "One still image. No captions, extra lettering, borders or collage."])
                tool = "edit_image" if paths else "generate_image"
                steps.extend([{"tool": tool, "arguments": {
                    "aspect_ratio": story.aspect_ratio, "image_count": 1, "model": "flux-3-klein", "resolution": "640px",
                    "style": {"prompt": prompt}, **({"assets": {"image_file_paths": paths}} if paths else {})}},
                    {"tool": "wait_for_image_project", "arguments": {"id": f"<id from {tool}>"}}])
                photo_args["image_id"] = f"<id from {tool}>"
            elif photo.source == "attached":
                photo_args["image"] = f"<the photo the user attached for beat {group[0] + 1}>"
            else:
                photo_args.update(image_id=photo.source, output_index=photo.output_index)
            steps.append({"tool": "create_photo_clip", "arguments": photo_args})
            clips.append({"clip": n + 1, "beats": [group[0] + 1], "seconds": seconds, "steps": steps})
            continue
        earlier = [f"Before{k + 1}" for k in range(len(frames))]
        for tag, (_, _, who) in zip(earlier, frames):
            same = [*(name for name in names if name in who), *(["place"] if who & {scenes[i] for i in group} else [])]
            shown.append(f"@{tag} is a frame from earlier in this same video: the same {', '.join(same)}, clothes, light and camera. Take nothing else from it, and do not repeat its framing."
                         + ("" if "place" in same else " The place is another one, the one written in the shots."))
        held = n + 1 < len(groups) and groups[n + 1][0] not in cut
        # The sentences are the interns' tested wording: without "first frame" a carried clip redrew the people.
        prompt = " ".join([
            f"A {seconds}-second {story.aspect_ratio} {f'video of {len(cut.intersection(group))} shots' if several else 'clip, one shot with no cut'}. {story.look}",
            *(["The supplied image is the first frame. Continue from it: the same people, place and light."] if from_image else []),
            *shown, *shots,
            *(["End with everyone from the last action still in frame, held still for the last second."] if held else []),
            *(["After the last line nobody speaks." if any(beat.said_by for beat in beats) else "Nobody speaks."]),
            f"Each action happens once, in this order.{' Each cut is a hard cut.' if several else ''} No repeated shots, no title cards, no captions, no other scenes.",
            # in testing a shirt, a mug and a bottle came with made-up letters
            f"Clothes, cups, screens, packages and signs are plain, with no writing or logos{' but what the reference pictures show' if pictured or opening else ''}.",
            # the interns' sentence; music is one track for the whole film, added at assembly
            f"Sound: only {'the voices and ' if any(beat.said_by for beat in beats) else ''}the sounds of the scene itself. No music.",
        ])
        if footage:   # the user's own video, cut to its beat and set to the film's shape: nothing is generated
            start = beats[0].footage_start
            steps = [{"tool": "trim_video", "arguments": {
                **({"video": f"<the video the user attached for beat {group[0] + 1}>"} if footage == "attached" else {"id": footage}),
                "start_seconds": start, "end_seconds": start + seconds}},
                {"tool": "wait_for_video_project", "arguments": {"id": "<id from trim_video>"}},   # reframe reads a finished project
                # crop when the next clip starts from its last frame: a fill's blurred bars would carry into it
                {"tool": "reframe_video", "arguments": {"id": "<id from trim_video>", "aspect_ratio": story.aspect_ratio, **({"fit": "crop"} if held else {})}}]
        elif carried:
            steps = [
                {"tool": "get_last_frame", "arguments": {"id": f"<id of clip {n}>"}},
                {"tool": "create_video_from_image", "arguments": {
                    "end_seconds": seconds, "style": {"prompt": prompt}, **chosen, "assets": {"image_file_path": "<file_path from get_last_frame>"}}},
            ]
        elif opening:
            steps = [{"tool": "create_video_from_image", "arguments": {
                "end_seconds": seconds, "style": {"prompt": prompt}, **chosen, "assets": {"image_file_path": opening}}}]
        else:
            references = [{"name": tags[name], "file_path": pictures[name]} for name in pictured] + [
                {"name": tag, "file_path": f"<file_path of the frame for {tag}>"} for tag in earlier]
            steps = [*({"tool": "get_first_frame", "arguments": {"id": f"<id of clip {c}>", "at_seconds": second}, "for": tag}
                       for tag, (c, second, _) in zip(earlier, frames)), {"tool": "create_video_from_text", "arguments": {
                "end_seconds": seconds, "aspect_ratio": story.aspect_ratio, "style": {"prompt": prompt}, **chosen,
                **({"references": references} if references else {})}}]
        clips.append({"clip": n + 1, "beats": [i + 1 for i in group], "seconds": seconds, "steps": steps})
        if story.free and seconds > FREE_CLIP_SECONDS and not footage:   # one beat longer than a clip
            problems.append(f"Clip {n + 1} (from beat {group[0] + 1}) is {seconds} s; a Free account makes {FREE_CLIP_SECONDS} s at most. Split the beat into beats that continue.")
        if opening and seconds < CLIP_MIN_SECONDS:
            problems.append(f"The opening photo needs at least {CLIP_MIN_SECONDS} s of motion before the first cut. Lengthen its shot or use a still photo beat.")
        elif seconds < CLIP_MIN_SECONDS and not footage:
            problems.append(f"Clip {n + 1} (from beat {group[0] + 1}) is {seconds} s; a clip is at least {CLIP_MIN_SECONDS} s. Lengthen it, or "
                            + ("set continues to false: a beat cannot join footage." if carried and story.beats[group[0] - 1].footage else "shorten the beats before it so it joins them."))
        if len(prompt) > PROMPT_MAX and not footage:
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
        for start in sorted(cut.intersection(group) | {group[0]}):
            shot_beats = [story.beats[i] for i in group if i >= start and not cut.intersection(range(start + 1, i + 1))]
            if (count := sum(map(actions, shot_beats))) > SHOT_MAX_ACTIONS and not footage:
                warnings.append(
                    f"The shot that starts with beat {start + 1} holds about {count} actions. After three, the model merges or drops actions (in testing, "
                    "seven in 12 s: a man rose into the air with the plane; three: he stayed on the sand). Give some of its beats a new framing, so the film cuts to them.")
    for shot, after in zip(sorted(cut), [*sorted(cut)[1:], len(story.beats)]):
        if story.aspect_ratio == "9:16" and not story.beats[shot].footage and (lasts := sum(beat.seconds for beat in story.beats[shot:after])) > 6:
            warnings.append(f"The shot that starts with beat {shot + 1} lasts {lasts} s with no cut; popular videos for a phone cut every 2 or 3 s. Unless the user wants "
                            "one long shot, put a beat between its beats that shows the thing they are about, very close, or give some of them a new framing.")
    total, sound, starts = sum(clip["seconds"] for clip in clips), [], [sum(b.seconds for b in story.beats[:n]) for n in range(len(story.beats))]
    spoken = [(n + 1, starts[n], beat.says) for n, beat in enumerate(story.beats) if beat.says]   # each line starts with its beat
    lines = [line for line in spoken if not story.beats[line[0] - 1].said_by]   # the narrator's; a character's are in their clip
    ends = {i: starts[group[-1]] + story.beats[group[-1]].seconds for group in groups for i in group}   # beat -> the second its clip ends
    where = {i: (c + 1, starts[i] - starts[group[0]]) for c, group in enumerate(groups) for i in group}   # beat -> its clip, seconds into it
    spoken_captions: list[dict[str, Any]] = []
    for (n, at, says), (_, until, _) in zip(spoken, [*spoken[1:], (0, total, "")]):
        if not story.beats[n - 1].said_by:
            if (lasts := round(narrator_seconds(says) + 0.3, 1)) > until - at:
                parts, unit = (says, "characters") if any(re.search(letters, says) for letters, _ in SLOW_LETTERS) else (says.split(), "words")
                problems.append(f"Beat {n}'s line takes the narrator about {lasts:.1f} s, and there are {until - at} s before the next line or the end. "
                                f"Cut {math.ceil((lasts - until + at) / lasts * len(parts) + 0.5)} or more {unit}, or make the beats longer.")
            continue
        until = min(until, ends[n - 1])   # a character cannot talk on into the next clip, as the narrator can
        words = spoken_words(says)
        if (beat := story.beats[n - 1]).said_by and beat.captions:   # no longer than the line can take: after it, ice in a glass is heard as a voice
            longest = max(beat.seconds, round(words / VOICE_WORDS_PER_SECOND * 1.25, 1))
            spoken_captions.append({"clip": where[n - 1][0], "at": where[n - 1][1], "seconds": min(until - at, longest), "captions": beat.captions})
        if words > (until - at) * VOICE_WORDS_PER_SECOND:   # in testing, 12 words in a 4 s beat ran past the film's end
            problems.append(f"Beat {n}'s line is about {words:.0f} words: {words / VOICE_WORDS_PER_SECOND:.1f} s at "
                            f"{VOICE_WORDS_PER_SECOND} words a second, and {until - at} s before the next line or the end. Cut words or make the beats longer.")
    for (n, at, says), (m, until, _) in zip(lines, lines[1:]):   # in testing, pauses of 2 s between an explainer's lines
        quiet = until - at - narrator_seconds(says)
        if quiet > 1.5 and not any(beat.said_by for beat in story.beats[n - 1:m - 1]):
            warnings.append(f"The narrator is silent for about {quiet:.0f} s between the lines of beats {n} and {m}. Unless the picture needs the pause, shorten the beats or say more.")
    frame = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}[story.aspect_ratio]
    size = "large" if story.aspect_ratio == "9:16" else "normal"   # read on a phone
    for n, beat in enumerate(story.beats):   # what assemble_film would refuse, after every clip is made
        for kind, drawn in (("words", [beat.words] if beat.words else []), ("captions", beat.captions)):
            try:
                for text in drawn:
                    check_text(text, frame, TEXT_SIZES["normal"])   # a large one that does not fit is drawn at this size
            except ValueError as error:
                problems.append(f"Beat {n + 1}'s {kind}: {error}")
        if beat.captions and not beat.says:
            problems.append(f"Beat {n + 1} has captions and no line in says. Text of its own goes in words.")
    if problems:
        return {"ok": False, "problems": problems}
    for n, at, says in lines:
        sound.append({"for": f"the line of beat {n}", "tool": "ai_voice_generator_create_audio", "arguments": {
            "style": {"prompt": says, "voice_name": story.voice or f"<the id of one voice, the same for every line. {VOICES}>"}}})
    last: dict[str, Any] = {"ids": [f"<id of clip {clip['clip']}>" for clip in clips]}
    if talkers:
        last["clips_talk"] = [n + 1 for n, group in enumerate(groups) if any(story.beats[i].said_by for i in group)]
    if spoken_captions:
        last["spoken"] = spoken_captions
    if lines:
        last["narration"] = [{"id": f"<id for the line of beat {n}>", "clip": where[n - 1][0], "at": where[n - 1][1],
                              **({"captions": story.beats[n - 1].captions} if story.beats[n - 1].captions else {})} for n, _, _ in lines]
    high = story.name_on_product and any(beat.captions for beat in story.beats)
    if high:
        heard = " ".join([says for _, _, says in spoken] + [phrase for beat in story.beats for phrase in beat.captions]).lower().replace("-", " ")
        for n in range(99, 0, -1):   # twelve hours is 12 hours
            heard = re.sub(rf"\b{TENS[n // 10] + ' ' * (n > 20 and n % 10 > 0) + SMALL[n % 10] if n > 19 else SMALL[n]}\b", str(n), heard)
        for beat in story.beats:
            if beat.words and beat.captions:
                beat.words = "\n".join(line for line in beat.words.split("\n") if len(line.split()) < 3
                                       or any(re.search(r"\d", word) and word.strip(".,!?").lower() not in heard for word in line.split())) or None
    if texts := [{"text": b.words, "clip": where[i][0], "at": where[i][1], "seconds": b.seconds, "size": size, **({"place": "top"} if story.aspect_ratio == "9:16" or any(beat.captions for beat in story.beats) else {})}   # captions and an app's buttons are at the bottom
                 for i, b in enumerate(story.beats) if b.words]:
        last["texts"] = texts
    if high:
        last["captions_high"] = True
    if story.own_music:
        last["music"] = "<the music the user attached>"
    elif story.music:
        sound.append({"for": "music_id", "tool": "generate_music", "arguments": {
            "duration": min(300, max(15, round(total * MUSIC_LONGER[0]) + MUSIC_LONGER[1])), "style": {"prompt": story.music, "instrumental": True}}})
        last["music_id"] = "<id from generate_music>"
    photos = [c["clip"] for c in clips if c["steps"][-1]["tool"] == "create_photo_clip"]
    return {
        "ok": True, "seconds": total, "clips": clips, "sound": sound, "warnings": warnings,
        **({"cost": {"credits": 0}} if photos and not sound and all(b.footage or b.photo and b.photo.source != "generate" for b in story.beats) else {}),
        "assemble": {"tool": "assemble_film", "arguments": last} if len(clips) > 1 or sound or texts or story.own_music or talkers else None,
        "how": (
            ("The first clip takes the photo's shape. If this differs from the film's aspect ratio, use reframe_video "
             "on the clip with fit 'fill' before assembly to keep the edges. " if story.opening_frame else "") +
            ("Make the footage clips first: trim_video keeps only what the video has, so if one comes out shorter than its beat, "
             "plan again with that length before anything is generated. " if any(b.footage for b in story.beats) else "") +
            "Make the clips: run each clip's steps, then wait_for_video_project, and keep its id. A clip whose steps take a frame "
            "of another clip needs that clip finished; the others can be made at the same time. Look at that clip first: where someone's clothes, hair or "
            "things came out unlike the prompt's words, change those words in the later clips' prompts to what it shows. "
            + (f"Tell the user before making anything that these clips are photos: {', '.join(map(str, photos))}. "
               "Only their framing can change. They have no action or location sound. Use estimate_image for changes to "
               "image generation and include those prices in the total. " if photos else "") +
            f"For video generation, the plan uses {FILM_MODEL} for cuts within a clip. The paid default is 720p. A model the user chose "
            "replaces it if create_video_from_text says it takes the clips' length and as many image references, at a "
            "resolution that model offers on the account's plan; "
            "else tell the user what would be lost and ask. "
            + (f"If a chosen model makes no sound, nobody would be heard: tell the user, and keep {FILM_MODEL} unless they want that. " if talkers else
               "If a chosen model makes no sound, drop audio. ") +
            "Run the sound steps and wait_for_audio_project. Then call assemble, if there is one, with the ids filled in and "
            "clips_talk listing every clip in which people speak, such as [1, 3], the user's footage included. "
            + ("Assemble with these texts only: words of yours that are not among them were left out because the captions are there. " if high else "")
            + (f"The user's music must last the film, {total} s; a shorter track stops early, so tell the user. " if story.own_music else "") +
            "Before you assemble, look at each clip with look_at_video. If a shot in it is wrong and the story holds without it, cut it out: trim_video "
            "the part before it and the part after it, use both ids in place of the clip's, and move the lines and words after it to their new clip "
            "and second. If the story needs it, keep it. Do not make a clip again on your own: with the finished film, tell the user the second that is wrong and what "
            "making that clip again costs. "
            "If there are warnings, fix the story and plan again before making anything, or tell the user what may go wrong."
        ),
    }


def quote(step: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The API's estimate for a step: its path and fields. None: the step costs nothing."""
    tool, given = step["tool"], step["arguments"]
    if tool in VIDEO_QUOTE_TOOLS:
        return "/v1/estimate/video", {"tool": VIDEO_QUOTE_TOOLS[tool], **{
            name: given[name] for name in ("end_seconds", "model", "resolution", "audio") if name in given}}
    if tool in ("generate_image", "edit_image"):
        return "/v1/estimate/image", {"tool": "ai-image-generator" if tool == "generate_image" else "ai-image-editor",
                                     **{key: given[key] for key in ("model", "resolution", "image_count")}}
    if tool == "ai_voice_generator_create_audio":
        return "/v1/estimate/audio", {"tool": "ai-voice-generator", "character_count": len(given["style"]["prompt"])}
    if tool == "generate_music":
        return "/v1/estimate/audio", {"tool": "ai-music-generator", "duration": given["duration"]}
    return None


async def price(film: dict[str, Any], api: Callable[[], Any], free: bool = False) -> None:
    """Adds the film's price and the account's balance to its plan, and what to do when the balance is short. The plan
    stays without a price when any part of it cannot be read: a total with a clip missing would mislead."""
    quotes = [(part, found) for part, steps in [*((clip, clip["steps"]) for clip in film["clips"]), *((sound, [sound]) for sound in film["sound"])]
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
    credits, balance = sum(part["credits"] for part, _ in quotes), account["credits"]
    film["cost"] = {"credits": credits, "balance": balance}
    told = f"The film costs {credits} credits and the account has {balance}. "
    if credits <= balance:
        film["cost"]["left"] = balance - credits
        told += f"That leaves {balance - credits}. "
        redo = chain = 0
        for clip in reversed(film["clips"]):   # redoing a clip means redoing those that start from its last frame
            chain += clip.get("credits", 0)   # the user's footage costs nothing
            redo = max(redo, chain)
            if clip["steps"][-1]["tool"] != "create_video_from_image":
                chain = 0
        if redo:
            film["cost"]["redo_scene"] = redo
            told += f"Making one scene again costs up to {redo}. "
        told += "Tell the user these numbers in a line, then make the film in the same turn: they asked for it and it fits, so do not wait for a yes unless they asked to approve it. "
    elif account["auto_reload"]["status"] in ("active", "auto_reload_pending"):
        told += "Auto Reload is on: it adds credits as they run low, charged to the saved card. Tell the user this and both numbers before making anything, then carry on. "
    elif (fits := film["seconds"] * balance // credits) < CLIP_MIN_SECONDS or any(clip["steps"][0]["tool"] == "trim_video" for clip in film["clips"]):
        # footage costs nothing, so a shorter film with it is not cheaper by its length
        told += "Make nothing: tell the user both, and offer the film once they have the credits. "
    elif any(clip["steps"][-1]["tool"] == "create_photo_clip" for clip in film["clips"]):
        told += ("Make nothing yet. A shorter photo shot costs the same. Offer to use photos the user already has, "
                 "and check the new plan's price before making it. ")
    else:
        if free and FREE_CLIP_SECONDS < fits < FREE_CLIP_SECONDS + CLIP_MIN_SECONDS:
            fits = FREE_CLIP_SECONDS   # one clip, not two: half the wait, and nothing to match up
        film["cost"]["fits_seconds"] = fits
        told += ("For the full length, offer to keep action in motion and use photos for details that can stay still. "
                 "Only with the user's agreement, plan the mix and check the price before generating. ")
        told += (f"Make nothing of this plan: the film would stop part way. The balance covers about {fits} s. If the story is yours and the user named no "
                 f"length, do not stop to ask: plan it again at {fits} s, with its hook and its close, make that, and tell them what the longer one costs. "
                 f"If they named a length, or gave the scenes or lines themselves, tell them both numbers and offer {fits} s now, or this film once they have the credits. ")
    film["how"] = told + "This is the price as planned: if the user chose a model or resolution, price the clips with estimate_video and use that total instead. " + film["how"]


def register_film_plan(mcp: FastMCP, api: Callable[[], Any]) -> None:
    @mcp.tool(
        name="plan_film",
        title="Plan a film",
        description=(
            "Plan a finished film (ad, reel, TikTok, explainer, story) or its storyboard for free. Returns clip prompts and starting frames, "
            "narration, music and the final assemble_film call. Use for multiple shots, dialogue (says with said_by), narration, music, "
            "or anything longer than one generation (10 s on Free). To animate a supplied photo at the start use opening_frame. "
            "For a single shot alone use create_video_from_image to animate a photo or create_video_from_text otherwise. "
            "For a photo story or a slideshow, use photo on those beats. A mix of photos and video can cost less. Never replace action with a photo without asking. "
            "Photos of its people or products go in as the subjects' pictures, the user's own videos as beats' footage and music "
            "they attached as own_music; other reference files are not for this tool. "
            "Call get_account_info first: on the Free tier set free, or the longer clips are refused, and plan 10 s unless the user names a length: that is one clip, "
            "and Free credits seldom cover more. Write the story "
            "as beats first. With no story from the user, write one: a hook first, in the first 2 seconds, then the body, then the close, with no slow "
            "opening and no logo first; one person, one place in time and one point rather than a list of benefits; end on the payoff; "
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
            await price(film, api, story.free)
        return film
