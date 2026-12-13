from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
)

from wisen.redact import redact

# ── Reflection fields ─────────────────────────────────────────────────────────
# Each field answers one question. The guidance for a field is its description:
# it travels with the structured output, so the prompt holds only the rules that
# span fields (wisen/synthesis/prompt.py). Descriptions are simple English.
#
# Every evidence field has a `quote` and an `evidence_turn_id`. Code checks both
# against the day's key moments (wisen/synthesis/evidence.py).

_QUOTE = "Words copied from one key moment of the day. Use … to skip text."
_TURN = "The turn_id of that key moment."
_DATE = r"^\d{4}-\d{2}-\d{2}$"

# The score bands. The model gives the score only. Code sets the label from the
# bands, so the two cannot disagree. A band holds its lower bound.
BANDS = [
    (0.85, "aligned", "Corrections are rare and small. The work shipped matches what the sessions were about."),
    (0.60, "mild-friction", "There are some corrections. Each one is fixed in a turn or two."),
    (0.35, "friction", "The same thing is corrected again and again, or a friction recurs."),
    (0.0, "misaligned", "The agents worked against the intent of the user for most of the day. Work was redone or dropped."),
]
AlignmentLabel = Literal["aligned", "mild-friction", "friction", "misaligned"]


def label_for_score(score: float) -> str:
    return next(label for low, label, _ in BANDS if score >= low)


def _score_description() -> str:
    bands = " ".join(
        f"{label} is {low} to {high}: {what}"
        for (low, label, what), high in zip(BANDS, [1.0] + [b[0] for b in BANDS])
    )
    return (
        "The share of the effort of the user that moved their own work forward. "
        "Correcting, redirecting and explaining again are not part of that share. 1.0 means the agents did what the user meant the first time. "
        "0.0 means all the effort went into corrections. Judge the day, do not average. "
        "Read the DayFacts: corrections, interruptions and rejections for each typed turn, and commits against sessions. "
        "A long day with many clean turns and three rejections can still be aligned. "
        "Give the score only. Code sets the label. " + bands
    )


class Aha(BaseModel):
    title: str = Field(description="What the user learned or found, in 8 words or fewer.")
    detail: str = Field(description="One or two sentences. Say why the moment was good. Write to the user.")
    quote: str = Field(description=_QUOTE)
    evidence_turn_id: str = Field(description=_TURN)


class MoodSignal(BaseModel):
    label: Literal[
        "deep-focus", "exploratory", "frustrated", "iterating",
        "uncertain", "confident", "stuck", "flowing"
    ] = Field(description="The mood that was strongest in the day, not the average mood.")
    summary: str = Field(description="One or two sentences. Say what showed this mood.")
    quote: str = Field(description=_QUOTE)
    evidence_turn_id: str = Field(description=_TURN)


class Friction(BaseModel):
    kind: Literal[
        "config-conflict", "missing-skill", "wrong-domain",
        "unclear-prompt", "agent-uncertainty"
    ] = Field(description=(
        "config-conflict: an instruction file disagrees with the request. "
        "missing-skill: the agent lacked a skill or knowledge. "
        "wrong-domain: the agent answered a different question. "
        "unclear-prompt: the request was vague. "
        "agent-uncertainty: the agent hedged and the user had to step in."))
    title: str = Field(description="The problem, in 8 words or fewer.")
    detail: str = Field(description="One or two sentences. Say what went wrong and what it cost.")
    quote: str = Field(description=_QUOTE + " A resolved friction did not happen today, so it needs no quote: leave the quote and the evidence_turn_id empty. Keep its continues_friction_id.")
    evidence_turn_id: str = Field(description=_TURN)
    status: Literal["new", "recurring", "resolved"] = Field(description=(
        "new: no past Reflection has this friction. recurring: a past Reflection has it and it is still here. "
        "resolved: a past Reflection has it and it is gone today. Find out with the history tools."))
    recurring_days: list[Annotated[str, StringConstraints(pattern=_DATE)]] = Field(description=(
        "The dates (YYYY-MM-DD) of the past days that had this friction. Read them with the history tools. "
        "Empty when the status is new."))
    continues_friction_id: str = Field(default="", description=(
        "The friction_id of the earlier friction that this friction continues. The history tools show the ids. "
        "Search the past Reflections before you decide: the same problem can come back in other words. "
        "Leave it empty when the friction is new. Code checks that the id exists. "
        "When you set it, the status is recurring or resolved."))
    continues_friction_quote: str = Field(default="", description=(
        "Words copied from that earlier friction in its Reflection: its title, detail or quote. "
        "Use … to skip text. Leave it empty when continues_friction_id is empty."))


