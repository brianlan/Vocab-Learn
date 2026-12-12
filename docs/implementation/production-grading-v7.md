# Production grading comparison for issue #66

**Adopt v7 for Production in development.** On 2026-12-12, the nine targets gained four passes.
Both target groups improved and all 17 baseline passes held.

## What changed in the candidate

V7 compares the full spoken English answer by sound before inferring spelling or word boundaries.
It also allows a difference confined to final-consonant voicing. For Chinese cues requesting English,
only the visible sentence and selected highlight determine whether the learner could infer a required
grammatical function. A conventional same-family derivative in the intended sense can earn full credit
under an ambiguous cue. A same-sense family form that misses an explicit function earns partial
credit, as does a suitable substitute outside the family. Spelling requires every letter in order.

## Method

We froze 24 human recordings across 20 tasks before testing. Each response had a fixed expected
judgment. The [paired runner](../operations.md#paired-production-prompt-comparison) at
`dc9448851b8d712379e9e8b54ce92be2fd5c69db` used seed 65 and three shuffled rounds of 24 adjacent
pairs. Each prompt went first in 12 pairs per round. Paired requests shared the task, encoded audio
and model settings. Only the system prompt changed.

The development run used StepFun Chat Completions with `stepaudio-3-chat-preview`, default reasoning,
an 8192-token output limit and a 15-second budget per trial including encoding. It sent
72 baseline and 72 candidate requests. All 144 trials finished, including two timeouts.
There were no retries, replacement trials or other technical failures.

| Prompt | SHA-256 of the UTF-8 system message |
| --- | --- |
| Production `spoken-audio-v6-candidate-1` | `180e39c1a99258035104102ef3cd76aadfb60fd3b16bf0dcb3c0ea3b184e51d2` |
| Production `spoken-audio-v7-candidate-1` | `200d0a766c24bbc6a6a6e61d8c3467d13e6198175ac669eebdede74d4566a382` |
| Recognition (unchanged, outside this comparison) | `d6320ac442dbe7116ea757d0c85e68ae5700465e634b4f0a5c5d69e038032b2e` |

## Results

A response passes with at least two of three exact matches to its expected judgment, including
expected partial and incorrect outcomes. Technical failures count as misses. Adoption requires more
passes on the nine targets, no decline in either target group and no lost baseline pass anywhere.
A perfect baseline tie would leave improvement unproven. IDs `01`–`05` test sound equivalence.
IDs `06`–`08` and `17` test word class. The other 15 responses serve as controls.

| Group | v6 passes | v7 passes | Change | v6 exact trials | v7 exact trials |
| --- | ---: | ---: | ---: | ---: | ---: |
| Sound equivalence | 3/5 | 4/5 | +1 | 8/15 | 12/15 |
| Word class | 0/4 | 3/4 | +3 | 0/12 | 8/12 |
| All targets | 3/9 | 7/9 | +4 | 8/27 | 20/27 |
| Controls | 14/15 | 15/15 | +1 | 43/45 | 44/45 |
| All responses | 17/24 | 22/24 | +5 | 51/72 | 64/72 |

| Comparison by anonymous response ID | IDs |
| --- | --- |
| Gained a pass | `01`, `06`, `07`, `08`, `23` |
| Lost a pass | None |
| Missed under both prompts | `02`, `17` |
| Dropped from three exact matches to two | `21` |
| Different valid judgments within v6 | `04`, `23` |
| Different valid judgments within v7 | `06`, `08`, `17` |
| At least one paired outcome changed | `01`, `04`, `06`, `07`, `08`, `17`, `21`, `23` |

Both timeouts occurred under v7, on IDs `17` and `21`. ID `21` still passed. ID `17` had one
match, one different valid judgment and one timeout. The two other unstable v7 cases each had
two matches. ID `02` missed on all three attempts under each prompt. Only disagreement between
valid judgments counts as instability.

An independent recount from the frozen labels and saved results agreed with the runner. The review
covered every changed outcome and disagreement. In the remaining misses, the model treated a
spoken answer as a different expression and varied in how it applied the word-class rule to an
exact spelling. The other unstable word-class judgments also show that the model can disagree
about which grammatical functions the visible cue permits.

Feedback did not always stay within the requested lexical scope. A screen for phonetic notation
or explicit discussion of consonants, vowels or voicing flagged **1 of 72** valid v6 reasons and
**8 of 70** valid v7 reasons. A correct judgment can still come with unwanted pronunciation detail.
These flags are a separate quality concern and did not change the frozen scoring rule.

## Limits

The cases were selected to exercise known boundaries. Repeating one recording measures variation in
the assessor on that recording. This small sample cannot establish accuracy across speakers, accents,
language pairs or other models. The judgment counts do not measure feedback quality. The development
machine retains the recordings, task data and individual results privately. No Practice attempts,
historical grades or production settings changed during the evaluation.
