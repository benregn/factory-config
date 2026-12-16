# Factory

The software factory: a control-plane coordinator turns labeled GitHub
issues into reviewed pull requests, driving a worker VM through planning
conversations and implementation runs.

## Language

**Job**:
One piece of tracked work on an issue. An issue may have several jobs over
time — successive attempts — but at most one is live.
_Avoid_: task, work item

**Planning stage**:
The conversational part of a **job**'s life before implementation — scoping
or planning — selected by exactly one stage label on the issue.
_Avoid_: phase (overloaded with run phases)

**Turn**:
One stateless batch conversation round inside a **planning stage**: the
agent reads the frozen issue and comment thread and returns a typed
proposal, which control — never the agent — applies. At most one turn is in
flight per **job** at a time.
_Avoid_: round, conversation step

**Freeze**:
The immutable input document of a **turn**, captured at dispatch: the
issue, the whole comment thread, and the **batch** watermark. A
redispatched turn reuses the same freeze, unchanged.
_Avoid_: snapshot, input

**Batch**:
The new authorized comments a **turn** digests, delimited at dispatch by
the **comment cursor**. Comments arriving mid-turn belong to a later batch.
_Avoid_: delta, new comments

**Comment cursor**:
The durable watermark of issue-comment ids already digested by **turns**,
committed only after a turn's output is fully applied — the exactly-once
anchor.
_Avoid_: watermark, position

**Retirement**:
The conclusive ending of an in-flight **turn** before its natural end —
by parking, cancellation, promotion, or deadline. The turn's **worker
slot** stays owned until the execution is confirmed terminal; output
finishing mid-retirement is dropped by design, and failures never strike
a retiring turn.
_Avoid_: cancellation, stopping (a stop request is not a stop confirmation)

**Failure strike**:
One counted consecutive failure of a **turn** — crashed, failed, unusable
output, over-deadline, or a refused dispatch. Enough consecutive strikes
land the **job** in needs-decision; success resets the count.
_Avoid_: error, failure count

**Worker slot**:
One unit of the worker's bounded concurrency. Implementation runs and
live-or-unconfirmed **turns** each occupy one until proven terminal.
_Avoid_: capacity, concurrency slot

**Hot window**:
The short period after the latest comment activity in which a **planning
stage**'s thread is polled fast, so a live conversation turns around in
seconds rather than a full tick.
_Avoid_: active window

**Receipt**:
The durable worker-side record of one submission's lifecycle for a **job**
or **turn**: what state the submission is in, which run it is bound to,
and why. Control never trusts the reply a submit returned — it observes
the **receipt**.
_Avoid_: record, run state

**Submission key**:
The executor-deduplication identity of one submission: at most one run
ever exists under it, which is what makes **replay** safe. A **job**'s key
is the job's name; a **turn**'s key derives from its job's key and the
turn sequence.
_Avoid_: idempotency key

**Replay**:
Re-issuing the exact frozen submission to learn its outcome. The executor
deduplicates by **submission key**, so the replay either returns the run
the first attempt already admitted or starts the run it never did — never
two runs.
_Avoid_: retry, resubmission

**Bind**:
Associating a **receipt** with the run id admitted under its **submission
key**. Only a clean submission or **replay** may bind: error output can
quote someone else's run, so a run id harvested from it is never bound.
_Avoid_: attach, associate

**Blind close**:
Ending a **receipt** as failed without a **bound** run — the close of last
resort when a stop **replays** and still binds nothing. Carries the
**zombie window** risk, never hidden from the operator.
_Avoid_: force close, abandon

**Zombie window**:
The irreducible residue of a **blind close**: the final **replay** may
itself have admitted a run whose reply was lost — a run no **receipt**
**binds**, invisible to control because the executor exposes no
**submission-key** listing to probe for it.
_Avoid_: orphan run

## Log pipeline

**Log tail**:
The newest bounded slice of a run's NDJSON log stream, as the dashboard
serves it: whole records and **noise lines**, never partial lines.
_Avoid_: log excerpt, log snippet

**Noise line**:
A line in the **log tail** that is not a log record — stderr interleave,
summary text, error output. It renders verbatim, never parsed.
_Avoid_: garbage line, raw line

**Chunk**:
One piece of a single logical log write that the run producer split
across several records at its byte bound. Each chunk re-carries its
**label** as plain message text, and chunks of different labels may
interleave in the stream.
_Avoid_: fragment (a fragment is what an incomplete chunk sequence
renders as — output-side, not input)

**Label**:
The `[name]` text prefix inside a log message that identifies which
logical write a **chunk** belongs to. It is message text, not a
structured field — no wire guarantee, pure producer convention.
_Avoid_: tag, stream name

**Cutoff**:
The bounded truncation of a still-live log stream: the tail is real
data, but the producer was stopped to bound the read. Surfaced to the
operator, never silent.
_Avoid_: truncation, timeout

**Emission**:
One payload a worker verb prints for a **turn** — an observation, a
dispatch result, or a stop result — assembled by the one builder in the
module and carrying the factory.turn/v1 key vocabulary.
_Avoid_: response, reply

**Lifecycle projection**:
The factory.turn/v1 `phase` vocabulary — `absent`, `submitting`, `active`,
`unknown`, `terminal`, `failed` — that every **emission**'s lifecycle
truth is expressed in. **Receipt** states project onto it through one
mapping; the receipt machine's own words never cross the wire.
_Avoid_: state, status

**Uncertainty**:
The honest doubt an **emission** carries about what it reports — a list
of `{kind, message}` present only while non-empty, with kinds
`submit-outcome-unknown`, `observation-failed`, `output-unusable`.
Distinct from failure, which is conclusive: uncertainty means the truth
is not yet known, never that something went wrong.
_Avoid_: error, warning