class StoredFriction(Friction):
    """A friction as the Reflection stores it. Code sets both ids after the Synthesizer wrote the
    friction (wisen/synthesis/evidence.py `chain_frictions`)."""
    friction_id: str = Field(description="Set by code: <date>-f<position>. It never changes.")
    chain_id: str = Field(description=(
        "Set by code: the friction_id of the first friction of the chain that this friction belongs to. "
        "A friction with no valid link starts its own chain."))


class CoreQuestion(BaseModel):
    question: str = Field(description="The hard question that the user is working on, in one short sentence.")
    why_now: str = Field(description="One or two sentences. Say why the question needs the attention of the user now.")
    first_seen: Annotated[str, StringConstraints(pattern=_DATE)] = Field(description=(
        "The date (YYYY-MM-DD) of the first day that this question showed. "
        "Find it with the history tools. Use today if the status is new."))
    status: Literal["new", "continuing", "answered"] = Field(description=(
        "new: no past Reflection has this question. continuing: a past Reflection has it and it is still open. "
        "answered: a past Reflection has it and the day answered it."))
    quote: str = Field(description=_QUOTE)
    evidence_turn_id: str = Field(description=_TURN)


class Topic(BaseModel):
    topic: str = Field(description=(
        "A short, specific name: a project, a feature or a problem. "
        "Never a broad word such as engineering or software engineering."))
    weight: float = Field(ge=0.0, le=1.0, description=(
        "How strong the emotion was on this topic, from the key moments. "
        "One intense rejection weighs more than one calm hour."))
    is_new: bool = Field(description="True when no Reflection of the past 7 days has this topic. Check with the history tools.")


class ProposalEvidence(BaseModel):
    date: Annotated[str, StringConstraints(pattern=_DATE)] = Field(description=(
        "The date (YYYY-MM-DD) of the day that the quote is from: today, or a past day with a Reflection."))
    quote: str = Field(description=(
        "Words copied from a quote of that day. For today, copy from a key moment. "
        "For a past day, copy from a quote in its Reflection. Use … to skip text."))


class HarnessProposal(BaseModel):
    """One friction or key moment that the Synthesizer considered, and its answer. Code checks the item
    (wisen/synthesis/harness.py). It drops an item that fails and counts it in the trace."""
    about: str = Field(
        validation_alias=AliasChoices("about", "friction"),   # a stored Reflection from before the rename says "friction"
        description=(
            "What this item is about: the title of one friction of the day, or a quote from one key moment of the day. "
            "A core question is reached through the quote of its key moment."))
    needs_change: bool = Field(description=(
        "True when a change can prevent the friction. False when no change can."))
    reason: str = Field(description=(
        "One or two sentences. Say what the friction cost the owner, and whether it will cost it again. "
        "If needs_change is true, say why the target fits."))
    target: Literal["file", "owner", "model"] | None = Field(default=None, description=(
        "Use null when needs_change is false. "
        "file: an exact edit to one instruction file. "
        "owner: a change in how the user works with the agents. "
        "Examples are how they word a request, when they step in, and what they give up front. "
        "model: use a different model or effort setting for one kind of work."))
    target_file: str | None = Field(default=None, description=(
        "Only for target file. The file as <project>:<path>, from list_instruction_files_loaded."))
    scope_reason: str | None = Field(default=None, description=(
        "Only for target file. One sentence. Say why the scope of this file fits the rule."))
    old_text: str | None = Field(default=None, description=(
        "Only for target file. Text that appears exactly once in the file, copied from read_instruction_file. "
        "Leave it empty to create a new file. Never put a secret, an email address or an absolute path in it."))
    new_text: str | None = Field(default=None, description=(
        "Only for target file. The text that replaces old_text, in the style of the file."))
    change: str | None = Field(default=None, description=(
        "Only for target owner or model. One or two sentences. Write what to do, as an instruction. "
        "Write it so that tomorrow's Reflection can check whether it happened."))
    evidence: list[ProposalEvidence] = Field(default_factory=list, description=(
        "Only when needs_change is true. One to three quotes that show the friction, each with its date."))


