# Vocab-Learn

Language learning through authored cards, spoken answers, and spaced repetition.

## Language

**Card**:
An authored learning card containing a target expression, a Learner Definition, Pronunciations, Close Synonyms, a Target Language, and a Native Language. Distinct authored cards remain separate learning units, including cards that target the same vocabulary in different contexts. Recognition and Production are alternative ways to review the same card.

**Learner Definition**:
A simple target-language explanation of the card's intended sense, supplied by the learner or prepared automatically. It remains stable across example changes and does not include pronunciation or synonym lists.

**Pronunciations**:
Labelled IPA readings of the target expression, including variety and word-class or usage information when provided.

**Close Synonyms**:
Target-language expressions near the selected sense, offered as supporting study material. An explicit absence of suitable synonyms differs from information that has not been supplied.

**Card Completion**:
Preparation of a new card's missing teaching definition, pronunciation and close synonyms. A supplied definition establishes the intended meaning; an omitted definition calls for one broadly useful learner sense.

**Target Language**:
The language of the expression being learned and of the response expected during Production.

**Native Language**:
The learner's selected language for explaining the expression's meaning during Recognition and for the context shown during Production.

**Recognition**:
A card review that presents a target-language context and asks for the highlighted expression's meaning in the native language.

**Production**:
A card review that presents a native-language context and asks for the corresponding target-language expression.

**Example Pair**:
Aligned target-language and native-language sentences expressing the same situation, with corresponding expressions identified for review.

**Example Quality Review**:
The one mandatory reviewer call after Example generation. It evaluates the proposed questions (not learner answers), and accepts an already valid pair unchanged, repairs it locally, or replaces both sentences with an unrelated scene that retains the authored expression, sense and word class. Rejection, timeout, malformed output or failed final validation fail closed: no unreviewed fallback is saved. It is separate from spoken assessment.

**Example Reviewer**:
The model role that performs the Example Quality Review, configured independently of the Generator under `EXAMPLE_REVIEWER_*` settings. Its profile, prompt version, verdict and findings are recorded in successful pair provenance without secrets or hidden reasoning.

**Example Revision**:
A saved version of an Example Pair, its selected expression occurrences and its generation provenance used by a review, distinct from the vocabulary being learned. It has no separately generated definition or native reference-answer paragraph.

**Example Rotation**:
Replacement of a card's current Example Pair while preserving its learning progress and historical reviews.

**Review Direction**:
The selected Recognition or Production form of a card, determining the displayed cue and requested response. Normal A/B/C retain it; Forgot retains it through its third consecutive complete-recall success. A D/E resulting in Normal completes the current direction stage and advances the balanced sequence, without separate direction-level memory or scheduling.

**Card Progress**:
One user's accumulated learning status for one card, independent of other cards with the same target vocabulary. A card shares this progress across its review directions.

**Attempt Feedback**:
The assessment of one interaction with a card, distinct from the user's long-term learning progress.

**Complete Recall**:
Fulfillment of the current review goal: a conventional equivalent lexical meaning during Recognition or the required target expression during Production. Recognition does not require expanding a correct equivalent word into an exhaustive definition.

**Partial Recall**:
Retrieval that establishes relevant meaning but leaves the current review goal incomplete. This includes a suitable substitute or a same-family English answer that conveys the right meaning but misses a grammatical function clearly required by the Chinese cue.

**Target Recall**:
Retrieval of the authored expression or an appropriate inflection. An intact spoken English match also counts across spellings, word boundaries or final-consonant voicing alone. When a Chinese cue leaves the English word class open, a conventional form from the same word family with the intended sense also counts. Oral spelling always requires the exact letter sequence of an eligible form.

**Meaning Recall**:
Retrieval of the intended meaning through a synonym or paraphrase in a task requiring a particular target expression.

**Next Review**:
The next scheduled review opportunity for a card, displayed as an approximate relative time.

**Success Streak**:
Consecutive qualifying complete-recall successes for a card in the Forgot Collection, preserved across missed days and ungraded interactions.

**Graduation**:
A card's return from the Forgot Collection to the Normal Collection after completing its spaced success streak in its locked direction. It establishes recovery in that direction rather than independent mastery of both directions.

**Private Deck**:
A collection of learning cards maintained by one user for their own learning.

**Archived Card**:
A retained card excluded from active study, with its authored content, learning progress, and review history available for restoration.

**Scored Review**:
A card interaction producing one A-E result, including a user's explicit Forgot action. Skip and unassessed interactions are not scored reviews.

**Continuous Practice**:
Ongoing study that resumes an unfinished question or selects an eligible card whenever the learner returns, without separately started or completed passes.

**Temporary Deferral**:
A time-limited pause in a card's availability for practice, preserving its spaced repetition progress and historical reviews.

**Spoken Answer**:
One spoken response to the whole card, supplied through Speak. It can contain words, phrases, or sentences.

**Answer Submission**:
A spoken answer committed for assessment. The submitted recording stays fixed after the reference answer becomes visible.

**Presentation**:
One display of a fixed review question, direction, reference context, and response clock, distinct from a later review of the same card.

**Assessment Execution**:
One processing run of a fixed spoken submission; an explicit retry can start another execution without becoming another learning review.

**Card Reveal**:
The transition from the question to its reference answer and explanation. Revealing a submitted answer does not imply that grading has finished.

**Transcript**:
A textual account of a spoken answer retained from an earlier assessment and shown readonly when available. New assessments provide feedback without a transcript.

**Unassessed Attempt**:
A submitted response without a scored correctness result because of a technical interruption or an unassessed exit. It is distinct from a wrong answer.

**Unassessed Exit**:
The learner's server-confirmed closure of a submitted attempt without a score, preventing a later processing result from changing learning progress.

**Cancel**:
The action of discarding a recording before submission and returning to the question without revealing its answer.

**Skip**:
An ungraded action that reveals the answer and temporarily defers the card for 30 minutes while preserving its learning progress.

**Forgot**:
The action of explicitly reporting that the answer has been forgotten and viewing the back of the card.
_Avoid_: Using Forgot alone to refer to the Forgot Collection.

**Normal Collection**:
The default collection of learning items following the regular spaced repetition schedule.

**Forgot Collection**:
The collection for reinforcing items that the user explicitly forgot or answered substantially incorrectly.
_Avoid_: Using Forgot Collection to refer to the Forgot action.
