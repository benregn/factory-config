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