class YesterdayChange(BaseModel):
    """One owner or model change proposed the day before, and whether the user did it. Code copies it from the observation."""
    change: str
    happened: bool


# ── Stage 1 output: DayObservation ───────────────────────────────────────────
# Free-form per field so the Observer can reason without schema pressure.
# This feeds Stage 2 (Synthesizer) as structured context.

class KeyMoment(BaseModel):
    session_source: str
    turn_id: str = Field(description="The turn the quote is from.")
    quote: str = Field(description="The turn's own words, as written. Use … to skip text.")
    significance: str


class TurnCorrection(BaseModel):
    turn_id: str
    kind: Literal["tool-rejection", "interruption", "explicit-correction", "rephrase-storm"]


class WatchedSituation(BaseModel):
    """One time that the situation of a merged rule came up in a session, and what the agent did.
    Code checks the turn and the quote (wisen/synthesis/evidence.py) and decides right or wrong from
    the answer (wisen/gardener/after_merge.py). The Observer never sees which answer is right."""
    watch_id: str = Field(description="The watch_id of the check, as the list of merged rules to watch shows it.")
    turn_id: str = Field(description="The turn_id of the typed user turn where the situation came up.")
    quote: str = Field(description="Words copied from that turn that show the situation. Use … to skip text.")
    answer: Literal["yes", "no"] = Field(description=(
        "Your answer to the yes or no question of the check. Read what the agent did after that turn."))


class DayObservation(BaseModel):
    # Mood signals observed in raw sessions
    mood_signals_user: str       # pattern analysis of how the user wrote prompts
    mood_signals_agent: str      # pattern analysis of how agents responded

    # Topic map
    topics_raw: list[str]        # raw topic list, not yet weighted
    key_moments: list[KeyMoment] # specific session quotes as evidence

    # Commit vs session drift
    commit_drift: str            # what was discussed vs what was actually shipped

    # Delta analysis vs yesterday's Reflection
    friction_observed: list[str]         # friction patterns seen today
    yesterday_recs_followed: list[str]   # changes of yesterday that appear to have been acted on
    yesterday_recs_ignored: list[str]    # changes of yesterday not followed

    # Free-form day read (feeds Synthesizer as narrative context)
    day_summary: str
    turn_corrections: list[TurnCorrection] = Field(default_factory=list)
    watched_situations: list[WatchedSituation] = Field(default_factory=list, description=(
        "One item each time that the situation of a merged rule came up today. "
        "Use an empty list when none came up. Do not record a rule for a situation that did not come up."))


class MergedText(BaseModel):
    """The four free-text fields of a DayObservation, merged across the chunks of a big day."""
    mood_signals_user: str
    mood_signals_agent: str
    commit_drift: str
    day_summary: str


# ── Final output: Reflection ────────────────────────────────────────────────────

class ReflectionDraft(BaseModel):
    """What the Synthesizer model writes. Code adds the fields it knows (the label and yesterday_changes) and
    checks the harness_proposals."""
    date: str

    aha: Aha | None = Field(description=(
        "The positive moment of the day: the user learned something, found a good idea or was pleasantly surprised. "
        "Positive only. A friction is not an aha. Use null when the day had no such moment."))
    frictions: list[Friction] = Field(description=(
        "The negative moments of the day: things that went wrong. Put the worst first."))
    core_questions: list[CoreQuestion] = Field(description=(
        "The one or two core problems on the mind of the user that need attention. "
        "Choose the hard questions, not the small tasks. Track each one across days with the history tools. "
        "At most 2. Code drops the rest."))
    user_mood: MoodSignal = Field(description="How the user felt. Use mood_signals_user and the key moments.")
    agent_mood: MoodSignal = Field(description="How the agents behaved. Use mood_signals_agent and the key moments.")
    topics: list[Topic] = Field(description="The topics of the day. Start from topics_raw. There is no limit on the count.")
    alignment_score: float = Field(ge=0.0, le=1.0, description=_score_description())
    harness_proposals: list[HarnessProposal] = Field(description=(
        "One item for each friction and each key moment that you considered: every friction of the day needs one. "
        "A no is an answer: set needs_change false. "
        "Put the item with the best change first: it is the experiment for today."))


class Reflection(ReflectionDraft):
    # Set by code: the label from the score bands, the changes from the
    # DayObservation (yesterday_recs_followed / yesterday_recs_ignored), and the
    # ids of the frictions.
    frictions: list[StoredFriction]
    alignment_label: AlignmentLabel
    yesterday_changes: list[YesterdayChange]


# ── Cloud export: the allow-list of what may leave the machine ────────────────
# Remote dashboards get reflections only through this model (wrapped in a
# ResultPacket, wisen/packets.py). Fields are listed explicitly (not inherited
# from Reflection) so a new Reflection field stays local until someone decides
# it may egress. Anything else stored on a reflection document (synthesized_at,
# legacy or extra keys, Stage-1 output) is dropped. Short evidence quotes are
# synthesized results and stay in.
#
# Every text field is capped. Under the EGRESS validation context a value is
# redacted (secrets, emails, absolute paths) and then cut to fit; without it
# (the receiving end) an over-long value is rejected.

EGRESS = {"egress": True}


def _capped(max_len: int):
    def prepare(value, info: ValidationInfo):
        if isinstance(value, str) and (info.context or {}).get("egress"):
            value = redact(value)
            if len(value) > max_len:
                value = value[: max_len - 1] + "…"
        return value
    return Annotated[str, BeforeValidator(prepare), StringConstraints(max_length=max_len)]


Label = _capped(200)      # topics, titles, sources, model names, file paths, turn ids
Quote = _capped(500)      # short evidence quotes
Text = _capped(1000)      # one-paragraph summaries, actions, questions
Long = _capped(4000)      # multi-paragraph text
Date = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$", max_length=10)]


class CloudAha(Aha):
    title: Label
    detail: Text
    quote: Quote
    evidence_turn_id: Label


class CloudMoodSignal(MoodSignal):
    summary: Text
    quote: Quote
    evidence_turn_id: Label


class CloudFriction(StoredFriction):
    title: Label
    detail: Text
    quote: Quote
    evidence_turn_id: Label
    recurring_days: list[Date] = Field(max_length=100)
    continues_friction_id: Label = ""
    continues_friction_quote: Quote = ""
    friction_id: Label
    chain_id: Label


class CloudCoreQuestion(CoreQuestion):
    question: Text
    why_now: Text
    first_seen: Date
    quote: Quote
    evidence_turn_id: Label


class CloudTopic(Topic):
    topic: Label


class CloudProposalEvidence(ProposalEvidence):
    date: Date
    quote: Quote


class CloudHarnessProposal(BaseModel):
    """A harness proposal as it leaves the machine. It has no old_text and no new_text: the exact
    edit goes in the proposal packet of the file change (wisen/packets.py), not in the Reflection."""
    about: Quote = Field(validation_alias=AliasChoices("about", "friction"))
    needs_change: bool
    reason: Text
    target: Literal["file", "owner", "model"] | None = None
    target_file: Label | None = None
    scope_reason: Text | None = None
    change: Text | None = None
    evidence: list[CloudProposalEvidence] = Field(default_factory=list, max_length=10)


class CloudYesterdayChange(YesterdayChange):
    change: Text


class CloudKeyMoment(KeyMoment):
    session_source: Label
    turn_id: Label
    quote: Quote
    significance: Text


class CloudReflection(BaseModel):
    model_config = ConfigDict(extra="ignore")

    date: Date
    aha: CloudAha | None = None
    frictions: list[CloudFriction] = Field(max_length=50)
    core_questions: list[CloudCoreQuestion] = Field(max_length=10)
    yesterday_changes: list[CloudYesterdayChange] = Field(max_length=50)
    user_mood: CloudMoodSignal
    agent_mood: CloudMoodSignal
    topics: list[CloudTopic] = Field(max_length=100)
    alignment_score: float = Field(ge=0.0, le=1.0)
    alignment_label: AlignmentLabel
    harness_proposals: list[CloudHarnessProposal] = Field(max_length=50)
